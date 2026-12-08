"""多任务管理界面（manager_gui.py）。

在现有 v2 项目旁增加一个「任务管理」窗口，负责：
- 查看所有子任务状态（等待 / 运行中 / 完成 / 失败 / 已停止）
- 新增子任务（指定主题 / 模式 / 最大轮数）
- 启动 / 停止 / 删除子任务（可随时调整最大并发数）
- v2 主会话断点恢复：注册为子任务后**必须点击「启动选中」才续跑**
  （v2 启动权收归管理器，调度器不会自动拉起现有 v2 会话）
- 双击任务行：直接打开 v2 版程序自身界面（gui.py --resume 该会话），
  复用现有界面查看/操作会话，不另建详情窗口
- 设置最大并发数（同时运行的子任务数）

与现有 GUI 完全独立：不关闭、不干扰正在运行的 GUI 会话。
启动方式：
    .venv\\Scripts\\python.exe manager_gui.py
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

# ---------------------------------------------------------------------------
# 单实例互斥体（R2：防止双 manager 实例并发调度、双写 tasks.json）
# ---------------------------------------------------------------------------
#: 命名互斥体：同一会话同用户同时只能有一个管理器窗口。
#: 第二个实例启动时打开既有实例持有的 mutex，提示并尝试前置已有窗口后退出。
#: 注意：互斥体名须项目唯一——本目录是自 debate-arena-v2 拷贝的独立项目，
#: 若沿用原名会与原项目管理器（仍在运行）共享互斥体，永远误判「已在运行」。
_MANAGER_MUTEX_NAME = "Local\\TriLLMArena_MultiTaskManager_GM3_1_0"
# 关键坑（R2-修复1）：CreateMutexW **成功创建**新互斥体时不保证重置
# GetLastError，QApplication 深色样式绘制期间残留的 183 会让唯一实例
# 误判「已在运行」。必须先 SetLastError(0) 清零，再 CreateMutexW、读错误码。
# use_last_error=True：ctypes 需显式开启才能可靠读取 GetLastError。
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_set_last_error = _k32.SetLastError
_create_mutex_ex = _k32.CreateMutexW
_open_mutex = _k32.OpenMutexW
_acquire_err = ctypes.get_last_error  # type: ignore[attr-defined]

_ERROR_ALREADY_EXISTS = 183  # ERROR_ALREADY_EXISTS


def _manager_single_instance_gate() -> bool:
    """尝试获取单实例互斥体。

    返回 True：本实例是唯一实例（mutex 由进程持有，进程退出自动释放）；
    返回 False：已有实例在运行，本实例应退出。
    """
    _create_mutex_ex.restype = wintypes.HANDLE
    _create_mutex_ex.argtypes = [
        wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR,
    ]
    # 先清零 last-error：CreateMutex 成功时不保证重置 GetLastError，
    # 残留错误码（如 QApplication 绘制期间留下的 183）会导致唯一实例误判。
    _set_last_error(0)
    h = _create_mutex_ex(None, True, _MANAGER_MUTEX_NAME)
    if not h:
        return True   # 系统拒绝创建（罕见）——不阻塞启动
    err = _acquire_err()
    if err == _ERROR_ALREADY_EXISTS:
        _focus_existing_manager_window()
        return False
    # 持有互斥体直到进程结束：存到模块级防止被 GC 提前释放
    globals()["_manager_mutex_handle"] = h
    return True


def _focus_existing_manager_window() -> None:
    """找到已运行管理器的可见窗口并前置（尽力而为，失败不阻塞退出）。"""
    user32 = ctypes.windll.user32

    _SW_RESTORE_v = 9
    _HWND_TOPMOST = -1
    _HWND_NOTOPMOST = -2
    _SWP_NOSIZE = 0x0001
    _SWP_NOMOVE = 0x0002
    _SWP_NOACTIVATE = 0x0010

    def _enum_proc(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
        if "多任务管理器" in title and "三人博弈" in title:
            found.append(hwnd)
            return False
        return True

    found: list[int] = []
    user32.EnumWindows(ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(_enum_proc), 0)
    if not found:
        return
    hwnd = found[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, _SW_RESTORE_v)
    user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0,
                        _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE)
    user32.SetWindowPos(hwnd, _HWND_NOTOPMOST, 0, 0, 0, 0,
                        _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE)
    user32.SetForegroundWindow(hwnd)

from PySide6.QtCore import QSettings, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QColor, QIcon  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from version import (  # noqa: E402
    MANAGER_VERSION,
    TASKS_SCHEMA_VERSION,
    manager_full_title,
    manager_version_string,
    get_data_root,
    task_window_title,
)

# 数据根 = 源码时代码目录 / 打包时 exe 所在目录（保证 runner_logs/logs 在 exe 旁）
ROOT = get_data_root()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from task_runner import TaskRunner  # noqa: E402


def _asset_path(*parts: str) -> Path | None:
    """定位打包内嵌/源码 assets 资源（返回存在的路径或 None）。

    优先 PyInstaller 解压目录 sys._MEIPASS（--add-data 打包的资产落在此处），
    回退到源码目录 assets/。找不到返回 None 而非抛异常，
    调用方据此跳过图标设置（exe 自身已嵌入 exe 图标做兜底）。
    """
    for base in (
        getattr(sys, "_MEIPASS", None),
        ROOT,
    ):
        if not base:
            continue
        cand = Path(base) / "assets" / Path(*parts)
        if cand.exists():
            return cand
    return None

DARK_QSS = """
QMainWindow, QDialog { background: #12151a; }
QLabel { color: #d8dee8; font-size: 13px; }
QLineEdit {
    background: #1d222b; color: #e6e8eb; border: 1px solid #323a47;
    border-radius: 4px; padding: 5px 8px; font-size: 13px;
}
QSpinBox {
    background: #1d222b; color: #e6e8eb; border: 1px solid #323a47;
    border-radius: 4px; padding: 2px 6px;
}
QComboBox {
    background: #1d222b; color: #e6e8eb; border: 1px solid #323a47;
    border-radius: 4px; padding: 4px 8px; font-size: 13px;
}
QComboBox QAbstractItemView {
    background: #1d222b; color: #e6e8eb; selection-background-color: #1f6feb;
}
QPushButton {
    background: #1f6feb; color: white; border: none; border-radius: 4px;
    padding: 7px 16px; font-size: 13px; font-weight: 600;
}
QPushButton:hover { background: #2f7efb; }
QPushButton:disabled { background: #3a4350; color: #8a93a3; }
QPushButton#danger { background: #c0392b; }
QPushButton#danger:hover { background: #d64535; }
QTableWidget {
    background: #161a21; color: #d8dee8; border: 1px solid #2a3140;
    gridline-color: #242b37; font-size: 13px;
}
QTableWidget::item { padding: 4px 8px; }
/* 选中行高亮条：深蓝背景 + 左侧高亮边，保证在深色主题下清晰可见 */
QTableWidget::item:selected {
    background: #1f6feb; color: #ffffff;
    border-left: 3px solid #3fd97a;
}
QTableWidget:focus { border: 1px solid #2f7efb; }
QHeaderView::section {
    background: #1d222b; color: #aeb6c2; padding: 6px 8px;
    border: none; border-bottom: 1px solid #2a3140; font-weight: 600;
}
QTableWidget QTableCornerButton::section { background: #1d222b; border: none; }
QMessageBox { background: #12151a; }
QMessageBox QLabel { color: #d8dee8; }
"""

STATUS_COLORS = {
    "running": "#3fd97a",
    "waiting": "#e0a84c",
    "finished": "#6fa8ff",
    "error": "#e5534b",
    "stopped": "#8a93a3",
}

# 任务状态 → 中文显示（表格状态列 / 状态栏通报用）
STATUS_CN = {
    "running": "运行中",
    "waiting": "等待",
    "finished": "已完成",
    "error": "失败",
    "stopped": "已停止",
}

# 模式 → 中文显示（表格模式列）
MODE_CN = {
    "debate": "对抗辩论",
    "brainstorm": "头脑风暴",
    "devteam": "多人开发团队",
}

# Win32 窗口操作常量
_SW_RESTORE = 9
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010


def _focus_v2_window(pid: int, new_title: str | None = None) -> bool:
    """把 v2（gui.py）主窗口恢复到前台并激活。

    两段式匹配：先按「进程 PID（含 re-exec 后的子进程）」精确找；
    找不到再按标题特征全窗口兜底（防止 PID 树关系不完整）。若窗口处于
    最小化状态先恢复，再用「短暂置顶后取消」绕过 Windows 前台锁定，
    最后 SetForegroundWindow 激活。成功返回 True，否则 False。

    new_title：仅当通过 **PID 精确匹配** 找到窗口时才把标题改为该值
    （用于保证「任务名=窗口标题」）。标题兜底找到的窗口**不**改名——
    兜底可能命中无关窗口，改名会破坏其它程序（如管理器自身窗口）。
    """
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)  # noqa: N806

    def _match_pids() -> set:
        want = {pid}
        try:  # v2 GUI 可能 re-exec 换解释器：把该 PID 的子进程也纳入匹配
            import psutil  # noqa: PLC0415
            try:
                want.update(x.pid for x in psutil.Process(pid).children(recursive=True))
            except psutil.Error:
                pass
        except ImportError:
            pass
        return want

    def _collect(targets: set | None) -> list:
        out = []

        @WNDENUMPROC
        def _cb(hwnd, _lparam):  # noqa: ANN001
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if not length:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            # 管理器自身窗口（标题含「多任务管理器」）不是 v2 会话窗口，一律排除
            if "多任务管理器" in title:
                return True
            if targets is not None:
                # 精确按 PID 树匹配时：窗口标题可任意（子任务可自定义标题=任务名）
                pid_ = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_))
                if pid_.value not in targets:
                    return True
            else:
                # 标题兜底：只认 v2 系窗口（含自定义任务名的独立窗口均以
                # 「大模型对话博弈系统」或「三人博弈」为前缀）
                if "大模型对话博弈系统" not in title and "三人博弈" not in title:
                    return True
            out.append(hwnd)
            return True

        user32.EnumWindows(_cb, 0)
        return out

    # 第一段：PID 精确匹配（trusted —— 命中才允许改名）
    found_pid = _collect(_match_pids())
    if found_pid:
        hwnd = found_pid[0]
        if user32.IsIconic(hwnd):  # 最小化 -> 恢复
            user32.ShowWindow(hwnd, _SW_RESTORE)
        # 任务名=窗口标题：仅 PID 精确命中时统一标题（安全）
        if new_title:
            user32.SetWindowTextW(hwnd, new_title)
        # 短暂置顶再取消，把窗口抬到最前（绕过 Windows 前台锁定）
        user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0,
                            _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE)
        user32.SetWindowPos(hwnd, _HWND_NOTOPMOST, 0, 0, 0, 0,
                            _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE)
        user32.SetForegroundWindow(hwnd)
        return True

    # 第二段：标题兜底（仅前置，绝不改名——可能命中无关窗口）
    found = _collect(None)
    if not found:
        return False
    hwnd = found[0]
    if user32.IsIconic(hwnd):  # 最小化 -> 恢复
        user32.ShowWindow(hwnd, _SW_RESTORE)
    user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0,
                        _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE)
    user32.SetWindowPos(hwnd, _HWND_NOTOPMOST, 0, 0, 0, 0,
                        _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE)
    user32.SetForegroundWindow(hwnd)
    return True


class AddTaskDialog(QDialog):
    """新增子任务对话框。

    任务名称即窗口主题名（新建的子任务 v2 窗口主题=任务名，二者必须一致），
    不再单独填主题；轮次默认无限（由子任务窗口内自行决定停止）。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("新增子任务")
        self.setMinimumWidth(500)
        form = QFormLayout(self)

        self.edit_name = QLineEdit()
        self.edit_name.setPlaceholderText("任务名称（同时作为 v2 窗口的主题/辩题）")
        form.addRow("任务名称", self.edit_name)

        from PySide6.QtWidgets import QComboBox
        self.cmb_mode = QComboBox()
        self.cmb_mode.addItem("多人开发团队", "devteam")
        self.cmb_mode.addItem("头脑风暴", "brainstorm")
        self.cmb_mode.addItem("辩论", "debate")
        form.addRow("模式", self.cmb_mode)

        hint = QLabel("轮次：无限（由子任务窗口自行决定何时停止）")
        hint.setStyleSheet("color:#8a93a3; font-size:12px;")
        form.addRow("", hint)

        btns = QHBoxLayout()
        ok = QPushButton("创建")
        ok.clicked.connect(self.accept)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        btns.addStretch(1)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        form.addRow(btns)

    def values(self) -> tuple[str, str, int]:
        """返回 (name, mode, max_turns)；topic 强制与 name 一致，max_turns=0 无限。"""
        return (
            self.edit_name.text().strip(),
            self.cmb_mode.currentData(),
            0,
        )


class ManagerWindow(QMainWindow):
    """任务管理器主窗口。"""

    REFRESH_MS = 3000

    def __init__(self, runner: TaskRunner) -> None:
        super().__init__()
        self.runner = runner
        self.setWindowTitle(manager_full_title())
        # 窗口级图标（标题栏/任务栏）：与 exe 图标一致
        try:
            _icon = _asset_path("app.ico")
            if _icon:
                self.setWindowIcon(QIcon(str(_icon)))
        except Exception:  # noqa: BLE001
            pass
        self.resize(1020, 580)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        # ---- 顶部：标题 + 版本 + 并发数 ----
        top = QHBoxLayout()
        title = QLabel("子任务管理")
        title.setStyleSheet("font-size:16px; font-weight:700; color:#e6e8eb;")
        top.addWidget(title)
        ver = QLabel(f"{manager_version_string()} · schema v{TASKS_SCHEMA_VERSION}")
        ver.setStyleSheet("color:#8a93a3; font-size:12px;")
        top.addWidget(ver)
        top.addStretch(1)
        top.addWidget(QLabel("最大任务数:"))
        self.spin_concurrent = QSpinBox()
        self.spin_concurrent.setRange(-1, 8)
        self.spin_concurrent.setSpecialValueText("不限")
        self.spin_concurrent.setValue(runner.max_concurrent)
        self.spin_concurrent.setToolTip(
            "同时运行的任务上限：-1 = 不限（默认），创建多少任务就同时跑多少；\n"
            "设为 N 时，第 N+1 个任务将排队等待（状态=等待），有空位自动拉起。")
        self.spin_concurrent.valueChanged.connect(self._on_concurrent_changed)
        top.addWidget(self.spin_concurrent)
        root.addLayout(top)

        # ---- 表格 ----
        self.table = QTableWidget(0, 10)
        self.table.setHorizontalHeaderLabels(
            ["任务名", "主题", "模式", "状态", "轮次", "令牌数", "失败", "PID", "最近活跃", "日志目录"]
        )
        # 所有列 Interactive：用户可自由拖拽列边界调整宽度（含任务名/主题）。
        # 预设合理的初始宽度；窗口放大时保持用户设定，不强制拉伸。
        # 用户调整后的列宽经 QSettings 持久化，重启管理器后仍保留。
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        hdr.setStretchLastSection(False)
        hdr.setMinimumSectionSize(60)
        self._settings = QSettings("Tri-LLM-Arena", "manager-columns")
        default_widths = (160, 200, 64, 70, 60, 90, 56, 70, 84, 180)
        for c, w in enumerate(default_widths):
            saved = self._settings.value(f"col{c}", w, type=int)
            self.table.setColumnWidth(c, max(40, int(saved)))
        hdr.sectionResized.connect(self._on_column_resized)
        # 行高可调（尺寸可变）：行分隔线按住可垂直拖拽，行高变化持久化保留
        self.table.verticalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive)
        self.table.verticalHeader().setDefaultSectionSize(
            max(24, int(self._settings.value("rowHeight", 30, type=int))))
        self.table.verticalHeader().sectionResized.connect(
            self._on_row_resized)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        root.addWidget(self.table, 1)

        # ---- 底部按钮 ----
        bottom = QHBoxLayout()
        self.btn_add = QPushButton("＋ 新增子任务")
        self.btn_add.clicked.connect(self._on_add)
        self.btn_start = QPushButton("▶ 启动选中")
        self.btn_start.clicked.connect(self._on_start)
        self.btn_delete = QPushButton("删除选中")
        self.btn_delete.setObjectName("danger")
        self.btn_delete.clicked.connect(self._on_delete)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(self._refresh)
        bottom.addWidget(self.btn_add)
        bottom.addWidget(self.btn_start)
        bottom.addWidget(self.btn_delete)
        bottom.addStretch(1)
        self.lbl_hint = QLabel("提示：子任务常驻运行，删除任务才终止并清理其数据。")
        self.lbl_hint.setStyleSheet("color:#8a93a3; font-size:12px;")
        bottom.addWidget(self.lbl_hint)
        bottom.addWidget(self.btn_refresh)
        root.addLayout(bottom)

        # 状态栏
        self.statusBar().showMessage("多任务调度器运行中…（并发上限 %d）" % runner.max_concurrent)

        # 定时刷新
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(self.REFRESH_MS)
        self._refresh()

        # 启动后自动探测：若外部有正在运行的 v2 会话（cli.py / GUI），
        # 纳管为 adopted 子任务，让管理器准确反映真实运行状态。
        QTimer.singleShot(2000, self._auto_adopt_running)

    def _auto_adopt_running(self) -> None:
        """探测运行中的 v2 会话并纳管（无运行实例时不动作）。"""
        try:
            adopted = self.runner.adopt_existing()
        except Exception:
            return  # 探测失败静默（进程枚举受沙箱限制时）
        if adopted is not None:
            self.statusBar().showMessage(
                f"已纳管运行中的 v2 会话（PID={adopted['pid'] or '未知'}）", 6000)
            self._refresh()

    # ------------------------------------------------------------------
    def _on_concurrent_changed(self, value: int) -> None:
        self.runner.set_max_concurrent(value)
        if value <= 0:
            self.statusBar().showMessage("最大任务数已设为不限（-1）", 4000)
        else:
            self.statusBar().showMessage(f"最大任务数已设为 {value}", 4000)

    def _selected_task_ids(self) -> list[str]:
        sel = []
        for idx in self.table.selectionModel().selectedRows():
            item = self.table.item(idx.row(), 0)  # 任务名列 -> 反查 task_id
            if item and item.data(Qt.UserRole):
                sel.append(item.data(Qt.UserRole))
        return sel

    def _on_cell_double_clicked(self, _row: int, _col: int) -> None:
        """双击任务行 -> 直接显示子任务窗口（v2 gui.py），不判断目录是否存在。

        语义（v2.8.2 起）：无论任务处于什么状态、会话目录是否存在，双击即
        尝试打开/前置子任务窗口：
        - 已在运行：把已打开的 v2 窗口直接前置到前台（不重复拉起、避免双写）；
        - 未运行：以 resume/auto-start 拉起 v2 界面（有断点续跑，无断点新开）；
        - 目录缺失等错误在看 v2 窗口内自描述，manager 不拦截。

        v2.13.4 修复：**gui 任务不再 adopt_running 新建 legacy- 任务**。
        双击 gui 任务时走 launch_independent（task_runner 以原 task_id 拉起
        --role game --resume 续跑原会话），复用原任务状态，杜绝「双击一次
        产生第二个子任务 / 管理器里出现两个子任务」的缺陷。
        adopted/legacy 任务仍走 _open_v2_gui（adopt 语义，纳管外部进程）。
        """
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        item = self.table.item(row, 0)
        if item is None:
            return
        task_id = item.data(Qt.UserRole)
        snap = self.runner.get_task(task_id)
        if snap is None:
            QMessageBox.information(self, "未找到", "该任务已不存在。")
            return
        # 会话已在运行：优先前置已打开窗口，不重复拉起（避免双写同一会话）。
        if snap.get("status") in ("running", "waiting") and snap.get("pid"):
            pid = snap.get("pid")
            # 前置时同步把窗口标题统一为「任务名 + 版本号」（v2.14.0）
            if pid and _focus_v2_window(int(pid), new_title=task_window_title(snap["name"])):
                self.statusBar().showMessage(
                    f"已前置 v2 窗口（{snap['name']}）", 4000)
                return
            # 进程树已死/句柄过期：继续走下文的拉起逻辑（gui 任务可重启续跑）。
            self.statusBar().showMessage(
                "会话标记为运行中但未找到窗口，尝试重新拉起。", 4000)

        # v2.13.4：gui / runner / resumable 任务由 task_runner 统一拉起
        # （_spawn_command 自动 --resume 续跑原会话 / 新会话 auto-start），
        # 复用原 task_id，不产生第二个任务。
        if snap.get("managed_by") in ("gui", "runner", "resumable"):
            self.statusBar().showMessage(
                f"正在恢复子任务「{snap['name']}」…", 4000)
            ok = self.runner.launch_independent(task_id)
            if not ok:
                # 并发闸满会置 waiting 排队；消息提示用户
                cur = self.runner.get_task(task_id)
                st_now = cur.get("status") if cur else None
                if st_now == "waiting":
                    self.statusBar().showMessage(
                        f"子任务「{snap['name']}」并发已满，排队等待拉起。", 5000)
                else:
                    self.statusBar().showMessage(
                        f"恢复子任务失败：{cur.get('error') if cur else '未知原因'}", 5000)
            self._refresh()
            return

        # ---- adopted / legacy 任务：原 adopt 语义（纳管外部 GUI 进程）----
        # 定位会话目录（尽力而为）：有则 resume 续跑，无则让 v2 新建。
        log_dir = snap.get("log_dir")
        sdir: Path | None = None
        if log_dir:
            sdir = Path(log_dir)
            if sdir.parent.name != "logs" and str(snap.get("task_id", "")).startswith("legacy-"):
                # legacy adopted：log_dir 可能被历史版本污染成 runner_logs/<id> 空壳，
                # 统一回退到 logs/<会话目录> 真实断点（task_id 前缀后即会话名）。
                sess = str(snap["task_id"])[len("legacy-"):]
                real = Path(__file__).resolve().parent / "logs" / sess
                if (real / "state.json").exists():
                    sdir = real
        # 只校验「候选目录是否是 v2 可恢复会话」；不是也直接拉起（v2 自会处理）。
        if sdir is not None and not (sdir / "state.json").exists():
            # 目录存在但无断点：legacy 有真实断点则换它。
            if snap.get("managed_by") == "adopted" and str(snap.get("task_id", "")).startswith("legacy-"):
                sess = str(snap["task_id"])[len("legacy-"):]
                real = Path(__file__).resolve().parent / "logs" / sess
                if (real / "state.json").exists():
                    sdir = real
                else:
                    sdir = None  # 无断点也照拉，v2 gui.py 会自行处理
        self._open_v2_gui(task_id, sdir, task_name=snap["name"])

    def _open_v2_gui(self, task_id: str, sdir: Path | None, task_name: str | None = None) -> None:
        """以 pythonw.exe 拉起 v2 原生界面：gui.py --resume <会话目录>。

        拉起后通过 runner.adopt_running 把该 GUI 进程纳管为 adopted 任务
        （GUI 进程独立于 TaskRunner 的 Popen，需转 adopted 才能在管理器
        中正确显示运行状态、并支持「停止选中」按钮终止）。
        task_name：非 None 时作为 --window-title，保证窗口标题=任务名。
        sdir 可为 None：无候选会话时不给 --resume，由 v2 新建会话。

        exe 打包模式：复用当前 exe 自身 + `--role game`（单 exe 多角色），
        不再需要独立的「博弈系统.exe」。业务参数经 LLMA_TASK_ARGS 环境变量
        传给子进程（onefile bootloader 传 ≥3 命令行参数会静默失败）。
        """
        env = None
        if getattr(sys, "frozen", False):
            # PyInstaller 打包：入口 = 当前 exe 自身 + --role game；
            # --resume/--window-title 打包进 LLMA_TASK_ARGS 环境变量
            cmd = [str(sys.executable), "--role", "game"]
            task_args: list[str] = []
            if sdir is not None:
                task_args += ["--resume", str(sdir)]
            if task_name:
                task_args += ["--window-title", task_window_title(task_name)]
            if task_args:
                import json as _json
                env = dict(os.environ)
                env["LLMA_TASK_ARGS"] = _json.dumps(task_args, ensure_ascii=False)
        else:
            pyw = ROOT / ".venv" / "Scripts" / "pythonw.exe"
            if not pyw.exists():
                QMessageBox.critical(self, "启动失败", f"未找到 pythonw.exe：{pyw}")
                return
            cmd = [str(pyw), str(ROOT / "gui.py")]
            if sdir is not None:
                cmd += ["--resume", str(sdir)]
            if task_name:
                cmd += ["--window-title", task_window_title(task_name)]
        try:
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(ROOT),
                    env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    close_fds=True,
                )
            except OSError as e:
                if getattr(e, "winerror", None) == 5:
                    # 受限 Job Object 下 BREAKAWAY 被拒（WinError 5）：跟随
                    # task_runner 的降级策略，仅保留 CREATE_NO_WINDOW 重试。
                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(ROOT),
                        env=env,
                        creationflags=subprocess.CREATE_NO_WINDOW
                        & ~getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0),
                        close_fds=True,
                    )
                else:
                    raise
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "启动失败", f"无法启动 v2 界面:\n{e}")
            return
        try:
            self.runner.adopt_running(task_id, proc.pid, sdir)
        except Exception as e:  # noqa: BLE001
            # 纳管失败不影响 v2 界面已打开的事实（仅状态显示可能不准确）
            self.statusBar().showMessage(
                f"v2 界面已打开，但纳管失败：{e}", 6000)
        else:
            self.statusBar().showMessage(
                f"已打开 v2 界面（会话 {sdir.name if sdir else '新会话'}），进程 PID={proc.pid}", 6000)
        self._refresh()

    def _on_add(self) -> None:
        dlg = AddTaskDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        name, mode, turns = dlg.values()
        if not name:
            QMessageBox.warning(self, "信息不完整", "任务名称不能为空。")
            return
        # 任务名 = 窗口主题名（独立博弈窗口标题与任务名一致）；
        # 轮次 0 = 无限（由子任务窗口自行决定停止）。
        spec = self.runner.add_task(name=name, topic=name, mode=mode, max_turns=turns,
                                    managed_by="gui")
        ok = self.runner.launch_independent(spec.task_id)
        msg = (f"已创建并独立拉起「{name}」窗口。" if ok
               else f"已创建「{name}」，但拉起失败（见 runner_logs/manager.log）。")
        self.statusBar().showMessage(msg, 6000)
        QTimer.singleShot(300, self._refresh)

    def _on_start(self) -> None:
        """手动启动选中的任务（独立拉起博弈进程，续跑断点）。"""
        ids = self._selected_task_ids()
        if not ids:
            QMessageBox.information(self, "未选择", "请先选择要启动的任务。")
            return
        started, skipped = 0, 0
        for tid in ids:
            st = self.runner.get_task(tid)
            if st and st["status"] in ("waiting", "stopped", "error"):
                if self.runner.launch_independent(tid):
                    started += 1
                else:
                    skipped += 1
            else:
                skipped += 1
        self._refresh()
        if started:
            self.statusBar().showMessage(
                f"已独立拉起 {started} 个博弈进程。", 5000)
        else:
            self.statusBar().showMessage(
                "所选任务无需启动（可能已在运行）。", 4000)

    def _on_delete(self) -> None:
        ids = self._selected_task_ids()
        if not ids:
            QMessageBox.information(self, "未选择", "请先选择要删除的任务。")
            return
        if QMessageBox.question(
            self, "确认删除", f"确认删除 {len(ids)} 个任务？\n\n"
            "· 运行中的博弈进程会被终止\n"
            "· 该任务的日志/会话断点数据将一并删除（不可恢复）\n"
            "· 子任务删除后不再自动重启"
        ) != QMessageBox.Yes:
            return
        for tid in ids:
            self.runner.remove_task(tid, force=True)
        self._refresh()
        self.statusBar().showMessage(f"已删除 {len(ids)} 个任务（含数据清理）。", 3000)

    # ------------------------------------------------------------------
    def _refresh(self) -> None:
        snaps = self.runner.snapshot()
        self.table.setRowCount(len(snaps))
        for row, s in enumerate(snaps):
            log_dir = s["log_dir"] or "-"
            if log_dir != "-":
                log_dir = log_dir.replace(str(ROOT), ".")
            items = [
                s["name"],
                s["topic"][:40] + ("…" if len(s["topic"]) > 40 else ""),
                MODE_CN.get(s["mode"], s["mode"]),
                STATUS_CN.get(s["status"], s["status"]),
                str(s["turns"]),
                f"{s['total_tokens']:,}" if s["total_tokens"] else "-",
                str(s["fail_count"]) if s.get("fail_count") else "-",
                str(s["pid"]) if s["pid"] else "-",
                self._activity_label(s),
                log_dir,
            ]
            for col, text in enumerate(items):
                item = QTableWidgetItem(text)
                if col == 3:
                    item.setForeground(Qt.GlobalColor.white)
                    item.setBackground(self._color_for_status(s["status"]))
                    item.setTextAlignment(Qt.AlignCenter)
                if col == 6 and s.get("fail_count"):
                    # 失败次数：红色高亮（>0 时），提示关注异常
                    item.setForeground(Qt.GlobalColor.white)
                    item.setBackground(QColor("#c0392b"))
                    item.setTextAlignment(Qt.AlignCenter)
                if col == 0:
                    item.setData(Qt.UserRole, s["task_id"])
                elif col == 9:
                    item.setToolTip(s["log_dir"] or "")
                self.table.setItem(row, col, item)
        self._report_snapshot(snaps)

    def _report_snapshot(self, snaps: list[dict]) -> None:
        """状态栏通报：各运行窗口的轮次 + Token 汇总（每 3s 刷新一次）。"""
        running = [s for s in snaps if s["status"] == "running"]
        if not running:
            self.lbl_hint.setText("提示：子任务常驻运行，删除任务才终止并清理其数据。")
            return
        parts = []
        for s in running[:3]:
            name = s["name"][:12]
            t = s["turns"]
            tok = s["total_tokens"] or 0
            parts.append(f"「{name}」{t}轮/{tok:,}令牌")
        more = f" 等{len(running)}个窗口运行中" if len(running) > 3 else ""
        self.lbl_hint.setText(
            f"运行通报：{'　'.join(parts)}{more}")

    def _on_column_resized(self, _col: int, _old_w: int, _new_w: int) -> None:
        """列宽调整后持久化（QSettings），重启管理器仍保留。"""
        try:
            hdr = self.table.horizontalHeader()
            for c in range(hdr.count()):
                self._settings.setValue(f"col{c}", self.table.columnWidth(c))
            self._settings.sync()
        except Exception:  # noqa: BLE001
            pass

    def _on_row_resized(self, row: int, _old_h: int, new_h: int) -> None:
        """行高调整后持久化（QSettings），重启管理器仍保留。"""
        try:
            if new_h > 0:
                self._settings.setValue("rowHeight", new_h)
                self._settings.sync()
        except Exception:  # noqa: BLE001
            pass

    def _on_cell_clicked(self, row: int, _col: int) -> None:
        """点击任务行时，通报该任务的轮次与 Token 信息。"""
        item = self.table.item(row, 0)
        if item is None:
            return
        task_id = item.data(Qt.UserRole)
        snap = self.runner.get_task(task_id)
        if snap is None:
            return
        turns = snap.get("turns", 0)
        toks = snap.get("total_tokens") or 0
        status = STATUS_CN.get(snap.get("status", "?"), snap.get("status", "?"))
        self.lbl_hint.setText(
            f"选中「{snap['name']}」 状态={status} | 轮次={turns} | 令牌={toks:,}"
            f" | PID={snap.get('pid') or '-'}")

    @staticmethod
    def _activity_label(snap: dict) -> str:
        """最近活跃：取会话目录下 live_stats/events/state 最新 mtime 距今。"""
        p = snap.get("log_dir")
        if not p:
            return "-"
        try:
            d = Path(p)
            if snap.get("managed_by") == "gui" and d.is_dir():
                subs = [x for x in d.iterdir() if x.is_dir()]
                if subs:
                    d = max(subs, key=lambda x: x.stat().st_mtime)
            mt = 0.0
            for fn in ("live_stats.json", "events.jsonl", "state.json"):
                f = d / fn
                if f.exists():
                    mt = max(mt, f.stat().st_mtime)
            if mt == 0:
                return "-"
            age = max(0, int(time.time() - mt))
            if age < 60:
                return f"{age}s 前 ●"
            if age < 3600:
                return f"{age // 60}m 前"
            return f"{age // 3600}h 前"
        except Exception:  # noqa: BLE001
            return "-"

    @staticmethod
    def _color_for_status(status: str) -> QColor:
        return QColor(STATUS_COLORS.get(status, "#8a93a3"))


def run_manager() -> int:
    # 运行日志落盘（pythonw 丢弃 stdout/stderr，异常必须写文件才能排查）
    try:
        import logging as _lg
        _rlogs = ROOT / "runner_logs"
        _rlogs.mkdir(parents=True, exist_ok=True)
        _lg.basicConfig(
            filename=str(_rlogs / "manager.log"),
            level=_lg.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            encoding="utf-8", force=True,
        )
    except Exception:
        pass
    # 只把程序名交给 QApplication：Qt 6 对未知业务参数（--config/--role 等）
    # 会 UNKNOWN_OPTION + qFatal 退出，业务参数由各入口自行解析。
    _qv = list(sys.argv)
    _qt_argv = [_qv[0]] if _qv else []
    app = QApplication.instance() or QApplication(_qt_argv)
    app.setStyleSheet(DARK_QSS)
    # 应用/窗口图标：与 exe 图标一致（内嵌/源码资产，打包环境经 sys._MEIPASS 定位）
    try:
        _icon = _asset_path("app.ico")
        if _icon:
            app.setWindowIcon(QIcon(str(_icon)))
    except Exception:  # noqa: BLE001
        pass
    # R2 单实例：已有管理器在运行 → 提示并退出（互斥体由首个实例持有）
    if not _manager_single_instance_gate():
        QMessageBox.information(
            None, "已在运行",
            "多任务管理器已在运行（单实例）。\n已为你前置已有窗口，本实例退出。",
        )
        return 0
    runner = TaskRunner(max_concurrent=-1)
    # 结构性改写：先把仍在独立运行的博弈进程重新纳管为 running（不自动拉起）
    n_run = runner.reconcile_running()
    if n_run:
        runner._logger.info("管理器启动：重新纳管 %d 个仍在运行的独立博弈进程", n_run)
    # 再探测 v2 主会话（无运行实例但有断点 -> 注册为可恢复任务）
    adopted = runner.adopt_existing()
    if adopted is None:
        logs = ROOT / "logs"
        if logs.is_dir():
            cands = [d for d in logs.iterdir() if d.is_dir() and (d / "state.json").exists()]
            if cands:
                latest = max(cands, key=lambda d: d.stat().st_mtime)
                runner.resume_task(latest)
    win = ManagerWindow(runner)
    win.show()
    rc = app.exec()
    runner.shutdown()                # 不终止博弈进程（独立运行）
    return rc


if __name__ == "__main__":
    raise SystemExit(run_manager())
