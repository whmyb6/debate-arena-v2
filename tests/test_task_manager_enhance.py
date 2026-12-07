"""子任务管理机制增强测试（v2.11.1）。

覆盖本次修复的 5 个问题：
1. task_id 唯一化：删除任务后重建不撞号；
2. 永久守护自动重启：无限轮 permanent 任务退出后自动排队重启 + 熔断保护；
3. 取消停止：永久任务 stop_task 被拒，仅 remove_task 能终止；
4. 删除连带清理：remove_task 后日志/会话目录被删除；
5. 并发闸对齐：launch_independent 超过 max_concurrent 时排队不越界。

运行：.venv/Scripts/python.exe -m pytest tests/test_task_manager_enhance.py -v
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from unittest import mock

import pytest

# ---------------------------------------------------------------------------
# 1. task_id 唯一化
# ---------------------------------------------------------------------------

def test_task_id_unique_after_delete() -> None:
    from task_runner import TaskRunner, TaskState, TaskSpec

    runner = TaskRunner(max_concurrent=2, auto_start=False,
                        base_dir=Path(tempfile.mkdtemp()))
    spec1 = runner.add_task(name="任务一", topic="t1", managed_by="gui")
    # 删除后用同一时间戳重建（模拟旧 bug 场景：id 用 len+1，会撞号）
    runner.remove_task(spec1.task_id, force=True)
    spec2 = runner.add_task(name="任务二", topic="t2", managed_by="gui")
    assert spec1.task_id != spec2.task_id, "删除后重建不应撞号"


def test_task_id_reuses_same_second() -> None:
    """同一秒内连续加两个任务，id 序号递增不冲突。"""
    from task_runner import TaskRunner

    runner = TaskRunner(max_concurrent=2, auto_start=False,
                        base_dir=Path(tempfile.mkdtemp()))
    with mock.patch("task_runner.datetime") as dt_mock:
        from datetime import datetime as _real_dt

        class _FakeDT:
            @staticmethod
            def now():
                return _real_dt(2026, 12, 5, 15, 0, 0)

        dt_mock.now = _FakeDT.now
        dt_mock.strftime = _real_dt.strftime  # 复用真实 strftime
        s1 = runner.add_task(name="a", topic="a", managed_by="gui")
        s2 = runner.add_task(name="b", topic="b", managed_by="gui")
    assert s1.task_id != s2.task_id
    # 单调计数：序号保序递增（删除后重建也绝不与历史撞号）
    tail1 = int(s1.task_id.rsplit("_", 1)[1])
    tail2 = int(s2.task_id.rsplit("_", 1)[1])
    assert tail2 == tail1 + 1, f"序号应单调递增（{tail1}→{tail2}）"


# ---------------------------------------------------------------------------
# 2. 永久守护自动重启 + 熔断
# ---------------------------------------------------------------------------

def test_permanent_task_auto_restart_on_exit() -> None:
    from task_runner import TaskRunner

    runner = TaskRunner(max_concurrent=1, auto_start=False,
                        base_dir=Path(tempfile.mkdtemp()))
    spec = runner.add_task(name="永久任务", topic="p", managed_by="gui",
                           max_turns=0, permanent=True)
    st = runner._states[spec.task_id]
    st.proc = mock.Mock()
    st.proc.poll.return_value = 1  # 进程已退出
    # 模拟调度器发现运行中任务退出 → _finalize_task 应排队重启
    with mock.patch.object(runner, "_refresh_stats"):
        runner._finalize_task(st, 1)
    assert st.status == "waiting", f"永久任务应排队重启（实际 {st.status}）"
    assert st.manual_start is True


def test_finite_task_does_not_restart() -> None:
    """有限轮次任务跑完 → finished，不自动重启。

    v2.13.2 起 GUI 任务强制无限轮（自愈），有限轮语义仅适用于
    CLI（runner）任务，故改用 managed_by="runner" 验证。
    """
    from task_runner import TaskRunner

    runner = TaskRunner(max_concurrent=1, auto_start=False,
                        base_dir=Path(tempfile.mkdtemp()))
    spec = runner.add_task(name="有限任务", topic="f", managed_by="runner",
                           max_turns=3, permanent=True)
    st = runner._states[spec.task_id]
    st.proc = mock.Mock()
    st.proc.poll.return_value = 0
    with mock.patch.object(runner, "_refresh_stats"):
        runner._finalize_task(st, 0)
    assert st.status == "finished", f"有限任务应 finished（实际 {st.status}）"


def test_circuit_breaker_after_many_crashes() -> None:
    from task_runner import TaskRunner, RESTART_MAX_WITHIN_WINDOW

    runner = TaskRunner(max_concurrent=1, auto_start=False,
                        base_dir=Path(tempfile.mkdtemp()))
    spec = runner.add_task(name="崩溃任务", topic="c", managed_by="gui",
                           max_turns=0, permanent=True)
    st = runner._states[spec.task_id]
    st.proc = mock.Mock()
    st.proc.poll.return_value = 1
    # 模拟连续快速崩溃：_restart_window_start 固定为 now，计数累加
    with mock.patch.object(runner, "_refresh_stats"):
        for i in range(1, RESTART_MAX_WITHIN_WINDOW + 3):
            st.status = "running"
            st._restart_window_start = time.time()  # 每次都在窗口内
            st.restart_count = i - 1
            runner._finalize_task(st, 1)
    assert st.status == "error", f"连续崩溃应熔断为 error（实际 {st.status}）"
    assert "熔断" in (st.error or "")


# ---------------------------------------------------------------------------
# 3. 取消停止
# ---------------------------------------------------------------------------

def test_stop_permanent_rejected() -> None:
    from task_runner import TaskRunner

    runner = TaskRunner(max_concurrent=1, auto_start=False,
                        base_dir=Path(tempfile.mkdtemp()))
    spec = runner.add_task(name="永久任务", topic="p", managed_by="gui",
                           max_turns=0, permanent=True)
    assert runner.stop_task(spec.task_id) is False, "永久任务不允许只停止"
    assert spec.task_id in runner._states, "拒绝停止不应删除任务"


def test_remove_task_allowed_and_cleans() -> None:
    from task_runner import TaskRunner

    tmp = Path(tempfile.mkdtemp())
    runner = TaskRunner(max_concurrent=1, auto_start=False, base_dir=tmp)
    spec = runner.add_task(name="待删任务", topic="d", managed_by="gui",
                           max_turns=0, permanent=True)
    # 模拟已有日志目录 + 会话断点
    log_dir = tmp / "runner_logs" / spec.task_id
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "stdout.log").write_text("dummy", encoding="utf-8")
    st = runner._states[spec.task_id]
    st.log_dir = log_dir
    (log_dir / "session1").mkdir(exist_ok=True)
    (log_dir / "session1" / "state.json").write_text("{}", encoding="utf-8")
    # 删除任务应连带清理数据
    assert runner.remove_task(spec.task_id, force=True) is True
    assert spec.task_id not in runner._states, "删除后任务应移除"
    assert not log_dir.exists(), f"日志目录应被清理（仍存在: {log_dir.exists()}）"


# ---------------------------------------------------------------------------
# 4. 并发闸对齐
# ---------------------------------------------------------------------------

def test_launch_independent_respects_concurrency_gate() -> None:
    from task_runner import TaskRunner

    runner = TaskRunner(max_concurrent=1, auto_start=False,
                        base_dir=Path(tempfile.mkdtemp()))
    # 两个任务，max_concurrent=1
    s1 = runner.add_task(name="任务A", topic="a", managed_by="gui")
    s2 = runner.add_task(name="任务B", topic="b", managed_by="gui")
    # A 先占槽（模拟已在运行）
    st1 = runner._states[s1.task_id]
    st1.status = "running"
    st1.pid = 12345
    st1.proc = mock.Mock()
    assert runner._running_count == 0  # 计数在真实 spawn 时 +1，这里手动模拟
    runner._running_count = 1
    # B 尝试启动 → 并发闸满应排队返回 False
    ok = runner.launch_independent(s2.task_id)
    assert ok is False, "并发闸满应返回 False（排队）"
    st2 = runner._states[s2.task_id]
    assert st2.status == "waiting", f"应排队 waiting（实际 {st2.status}）"
    assert st2.manual_start is True
    # 释放槽后 _run_pending 拉起
    runner._running_count = 0
    with mock.patch.object(runner, "_spawn_process",
                           return_value=(mock.Mock(pid=999), None)):
        runner._run_pending()
    st2 = runner._states[s2.task_id]
    assert st2.status == "running", f"释放槽后应拉起 running（实际 {st2.status}）"


# ---------------------------------------------------------------------------
# 5. 跨重启恢复：永久任务管理器重启后自动接续守护
# ---------------------------------------------------------------------------

def test_permanent_task_recovers_after_manager_restart() -> None:
    """管理器重启（重新 load tasks.json）后，永久无限轮任务应自动排队拉起。"""
    import json
    from task_runner import TaskRunner

    tmp = Path(tempfile.mkdtemp())
    runner = TaskRunner(max_concurrent=1, auto_start=False, base_dir=tmp)
    spec = runner.add_task(name="永久任务", topic="p", managed_by="gui",
                           max_turns=0, permanent=True)
    # 模拟进程退出后排队重启，然后管理器崩溃重启
    st = runner._states[spec.task_id]
    st.proc = mock.Mock()
    st.proc.poll.return_value = 1
    with mock.patch.object(runner, "_refresh_stats"):
        runner._finalize_task(st, 1)
    assert st.status == "waiting"
    # 重启：同一个 base_dir 载入 tasks.json（新 TaskRunner 实例）
    runner2 = TaskRunner(max_concurrent=1, auto_start=False, base_dir=tmp)
    st2 = runner2._states.get(spec.task_id)
    assert st2 is not None, "重启后任务定义应恢复"
    assert st2.spec.permanent is True
    assert st2.spec.max_turns == 0
    assert st2.status == "waiting", f"重启后应 waiting 待拉起（实际 {st2.status}）"
    assert st2.manual_start is True, "重启后永久任务应自动排队（manual_start=True）"
    # 调度器会拉起它：验证拉起路径
    with mock.patch.object(runner2, "_spawn_process",
                           return_value=(mock.Mock(pid=777), None)):
        runner2._run_pending()
    st2 = runner2._states[spec.task_id]
    assert st2.status == "running", f"重启后调度器应拉起（实际 {st2.status}）"


def test_finite_or_nonpermanent_task_not_autorecovered() -> None:
    """有限轮 / 非永久任务重启后保持 stopped，不自动拉起。

    v2.13.2 起 GUI 任务强制无限轮（_load_tasks 自愈），故「有限轮」
    语义用 CLI（runner）任务验证。
    """
    from task_runner import TaskRunner

    tmp = Path(tempfile.mkdtemp())
    runner = TaskRunner(max_concurrent=1, auto_start=False, base_dir=tmp)
    # 有限轮任务（CLI 语义）
    spec1 = runner.add_task(name="有限任务", topic="f", managed_by="runner",
                            max_turns=3, permanent=True)
    st1 = runner._states[spec1.task_id]
    st1.status = "running"
    st1.pid = 111
    st1.proc = None  # 模拟进程已死
    runner._save_tasks()
    # 非永久任务
    spec2 = runner.add_task(name="临时任务", topic="t", managed_by="gui",
                            max_turns=0, permanent=False)
    st2 = runner._states[spec2.task_id]
    st2.status = "running"
    st2.pid = 222
    st2.proc = None
    runner._save_tasks()
    # 重启
    runner2 = TaskRunner(max_concurrent=1, auto_start=False, base_dir=tmp)
    st1b = runner2._states.get(spec1.task_id)
    st2b = runner2._states.get(spec2.task_id)
    assert st1b is not None and st1b.status == "stopped", \
        f"有限轮任务重启后应 stopped（实际 {st1b.status if st1b else None}）"
    assert st1b is not None and st1b.manual_start is False
    assert st2b is not None and st2b.status == "stopped", \
        f"非永久任务重启后应 stopped（实际 {st2b.status if st2b else None}）"
    assert st2b is not None and st2b.manual_start is False


# ---------------------------------------------------------------------------
# 6. GUI 任务强制无限轮（v2.13.2 语义自愈）
# ---------------------------------------------------------------------------

def test_gui_task_forced_infinite_on_load() -> None:
    """管理器加载 tasks.json 时，GUI 任务的 max_turns 被强制修正为 0（无限）。

    用户要求所有子任务无限轮（由用户停止/删除才终止），杜绝旧数据或外部
    写入把 GUI 任务设成有限轮导致「悄悄跑到 N 轮自动停止」。
    """
    import json
    from task_runner import TaskRunner

    tmp = Path(tempfile.mkdtemp())
    (tmp / "runner_logs").mkdir(parents=True)
    data = {
        "schema_version": 1, "manager_version": "1.6.0",
        "tasks": [
            {"task_id": "G1", "name": "gui有限", "topic": "t", "mode": "debate",
             "max_turns": 10, "managed_by": "gui", "permanent": True, "auto_start": True},
            {"task_id": "G2", "name": "gui无限", "topic": "t", "mode": "brainstorm",
             "max_turns": 0, "managed_by": "gui", "permanent": True, "auto_start": True},
            {"task_id": "R1", "name": "cli有限", "topic": "t", "mode": "debate",
             "max_turns": 5, "managed_by": "runner", "permanent": True, "auto_start": True},
        ],
        "states": [
            {"task_id": "G1", "status": "running", "turns": 3, "total_tokens": 50},
            {"task_id": "G2", "status": "running", "turns": 1, "total_tokens": 10},
            {"task_id": "R1", "status": "stopped", "turns": 5, "total_tokens": 99},
        ],
    }
    (tmp / "runner_logs" / "tasks.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")

    runner = TaskRunner(max_concurrent=2, auto_start=False, base_dir=tmp)
    # GUI 任务 max_turns 全部修正为 0（无限）
    assert runner._states["G1"].spec.max_turns == 0, "GUI 任务 max_turns 应被修正为 0"
    assert runner._states["G2"].spec.max_turns == 0
    # GUI 无限轮任务自动恢复（waiting + manual_start）
    assert runner._states["G1"].status == "waiting"
    assert runner._states["G1"].manual_start is True
    # CLI（runner）任务保持有限轮语义，不强制修正
    assert runner._states["R1"].spec.max_turns == 5, "CLI 任务有限轮语义不应被改变"
