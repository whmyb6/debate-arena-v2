"""PySide6 主界面（v2.4.0 增强版 · 深色主题）。

v2.4.0 变更：
- 深色主题：主题对话区黑色背景 + 亮色文字，支持 Markdown 渲染；
- C 角色输出区：深色暖色背景 + 浅色文字，支持 Markdown 渲染；
- A/B/C 三方模型调用全部流式输出，界面逐 token 实时渲染；
- 大模型设置集中到「设置」按钮弹出窗口（不再散落在右侧面板）；
- 引入 v2.x.y 版本号（version.py），界面/日志统一显示。
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QIcon, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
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
from version import VERSION, full_title


def _asset_path(*parts: str) -> Path | None:
    """定位打包内嵌/源码 assets 资源（返回存在的路径或 None）。

    优先 PyInstaller 解压目录 sys._MEIPASS（--add-data 打包的资产落在此处），
    回退到源码目录 assets/。找不到返回 None 而非抛异常，
    调用方据此跳过图标设置（exe 自身已嵌入 exe 图标做兜底）。
    """
    for base in (
        getattr(sys, "_MEIPASS", None),
        Path(__file__).resolve().parent,
    ):
        if not base:
            continue
        cand = Path(base) / "assets" / Path(*parts)
        if cand.exists():
            return cand
    return None


# --------------------------------------------------------------------------
# 线程桥
# --------------------------------------------------------------------------

class QtBridge(QObject):
    event = Signal(str, dict)


# --------------------------------------------------------------------------
# 样式（v2.4.0 深色主题）
# --------------------------------------------------------------------------

STYLE = """
QMainWindow, QWidget { background: #14161a; color: #e6e8eb; }
QGroupBox {
    background: #1c1f26; border: 1px solid #2c313a; border-radius: 8px;
    margin-top: 10px; padding: 12px 10px 10px 10px; font-weight: 600;
}
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #6fa8ff; }
QLabel { font-weight: normal; }
QLineEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background: #161a20; color: #e6e8eb;
    border: 1px solid #333a45; border-radius: 5px;
    padding: 4px 6px; font-weight: normal;
}
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
    border: 1px solid #6fa8ff;
}
QPushButton {
    background: #232831; color: #e6e8eb; border: 1px solid #3a4250; border-radius: 6px;
    padding: 7px 16px; font-weight: 600;
}
QPushButton:hover { background: #2c3442; border-color: #6fa8ff; }
QPushButton:disabled { color: #5c6470; background: #1c1f26; }
QPushButton#primary { background: #2f6fd0; color: #ffffff; border: none; }
QPushButton#primary:hover { background: #3a7de0; }
QPushButton#danger { background: #b84444; color: #ffffff; border: none; }
QPushButton#danger:hover { background: #d04f4f; }
QTextBrowser { background: #0d0f12; color: #e6e8eb; border: 1px solid #2c313a; border-radius: 8px; }
QStatusBar { background: #171a20; color: #9aa4b2; }
QScrollArea { background: #14161a; border: none; }
QTabWidget::pane { border: 1px solid #2c313a; background: #1c1f26; }
QTabBar::tab { background: #1c1f26; color: #9aa4b2; padding: 7px 14px; border: 1px solid #2c313a; }
QTabBar::tab:selected { background: #232831; color: #e6e8eb; }
"""

#: 对话区 Markdown 渲染的深色 CSS（QTextDocument::setDefaultStyleSheet）
MD_STYLE_SHEET = """
h1, h2, h3, h4 { color: #f0f2f5; font-weight: 600; }
h1 { font-size: 20px; } h2 { font-size: 17px; } h3 { font-size: 15px; }
table { border-collapse: collapse; margin: 6px 0; }
th, td { border: 1px solid #3a4250; padding: 4px 9px; }
th { background: #232831; color: #f0f2f5; }
code { background: #232831; color: #f0b860; padding: 1px 5px; border-radius: 4px; }
pre { background: #161a20; color: #dce3ec; padding: 9px 12px; border-radius: 6px;
      border: 1px solid #2c313a; }
blockquote { border-left: 3px solid #b08d57; margin: 6px 0; padding-left: 12px;
             color: #cdbfa0; }
a { color: #6fa8ff; }
ul, ol { margin: 4px 0; padding-left: 24px; }
hr { border: none; border-top: 1px solid #2c313a; margin: 8px 0; }
"""

#: 对话区窗口化渲染参数（v2.5.1 修复“对话空白/界面假死”）
#: 全量 setMarkdown 渲染 813K 字符实测 400-600ms，流式高频 delta 触发渲染瀑布
#: 会占满 UI 线程。窗口化：只把最近 MAX_VISIBLE_BLOCKS 个片段交给引擎渲染，
#: 早前的片段以纯文本占位符折叠（保留可见性），避免 document 无限膨胀。
MAX_VISIBLE_BLOCKS = 24
#: 流式节流：50ms 每次 setMarkdown 依然太密集，放宽到 300ms 批量合并
STREAM_RENDER_INTERVAL_MS = 300

#: C 角色区 Markdown 渲染的深色暖色 CSS
MD_STYLE_SHEET_C = """
h1, h2, h3, h4 { color: #f7f1e3; font-weight: 600; }
h1 { font-size: 20px; } h2 { font-size: 17px; } h3 { font-size: 15px; }
table { border-collapse: collapse; margin: 6px 0; }
th, td { border: 1px solid #6b5436; padding: 4px 9px; }
th { background: #4a3a22; color: #f7f1e3; }
code { background: #3d3020; color: #f0c060; padding: 1px 5px; border-radius: 4px; }
pre { background: #2a2014; color: #f3e9d2; padding: 9px 12px; border-radius: 6px;
      border: 1px solid #6b5436; }
blockquote { border-left: 3px solid #e0a84c; margin: 6px 0; padding-left: 12px;
             color: #ead9b5; }
a { color: #8fbcff; }
ul, ol { margin: 4px 0; padding-left: 24px; }
hr { border: none; border-top: 1px solid #6b5436; margin: 8px 0; }
"""

STATS_STYLE = """
QLabel#statCard {
    background: #1c1f26; border: 1px solid #2c313a; border-radius: 8px;
    padding: 8px 14px; font-weight: 600; color: #e6e8eb;
}
QLabel#statCaption { color: #8b95a3; font-size: 11px; font-weight: normal; }
"""

#: 主题对话区（黑底亮字，A/B 消息）
TRANSCRIPT_CSS = """
QTextBrowser { background: #0d0f12; color: #e6e8eb;
               border: 1px solid #2c313a; border-radius: 8px; }
"""

#: C 角色输出区（深色暖色背景，浅色文字）
JUDGE_CSS = """
QTextBrowser { background: #241d12; color: #f0e8d5;
               border: 1px solid #5a4a2c; border-radius: 8px; }
"""


# --------------------------------------------------------------------------
# 说话人配置面板
# --------------------------------------------------------------------------

class SpeakerPanel(QGroupBox):
    """单个说话人的模型配置表单。"""

    #: 连接测试完成信号（主线程更新 UI；后台线程发送）
    test_done = Signal(bool, str)
    #: 模型目录拉取完成信号（(ok, model_ids, error)；后台线程发送）
    models_loaded = Signal(bool, list, str)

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
        form.addRow("接口密钥", self.api_key)

        self.model = QComboBox()
        self.model.setEditable(True)  # 支持下拉选择 + 手工输入
        self.model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)  # 手工输入不入列表
        self.model.setPlaceholderText("点击「刷新模型」拉取，或直接输入模型名")
        self.model.setMinimumContentsLength(24)
        form.addRow("模型名", self.model)

        refresh_row = QHBoxLayout()
        self.btn_refresh_models = QPushButton("刷新模型")
        self.btn_refresh_models.setToolTip(
            "GET {接口地址}/models，拉取该接口下全部可用模型名填入下拉列表")
        refresh_row.addWidget(self.btn_refresh_models)
        self.lbl_refresh_models = QLabel("")
        self.lbl_refresh_models.setWordWrap(True)
        self.lbl_refresh_models.setStyleSheet("color:#8b95a3; font-size:11px;")
        refresh_row.addWidget(self.lbl_refresh_models, 1)
        wrap_refresh = QWidget()
        wrap_refresh.setLayout(refresh_row)
        form.addRow("", wrap_refresh)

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
        row.addWidget(QLabel("最大令牌数"))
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

        # 连接测试：后台线程执行，结束后经 Qt 信号回主线程更新 UI
        self.btn_test.clicked.connect(self._on_test_connection)
        self.test_done.connect(self.set_test_result)

        # 刷新模型：后台线程拉取模型目录，结束后经信号回主线程更新下拉列表
        self.btn_refresh_models.clicked.connect(self._on_refresh_models)
        self.models_loaded.connect(self._apply_models)

    # -- 读写 --------------------------------------------------------------

    def load(self, cfg: SpeakerConfig) -> None:
        self.base_url.setText(cfg.base_url)
        self.api_key.setText(cfg.api_key)
        self._set_model_edit(cfg.model)
        self.temperature.setValue(float(cfg.temperature))
        self.max_tokens.setValue(int(cfg.max_tokens))
        self.timeout.setValue(float(cfg.timeout))
        self.system_prompt.setPlainText(cfg.system_prompt)
        # 保存 UI 不展示的进阶字段，dump 时合并回去
        self._extra_fields = {
            "max_context_chars": cfg.max_context_chars,
        }

    def _set_model_edit(self, model: str) -> None:
        """把模型名写入可编辑下拉框（不清空已拉取的列表）。"""
        text = (model or "").strip()
        # 已存在于下拉列表则选中该项；否则作为手工输入显示
        idx = self.model.findText(text) if text else -1
        if idx >= 0:
            self.model.setCurrentIndex(idx)
        else:
            self.model.setEditText(text)

    def dump(self) -> SpeakerConfig:
        return SpeakerConfig(
            name=self.speaker.value,
            label=self.speaker.label,
            base_url=self.base_url.text().strip(),
            api_key=self.api_key.text().strip(),
            model=self.model.currentText().strip(),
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

    def _on_test_connection(self) -> None:
        """连接测试：用当前面板配置发一条最小请求验证连通性。

        异步执行（连接可能耗时 10-30s），期间按钮禁用防重复点击，
        完成后经 test_done 信号切回主线程更新标签。
        """
        cfg = self.dump()
        if not cfg.base_url or not cfg.model:
            self.set_test_result(False, "请先填写接口地址与模型名。")
            return
        self.btn_test.setEnabled(False)
        self.set_test_result(True, "测试中…（最长等待 %ds）" % int(cfg.timeout or 20))
        from llm_client import LlmClient  # 局部导入避免循环依赖

        timeout = min(max(float(cfg.timeout or 20), 5), 120)

        def _run() -> tuple[bool, str]:
            try:
                client = LlmClient(cfg)
                result = client.test_connection(timeout=timeout)
                if result.ok:
                    ms = result.latency_ms or 0
                    used = ""
                    if result.usage:
                        used = f"｜tokens in={result.usage.get('prompt_tokens', 0)} " \
                               f"out={result.usage.get('completion_tokens', 0)}"
                    return True, f"✓ 连接成功（{ms} ms）{used}"
                detail = (result.error or "").strip() or "未知错误"
                return False, f"✗ 连接失败：{detail}"
            except Exception as e:  # noqa: BLE001
                return False, f"✗ 异常：{e}"

        from PySide6.QtCore import QThread

        class _TestThread(QThread):  # noqa: N801
            def run(self) -> None:  # noqa: D102
                ok, text = _run()
                self.parent_panel.test_done.emit(ok, text)

        self._test_thread = _TestThread(self)  # 持有引用防 GC
        self._test_thread.parent_panel = self  # type: ignore[attr-defined]

        def _finished() -> None:
            self.btn_test.setEnabled(True)

        self._test_thread.finished.connect(_finished)
        self._test_thread.start()

    def _on_refresh_models(self) -> None:
        """刷新模型：GET {接口地址}/models 拉取全部模型名填入下拉列表。

        异步执行（网络请求可能耗时），期间按钮禁用防重复点击，
        完成后经 models_loaded 信号切回主线程更新下拉框，不清空手工输入。
        """
        cfg = self.dump()
        if not cfg.base_url:
            self.lbl_refresh_models.setStyleSheet("color:#d64545; font-size:11px;")
            self.lbl_refresh_models.setText("请先填写接口地址。")
            return
        self.btn_refresh_models.setEnabled(False)
        self.lbl_refresh_models.setStyleSheet("color:#8b95a3; font-size:11px;")
        self.lbl_refresh_models.setText("拉取中…")
        from llm_client import LlmClient  # 局部导入避免循环依赖

        timeout = 15.0

        def _run() -> tuple[bool, list[str], str]:
            try:
                client = LlmClient(cfg)
                ok, ids, err = client.list_models(timeout=timeout)
                return ok, ids, err
            except Exception as e:  # noqa: BLE001
                return False, [], f"异常：{e}"

        from PySide6.QtCore import QThread

        class _RefreshThread(QThread):  # noqa: N801
            def run(self) -> None:  # noqa: D102
                ok, ids, err = _run()
                self.parent_panel.models_loaded.emit(ok, ids, err)

        self._refresh_thread = _RefreshThread(self)  # 持有引用防 GC
        self._refresh_thread.parent_panel = self  # type: ignore[attr-defined]

        def _finished() -> None:
            self.btn_refresh_models.setEnabled(True)

        self._refresh_thread.finished.connect(_finished)
        self._refresh_thread.start()

    def _apply_models(self, ok: bool, model_ids: list[str], error: str) -> None:
        """把拉取结果应用到下拉列表（主线程）。

        - 成功：填入全部模型 id；当前选中/手工输入值保持不动。
        - 失败：下拉列表不动，标签显示错误原因。
        """
        if not ok:
            self.lbl_refresh_models.setStyleSheet("color:#d64545; font-size:11px;")
            self.lbl_refresh_models.setText(f"拉取失败：{error}")
            return
        current = self.model.currentText().strip()
        self.model.blockSignals(True)
        self.model.clear()
        self.model.addItems(model_ids)
        # 若当前值已在列表中，回选；否则保持手工输入内容
        idx = self.model.findText(current) if current else -1
        if idx >= 0:
            self.model.setCurrentIndex(idx)
        else:
            self.model.setEditText(current)
        self.model.blockSignals(False)
        self.lbl_refresh_models.setStyleSheet("color:#1a7f37; font-size:11px;")
        self.lbl_refresh_models.setText(f"✓ 已获取 {len(model_ids)} 个模型")


# --------------------------------------------------------------------------
# 设置窗口（v2.4.0：大模型设置集中于此）
# --------------------------------------------------------------------------

class SettingsDialog(QDialog):
    """大模型与运行参数设置窗口。

    承载 A/B/C 三方模型配置（复用 SpeakerPanel）+ 辩题/模式/窗口/预算/
    评估间隔等运行参数。主窗口的右侧配置面板不再承载这些控件，
    只保留「设置」按钮与统计信息。
    """

    def __init__(self, cfg: SessionConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"设置 — 模型与运行参数（v{VERSION}）")
        self.resize(860, 720)
        self._cfg = cfg
        #: UI 不可编辑的进阶字段快照（设置窗口与主窗口共享的配置继承）
        self._extra_fields: dict[str, Any] = {}

        outer = QVBoxLayout(self)
        outer.setSpacing(10)

        # ---- 可滚动内容区（A/B/C 模型标签页 + 辩题与运行设置）----
        # 设置项随版本增多，窗口固定高度下可能溢出；整个内容区放入
        # QScrollArea，右侧出现垂直滚动条，底部按钮始终固定在窗口底部。
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)      # 内容自适应滚动区宽度
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        _content = QWidget()
        _cl = QVBoxLayout(_content)
        _cl.setContentsMargins(0, 0, 0, 0)
        _cl.setSpacing(10)

        # ---- A/B/C 模型标签页 ----
        tabs = QTabWidget()
        self.panel_a = SpeakerPanel(Speaker.A)
        self.panel_b = SpeakerPanel(Speaker.B)
        self.panel_c = SpeakerPanel(Speaker.C)
        tabs.addTab(self.panel_a, "模型 A")
        tabs.addTab(self.panel_b, "模型 B")
        tabs.addTab(self.panel_c, "模型 C（评估/引导/评测）")
        _cl.addWidget(tabs)

        # ---- 辩题与运行设置 ----
        gen = QGroupBox("辩题与运行设置")
        gf = QFormLayout(gen)
        gf.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self.topic = QPlainTextEdit()
        self.topic.setPlaceholderText("输入本次博弈的辩题 / 议题 / 初始设定")
        self.topic.setFixedHeight(60)
        gf.addRow("辩题 / 主题", self.topic)

        self.mode_select = QComboBox()
        self.mode_select.addItem(DebateMode.DEBATE.label, DebateMode.DEBATE.value)
        self.mode_select.addItem(DebateMode.BRAINSTORM.label, DebateMode.BRAINSTORM.value)
        self.mode_select.addItem(DebateMode.DEVTEAM.label, DebateMode.DEVTEAM.value)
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

        sw = QHBoxLayout()
        self.chk_memory = QCheckBox("长期记忆")
        self.chk_memory.setChecked(True)
        self.chk_c_anchor = QCheckBox("C可强制回锚")
        self.chk_c_anchor.setChecked(True)
        self.chk_raw = QCheckBox("日志保存原始响应")
        self.chk_raw.setChecked(True)
        sw.addWidget(self.chk_memory)
        sw.addWidget(self.chk_c_anchor)
        sw.addWidget(self.chk_raw)
        sw.addStretch(1)
        gf.addRow("", sw)

        # devteam 代码落盘（v2.14.0）：把 E 输出的代码块写入
        # 会话目录 workspace/ 仓库并做本地 git 版本控制。
        sw2 = QHBoxLayout()
        self.chk_code_sink = QCheckBox("代码落盘")
        self.chk_code_sink.setChecked(True)
        self.chk_code_sink_commit = QCheckBox("git自动提交")
        self.chk_code_sink_commit.setChecked(True)
        sw2.addWidget(self.chk_code_sink)
        sw2.addWidget(self.chk_code_sink_commit)
        sw2.addStretch(1)
        gf.addRow("", sw2)

        # devteam 执行沙箱（v2.14.3）：E 输出落盘后真实跑 py_compile +
        # pytest + git，把真实结果回填 E 下一轮（戳破"声称已实现/已测试"）。
        sw3 = QHBoxLayout()
        self.chk_exec_sandbox = QCheckBox("执行沙箱(真跑pytest)")
        self.chk_exec_sandbox.setChecked(True)
        self.chk_exec_sandbox.setToolTip(
            "每轮 E 代码落盘后，在 workspace 内真实执行 py_compile + pytest +"
            " git，把真实结果注入 E 下一轮与 F 判定——E 无法再仅靠文字"
            "「声称已实现/已测试」通过验收。仅 devteam 模式生效。")
        sw3.addWidget(self.chk_exec_sandbox)
        sw3.addStretch(1)
        gf.addRow("", sw3)

        # 进阶字段（UI 展示但不可直接编辑，防误操作覆盖已调好的值）
        adv = QLabel(
            f"进阶：上下文预算 {cfg.context_budget_chars:,} 字符 · "
            f"记忆注入 {cfg.memory_budget_chars} 字符 · B降级 "
            f"{'开' if cfg.b_fallback_enabled else '关'}"
            "（请直接编辑 config.json 精细调整）"
        )
        adv.setStyleSheet("color:#8b95a3; font-size:11px;")
        gf.addRow("", adv)
        _cl.addWidget(gen)

        # 内容区装配进滚动区
        _cl.addStretch(1)
        scroll.setWidget(_content)
        outer.addWidget(scroll, 1)

        # ---- 底部按钮 ----
        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        btns.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        outer.addWidget(btns)

        self._load(cfg)

    # -- 读写 --------------------------------------------------------------

    def _on_mode_changed(self, index: int) -> None:
        mode = DebateMode(self.mode_select.currentData() or DebateMode.DEBATE.value)
        self.panel_a.set_role_title(SpeakerRole.label(Speaker.A, mode))
        self.panel_b.set_role_title(SpeakerRole.label(Speaker.B, mode))
        self.panel_c.set_role_title(SpeakerRole.label(Speaker.C, mode))

    def _load(self, cfg: SessionConfig) -> None:
        self._cfg = cfg
        self.panel_a.load(cfg.speaker_a)
        self.panel_b.load(cfg.speaker_b)
        self.panel_c.load(cfg.speaker_c)
        # 按模式同步角色面板标题
        mode = cfg.mode
        self.panel_a.set_role_title(SpeakerRole.label(Speaker.A, mode))
        self.panel_b.set_role_title(SpeakerRole.label(Speaker.B, mode))
        self.panel_c.set_role_title(SpeakerRole.label(Speaker.C, mode))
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
        self.chk_code_sink.setChecked(cfg.code_sink_enabled)
        self.chk_code_sink_commit.setChecked(cfg.code_sink_auto_commit)
        self.chk_exec_sandbox.setChecked(cfg.exec_sandbox_enabled)
        self._on_mode_changed(self.mode_select.currentIndex())

    def collect_config(self) -> SessionConfig:
        """汇总对话框当前值 → SessionConfig（继承磁盘进阶字段）。"""
        cfg = copy.deepcopy(self._cfg) if self._cfg is not None else SessionConfig()
        cfg.topic = self.topic.toPlainText().strip()
        mode = DebateMode(self.mode_select.currentData() or DebateMode.DEBATE.value)
        cfg.mode = mode
        cfg.speaker_a = self.panel_a.dump()
        cfg.speaker_b = self.panel_b.dump()
        cfg.speaker_c = self.panel_c.dump()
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
        cfg.code_sink_enabled = self.chk_code_sink.isChecked()
        cfg.code_sink_auto_commit = self.chk_code_sink_commit.isChecked()
        cfg.exec_sandbox_enabled = self.chk_exec_sandbox.isChecked()
        return cfg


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

    #: 窗口标题覆盖（--window-title，管理器子任务场景：标题=任务名）
    WINDOW_TITLE_OVERRIDE: str | None = None
    #: R6 会话隔离：--config 预先加载的子任务独立配置（无则 None）
    _CLI_CONFIG: "SessionConfig | None" = None

    def __init__(self) -> None:
        super().__init__()
        title = (self.WINDOW_TITLE_OVERRIDE
                 or f"大模型对话博弈系统 {full_title()} | 三人博弈 (A/B/C · 辩论/头脑风暴)")
        self.setWindowTitle(title)
        self.resize(1500, 960)

        self.autosave_on_start = True

        # R6 修复：_CLI_CONFIG 是会话隔离配置，用 deepcopy 拷贝——
        # dataclass 没有 copy() 方法，直接调用会 AttributeError 导致子进程
        # 秒退（「子任务打开后自动退出」根因）。
        if self._CLI_CONFIG is not None:
            import copy as _copy_mod
            self.config = _copy_mod.deepcopy(self._CLI_CONFIG)
        else:
            self.config = load_config()
        self._config_path = None  # R6：子任务独立配置路径（保存时写回该文件，不碰全局）
        self.orchestrator = None
        self._current_mode: DebateMode = self.config.mode
        #: 自定义 Markdown 渲染状态（v2.4.0 全量流式重渲染）
        self._history_md: list[str] = []      # 已定稿的 A/B 消息 Markdown 片段
        self._history_md_c: list[str] = []    # 已定稿的 C 判定 Markdown 片段
        self._stream_txt: dict[str, str] = {} # speaker -> 流式中累积文本
        self._stream_order: list[str] = []    # 流式片段出现顺序（A/B 交错保持）
        #: 流式节流渲染定时器（v2.4.2 防闪动 → v2.5.1 放宽到 300ms 防渲染瀑布）：
        #: SSE 高频 chunk 合并为 ~300ms 批量重渲染，避免每个 chunk 都全量 setMarkdown
        self._render_timer_t = QTimer(self)
        self._render_timer_t.setSingleShot(True)
        self._render_timer_t.setInterval(STREAM_RENDER_INTERVAL_MS)
        self._render_timer_t.timeout.connect(self._render_transcript)
        self._render_timer_j = QTimer(self)
        self._render_timer_j.setSingleShot(True)
        self._render_timer_j.setInterval(STREAM_RENDER_INTERVAL_MS)
        self._render_timer_j.timeout.connect(self._render_judge)
        #: 是否正在流式渲染（用于渲染期间冻结视口防闪烁）
        self._render_frozen = False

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
        self.card_a_tokens = StatCard("A 令牌数", "0")
        self.card_b_tokens = StatCard("B 令牌数", "0")
        self.card_c_tokens = StatCard("C 令牌数", "0")
        self.card_total_tokens = StatCard("合计令牌数", "0")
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
        self.transcript.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.transcript.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, False)
        self.transcript.document().setDefaultStyleSheet(MD_STYLE_SHEET)
        fnt = QFont("Microsoft YaHei UI", 10)
        self.transcript.setFont(fnt)
        self.transcript.setStyleSheet(TRANSCRIPT_CSS)
        lv.addWidget(self.transcript, 3)

        # C 监察/引导/评测面板（v2 新增；v2.4.0 深色暖色背景 + Markdown）
        judge_box = QGroupBox("C 角色输出（评估方：离题/逻辑/推理链 ｜ 引导者：出题/纠偏/总结 ｜ 架构评测师F：架构/性能/安全/测试验证）")
        judge_box.setStyleSheet(
            "QGroupBox { background:#241d12; border:1px solid #5a4a2c; }"
            "QGroupBox::title { color:#e0a84c; }"
        )
        jv = QVBoxLayout(judge_box)
        jv.setContentsMargins(6, 8, 6, 6)
        self.judge_view = QTextBrowser()
        self.judge_view.setOpenExternalLinks(False)
        self.judge_view.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.judge_view.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, False)
        self.judge_view.document().setDefaultStyleSheet(MD_STYLE_SHEET_C)
        self.judge_view.setFont(fnt)
        self.judge_view.setMinimumHeight(150)
        self.judge_view.setStyleSheet(JUDGE_CSS)
        jv.addWidget(self.judge_view)
        lv.addWidget(judge_box, 2)

        # --- 右：设置入口 + 状态（v2.4.0 模型设置移入设置窗口） ---
        right = QScrollArea()
        right.setWidgetResizable(True)
        right.setMinimumWidth(340)
        panel = QWidget()
        pv = QVBoxLayout(panel)
        pv.setContentsMargins(2, 2, 8, 8)
        pv.setSpacing(10)

        # 设置按钮（打开 SettingsDialog）
        set_box = QGroupBox("模型与运行设置")
        sv = QVBoxLayout(set_box)
        self.btn_settings = QPushButton("⚙ 打开设置窗口")
        self.btn_settings.setObjectName("primary")
        self.btn_settings.setMinimumHeight(36)
        sv.addWidget(self.btn_settings)
        hint = QLabel(
            "模型（A/B/C）、接口、密钥、温度、max_tokens、超时、"
            "系统提示词、辩题与运行参数均在此设置。\n"
            f"当前版本 v{VERSION}"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#8b95a3; font-size:11px;")
        sv.addWidget(hint)
        pv.addWidget(set_box)

        # 运行中摘要（只读）
        sum_box = QGroupBox("当前会话")
        sf = QFormLayout(sum_box)
        sf.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.lbl_topic_side = QLabel("（未设置）")
        self.lbl_topic_side.setWordWrap(True)
        self.lbl_topic_side.setStyleSheet("color:#aeb6c2;")
        sf.addRow("主题", self.lbl_topic_side)
        self.lbl_model_side = QLabel("-")
        self.lbl_model_side.setWordWrap(True)
        self.lbl_model_side.setStyleSheet("color:#8b95a3; font-size:11px;")
        sf.addRow("模型", self.lbl_model_side)
        pv.addWidget(sum_box)

        # 快捷操作
        ops = QGroupBox("操作")
        ov = QVBoxLayout(ops)
        r1 = QHBoxLayout()
        self.btn_open_logs = QPushButton("打开日志目录")
        self.btn_export = QPushButton("导出记录")
        r1.addWidget(self.btn_open_logs)
        r1.addWidget(self.btn_export)
        ov.addLayout(r1)
        r2 = QHBoxLayout()
        self.btn_clear = QPushButton("清空显示")
        r2.addWidget(self.btn_clear)
        r2.addStretch(1)
        ov.addLayout(r2)
        pv.addWidget(ops)
        pv.addStretch(1)

        right.setWidget(panel)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        outer.addWidget(splitter, 1)

        # ==== 底部控制 ====
        ctrl = QHBoxLayout()
        # 开始/暂停合二为一：空闲=「开始对话」，运行=「暂停」，暂停=「继续」
        self.btn_start = QPushButton("开始对话")
        self.btn_start.setObjectName("primary")
        self.btn_stop = QPushButton("停止对话")
        self.btn_stop.setObjectName("danger")
        ctrl.addWidget(self.btn_start)
        ctrl.addWidget(self.btn_stop)
        ctrl.addStretch(1)
        self.lbl_logdir = QLabel("")
        self.lbl_logdir.setObjectName("statCaption")
        ctrl.addWidget(self.lbl_logdir)
        outer.addLayout(ctrl)

        # ==== 状态栏 ====
        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status.showMessage("就绪")

        # ==== 信号连接（v2.4.0：模型设置走设置窗口） ====
        self.btn_start.clicked.connect(self._on_start_toggle)
        self.btn_stop.clicked.connect(self._on_stop)
        self.btn_settings.clicked.connect(self._on_open_settings)
        self.btn_open_logs.clicked.connect(self._on_open_logs)
        self.btn_export.clicked.connect(self._on_export)
        self.btn_clear.clicked.connect(self._on_clear)

    def _on_mode_changed(self, index: int) -> None:
        """切换运行模式时，同步面板标题与 C 提示文案（设置窗口内）。"""
        mode = DebateMode(self.mode_select.currentData() or DebateMode.DEBATE.value)
        if self.orchestrator is not None and self.orchestrator.is_running:
            self.status.showMessage("运行模式已切换（下一次启动会话时生效）")
        else:
            self.status.showMessage(f"运行模式：{mode.label}")

    def _refresh_mode_ui(self, mode: DebateMode) -> None:
        """按当前模式刷新主窗口摘要（标题与模型信息）。"""
        topic_text = self.config.topic if self.config else ""
        self.lbl_topic_side.setText(topic_text or "（未设置）")
        model_a = (self.config.speaker_a.model or "—") if self.config else "—"
        model_b = (self.config.speaker_b.model or "—") if self.config else "—"
        model_c = (self.config.speaker_c.model or "—") if self.config else "—"
        self.lbl_model_side.setText(
            f"A: {model_a}\nB: {model_b}\nC: {model_c}"
        )
        if mode is DebateMode.DEVTEAM:
            topic_label = "开发主题"
        elif mode is DebateMode.BRAINSTORM:
            topic_label = "主题"
        else:
            topic_label = "辩题"
        self.lbl_topic_show.setText(
            f"{topic_label}：{topic_text or '（未设置）'}"
        )

    @staticmethod
    def _topic_label_text(cfg: SessionConfig) -> str:
        """按模式给出「标签：主题」文本（主窗口/提示行共用）。"""
        if cfg.mode is DebateMode.DEVTEAM:
            return f"开发主题：{cfg.topic}"
        if cfg.mode is DebateMode.BRAINSTORM:
            return f"主题：{cfg.topic}"
        return f"辩题：{cfg.topic}"

    def _c_ui_terms(self, mode: DebateMode | None = None) -> dict[str, str]:
        """C 角色区的界面术语（按运行模式）。

        返回 {act, evidence, output, action}：
          - act：C 正在做的动作（评估中/引导中/评测中）
          - evidence：证据块标题（漂移证据/纠偏证据/工程评估）
          - output：产出评估标题（推理链/产出评估/架构·性能·安全评估）
          - action：对 A/B 的行动提醒词（提醒双方/引导双方/指导 D 与 E）
        """
        mode = mode if mode is not None else self._current_mode
        if mode is DebateMode.DEVTEAM:
            return {
                "act": "评测",
                "evidence": "工程评估",
                "output": "架构·性能·安全评估",
                "action": "指导 D 与 E",
            }
        if mode is DebateMode.BRAINSTORM:
            return {
                "act": "引导",
                "evidence": "纠偏证据",
                "output": "产出评估",
                "action": "引导双方",
            }
        return {
            "act": "监察",
            "evidence": "漂移证据",
            "output": "推理链",
            "action": "提醒双方",
        }

    # -- 配置读写（v2.4.0：模型设置存于 self.config，编辑走设置窗口） ------

    def _load_config_into_ui(self) -> None:
        cfg = self.config
        self._refresh_mode_ui(cfg.mode)

    def collect_config(self) -> SessionConfig:
        """主窗口的配置 = 内存中的 self.config（设置窗口保存后更新）。"""
        return copy.deepcopy(self.config) if self.config is not None else SessionConfig()

    # -- 设置窗口 ----------------------------------------------------------

    def apply_cli_config(self, *, topic: str | None = None,
                         mode: str | None = None,
                         log_root: str | None = None) -> None:
        """应用命令行传入的配置（管理器子任务场景）。

        - topic：覆盖主题（界面显示同步）
        - mode：覆盖模式（debate/brainstorm）
        - log_root：会话日志根目录（每个子任务独立，避免并发写互相干扰）
        """
        from models import DebateMode  # noqa: F401  顶部引入，mode 可选时也能用
        cfg = self.collect_config()
        if topic:
            cfg.topic = topic
        if mode:
            try:
                cfg.mode = DebateMode(mode)
            except ValueError:
                pass
        if log_root:
            cfg.log_root = log_root
        self.config = cfg
        self._current_mode = cfg.mode
        self._refresh_mode_ui(cfg.mode)
        self.lbl_topic_show.setText(self._topic_label_text(cfg))
        self.lbl_topic_side.setText(cfg.topic or "（未设置）")
        self.status.showMessage(f"已加载子任务配置：{cfg.topic}")

    def _on_open_settings(self) -> None:
        """打开设置窗口；保存后更新 self.config 并落盘。"""
        if self.orchestrator is not None and self.orchestrator.is_running:
            QMessageBox.information(
                self, "提示",
                "对话运行中，设置修改将在下次启动会话时生效。",
            )
        dlg = SettingsDialog(self.collect_config(), parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_cfg = dlg.collect_config()
            self.config = new_cfg
            self._current_mode = new_cfg.mode
            if self.autosave_on_start:
                save_config(new_cfg, path=self._config_path or None)
            self._refresh_mode_ui(new_cfg.mode)
            self.status.showMessage("设置已保存并生效（下次启动会话使用新配置）")

    # -- 控制逻辑 ----------------------------------------------------------

    def _validate(self, cfg: SessionConfig) -> str:
        mode = cfg.mode
        for sp, spk in ((cfg.speaker_a, Speaker.A), (cfg.speaker_b, Speaker.B)):
            if not sp.base_url.strip():
                return f"{SpeakerRole.label(spk, mode)} 未填写接口地址"
            if not sp.model.strip():
                return f"{SpeakerRole.label(spk, mode)} 未填写模型名"
        # C 可选：填写了才参与（未填写时自动跳过评估，不阻塞对弈）
        if cfg.speaker_c.base_url.strip() and not cfg.speaker_c.model.strip():
            return f"{SpeakerRole.label(Speaker.C, mode)} 已填接口地址，但未填写模型名"
        if not cfg.topic.strip():
            return "请先填写辩题/主题/开发主题"
        return ""

    def _on_start_toggle(self) -> None:
        """开始/暂停/继续 单按钮开关。

        - 空闲（IDLE/STOPPED/ERROR）：启动新对话（原 _on_start）；
        - 运行中（RUNNING）：暂停对话（原 _on_pause 的暂停分支）；
        - 已暂停（PAUSED）：继续对话（原 _on_pause 的继续分支）。
        """
        if self.orchestrator is not None:
            state = self.orchestrator.state
            if state is RunState.RUNNING:
                self.orchestrator.pause()
                self.btn_start.setText("继续")
                self.status.showMessage("已暂停")
                return
            if state is RunState.PAUSED:
                self.orchestrator.resume()
                self.btn_start.setText("暂停")
                self.status.showMessage("已继续")
                return
        cfg = self.collect_config()
        err = self._validate(cfg)
        if err:
            QMessageBox.warning(self, "配置不完整", err)
            return

        self.config = cfg
        self._current_mode = cfg.mode
        if self.autosave_on_start:
            # R6+A4：子任务（--config 独立配置）保存写回独立文件，绝不触碰
            # 全局 config.json；无独立配置时才写全局（原子写+跨进程锁）。
            save_config(cfg, path=self._config_path or None)

        self._history_md.clear()
        self._history_md_c.clear()
        self._stream_txt.clear()
        self._stream_order.clear()
        self.transcript.clear()
        self.judge_view.clear()
        self.lbl_topic_show.setText(
            self._topic_label_text(cfg)
        )
        self._refresh_mode_ui(cfg.mode)
        self.lbl_estimate.setText("")

        from orchestrator import Orchestrator
        try:
            self.orchestrator = Orchestrator(
                cfg,
                on_event=lambda t, p: self.bridge.event.emit(t, p),
                log_root=Path(cfg.log_root) if cfg.log_root else None,
            )
        except OSError as exc:
            self.orchestrator = None
            QMessageBox.critical(self, "启动失败", str(exc))
            self._set_running_state(RunState.IDLE)
            return
        self.orchestrator.start()

        self.lbl_logdir.setText(f"日志：{self.orchestrator.session_dir}")
        mode_label = cfg.mode.label
        if cfg.mode is DebateMode.DEVTEAM:
            kickoff_note = "，由架构评测师 F 发布技术基线"
        elif cfg.mode is DebateMode.BRAINSTORM:
            kickoff_note = "，由引导者 C 开场出题"
        else:
            kickoff_note = "，含评估方 C"
        self._append_system(
            f"会话已启动（v{VERSION} · {mode_label}模式{kickoff_note}）。"
            f"日志目录：{self.orchestrator.session_dir}"
        )
        self._set_running_state(RunState.RUNNING)
        self.status.showMessage("对话进行中…")

    def _load_resume(self, prompt_dir: str) -> None:
        """从指定会话目录的 state.json 恢复（--resume 入口）。

        恢复成功后：清空界面缓存、重建历史渲染、编排器自动从
        快照的 last_turn+1 继续运行。
        """
        from orchestrator import Orchestrator

        sdir = Path(prompt_dir)
        state_path = sdir / "state.json"
        if not sdir.exists() or not sdir.is_dir():
            QMessageBox.critical(self, "恢复失败", f"会话目录不存在:\n{sdir}")
            return
        if not state_path.exists():
            QMessageBox.critical(
                self, "恢复失败",
                f"会话目录中没有状态快照 state.json（可能从未运行过，"
                f"或版本过旧不支持断点恢复）:\n{state_path}",
            )
            return

        if self.orchestrator is not None and self.orchestrator.is_running:
            QMessageBox.information(self, "提示", "对话正在进行中，无法同时恢复。")
            return

        try:
            orch = Orchestrator.resume_from_state(
                sdir,
                on_event=lambda t, p: self.bridge.event.emit(t, p),
            )
        except Exception as exc:
            QMessageBox.critical(self, "恢复失败", f"读取状态快照失败:\n{exc}")
            return

        self.orchestrator = orch
        cfg = orch.config
        self.config = cfg
        self._current_mode = cfg.mode
        self._history_md.clear()
        self._history_md_c.clear()
        self._stream_txt.clear()
        self._stream_order.clear()
        self.transcript.clear()
        self.judge_view.clear()
        self.lbl_topic_show.setText(self._topic_label_text(cfg))
        self._refresh_mode_ui(cfg.mode)
        self.lbl_estimate.setText("")

        # 恢复历史正文
        turns = orch.ctx.all_turns
        n_restored = 0
        for t in turns:
            if t.failed:
                continue
            if (t.question or "").strip():
                self._append_message(
                    Speaker.A.value, t.index, t.question,
                )
                n_restored += 1
            if (t.answer or "").strip():
                self._append_message(
                    Speaker.B.value, t.index, t.answer,
                )
                n_restored += 1
        # 恢复 C 判定记录（从 memory/checkpoints 无法还原 reminder 全文，
        # 但 events.jsonl 中的 judge 事件可回放——此处用统计作摘要展示）
        if orch.stats.judgements:
            self._append_system(
                f"已从断点恢复会话：{n_restored} 条 A/B 发言、"
                f"C 判定 {orch.stats.judgements} 次。"
            )

        self.lbl_logdir.setText(f"日志：{orch.session_dir}")
        self._append_system(
            f"已从断点恢复（v{VERSION} · {cfg.mode.label}模式），"
            f"历史 {len(turns)} 轮，即将从第 {len(turns) + 1} 轮继续。"
        )
        # 立即刷新统计（快照已恢复，无需等待内部推送）
        try:
            self._apply_stats(orch.stats.snapshot())
        except Exception:
            pass
        orch.start()
        self._set_running_state(RunState.RUNNING)
        self.status.showMessage("断点恢复完成，对话继续中…")

    def _on_stop(self) -> None:
        if self.orchestrator is None:
            return
        if not self.orchestrator.is_running:
            self.status.showMessage("当前没有正在进行的对话。")
            return
        mode = self.config.stop_mode if self.config else StopMode.GRACEFUL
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

    # -- 运行参数（已移入设置窗口，主窗口不再有热更新控件） --------------

    # -- 配置按钮 ----------------------------------------------------------

    def _on_save_config(self) -> None:
        cfg = self.collect_config()
        # R6：子任务（--config 独立配置）保存写回独立文件，不触碰全局 config.json
        target = self._config_path or None
        if save_config(cfg, path=target):
            self.status.showMessage(
                "配置已保存（密钥本机加密存储，配置文件内脱敏）"
                + (f"\n独立配置：{self._config_path}" if self._config_path else "")
            )
        else:
            QMessageBox.warning(self, "保存失败", "配置写入失败，请检查目录权限。")

    def _on_load_config(self) -> None:
        cfg = load_config(self._config_path or None)
        self.config = cfg
        self._load_config_into_ui()
        self.status.showMessage("已加载已保存的配置")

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
        self._history_md.clear()
        self._history_md_c.clear()
        self._stream_txt.clear()
        self._stream_order.clear()
        self._render_timer_t.stop()
        self._render_timer_j.stop()

    # -- 事件处理（主线程）------------------------------------------------

    # -- Markdown + 流式渲染核心（v2.4.0 全量重渲染） ----------------------

    def _append_message(self, speaker: str, turn: int, text: str) -> None:
        """整段 A/B 消息落定（流式结束或非流式路径）。

        把消息追加到片段队列，然后触发对主对话区（黑底亮字）的全量重渲染。
        """
        seg = self._fmt_message(speaker, turn, text)
        self._history_md.append(seg)
        self._stream_txt.pop(speaker, None)
        if speaker == Speaker.C.value:
            self._render_timer_j.stop()
        else:
            self._render_timer_t.stop()
        self._render_transcript()

    @staticmethod
    def _now() -> str:
        """当前日期时间（消息落定时间戳）。"""
        from datetime import datetime
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _fmt_message(self, speaker: str, turn: int, text: str, ts: str | None = None) -> str:
        """A/B 消息 → Markdown 片段（彩色角色名 + 第 N 轮 + 日期时间 + 浅色正文）。

        头部用角色专属亮色（A 蓝 / B 绿），时间戳用不同亮色突出；
        正文文字套角色浅亮色（A 浅蓝 / B 浅绿），块级 Markdown 结构保留解析。
        """
        mode = self._current_mode
        if speaker == Speaker.A.value:
            name, color, ts_color = SpeakerRole.label(Speaker.A, mode) + " A", "#9cc8ff", "#a8d4ff"
        elif speaker == Speaker.B.value:
            name, color, ts_color = SpeakerRole.label(Speaker.B, mode) + " B", "#8fe0a8", "#a8ecc0"
        else:
            name, color, ts_color = SpeakerRole.label(Speaker.C, mode) + " C", "#e0a84c", "#e8c078"
        ts = ts or self._now()
        # 正文文字亮色：A 浅蓝 / B 浅绿 / C 金色
        body_color = {"A": "#c4e6ff", "B": "#d2f5dd"}.get(speaker, "#f0d9a8")  # v2.6.1 提亮：深底对比度不足修复
        body = self._colorize_body(text, body_color)
        return (
            f'<span style="color:{color}; font-weight:700;">{name}</span>'
            f'<span style="color:{ts_color}; font-size:11px;">　🕐 {ts}</span>'
            f'<span style="color:#8a96a8;">　第 {turn} 轮</span>\n\n{body}'
        )

    def _fmt_system(self, text: str) -> str:
        return (f'<span style="color:#8b95a3; font-size:12px;">〔系统 {self._now()}〕'
                f'{self._esc(text)}</span>')

    def _apply_full_render(self, widget: QTextBrowser, markdown: str, streaming: bool = False) -> None:
        """全量 setMarkdown 重渲染 + 滚动定位（渲染期间冻结视口防闪烁）。

        - 流式输出过程中（streaming=True）：滚动条**自动定位到底部**，
          保证新内容实时可见（用户无需手动滚动）；
        - 定稿/非流式（streaming=False）：若勾选「自动滚动」则滚到底，
          否则保持原有滚动比例。

        v2.5.1：frozen 标志用 try/finally 保护，任何异常都不会把
        _render_frozen 卡死为 True（此前某次渲染抛错会永久冻结视口，
        表现为对话区“空白/不刷新”）。
        """
        sb = widget.verticalScrollBar()
        maxv = sb.maximum()
        ratio = (sb.value() / maxv) if maxv > 0 else 1.0
        frozen = False
        if streaming and not self._render_frozen:
            widget.setUpdatesEnabled(False)
            self._render_frozen = True
            frozen = True
        try:
            widget.setMarkdown(markdown or "")
            if streaming or self.chk_autoscroll.isChecked():
                sb.setValue(sb.maximum())
            else:
                nv = int(sb.maximum() * ratio) if sb.maximum() > 0 else 0
                sb.setValue(nv)
        finally:
            if frozen:
                widget.setUpdatesEnabled(True)
                widget.viewport().update()
                self._render_frozen = False

    def _render_transcript(self) -> None:
        """全量重渲染主对话区（A/B 消息 + 流式中文本）。

        顺序由片段队列保证；流式片段引用 _stream_txt 的最新累积文本。

        v2.5.1 窗口化：只把最近 MAX_VISIBLE_BLOCKS 个片段交给引擎渲染，
        更早的历史片段折叠成单行占位符（count 行），避免全量 document
        无限膨胀导致的渲染瀑布（400-600ms/次）占满 UI 线程。
        """
        parts_all = list(self._history_md)
        total = len(parts_all)
        # 取窗口内的片段（保留最近 MAX_VISIBLE_BLOCKS 个定稿消息 + 流式中片段）
        visible = list(parts_all[-MAX_VISIBLE_BLOCKS:])
        # 流式中片段（按 _stream_order 顺序追加，保持 A/B 交错顺序）
        for k in self._stream_order:
            if k in self._stream_txt:
                visible.append(self._fmt_stream_message(k, self._stream_txt[k]))
        if total > MAX_VISIBLE_BLOCKS:
            hidden = total - MAX_VISIBLE_BLOCKS
            head = (
                f'<span style="color:#8b95a3; font-size:12px;">'
                f'〔折叠历史 · 第 1～{hidden} 条片段 · 共 {total} 条 · '
                f'可在运行目录 logs/…/transcript.md 查看完整记录〕</span>'
            )
            md = head + "\n\n---\n\n" + "\n\n---\n\n".join(visible)
        else:
            md = "\n\n---\n\n".join(visible)
        streaming = bool(self._stream_txt)
        self._apply_full_render(self.transcript, md, streaming=streaming)

        # 窗口收缩时把滚动条最后一次拉到底（定稿消息后自动到底）
        if streaming or self.chk_autoscroll.isChecked():
            self.transcript.verticalScrollBar().setValue(
                self.transcript.verticalScrollBar().maximum())

    def _fmt_stream_message(self, speaker: str, text: str) -> str:
        """流式中的 A/B 消息：带「流式输出中」标记的 Markdown 片段（真实轮次未知，
        用占位标题，落定时由 _append_message 替换为正式标题）。"""
        mode = self._current_mode
        if speaker == Speaker.A.value:
            name, color, ts_color = SpeakerRole.label(Speaker.A, mode) + " A", "#9cc8ff", "#a8d4ff"
        else:
            name, color, ts_color = SpeakerRole.label(Speaker.B, mode) + " B", "#8fe0a8", "#a8ecc0"
        body_color = {"A": "#c4e6ff", "B": "#d2f5dd"}.get(speaker, "#d2f5dd")  # v2.6.1 提亮
        return (
            f'<span style="color:{color}; font-weight:700;">{name}</span>'
            f'<span style="color:{ts_color}; font-size:11px;">　🕐 {self._now()}</span>'
            f'<span style="color:#8a96a8;">　流式输出中…</span>\n\n'
            f'{self._colorize_body(text, body_color)}'
        )

    def _render_judge(self) -> None:
        """全量重渲染 C 角色区（暖色背景，判定/证据/矛盾/提醒）。

        v2.5.1：同样窗口化（保留最近 MAX_VISIBLE_BLOCKS 条判定），
        防止 C 区 document 无限膨胀拖慢渲染。
        """
        segs = list(self._history_md_c)
        folded_head = ""
        if len(segs) > MAX_VISIBLE_BLOCKS:
            hidden = len(segs) - MAX_VISIBLE_BLOCKS
            folded_head = (
                f'<span style="color:#a89a7c; font-size:12px;">'
                f'〔折叠历史 · 前 {hidden} 条判定已折叠〕</span>'
            )
            segs = segs[-MAX_VISIBLE_BLOCKS:]
        md = "\n\n---\n\n".join(segs)
        if folded_head:
            md = folded_head + "\n\n---\n\n" + md
        stream = self._stream_txt.get(Speaker.C.value)
        if stream:
            terms = self._c_ui_terms()
            head = (f'<span style="color:#e0a84c; font-weight:700;">C 评测中…</span>'
                    f'<span style="color:#c8b070; font-size:11px;">　🕐 {self._now()}</span>'
                    f'<span style="color:#a89a7c;">（流式输出 · {terms["act"]}）</span>')
            md = (md + "\n\n---\n\n" if md else "") + f"{head}\n\n{stream}"
        self._apply_full_render(self.judge_view, md, streaming=bool(stream))

    def _append_system(self, text: str) -> None:
        self._history_md.append(self._fmt_system(text))
        self._render_transcript()

    def _append_judge(self, payload: dict) -> None:
        """C 判定/引导结果落定（暖色卡片，Markdown 结构）。"""
        seg = self._fmt_judge(payload)
        self._history_md_c.append(seg)
        self._stream_txt.pop(Speaker.C.value, None)
        self._render_timer_j.stop()
        self._render_judge()

    def _fmt_judge(self, payload: dict) -> str:
        """C 判定 → Markdown 片段（引用块头部 + 列表 + 提醒高亮）。"""
        verdict = str(payload.get("verdict_label", payload.get("verdict", "?")))
        color = {
            "未离题": "#7fd08a",
            "轻度漂移": "#e0a84c",
            "严重离题": "#e06565",
        }.get(verdict, "#f0e8d5")
        terms = self._c_ui_terms()
        turn = payload.get("turn", "?")
        head = (f'<span style="color:{color}; font-weight:700;">⚖ 第 {turn} 轮{terms["act"]}'
                f'　结论：{verdict}</span>'
                f'<span style="color:#c8b070; font-size:11px;">　🕐 {self._now()}</span>')

        reasons = payload.get("reasons") or []
        conflicts = payload.get("logic_conflicts") or []
        chain = payload.get("chain_assessment") or ""
        reminder = payload.get("reminder") or ""
        mup = payload.get("memory_updates") or []

        lines: list[str] = [head]
        if reasons:
            lines.append(f"**{terms['evidence']}**")
            lines.extend(f"- {r}" for r in reasons)
        if conflicts:
            lines.append("**工程/逻辑问题**")
            lines.extend(f"- ⚠ {c}" for c in conflicts)
        if chain:
            lines.append(f"**{terms['output']}**：{chain}")
        md_body = "\n".join(lines)
        if reminder:
            lines.append('')
            lines.append(f'<span style="color:#eadaa8; font-weight:700;">{terms["action"]}：</span>'
                         f'<span style="color:#f3e9d2;">{self._esc(reminder)}</span>')
            md_body = "\n".join(lines)
        if mup:
            md_body += ('\n\n<span style="color:#a89a7c; font-size:12px;">'
                        f'记忆更新：{self._esc("；".join(mup)[:180])}</span>')
        # 引用块包裹为暖色卡片样式（blockquote CSS 有暖色左边框）
        return f"> {md_body.replace(chr(10), chr(10) + '> ')}" if md_body else "> （无详细内容）"

    def _on_stream_delta(self, payload: dict) -> None:
        """流式增量：累积文本后**节流合并**渲染（v2.4.2 防闪动）。

        SSE 高频 chunk 到达时只累积文本 + 标记脏，由 50ms 单发定时器
        批量触发一次全量重渲染，避免每个 chunk 都销毁/重建 document
        导致的闪烁。落定后的消息仍走 _append_message 立即渲染。
        """
        speaker = str(payload.get("speaker", "A"))
        delta = str(payload.get("delta", ""))
        old = self._stream_txt.get(speaker, "")
        self._stream_txt[speaker] = old + delta
        if speaker not in self._stream_order:
            self._stream_order.append(speaker)
        if speaker == Speaker.C.value:
            if not self._render_timer_j.isActive():
                self._render_timer_j.start()
        else:
            if not self._render_timer_t.isActive():
                self._render_timer_t.start()

    def _on_stream_restart(self, payload: dict) -> None:
        """流式重试：清空上一段半成品，重新开始。"""
        speaker = str(payload.get("speaker", "A"))
        self._stream_txt.pop(speaker, None)
        if speaker == Speaker.C.value:
            self._render_timer_j.stop()
            self._render_judge()
        else:
            self._render_timer_t.stop()
            self._render_transcript()
        self.status.showMessage(f"{speaker} 正在重新生成（重试）…")

    @staticmethod
    def _esc(text: str) -> str:
        return (
            str(text)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    #: 行首块级 Markdown 语法（标题/列表/引用/表格/代码块）——整段保持裸文本交给引擎解析
    _BLOCK_RE = re.compile(r"^[ \t]*(#{1,6} |[-*+>]|\d+\. |```|~{3,}| {4})")
    #: 内联 Markdown 语法标记（**加粗** / *斜体* / `代码` / [链接](url) / ![图](url) / <del>）
    _INLINE_RE = re.compile(
        r"(\*\*[^*]+\*\*|\*[^*\n]+|~~[^~\n]+~~|`[^`\n]+`|\[[^\]\n]+\]\([^)\n]+\)|!\[[^\]\n]+\]\([^)\n]+\))"
    )

    def _colorize_body(self, text: str, color: str) -> str:
        """正文着色：不破坏 Markdown 结构的前提下让正文文字带上角色亮色。

        - 块级语法段（标题/列表/引用/表格/代码块）保持裸文本，交给 setMarkdown 解析；
        - 纯文字/内联格式段手工转 HTML（**加粗**→<b>、`代码`→<code>、换行→<br>），
          整段套角色浅色 span —— 实测 setMarkdown 中 span 包裹段落内换行会折叠，
          因此行内换行先转 <br>。
        """
        body = (text or "").strip() or "（空）"
        out_parts = []
        for para in body.split("\n\n"):
            p = para.strip()
            if not p:
                out_parts.append("")
                continue
            # 块级语法段：裸保留
            if self._BLOCK_RE.match(p) or "```" in p:
                out_parts.append(p)
                continue
            # 纯文本/内联段：手工内联渲染 + 整段浅色
            html = []
            pos = 0
            for m in self._INLINE_RE.finditer(p):
                html.append(self._esc(p[pos:m.start()]))
                tok = m.group(0)
                if tok.startswith("**") and tok.endswith("**"):
                    html.append(f"<b>{self._esc(tok[2:-2])}</b>")
                elif tok.startswith("*") and tok.endswith("*"):
                    html.append(f"<i>{self._esc(tok[1:-1])}</i>")
                elif tok.startswith("~~"):
                    html.append(f"<s>{self._esc(tok[2:-2])}</s>")
                elif tok.startswith("`"):
                    html.append(f"<code>{self._esc(tok[1:-1])}</code>")
                else:  # 链接/图片
                    m2 = re.match(r"!?\[([^\]\n]*)\]\(([^)\n]+)\)", tok)
                    if m2:
                        url = m2.group(2)
                        html.append(f'<a href="{self._esc(url)}">{self._esc(m2.group(1)) or self._esc(url)}</a>')
                    else:
                        html.append(self._esc(tok))
                pos = m.end()
            html.append(self._esc(p[pos:]))
            inner = "".join(html).replace("\n", "<br>")
            out_parts.append(f'<span style="color:{color};">{inner}</span>')
        return "\n\n".join(out_parts)

    def _on_event(self, event_type: str, payload: dict) -> None:
        if event_type == "message":
            # 整段消息到达：流式文本落定为正式消息
            speaker = payload.get("speaker", "A")
            self._append_message(
                speaker,
                int(payload.get("turn", 0)),
                payload.get("text", ""),
            )
        elif event_type == "stream_delta":
            self._on_stream_delta(payload)
        elif event_type == "stream_restart":
            self._on_stream_restart(payload)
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
        elif event_type == "code_sink":
            # devteam 代码落盘事件：状态栏报落盘统计（不刷对话区）
            written = payload.get("written", 0)
            paths = payload.get("paths") or []
            n = len(paths)
            if n:
                joined = ", ".join(paths[:3])
                if n > 3:
                    joined += f" 等 {n} 个文件"
                self._append_system(
                    f"💾 代码落盘（第{payload.get('turn', '?')}轮）："
                    f"{joined}（{written} 个新增）"
                )
        elif event_type == "code_sink_commit":
            self.status.showMessage(
                f"已提交代码版本：第{payload.get('turn', '?')}轮 {payload.get('count', 0)} 个文件"
            )
        elif event_type == "exec_sandbox":
            # devteam 执行沙箱事件（v2.14.3）：真实 pytest/py_compile 结果
            pf = payload.get("pytest_passed", 0)
            pfail = payload.get("pytest_failed", 0)
            ce = payload.get("py_fail", 0)
            ok = not payload.get("has_failure")
            turn = payload.get("turn", "?")
            if ok:
                self._append_system(
                    f"🧪 真实验证（第{turn}轮）：py_compile ✓ · pytest {pf} 通过"
                    + (f" {pfail} 失败" if pfail else "")
                )
            else:
                self._append_system(
                    f"🧪 真实验证（第{turn}轮）：**发现失败** → pytest {pf}通过/"
                    f"{pfail}失败，py_compile {ce} 处语法错误；已回填 E 下一轮"
                )
            self.status.showMessage(
                f"沙箱验证（第{turn}轮）：py_compile 失败{ce} · pytest {pf}通过/{pfail}失败"
            )
        elif event_type == "judge":
            # C 判定到达：流式文本落定为正式判定
            self._append_judge(payload)
            terms = self._c_ui_terms()
            self.status.showMessage(f"C {terms['act']}完成：{payload.get('verdict_label','')}")
        elif event_type == "finished":
            turns = payload.get("turns", 0)
            mem = payload.get("memory") or {}
            terms = self._c_ui_terms()
            self._append_system(
                f"会话结束。共完成 {turns} 轮。"
                f"C 角色{terms['act']} {payload.get('judgements', 0)} 次；"
                f"记忆：论点{mem.get('arguments', 0)}/共识{mem.get('consensus', 0)}"
                f"/冲突{mem.get('conflicts', 0)}。"
                f"记录：{payload.get('session_dir', '')}"
            )
            self._set_running_state(RunState.STOPPED)
            self.status.showMessage("已停止")

    def _set_running_state(self, state: RunState) -> None:
        self.card_status.value.setText(state.label)
        running = state in (RunState.RUNNING, RunState.PAUSED, RunState.STOPPING)
        # 单开关按钮：空闲可「开始对话」；运行可「暂停」；暂停可「继续」；
        # 停止中不可点（等待收敛）。
        self.btn_start.setEnabled(not running or state is RunState.PAUSED)
        self.btn_stop.setEnabled(running)
        if state is RunState.PAUSED:
            self.btn_start.setText("继续")
        elif state is RunState.RUNNING:
            self.btn_start.setText("暂停")
        else:
            self.btn_start.setText("开始对话")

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
            snap = self.orchestrator.stats.snapshot()
            self._apply_stats(snap)
            # 实时镜像：把窗口正在显示的 stats 快照落盘到会话目录 live_stats.json。
            # 多任务管理器据此读取——保证管理器列表显示的 token/轮次 与子任务
            # 窗口卡片 100% 一致（「以子任务为准」）。原子写（tmp + rename），
            # 每次刷新（2s）覆盖，管理器 3s 轮询读到的是最新窗口值。
            try:
                sdir = self.orchestrator.session_dir
                if sdir is not None:
                    payload = {"valid": True, **snap}
                    dst = sdir / "live_stats.json"
                    # 直接覆盖写（不 tmp+rename）：unlink+rename 原子流程会触发
                    # 文件安全层删除拦截（SAFE_DELETE），导致 GUI 主循环挂起假死
                    # ——具身智能每次启动 2-4 分钟即 rc=1 被重启循环的根因。
                    # 覆盖写无删除语义，2s 频次下瞬时崩溃数据损失可忽略。
                    dst.write_text(
                        json.dumps(payload, ensure_ascii=False, indent=1),
                        encoding="utf-8",
                    )
            except Exception:  # noqa: BLE001  写盘失败不影响界面
                pass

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

def _parse_cli_args(argv: list[str] | None = None) -> dict:
    """解析命令行参数（管理器拉起独立 v2 实例时使用）。

    返回 dict，包含：
      resume_dir     --resume <会话目录>（断点恢复，已有）
      window_title  --window-title <标题>（覆盖窗口标题，管理器设任务名）
      topic        --topic <主题>（覆盖 config.topic）
      mode         --mode <debate|brainstorm>（覆盖 config.mode）
      log_root     --log-root <目录>（会话日志根目录，每子任务独立）
      config_path  --config <配置文件>（R6：子任务独立配置文件，避免互踩全局 config）
      auto_start   是否自动开始（--auto-start）
    """
    args = list(argv if argv is not None else sys.argv)
    out: dict = {
        "resume_dir": None,
        "window_title": None,
        "topic": None,
        "mode": None,
        "log_root": None,
        "config_path": None,
        "auto_start": False,
    }

    def _next(idx: int, name: str) -> tuple[str, int]:
        """取 --name 后的值；值不含 -- 前缀。"""
        if idx + 1 < len(args) and args[idx + 1] and not args[idx + 1].startswith("--"):
            return args[idx + 1], idx + 2
        return "", idx + 1

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--resume":
            out["resume_dir"], i = _next(i, arg)
            continue
        if arg == "--window-title":
            out["window_title"], i = _next(i, arg)
            continue
        if arg == "--topic":
            out["topic"], i = _next(i, arg)
            continue
        if arg == "--mode":
            out["mode"], i = _next(i, arg)
            continue
        if arg == "--log-root":
            out["log_root"], i = _next(i, arg)
            continue
        if arg == "--config":
            out["config_path"], i = _next(i, arg)
            continue
        if arg == "--role":
            # 单 exe 多角色：--role game 表示本进程是博弈模块（entry.py 已剥离，
            # 此处兜底直接运行 gui.py 的场景），跳过 flag 及其值即可。
            if i + 1 < len(args) and not args[i + 1].startswith("--"):
                i += 2
            else:
                i += 1
            continue
        if arg == "--auto-start":
            out["auto_start"] = True
        i += 1
    return out


def run_app(argv: list[str] | None = None) -> int:
    cli = _parse_cli_args(argv)
    auto_start = cli["auto_start"]
    resume_dir = cli["resume_dir"]

    # QApplication 只接收 [程序名]：Qt 6 对未知业务参数（--config/--topic 等）
    # 会报 UNKNOWN_OPTION 并 qFatal 退出（PyInstaller 下暴露为窗口不出现）。
    # 业务参数全部由 _parse_cli_args 手动解析，不进入 Qt。
    _qv = list(argv if argv is not None else sys.argv)
    _qt_argv = [_qv[0]] if _qv else [sys.argv[0]]
    app = QApplication.instance() or QApplication(_qt_argv)
    app.setStyleSheet(STYLE + STATS_STYLE)

    # 窗口/任务栏图标：优先加载内嵌/源码 assets/app.ico（打包环境经 sys._MEIPASS
    # 找到 --add-data 带入的资产），找不到时 exe 自身已嵌入同一图标作兜底。
    try:
        _icon = _asset_path("app.ico")
        if _icon:
            app.setWindowIcon(QIcon(str(_icon)))
    except Exception:  # noqa: BLE001
        pass

    # R6 会话隔离：--config 指向子任务独立配置文件时，先加载它（含真实密钥还原），
    # 后续 apply_cli_config 在此基础上覆盖 topic/mode/log_root。
    if cli["config_path"]:
        try:
            from config import load_config
            from pathlib import Path
            from models import SessionConfig
            cfg = load_config(cli["config_path"])
            SessionConfig.__new__  # noqa: B018  保持引用明确
            MainWindow._CLI_CONFIG = cfg
        except Exception:  # noqa: BLE001
            MainWindow._CLI_CONFIG = None
    else:
        MainWindow._CLI_CONFIG = None

    # 多实例：--window-title 覆盖窗口标题（管理器子任务名）
    if cli["window_title"]:
        MainWindow.WINDOW_TITLE_OVERRIDE = cli["window_title"]

    win = MainWindow()
    # 窗口图标（与 app 级一致，确保任务栏/标题栏显示应用图标）
    try:
        _icon = _asset_path("app.ico")
        if _icon:
            win.setWindowIcon(QIcon(str(_icon)))
    except Exception:  # noqa: BLE001
        pass
    win.show()

    # R6：记录独立配置路径，后续「保存配置」写回该文件而非全局 config.json
    if cli["config_path"]:
        win._config_path = cli["config_path"]

    # 多实例：外部传入 topic/mode/log-root，构造后立即覆盖 config 并应用
    # （--auto-start 时自动开始；否则显示在界面等用户点击开始）
    if cli["topic"] or cli["mode"] or cli["log_root"] or cli["config_path"]:
        win.apply_cli_config(
            topic=cli["topic"],
            mode=cli["mode"],
            log_root=cli["log_root"],
        )

    if resume_dir:
        QTimer.singleShot(500, lambda: win._load_resume(prompt_dir=resume_dir))
    elif auto_start:
        # v2.12 起「开始/暂停/继续」合并为单开关 _on_start_toggle（自动启动分支）
        QTimer.singleShot(800, win._on_start_toggle)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(run_app())
