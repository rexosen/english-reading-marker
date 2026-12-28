"""Shanbay-style memorization UI dialog for EnglishReadingMarker."""
from __future__ import annotations

import html
from pathlib import Path
import random
import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from src.dictation import compare as compare_dictation
from src.memorize import MemorizeRepository, ShanbaySession


def _highlight_example(example: str, term: str) -> str:
    if not example:
        return ""
    safe = html.escape(example)
    probe = re.sub(r"\([^)]*\)", "", term)
    probe = re.sub(r"\b(?:sb\.?|sth\.?|one's)\b", "", probe, flags=re.IGNORECASE)
    probe = re.split(r"[…/]|(?:\.\.\.)", probe)[0].strip()
    if len(probe) < 2:
        return safe
    pattern = re.compile(r"(?<![A-Za-z])(" + re.escape(html.escape(probe)) + r")(?![A-Za-z])", re.IGNORECASE)
    return pattern.sub(
        r"<span style='background:#fde68a;color:#78350f;padding:1px 4px;border-radius:4px;font-weight:700;'>\1</span>",
        safe,
    )


class MemorizeDialog(QDialog):
    """Shanbay-style memorization hub (Dashboard -> Study Card -> Group Summary)."""

    def __init__(self, parent, repo: MemorizeRepository, speak_callback):
        super().__init__(parent)
        self.repo = repo
        self.speak_callback = speak_callback
        self.session: ShanbaySession | None = None
        self.current_card: dict | None = None
        self.phase: str = "home"  # 'home' | 'prompt' | 'hint' | 'detail' | 'summary'
        self.practice_mode: str = "shanbay"  # 'shanbay' | 'choice' | 'spell'
        self._last_pending_action: str | None = None
        self._choice_buttons: list[QPushButton] = []
        self._choice_correct_meaning: str = ""
        self._last_batch_params: dict = {}

        self.setWindowTitle("背单词 · 扇贝模式（阅读必背词汇 + 短语）")
        self.resize(820, 650)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)

        self.home_page = self._build_home_page()
        self.study_page = self._build_study_page()
        self.summary_page = self._build_summary_page()

        self.stack.addWidget(self.home_page)
        self.stack.addWidget(self.study_page)
        self.stack.addWidget(self.summary_page)

        self._bind_shortcuts()

        # Auto-sync on first open if database has no memorize cards yet and default docx exists
        summary = self.repo.dashboard_summary()
        default_path = Path(summary["source_docx_path"])
        if summary["total"] == 0 and default_path.exists():
            try:
                self.repo.sync_from_docx(default_path)
            except Exception:
                pass

        self.refresh_dashboard()

    # ------------------------------------------------------------------ Home UI
    def _build_home_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        # Header
        top = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title = QLabel("阅读必背词汇 · 扇贝式背诵")
        title.setStyleSheet("font-size:18pt;font-weight:700;")
        self.subtitle_label = QLabel("词汇 + 短语一起背，自动保留熟词僻义与真题原句")
        self.subtitle_label.setObjectName("muted")
        title_box.addWidget(title)
        title_box.addWidget(self.subtitle_label)
        top.addLayout(title_box, 1)

        self.streak_badge = QLabel("已坚持 0 天")
        self.streak_badge.setStyleSheet(
            "background:#fef3c7;color:#92400e;border-radius:12px;padding:6px 12px;font-weight:700;"
        )
        top.addWidget(self.streak_badge)

        sync_btn = QPushButton("同步词汇本")
        sync_btn.setToolTip("增量导入《阅读必背词汇本.docx》，保留全部背诵进度")
        sync_btn.clicked.connect(self.sync_docx)
        top.addWidget(sync_btn)

        settings_btn = QPushButton("计划设置")
        settings_btn.clicked.connect(self.open_settings)
        top.addWidget(settings_btn)
        layout.addLayout(top)

        # Today's KPI cards (Shanbay-style two big counters)
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(12)

        self.new_kpi_num, new_card = self._make_kpi_card("今日待新学", "0", "#0f766e")
        self.review_kpi_num, review_card = self._make_kpi_card("今日待复习", "0", "#1d4ed8")
        self.done_kpi_num, done_card = self._make_kpi_card("今日已完成", "0", "#15803d")
        self.leech_kpi_num, leech_card = self._make_kpi_card("顽固词", "0", "#b91c1c")

        for card in (new_card, review_card, done_card, leech_card):
            kpi_row.addWidget(card, 1)
        layout.addLayout(kpi_row)

        # Overall book progress panel
        prog_frame = QFrame()
        prog_frame.setObjectName("panel")
        prog_layout = QVBoxLayout(prog_frame)
        prog_layout.setContentsMargins(16, 12, 16, 12)
        prog_layout.setSpacing(6)
        self.book_progress_label = QLabel()
        self.book_progress_label.setStyleSheet("font-weight:600;")
        self.book_progress_bar = QProgressBar()
        self.book_progress_bar.setTextVisible(False)
        self.book_progress_bar.setFixedHeight(10)
        self.book_detail_label = QLabel()
        self.book_detail_label.setObjectName("muted")
        prog_layout.addWidget(self.book_progress_label)
        prog_layout.addWidget(self.book_progress_bar)
        prog_layout.addWidget(self.book_detail_label)
        layout.addWidget(prog_frame)

        # Filters & Mode panel
        filter_frame = QFrame()
        filter_frame.setObjectName("panel")
        filter_layout = QVBoxLayout(filter_frame)
        filter_layout.setContentsMargins(16, 12, 16, 12)
        filter_layout.setSpacing(10)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel("背诵范围"))
        self.kind_combo = QComboBox()
        self.kind_combo.addItem("全部一起背（词汇 + 短语）", "all")
        self.kind_combo.addItem("仅背词汇", "word")
        self.kind_combo.addItem("仅背短语", "phrase")
        self.kind_combo.addItem("顽固词专项（连错≥3次）", "leech")
        self.kind_combo.currentIndexChanged.connect(self.refresh_dashboard)
        row1.addWidget(self.kind_combo, 1)

        row1.addWidget(QLabel("练习模式"))
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("扇贝标准（认识 / 模糊 / 不认识）", "shanbay")
        self.mode_combo.addItem("四选一速认（看英选义）", "choice")
        self.mode_combo.addItem("看中拼写（巩固拼写）", "spell")
        row1.addWidget(self.mode_combo, 1)
        filter_layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("按文章筛选"))
        self.source_combo = QComboBox()
        self.source_combo.addItem("全部文章", "all")
        self.source_combo.currentIndexChanged.connect(self.refresh_dashboard)
        row2.addWidget(self.source_combo, 2)

        row2.addWidget(QLabel("出词顺序"))
        self.order_combo = QComboBox()
        self.order_combo.addItem("真题高频优先", "freq")
        self.order_combo.addItem("按词汇本顺序", "article")
        self.order_combo.addItem("随机乱序", "random")
        row2.addWidget(self.order_combo, 1)
        filter_layout.addLayout(row2)
        layout.addWidget(filter_frame)

        layout.addStretch(1)

        # Bottom CTA bar
        cta = QHBoxLayout()
        cta.setSpacing(10)

        browse_btn = QPushButton("词表管理")
        browse_btn.clicked.connect(self.open_word_browser)
        cta.addWidget(browse_btn)

        review_only_btn = QPushButton("仅清复习")
        review_only_btn.clicked.connect(lambda: self.start_study(review_only=True))
        cta.addWidget(review_only_btn)

        self.start_btn = QPushButton("开始今日背诵")
        self.start_btn.setObjectName("primaryButton")
        self.start_btn.setMinimumHeight(46)
        self.start_btn.setStyleSheet(
            "QPushButton { background:#10b981; color:white; font-size:13pt; font-weight:700; "
            "border-radius:10px; padding:8px 24px; } "
            "QPushButton:hover { background:#059669; } "
            "QPushButton:disabled { background:#9ca3af; }"
        )
        self.start_btn.clicked.connect(lambda: self.start_study(review_only=False))
        cta.addWidget(self.start_btn, 2)
        layout.addLayout(cta)

        return page

    def _make_kpi_card(self, label_text: str, value_text: str, accent: str) -> tuple[QLabel, QFrame]:
        frame = QFrame()
        frame.setObjectName("panel")
        v = QVBoxLayout(frame)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(4)
        num = QLabel(value_text)
        num.setAlignment(Qt.AlignmentFlag.AlignCenter)
        num.setStyleSheet(f"font-size:24pt;font-weight:800;color:{accent};")
        lbl = QLabel(label_text)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setObjectName("muted")
        v.addWidget(num)
        v.addWidget(lbl)
        return num, frame

    # ------------------------------------------------------------------ Study UI
    def _build_study_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # Top bar
        top = QHBoxLayout()
        back_btn = QPushButton("← 返回首页")
        back_btn.clicked.connect(self._back_to_home)
        top.addWidget(back_btn)

        self.session_progress = QProgressBar()
        self.session_progress.setTextVisible(False)
        self.session_progress.setFixedHeight(8)
        top.addWidget(self.session_progress, 1)

        self.session_status = QLabel("0 / 10")
        self.session_status.setObjectName("muted")
        top.addWidget(self.session_status)
        layout.addLayout(top)

        # Main flashcard panel
        card = QFrame()
        card.setObjectName("panel")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(24, 20, 24, 20)
        card_layout.setSpacing(10)

        # Badge row
        badge_row = QHBoxLayout()
        self.card_badges = QLabel()
        self.card_badges.setTextFormat(Qt.TextFormat.RichText)
        badge_row.addWidget(self.card_badges, 1)
        self.pronounce_btn = QPushButton("▶ 发音 (R)")
        self.pronounce_btn.clicked.connect(self._pronounce_current)
        badge_row.addWidget(self.pronounce_btn)
        card_layout.addLayout(badge_row)

        # Term & Phonetic
        self.term_label = QLabel()
        self.term_label.setWordWrap(True)
        self.term_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.term_label.setStyleSheet("font-size:26pt;font-weight:800;padding-top:6px;")
        card_layout.addWidget(self.term_label)

        self.phonetic_label = QLabel()
        self.phonetic_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.phonetic_label.setObjectName("muted")
        self.phonetic_label.setStyleSheet("font-size:12pt;")
        card_layout.addWidget(self.phonetic_label)

        # Dynamic body area (hint / detail / example)
        self.detail_browser = QTextBrowser()
        self.detail_browser.setStyleSheet("border:0;background:transparent;padding:4px 0;")
        card_layout.addWidget(self.detail_browser, 1)

        # 4-choice container (shown only in choice mode)
        self.choice_box = QWidget()
        choice_layout = QVBoxLayout(self.choice_box)
        choice_layout.setContentsMargins(0, 4, 0, 4)
        choice_layout.setSpacing(8)
        self._choice_buttons = []
        for idx in range(4):
            btn = QPushButton()
            btn.setMinimumHeight(40)
            btn.setStyleSheet("text-align:left;padding:8px 14px;font-size:11pt;")
            btn.clicked.connect(lambda _checked=False, i=idx: self._on_choice_clicked(i))
            choice_layout.addWidget(btn)
            self._choice_buttons.append(btn)
        self.choice_box.hide()
        card_layout.addWidget(self.choice_box)

        # Spelling container (shown only in spell mode)
        self.spell_box = QWidget()
        spell_layout = QHBoxLayout(self.spell_box)
        spell_layout.setContentsMargins(0, 4, 0, 4)
        spell_layout.setSpacing(8)
        self.spell_input = QLineEdit()
        self.spell_input.setPlaceholderText("输入对应的英文单词或短语，按 Enter 提交…")
        self.spell_input.setMinimumHeight(38)
        self.spell_input.setStyleSheet("font-size:13pt;padding:4px 10px;")
        self.spell_input.returnPressed.connect(self._on_spell_submit)
        spell_submit = QPushButton("检查拼写")
        spell_submit.setObjectName("primaryButton")
        spell_submit.setMinimumHeight(38)
        spell_submit.clicked.connect(self._on_spell_submit)
        spell_hint = QPushButton("提示首字母")
        spell_hint.setMinimumHeight(38)
        spell_hint.clicked.connect(self._on_spell_hint)
        spell_layout.addWidget(self.spell_input, 1)
        spell_layout.addWidget(spell_hint)
        spell_layout.addWidget(spell_submit)
        self.spell_box.hide()
        card_layout.addWidget(self.spell_box)

        layout.addWidget(card, 1)

        # Bottom action stack (3 states: prompt / hint / detail)
        self.action_stack = QStackedWidget()
        self.action_stack.setFixedHeight(54)

        # State 0: Prompt buttons (认识 / 模糊 / 不认识 / 斩)
        p0 = QWidget()
        l0 = QHBoxLayout(p0)
        l0.setContentsMargins(0, 0, 0, 0)
        l0.setSpacing(10)
        self.btn_know = QPushButton("1 认识")
        self.btn_know.setMinimumHeight(44)
        self.btn_know.setStyleSheet(
            "QPushButton { background:#10b981;color:white;font-weight:700;font-size:11.5pt;border-radius:8px; } "
            "QPushButton:hover { background:#059669; }"
        )
        self.btn_know.clicked.connect(lambda: self._on_shanbay_prompt("know"))

        self.btn_vague = QPushButton("2 模糊（看例句提示）")
        self.btn_vague.setMinimumHeight(44)
        self.btn_vague.setStyleSheet(
            "QPushButton { background:#f59e0b;color:white;font-weight:700;font-size:11.5pt;border-radius:8px; } "
            "QPushButton:hover { background:#d97706; }"
        )
        self.btn_vague.clicked.connect(self._on_shanbay_hint)

        self.btn_forgot = QPushButton("3 不认识")
        self.btn_forgot.setMinimumHeight(44)
        self.btn_forgot.setStyleSheet(
            "QPushButton { background:#ef4444;color:white;font-weight:700;font-size:11.5pt;border-radius:8px; } "
            "QPushButton:hover { background:#dc2626; }"
        )
        self.btn_forgot.clicked.connect(lambda: self._on_shanbay_prompt("forgot"))

        self.btn_master = QPushButton("斩 (D)")
        self.btn_master.setToolTip("太简单，标记为已掌握，不再出现")
        self.btn_master.setMinimumHeight(44)
        self.btn_master.clicked.connect(self._on_master_current)

        l0.addWidget(self.btn_know, 2)
        l0.addWidget(self.btn_vague, 2)
        l0.addWidget(self.btn_forgot, 2)
        l0.addWidget(self.btn_master, 1)
        self.action_stack.addWidget(p0)

        # State 1: Hint follow-up (想起来了 / 还是不认识)
        p1 = QWidget()
        l1 = QHBoxLayout(p1)
        l1.setContentsMargins(0, 0, 0, 0)
        l1.setSpacing(10)
        btn_recall = QPushButton("1 想起来了（本组再考一次）")
        btn_recall.setMinimumHeight(44)
        btn_recall.setStyleSheet(
            "QPushButton { background:#10b981;color:white;font-weight:700;font-size:11.5pt;border-radius:8px; }"
        )
        btn_recall.clicked.connect(lambda: self._on_shanbay_prompt("vague"))
        btn_still_forgot = QPushButton("3 还是不认识（看详解）")
        btn_still_forgot.setMinimumHeight(44)
        btn_still_forgot.setStyleSheet(
            "QPushButton { background:#ef4444;color:white;font-weight:700;font-size:11.5pt;border-radius:8px; }"
        )
        btn_still_forgot.clicked.connect(lambda: self._on_shanbay_prompt("forgot"))
        l1.addWidget(btn_recall, 1)
        l1.addWidget(btn_still_forgot, 1)
        self.action_stack.addWidget(p1)

        # State 2: Detail confirmation (下一个 / 点错了记错了 / 斩)
        p2 = QWidget()
        l2 = QHBoxLayout(p2)
        l2.setContentsMargins(0, 0, 0, 0)
        l2.setSpacing(10)
        self.btn_oops = QPushButton("记错了，回炉重背 (3)")
        self.btn_oops.setMinimumHeight(44)
        self.btn_oops.clicked.connect(self._on_oops_forgot)
        self.btn_next = QPushButton("下一个 (Space)")
        self.btn_next.setMinimumHeight(44)
        self.btn_next.setStyleSheet(
            "QPushButton { background:#2563eb;color:white;font-weight:700;font-size:12pt;border-radius:8px; } "
            "QPushButton:hover { background:#1d4ed8; }"
        )
        self.btn_next.clicked.connect(self._on_commit_and_next)
        btn_master2 = QPushButton("斩 (D)")
        btn_master2.setMinimumHeight(44)
        btn_master2.clicked.connect(self._on_master_current)
        l2.addWidget(self.btn_oops, 1)
        l2.addWidget(self.btn_next, 3)
        l2.addWidget(btn_master2, 1)
        self.action_stack.addWidget(p2)

        layout.addWidget(self.action_stack)
        return page

    # ---------------------------------------------------------------- Summary UI
    def _build_summary_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self.summary_title = QLabel("本组过关完成！")
        self.summary_title.setStyleSheet("font-size:18pt;font-weight:800;color:#059669;")
        self.summary_subtitle = QLabel()
        self.summary_subtitle.setObjectName("muted")
        layout.addWidget(self.summary_title)
        layout.addWidget(self.summary_subtitle)

        self.summary_list = QListWidget()
        self.summary_list.itemClicked.connect(self._speak_summary_item)
        layout.addWidget(self.summary_list, 1)

        tip = QLabel("提示：点击列表中任意词条可听发音。")
        tip.setObjectName("muted")
        layout.addWidget(tip)

        row = QHBoxLayout()
        home_btn = QPushButton("返回首页")
        home_btn.setMinimumHeight(42)
        home_btn.clicked.connect(self._back_to_home)
        self.next_group_btn = QPushButton("继续下一组 (Enter)")
        self.next_group_btn.setMinimumHeight(42)
        self.next_group_btn.setStyleSheet(
            "QPushButton { background:#10b981;color:white;font-weight:700;font-size:12pt;border-radius:8px; }"
        )
        self.next_group_btn.clicked.connect(self._continue_next_group)
        row.addWidget(home_btn, 1)
        row.addWidget(self.next_group_btn, 2)
        layout.addLayout(row)
        return page

    # --------------------------------------------------------------- Shortcuts
    def _bind_shortcuts(self) -> None:
        QShortcut(QKeySequence("R"), self, self._pronounce_current)
        QShortcut(QKeySequence("1"), self, self._shortcut_1)
        QShortcut(QKeySequence("2"), self, self._shortcut_2)
        QShortcut(QKeySequence("3"), self, self._shortcut_3)
        QShortcut(QKeySequence("D"), self, self._shortcut_master)
        QShortcut(QKeySequence("Space"), self, self._shortcut_space)

    def _shortcut_1(self) -> None:
        if self.stack.currentWidget() is not self.study_page or self.practice_mode == "spell":
            return
        if self.practice_mode == "choice" and self.phase == "prompt":
            self._on_choice_clicked(0)
        elif self.phase == "prompt":
            self._on_shanbay_prompt("know")
        elif self.phase == "hint":
            self._on_shanbay_prompt("vague")

    def _shortcut_2(self) -> None:
        if self.stack.currentWidget() is not self.study_page or self.practice_mode == "spell":
            return
        if self.practice_mode == "choice" and self.phase == "prompt":
            self._on_choice_clicked(1)
        elif self.phase == "prompt":
            self._on_shanbay_hint()

    def _shortcut_3(self) -> None:
        if self.stack.currentWidget() is not self.study_page or self.practice_mode == "spell":
            return
        if self.practice_mode == "choice" and self.phase == "prompt":
            self._on_choice_clicked(2)
        elif self.phase in ("prompt", "hint"):
            self._on_shanbay_prompt("forgot")
        elif self.phase == "detail":
            self._on_oops_forgot()

    def _shortcut_master(self) -> None:
        if self.stack.currentWidget() is self.study_page and self.practice_mode != "spell" and self.phase in ("prompt", "detail"):
            self._on_master_current()

    def _shortcut_space(self) -> None:
        if self.stack.currentWidget() is self.study_page and self.phase == "detail":
            self._on_commit_and_next()
        elif self.stack.currentWidget() is self.summary_page:
            self._continue_next_group()

    # ------------------------------------------------------------- Dashboard
    def refresh_dashboard(self) -> None:
        # Refresh article source filter without losing selection
        current_source = self.source_combo.currentData() or "all"
        self.source_combo.blockSignals(True)
        self.source_combo.clear()
        self.source_combo.addItem("全部文章（跨篇去重）", "all")
        for src_name, cnt in self.repo.list_sources():
            self.source_combo.addItem(f"{src_name}（{cnt}）", src_name)
        idx = self.source_combo.findData(current_source)
        self.source_combo.setCurrentIndex(max(0, idx))
        self.source_combo.blockSignals(False)

        kind_val = self.kind_combo.currentData() or "all"
        query_kind = kind_val if kind_val in ("word", "phrase") else "all"
        source_val = self.source_combo.currentData() or "all"
        summary = self.repo.dashboard_summary(kind=query_kind, source=source_val)

        self.new_kpi_num.setText(str(summary["today_new_todo"]))
        self.review_kpi_num.setText(str(summary["today_review_todo"]))
        self.done_kpi_num.setText(str(summary["today_new_done"] + summary["today_review_done"]))
        self.leech_kpi_num.setText(str(summary["leech"]))
        self.streak_badge.setText(
            f"已坚持 {summary['streak']} 天" + (" · 今日已打卡" if summary["checked_in"] else "")
        )

        learned = summary["total"] - summary["new_pool"]
        self.book_progress_bar.setRange(0, max(1, summary["total"]))
        self.book_progress_bar.setValue(learned)
        self.book_progress_label.setText(
            f"词库总进度：已学 {learned} / {summary['total']}（词汇 {summary['words_total']} + 短语 {summary['phrases_total']} · 已掌握 {summary['mastered']}）"
        )
        sync_note = f"上次同步：{summary['last_sync_at'][:16].replace('T', ' ')}" if summary["last_sync_at"] else "尚未同步词汇本"
        self.book_detail_label.setText(
            f"每日计划：新词 {summary['daily_new_limit']} · 复习上限 {summary['daily_review_limit']} · {sync_note}"
        )

        settings = self.repo.get_settings()
        order_idx = self.order_combo.findData(settings["order_mode"])
        if order_idx >= 0:
            self.order_combo.setCurrentIndex(order_idx)

        todo_total = summary["today_new_todo"] + summary["today_review_todo"]
        if summary["total"] == 0:
            self.start_btn.setText("请先点击右上角「同步词汇本」")
            self.start_btn.setEnabled(False)
        elif kind_val == "leech":
            self.start_btn.setText(f"开始攻克顽固词（{summary['leech']}）")
            self.start_btn.setEnabled(summary["leech"] > 0)
        elif todo_total > 0:
            group_n = min(todo_total, int(settings["group_size"]))
            self.start_btn.setText(f"开始今日背诵（本组 {group_n} 条）")
            self.start_btn.setEnabled(True)
        else:
            self.start_btn.setText("今日任务已完成 · 再加练一组")
            self.start_btn.setEnabled(summary["new_pool"] > 0 or summary["due_reviews"] > 0)

    def sync_docx(self) -> None:
        settings = self.repo.get_settings()
        path = Path(settings["source_docx_path"])
        if not path.exists():
            chosen, _ = QFileDialog.getOpenFileName(
                self, "选择《阅读必背词汇本.docx》", str(Path.home() / "Desktop"), "Word 文档 (*.docx)"
            )
            if not chosen:
                return
            path = Path(chosen)
        try:
            result = self.repo.sync_from_docx(path)
        except Exception as exc:
            QMessageBox.warning(self, "同步失败", f"无法读取词汇本：{exc}")
            return
        self.refresh_dashboard()
        QMessageBox.information(
            self,
            "词汇本同步完成",
            f"已同步：{Path(result['path']).name}\n"
            f"去重后共 {result['total']} 条（词汇 {result['words']} + 短语 {result['phrases']}）\n"
            f"本次新增 {result['added']} 条，更新 {result['updated']} 条（原有记忆进度全部保留）。",
        )

    # ------------------------------------------------------------ Study Session
    def start_study(self, *, review_only: bool = False, ignore_daily_limit: bool = False) -> None:
        kind_val = self.kind_combo.currentData() or "all"
        leech_only = kind_val == "leech"
        query_kind = kind_val if kind_val in ("word", "phrase") else "all"
        source_val = self.source_combo.currentData() or "all"
        order_val = self.order_combo.currentData() or "freq"
        self.practice_mode = self.mode_combo.currentData() or "shanbay"
        self.repo.update_settings(order_mode=order_val)

        # If today's quota is already done and user clicked "再加练一组", allow extra batch
        summary = self.repo.dashboard_summary(kind=query_kind, source=source_val)
        if not review_only and not leech_only and (summary["today_new_todo"] + summary["today_review_todo"]) == 0:
            ignore_daily_limit = True

        self._last_batch_params = {
            "kind": query_kind,
            "source": source_val,
            "leech_only": leech_only,
            "review_only": review_only,
            "ignore_daily_limit": ignore_daily_limit,
            "order_mode": order_val,
        }

        cards = self.repo.build_study_batch(**self._last_batch_params)
        if not cards:
            QMessageBox.information(self, "暂无待背词条", "当前筛选条件下没有可背诵的新词或到期复习词。")
            return

        self.session = ShanbaySession(self.repo, cards)
        self.stack.setCurrentWidget(self.study_page)
        self._load_next_card()

    def _continue_next_group(self) -> None:
        if not self._last_batch_params:
            self._back_to_home()
            return
        cards = self.repo.build_study_batch(**self._last_batch_params)
        if not cards:
            # Offer extra practice if daily limit reached
            params = {**self._last_batch_params, "ignore_daily_limit": True}
            cards = self.repo.build_study_batch(**params)
            if not cards:
                QMessageBox.information(self, "全部学完", "当前范围的词条已经全部学完啦！")
                self._back_to_home()
                return
        self.session = ShanbaySession(self.repo, cards)
        self.stack.setCurrentWidget(self.study_page)
        self._load_next_card()

    def _back_to_home(self) -> None:
        self.phase = "home"
        self.stack.setCurrentWidget(self.home_page)
        self.refresh_dashboard()

    def _load_next_card(self) -> None:
        assert self.session is not None
        card = self.session.next_card()
        self.current_card = card
        self._last_pending_action = None

        self.session_progress.setRange(0, max(1, self.session.total_cards))
        self.session_progress.setValue(self.session.done_count)
        self.session_status.setText(
            f"本组已过 {self.session.done_count} / {self.session.total_cards} · 剩余 {self.session.remaining_count}"
        )

        if card is None:
            self._show_summary()
            return

        self.phase = "prompt"
        self._render_badges(card)
        self.choice_box.hide()
        self.spell_box.hide()
        self.detail_browser.clear()

        settings = self.repo.get_settings()

        if self.practice_mode == "spell":
            self.term_label.setText(card["meaning"])
            self.phonetic_label.setText(f"/{card['phonetic']}/" if card.get("phonetic") else "听音或根据中文拼写英文")
            self.spell_input.clear()
            self.spell_box.show()
            self.spell_input.setFocus()
            self.action_stack.hide()
        else:
            self.term_label.setText(card["term"])
            self.phonetic_label.setText(f"/{card['phonetic']}/" if card.get("phonetic") else "")
            if self.practice_mode == "choice":
                self._setup_choices(card)
                self.choice_box.show()
                self.action_stack.hide()
            else:
                self.detail_browser.setHtml(
                    "<p style='color:#6b7280;text-align:center;margin-top:30px;'>"
                    "先在心里回想中文释义，再点下方按钮（快捷键 1 / 2 / 3）</p>"
                )
                self.action_stack.show()
                self.action_stack.setCurrentIndex(0)

        if settings.get("auto_pronounce", True):
            self._pronounce_current()

    def _render_badges(self, card: dict) -> None:
        tags: list[str] = []
        if card["kind"] == "phrase":
            tags.append("<span style='background:#e0e7ff;color:#3730a3;padding:2px 8px;border-radius:6px;'>短语</span>")
        else:
            tags.append("<span style='background:#dcfce7;color:#166534;padding:2px 8px;border-radius:6px;'>词汇</span>")

        if self.session and self.session.current and self.session.current.attempts > 0:
            tags.append("<span style='background:#fee2e2;color:#991b1b;padding:2px 8px;border-radius:6px;'>组内回炉</span>")
        elif card["state"] == "new":
            tags.append("<span style='background:#dbeafe;color:#1e40af;padding:2px 8px;border-radius:6px;'>新词</span>")
        else:
            tags.append("<span style='background:#fef3c7;color:#92400e;padding:2px 8px;border-radius:6px;'>复习</span>")

        if int(card.get("freq", 1)) >= 2:
            tags.append(
                f"<span style='background:#fce7f3;color:#9d174d;padding:2px 8px;border-radius:6px;'>跨篇高频 ×{card['freq']}</span>"
            )
        if card.get("is_leech"):
            tags.append("<span style='background:#fecaca;color:#7f1d1d;padding:2px 8px;border-radius:6px;'>顽固词</span>")
        self.card_badges.setText(" ".join(tags))

    def _pronounce_current(self) -> None:
        if self.current_card and self.speak_callback:
            # Strip placeholder brackets for cleaner TTS pronunciation
            text = re.sub(r"\([^)]*\)", "", self.current_card["term"]).replace("…", " ").replace("...", " ").strip()
            if text:
                self.speak_callback(text)

    # ---- Shanbay Standard Flow ----
    def _on_shanbay_hint(self) -> None:
        if not self.current_card or self.phase != "prompt":
            return
        self.phase = "hint"
        card = self.current_card
        parts = ["<div style='margin-top:12px;'>"]
        if card.get("example"):
            parts.append(
                "<p style='font-size:11pt;color:#6b7280;margin-bottom:4px;'><b>真题例句提示：</b></p>"
                f"<p style='font-size:13pt;line-height:1.6;'>{_highlight_example(card['example'], card['term'])}</p>"
            )
        else:
            # Fallback hint: article source + first few chars of meaning
            sources = "、".join(card.get("sources", [])[:2]) or "阅读必背词汇本"
            meaning = card["meaning"]
            masked = meaning[:2] + "……" if len(meaning) > 3 else "（请回想释义）"
            parts.append(
                f"<p style='font-size:12pt;color:#6b7280;'><b>出处提示：</b>{html.escape(sources)}</p>"
                f"<p style='font-size:13pt;'><b>释义开头：</b>{html.escape(masked)}</p>"
            )
        parts.append("</div>")
        self.detail_browser.setHtml("".join(parts))
        self.action_stack.setCurrentIndex(1)
        self._pronounce_current()

    def _on_shanbay_prompt(self, action: str) -> None:
        if not self.current_card:
            return
        self._last_pending_action = action
        self._show_detail(action)

    def _show_detail(self, pending_action: str, extra_banner: str = "") -> None:
        assert self.current_card is not None
        card = self.current_card
        self.phase = "detail"
        self.choice_box.hide()
        self.spell_box.hide()

        # Always show English term on detail view (important for spell mode)
        self.term_label.setText(card["term"])
        self.phonetic_label.setText(f"/{card['phonetic']}/" if card.get("phonetic") else "")

        status_hint = {
            "know": "<span style='color:#059669;font-weight:700;'>✓ 已认识 — 点击「下一个」继续</span>",
            "vague": "<span style='color:#d97706;font-weight:700;'>◐ 模糊 — 本组稍后再巩固一次</span>",
            "forgot": "<span style='color:#dc2626;font-weight:700;'>✗ 不认识 — 本组稍后回炉重考</span>",
        }.get(pending_action, "")

        sources_text = " / ".join(card.get("sources", [])[:3])
        if len(card.get("sources", [])) > 3:
            sources_text += f" 等 {len(card['sources'])} 篇"

        html_parts = []
        if extra_banner:
            html_parts.append(f"<p style='margin-bottom:8px;'>{extra_banner}</p>")
        if status_hint:
            html_parts.append(f"<p style='margin-bottom:8px;'>{status_hint}</p>")
        html_parts.append(
            f"<div style='font-size:15pt;font-weight:700;padding:10px 14px;"
            f"background:rgba(16,185,129,0.10);border-left:4px solid #10b981;border-radius:6px;margin-bottom:10px;'>"
            f"{html.escape(card['meaning'])}</div>"
        )
        if card.get("example"):
            html_parts.append(
                "<p style='font-size:10.5pt;color:#6b7280;margin:6px 0 2px;'><b>真题原句：</b></p>"
                f"<p style='font-size:12pt;line-height:1.6;margin:0 0 8px;'>{_highlight_example(card['example'], card['term'])}</p>"
            )
        if sources_text:
            html_parts.append(
                f"<p style='font-size:10pt;color:#6b7280;'><b>出处：</b>{html.escape(sources_text)}</p>"
            )
        self.detail_browser.setHtml("".join(html_parts))
        self.btn_oops.setVisible(pending_action == "know")
        self.action_stack.show()
        self.action_stack.setCurrentIndex(2)
        self.btn_next.setFocus()

    def _on_oops_forgot(self) -> None:
        if self.phase == "detail" and self.current_card:
            self._last_pending_action = "forgot"
            self._show_detail("forgot", extra_banner="<span style='color:#dc2626;'>已转为不认识，稍后本组回炉。</span>")

    def _on_commit_and_next(self) -> None:
        if not self.session or not self.current_card or self.phase != "detail":
            return
        action = self._last_pending_action or "know"
        self.session.answer(action)
        self._load_next_card()

    def _on_master_current(self) -> None:
        if not self.session or not self.current_card:
            return
        self.session.answer("master")
        self._load_next_card()

    # ---- 4-Choice Mode ----
    def _setup_choices(self, card: dict) -> None:
        self._choice_correct_meaning = card["meaning"]
        distractors = self.repo.distractor_meanings(card, count=3)
        options = [card["meaning"], *distractors]
        random.shuffle(options)
        for i, btn in enumerate(self._choice_buttons):
            if i < len(options):
                btn.setText(f"{i + 1}.  {options[i]}")
                btn.setProperty("meaning", options[i])
                btn.setVisible(True)
            else:
                btn.setVisible(False)

    def _on_choice_clicked(self, idx: int) -> None:
        if self.phase != "prompt" or not self.current_card or idx >= len(self._choice_buttons):
            return
        chosen = self._choice_buttons[idx].property("meaning")
        if chosen == self._choice_correct_meaning:
            self._last_pending_action = "know"
            self._show_detail("know", extra_banner="<span style='color:#059669;font-weight:700;'>回答正确！</span>")
        else:
            self._last_pending_action = "forgot"
            self._show_detail(
                "forgot",
                extra_banner=f"<span style='color:#dc2626;font-weight:700;'>选错了（你选了：{html.escape(str(chosen))}）</span>",
            )

    # ---- Spelling Mode ----
    def _on_spell_hint(self) -> None:
        if not self.current_card:
            return
        term = self.current_card["term"]
        hint = " ".join(w[0] + "_" * max(1, len(w) - 1) for w in term.split())
        self.detail_browser.setHtml(f"<p style='text-align:center;font-size:13pt;color:#d97706;'>首字母提示：{html.escape(hint)}</p>")

    def _on_spell_submit(self) -> None:
        if self.phase != "prompt" or not self.current_card:
            return
        typed = self.spell_input.text().strip()
        expected = self.current_card["term"]
        diff = compare_dictation(expected, typed)
        if diff["accuracy"] >= 1.0 and not diff["extra"]:
            self._last_pending_action = "know"
            self._show_detail("know", extra_banner="<span style='color:#059669;font-weight:700;'>拼写完全正确！</span>")
        else:
            self._last_pending_action = "forgot"
            self._show_detail(
                "forgot",
                extra_banner=f"<span style='color:#dc2626;font-weight:700;'>拼写有误（你的输入：{html.escape(typed or '空')}）</span>",
            )

    # ---- Summary Page ----
    def _show_summary(self) -> None:
        assert self.session is not None
        self.phase = "summary"
        self.summary_list.clear()

        outcome_labels = {
            "know": "✓ 一次过",
            "vague": "◐ 模糊巩固",
            "forgot": "✗ 回炉过关",
            "master": "★ 已斩",
        }
        for item in self.session.graduated:
            tag = outcome_labels.get(item.get("session_outcome", "know"), "✓")
            row_text = f"{tag}   {item['term']}   —   {item['meaning']}"
            lw = QListWidgetItem(row_text)
            lw.setData(Qt.ItemDataRole.UserRole, item["term"])
            self.summary_list.addItem(lw)

        summary = self.repo.dashboard_summary()
        todo_left = summary["today_new_todo"] + summary["today_review_todo"]
        if todo_left == 0 and not summary["checked_in"]:
            self.repo.mark_checked_in()
            self.summary_title.setText("🎉 今日背诵目标已达成，打卡成功！")
            self.summary_subtitle.setText(
                f"本组完成 {len(self.session.graduated)} 条 · 今日累计 {summary['today_new_done'] + summary['today_review_done']} 条 · 连续坚持 {self.repo.streak_days()} 天"
            )
            self.next_group_btn.setText("再加练一组 (Enter)")
        else:
            self.summary_title.setText(f"本组过关！已完成 {len(self.session.graduated)} 条")
            self.summary_subtitle.setText(
                f"今日还剩新学 {summary['today_new_todo']} 条 · 待复习 {summary['today_review_todo']} 条"
            )
            self.next_group_btn.setText("继续下一组 (Enter)")

        self.stack.setCurrentWidget(self.summary_page)
        self.next_group_btn.setFocus()

    def _speak_summary_item(self, item: QListWidgetItem) -> None:
        term = item.data(Qt.ItemDataRole.UserRole)
        if term and self.speak_callback:
            self.speak_callback(term)

    # -------------------------------------------------------- Settings & Browser
    def open_settings(self) -> None:
        settings = self.repo.get_settings()
        dlg = QDialog(self)
        dlg.setWindowTitle("背单词计划设置")
        dlg.resize(480, 290)
        layout = QVBoxLayout(dlg)
        layout.setSpacing(10)

        r1 = QHBoxLayout()
        r1.addWidget(QLabel("每日新词目标"))
        new_spin = QSpinBox()
        new_spin.setRange(5, 200)
        new_spin.setValue(int(settings["daily_new_limit"]))
        r1.addWidget(new_spin)
        layout.addLayout(r1)

        r2 = QHBoxLayout()
        r2.addWidget(QLabel("每日复习上限"))
        rev_spin = QSpinBox()
        rev_spin.setRange(10, 500)
        rev_spin.setValue(int(settings["daily_review_limit"]))
        r2.addWidget(rev_spin)
        layout.addLayout(r2)

        r3 = QHBoxLayout()
        r3.addWidget(QLabel("每组过关词数"))
        grp_spin = QSpinBox()
        grp_spin.setRange(5, 30)
        grp_spin.setValue(int(settings["group_size"]))
        r3.addWidget(grp_spin)
        layout.addLayout(r3)

        auto_pron = QCheckBox("切到新词时自动播放发音")
        auto_pron.setChecked(bool(settings["auto_pronounce"]))
        layout.addWidget(auto_pron)

        path_row = QHBoxLayout()
        path_edit = QLineEdit(str(settings["source_docx_path"]))
        browse = QPushButton("选择词汇本…")
        def pick():
            chosen, _ = QFileDialog.getOpenFileName(dlg, "选择词汇本 .docx", str(Path.home() / "Desktop"), "Word 文档 (*.docx)")
            if chosen:
                path_edit.setText(chosen)
        browse.clicked.connect(pick)
        path_row.addWidget(path_edit, 1)
        path_row.addWidget(browse)
        layout.addLayout(path_row)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(dlg.reject)
        save = QPushButton("保存")
        save.setObjectName("primaryButton")
        def do_save():
            self.repo.update_settings(
                daily_new_limit=new_spin.value(),
                daily_review_limit=rev_spin.value(),
                group_size=grp_spin.value(),
                auto_pronounce=auto_pron.isChecked(),
                source_docx_path=path_edit.text().strip() or settings["source_docx_path"],
            )
            dlg.accept()
        save.clicked.connect(do_save)
        btns.addWidget(cancel)
        btns.addWidget(save)
        layout.addLayout(btns)

        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.refresh_dashboard()

    def open_word_browser(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("阅读必背词库管理（词汇 + 短语）")
        dlg.resize(740, 540)
        layout = QVBoxLayout(dlg)

        top = QHBoxLayout()
        search = QLineEdit()
        search.setPlaceholderText("搜索英文、中文或文章出处…")
        state_filter = QComboBox()
        state_filter.addItem("全部状态", "all")
        state_filter.addItem("未学新词", "new")
        state_filter.addItem("复习中", "review")
        state_filter.addItem("顽固词", "leech")
        state_filter.addItem("已斩/已掌握", "mastered")
        top.addWidget(search, 2)
        top.addWidget(state_filter, 1)
        layout.addLayout(top)

        lst = QListWidget()
        layout.addWidget(lst, 1)

        info = QLabel()
        info.setObjectName("muted")
        layout.addWidget(info)

        def reload_list():
            lst.clear()
            kw = search.text().strip().casefold()
            st = state_filter.currentData()
            cards = self.repo.list_cards()
            shown = 0
            state_map = {"new": "新词", "learning": "巩固中", "review": "复习中", "mastered": "已斩"}
            for c in cards:
                if st == "leech" and not c["is_leech"]:
                    continue
                if st in ("new", "review", "mastered") and c["state"] != st:
                    continue
                if kw and kw not in c["term"].casefold() and kw not in c["meaning"].casefold() and not any(kw in s.casefold() for s in c["sources"]):
                    continue
                kind_tag = "短语" if c["kind"] == "phrase" else "词汇"
                freq_tag = f" ×{c['freq']}" if c["freq"] >= 2 else ""
                leech_tag = " [顽固]" if c["is_leech"] else ""
                txt = f"[{kind_tag}·{state_map.get(c['state'], c['state'])}{freq_tag}{leech_tag}]  {c['term']}  —  {c['meaning']}"
                item = QListWidgetItem(txt)
                item.setData(Qt.ItemDataRole.UserRole, c["card_key"])
                lst.addItem(item)
                shown += 1
            info.setText(f"共显示 {shown} / {len(cards)} 条（双击可听发音）")

        search.textChanged.connect(reload_list)
        state_filter.currentIndexChanged.connect(reload_list)

        def on_dbl(item: QListWidgetItem):
            key = item.data(Qt.ItemDataRole.UserRole)
            if key and self.speak_callback:
                self.speak_callback(key)

        lst.itemDoubleClicked.connect(on_dbl)

        bottom = QHBoxLayout()
        reset_btn = QPushButton("重置选中词为新词")
        def do_reset():
            item = lst.currentItem()
            if not item:
                return
            self.repo.reset_card(item.data(Qt.ItemDataRole.UserRole))
            reload_list()
            self.refresh_dashboard()
        reset_btn.clicked.connect(do_reset)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(dlg.accept)
        bottom.addWidget(reset_btn)
        bottom.addStretch(1)
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)

        reload_list()
        dlg.exec()
