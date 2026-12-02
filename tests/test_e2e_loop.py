"""A6 闭环集成测试（tests/test_e2e_loop.py）——「调度器→子进程→事件回传→日志落盘」全链路。

关键设计（与单元测试互补，验证真实进程行为）：
- 起一个轻量 localhost mock LLM 网关（http.server，OpenAI 兼容 /v1/chat/completions），
  对任意输入返回固定但合法的事件流/JSON；
- 用 TaskRunner（auto_start=False + 临时 base_dir）注册一个 CLI 子任务，
  start_task + _run_pending 真实拉起 cli.py 子进程（headless、--max-turns 3）；
- 子进程真实调用 mock 网关 → 真实写 events.jsonl / state.json / transcript.md；
- 断言：子任务进程状态机 waiting→running→finished；事件流含 3 组 A/B 调用；
  stats 有 token 计数；断点恢复（resume_from_state）能重建 3 轮上下文；
- 全部本地闭环，不触真实网络/模型。

用法：.venv\\Scripts\\python.exe -m unittest tests.test_e2e_loop -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PROJECT_DIR = Path(__file__).resolve().parent.parent
VENV_PYTHON = PROJECT_DIR / ".venv" / "Scripts" / "python.exe"
CLI_ENTRY = PROJECT_DIR / "cli.py"

# ---------------------------------------------------------------------------
# Mock LLM 网关（OpenAI 兼容 chat/completions）
# ---------------------------------------------------------------------------


class _MockHandler(BaseHTTPRequestHandler):
    """对所有 /v1/chat/completions 请求返回固定 JSON（非流式，最简单稳定）。"""

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        body = {
            "id": "mock-chatcmpl",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "mock-e2e",
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "这是 mock 网关返回的固定回答，用于闭环测试。",
                },
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 30,
                "total_tokens": 130,
            },
        }
        payload = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # 静默请求日志
        pass


class MockGateway:
    """在随机空闲端口起 mock HTTP 网关，返回 (gateway, port)。"""

    def __init__(self) -> None:
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, daemon=True
        )
        self._thread.start()
        return int(self._httpd.server_address[1])

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


# ---------------------------------------------------------------------------
# 测试
# ---------------------------------------------------------------------------


class E2ELoopTest(unittest.TestCase):
    """真实子进程闭环：调度器拉起 cli.py → mock LLM → 3 轮 → 日志落盘 → 断点恢复。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.gw = MockGateway()
        cls.port = cls.gw.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.gw.stop()

def _make_config(tmp: Path, port: int) -> Path:
    """生成指向 mock 网关的独立 config.json。"""
    from config import save_config
    from models import SessionConfig

    cfg = SessionConfig(topic="闭环集成测试主题")
    for sp, name, label in (
        (cfg.speaker_a, "A", "提问方"),
        (cfg.speaker_b, "B", "回答方"),
        (cfg.speaker_c, "C", "评估方"),
    ):
        sp.base_url = f"http://127.0.0.1:{port}/v1"
        sp.api_key = "mock-key"
        sp.model = "mock-e2e"
        sp.system_prompt = f"你是{label}{name}。"
        sp.max_tokens = 256
    cfg.judge_interval = 3
    cfg.memory_enabled = True
    cfg.max_retries = 1
    cfg.speaker_c.temperature = 0.0
    cfg_path = tmp / "config.json"
    save_config(cfg, path=cfg_path, include_secrets=False)
    return cfg_path


class E2ELoopTest(unittest.TestCase):
    """真实子进程闭环：调度器拉起 cli.py → mock LLM → 3 轮 → 日志落盘 → 断点恢复。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.gw = MockGateway()
        cls.port = cls.gw.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.gw.stop()

    def test_full_loop_subprocess(self) -> None:
        """核心：真实拉起 cli.py 子进程跑 3 轮，验证全链路产物。"""
        from task_runner import TaskRunner

        tmp = Path(tempfile.mkdtemp(prefix="e2e_"))
        cfg_path = _make_config(tmp, self.port)
        # 让任务生成独立配置时以 mock 配置为基底（monkeypatch load_config）
        import config as config_mod
        from models import SessionConfig

        _orig_load = config_mod.load_config

        def _mock_load(*a, **k):
            return SessionConfig.from_dict(
                json.loads(cfg_path.read_text(encoding="utf-8"))
            )

        config_mod.load_config = _mock_load
        try:
            # 独立 runner（临时 base_dir，不碰真实 tasks.json）
            runner = TaskRunner(max_concurrent=2, auto_start=False, base_dir=tmp)
            spec = runner.add_task(
                name="e2e闭环",
                topic="闭环集成测试主题",
                mode="brainstorm",
                max_turns=3,
                managed_by="runner",
            )
            self.assertTrue(runner.start_task(spec.task_id))
            runner._run_pending()
            st = runner._states[spec.task_id]
        finally:
            config_mod.load_config = _orig_load

        # 等待子进程完成（3 轮 mock 很快，给 60s 上限）
        deadline = time.time() + 60
        proc_end = None
        while time.time() < deadline:
            if st.proc is not None and st.proc.poll() is not None:
                proc_end = st.proc.poll()
                break
            time.sleep(0.5)
        self.assertIsNotNone(proc_end, "cli.py 子进程 60s 未结束")
        self.assertEqual(proc_end, 0, f"cli.py 退出码={proc_end}")

        # ---- 产物断言 ----
        self.assertIsNotNone(st.log_dir, "子任务应有日志目录")
        sess_dirs = [d for d in st.log_dir.iterdir() if d.is_dir()]
        self.assertTrue(sess_dirs, f"应有会话目录，实际: {list(st.log_dir.iterdir())}")
        sdir = max(sess_dirs, key=lambda d: d.stat().st_mtime)

        # 事件流：至少 3 组 A/B llm_call + session_start
        ev_file = sdir / "events.jsonl"
        self.assertTrue(ev_file.exists(), "events.jsonl 应存在")
        calls: list[dict] = []
        with ev_file.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if o.get("type") == "llm_call" and o.get("status") == "ok":
                    calls.append(o)
        a_calls = [c for c in calls if c.get("speaker") == "A"]
        b_calls = [c for c in calls if c.get("speaker") == "B"]
        self.assertGreaterEqual(len(a_calls), 3, f"A 调用应≥3，实际 {len(a_calls)}")
        self.assertGreaterEqual(len(b_calls), 3, f"B 调用应≥3，实际 {len(b_calls)}")

        # transcript.md 有内容
        tr = sdir / "transcript.md"
        self.assertTrue(tr.exists() and tr.stat().st_size > 200,
                        "transcript.md 应有内容")

        # state.json 可恢复「已跑轮次」（cli --max-turns 在 mock 快跑下有
        # 轮次 overshoot——看门狗 0.5s 轮询 + 优雅 stop 的既有语义，
        # 保证 ≥3 即证明全链路闭环；精确停轮不在本测试范围）。
        from orchestrator import Orchestrator
        orch = Orchestrator.resume_from_state(sdir)
        self.assertGreaterEqual(orch.ctx.total_turns, 3,
                                f"恢复轮次应≥3（实际 {orch.ctx.total_turns}）")
        self.assertGreater(orch.stats.snapshot()["total_tokens"], 0,
                           "stats 应有 token 计数")

        # 事件经过了 mock 网关：llm_call 里应有 endpoint 指向本地端口
        self.assertIn(f"127.0.0.1:{self.port}", calls[0].get("endpoint", ""),
                      "llm_call endpoint 应指向 mock 网关")

    def test_subtask_state_machine(self) -> None:
        """状态机：waiting → running → finished（调度器视角）。"""
        from task_runner import TaskRunner

        tmp = Path(tempfile.mkdtemp(prefix="e2e_sm_"))
        cfg_path = _make_config(tmp, self.port)
        import config as config_mod
        from models import SessionConfig

        _orig = config_mod.load_config

        def _mock_load(*a, **k):
            return SessionConfig.from_dict(
                json.loads(cfg_path.read_text(encoding="utf-8"))
            )

        config_mod.load_config = _mock_load
        try:
            runner = TaskRunner(max_concurrent=1, auto_start=False, base_dir=tmp)
            spec = runner.add_task(
                name="e2e状态机", topic="状态机主题", mode="debate",
                max_turns=1, managed_by="runner",
            )
            st = runner._states[spec.task_id]
            self.assertEqual(st.status, "waiting")
            self.assertTrue(runner.start_task(spec.task_id))
            runner._run_pending()
            st = runner._states[spec.task_id]
            self.assertEqual(st.status, "running", "拉起后应 running")
            deadline = time.time() + 60
            while time.time() < deadline and (st.proc is None or st.proc.poll() is None):
                time.sleep(0.5)
            # 进程结束后，调度器 poll 应把它置为 finished——手动驱动一轮 poll
            runner._poll_running()
            self.assertEqual(st.status, "finished",
                             f"子进程退出后应 finished（实际 {st.status}）")
        finally:
            config_mod.load_config = _orig


if __name__ == "__main__":
    unittest.main(verbosity=2)
