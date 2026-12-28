"""Shanbay-style vocabulary & phrase memorization engine and DOCX importer.

Reads 《阅读必背词汇本.docx》 (both 一、词汇 and 二、短语 together), cleans &
deduplicates entries across articles, attaches local ECDICT phonetics and real
article example sentences, and manages daily quotas, group mastery loops, and
SM-2 spaced repetition in SQLite without altering existing reader tables.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import re
import sqlite3
import xml.etree.ElementTree as ET
import zipfile

from src.dictionary import lookup_local_entry
from src.domain import sentence_for_range

_WORD_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
_DOCX_DEFAULT_PATH = Path.home() / "Desktop" / "阅读必背词汇本.docx"

_SKIP_TITLES = {"阅读必背词汇本"}
_KIND_WORD_RE = re.compile(r"^[一1]\s*[、.．]\s*词汇")
_KIND_PHRASE_RE = re.compile(r"^[二2]\s*[、.．]\s*短语")
_TRAILING_ARTIFACT_RE = re.compile(r"^([A-Z][a-z]+)\s+1$")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _today_local_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def clean_term(raw: str) -> str:
    text = " ".join(str(raw or "").replace("\u00a0", " ").replace("’", "'").split()).strip()
    match = _TRAILING_ARTIFACT_RE.match(text)
    if match:
        text = match.group(1)
    return text


def normalize_key(term: str) -> str:
    return clean_term(term).casefold()


def clean_meaning(raw: str) -> str:
    return " ".join(str(raw or "").replace("\u00a0", " ").split()).strip()


def _merge_meanings(existing: str, incoming: str) -> str:
    if not existing:
        return incoming
    if not incoming:
        return existing
    if incoming in existing:
        return existing
    if existing in incoming:
        return incoming
    parts = [p.strip() for p in re.split(r"[；;]", existing) if p.strip()]
    for part in re.split(r"[；;]", incoming):
        p = part.strip()
        if p and not any(p in cur or cur in p for cur in parts):
            parts.append(p)
    return "；".join(parts)


def parse_vocab_docx(docx_path: Path | str) -> list[dict]:
    """Parse 《阅读必背词汇本.docx》 into deduplicated word & phrase entries.

    Preserves article sources, counts cross-article frequency, and includes both
    一、词汇 and 二、短语 together.
    """
    path = Path(docx_path)
    if not path.exists():
        raise FileNotFoundError(f"找不到词汇本文件：{path}")

    with zipfile.ZipFile(path, "r") as zf:
        root = ET.fromstring(zf.read("word/document.xml"))

    body = root.find("w:body", _WORD_NS)
    if body is None:
        return []

    current_article = "未分组文章"
    current_kind = "word"
    aggregated: dict[str, dict] = {}
    order_counter = 0

    for child in list(body):
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            text = "".join(child.itertext()).strip()
            if not text or text in _SKIP_TITLES or text.startswith("说明：") or text.startswith("说明:"):
                continue
            if _KIND_WORD_RE.match(text):
                current_kind = "word"
            elif _KIND_PHRASE_RE.match(text):
                current_kind = "phrase"
            else:
                current_article = text
                current_kind = "word"
        elif tag == "tbl":
            rows = child.findall("w:tr", _WORD_NS)
            if not rows:
                continue
            for row_idx, row in enumerate(rows):
                cells = ["".join(c.itertext()).strip() for c in row.findall("w:tc", _WORD_NS)]
                if len(cells) < 2:
                    continue
                left, right = clean_term(cells[0]), clean_meaning(cells[1])
                if not left or not right:
                    continue
                if row_idx == 0 and left in ("英文", "单词", "词汇", "短语", "English"):
                    continue
                key = normalize_key(left)
                if not key:
                    continue
                entry = aggregated.get(key)
                if entry is None:
                    order_counter += 1
                    aggregated[key] = {
                        "card_key": key,
                        "term": left,
                        "kind": current_kind,
                        "meaning": right,
                        "sources": [current_article],
                        "freq": 1,
                        "order_index": order_counter,
                    }
                else:
                    entry["meaning"] = _merge_meanings(entry["meaning"], right)
                    # Prefer lowercase display when an earlier row had sentence-initial capitalization
                    if entry["term"][0].isupper() and left[0].islower():
                        entry["term"] = left
                    if current_kind == "phrase" and " " in left:
                        entry["kind"] = "phrase"
                    if current_article not in entry["sources"]:
                        entry["sources"].append(current_article)
                        entry["freq"] = len(entry["sources"])

    return list(aggregated.values())


def _find_example_in_articles(term: str, sources: list[str], articles: list[dict]) -> str:
    """Find a matching sentence from the reader's articles for the given word/phrase."""
    if not articles or not term:
        return ""
    # Strip placeholders like 'sb', 'sth', '...' to build a searchable core
    probe = re.sub(r"\([^)]*\)", "", term)
    probe = re.sub(r"\b(?:sb\.?|sth\.?|one's)\b", "", probe, flags=re.IGNORECASE)
    probe = re.split(r"[…/]|(?:\.\.\.)", probe)[0].strip()
    if len(probe) < 3:
        return ""
    pattern = re.compile(r"(?<![A-Za-z])" + re.escape(probe) + r"(?![A-Za-z])", re.IGNORECASE)

    # Search source-matched articles first, then fall back to all articles
    preferred: list[dict] = []
    others: list[dict] = []
    source_tokens = [s.split("（")[0].split("(")[0].replace("阅读:", "").replace("听力:", "").strip() for s in sources]
    for art in articles:
        title = art.get("title", "")
        if any(tok and (tok in title or title in tok) for tok in source_tokens):
            preferred.append(art)
        else:
            others.append(art)

    for art in preferred + others:
        text = art.get("text", "")
        m = pattern.search(text)
        if m:
            sent = sentence_for_range(text, m.start(), m.end())
            if sent and len(sent) <= 400:
                return sent
    return ""


class MemorizeRepository:
    """SQLite persistence for Shanbay-style memorization cards, progress, and daily check-ins."""

    DEFAULT_SETTINGS = {
        "source_docx_path": str(_DOCX_DEFAULT_PATH),
        "daily_new_limit": 20,
        "daily_review_limit": 60,
        "group_size": 10,
        "auto_pronounce": True,
        "order_mode": "freq",  # 'freq' | 'article' | 'random'
        "last_sync_at": "",
    }

    def __init__(self, db: sqlite3.Connection, reader_repo=None):
        self.db = db
        self.reader_repo = reader_repo
        self._initialize()

    def _initialize(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS memorize_cards (
                card_key TEXT PRIMARY KEY,
                deck TEXT NOT NULL DEFAULT 'reading_vocab',
                term TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'word',
                meaning TEXT NOT NULL,
                phonetic TEXT NOT NULL DEFAULT '',
                sources_json TEXT NOT NULL DEFAULT '[]',
                example TEXT NOT NULL DEFAULT '',
                freq INTEGER NOT NULL DEFAULT 1,
                order_index INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memorize_progress (
                card_key TEXT PRIMARY KEY REFERENCES memorize_cards(card_key) ON DELETE CASCADE,
                state TEXT NOT NULL DEFAULT 'new',
                due TEXT NOT NULL DEFAULT '',
                interval_days REAL NOT NULL DEFAULT 0.0,
                ease REAL NOT NULL DEFAULT 2.5,
                reps INTEGER NOT NULL DEFAULT 0,
                lapses INTEGER NOT NULL DEFAULT 0,
                is_leech INTEGER NOT NULL DEFAULT 0,
                last_reviewed TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS memorize_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memorize_daily (
                day TEXT PRIMARY KEY,
                new_done INTEGER NOT NULL DEFAULT 0,
                review_done INTEGER NOT NULL DEFAULT 0,
                checked_in INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        # Attach sync_journal triggers if lan_sync has initialized sync_journal
        has_journal = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_journal'"
        ).fetchone()
        if has_journal:
            self.db.executescript(
                """
                CREATE TRIGGER IF NOT EXISTS mem_cards_ins AFTER INSERT ON memorize_cards BEGIN INSERT INTO sync_journal(kind) VALUES('memorize'); END;
                CREATE TRIGGER IF NOT EXISTS mem_cards_upd AFTER UPDATE ON memorize_cards BEGIN INSERT INTO sync_journal(kind) VALUES('memorize'); END;
                CREATE TRIGGER IF NOT EXISTS mem_prog_ins AFTER INSERT ON memorize_progress BEGIN INSERT INTO sync_journal(kind) VALUES('memorize'); END;
                CREATE TRIGGER IF NOT EXISTS mem_prog_upd AFTER UPDATE ON memorize_progress BEGIN INSERT INTO sync_journal(kind) VALUES('memorize'); END;
                CREATE TRIGGER IF NOT EXISTS mem_daily_ins AFTER INSERT ON memorize_daily BEGIN INSERT INTO sync_journal(kind) VALUES('memorize'); END;
                CREATE TRIGGER IF NOT EXISTS mem_daily_upd AFTER UPDATE ON memorize_daily BEGIN INSERT INTO sync_journal(kind) VALUES('memorize'); END;
                CREATE TRIGGER IF NOT EXISTS mem_meta_ins AFTER INSERT ON memorize_meta BEGIN INSERT INTO sync_journal(kind) VALUES('memorize'); END;
                CREATE TRIGGER IF NOT EXISTS mem_meta_upd AFTER UPDATE ON memorize_meta BEGIN INSERT INTO sync_journal(kind) VALUES('memorize'); END;
                """
            )
        self.db.commit()

    def export_sync_snapshot(self) -> dict:
        """Compact snapshot of memorize cards, progress, daily logs, and settings for LAN sync."""
        cards = []
        for row in self.db.execute(
            "SELECT card_key, term, kind, meaning, phonetic, sources_json, example, freq, order_index "
            "FROM memorize_cards ORDER BY order_index ASC"
        ):
            try:
                sources = json.loads(row["sources_json"] or "[]")
            except json.JSONDecodeError:
                sources = []
            cards.append(
                {
                    "k": row["card_key"],
                    "t": row["term"],
                    "kind": row["kind"],
                    "m": row["meaning"],
                    "ph": row["phonetic"],
                    "s": sources,
                    "ex": row["example"],
                    "f": row["freq"],
                    "oi": row["order_index"],
                }
            )
        progress = {}
        for row in self.db.execute(
            "SELECT card_key, state, due, interval_days, ease, reps, lapses, is_leech, last_reviewed "
            "FROM memorize_progress WHERE state != 'new' OR reps > 0 OR lapses > 0"
        ):
            progress[row["card_key"]] = {
                "state": row["state"],
                "due": row["due"],
                "interval_days": row["interval_days"],
                "ease": row["ease"],
                "reps": row["reps"],
                "lapses": row["lapses"],
                "is_leech": bool(row["is_leech"]),
                "last_reviewed": row["last_reviewed"],
            }
        daily = {}
        for row in self.db.execute("SELECT day, new_done, review_done, checked_in FROM memorize_daily"):
            daily[row["day"]] = {
                "new_done": int(row["new_done"]),
                "review_done": int(row["review_done"]),
                "checked_in": bool(row["checked_in"]),
            }
        settings = self.get_settings()
        return {
            "cards": cards,
            "progress": progress,
            "daily": daily,
            "settings": {
                "daily_new_limit": int(settings["daily_new_limit"]),
                "daily_review_limit": int(settings["daily_review_limit"]),
                "group_size": int(settings["group_size"]),
                "auto_pronounce": bool(settings["auto_pronounce"]),
                "order_mode": str(settings["order_mode"]),
            },
        }

    # ---- settings ---------------------------------------------------------------
    def get_settings(self) -> dict:
        result = dict(self.DEFAULT_SETTINGS)
        for row in self.db.execute("SELECT key, value FROM memorize_meta"):
            if row["key"] in result:
                try:
                    result[row["key"]] = json.loads(row["value"])
                except json.JSONDecodeError:
                    result[row["key"]] = row["value"]
        return result

    def update_settings(self, **kwargs) -> dict:
        with self.db:
            for key, value in kwargs.items():
                if key in self.DEFAULT_SETTINGS:
                    self.db.execute(
                        "INSERT INTO memorize_meta(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(value, ensure_ascii=False)),
                    )
        return self.get_settings()

    # ---- sync / import ----------------------------------------------------------
    def sync_from_docx(self, docx_path: Path | str | None = None, *, attach_examples: bool = True) -> dict:
        """Incrementally sync 《阅读必背词汇本.docx》 into memorize_cards without losing progress."""
        settings = self.get_settings()
        target = Path(docx_path or settings["source_docx_path"])
        entries = parse_vocab_docx(target)

        articles: list[dict] = []
        if attach_examples and self.reader_repo is not None:
            try:
                articles = self.reader_repo.list_articles()
            except Exception:
                articles = []

        existing_rows = {
            row["card_key"]: dict(row)
            for row in self.db.execute("SELECT card_key, phonetic, example FROM memorize_cards")
        }

        now_str = _now_utc().isoformat(timespec="seconds")
        added = 0
        updated = 0
        word_count = 0
        phrase_count = 0

        with self.db:
            for entry in entries:
                key = entry["card_key"]
                if entry["kind"] == "phrase":
                    phrase_count += 1
                else:
                    word_count += 1

                prev = existing_rows.get(key)
                phonetic = prev["phonetic"] if prev and prev["phonetic"] else ""
                if not phonetic and entry["kind"] == "word" and " " not in entry["term"]:
                    try:
                        local = lookup_local_entry(entry["term"])
                        if local and local.get("phonetic"):
                            phonetic = str(local["phonetic"])
                    except Exception:
                        phonetic = ""

                example = prev["example"] if prev and prev["example"] else ""
                if not example and articles:
                    example = _find_example_in_articles(entry["term"], entry["sources"], articles)

                if prev is None:
                    added += 1
                else:
                    updated += 1

                self.db.execute(
                    """
                    INSERT INTO memorize_cards(
                        card_key, deck, term, kind, meaning, phonetic,
                        sources_json, example, freq, order_index, updated_at
                    ) VALUES (?, 'reading_vocab', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(card_key) DO UPDATE SET
                        term = excluded.term,
                        kind = excluded.kind,
                        meaning = excluded.meaning,
                        phonetic = CASE WHEN excluded.phonetic != '' THEN excluded.phonetic ELSE memorize_cards.phonetic END,
                        sources_json = excluded.sources_json,
                        example = CASE WHEN excluded.example != '' THEN excluded.example ELSE memorize_cards.example END,
                        freq = excluded.freq,
                        order_index = excluded.order_index,
                        updated_at = excluded.updated_at
                    """,
                    (
                        key,
                        entry["term"],
                        entry["kind"],
                        entry["meaning"],
                        phonetic,
                        json.dumps(entry["sources"], ensure_ascii=False),
                        example,
                        entry["freq"],
                        entry["order_index"],
                        now_str,
                    ),
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO memorize_progress(card_key) VALUES (?)",
                    (key,),
                )

        self.update_settings(source_docx_path=str(target), last_sync_at=now_str)
        return {
            "total": len(entries),
            "added": added,
            "updated": updated,
            "words": word_count,
            "phrases": phrase_count,
            "path": str(target),
        }

    # ---- queries ----------------------------------------------------------------
    def list_cards(self, *, kind: str = "all", source: str = "all", leech_only: bool = False) -> list[dict]:
        rows = self.db.execute(
            """
            SELECT c.*, COALESCE(p.state, 'new') AS state, COALESCE(p.due, '') AS due,
                   COALESCE(p.interval_days, 0.0) AS interval_days, COALESCE(p.ease, 2.5) AS ease,
                   COALESCE(p.reps, 0) AS reps, COALESCE(p.lapses, 0) AS lapses,
                   COALESCE(p.is_leech, 0) AS is_leech, COALESCE(p.last_reviewed, '') AS last_reviewed
            FROM memorize_cards c
            LEFT JOIN memorize_progress p ON c.card_key = p.card_key
            ORDER BY c.order_index ASC
            """
        ).fetchall()
        cards = []
        for row in rows:
            item = dict(row)
            try:
                item["sources"] = json.loads(item.get("sources_json") or "[]")
            except json.JSONDecodeError:
                item["sources"] = []
            if kind in ("word", "phrase") and item["kind"] != kind:
                continue
            if source not in ("all", "") and source not in item["sources"]:
                continue
            if leech_only and not item["is_leech"]:
                continue
            cards.append(item)
        return cards

    def list_sources(self) -> list[tuple[str, int]]:
        counts: dict[str, int] = {}
        order: list[str] = []
        for card in self.list_cards():
            for src in card["sources"]:
                if src not in counts:
                    order.append(src)
                    counts[src] = 0
                counts[src] += 1
        return [(src, counts[src]) for src in order]

    def today_record(self) -> dict:
        day = _today_local_str()
        row = self.db.execute("SELECT * FROM memorize_daily WHERE day = ?", (day,)).fetchone()
        if row is None:
            return {"day": day, "new_done": 0, "review_done": 0, "checked_in": 0}
        return dict(row)

    def streak_days(self) -> int:
        rows = self.db.execute(
            "SELECT day FROM memorize_daily WHERE (new_done + review_done) > 0 ORDER BY day DESC"
        ).fetchall()
        if not rows:
            return 0
        days = {row["day"] for row in rows}
        cursor = datetime.now().date()
        if cursor.strftime("%Y-%m-%d") not in days:
            cursor -= timedelta(days=1)
        streak = 0
        while cursor.strftime("%Y-%m-%d") in days:
            streak += 1
            cursor -= timedelta(days=1)
        return streak

    def dashboard_summary(self, *, kind: str = "all", source: str = "all") -> dict:
        settings = self.get_settings()
        cards = self.list_cards(kind=kind, source=source)
        now = _now_utc()
        today = self.today_record()

        total = len(cards)
        words_total = sum(1 for c in cards if c["kind"] == "word")
        phrases_total = sum(1 for c in cards if c["kind"] == "phrase")
        new_pool = [c for c in cards if c["state"] == "new"]
        mastered_count = sum(1 for c in cards if c["state"] == "mastered" or c["interval_days"] >= 21)
        learning_count = sum(1 for c in cards if c["state"] in ("learning", "review"))
        leech_count = sum(1 for c in cards if c["is_leech"])
        due_reviews = [
            c for c in cards
            if c["state"] in ("learning", "review") and (not c["due"] or datetime.fromisoformat(c["due"]) <= now)
        ]

        new_remaining = max(0, int(settings["daily_new_limit"]) - int(today["new_done"]))
        review_remaining = max(0, int(settings["daily_review_limit"]) - int(today["review_done"]))

        today_new_todo = min(len(new_pool), new_remaining)
        today_review_todo = min(len(due_reviews), review_remaining)

        return {
            "total": total,
            "words_total": words_total,
            "phrases_total": phrases_total,
            "new_pool": len(new_pool),
            "due_reviews": len(due_reviews),
            "learning": learning_count,
            "mastered": mastered_count,
            "leech": leech_count,
            "today_new_done": int(today["new_done"]),
            "today_review_done": int(today["review_done"]),
            "today_new_todo": today_new_todo,
            "today_review_todo": today_review_todo,
            "daily_new_limit": int(settings["daily_new_limit"]),
            "daily_review_limit": int(settings["daily_review_limit"]),
            "streak": self.streak_days(),
            "checked_in": bool(today["checked_in"]),
            "source_docx_path": settings["source_docx_path"],
            "last_sync_at": settings["last_sync_at"],
        }

    def build_study_batch(
        self,
        *,
        kind: str = "all",
        source: str = "all",
        leech_only: bool = False,
        review_only: bool = False,
        ignore_daily_limit: bool = False,
        order_mode: str | None = None,
    ) -> list[dict]:
        """Build the next Shanbay-style group batch (words + phrases together by default)."""
        settings = self.get_settings()
        order = order_mode or settings["order_mode"]
        group_size = max(1, int(settings["group_size"]))
        cards = self.list_cards(kind=kind, source=source, leech_only=leech_only)
        now = _now_utc()
        today = self.today_record()

        due_reviews = [
            c for c in cards
            if c["state"] in ("learning", "review") and (not c["due"] or datetime.fromisoformat(c["due"]) <= now)
        ]
        due_reviews.sort(key=lambda c: c["due"] or "")

        if not ignore_daily_limit:
            review_cap = max(0, int(settings["daily_review_limit"]) - int(today["review_done"]))
            due_reviews = due_reviews[:review_cap]

        if leech_only:
            # For leech practice, include all leeches even if not yet due
            leeches = [c for c in cards if c["is_leech"] and c["state"] != "mastered"]
            leeches.sort(key=lambda c: (-c["lapses"], c["due"] or ""))
            return leeches[:group_size]

        batch: list[dict] = list(due_reviews[:group_size])
        if review_only or len(batch) >= group_size:
            return batch

        new_cards = [c for c in cards if c["state"] == "new"]
        if order == "freq":
            new_cards.sort(key=lambda c: (-c["freq"], c["order_index"]))
        elif order == "random":
            random.shuffle(new_cards)
        else:
            new_cards.sort(key=lambda c: c["order_index"])

        if not ignore_daily_limit:
            new_cap = max(0, int(settings["daily_new_limit"]) - int(today["new_done"]))
            new_cards = new_cards[:new_cap]

        need = group_size - len(batch)
        batch.extend(new_cards[:need])
        return batch

    # ---- SM-2 commit ------------------------------------------------------------
    def record_outcome(self, card_key: str, outcome: str) -> dict:
        """Persist SM-2 schedule for a graduated card.

        outcome:
            - 'know': remembered cleanly on first try
            - 'vague': needed hint / struggled once before passing
            - 'forgot': forgot during this session (passed after group re-check)
            - 'master': 斩 / 太简单 — permanently mark mastered
        """
        row = self.db.execute(
            "SELECT * FROM memorize_progress WHERE card_key = ?", (card_key,)
        ).fetchone()
        if row is None:
            raise ValueError(f"词条不存在：{card_key}")
        prev = dict(row)
        was_new = prev["state"] == "new"
        now = _now_utc()

        ease = float(prev["ease"] or 2.5)
        interval = float(prev["interval_days"] or 0.0)
        reps = int(prev["reps"] or 0)
        lapses = int(prev["lapses"] or 0)

        if outcome == "master":
            state = "mastered"
            interval = 180.0
            reps += 1
            due = now + timedelta(days=180)
        elif outcome == "forgot":
            state = "learning"
            lapses += 1
            reps = 1
            interval = 1.0
            ease = max(1.3, ease - 0.20)
            due = now + timedelta(days=1)
        elif outcome == "vague":
            state = "review"
            reps += 1
            ease = max(1.3, ease - 0.08)
            interval = 1.0 if interval < 1.0 else min(180.0, round(interval * 1.4, 2))
            due = now + timedelta(days=interval)
        else:  # 'know'
            state = "review"
            reps += 1
            ease = min(3.0, ease + 0.05)
            if reps == 1 or interval < 1.0:
                interval = 1.0 if was_new else 2.0
            elif reps == 2:
                interval = 4.0
            else:
                interval = min(365.0, round(interval * ease, 2))
            due = now + timedelta(days=interval)

        is_leech = 1 if (lapses >= 3 and state != "mastered") else 0
        now_iso = now.isoformat(timespec="seconds")
        due_iso = due.isoformat(timespec="seconds")

        with self.db:
            self.db.execute(
                """
                UPDATE memorize_progress
                SET state = ?, due = ?, interval_days = ?, ease = ?,
                    reps = ?, lapses = ?, is_leech = ?, last_reviewed = ?
                WHERE card_key = ?
                """,
                (state, due_iso, interval, round(ease, 3), reps, lapses, is_leech, now_iso, card_key),
            )
            day = _today_local_str()
            self.db.execute(
                "INSERT OR IGNORE INTO memorize_daily(day, new_done, review_done, checked_in) VALUES(?, 0, 0, 0)",
                (day,),
            )
            if was_new:
                self.db.execute("UPDATE memorize_daily SET new_done = new_done + 1 WHERE day = ?", (day,))
            else:
                self.db.execute("UPDATE memorize_daily SET review_done = review_done + 1 WHERE day = ?", (day,))

        return {
            "card_key": card_key,
            "state": state,
            "due": due_iso,
            "interval_days": interval,
            "ease": round(ease, 3),
            "reps": reps,
            "lapses": lapses,
            "is_leech": bool(is_leech),
            "was_new": was_new,
        }

    def mark_checked_in(self) -> None:
        day = _today_local_str()
        with self.db:
            self.db.execute(
                "INSERT INTO memorize_daily(day, new_done, review_done, checked_in) VALUES(?, 0, 0, 1) "
                "ON CONFLICT(day) DO UPDATE SET checked_in = 1",
                (day,),
            )

    def reset_card(self, card_key: str) -> None:
        with self.db:
            self.db.execute(
                """
                UPDATE memorize_progress
                SET state = 'new', due = '', interval_days = 0.0, ease = 2.5,
                    reps = 0, lapses = 0, is_leech = 0, last_reviewed = ''
                WHERE card_key = ?
                """,
                (card_key,),
            )

    def distractor_meanings(self, card: dict, count: int = 3) -> list[str]:
        """Pick plausible distractor Chinese meanings of the same kind for 4-choice mode."""
        rows = self.db.execute(
            "SELECT meaning FROM memorize_cards WHERE card_key != ? AND kind = ? ORDER BY RANDOM() LIMIT ?",
            (card["card_key"], card["kind"], count * 2),
        ).fetchall()
        picks: list[str] = []
        for row in rows:
            m = row["meaning"]
            if m and m != card["meaning"] and m not in picks:
                picks.append(m)
            if len(picks) >= count:
                break
        if len(picks) < count:
            more = self.db.execute(
                "SELECT meaning FROM memorize_cards WHERE card_key != ? ORDER BY RANDOM() LIMIT ?",
                (card["card_key"], count * 2),
            ).fetchall()
            for row in more:
                m = row["meaning"]
                if m and m != card["meaning"] and m not in picks:
                    picks.append(m)
                if len(picks) >= count:
                    break
        return picks[:count]


@dataclass
class _SessionItem:
    card: dict
    passes_needed: int = 1
    first_outcome: str | None = None
    attempts: int = 0


class ShanbaySession:
    """In-group mastery loop modelled on Shanbay Words.

    - 'know': decrements passes_needed; graduates card when 0.
    - 'vague': marks first_outcome='vague' if unset, keeps 1 re-check in group.
    - 'forgot': marks first_outcome='forgot', requires 2 clean passes in group.
    - 'master': immediately graduates card as mastered ('斩').
    """

    def __init__(self, repo: MemorizeRepository, cards: list[dict]):
        self.repo = repo
        self.total_cards = len(cards)
        self.queue: list[_SessionItem] = [_SessionItem(card=c) for c in cards]
        self.graduated: list[dict] = []
        self.current: _SessionItem | None = None
        self.history: list[dict] = []  # for undo

    @property
    def done_count(self) -> int:
        return len(self.graduated)

    @property
    def remaining_count(self) -> int:
        return len(self.queue) + (1 if self.current is not None else 0)

    def next_card(self) -> dict | None:
        if self.current is not None:
            return self.current.card
        if not self.queue:
            return None
        self.current = self.queue.pop(0)
        return self.current.card

    def answer(self, action: str) -> dict:
        """Apply 'know' | 'vague' | 'forgot' | 'master' to current item."""
        if self.current is None:
            return {"graduated": False, "finished": True}
        item = self.current
        self.current = None
        item.attempts += 1

        if action == "master":
            res = self.repo.record_outcome(item.card["card_key"], "master")
            self.graduated.append({**item.card, "session_outcome": "master", "result": res})
            return {"graduated": True, "outcome": "master", "finished": not self.queue, "result": res}

        if action == "forgot":
            if item.first_outcome is None:
                item.first_outcome = "forgot"
            item.passes_needed = 2
            insert_at = min(len(self.queue), 2)
            self.queue.insert(insert_at, item)
            return {"graduated": False, "outcome": "forgot", "requeue_in": insert_at + 1, "finished": False}

        if action == "vague":
            if item.first_outcome is None:
                item.first_outcome = "vague"
            item.passes_needed = max(1, item.passes_needed)
            insert_at = min(len(self.queue), 3)
            self.queue.insert(insert_at, item)
            return {"graduated": False, "outcome": "vague", "requeue_in": insert_at + 1, "finished": False}

        # action == 'know'
        if item.first_outcome is None:
            item.first_outcome = "know"
        item.passes_needed -= 1
        if item.passes_needed <= 0:
            res = self.repo.record_outcome(item.card["card_key"], item.first_outcome)
            self.graduated.append({**item.card, "session_outcome": item.first_outcome, "result": res})
            return {"graduated": True, "outcome": item.first_outcome, "finished": not self.queue, "result": res}

        insert_at = min(len(self.queue), 3)
        self.queue.insert(insert_at, item)
        return {"graduated": False, "outcome": "recheck", "requeue_in": insert_at + 1, "finished": False}
