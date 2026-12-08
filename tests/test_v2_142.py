"""v2.14.2 单元测试：最大任务数（-1=不限）+ 默认大模型模板。

覆盖：
1. 最大任务数语义：默认 -1 不限制；_normalize_concurrent 规整；_concurrent_full 闸判断；
2. 默认大模型模板：首个被拉起子任务触发捕获；模板只含 base_url/model（不含 api_key，
   防掩码污染/明文泄漏）；后续子任务独立 config 继承模板；tasks.json 持久化/恢复。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


_DUMMY_GLOBAL_CFG = {
    "topic": "测试主题",
    "mode": "brainstorm",
    "speaker_a": {
        "name": "A", "label": "发散方",
        "base_url": "http://127.0.0.1:8788/v1", "api_key": "",
        "model": "auto", "temperature": 0.9, "max_tokens": 4096,
    },
    "speaker_b": {
        "name": "B", "label": "挑战方",
        "base_url": "http://127.0.0.1:8788/v1", "api_key": "",
        "model": "moma-coding-auto/moma/coding-auto", "temperature": 0.75,
        "max_tokens": 4096,
    },
    "speaker_c": {
        "name": "C", "label": "引导者",
        "base_url": "http://127.0.0.1:8788/v1", "api_key": "",
        "model": "moma-coding-auto/moma/coding-auto", "temperature": 0.35,
        "max_tokens": 8192,
    },
}


class _CfgCtx:
    """把 config 模块的 CONFIG_PATH/SECRETS_PATH 临时指向测试目录。"""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self._bak_cfg = None
        self._bak_sec = None

    def __enter__(self):
        import config as config_mod
        self._bak_cfg = config_mod.CONFIG_PATH
        self._bak_sec = config_mod.SECRETS_PATH
        cfg_file = self.tmp / "config.json"
        cfg_file.write_text(json.dumps(_DUMMY_GLOBAL_CFG, ensure_ascii=False),
                            encoding="utf-8")
        config_mod.CONFIG_PATH = cfg_file
        config_mod.SECRETS_PATH = self.tmp / "secrets.dat"
        return config_mod

    def __exit__(self, *exc):
        import config as config_mod
        config_mod.CONFIG_PATH = self._bak_cfg
        config_mod.SECRETS_PATH = self._bak_sec
        return False


class MaxConcurrentTest(unittest.TestCase):
    def setUp(self) -> None:
        from task_runner import TaskRunner
        self.tmp = Path(tempfile.mkdtemp())
        self.runner = TaskRunner(auto_start=False, base_dir=self.tmp)

    def test_default_unlimited(self) -> None:
        """默认最大任务数 = -1 = 不限。"""
        self.assertEqual(self.runner.max_concurrent, -1)
        self.assertTrue(self.runner.unlimited_concurrent)
        self.assertFalse(self.runner._concurrent_full())

    def test_normalize_concurrent(self) -> None:
        """-1/0/None → -1（不限）；正数 → 至少 1。"""
        from task_runner import TaskRunner
        self.assertEqual(TaskRunner._normalize_concurrent(-1), -1)
        self.assertEqual(TaskRunner._normalize_concurrent(0), -1)
        self.assertEqual(TaskRunner._normalize_concurrent(None), -1)
        self.assertEqual(TaskRunner._normalize_concurrent(-5), -1)
        self.assertEqual(TaskRunner._normalize_concurrent(1), 1)
        self.assertEqual(TaskRunner._normalize_concurrent(8), 8)

    def test_concurrent_full_boundary(self) -> None:
        """_concurrent_full：限流模式下按 running 计数判断；不限恒 False。"""
        self.runner.set_max_concurrent(1)
        self.runner._running_count = 1
        self.assertTrue(self.runner._concurrent_full())
        self.runner.set_max_concurrent(-1)
        self.runner._running_count = 99
        self.assertFalse(self.runner._concurrent_full())

    def test_run_pending_unlimited_pulls_all(self) -> None:
        """不限（-1）时，多个手动任务可同时被拉起，不互相排队。"""
        from task_runner import TaskState
        s1 = self.runner.add_task("任务一", "t1", managed_by="gui")
        s2 = self.runner.add_task("任务二", "t2", managed_by="gui")
        with self.runner._lock:
            for tid in (s1.task_id, s2.task_id):
                st = self.runner._states[tid]
                st.status = "waiting"
                st.manual_start = True
        with mock.patch.object(self.runner, "_spawn_process",
                               return_value=(mock.Mock(pid=111), None)):
            self.runner._run_pending()
        with self.runner._lock:
            statuses = {s1.task_id: self.runner._states[s1.task_id].status,
                        s2.task_id: self.runner._states[s2.task_id].status}
        self.assertEqual(set(statuses.values()), {"running"})
        self.assertEqual(self.runner._running_count, 2)


class ModelTemplateTest(unittest.TestCase):
    def setUp(self) -> None:
        from task_runner import TaskRunner
        self.tmp = Path(tempfile.mkdtemp())
        self.runner = TaskRunner(auto_start=False, base_dir=self.tmp)
        self.runner._model_template = None  # 强制从不带模板开始

    def _ensure(self, name: str) -> Path:
        """添加任务 + 补 log_dir + 调 _ensure_task_config 返回配置路径。"""
        spec = self.runner.add_task(name, f"主题-{name}", managed_by="gui")
        st = self.runner._states[spec.task_id]
        st.log_dir = self.tmp / "runner_logs" / spec.task_id
        st.log_dir.mkdir(parents=True, exist_ok=True)
        return self.runner._ensure_task_config(st)

    def test_capture_on_first_task(self) -> None:
        """首个任务触发模板捕获。"""
        with _CfgCtx(self.tmp):
            path = self._ensure("任务一")
        tmpl = self.runner._model_template
        self.assertIsNotNone(tmpl)
        assert tmpl is not None
        self.assertEqual(tmpl["speaker_a"]["model"], "auto")
        self.assertEqual(tmpl["speaker_b"]["model"],
                         "moma-coding-auto/moma/coding-auto")
        # 模板不落密钥
        for attr in ("speaker_a", "speaker_b", "speaker_c"):
            self.assertNotIn("api_key", tmpl[attr])

    def test_no_template_on_empty_config(self) -> None:
        """全空配置（旧 exe 缺陷场景）不建立半成品模板。"""
        empty = dict(_DUMMY_GLOBAL_CFG)
        for a in ("speaker_a", "speaker_b", "speaker_c"):
            empty[a] = dict(empty[a], base_url="", model="")
        import config as config_mod
        with _CfgCtx(self.tmp) as cm:
            (self.tmp / "config.json").write_text(
                json.dumps(empty, ensure_ascii=False), encoding="utf-8")
            self._ensure("任务一")
        self.assertIsNone(self.runner._model_template)

    def test_template_applied_to_second_task(self) -> None:
        """第二个任务继承首个任务的 base_url/model。"""
        with _CfgCtx(self.tmp):
            self._ensure("任务一")
            path2 = self._ensure("任务二")
        cfg2 = json.loads(Path(path2).read_text(encoding="utf-8"))
        self.assertEqual(cfg2["speaker_a"]["base_url"], "http://127.0.0.1:8788/v1")
        self.assertEqual(cfg2["speaker_a"]["model"], "auto")
        self.assertEqual(cfg2["speaker_b"]["model"],
                         "moma-coding-auto/moma/coding-auto")

    def test_template_persisted_in_tasks_json(self) -> None:
        """模板持久化到 tasks.json 并可恢复。"""
        with _CfgCtx(self.tmp):
            self._ensure("任务一")
        tasks_file = self.tmp / "runner_logs" / "tasks.json"
        self.assertTrue(tasks_file.exists())
        data = json.loads(tasks_file.read_text(encoding="utf-8"))
        self.assertEqual(data["model_template"]["speaker_a"]["model"], "auto")
        # 新 runner 从 tasks.json 恢复模板
        from task_runner import TaskRunner
        runner2 = TaskRunner(auto_start=False, base_dir=self.tmp)
        self.assertEqual(runner2._model_template["speaker_a"]["model"], "auto")

    def test_template_never_overwrites_global_secrets(self) -> None:
        """模板应用不污染全局/独立 config 的 api_key（掩码不覆盖真实 key）。"""
        # 伪造全局 secrets.dat 里有真实 key
        with _CfgCtx(self.tmp):
            # 直接写真实密钥到 secrets.dat（fallback 混淆：OBF1 + base64）
            payload = json.dumps(
                {"a": "KEY_A", "b": "KEY_B", "c": "KEY_C"}, ensure_ascii=False)
            (self.tmp / "secrets.dat").write_bytes(
                b"OBF1:" + payload.encode("utf-8"))
            path1 = self._ensure("任务一")
            path2 = self._ensure("任务二")
        # 独立配置仅含掩码（api_key 不落盘），真实 key 来自 secrets.dat 还原
        cfg2 = json.loads(Path(path2).read_text(encoding="utf-8"))
        self.assertTrue(not cfg2["speaker_a"]["api_key"]
                        or "XXX" in cfg2["speaker_a"]["api_key"]
                        or cfg2["speaker_a"]["api_key"].startswith("***"))
        # 模板对象本身不含 key
        self.assertTrue(all("api_key" not in v for v in
                            self.runner._model_template.values()))


if __name__ == "__main__":
    unittest.main()
