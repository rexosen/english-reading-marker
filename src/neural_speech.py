"""Neural (edge-tts) sentence/article reading for the desktop reader.

Keeps the same state contract as QTextToSpeech so the sentence-by-sentence
loop, pause/resume and dictation all keep working; on any failure (for
example no network) the main window falls back to the system voice.

Performance architecture:
- Persistent WebSocket connection to Edge TTS (reused across sentences so the
  5-15s TCP+TLS+WS handshake is paid once at startup instead of every sentence).
- IPv4 + Happy Eyeballs fast connect so slow Bing edge IPs are raced against
  faster ones automatically.
- In-flight request deduplication so a user clicking a sentence that is already
  being prefetched attaches to the running request instead of duplicating it.
- Priority background prefetching so upcoming sentences are already cached on
  disk before the current sentence finishes playing.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
import hashlib
import os
import socket
import ssl
import sys
import threading
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot, QUrl
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtTextToSpeech import QTextToSpeech

VOICES = {'us': 'en-US-AriaNeural', 'uk': 'en-GB-SoniaNeural'}


class NeuralSpeechError(RuntimeError):
    pass


def neural_rate(speed):
    """Map a playback multiple like 0.75 to an edge-tts rate string like '-25%'."""
    percent = int(round((float(speed) - 1.0) * 100.0))
    return f"{percent:+d}%"


def neural_cache_key(text, accent, speed):
    voice = VOICES.get(accent, VOICES['us'])
    raw = f"{voice}|{neural_rate(speed)}|{' '.join(text.split())}"
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def neural_cache_file(text, accent, speed, cache_dir):
    return Path(cache_dir) / 'neural' / f"{neural_cache_key(text, accent, speed)}.mp3"


def _can_use_persistent_ws() -> bool:
    """Return True when real edge_tts internals and aiohttp are available (not mocked)."""
    mod = sys.modules.get('edge_tts')
    if mod is not None and not hasattr(mod, '__path__'):
        # Unit tests replace sys.modules['edge_tts'] with a lightweight fake module.
        return False
    try:
        import aiohttp  # noqa: F401
        import certifi  # noqa: F401
        import edge_tts.constants  # noqa: F401
        import edge_tts.drm  # noqa: F401
        import edge_tts.communicate  # noqa: F401
        return True
    except Exception:
        return False


class _EdgePersistentClient:
    """Single background asyncio loop maintaining a reusable Edge TTS WebSocket."""

    _CONNECT_TIMEOUT = 15.0
    _TURN_TIMEOUT = 14.0
    _IDLE_MAX_AGE = 45.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._session = None
        self._ws = None
        self._ws_last_used = 0.0
        self._ws_lock: asyncio.Lock | None = None
        self._urgent_waiting = 0
        self._closed = False

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            self._closed = False
            ready = threading.Event()

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                self._ws_lock = asyncio.Lock()
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        loop.run_until_complete(self._close_async())
                    except Exception:
                        pass
                    loop.close()

            self._thread = threading.Thread(target=_runner, name='edge-tts-ws', daemon=True)
            self._thread.start()
            ready.wait(timeout=5.0)
            return self._loop

    async def _close_ws(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def _close_async(self) -> None:
        await self._close_ws()
        session = self._session
        self._session = None
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass

    async def _ensure_connected(self):
        import aiohttp
        import certifi
        from edge_tts.constants import WSS_URL, WSS_HEADERS, SEC_MS_GEC_VERSION
        from edge_tts.drm import DRM
        from edge_tts.communicate import date_to_string

        now = time.monotonic()
        if (
            self._ws is not None
            and not self._ws.closed
            and (now - self._ws_last_used) < self._IDLE_MAX_AGE
        ):
            return self._ws

        await self._close_ws()
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                family=socket.AF_INET,
                happy_eyeballs_delay=0.25,
                ttl_dns_cache=300,
                limit=4,
            )
            self._session = aiohttp.ClientSession(connector=connector, trust_env=True)

        ssl_ctx = ssl.create_default_context(cafile=certifi.where())

        async def _connect_once():
            url = (
                f"{WSS_URL}&ConnectionId={uuid.uuid4().hex}"
                f"&Sec-MS-GEC={DRM.generate_sec_ms_gec()}"
                f"&Sec-MS-GEC-Version={SEC_MS_GEC_VERSION}"
            )
            return await self._session.ws_connect(
                url,
                headers=WSS_HEADERS,
                ssl=ssl_ctx,
                heartbeat=20.0,
            )

        async def _race_connect():
            # Race 2 parallel handshakes so intermittent SYN/TLS packet loss
            # on one route does not stall startup for 15-30 seconds.
            tasks = [asyncio.create_task(_connect_once()) for _ in range(2)]
            winner = None
            first_error = None
            try:
                pending = set(tasks)
                deadline = time.monotonic() + self._CONNECT_TIMEOUT
                while pending and winner is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    done, pending = await asyncio.wait(
                        pending,
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        break
                    for task in done:
                        if task.cancelled():
                            continue
                        err = task.exception()
                        if err is None:
                            if winner is None:
                                winner = task.result()
                            else:
                                try:
                                    await task.result().close()
                                except Exception:
                                    pass
                        elif first_error is None:
                            first_error = err
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for res in results:
                    if res is not winner and hasattr(res, 'close'):
                        try:
                            await res.close()
                        except Exception:
                            pass
            if winner is not None:
                return winner
            if first_error is not None:
                raise first_error
            raise TimeoutError('Edge TTS WebSocket connect timed out')

        last_error = None
        for attempt in range(2):
            try:
                ws = await _race_connect()
                cfg = (
                    f"X-Timestamp:{date_to_string()}\r\n"
                    "Content-Type:application/json; charset=utf-8\r\n"
                    "Path:speech.config\r\n\r\n"
                    '{"context":{"synthesis":{"audio":{'
                    '"metadataoptions":{"sentenceBoundaryEnabled":"false","wordBoundaryEnabled":"false"},'
                    '"outputFormat":"audio-24khz-48kbitrate-mono-mp3"}}}}\r\n'
                )
                await ws.send_str(cfg)
                self._ws = ws
                self._ws_last_used = time.monotonic()
                return ws
            except aiohttp.ClientResponseError as err:
                last_error = err
                if err.status == 403 and attempt == 0:
                    try:
                        DRM.handle_client_response_error(err)
                        continue
                    except Exception:
                        pass
                raise
            except Exception as err:
                last_error = err
                raise
        raise last_error or RuntimeError('WebSocket connection failed')

    async def _synthesize_once(self, text: str, voice: str, rate: str) -> bytes:
        import aiohttp
        from edge_tts.communicate import (
            date_to_string,
            get_headers_and_data,
            ssml_headers_plus_data,
        )

        ws = await self._ensure_connected()
        req_id = uuid.uuid4().hex
        safe_text = xml_escape(text)
        ssml = (
            "<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' xml:lang='en-US'>"
            f"<voice name='{voice}'>"
            f"<prosody pitch='+0Hz' rate='{rate}' volume='+0%'>{safe_text}</prosody>"
            "</voice></speak>"
        )
        await ws.send_str(ssml_headers_plus_data(req_id, date_to_string(), ssml))

        audio = bytearray()
        deadline = time.monotonic() + self._TURN_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await self._close_ws()
                raise TimeoutError('Edge TTS synthesis turn timed out')
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
            if msg.type == aiohttp.WSMsgType.TEXT:
                encoded = msg.data.encode('utf-8')
                idx = encoded.find(b'\r\n\r\n')
                if idx >= 0:
                    headers, _ = get_headers_and_data(encoded, idx)
                    if headers.get(b'Path') == b'turn.end':
                        break
            elif msg.type == aiohttp.WSMsgType.BINARY:
                if len(msg.data) >= 2:
                    hlen = int.from_bytes(msg.data[:2], 'big')
                    headers, data = get_headers_and_data(msg.data, hlen)
                    if headers.get(b'Path') == b'audio':
                        audio.extend(data)
            elif msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                await self._close_ws()
                raise ConnectionError(f'Edge TTS WebSocket closed ({msg.type})')

        self._ws_last_used = time.monotonic()
        return bytes(audio)

    async def _synthesize_locked(self, text: str, voice: str, rate: str, urgent: bool) -> bytes:
        assert self._ws_lock is not None
        if urgent:
            self._urgent_waiting += 1
        try:
            # Let urgent user playback jump ahead of queued background prefetches.
            if not urgent:
                while self._urgent_waiting > 0:
                    await asyncio.sleep(0.05)
            async with self._ws_lock:
                for attempt in range(2):
                    try:
                        data = await self._synthesize_once(text, voice, rate)
                        if len(data) >= 128:
                            return data
                        await self._close_ws()
                    except Exception:
                        await self._close_ws()
                        if attempt == 1:
                            raise
                raise NeuralSpeechError('神经网络语音返回了空音频。')
        finally:
            if urgent:
                self._urgent_waiting = max(0, self._urgent_waiting - 1)

    async def _warmup_async(self) -> None:
        assert self._ws_lock is not None
        if self._ws is not None and not self._ws.closed:
            return
        async with self._ws_lock:
            try:
                await self._ensure_connected()
            except Exception:
                await self._close_ws()

    def warmup(self) -> None:
        if self._closed or not _can_use_persistent_ws():
            return
        try:
            loop = self._ensure_loop()
            asyncio.run_coroutine_threadsafe(self._warmup_async(), loop)
        except Exception:
            pass

    def synthesize_bytes(self, text: str, voice: str, rate: str, *, urgent: bool = True) -> bytes:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(
            self._synthesize_locked(text, voice, rate, urgent),
            loop,
        )
        return fut.result(timeout=self._CONNECT_TIMEOUT + self._TURN_TIMEOUT + 5.0)

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            loop = self._loop
            self._loop = None
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass


_PERSISTENT_CLIENT = _EdgePersistentClient()
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT: dict[str, Future] = {}


def warmup_neural_speech() -> None:
    """Pre-connect the persistent Edge TTS WebSocket in the background."""
    _PERSISTENT_CLIENT.warmup()


def shutdown_neural_speech() -> None:
    """Cleanly stop the background Edge TTS WebSocket thread."""
    _PERSISTENT_CLIENT.shutdown()


def synthesize(text, accent='us', speed=1.0, cache_dir=None, *, urgent=True):
    """Render text to an mp3 (cached). Returns the file path."""
    text = ' '.join(str(text).split())
    if not text:
        raise NeuralSpeechError('没有可朗读的内容。')
    if cache_dir is None:
        from src.storage import data_directory
        cache_dir = data_directory()
    path = neural_cache_file(text, accent, speed, cache_dir)
    if path.exists() and path.stat().st_size >= 128:
        return path

    voice = VOICES.get(accent, VOICES['us'])
    rate = neural_rate(speed)
    try:
        import edge_tts
    except ImportError as error:
        raise NeuralSpeechError('神经网络语音组件未安装。') from error

    dedup_key = f"{path}"
    with _INFLIGHT_LOCK:
        existing = _INFLIGHT.get(dedup_key)
        if existing is not None:
            owner = False
            fut = existing
        else:
            owner = True
            fut = Future()
            _INFLIGHT[dedup_key] = fut

    if not owner:
        return fut.result()

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f'.{uuid.uuid4().hex[:8]}.part')
    try:
        if _can_use_persistent_ws():
            data = _PERSISTENT_CLIENT.synthesize_bytes(text, voice, rate, urgent=urgent)
            if len(data) < 128:
                raise NeuralSpeechError('神经网络语音返回了空音频。')
            temporary.write_bytes(data)
        else:
            async def run():
                await edge_tts.Communicate(text, voice, rate=rate).save(str(temporary))

            asyncio.run(asyncio.wait_for(run(), timeout=15))
            if not temporary.exists() or temporary.stat().st_size < 128:
                raise NeuralSpeechError('神经网络语音返回了空音频。')
        os.replace(temporary, path)
        fut.set_result(path)
        return path
    except NeuralSpeechError as err:
        temporary.unlink(missing_ok=True)
        fut.set_exception(err)
        raise
    except Exception as error:
        temporary.unlink(missing_ok=True)
        wrapped = NeuralSpeechError('神经网络语音暂不可用（请检查网络）。')
        wrapped.__cause__ = error
        fut.set_exception(wrapped)
        raise wrapped from error
    finally:
        with _INFLIGHT_LOCK:
            if _INFLIGHT.get(dedup_key) is fut:
                _INFLIGHT.pop(dedup_key, None)


def split_chunks(text: str, limit: int = 260) -> list[str]:
    """Split long passages into manageable chunks so neural TTS starts quickly and won't time out."""
    text = ' '.join(str(text).split())
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    from src.study import sentence_ranges
    chunks: list[str] = []
    for _, _, sentence in sentence_ranges(text):
        remaining = sentence.strip()
        while len(remaining) > limit:
            cut = remaining.rfind(' ', 0, limit)
            if cut <= 0:
                cut = limit
            chunks.append(remaining[:cut].strip())
            remaining = remaining[cut:].strip()
        if remaining:
            if chunks and len(chunks[-1]) + 1 + len(remaining) <= limit:
                chunks[-1] = chunks[-1] + ' ' + remaining
            else:
                chunks.append(remaining)
    return chunks or [text]


class _WorkerSignals(QObject):
    finished = Signal(int, str, object)


class _SynthesizeWorker(QRunnable):
    def __init__(self, text, accent, speed, request_id):
        super().__init__()
        self.text, self.accent, self.speed, self.request_id = text, accent, float(speed), request_id
        self.signals = _WorkerSignals()

    @Slot()
    def run(self):
        try:
            result = synthesize(self.text, self.accent, self.speed, urgent=True)
        except Exception as error:
            result = error
        self.signals.finished.emit(self.request_id, self.text, result)


class _PrefetchWorker(QRunnable):
    """Low-priority sequential prefetcher that cancels cleanly when superseded."""

    def __init__(self, texts, accent, speed, generation, get_generation):
        super().__init__()
        self.texts = list(texts)
        self.accent = accent
        self.speed = float(speed)
        self.generation = generation
        self.get_generation = get_generation

    @Slot()
    def run(self):
        for text in self.texts:
            if self.get_generation() != self.generation:
                return
            try:
                synthesize(text, self.accent, self.speed, urgent=False)
            except Exception:
                # Prefetch is best-effort; never disturb active playback.
                return


class NeuralSpeech(QObject):
    """Plays edge-tts audio with a QTextToSpeech-like state machine."""

    stateChanged = Signal(object)
    errorOccurred = Signal(str, str)  # text, reason

    def __init__(self, parent=None):
        super().__init__(parent)
        self.thread_pool = QThreadPool.globalInstance()
        self.player = QMediaPlayer(self)
        self.output = QAudioOutput(self)
        self.player.setAudioOutput(self.output)
        self.output.setVolume(0.9)
        self._state = QTextToSpeech.State.Ready
        self._request_id = 0
        self._prefetch_gen = 0
        self._spoken = False
        self._pending_text = ''
        self._queue: list[str] = []
        self._accent = 'us'
        self._speed = 1.0
        self.player.playbackStateChanged.connect(self._on_playback_state)
        self.player.mediaStatusChanged.connect(self._on_media_status)
        self.player.errorOccurred.connect(self._on_player_error)

    def state(self):
        return self._state

    def _set_state(self, state):
        if state != self._state:
            self._state = state
            self.stateChanged.emit(state)

    def warmup(self):
        """Pre-warm the persistent WebSocket connection in the background."""
        warmup_neural_speech()

    def shutdown(self):
        """Stop playback and close background connections."""
        self._prefetch_gen += 1
        self.stop()
        shutdown_neural_speech()

    def prefetch(self, texts, accent='us', speed=1.0):
        """Warm disk cache for upcoming sentences/chunks in the background."""
        items: list[str] = []
        for raw in texts or ():
            for chunk in split_chunks(raw):
                if chunk and chunk not in items:
                    items.append(chunk)
        if not items:
            return
        self._prefetch_gen += 1
        gen = self._prefetch_gen
        worker = _PrefetchWorker(items, accent, speed, gen, lambda: self._prefetch_gen)
        self.thread_pool.start(worker)

    def say(self, text, accent='us', speed=1.0):
        chunks = split_chunks(text)
        if not chunks:
            return
        self._request_id += 1
        self._accent = accent
        self._speed = float(speed)
        self._queue = chunks[1:]
        self._spoken = False
        self.player.stop()
        self._start_chunk(chunks[0])
        if self._queue:
            self.prefetch(self._queue[:3], accent=accent, speed=speed)

    def _start_chunk(self, text):
        request_id = self._request_id
        self._pending_text = text
        self._spoken = False
        # Fast path: if already cached on disk, start playback immediately without thread hops.
        try:
            from src.storage import data_directory
            cached = neural_cache_file(text, self._accent, self._speed, data_directory())
            if cached.exists() and cached.stat().st_size >= 128:
                self.player.setSource(QUrl.fromLocalFile(str(cached)))
                self.player.play()
                return
        except Exception:
            pass
        if self._state != QTextToSpeech.State.Speaking:
            self._set_state(QTextToSpeech.State.Synthesizing)
        worker = _SynthesizeWorker(text, self._accent, self._speed, request_id)
        worker.signals.finished.connect(self._on_synthesized)
        self.thread_pool.start(worker)

    def _on_synthesized(self, request_id, text, result):
        if request_id != self._request_id:
            return
        if isinstance(result, Exception):
            remaining = ' '.join([text, *self._queue])
            self._queue = []
            self._pending_text = ''
            self._set_state(QTextToSpeech.State.Ready)
            self.errorOccurred.emit(remaining, str(result))
            return
        self.player.setSource(QUrl.fromLocalFile(str(result)))
        self.player.play()

    def _finish(self):
        self._pending_text = ''
        if self._queue:
            next_chunk = self._queue.pop(0)
            self._start_chunk(next_chunk)
            if self._queue:
                self.prefetch(self._queue[:2], accent=self._accent, speed=self._speed)
            return
        if self._spoken:
            self._spoken = False
            self._set_state(QTextToSpeech.State.Ready)
        elif self._state != QTextToSpeech.State.NotReady:
            self._set_state(QTextToSpeech.State.Ready)

    def _on_playback_state(self, state):
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._spoken = True
            self._set_state(QTextToSpeech.State.Speaking)
        elif state == QMediaPlayer.PlaybackState.PausedState:
            self._set_state(QTextToSpeech.State.Paused)
        elif state == QMediaPlayer.PlaybackState.StoppedState:
            if self._spoken and not self._queue:
                self._finish()

    def _on_media_status(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._finish()

    def _on_player_error(self, error):
        if error == QMediaPlayer.Error.NoError:
            return
        remaining = ' '.join([p for p in [self._pending_text, *self._queue] if p])
        self._pending_text = ''
        self._queue = []
        self._spoken = False
        self._set_state(QTextToSpeech.State.Ready)
        if remaining:
            self.errorOccurred.emit(remaining, '音频播放失败，')

    def pause(self):
        if self._state == QTextToSpeech.State.Speaking:
            self.player.pause()

    def resume(self):
        if self._state == QTextToSpeech.State.Paused:
            self.player.play()

    def stop(self):
        self._request_id += 1
        self._pending_text = ''
        self._queue = []
        self._spoken = False
        self.player.stop()
        self._set_state(QTextToSpeech.State.Ready)
