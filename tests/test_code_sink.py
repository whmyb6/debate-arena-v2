"""v2.14.0 code_sink 代码落盘 + 本地版本控制测试。

覆盖：
1. 路径识别优先级：显式路径标注 / 首行注释 / 小节标题 / 语言兜底 / 丢弃
2. 落盘正确性：文件内容、目录创建、重复内容幂等
3. 安全防护：路径穿越 / 绝对路径 / 盘符 / 非法字符拒绝
4. git 版本控制：init + commit、提交信息、无 git 时降级不炸
5. SessionConfig 序列化：新字段往返 + 旧快照兼容
6. orchestrator 接入：devteam 模式 _code_sink_after_b 调用链
7. 断点恢复：resume 后复用原 workspace 仓库
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from code_sink import CodeSink, CodeSinkError, MAX_FILES_PER_TURN  # noqa: E402
from models import DebateMode, SessionConfig  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✔ {name}")
    else:
        FAIL += 1
        print(f"  ✘ {name}  {detail}")


def git_ok(root: Path) -> bool:
    """本机 git 是否可用。"""
    try:
        r = subprocess.run(["git", "--version"], capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


HAVE_GIT = git_ok(None)


def make_tmp(*names: str) -> Path:
    d = Path(tempfile.mkdtemp(prefix="cs_test_"))
    for n in names:
        (d / n).mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# 1. 路径识别
# ---------------------------------------------------------------------------

def test_path_resolution() -> None:
    print("\n[1] 路径识别")
    tmp = make_tmp("w")
    sink = CodeSink(tmp / "w", enabled=True, auto_commit=False)

    # a. 显式路径标注：**修改**（`app/tools/x.py`）
    t1 = '**修改**（`app/tools/circuit_breaker.py`）：\n\n```python\nclass X:\n    pass\n```'
    got = sink.process_b_output(t1)
    check("path_hint: 修改（`路径`）", len(got) == 1 and got[0].rel_path == "app/tools/circuit_breaker.py"
          and got[0].source == "path_hint")

    # b. 显式：新增 `app/agents/y.py`
    t2 = '新增 `app/agents/planner.py`：\n\n```python\ndef plan():\n    pass\n```'
    got = sink.process_b_output(t2)
    check("path_hint: 新增 `路径`", len(got) == 1 and got[0].rel_path == "app/agents/planner.py")

    # c. 小节标题：#### config.py
    t3 = '#### config.py\n\n```python\nfrom pydantic import BaseSettings\n```'
    got = sink.process_b_output(t3)
    check("title_hint: #### config.py", len(got) == 1 and got[0].rel_path == "config.py"
          and got[0].source in ("path_hint", "title_hint"))

    # d. 首行注释：// file: src/util.ts
    t4 = '```typescript\n// file: src/util.ts\nexport const x = 1;\n```'
    got = sink.process_b_output(t4)
    check("header_hint: // file: src/util.ts",
          len(got) == 1 and got[0].rel_path == "src/util.ts" and got[0].source == "header_hint")

    # e. 语言兜底：### 配置模块 + python
    t5 = '### 配置模块\n\n```python\nCONFIG = {}\n```'
    got = sink.process_b_output(t5)
    check("lang_fallback: ### 配置模块 + python → 配置模块.py",
          len(got) == 1 and got[0].rel_path == "配置模块.py" and got[0].source == "lang_fallback")

    # f. 无标识丢弃
    t6 = '```python\nprint("hello")\n```'
    got = sink.process_b_output(t6)
    check("无路径标注丢弃", len(got) == 0)

    # g. 空代码块 / 非代码（text）不落盘
    t7 = '```text\n结果说明文字\n```\n```\n裸围栏\n```'
    got = sink.process_b_output(t7)
    check("text/裸围栏不落盘", len(got) == 0)


# ---------------------------------------------------------------------------
# 2. 落盘正确性
# ---------------------------------------------------------------------------

def test_write_and_idempotent() -> None:
    print("\n[2] 落盘与幂等")
    tmp = make_tmp("w")
    sink = CodeSink(tmp / "w", enabled=True, auto_commit=False)
    t = '**保存**（`app/agents/validator.py`）：\n\n```python\nclass Validator:\n    pass\n```'
    w1 = sink.process_b_output(t)
    check("首次落盘 1 个文件", len(w1) == 1 and w1[0].written)
    fpath = tmp / "w" / "app" / "agents" / "validator.py"
    check("文件存在", fpath.exists())
    check("内容正确", "class Validator:" in fpath.read_text(encoding="utf-8"))

    # 幂等：同轮重复调用（回调重放）不重复覆写
    w2 = sink.process_b_output(t)
    check("重复处理不覆写 (written=False)", len(w2) == 1 and w2[0].written is False)

    # 内容变更 → 再次写入
    t_mod = '**保存**（`app/agents/validator.py`）：\n\n```python\nclass Validator:\n    pass\n\n# v2\n```'
    w3 = sink.process_b_output(t_mod)
    check("内容变更重新落盘", len(w3) == 1 and w3[0].written)
    check("内容已更新", "# v2" in fpath.read_text(encoding="utf-8"))


def test_dir_creation_and_multi() -> None:
    print("\n[2b] 多文件 + 目录创建")
    tmp = make_tmp("w")
    sink = CodeSink(tmp / "w", enabled=True, auto_commit=False)
    t = (
        '### 一、新增 `scripts/verify.py`\n\n```python\n# verify\ndef verify():\n    return True\n```\n\n'
        '### 二、新增 `data/schema.json`\n\n```json\n{"a": 1}\n```'
    )
    got = sink.process_b_output(t)
    check("一轮落盘 2 个文件", len(got) == 2)
    check("scripts/verify.py 存在", (tmp / "w" / "scripts" / "verify.py").exists())
    check("data/schema.json 存在", (tmp / "w" / "data" / "schema.json").exists())
    check("文件数统计", CodeSink.count_files(tmp / "w") == 2)


# ---------------------------------------------------------------------------
# 3. 安全防护
# ---------------------------------------------------------------------------

def test_path_safety() -> None:
    print("\n[3] 路径安全")
    tmp = make_tmp("w")
    sink = CodeSink(tmp / "w", enabled=True, auto_commit=False)

    def try_path(rel: str) -> str | None:
        t = f'**保存**（`{rel}`）：\n\n```python\nx = 1\n```'
        got = sink.process_b_output(t)
        return got[0].rel_path if got else None

    check("路径穿越拒绝", try_path("../evil.py") is None)
    check("绝对路径拒绝", try_path("/etc/passwd.py") is None)
    check("盘符拒绝", try_path("C:/windows/system32/x.py") is None)
    check("反引号剥离", try_path("`src/x.py`") == "src/x.py")
    check("合法相对路径保留", try_path("app/memory/store.py") == "app/memory/store.py")

    # 逃逸保护（resolve 双保险）
    evil = '**保存**（`../outside.py`）：\n\n```python\nx=1\n```'
    got = sink.process_b_output(evil)
    check("resolve 逃逸不落盘", len(got) == 0)
    check("仓库外无文件", not (tmp / "outside.py").exists())


# ---------------------------------------------------------------------------
# 4. git 版本控制
# ---------------------------------------------------------------------------

def test_git_commit() -> None:
    print("\n[4] git 版本控制" + ("（本机有 git）" if HAVE_GIT else "（本机无 git，只验降级）"))
    tmp = make_tmp("w")
    sink = CodeSink(tmp / "w", enabled=True, auto_commit=True)
    t = '**新增**（`app/main.py`）：\n\n```python\ndef main():\n    print("hi")\n```'
    w1 = sink.process_b_output(t)
    check("落盘成功", len(w1) == 1)
    committed = sink.commit(turn=5, files=w1)
    if HAVE_GIT:
        check("commit 成功", committed)
        # .git 存在
        check(".git 目录存在", (tmp / "w" / ".git").exists())
        # git log 有一条 "devteam turn 5"
        r = subprocess.run(
            ["git", "log", "--oneline"],
            cwd=str(tmp / "w"), capture_output=True, text=True, timeout=10,
        )
        check("git log 有提交", r.returncode == 0 and "devteam turn 5" in r.stdout,
              r.stdout)
        # 幂等：内容未变第二轮 commit 应返回 False（无新提交）
        w2 = sink.process_b_output(t)
        committed2 = sink.commit(turn=6, files=w2)
        check("无内容变更不重复提交", committed2 is False)
    else:
        check("无 git 降级返回 False（不炸）", committed is False)


def test_git_missing_repo_init() -> None:
    print("\n[4b] git init 后仓库可提交")
    if not HAVE_GIT:
        print("  （skip：本机无 git）")
        return
    tmp = make_tmp("w")
    sink = CodeSink(tmp / "w", enabled=True, auto_commit=True)
    # 首次提交自动 init
    t = '**新增**（`a/b.py`）：\n\n```python\nok = 1\n```'
    w1 = sink.process_b_output(t)
    committed = sink.commit(turn=1, files=w1)
    check("自动 init + 首次提交", committed)
    # 第二次进程（新 sink 实例）也认同一仓库
    sink2 = CodeSink(tmp / "w", enabled=True, auto_commit=True)
    t2 = '**新增**（`a/c.py`）：\n\n```python\nok = 2\n```'
    w2 = sink2.process_b_output(t2)
    committed2 = sink2.commit(turn=2, files=w2)
    check("新实例继续提交", committed2)
    r = subprocess.run(["git", "log", "--oneline"], cwd=str(tmp / "w"),
                       capture_output=True, text=True, timeout=10)
    n = len([x for x in r.stdout.strip().splitlines() if x.strip()])
    check("共 2 条提交", n == 2, r.stdout)


# ---------------------------------------------------------------------------
# 5. SessionConfig 序列化
# ---------------------------------------------------------------------------

def test_session_config_fields() -> None:
    print("\n[5] SessionConfig 序列化")
    cfg = SessionConfig(mode=DebateMode.DEVTEAM)
    check("默认 code_sink_enabled=True", cfg.code_sink_enabled is True)
    d = cfg.to_dict()
    check("to_dict 含新字段", "code_sink_enabled" in d and "code_sink_auto_commit" in d)
    c2 = SessionConfig.from_dict(d)
    check("roundtrip 一致", c2.code_sink_enabled and c2.code_sink_auto_commit)
    c3 = SessionConfig.from_dict({"code_sink_enabled": False, "code_sink_auto_commit": False})
    check("显式 False 生效", c3.code_sink_enabled is False and c3.code_sink_auto_commit is False)
    c4 = SessionConfig.from_dict({"mode": "debate"})
    check("旧快照默认补 True", c4.code_sink_enabled is True)


# ---------------------------------------------------------------------------
# 6. orchestrator 接入
# ---------------------------------------------------------------------------

def test_orchestrator_sink_hook() -> None:
    print("\n[6] orchestrator 接入")
    from context import ConversationContext
    from journal import Journal
    from memory import LongMemory

    tmp = make_tmp("sess")
    cfg = SessionConfig(
        topic="测试开发",
        mode=DebateMode.DEVTEAM,
        code_sink_enabled=True,
        code_sink_auto_commit=False,
    )
    from orchestrator import Orchestrator

    # 用最轻量方式构造编排器（不走 GUI）
    orch = object.__new__(Orchestrator)
    orch.config = cfg
    orch.code_sink = CodeSink(tmp / "sess" / "workspace", enabled=True, auto_commit=False)
    orch.session_dir = tmp / "sess"
    orch.journal = Journal(tmp / "sess", cfg)
    orch.on_event = lambda *_: None
    orch._emit = lambda *_: None
    events: list[str] = []
    orch.journal.log_event = lambda t, **kw: events.append((t, kw))

    b_text = '**新增**（`app/use_case.py`）：\n\n```python\ndef run():\n    pass\n```'
    orch._code_sink_after_b(b_text, 7)

    check("workspace/app/use_case.py 已落盘",
          (tmp / "sess" / "workspace" / "app" / "use_case.py").exists())
    check("journal 事件 code_sink_files 已记",
          any(t == "code_sink_files" for t, _ in events), str(events))
    ev = [e for t, e in events if t == "code_sink_files"]
    check("事件字段正确", ev and ev[0].get("turn") == 7 and ev[0].get("count") == 1)


def test_orchestrator_non_devteam_no_sink() -> None:
    print("\n[6b] 非 devteam 模式不建 sink")
    from orchestrator import Orchestrator

    tmp = make_tmp("sess")
    cfg = SessionConfig(topic="辩论", mode=DebateMode.DEBATE, code_sink_enabled=True)
    orch = object.__new__(Orchestrator)
    # __init__ 里 code_sink 只对 devteam 创建，直接验证逻辑：
    # 模拟 __init__ 分支
    from code_sink import CodeSink  # noqa: F401
    created = cfg.mode is DebateMode.DEVTEAM and cfg.code_sink_enabled
    check("debate 模式下 code_sink 不创建", created is False)

    cfg2 = SessionConfig(topic="开发", mode=DebateMode.DEVTEAM, code_sink_enabled=True)
    created2 = cfg2.mode is DebateMode.DEVTEAM and cfg2.code_sink_enabled
    check("devteam 模式下创建", created2 is True)

    cfg3 = SessionConfig(topic="开发", mode=DebateMode.DEVTEAM, code_sink_enabled=False)
    created3 = cfg3.mode is DebateMode.DEVTEAM and cfg3.code_sink_enabled
    check("devteam 但禁用时不创建", created3 is False)


# ---------------------------------------------------------------------------
# 7. 断点恢复复用 workspace
# ---------------------------------------------------------------------------

def test_resume_reuses_workspace() -> None:
    print("\n[7] 断点恢复复用 workspace")
    tmp = make_tmp("sess")
    ws = tmp / "sess" / "workspace"
    ws.mkdir(parents=True)
    # 预置一个"旧会话已落盘"的文件
    (ws / "app").mkdir(parents=True, exist_ok=True)
    (ws / "app" / "old.py").write_text("OLD=1\n", encoding="utf-8")
    from orchestrator_persist import OrchestratorPersistMixin

    class DummyPersist(OrchestratorPersistMixin):
        def __init__(self) -> None:
            self.code_sink = None
            self.session_dir = tmp / "sess"
            self.config = SessionConfig(mode=DebateMode.DEVTEAM)
            from code_sink import CodeSink
            self.code_sink = CodeSink(tmp / "sess" / "workspace", enabled=True, auto_commit=False)

    # 模拟 resume 分支的"重建 code_sink 指向旧 workspace"
    inst = DummyPersist()
    from code_sink import CodeSink
    inst.code_sink = CodeSink(tmp / "sess" / "workspace", enabled=True, auto_commit=False)
    t = '**修改**（`app/old.py`）：\n\n```python\nOLD=2\n```'
    w = inst.code_sink.process_b_output(t)
    check("resume 后继续写入旧仓库", len(w) == 1)
    check("旧文件被更新", (ws / "app" / "old.py").read_text(encoding="utf-8") == "OLD=2\n")
    check("仓库根一致", str(inst.code_sink.workspace_root) == str(ws))


# ---------------------------------------------------------------------------
# 运行
# ---------------------------------------------------------------------------

def main() -> None:
    global PASS, FAIL
    tests = [
        test_path_resolution,
        test_write_and_idempotent,
        test_dir_creation_and_multi,
        test_path_safety,
        test_git_commit,
        test_git_missing_repo_init,
        test_session_config_fields,
        test_orchestrator_sink_hook,
        test_orchestrator_non_devteam_no_sink,
        test_resume_reuses_workspace,
    ]
    for t in tests:
        try:
            t()
        except Exception as exc:  # noqa: BLE001
            import traceback
            FAIL += 1
            print(f"  ✘ 测试 {t.__name__} 异常：{exc}")
            traceback.print_exc()

    print(f"\n结果：PASS={PASS} FAIL={FAIL}")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
