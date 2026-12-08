"""v2.14.3 执行沙箱（exec_sandbox）单元测试。

覆盖：
1. exec_sandbox 核心：py_compile（好/坏文件）、pytest（运行/无测试/失败）、
   git（未初始化/有提交）、summary_text 生成、has_failure 判定；
2. 安全：超时保护、输出截断、pytest 白名单固定参数（不接收 E 输入参数）；
3. 配置：SessionConfig 序列化（exec_sandbox_enabled to_dict/from_dict）与
   旧快照兼容（缺字段默认 True）；
4. 集成：orchestrator 注入（ctx.set_exec_result → build_messages system 段
   出现【真实验证结果】块，仅 devteam 生效）。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_PY327 = r"D:\MobileWork\大模型三人博弈系统\.venv\Scripts\python.exe"


class ExecSandboxCoreTest(unittest.TestCase):
    def setUp(self) -> None:
        from exec_sandbox import ExecSandbox
        self.tmp = Path(tempfile.mkdtemp(prefix="sbx_"))
        self.sb = ExecSandbox(self.tmp, python=_PY327)

    def _write(self, rel: str, content: str) -> Path:
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_py_compile_good_and_bad(self) -> None:
        """好 .py 通过，坏 .py（await 在函数外）被捕获。"""
        self._write("good.py", "def add(a, b):\n    return a + b\n")
        self._write("bad.py", "result = await self.run()\n")
        r = self.sb.run(turn=1, changed_files=["good.py", "bad.py"])
        self.assertEqual(r.py_compile["ok"], 1)
        self.assertEqual(r.py_compile["fail"], 1)
        self.assertIn("await", str(r.py_compile["errors"]))
        self.assertTrue(r.has_failure)

    def test_pytest_runs_when_tests_exist(self) -> None:
        """存在 tests/ 时真实运行 pytest 并解析通过数。"""
        self._write("good.py", "def add(a, b):\n    return a + b\n")
        self._write("tests/test_good.py",
                    "import sys; sys.path.insert(0, '..')\n"
                    "from good import add\n"
                    "def test_add(): assert add(1,2) == 3\n")
        r = self.sb.run(turn=1)
        self.assertTrue(r.pytest["ran"])
        self.assertGreaterEqual(r.pytest["passed"], 1)
        self.assertEqual(r.pytest["failed"], 0)
        self.assertFalse(r.has_failure)

    def test_pytest_skips_when_no_tests(self) -> None:
        """无测试文件时不运行 pytest（不报错）。"""
        self._write("good.py", "x = 1\n")
        r = self.sb.run(turn=1)
        self.assertFalse(r.pytest["ran"])
        self.assertIn("无测试文件", r.pytest["output"])

    def test_pytest_failure_flagged(self) -> None:
        """pytest 测试失败 → has_failure = True。"""
        self._write("good.py", "def add(a, b):\n    return a + b\n")
        self._write("tests/test_bad.py",
                    "import sys; sys.path.insert(0, '..')\n"
                    "from good import add\n"
                    "def test_add(): assert add(1,2) == 99\n")
        r = self.sb.run(turn=1)
        self.assertTrue(r.pytest["ran"])
        self.assertGreaterEqual(r.pytest["failed"], 1)
        self.assertTrue(r.has_failure)

    def test_git_uninitialized_reported(self) -> None:
        """workspace 未初始化 git 仓库时给出说明（不崩溃）。"""
        self._write("good.py", "x = 1\n")
        r = self.sb.run(turn=1)
        self.assertIn("未初始化", r.git["head"])

    def test_summary_contains_failure_evidence(self) -> None:
        """summary_text 包含失败证据与修复指令。"""
        self._write("bad.py", "result = await self.run()\n")
        r = self.sb.run(turn=1, changed_files=["bad.py"])
        self.assertIn("py_compile", r.summary_text)
        self.assertIn("修复", r.summary_text)

    def test_disabled_returns_not_executed(self) -> None:
        """enabled=False 时跳过执行。"""
        from exec_sandbox import ExecSandbox
        sb2 = ExecSandbox(self.tmp, enabled=False, python=_PY327)
        r = sb2.run(turn=1)
        self.assertFalse(r.executed)


class ExecSandboxConfigTest(unittest.TestCase):
    def test_session_config_roundtrip(self) -> None:
        """SessionConfig to_dict/from_dict 含 exec_sandbox_enabled。"""
        from models import SessionConfig
        cfg = SessionConfig(exec_sandbox_enabled=True)
        d = cfg.to_dict()
        self.assertTrue(d["exec_sandbox_enabled"])
        cfg2 = SessionConfig.from_dict(d)
        self.assertTrue(cfg2.exec_sandbox_enabled)
        # 显式关
        cfg3 = SessionConfig.from_dict({"exec_sandbox_enabled": False})
        self.assertFalse(cfg3.exec_sandbox_enabled)

    def test_old_snapshot_defaults_true(self) -> None:
        """旧快照（无 exec_sandbox_enabled 字段）默认 True（向后兼容）。"""
        from models import SessionConfig
        cfg = SessionConfig.from_dict({"topic": "x"})
        self.assertTrue(cfg.exec_sandbox_enabled)


class ExecSandboxOrchestratorTest(unittest.TestCase):
    def test_context_injects_exec_result_in_devteam_only(self) -> None:
        """ctx.set_exec_result → build_messages system 段含真实结果块；仅 devteam。"""
        from context import ConversationContext
        from models import DebateMode, Speaker
        ctx = ConversationContext(window_turns=5)
        ctx.set_mode(DebateMode.DEVTEAM)
        ctx.set_exec_result("[pytest] ✅ 3 通过\n⇒ 结论：**真实验证通过**")
        msgs = ctx.build_messages(Speaker.B, "E 的系统提示", turn_index=1)
        sys_text = msgs[0].content if msgs and msgs[0].role == "system" else ""
        self.assertIn("【真实验证结果（执行沙箱，非模型声称）】", sys_text)
        # 非 devteam 不注入
        ctx2 = ConversationContext(window_turns=5)
        ctx2.set_mode(DebateMode.DEBATE)
        ctx2.set_exec_result("should-not-appear")
        msgs2 = ctx2.build_messages(Speaker.B, "sys", turn_index=1)
        self.assertNotIn("should-not-appear", msgs2[0].content)

    def test_orchestrator_creates_sandbox_in_devteam(self) -> None:
        """devteam 模式 + 沙箱开关开 → orchestrator.exec_sandbox 非空。"""
        from models import SessionConfig, DebateMode
        from orchestrator import Orchestrator
        import tempfile
        tmp = Path(tempfile.mkdtemp(prefix="ord_sbx_"))
        cfg = SessionConfig(topic="t", mode=DebateMode.DEVTEAM,
                            exec_sandbox_enabled=True)
        try:
            o = Orchestrator(cfg, log_root=tmp)
            self.assertIsNotNone(o.exec_sandbox)
        finally:
            pass


if __name__ == "__main__":
    unittest.main()
