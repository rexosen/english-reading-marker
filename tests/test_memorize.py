from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import zipfile

from src.memorize import MemorizeRepository, ShanbaySession, clean_term, parse_vocab_docx
from src.repository import ReaderRepository


def _make_sample_docx(path: Path) -> Path:
    xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body>
        <w:p><w:r><w:t>阅读必背词汇本</w:t></w:r></w:p>
        <w:p><w:r><w:t>说明：测试词汇本</w:t></w:r></w:p>
        <w:p><w:r><w:t>阅读:文章一</w:t></w:r></w:p>
        <w:p><w:r><w:t>一、词汇</w:t></w:r></w:p>
        <w:tbl>
          <w:tr><w:tc><w:p><w:r><w:t>英文</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>中文</w:t></w:r></w:p></w:tc></w:tr>
          <w:tr><w:tc><w:p><w:r><w:t>Worldwide 1</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>全球的</w:t></w:r></w:p></w:tc></w:tr>
          <w:tr><w:tc><w:p><w:r><w:t>resignation</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>辞职</w:t></w:r></w:p></w:tc></w:tr>
        </w:tbl>
        <w:p><w:r><w:t>二、短语</w:t></w:r></w:p>
        <w:tbl>
          <w:tr><w:tc><w:p><w:r><w:t>英文</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>中文</w:t></w:r></w:p></w:tc></w:tr>
          <w:tr><w:tc><w:p><w:r><w:t>account for</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>占（比例）</w:t></w:r></w:p></w:tc></w:tr>
        </w:tbl>
        <w:p><w:r><w:t>阅读:文章二</w:t></w:r></w:p>
        <w:p><w:r><w:t>一、词汇</w:t></w:r></w:p>
        <w:tbl>
          <w:tr><w:tc><w:p><w:r><w:t>英文</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>中文</w:t></w:r></w:p></w:tc></w:tr>
          <w:tr><w:tc><w:p><w:r><w:t>worldwide</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>全世界的</w:t></w:r></w:p></w:tc></w:tr>
          <w:tr><w:tc><w:p><w:r><w:t>resignation</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>听天由命（熟词僻义）</w:t></w:r></w:p></w:tc></w:tr>
        </w:tbl>
        <w:p><w:r><w:t>二、短语</w:t></w:r></w:p>
        <w:tbl>
          <w:tr><w:tc><w:p><w:r><w:t>英文</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>中文</w:t></w:r></w:p></w:tc></w:tr>
          <w:tr><w:tc><w:p><w:r><w:t>account for</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>解释说明</w:t></w:r></w:p></w:tc></w:tr>
          <w:tr><w:tc><w:p><w:r><w:t>lead to</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>导致</w:t></w:r></w:p></w:tc></w:tr>
        </w:tbl>
      </w:body>
    </w:document>
    """
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return path


def test_clean_term_and_parse_docx(tmp_path: Path):
    assert clean_term("Worldwide 1") == "Worldwide"
    assert clean_term("Fortune 500") == "Fortune 500"
    assert clean_term("under 50") == "under 50"

    docx_path = _make_sample_docx(tmp_path / "vocab.docx")
    entries = parse_vocab_docx(docx_path)
    by_key = {e["card_key"]: e for e in entries}

    assert set(by_key.keys()) == {"worldwide", "resignation", "account for", "lead to"}
    assert by_key["worldwide"]["term"] == "worldwide"
    assert by_key["worldwide"]["freq"] == 2
    assert by_key["account for"]["kind"] == "phrase"
    assert by_key["account for"]["freq"] == 2
    assert "解释说明" in by_key["account for"]["meaning"]
    assert "听天由命" in by_key["resignation"]["meaning"]


def test_sync_preserves_progress_and_shanbay_loop(tmp_path: Path):
    reader = ReaderRepository(tmp_path / "reader.sqlite3")
    reader.create_article("阅读:文章一", "Digital ads account for half of global revenue worldwide.")
    mem = MemorizeRepository(reader.connection, reader_repo=reader)
    docx_path = _make_sample_docx(tmp_path / "vocab.docx")

    res = mem.sync_from_docx(docx_path)
    assert res["total"] == 4
    assert res["words"] == 2
    assert res["phrases"] == 2

    # Build batch includes both words and phrases together by default
    batch = mem.build_study_batch(kind="all", order_mode="freq")
    assert len(batch) == 4
    assert {c["kind"] for c in batch} == {"word", "phrase"}
    # Example sentence auto-attached from article
    acc = next(c for c in batch if c["card_key"] == "account for")
    assert "account for" in acc["example"]

    # Test Shanbay session: forgot -> requeues and needs 2 clean passes
    session = ShanbaySession(mem, batch[:2])
    c1 = session.next_card()
    r1 = session.answer("forgot")
    assert not r1["graduated"]

    c2 = session.next_card()
    r2 = session.answer("master")  # 斩
    assert r2["graduated"]
    assert r2["outcome"] == "master"

    # c1 comes back twice before graduating
    assert session.next_card()["card_key"] == c1["card_key"]
    assert not session.answer("know")["graduated"]
    assert session.next_card()["card_key"] == c1["card_key"]
    r_final = session.answer("know")
    assert r_final["graduated"]
    assert r_final["outcome"] == "forgot"
    assert session.next_card() is None

    # Re-syncing docx must preserve progress
    mem.sync_from_docx(docx_path)
    cards_after = {c["card_key"]: c for c in mem.list_cards()}
    assert cards_after[c2["card_key"]]["state"] == "mastered"
    assert cards_after[c1["card_key"]]["lapses"] == 1
    reader.connection.close()


def test_memorize_dialog_smoke(tmp_path: Path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from src.memorize_ui import MemorizeDialog

    app = QApplication.instance() or QApplication([])
    reader = ReaderRepository(tmp_path / "reader.sqlite3")
    mem = MemorizeRepository(reader.connection, reader_repo=reader)
    mem.sync_from_docx(_make_sample_docx(tmp_path / "vocab.docx"))

    spoken: list[str] = []
    dlg = MemorizeDialog(None, mem, spoken.append)
    assert dlg.start_btn.isEnabled()

    dlg.start_study()
    assert dlg.stack.currentWidget() is dlg.study_page
    assert dlg.current_card is not None

    # Test 模糊 -> 想起来了 -> 下一个
    dlg._on_shanbay_hint()
    assert dlg.phase == "hint"
    dlg._on_shanbay_prompt("vague")
    assert dlg.phase == "detail"
    dlg._on_commit_and_next()
    assert dlg.current_card is not None
    dlg.close()
    reader.connection.close()
