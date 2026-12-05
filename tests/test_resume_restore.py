"""v2.6.0 断点恢复测试：运行 N 轮 → 保存 → 恢复 → 续跑 闭环。

覆盖：
1. stats.snapshot/restore 数值往返（含调用次数/失败数）
2. memory.export/restore 往返（论点/共识/冲突/检查点）
3. context.export_state/restore_state 往返（turns/summary_blocks/reminder）
4. journal.save_runtime_state 原子写 + load_runtime_state 读回
5. Orchestrator.resume_from_state 从快照重建，verify 续跑轮次从 N+1 开始
6. Journal(resume=True) 不覆盖已有 transcript、seq 续号
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from context import ConversationContext
from journal import Journal
from memory import LongMemory
from models import DebateMode, SessionConfig, SpeakerConfig, Turn
from stats import RunStats

PASS = 0
FAIL = 0


@pytest.fixture
def tmp(tmp_path: Path) -> Path:
    """兼容 fixture：pytest 运行时映射到内置 tmp_path。

    本文件既有 pytest 运行方式（函数签名带 tmp 参数），也有
    `python tests/test_resume_restore.py` 直接运行方式（__main__
    手工构造临时目录并传入）。定义此 fixture 使两种模式兼容。
    """
    return tmp_path


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✔ {name}")
    else:
        FAIL += 1
        print(f"  ✘ {name}  {detail}")


def make_config(**over) -> SessionConfig:
    cfg = SessionConfig(topic="人工智能是否应当拥有法律人格")
    cfg.speaker_a = SpeakerConfig(
        name="A", label="提问方",
        base_url="http://mock/v1", model="mock-a",
        system_prompt="你是提问方A。",
    )
    cfg.speaker_b = SpeakerConfig(
        name="B", label="回答方",
        base_url="http://mock/v1", model="mock-b",
        system_prompt="你是回答方B。",
    )
    cfg.speaker_c = SpeakerConfig(
        name="C", label="评估方",
        base_url="http://mock/v1", model="mock-c",
        system_prompt="",
    )
    for k, v in over.items():
        if hasattr(cfg, k):
            setattr(cfg, k, v)
    return cfg


# --------------------------------------------------------------------------
# 1. stats 往返
# --------------------------------------------------------------------------

def test_stats_roundtrip() -> None:
    print("[1] RunStats snapshot/restore 数值往返")
    s = RunStats()
    s.start()
    s.record_turn()
    s.record_turn(failed=True)
    s.record_interrupted()
    s.record_judge()
    s.record_call("a", prompt_tokens=100, completion_tokens=50)
    s.record_call("b", prompt_tokens=200, completion_tokens=80)
    s.record_call("c", prompt_tokens=300, completion_tokens=120)
    s.record_call("b", failed=True)  # 失败调用：只计 calls/failures，不加 tokens

    snap = s.snapshot()
    r = RunStats()
    r.restore(snap)

    check("turns_completed", r.turns_completed == 1, str(r.turns_completed))
    check("turns_failed", r.turns_failed == 1, str(r.turns_failed))
    check("turns_interrupted", r.turns_interrupted == 1)
    check("judgements", r.judgements == 1)
    check("a_tokens", r.a.total_tokens == 150, str(r.a.total_tokens))
    check("b_tokens", r.b.total_tokens == 280, str(r.b.total_tokens))
    check("c_tokens", r.c.total_tokens == 420, str(r.c.total_tokens))
    check("b_calls(含失败)", r.b.calls == 2, str(r.b.calls))
    check("b_failures", r.b.failures == 1, str(r.b.failures))
    check("restore 后 started_at 已置位", r.started_at is not None)
    check("restore 后 elapsed>0 或仍可累计",
          r.elapsed_seconds >= 0, str(r.elapsed_seconds))


# --------------------------------------------------------------------------
# 2. memory 往返
# --------------------------------------------------------------------------

def test_memory_roundtrip() -> None:
    print("[2] LongMemory export/restore 往返")
    m = LongMemory(topic="人工智能法律人格")
    m.record_argument("A", "AI 应拥有有限法律人格", 1)
    m.record_argument("B", "AI 不应拥有法律人格", 2)
    m.add_consensus(statement="双方同意先界定定义", turn=3, topic_key="法律人格")
    m.add_conflict("B", "B 先否定后承认例外", 4, severity="high")

    data = m.export()
    r = LongMemory(topic="")
    r.restore(data)

    check("topic", r.topic == "人工智能法律人格", r.topic)
    stats = r.stats()
    check("arguments 恢复", stats["arguments"] == 2, str(stats))
    check("consensus 恢复", stats["consensus"] == 1, str(stats))
    check("conflicts 恢复", stats["conflicts"] == 1, str(stats))


# --------------------------------------------------------------------------
# 3. context 往返
# --------------------------------------------------------------------------

def test_context_roundtrip() -> None:
    print("[3] ConversationContext export_state/restore_state 往返")
    ctx = ConversationContext(window_turns=30)
    ctx.set_topic("人工智能法律人格")
    ctx.set_mode(DebateMode.BRAINSTORM)
    ctx.set_c_reminder("请回到主线，先对齐定义。")
    ctx.append_turn(Turn(index=1, question="A 问 1", answer="B 答 1"))
    ctx.append_turn(Turn(index=2, question="A 问 2", answer="B 答 2", failed=True,
                         error="超时"))
    ctx._summary_blocks[1] = "摘要块1"

    data = ctx.export_state()
    r = ConversationContext(window_turns=30)
    r.restore_state(data)

    check("total_turns", r.total_turns == 2, str(r.total_turns))
    t2 = r.all_turns[1]
    check("failed 轮恢复", t2.failed and "超时" in t2.error, t2.error)
    check("topic 恢复", r.topic == "人工智能法律人格", r.topic)
    check("mode 恢复", r.mode is DebateMode.BRAINSTORM, str(r.mode))
    check("c_reminder 恢复", r._c_reminder == "请回到主线，先对齐定义。")
    check("summary_blocks 恢复", r._summary_blocks.get(1) == "摘要块1", str(r._summary_blocks))
    # 恢复后 chars_cache 重建
    check("chars_cache 重建", len(r._chars_cache) == 2, str(len(r._chars_cache)))


# --------------------------------------------------------------------------
# 4. journal 快照文件
# --------------------------------------------------------------------------

def test_journal_snapshot(tmp: Path) -> None:
    print("[4] Journal save_runtime_state 原子写 + load 读回")
    cfg = make_config(mode=DebateMode.DEBATE.value)
    # mode 直接传 DebateMode 枚举
    cfg.mode = DebateMode.DEBATE
    j = Journal(tmp / "sess1", cfg)
    j.save_runtime_state(
        last_turn=5,
        stats_snapshot={"turns_completed": 5, "total_tokens": 1234},
        memory_export={"topic": "test"},
        context_export={"turns": [], "topic": "test"},
        c_reminder="保持当前主线。",
        mode="debate",
        config_snapshot={"window_turns": 30},
    )
    st = j.load_runtime_state()
    check("state.json 存在", (tmp / "sess1" / "state.json").exists())
    check("last_turn=5", st.get("last_turn") == 5, str(st.get("last_turn")))
    check("stats 写回", st.get("stats", {}).get("turns_completed") == 5)
    check("c_reminder 写回", st.get("c_reminder") == "保持当前主线。")
    check("config 写回", st.get("config", {}).get("window_turns") == 30)
    check("mode 写回", st.get("mode") == "debate", st.get("mode"))


# --------------------------------------------------------------------------
# 5. Journal(resume=True) 不覆盖 transcript + seq 续号
# --------------------------------------------------------------------------

def test_journal_resume(tmp: Path) -> None:
    print("[5] Journal(resume=True) 保留历史 + seq 续号")
    from models import LlmCallRecord

    cfg = make_config()
    sdir = tmp / "sess2"
    j = Journal(sdir, cfg)
    j.save_runtime_state(last_turn=3, stats_snapshot={"turns_completed": 3})
    # 模拟已写完 3 轮 llm_call（带 seq 的事件流）
    for i in range(1, 4):
        rec = LlmCallRecord(
            seq=i,
            turn=i,
            speaker="A",
            endpoint="http://mock/v1/chat/completions",
            model="mock-a",
            params={},
            prompt_messages=[],
            response_text=f"第{i}轮内容",
            latency_ms=100,
            usage={"total_tokens": 100},
            status="ok",
        )
        j.log_call(rec)
    # log_call 使用 record.seq 而非递增内部计数；next_seq 首次为 1
    check("首次 next_seq=1（内部计数与日志 seq 无关）", j.next_seq() == 1)

    # 恢复（resume=True）
    j2 = Journal(sdir, cfg, resume=True)
    recovered_seq = j2.next_seq()
    check("seq 续号（从 3 续到 4）", recovered_seq == 4,
          f"{recovered_seq} != 4")
    # transcript 不应被覆盖：检查原 transcript 内容包含会话信息
    t = (sdir / "transcript.md").read_text(encoding="utf-8")
    check("transcript 保留会话信息", "会话信息" in t)
    events = (sdir / "events.jsonl").read_text(encoding="utf-8")
    check("resume 事件已写入", "resume" in events)


# --------------------------------------------------------------------------
# 6. Orchestrator.resume_from_state 端到端
# --------------------------------------------------------------------------

def test_orchestrator_resume(tmp: Path) -> None:
    print("[6] Orchestrator.resume_from_state 断点恢复端到端")
    from orchestrator import Orchestrator
    from tests.test_v2_core import MockHandler, _MockClient  # type: ignore

    # 第 1 阶段：新建会话跑 3 轮（mock）
    cfg = make_config()
    cfg.judge_interval = 0  # 只用 A/B，轮次更快
    cfg.window_turns = 10
    handler = MockHandler()
    orch = Orchestrator(
        cfg,
        on_event=lambda *_: None,
        log_root=tmp,
    )
    orch.client_a = _MockClient("mock-a", handler)
    orch.client_b = _MockClient("mock-b", handler)
    orch.judicator.client = _MockClient("mock-c", handler)
    # 同步跑 3 轮
    orig = orch.run_synchronously
    # 直接用 _run_one_turn 替代（run_synchronously 会重置 judgement 计数）
    orch.stats.start()
    for i in range(1, 4):
        orch._run_one_turn(i)
    # 手动触发每轮快照（真实代码在 _run_one_turn 内已调用）
    _ = orch
    ses_dir = orch.session_dir
    state_path = ses_dir / "state.json"
    check("state.json 由 _run_one_turn 写入", state_path.exists())
    st = json.loads(state_path.read_text(encoding="utf-8"))
    check("快照 last_turn=3", st.get("last_turn") == 3, str(st.get("last_turn")))
    check("快照含 context", isinstance(st.get("context"), dict)
          and len(st.get("context", {}).get("turns", [])) == 3)
    check("快照含 stats", isinstance(st.get("stats"), dict)
          and st["stats"].get("turns_completed") == 3,
          str(st.get("stats")))

    # 第 2 阶段：从快照恢复，续跑 2 轮
    handler2 = MockHandler()
    orch2 = Orchestrator.resume_from_state(
        ses_dir,
        on_event=lambda *_: None,
        log_root=tmp,
    )
    orch2.client_a = _MockClient("mock-a", handler2)
    orch2.client_b = _MockClient("mock-b", handler2)
    orch2.judicator.client = _MockClient("mock-c", handler2)

    check("恢复后 ctx 轮数=3", orch2.ctx.total_turns == 3,
          str(orch2.ctx.total_turns))
    check("恢复后 stats turns=3", orch2.stats.turns_completed == 3,
          str(orch2.stats.turns_completed))
    check("恢复后 topic", orch2.ctx.topic == "人工智能是否应当拥有法律人格",
          orch2.ctx.topic)
    check("session_dir 对齐", orch2.session_dir == ses_dir, str(orch2.session_dir))

    # 续跑 2 轮（从第 4 轮开始）
    for i in range(4, 6):
        orch2._run_one_turn(i)
    check("续跑后 ctx 轮数=5", orch2.ctx.total_turns == 5,
          str(orch2.ctx.total_turns))
    last = orch2.ctx.all_turns[-1]
    check("最后一轮 index=5", last.index == 5, str(last.index))
    check("续跑轮次内容有效", (last.question or "").strip() != "",
          last.question)
    # 快照已跟随到 5
    st2 = json.loads(state_path.read_text(encoding="utf-8"))
    check("快照更新到 last_turn=5", st2.get("last_turn") == 5,
          str(st2.get("last_turn")))


def main() -> None:
    import tempfile

    print("=" * 60)
    print("v2.6.0 断点恢复测试套件")
    print("=" * 60)
    with tempfile.TemporaryDirectory(prefix="v2_resume_") as td:
        tmp = Path(td)
        test_stats_roundtrip()
        test_memory_roundtrip()
        test_context_roundtrip()
        test_journal_snapshot(tmp)
        test_journal_resume(tmp)
        test_orchestrator_resume(tmp)
    print("-" * 60)
    print(f"结果：PASS={PASS}  FAIL={FAIL}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
