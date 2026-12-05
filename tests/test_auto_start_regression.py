"""v2.13.1 回归：子任务自动启动（--auto-start）不再崩溃。

背景：v2.12 把「开始/暂停/继续」合并为 _on_start_toggle 后，gui.run_app 的
--auto-start 分支仍调用已删除的 _on_start（AttributeError 秒崩），
_on_start_toggle 内也残留 self._on_start() 死亡调用——这导致管理器拉起的
子任务窗口立即崩溃，永久守护循环重启。本测试守护该修复不再回退。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_run_app_auto_start_uses_toggle_not_deleted_on_start() -> None:
    """run_app 的 --auto-start 分支必须调用 _on_start_toggle（而非已删除的 _on_start）。"""
    from gui import run_app

    import inspect
    src = inspect.getsource(run_app)
    assert "win._on_start_toggle" in src, "auto_start 分支应调用 _on_start_toggle"
    assert ".singleShot(800, win._on_start)" not in src, "不得回调已删除的 _on_start"


def test_main_window_has_no_deleted_on_start() -> None:
    """MainWindow 不应再暴露 _on_start（已内联进 _on_start_toggle）。"""
    from PySide6.QtWidgets import QApplication

    from gui import MainWindow

    app = QApplication.instance() or QApplication([])
    win = MainWindow()
    assert not hasattr(win, "_on_start"), "_on_start 已删除，不应存在"
    assert hasattr(win, "_on_start_toggle"), "_on_start_toggle 必须存在"


def test_on_start_toggle_has_no_dead_call() -> None:
    """_on_start_toggle 方法体内不得再调用 self._on_start()（死亡调用）。"""
    from gui import MainWindow

    import inspect

    src = inspect.getsource(MainWindow._on_start_toggle)
    assert "self._on_start()" not in src, "toggle 内残留对已删除方法的调用"


def test_run_app_contains_auto_start_guard_lines() -> None:
    """run_app 里 resume / auto_start 双分支结构完整（不因本次修复破坏）。"""
    from gui import run_app

    import inspect

    src = inspect.getsource(run_app)
    assert "if resume_dir:" in src
    assert "elif auto_start:" in src
    assert "win._load_resume" in src
