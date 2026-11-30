"""PySide6 主界面（v2 增强版）。

在 v1 基础上：
- 配置区新增「评估方 C」标签页（模型配置 + 连接测试）；
- 新增「评估间隔(轮)」与「长期记忆」「C 回锚」开关；
- 统计条增加 C 累计 tokens 与 C 评估次数；
- 对话展示区下方新增「评估方 C 监察」面板，实时滚动显示
  最近一次 C 的离题判定、逻辑矛盾、推理链评估与提醒。
"""

from __future__ import annotations

import copy
import os
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QDoubleSpinBox,
    QSplitter,
    QStatusBar,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from config import LOG_DIR, load_config, save_config
from llm_client import LlmClient
from models import (
    DebateMode,
    DriftVerdict,
    RunState,
    SessionConfig,
    Speaker,
    SpeakerConfig,
    SpeakerRole,
    StopMode,
)


# --------------------------------------------------------------------------
# 线程桥
# --------------------------------------------------------------------------

class QtBridge(QObject):
    event = Signal(str, dict)


# --------------------------------------------------------------------------
# 样式
# --------------------------------------------------------------------------

STYLE = """
QMainWindow, QWidget { background: #f5f6f8; color: #1f2329; }
QGroupBox {
    background: #ffffff; border: 1px solid #e3e5e9; border-radius: 8px;
    margin-top: 10px; padding: 12px 10px 10px 10px; font-weight: 600;
}
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #2f6fd0; }
QLabel { font-weight: normal; }
QLineEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background: #ffffff; border: 1px solid #d8dbe0; border-radius: 5px;
    padding: 4px 6px; font-weight: normal;
}
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
    border: 1px solid #2f6fd0;
}
QPushButton {
    background: #ffffff; border: 1px solid #d8dbe0; border-radius: 6px;
    padding: 7px 16px; font-weight: 600;
}
QPushButton:hover { background: #eef3fb; border-color: #2f6fd0; }
QPushButton:disabled { color: #b0b4bb; background: #f2f3f5; }
QPushButton#primary { background: #2f6fd0; color: #ffffff; border: none; }
QPushButton#primary:hover { background: #245bb0; }
QPushButton#danger { background: #d64545; color: #ffffff; border: none; }
QPushButton#danger:hover { background: #b93a3a; }
QTextBrowser { background: #ffffff; border: 1px solid #e3e5e9; border-radius: 8px; }
QStatusBar { background: #eceef1; }
"""

STATS_STYLE = """
QLabel#statCard {
    background: #ffffff; border: 1px solid #e3e5e9; border-radius: 8px;
    padding: 8px 14px; font-weight: 600;
}
QLabel#statCaption { color: #6b7280; font-size: 11px; font-weight: normal; }
"""


# --------------------------------------------------------------------------
# 说话人配置面板
# --------------------------------------------------------------------------

class SpeakerPanel(QGroupBox):
    """单个说话人的模型配置表单。"""

    def __init__(self, speaker: Speaker, parent: QWidget | None = None) -> None:
        super().__init__(f"{speaker.label} {speaker.value}", parent)
        self.speaker = speaker
        #: UI 不可编辑的进阶字段快照（load() 时保存，dump() 时合并回），
        #: 防止启动时用默认值覆盖磁盘已配置的值（如 max_context_chars）。
        self._extra_fields: dict[str, Any] = {}
        form = QFormLayout(self)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self.base_url = QLineEdit()
        self.base_url.setPlaceholderText("https://api.example.com/v1  或  http://127.0.0.1:8788/v1")
        form.addRow("接口地址", self.base_url)

        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key.setPlaceholderText("sk-...（仅本机加密保存，日志中自动脱敏）")
        form.addRow("API Key", self.api_key)

        self.model = QLineEdit()
        self.model.setPlaceholderText("gpt-4o-mini / dsv4.1-flash-vip ...")
        form.addRow("模型名", self.model)

        row = QHBoxLayout()
        self.temperature = QDoubleSpinBox()
        self.temperature.setRange(0.01, 1.99)
        self.temperature.setSingleStep(0.1)
        self.temperature.setDecimals(2)
        row.addWidget(QLabel("温度"))
        row.addWidget(self.temperature)
        row.addSpacing(10)
        self.max_tokens = QSpinBox()
        self.max_tokens.setRange(1, 262144)
        self.max_tokens.setSingleStep(256)
        row.addWidget(QLabel("max_tokens"))
        row.addWidget(self.max_tokens)
        row.addStretch(1)
        wrap = QWidget()
        wrap.setLayout(row)
        form.addRow("参数", wrap)

        self.timeout = QDoubleSpinBox()
        self.timeout.setRange(5, 1200)
        self.timeout.setSingleStep(10)
        self.timeout.setDecimals(0)
        form.addRow("超时(秒)", self.timeout)

        self.system_prompt = QPlainTextEdit()
        self.system_prompt.setPlaceholderText("该模型的系统提示词（人设与行为约束）。\n评估方 C 无需填写：系统会自动生成评估指令。")
        self.system_prompt.setFixedHeight(110)
        form.addRow("系统提示词", self.system_prompt)

        btn_row = QHBoxLayout()
        self.btn_test = QPushButton("连接测试")
        btn_row.addWidget(self.btn_test)
        btn_row.addStretch(1)
        wrap2 = QWidget()
        wrap2.setLayout(btn_row)
        form.addRow("", wrap2)

        self.test_result = QLabel("")
        self.test_result.setWordWrap(True)
        form.addRow("", self.test_result)

    # -- 读写 --------------------------------------------------------------

    def load(self, cfg: SpeakerConfig) -> None:
        self.base_url.setText(cfg.base_url)
        self.api_key.setText(cfg.api_key)
        self.model.setText(cfg.model)
        self.temperature.setValue(float(cfg.temperature))
        self.max_tokens.setValue(int(cfg.max_tokens))
        self.timeout.setValue(float(cfg.timeout))
        self.system_prompt.setPlainText(cfg.system_prompt)
        # 保存 UI 不展示的进阶字段，dump 时合并回去
        self._extra_fields = {
            "max_context_chars": cfg.max_context_chars,
        }

    def dump(self) -> SpeakerConfig:
        return SpeakerConfig(
            name=self.speaker.value,
            label=self.speaker.label,
            base_url=self.base_url.text().strip(),
            api_key=self.api_key.text().strip(),
            model=self.model.text().strip(),
            system_prompt=self.system_prompt.toPlainText().strip(),
            temperature=self.temperature.value(),
            max_tokens=self.max_tokens.value(),
            timeout=self.timeout.value(),
            max_context_chars=int(self._extra_fields.get("max_context_chars", 0)),
        )

    def set_role_title(self, label: str) -> None:
        """按运行模式更新面板标题（如 发散方 A / 挑战方 B / 引导者 C）。"""
        self.setTitle(f"{label} {self.speaker.value}")

    def set_test_result(self, ok: bool, text: str) -> None:
        color = "#1a7f37" if ok else "#d64545"
        self.test_result.setStyleSheet(f"color: {color};")
        self.test_result.setText(text)


# --------------------------------------------------------------------------
# 统计卡片
# --------------------------------------------------------------------------

class StatCard(QWidget):
    """单个统计指标卡片。"""

    def __init__(self, caption: str, value: str = "-") -> None:
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(1)
        self.caption = QLabel(caption)
        self.caption.setObjectName("statCaption")
        self.value = QLabel(value)
        self.value.setObjectName("statCard")
        self.value.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.caption)
        lay.addWidget(self.value)


# --------------------------------------------------------------------------
# 主窗口
# --------------------------------------------------------------------------

class MainWindow(QMainWindow):
    """对话博弈系统主窗口（v2 增强版）。"""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("大模型对话博弈系统 v2  |  Tri-LLM Arena (A/B/C · 辩论/头脑风暴)")
        self.resize(1500, 960)

        self.autosave_on_start = True

        self.config = load_config()
        self.orchestrator = None
        self._turn_blocks: list[str] = []
        self._current_mode: DebateMode = self.config.mode

        self.bridge = QtBridge()
        self.bridge.event.connect(self._on_event, Qt.ConnectionType.QueuedConnection)

        self._build_ui()
        self._load_config_into_ui()

        self.timer = QTimer(self)
        # 统计轮询节流（v2 评估 P1-8）：每轮事件推送 stats 已是实时通道，
        # 这里仅作兜底刷新，从 1s 放宽到 2s 减少无谓重绘。
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self._refresh_stats)
        self.timer.start()

        self._set_running_state(RunState.IDLE)

    # -- 界面构建 ----------------------------------------------------------

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(12, 10, 12, 8)
        outer.setSpacing(8)

        # ==== 顶部统计条 ====
        stats_box = QGroupBox("运行指标（实时）")
        srow = QHBoxLayout(stats_box)
        srow.setSpacing(10)
        self.card_status = StatCard("当前状态", "空闲")
        self.card_elapsed = StatCard("运行时长", "00:00:00")
        self.card_turns = StatCard("完成轮次", "0")
        self.card_judgements = StatCard("C 评估次数", "0")
        self.card_a_tokens = StatCard("A tokens", "0")
        self.card_b_tokens = StatCard("B tokens", "0")
        self.card_c_tokens = StatCard("C tokens", "0")
        self.card_total_tokens = StatCard("合计 tokens", "0")
        for c in (self.card_status, self.card_elapsed, self.card_turns,
                  self.card_judgements, self.card_a_tokens, self.card_b_tokens,
                  self.card_c_tokens, self.card_total_tokens):
            srow.addWidget(c)
        srow.addStretch(1)
        self.lbl_estimate = QLabel("")
        self.lbl_estimate.setObjectName("statCaption")
        srow.addWidget(self.lbl_estimate)
        outer.addWidget(stats_box)

        # ==== 中部：左对话 / 右配置 ====
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # --- 左：对话 + C 监察 ---
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(6)

        topic_row = QHBoxLayout()
        self.lbl_topic_show = QLabel("辩题：（未设置）")
        self.lbl_topic_show.setStyleSheet("font-weight:600; color:#2f6fd0;")
        topic_row.addWidget(self.lbl_topic_show)
        topic_row.addStretch(1)
        self.chk_autoscroll = QCheckBox("自动滚动")
        self.chk_autoscroll.setChecked(True)
        topic_row.addWidget(self.chk_autoscroll)
        lv.addLayout(topic_row)

        self.transcript = QTextBrowser()
        self.transcript.setOpenExternalLinks(False)
        fnt = QFont("Microsoft YaHei UI", 10)
        self.transcript.setFont(fnt)
        lv.addWidget(self.transcript, 3)

        # C 监察/引导面板（v2 新增）
        judge_box = QGroupBox("C 角色输出（引导者：出题/纠偏/总结 ｜ 评估方：离题判定/逻辑分析/提醒）")
        jv = QVBoxLayout(judge_box)
        jv.setContentsMargins(6, 8, 6, 6)
        self.judge_view = QTextBrowser()
        self.judge_view.setOpenExternalLinks(False)
        self.judge_view.setFont(fnt)
        self.judge_view.setMinimumHeight(150)
        jv.addWidget(self.judge_view)
        lv.addWidget(judge_box, 2)

        # --- 右：配置 ---
        right = QScrollArea()
        right.setWidgetResizable(True)
        right.setMinimumWidth(480)
        panel = QWidget()
        pv = QVBoxLayout(panel)
        pv.setContentsMargins(2, 2, 8, 8)
        pv.setSpacing(8)

        self.tabs = QTabWidget()
        self.panel_a = SpeakerPanel(Speaker.A)
        self.panel_b = SpeakerPanel(Speaker.B)
        self.panel_c = SpeakerPanel(Speaker.C)
        self.tabs.addTab(self.panel_a, "发散方 A  |  提问方 A")
        self.tabs.addTab(self.panel_b, "挑战方 B  |  回答方 B")
        self.tabs.addTab(self.panel_c, "引导者 C  |  评估方 C")
        pv.addWidget(self.tabs)

        # 辩题与通用设置
        gen = QGroupBox("辩题与运行设置")
        gf = QFormLayout(gen)
        gf.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self.topic = QPlainTextEdit()
        self.topic.setPlaceholderText("输入本次博弈的辩题 / 议题 / 初始设定")
        self.topic.setFixedHeight(80)
        gf.addRow("辩题 / 主题", self.topic)

        # 运行模式（v2.1 新增：对抗辩论 / 头脑风暴）
        self.mode_select = QComboBox()
        self.mode_select.addItem(DebateMode.DEBATE.label, DebateMode.DEBATE.value)
        self.mode_select.addItem(DebateMode.BRAINSTORM.label, DebateMode.BRAINSTORM.value)
        self.mode_select.currentIndexChanged.connect(self._on_mode_changed)
        gf.addRow("运行模式", self.mode_select)

        self.window_turns = QSpinBox()
        self.window_turns.setRange(1, 500)
        gf.addRow("滑动窗口(轮)", self.window_turns)

        self.context_budget = QSpinBox()
        self.context_budget.setRange(0, 1000000)
        self.context_budget.setSingleStep(5000)
        self.context_budget.setSpecialValueText("不启用")
        gf.addRow("上下文预算(字符)", self.context_budget)

        self.judge_interval = QSpinBox()
        self.judge_interval.setRange(0, 200)
        self.judge_interval.setSingleStep(1)
        self.judge_interval.setSpecialValueText("关闭C")
        gf.addRow("C评估间隔(轮)", self.judge_interval)

        self.anchor_interval = QSpinBox()
        self.anchor_interval.setRange(0, 200)
        self.anchor_interval.setSingleStep(5)
        self.anchor_interval.setSpecialValueText("不启用")
        gf.addRow("回锚间隔(轮)", self.anchor_interval)

        self.summary_interval = QSpinBox()
        self.summary_interval.setRange(0, 200)
        self.summary_interval.setSingleStep(5)
        self.summary_interval.setSpecialValueText("不启用")
        gf.addRow("摘要间隔(轮)", self.summary_interval)

        self.stop_mode = QComboBox()
        self.stop_mode.addItem(StopMode.GRACEFUL.label, StopMode.GRACEFUL.value)
        self.stop_mode.addItem(StopMode.IMMEDIATE.label, StopMode.IMMEDIATE.value)
        gf.addRow("停止模式", self.stop_mode)

        self.max_retries = QSpinBox()
        self.max_retries.setRange(0, 10)
        gf.addRow("失败重试次数", self.max_retries)

        self.stall_threshold = QSpinBox()
        self.stall_threshold.setRange(2, 999)
        gf.addRow("连续失败自动暂停", self.stall_threshold)

        # v2 增强开关
        sw1 = QHBoxLayout()
        self.chk_memory = QCheckBox("长期记忆")
        self.chk_memory.setChecked(True)
        self.chk_c_anchor = QCheckBox("C可强制回锚")
        self.chk_c_anchor.setChecked(True)
        self.chk_raw = QCheckBox("日志保存原始响应")
        self.chk_raw.setChecked(True)
        sw1.addWidget(self.chk_memory)
        sw1.addWidget(self.chk_c_anchor)
        sw1.addWidget(self.chk_raw)
        sw1.addStretch(1)
        gf.addRow("", sw1)

        pv.addWidget(gen)

        # 操作按钮
        ops = QGroupBox("操作")
        ov = QVBoxLayout(ops)
        r1 = QHBoxLayout()
        self.btn_save = QPushButton("保存配置")
        self.btn_load = QPushButton("加载配置")
        r1.addWidget(self.btn_save)
        r1.addWidget(self.btn_load)
        ov.addLayout(r1)
        r2 = QHBoxLayout()
        self.btn_copy = QPushButton("复制 A 配置到 B")
        btn_copy_c = QPushButton("复制 A 配置到 C")
        r2.addWidget(self.btn_copy)
        r2.addWidget(btn_copy_c)
        ov.addLayout(r2)
        r3 = QHBoxLayout()
        self.btn_open_logs = QPushButton("打开日志目录")
        r3.addWidget(self.btn_open_logs)
        ov.addLayout(r3)
        pv.addWidget(ops)
        pv.addStretch(1)

        right.setWidget(panel)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        outer.addWidget(splitter, 1)

        # ==== 底部控制 ====
        ctrl = QHBoxLayout()
        self.btn_start = QPushButton("开始对话")
        self.btn_start.setObjectName("primary")
        self.btn_pause = QPushButton("暂停")
        self.btn_stop = QPushButton("停止对话")
        self.btn_stop.setObjectName("danger")
        self.btn_export = QPushButton("导出记录")
        self.btn_clear = QPushButton("清空显示")
        ctrl.addWidget(self.btn_start)
        ctrl.addWidget(self.btn_pause)
        ctrl.addWidget(self.btn_stop)
        ctrl.addSpacing(20)
        ctrl.addWidget(self.btn_export)
        ctrl.addWidget(self.btn_clear)
        ctrl.addStretch(1)
        self.lbl_logdir = QLabel("")
        self.lbl_logdir.setObjectName("statCaption")
        ctrl.addWidget(self.lbl_logdir)
        outer.addLayout(ctrl)

        # ==== 状态栏 ====
        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status.showMessage("就绪")

        # ==== 信号连接 ====
        self.btn_start.clicked.connect(self._on_start)
        self.btn_stop.clicked.connect(self._on_stop)
        self.btn_pause.clicked.connect(self._on_pause)
        self.btn_save.clicked.connect(self._on_save_config)
        self.btn_load.clicked.connect(self._on_load_config)
        self.btn_copy.clicked.connect(lambda: self._on_copy_to(Speaker.B))
        btn_copy_c.clicked.connect(lambda: self._on_copy_to(Speaker.C))
        self.btn_open_logs.clicked.connect(self._on_open_logs)
        self.btn_export.clicked.connect(self._on_export)
        self.btn_clear.clicked.connect(self._on_clear)
        self.panel_a.btn_test.clicked.connect(lambda: self._on_test(Speaker.A))
        self.panel_b.btn_test.clicked.connect(lambda: self._on_test(Speaker.B))
        self.panel_c.btn_test.clicked.connect(lambda: self._on_test(Speaker.C))

        # 运行中热更新
        self.window_turns.valueChanged.connect(self._on_hot_update_window)
        self.context_budget.valueChanged.connect(self._on_hot_update_context_budget)
        self.judge_interval.valueChanged.connect(self._on_hot_update_judge)
        self.anchor_interval.valueChanged.connect(self._on_hot_update_anchor)
        self.summary_interval.valueChanged.connect(self._on_hot_update_summary)

    def _on_mode_changed(self, index: int) -> None:
        """切换运行模式时，同步面板标题与 C 提示文案。"""
        mode = DebateMode(self.mode_select.currentData() or DebateMode.DEBATE.value)
        self._apply_mode_ui(mode)
        if self.orchestrator is not None and self.orchestrator.is_running:
            self.status.showMessage("运行模式已切换（下一次启动会话时生效）")
        else:
            self.status.showMessage(f"运行模式：{mode.label}")

    def _apply_mode_ui(self, mode: DebateMode) -> None:
        """按模式刷新界面上的角色称谓。"""
        self.panel_a.set_role_title(SpeakerRole.label(Speaker.A, mode))
        self.panel_b.set_role_title(SpeakerRole.label(Speaker.B, mode))
        self.panel_c.set_role_title(SpeakerRole.label(Speaker.C, mode))
        placeholder = (
            "该模型的系统提示词（人设与行为约束）。\n引导者 C 无需填写：系统会自动生成引导指令。"
            if mode is DebateMode.BRAINSTORM
            else "该模型的系统提示词（人设与行为约束）。\n评估方 C 无需填写：系统会自动生成评估指令。"
        )
        self.panel_c.system_prompt.setPlaceholderText(placeholder)
        self.lbl_topic_show.setText(
            f"主题：{self.topic.toPlainText().strip() or '（未设置）'}"
            if mode is DebateMode.BRAINSTORM
            else f"辩题：{self.topic.toPlainText().strip() or '（未设置）'}"
        )

    # -- 配置读写 ----------------------------------------------------------

    def _load_config_into_ui(self) -> None:
        cfg = self.config
        self.panel_a.load(cfg.speaker_a)
        self.panel_b.load(cfg.speaker_b)
        self.panel_c.load(cfg.speaker_c)
        self.topic.setPlainText(cfg.topic)
        idx = self.mode_select.findData(cfg.mode.value)
        self.mode_select.setCurrentIndex(max(0, idx))
        self.window_turns.setValue(cfg.window_turns)
        self.context_budget.setValue(cfg.context_budget_chars)
        self.judge_interval.setValue(cfg.judge_interval)
        self.anchor_interval.setValue(cfg.anchor_interval)
        self.summary_interval.setValue(cfg.summary_interval)
        idx = self.stop_mode.findData(cfg.stop_mode.value)
        self.stop_mode.setCurrentIndex(max(0, idx))
        self.max_retries.setValue(cfg.max_retries)
        self.stall_threshold.setValue(cfg.stall_pause_threshold)
        self.chk_memory.setChecked(cfg.memory_enabled)
        self.chk_c_anchor.setChecked(cfg.c_anchor_enabled)
        self.chk_raw.setChecked(cfg.log_raw_response)
        self.lbl_topic_show.setText(
            f"主题：{cfg.topic or '（未设置）'}"
            if cfg.mode is DebateMode.BRAINSTORM
            else f"辩题：{cfg.topic or '（未设置）'}"
        )
        self._apply_mode_ui(cfg.mode)

    def collect_config(self) -> SessionConfig:
        cfg = copy.deepcopy(self.config) if self.config is not None else SessionConfig()
        # 从 UI 控件覆盖用户可见字段；UI 不可见的进阶字段
        # （max_context_chars / memory_budget_chars / b_fallback_enabled 等）
        # 继承磁盘已加载值，避免启动时被默认值覆盖丢失。
        cfg.topic = self.topic.toPlainText().strip()
        mode = DebateMode(self.mode_select.currentData() or DebateMode.DEBATE.value)
        cfg.mode = mode
        cfg.speaker_a = self.panel_a.dump()
        cfg.speaker_b = self.panel_b.dump()
        cfg.speaker_c = self.panel_c.dump()
        # 角色称谓随模式修正（dump 使用的是固定 label）
        cfg.speaker_a.label = SpeakerRole.label(Speaker.A, mode)
        cfg.speaker_b.label = SpeakerRole.label(Speaker.B, mode)
        cfg.speaker_c.label = SpeakerRole.label(Speaker.C, mode)
        cfg.window_turns = self.window_turns.value()
        cfg.context_budget_chars = self.context_budget.value()
        cfg.judge_interval = self.judge_interval.value()
        cfg.anchor_interval = self.anchor_interval.value()
        cfg.summary_interval = self.summary_interval.value()
        cfg.stop_mode = StopMode(self.stop_mode.currentData())
        cfg.max_retries = self.max_retries.value()
        cfg.stall_pause_threshold = self.stall_threshold.value()
        cfg.memory_enabled = self.chk_memory.isChecked()
        cfg.c_anchor_enabled = self.chk_c_anchor.isChecked()
        cfg.log_raw_response = self.chk_raw.isChecked()
        return cfg

    # -- 控制逻辑 ----------------------------------------------------------

    def _validate(self, cfg: SessionConfig) -> str:
        for sp, name in ((cfg.speaker_a, "提问方 A"), (cfg.speaker_b, "回答方 B")):
            if not sp.base_url.strip():
                return f"{name} 未填写接口地址"
            if not sp.model.strip():
                return f"{name} 未填写模型名"
        # C 可选：填写了才参与（未填写时自动跳过评估，不阻塞对弈）
        if cfg.speaker_c.base_url.strip() and not cfg.speaker_c.model.strip():
            return "评估方 C 已填接口地址，但未填写模型名"
        if not cfg.topic.strip():
            return "请先填写辩题"
        return ""

    def _on_start(self) -> None:
        if self.orchestrator is not None and self.orchestrator.is_running:
            QMessageBox.information(self, "提示", "对话正在进行中。")
            return
        cfg = self.collect_config()
        err = self._validate(cfg)
        if err:
            QMessageBox.warning(self, "配置不完整", err)
            return

        self.config = cfg
        self._current_mode = cfg.mode
        if self.autosave_on_start:
            save_config(cfg)

        self._turn_blocks.clear()
        self.transcript.clear()
        self.judge_view.clear()
        self.lbl_topic_show.setText(
            f"主题：{cfg.topic}" if cfg.mode is DebateMode.BRAINSTORM else f"辩题：{cfg.topic}"
        )
        self.lbl_estimate.setText("")

        from orchestrator import Orchestrator
        try:
            self.orchestrator = Orchestrator(
                cfg,
                on_event=lambda t, p: self.bridge.event.emit(t, p),
            )
        except OSError as exc:
            self.orchestrator = None
            QMessageBox.critical(self, "启动失败", str(exc))
            self._set_running_state(RunState.IDLE)
            return
        self.orchestrator.start()

        self.lbl_logdir.setText(f"日志：{self.orchestrator.session_dir}")
        mode_label = cfg.mode.label
        kickoff_note = "，由引导者 C 开场出题" if cfg.mode is DebateMode.BRAINSTORM else "，含评估方 C"
        self._append_system(
            f"会话已启动（v2 增强版 · {mode_label}模式{kickoff_note}）。"
            f"日志目录：{self.orchestrator.session_dir}"
        )
        self._set_running_state(RunState.RUNNING)
        self.status.showMessage("对话进行中…")

    def _on_stop(self) -> None:
        if self.orchestrator is None:
            return
        if not self.orchestrator.is_running:
            self.status.showMessage("当前没有正在进行的对话。")
            return
        mode = StopMode(self.stop_mode.currentData())
        immediate = mode is StopMode.IMMEDIATE
        self._set_running_state(RunState.STOPPING)
        self.status.showMessage("正在停止…")
        self._append_system(f"用户请求停止（{mode.label}）…")
        self.orchestrator.stop(immediate=immediate)
        QTimer.singleShot(4000, self._force_stop_check)

    def _force_stop_check(self) -> None:
        if self.orchestrator and not self.orchestrator.is_running:
            return
        if self.orchestrator:
            self._append_system("等待线程收敛超时，尝试强制中断…")
            self.orchestrator.stop(immediate=True)

    def _on_pause(self) -> None:
        if self.orchestrator is None:
            return
        state = self.orchestrator.state
        if state is RunState.RUNNING:
            self.orchestrator.pause()
            self.btn_pause.setText("继续")
            self.status.showMessage("已暂停")
        elif state is RunState.PAUSED:
            self.orchestrator.resume()
            self.btn_pause.setText("暂停")
            self.status.showMessage("已继续")

    # -- 运行中热更新 ------------------------------------------------------

    def _on_hot_update_window(self, value: int) -> None:
        if self.orchestrator is not None and self.orchestrator.is_running:
            real = self.orchestrator.update_window_turns(value)
            self.window_turns.setValue(real)
        else:
            self.status.showMessage(f"滑动窗口已设为 {value} 轮（下次启动生效）")

    def _on_hot_update_context_budget(self, value: int) -> None:
        if self.orchestrator is not None and self.orchestrator.is_running:
            self.orchestrator.update_context_budget(value)
        else:
            self.status.showMessage(f"上下文预算已设为 {value} 字符（下次启动生效）")

    def _on_hot_update_judge(self, value: int) -> None:
        if self.orchestrator is not None and self.orchestrator.is_running:
            self.orchestrator.update_judge_interval(value)
        else:
            self.status.showMessage(f"C 评估间隔已设为每 {value} 轮（下次启动生效）")

    def _on_hot_update_anchor(self, value: int) -> None:
        if self.orchestrator is not None and self.orchestrator.is_running:
            self.orchestrator.update_anchor_interval(value)
        else:
            self.status.showMessage(f"回锚间隔已设为每 {value} 轮（下次启动生效）")

    def _on_hot_update_summary(self, value: int) -> None:
        if self.orchestrator is not None and self.orchestrator.is_running:
            self.orchestrator.update_summary_interval(value)
        else:
            self.status.showMessage(f"摘要间隔已设为每 {value} 轮（下次启动生效）")

    def _on_test(self, speaker: Speaker) -> None:
        panel = {
            Speaker.A: self.panel_a,
            Speaker.B: self.panel_b,
            Speaker.C: self.panel_c,
        }[speaker]
        cfg = self.collect_config()
        sp = cfg.get_speaker(speaker)
        if not sp.base_url.strip() or not sp.model.strip():
            panel.set_test_result(False, "请先填写接口地址与模型名")
            return
        panel.set_test_result(True, "测试中…")
        QTimer.singleShot(50, lambda: self._do_test(speaker, sp, panel))

    def _do_test(self, speaker: Speaker, sp: SpeakerConfig, panel: SpeakerPanel) -> None:
        result = LlmClient(sp).test_connection()
        if result.ok:
            preview = (result.text or "").strip().replace("\n", " ")[:60]
            panel.set_test_result(
                True,
                f"连接成功（{result.latency_ms} ms）：{preview}",
            )
        else:
            panel.set_test_result(False, f"连接失败：{result.error}")

    # -- 配置按钮 ----------------------------------------------------------

    def _on_save_config(self) -> None:
        cfg = self.collect_config()
        if save_config(cfg):
            self.status.showMessage("配置已保存（密钥本机加密存储，配置文件内脱敏）")
        else:
            QMessageBox.warning(self, "保存失败", "配置写入失败，请检查目录权限。")

    def _on_load_config(self) -> None:
        cfg = load_config()
        self.config = cfg
        self._load_config_into_ui()
        self.status.showMessage("已加载已保存的配置")

    def _on_copy_to(self, target_speaker: Speaker) -> None:
        cfg = self.collect_config()
        src = cfg.speaker_a
        target = cfg.get_speaker(target_speaker)
        target.base_url = src.base_url
        target.api_key = src.api_key
        target.model = src.model
        target.temperature = src.temperature
        target.max_tokens = src.max_tokens
        target.timeout = src.timeout
        target.extra_headers = dict(src.extra_headers)
        panel = {
            Speaker.B: self.panel_b,
            Speaker.C: self.panel_c,
        }[target_speaker]
        panel.load(target)
        self.status.showMessage(f"已复制 A 的连接配置到 {target_speaker.value}（保留其系统提示词）")

    def _on_open_logs(self) -> None:
        target = LOG_DIR
        if self.orchestrator is not None:
            target = self.orchestrator.session_dir
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))  # type: ignore[attr-defined]

    def _on_export(self) -> None:
        if self.orchestrator is None:
            QMessageBox.information(self, "提示", "尚未产生可导出的记录。")
            return
        default = str(Path.home() / f"debate_transcript_{self.orchestrator.session_id}.md")
        path, _ = QFileDialog.getSaveFileName(
            self, "导出对话记录", default, "Markdown (*.md);;文本 (*.txt)"
        )
        if not path:
            return
        try:
            self.orchestrator.journal.export_transcript(Path(path))
            self.status.showMessage(f"已导出：{path}")
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", str(exc))

    def _on_clear(self) -> None:
        self.transcript.clear()
        self.judge_view.clear()
        self._turn_blocks.clear()

    # -- 事件处理（主线程）------------------------------------------------

    def _append_system(self, text: str) -> None:
        self._append_html(
            f'<div style="color:#6b7280; font-size:12px; margin:6px 0;">'
            f'〔系统〕{self._esc(text)}</div>'
        )

    def _append_message(self, speaker: str, turn: int, text: str) -> None:
        mode = self._current_mode
        if speaker == Speaker.A.value:
            name = SpeakerRole.label(Speaker.A, mode) + " A"
            color, bg = "#2f6fd0", "#eef3fb"
        elif speaker == Speaker.B.value:
            name = SpeakerRole.label(Speaker.B, mode) + " B"
            color, bg = "#1a7f37", "#eef9f0"
        else:
            name = SpeakerRole.label(Speaker.C, mode) + " C"
            color, bg = "#7F77DD", "#EEEDFE"
        body = self._esc(text).replace("\n", "<br>")
        self._append_html(
            f'<div style="margin:10px 0;">'
            f'<div style="color:{color}; font-weight:600; margin-bottom:3px;">'
            f'{name}　<span style="color:#9aa0a6; font-weight:400; font-size:12px;">'
            f'第 {turn} 轮</span></div>'
            f'<div style="background:{bg}; border-radius:8px; padding:9px 12px; '
            f'line-height:1.65;">{body}</div></div>'
        )

    def _append_html(self, html: str) -> None:
        self.transcript.append(html)
        if self.chk_autoscroll.isChecked():
            self.transcript.moveCursor(QTextCursor.MoveOperation.End)

    def _append_judge(self, payload: dict) -> None:
        """渲染 C 角色的监查/引导结果（v2 新增，按模式措辞）。"""
        verdict = str(payload.get("verdict_label", payload.get("verdict", "?")))
        color = {
            "未离题": "#1a7f37",
            "轻度漂移": "#b45309",
            "严重离题": "#d64545",
        }.get(verdict, "#1f2329")
        c_label = "引导" if self._current_mode is DebateMode.BRAINSTORM else "监察"
        parts = [f'<div style="margin:6px 0;">'
                 f'<span style="color:{color}; font-weight:600;">⚖ 第 {payload.get("turn","?")} 轮{c_label}'
                 f'　判定：{verdict}</span></div>']
        reasons = payload.get("reasons") or []
        if reasons:
            what = "纠偏证据" if self._current_mode is DebateMode.BRAINSTORM else "漂移证据"
            parts.append(f'<div style="color:#b45309; margin:2px 0;">{what}：'
                         f'{self._esc("；".join(reasons)[:200])}</div>')
        conflicts = payload.get("logic_conflicts") or []
        if conflicts:
            parts.append(f'<div style="color:#d64545; margin:2px 0;">逻辑矛盾：'
                         f'{self._esc("；".join(conflicts)[:300])}</div>')
        chain = payload.get("chain_assessment") or ""
        if chain:
            what = "产出评估" if self._current_mode is DebateMode.BRAINSTORM else "推理链"
            parts.append(f'<div style="color:#1f2329; margin:2px 0;">{what}：{self._esc(chain)}</div>')
        reminder = payload.get("reminder") or ""
        if reminder:
            what = "引导双方" if self._current_mode is DebateMode.BRAINSTORM else "提醒双方"
            parts.append(f'<div style="color:#534AB7; margin:2px 0; background:#EEEDFE; '
                         f'border-radius:6px; padding:6px 8px;">{what}：{self._esc(reminder)}</div>')
        mup = payload.get("memory_updates") or []
        if mup:
            parts.append(f'<div style="color:#6b7280; font-size:12px; margin:2px 0;">'
                         f'记忆更新：{self._esc("；".join(mup)[:150])}</div>')
        parts.append('<hr style="border:none; border-top:1px solid #e3e5e9; margin:6px 0;">')
        self.judge_view.append("".join(parts))
        if self.chk_autoscroll.isChecked():
            self.judge_view.moveCursor(QTextCursor.MoveOperation.End)

    @staticmethod
    def _esc(text: str) -> str:
        return (
            str(text)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    def _on_event(self, event_type: str, payload: dict) -> None:
        if event_type == "message":
            self._append_message(
                payload.get("speaker", "A"),
                int(payload.get("turn", 0)),
                payload.get("text", ""),
            )
        elif event_type == "log":
            msg = payload.get("message", "")
            level = payload.get("level", "info")
            prefix = {"warning": "⚠ ", "error": "✖ "}.get(level, "")
            self._append_system(prefix + msg)
            if level in ("warning", "error"):
                self.status.showMessage(msg)
        elif event_type == "state":
            state = RunState(payload.get("state", RunState.IDLE.value))
            self._set_running_state(state)
        elif event_type == "stats":
            self._apply_stats(payload)
        elif event_type == "judge":
            self._append_judge(payload)
            c_what = "引导" if self._current_mode is DebateMode.BRAINSTORM else "监察"
            self.status.showMessage(f"C {c_what}完成：{payload.get('verdict_label','')}")
        elif event_type == "finished":
            turns = payload.get("turns", 0)
            mem = payload.get("memory") or {}
            c_what = "引导" if self._current_mode is DebateMode.BRAINSTORM else "监察"
            self._append_system(
                f"会话结束。共完成 {turns} 轮。"
                f"C 角色{c_what} {payload.get('judgements', 0)} 次；"
                f"记忆：论点{mem.get('arguments', 0)}/共识{mem.get('consensus', 0)}"
                f"/冲突{mem.get('conflicts', 0)}。"
                f"记录：{payload.get('session_dir', '')}"
            )
            self.btn_pause.setText("暂停")
            self._set_running_state(RunState.STOPPED)
            self.status.showMessage("已停止")

    def _set_running_state(self, state: RunState) -> None:
        self.card_status.value.setText(state.label)
        running = state in (RunState.RUNNING, RunState.PAUSED, RunState.STOPPING)
        self.btn_start.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self.btn_pause.setEnabled(state in (RunState.RUNNING, RunState.PAUSED))
        if state is RunState.PAUSED:
            self.btn_pause.setText("继续")
        elif state is RunState.RUNNING:
            self.btn_pause.setText("暂停")

    def _apply_stats(self, snap: dict) -> None:
        self.card_elapsed.value.setText(str(snap.get("elapsed", "00:00:00")))
        self.card_turns.value.setText(str(snap.get("turns_completed", 0)))
        self.card_judgements.value.setText(str(snap.get("judgements", 0)))
        self.card_a_tokens.value.setText(self._fmt(snap.get("a_tokens", 0)))
        self.card_b_tokens.value.setText(self._fmt(snap.get("b_tokens", 0)))
        self.card_c_tokens.value.setText(self._fmt(snap.get("c_tokens", 0)))
        self.card_total_tokens.value.setText(self._fmt(snap.get("total_tokens", 0)))
        failed = int(snap.get("turns_failed", 0))
        interrupted = int(snap.get("turns_interrupted", 0))
        notes: list[str] = []
        if failed:
            notes.append(f"失败 {failed} 轮")
        if interrupted:
            notes.append(f"中断 {interrupted} 轮")
        if snap.get("estimated"):
            notes.append("token 含估算值")
        self.lbl_estimate.setText("　".join(notes))

    @staticmethod
    def _fmt(value: object) -> str:
        try:
            return f"{int(value):,}"
        except (TypeError, ValueError):
            return str(value)

    def _refresh_stats(self) -> None:
        if self.orchestrator is not None and self.orchestrator.is_running:
            self._apply_stats(self.orchestrator.stats.snapshot())

    def closeEvent(self, event) -> None:  # noqa: N802
        if self.orchestrator is not None and self.orchestrator.is_running:
            reply = QMessageBox.question(
                self, "确认退出", "对话仍在进行中，确定要退出并停止吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.orchestrator.stop(immediate=True)
            self.orchestrator.join(timeout=3.0)
        event.accept()


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def run_app() -> int:
    auto_start = "--auto-start" in sys.argv
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(STYLE + STATS_STYLE)
    win = MainWindow()
    win.show()
    if auto_start:
        QTimer.singleShot(800, win._on_start)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(run_app())
