"""TaskRunner 调度器 + Journal 轮转 + bump 工具的单元测试（R9）。

不真实拉起子进程（mock Popen / 直接调用纯函数 / 隔离临时目录），
避免副作用的稳定测试。runner 的 tasks.json 持久化走模块级 RUNNER_LOG_DIR，
测试只验证内存状态与纯函数逻辑，不写真实 runner_logs。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# ---------------------------------------------------------------------------
# TaskRunner：五态机 / 并发闸 / 增量聚合 / _spawn_command / poll_once
# ---------------------------------------------------------------------------
class TaskRunnerTasksTest(unittest.TestCase):
    def setUp(self) -> None:
        from task_runner import TaskRunner
        self.tmp = Path(tempfile.mkdtemp())
        # base_dir 注入临时目录：tasks.json / 子任务日志全部落在临时区，
        # 不影响真实 runner_logs；auto_start=False 不开后台调度线程。
        self.runner = TaskRunner(max_concurrent=2, auto_start=False,
                                 base_dir=self.tmp)

    def _add(self, name: str, *, mode: str = "brainstorm",
             managed_by: str = "gui", auto_start: bool = True):
        return self.runner.add_task(name=name, topic=name, mode=mode,
                                    max_turns=0, managed_by=managed_by)

    def test_add_task_and_snapshot(self) -> None:
        spec = self._add("测试任务")
        snap = self.runner.get_task(spec.task_id)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap["name"], "测试任务")
        self.assertEqual(snap["max_turns"], 0)          # manager 默认无限
        self.assertIn(snap["status"], ("waiting", "running"))

    def test_start_task_queues_manual(self) -> None:
        """auto_start=False 的任务 start_task 后 manual_start=True。"""
        from task_runner import TaskSpec, TaskState
        spec = TaskSpec(task_id="mt1", name="手动任务", topic="手动任务",
                        managed_by="gui", auto_start=False)
        self.runner._states[spec.task_id] = TaskState(spec=spec)
        ok = self.runner.start_task(spec.task_id)
        self.assertTrue(ok)
        with self.runner._lock:
            st2 = self.runner._states[spec.task_id]
        self.assertTrue(st2.manual_start)

    def test_run_pending_respects_concurrency(self) -> None:
        """并发闸：max_concurrent=1 时第二个 manual_start 排队任务不被拉起；
        同时 auto_start 任务不再被自动拉起（结构性改写：仅手动请求才拉起）。"""
        from task_runner import TaskState
        self.runner.max_concurrent = 1
        s1 = self._add("任务一")
        s2 = self._add("任务二")
        # auto_start 默认 True 的任务不会被 _run_pending 自动拉起（新语义）
        with mock.patch.object(self.runner, "_spawn_process",
                               return_value=(mock.Mock(pid=12345), None)):
            self.runner._run_pending()
        with self.runner._lock:
            states1 = [st.status for st in self._runner_states()]
        self.assertEqual(sorted(states1), ["waiting", "waiting"])
        # 手动请求（manual_start）的任务才拉起，且受并发闸约束
        with self.runner._lock:
            for st in self._runner_states():
                st.manual_start = True
                st.status = "waiting"
        with mock.patch.object(self.runner, "_spawn_process",
                               return_value=(mock.Mock(pid=12345), None)):
            self.runner._run_pending()
        with self.runner._lock:
            states2 = [st.status for st in self._runner_states()]
        self.assertEqual(sorted(states2), ["running", "waiting"])

    def _runner_states(self):
        return list(self.runner._states.values())

    def test_launch_independent_detaches(self) -> None:
        """launch_independent 拉起成功后 st.proc=None（脱离托管，独立运行）。"""
        from task_runner import TaskSpec, TaskState
        spec = TaskSpec(task_id="li1", name="独立任务", topic="独立任务",
                        managed_by="gui")
        self.runner._states[spec.task_id] = TaskState(spec=spec)
        proc = mock.Mock(pid=52345)
        with mock.patch.object(self.runner, "_spawn_process",
                               return_value=(proc, None)):
            ok = self.runner.launch_independent(spec.task_id)
        self.assertTrue(ok)
        with self.runner._lock:
            st = self.runner._states[spec.task_id]
        self.assertEqual(st.status, "running")
        self.assertEqual(st.pid, 52345)
        self.assertIsNone(st.proc)   # 关键：脱离托管（不保存 Popen）

    def test_launch_independent_failure_rolls_back(self) -> None:
        """拉起失败 -> status=error + 并发计数回滚。"""
        from task_runner import TaskSpec, TaskState
        spec = TaskSpec(task_id="li2", name="失败任务", topic="失败任务",
                        managed_by="gui")
        self.runner._states[spec.task_id] = TaskState(spec=spec)
        before = self.runner._running_count
        with mock.patch.object(self.runner, "_spawn_process",
                               return_value=(None, "启动失败: mock")):
            ok = self.runner.launch_independent(spec.task_id)
        self.assertFalse(ok)
        with self.runner._lock:
            st = self.runner._states[spec.task_id]
        self.assertEqual(st.status, "error")
        self.assertEqual(self.runner._running_count, before)

    def test_reconcile_running_aligns(self) -> None:
        """reconcile_running：pid 活 -> running；pid 死/未知 -> stopped。"""
        from task_runner import TaskSpec, TaskState
        spec_a = TaskSpec(task_id="rc1", name="活任务", topic="t", managed_by="gui")
        self.runner._states[spec_a.task_id] = TaskState(spec=spec_a, status="running", pid=99999999)
        spec_b = TaskSpec(task_id="rc2", name="死任务", topic="t", managed_by="gui")
        self.runner._states[spec_b.task_id] = TaskState(spec=spec_b, status="running", pid=None)
        with mock.patch.object(self.runner, "_pid_tree_alive",
                               return_value={99999999}):
            n = self.runner.reconcile_running()
        with self.runner._lock:
            a = self.runner._states["rc1"]
            b = self.runner._states["rc2"]
        self.assertEqual(n, 1)
        self.assertEqual(a.status, "running")
        self.assertEqual(b.status, "stopped")
        self.assertIsNone(b.pid)

    def test_aggregate_events_incremental(self) -> None:
        """增量聚合只读新增字节，token 正确累计（含换行回退）。"""
        from task_runner import TaskSpec, TaskState
        sdir = Path(self.tmp) / "sess"
        sdir.mkdir(parents=True, exist_ok=True)
        st = TaskState(spec=TaskSpec(task_id="t1", name="t1", topic="t"),
                       status="running", log_dir=sdir)
        ev = sdir / "events.jsonl"
        def _line(seq: int, tok: int) -> str:
            return json.dumps({"type": "llm_call", "seq": seq, "status": "ok",
                               "usage": {"total_tokens": tok}})
        ev.write_text(_line(1, 100) + "\n" + _line(2, 250) + "\n", encoding="utf-8")
        self.runner._aggregate_events_incremental(st, ev)
        self.assertEqual(st.total_tokens, 350)
        with ev.open("a", encoding="utf-8") as fh:
            fh.write(_line(3, 40) + "\n")
        self.runner._aggregate_events_incremental(st, ev)
        self.assertEqual(st.total_tokens, 390)
        # 失败调用不计 token（status != ok）
        with ev.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "llm_call", "seq": 4, "status": "error",
                                 "usage": {"total_tokens": 999}}) + "\n")
        self.runner._aggregate_events_incremental(st, ev)
        self.assertEqual(st.total_tokens, 390)

    def test_spawn_command_gui_isolated_config(self) -> None:
        """gui 任务 spawn 命令包含 --config 独立配置路径（R6）。"""
        from task_runner import TaskSpec, TaskState
        st = TaskState(
            spec=TaskSpec(task_id="g1", name="具身智能", topic="具身智能",
                          managed_by="gui", mode="brainstorm"),
            status="waiting", log_dir=Path(self.tmp) / "g1",
        )
        cmd = self.runner._spawn_command(st)
        joined = " ".join(cmd)
        self.assertIn("--config", joined)
        self.assertIn("--topic", joined)
        self.assertIn("--window-title", joined)
        self.assertIn("具身智能", joined)

    def test_spawn_command_window_title_has_version(self) -> None:
        """v2.14.0：gui 子任务 --window-title 携带版本号（任务名 + vX.Y.Z）。"""
        from version import VERSION
        from task_runner import TaskSpec, TaskState
        st = TaskState(
            spec=TaskSpec(task_id="g2", name="开发全新的AI智能体应用系统",
                          topic="开发全新的AI智能体应用系统",
                          managed_by="gui", mode="devteam"),
            status="waiting", log_dir=Path(self.tmp) / "g2",
        )
        cmd = self.runner._spawn_command(st)
        # 找到 --window-title 后一个参数
        try:
            i = cmd.index("--window-title")
            title = cmd[i + 1]
        except (ValueError, IndexError):
            self.fail("spawn 命令缺少 --window-title")
        self.assertEqual(title, f"开发全新的AI智能体应用系统 v{VERSION}")
        self.assertIn(" v", title)  # 含版本号分隔

    def test_task_window_title_helper(self) -> None:
        """version.task_window_title 统一生成「任务名 + v版本」标题。"""
        from version import VERSION, task_window_title
        self.assertEqual(
            task_window_title("测试任务"),
            f"测试任务 v{VERSION}",
        )
        self.assertTrue(task_window_title("").startswith("三人博弈"))

    def test_poll_once_converges_stale_running(self) -> None:
        """R5：poll_once 把进程已死的 running 任务收敛为 stopped。"""
        from task_runner import TaskSpec, TaskState
        sdir = Path(self.tmp) / "dead"
        sdir.mkdir(parents=True, exist_ok=True)
        spec = TaskSpec(task_id="d1", name="dead", topic="d", managed_by="runner")
        st = TaskState(spec=spec, status="running", pid=99999999, log_dir=sdir)
        self.runner._states[spec.task_id] = st
        self.runner._running_count = 1
        with mock.patch.object(self.runner, "_pid_alive_batch", return_value=set()):
            self.runner.poll_once()
        self.assertEqual(self.runner.get_task("d1")["status"], "stopped")

    def test_pid_alive_batch_parses(self) -> None:
        """psutil 不可用时 _pid_alive_batch 回退 PowerShell 并正确解析输出。"""
        out = "100\n201\n"
        fake_modules = {"psutil": None}   # 使 import psutil 抛 ImportError → 走回退
        with mock.patch.dict("sys.modules", fake_modules, clear=False):
            with mock.patch("subprocess.run") as m:
                m.return_value = mock.Mock(stdout=out)
                got = self.runner._pid_alive_batch([100, 201, 999])
        self.assertEqual(got, {100, 201})


# ---------------------------------------------------------------------------
# Journal：尾部扫描 / 游标 / 轮转
# ---------------------------------------------------------------------------
class JournalPerfTest(unittest.TestCase):
    def _mk(self):
        from journal import Journal
        from models import SessionConfig
        d = Path(tempfile.mkdtemp())
        cfg = SessionConfig()
        cfg.topic = "t"
        return Journal(d, cfg)

    def test_recover_last_seq_via_cursor(self) -> None:
        j = self._mk()
        with (j.session_dir / j.SEQ_CURSOR).open("w", encoding="utf-8") as fh:
            fh.write("524")
        self.assertEqual(j._recover_last_seq(), 524)

    def test_recover_last_seq_tail_scan_no_cursor(self) -> None:
        j = self._mk()
        with (j.session_dir / "events.jsonl").open("a", encoding="utf-8") as fh:
            for i in range(1, 200):
                fh.write(json.dumps({"type": "x", "seq": i}) + "\n")
        self.assertEqual(j._recover_last_seq(), 199)

    def test_tail_extract(self) -> None:
        from journal import Journal
        f = Journal._extract_last_seq_from_text
        self.assertEqual(f('{"seq":10}\n{"seq":11}\n'), 11)
        self.assertEqual(f('{"seq": 5}'), 5)          # json.dumps 带空格也支持
        self.assertEqual(f('{"type":"a","seq":7}'), 7)
        self.assertEqual(f('{"seq": "str"}'), 0)      # 非数字不误判
        self.assertEqual(f('{"seq":7'), 7)            # 半行损坏也能提取（保守续号）

    def test_events_rotate(self) -> None:
        import journal as J
        j = self._mk()
        target_n = int(J.EVENTS_ROTATE_BYTES / 32) + 2   # 每条 ~32B
        with (j.session_dir / "events.jsonl").open("a", encoding="utf-8") as fh:
            for i in range(target_n):
                fh.write(json.dumps({"type": "big", "seq": i}) + "\n")
        j._rotate_events_if_needed()
        self.assertTrue((j.session_dir / "events.1.jsonl").exists())
        self.assertTrue(j.events_path.exists())

    def test_seq_cursor_persisted_on_event(self) -> None:
        j = self._mk()
        j.log_event("test_event", seq=42)
        cursor = (j.session_dir / j.SEQ_CURSOR).read_text(encoding="utf-8")
        self.assertEqual(int(cursor), 42)


# ---------------------------------------------------------------------------
# bump_version 工具
# ---------------------------------------------------------------------------
class BumpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.orig = r'''"""doc"""
APP_NAME = "x"
VERSION = "2.7.0"
MANAGER_VERSION = "1.0.0"
'''
        (self.tmp / "version.py").write_text(self.orig, encoding="utf-8")
        (self.tmp / "CHANGELOG.md").write_text("# CHANGELOG\n\n", encoding="utf-8")

    def _run(self, seg: str, note: str = "") -> int:
        import bump_version as B
        with mock.patch.object(B, "VERSION_PY", self.tmp / "version.py"), \
             mock.patch.object(B, "CHANGELOG", self.tmp / "CHANGELOG.md"), \
             mock.patch.object(B, "ROOT", self.tmp):
            return B.main([seg, "--note", note] if note else [seg])

    def test_patch_bump(self) -> None:
        self.assertEqual(self._run("patch"), 0)
        text = (self.tmp / "version.py").read_text(encoding="utf-8")
        self.assertIn('VERSION = "2.7.1"', text)
        self.assertNotIn('VERSION = "2.7.0"', text)

    def test_minor_bump_resets_patch(self) -> None:
        self.assertEqual(self._run("minor"), 0)
        text = (self.tmp / "version.py").read_text(encoding="utf-8")
        self.assertIn('VERSION = "2.8.0"', text)

    def test_manager_patch_bump(self) -> None:
        self.assertEqual(self._run("manager-patch"), 0)
        text = (self.tmp / "version.py").read_text(encoding="utf-8")
        self.assertIn('MANAGER_VERSION = "1.0.1"', text)
        self.assertNotIn('MANAGER_VERSION = "1.0.0"', text)

    def test_changelog_appended(self) -> None:
        self._run("patch", note="尾部扫描优化")
        text = (self.tmp / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("2.7.0 → 2.7.1", text)
        self.assertIn("尾部扫描优化", text)

    def test_backup_created(self) -> None:
        self._run("patch")
        baks = list(self.tmp.glob("version.py.bak*"))
        self.assertGreaterEqual(len(baks), 1)


# ---------------------------------------------------------------------------
# A2：后台线程硬超时看门狗（orchestrator._bg_*）
# ---------------------------------------------------------------------------
class WatchdogTest(unittest.TestCase):
    """验证 A2 看门狗：登记启动时刻、超时判定、未超时不误报。"""

    def setUp(self) -> None:
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from orchestrator import Orchestrator
        self.orch = Orchestrator.__new__(Orchestrator)
        # 手工初始化 A2 状态（绕过 __init__ 的完整构造）
        self.orch._bg_lock = __import__("threading").Lock()
        self.orch._bg_started_at = {}
        self.orch._bg_abandoned = set()
        self.orch._BG_HARD_TIMEOUT = 480.0
        self.orch._emit = lambda t, p: None

    def test_mark_and_check(self) -> None:
        import threading, time
        self.orch._bg_mark_started("judicator-c-turn3")
        # 刚登记的线程仍在运行 → 未超时，不报悬挂
        thread = threading.Thread(target=lambda: None, daemon=True)
        # 手动塞一个 start time 很久以前 + 一个与当前时间差很小的场景
        self.orch._bg_started_at["judicator-c-turn3"] = (
            time.monotonic() - self.orch._BG_HARD_TIMEOUT - 10
        )
        # 线程 aliveness 无法伪造，直接测超时时间判定分支
        # （用一个永不结束的 daemon 线程模拟悬挂）
        ev = threading.Event()

        def _hang() -> None:
            ev.wait(600)

        t = threading.Thread(target=_hang, name="judicator-c-turn9", daemon=True)
        t.start()
        self.orch._bg_started_at["judicator-c-turn9"] = (
            time.monotonic() - self.orch._BG_HARD_TIMEOUT - 20
        )
        hung = self.orch._bg_check_watchdog("judicator-c-turn9", t)
        self.assertTrue(hung, "超过硬超时的存活线程应被判为悬挂")
        # 未超时的线程不应误报
        t2 = threading.Thread(target=lambda: None, name="judicator-c-turn10",
                              daemon=True)
        t2.start()
        self.orch._bg_started_at["judicator-c-turn10"] = time.monotonic()
        self.assertFalse(self.orch._bg_check_watchdog("judicator-c-turn10", t2),
                         "未超时的线程不应被误判为悬挂")
        # 线程结束后清理登记
        self.orch._bg_started_at["judicator-c-turn10"] = time.monotonic()
        self.orch._bg_check_watchdog("judicator-c-turn10", None)
        self.assertNotIn("judicator-c-turn10", self.orch._bg_started_at)
        ev.set()
        t.join(timeout=2)
        t2.join(timeout=2)


# ---------------------------------------------------------------------------
# A4：config 跨进程原子写
# ---------------------------------------------------------------------------
class AtomicWriteTest(unittest.TestCase):
    """验证 A4：_locked_write_text 原子写 + 锁清理 + 并发安全。"""

    def setUp(self) -> None:
        import json as _json
        self.json = _json
        from config import SessionConfig  # noqa: F401
        from pathlib import Path as _P
        self.tmp = _P(tempfile.mkdtemp(prefix="a4_atomic_"))
        self.target = self.tmp / "config.json"

    def test_locked_write_roundtrip(self) -> None:
        import config as _cfg

        def do_write(topic: str) -> bool:
            from models import SessionConfig
            c = SessionConfig()
            c.topic = topic
            return _cfg.save_config(c, path=self.target, include_secrets=False)

        self.assertTrue(do_write("原子写A"))
        raw = self.json.loads(self.target.read_text(encoding="utf-8"))
        self.assertEqual(raw["topic"], "原子写A")
        # 锁文件应已清理
        lock = self.tmp / ".config.lock"
        self.assertFalse(lock.exists(), "锁文件应在写入后清理")

    def test_concurrent_writes_no_corruption(self) -> None:
        import config as _cfg
        import threading

        errs: list[str] = []

        def w(i: int) -> None:
            try:
                from models import SessionConfig
                c = SessionConfig()
                c.topic = f"并发{i}"
                _cfg.save_config(c, path=self.target, include_secrets=False)
            except Exception as e:  # noqa: BLE001
                errs.append(str(e))

        threads = [threading.Thread(target=w, args=(i,)) for i in range(15)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errs, [])
        # 最终文件 JSON 完整可解析（无残片）
        raw = self.json.loads(self.target.read_text(encoding="utf-8"))
        self.assertIn(raw["topic"], {f"并发{i}" for i in range(15)})


if __name__ == "__main__":
    unittest.main(verbosity=2)

    def test_adopt_running_idempotent_no_duplicate(self) -> None:
        """v2.13.4：adopt_running 同一会话不重复创建 adopted 任务。"""
        from task_runner import TaskSpec
        sdir = Path(self.tmp) / "logs" / "sess-001"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "state.json").write_text(
            json.dumps({"last_turn": 5, "stats": {}}), encoding="utf-8")
        (sdir / "session.json").write_text(
            json.dumps({"topic": "t", "mode": "brainstorm"}), encoding="utf-8")
        # 第一次 adopt：创建 legacy 任务
        d1 = self.runner.adopt_running("sess-001", pid=11111, log_dir=sdir)
        self.assertEqual(d1["task_id"], "legacy-sess-001")
        self.assertEqual(len([s for s in self.runner.snapshot()
                              if s["task_id"] == "legacy-sess-001"]), 1)
        # 第二次 adopt（同一会话新 pid）：不重复创建，仅更新 pid
        d2 = self.runner.adopt_running("sess-001", pid=22222, log_dir=sdir)
        tasks = [s for s in self.runner.snapshot()
                 if s["task_id"] == "legacy-sess-001"]
        self.assertEqual(len(tasks), 1, "不应产生第二个 legacy 任务")
        self.assertEqual(tasks[0]["pid"], 22222)
        self.assertEqual(tasks[0]["status"], "running")

    def test_double_click_gui_task_uses_launch_independent(self) -> None:
        """v2.13.4：launch_independent 对 gui 任务复用原 task_id 拉起（--resume）。
        模拟 manager_gui 双击后的调用（fixture 无 GUI，只验证 task_runner 侧语义）。"""
        from task_runner import TaskSpec
        # 造一个 gui 任务，log_dir 下有可恢复会话
        run_root = Path(self.tmp) / "runner_logs" / "task-9"
        sess = run_root / "2026-12-08_00-00-00_000"
        sess.mkdir(parents=True, exist_ok=True)
        (sess / "state.json").write_text(
            json.dumps({"last_turn": 3, "stats": {}}), encoding="utf-8")
        spec = TaskSpec(task_id="task-9", name="开发系统", topic="开发系统",
                        mode="devteam", managed_by="gui")
        st = TaskState(spec=spec, status="registered", log_dir=run_root)
        self.runner._states[spec.task_id] = st
        # spawn 命令应含 --resume 指向最新会话
        cmd = self.runner._spawn_command(st)
        joined = " ".join(cmd)
        self.assertIn("--resume", joined)
        self.assertIn(str(sess), joined)
        # 拉起成功后状态 running、task_id 不变（不产生 legacy- 副本）
        with mock.patch.object(self.runner, "_spawn_process",
                               return_value=(mock.MagicMock(pid=33333), None)):
            ok = self.runner.launch_independent("task-9")
        self.assertTrue(ok)
        snap = self.runner.get_task("task-9")
        self.assertEqual(snap["task_id"], "task-9")
        self.assertEqual(snap["status"], "running")
        self.assertEqual(snap["pid"], 33333)
        self.assertNotIn("legacy-", snap["task_id"])
        # 没有产生第二个任务
        self.assertEqual(len(self.runner.snapshot()), 1)
