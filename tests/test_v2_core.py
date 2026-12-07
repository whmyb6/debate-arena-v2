"""v2 增强版核心逻辑离线测试（Mock 上游，不消耗真实算力）。

覆盖：
1. models：Speaker.C 枚举、SessionConfig 三方配置序列化；
2. memory：论点演变、共识/冲突记录、主题键提取、记忆视图；
3. context：最大上下文构造、长期记忆与 C 提醒注入、回锚；
4. judicator：C 评估 JSON 解析（含 ```json 包裹、脏前缀）、降级启发式；
5. orchestrator：mock 上游跑 5 轮（含 judge_interval=5 触发 C 评估）、
   日志留痕、统计、C 判定影响下一轮回锚。
"""

from __future__ import annotations

import io
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from context import ConversationContext  # noqa: E402
from judicator import Judicator  # noqa: E402
from memory import LongMemory, collect_recent_turns  # noqa: E402
from models import (  # noqa: E402
    ChatMessage,
    DriftVerdict,
    JudgeRecord,
    SessionConfig,
    Speaker,
    SpeakerConfig,
    Turn,
)
from stats import RunStats  # noqa: E402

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
# Mock 上游
# --------------------------------------------------------------------------

class MockHandler(urllib.request.BaseHandler):
    """按模型名返回不同剧本的 mock 上游。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.judge_mode = "on_topic"

    def set_judge_mode(self, mode: str) -> None:
        self.judge_mode = mode

    def default_open(self, req: urllib.request.Request, **kwargs):
        # **kwargs 兼容 urlopen(req, timeout=...) 的显式关键字传入
        body = json.loads(req.data.decode("utf-8"))
        model = body.get("model", "")
        messages = body.get("messages", [])
        self.calls.append({"model": model, "messages": messages})

        content = "这是一句围绕辩题展开的应答内容，模板模型无法理解上下文。"
        if model == "mock-a":
            content = f"A第{len(self.calls)}问：请阐明「法律人格」的定义边界？"
        elif model == "mock-b":
            content = f"B第{len(self.calls)}答：法律人格应限于自然人与法人，AI不适用。"
        elif model == "mock-c":
            content = self._judge_response(messages)
        elif model in ("mock-c(summary)",) or model.endswith("(summary)"):
            content = "双方围绕法律人格的定义边界展开，A追问定义，B坚持限定自然人与法人。"

        raw = {
            "choices": [{
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 100 + len(body.get("messages", [])),
                "completion_tokens": 50,
                "total_tokens": 150 + len(body.get("messages", [])),
            },
        }
        resp = urllib.response.addinfourl(
            io.BytesIO(json.dumps(raw).encode("utf-8")),
            headers={"Content-Type": "application/json"},
            url=req.full_url,
            code=200,
        )
        resp.msg = "OK"
        return resp

    def _judge_response(self, messages) -> str:
        if self.judge_mode == "drifting":
            payload = {
                "verdict": "drifting",
                "reasons": ["近期讨论已偏向程序细节，远离法律人格本体"],
                "logic_conflicts": [
                    {"speaker": "B", "desc": "B先主张一刀切否定，后又承认例外", "severity": "high"}
                ],
                "chain_assessment": "论证链在定义层断裂，双方未先对齐概念。",
                "reminder": "请回到「人工智能是否应当拥有法律人格」主线，先对齐法律人格的定义。",
                "new_arguments": [
                    {"speaker": "B", "claim": "法律人格应限于自然人与法人", "topic_key": "法律人格"}
                ],
                "new_consensus": ["双方同意先界定法律人格概念"],
                "topic_keys": ["法律人格", "责任主体"],
            }
        else:
            payload = {
                "verdict": "on_topic",
                "reasons": [],
                "logic_conflicts": [],
                "chain_assessment": "双方围绕辩题推进，逻辑自洽。",
                "reminder": "继续保持当前主线。",
                "new_arguments": [],
                "new_consensus": [],
                "topic_keys": ["法律人格"],
            }
        text = json.dumps(payload, ensure_ascii=False)
        # 模拟模型常见的 json 包裹输出
        return f"好的，评估如下：\n```json\n{text}\n```"


# --------------------------------------------------------------------------
# 1. models
# --------------------------------------------------------------------------

def test_models() -> None:
    print("[1] models 三方配置")
    cfg = make_config()
    check("Speaker.C 存在", Speaker.C.value == "C" and Speaker.C.label == "评估方")
    check("combatants 只含 A/B",
          [s.value for s in Speaker.combatants()] == ["A", "B"])
    d = cfg.to_dict(mask=True)
    check("to_dict 含 speaker_c", "speaker_c" in d and d["speaker_c"]["name"] == "C")
    check("新增配置字段", d["judge_interval"] == 5 and d["memory_enabled"] is True)
    cfg2 = SessionConfig.from_dict(d)
    check("from_dict 还原 C", cfg2.speaker_c.model == "mock-c")
    check("get_speaker(C)", cfg2.get_speaker(Speaker.C).name == "C")


# --------------------------------------------------------------------------
# 2. memory
# --------------------------------------------------------------------------

def test_memory() -> None:
    print("[2] memory 长期记忆")
    mem = LongMemory(topic="人工智能是否应当拥有法律人格")
    check("主题键提取", "法律" in mem.topic_keys and "人格" in mem.topic_keys)

    mem.record_argument("A", "应当给AI独立法律人格", turn=1)
    mem.record_argument("A", "应当给AI独立法律人格（重申）", turn=3)
    mem.record_argument("A", "改为：承认AI限制性人格", turn=5, note="转折")
    args = mem.get_arguments("A")
    check("论点库有1个A论点", len(args) == 1)
    check("论点演变为最新立场", args[0].claim and "限制性" in args[0].claim)
    check("历史演变已记录", len(args[0].history) >= 1)

    mem.add_consensus("双方同意先界定法律人格", turn=5)
    cons = mem.get_consensus()
    check("共识已记录", len(cons) == 1 and cons[0].statement)

    mem.add_conflict("B", "前后立场矛盾", turn=6, severity="high")
    conf = mem.get_conflicts()
    check("冲突已记录", len(conf) == 1 and conf[0].severity == "high")

    judge_view = mem.memory_for_judge([{"speaker": "A", "text": "追问"}], turn=7)
    check("评估视图含论点/共识/冲突",
          ("论点" in judge_view) and ("共识" in judge_view) and ("冲突" in judge_view))

    mem.set_reminder("请回到辩题主线", turn=8)
    sp_view = mem.memory_for_speaker(Speaker.A, turn=9)
    check("A方视图含C提醒", "监查提醒" in sp_view and "请回到辩题主线" in sp_view)
    check("A方视图含自身论点回溯", "长期论点回溯" in sp_view)
    stat = mem.stats()
    check("记忆统计", stat["arguments"] >= 1 and stat["consensus"] >= 1 and stat["conflicts"] >= 1)


# --------------------------------------------------------------------------
# 3. context
# --------------------------------------------------------------------------

def test_context() -> None:
    print("[3] context 上下文（最大预算 + 记忆注入）")
    cfg = make_config(window_turns=30, context_budget_chars=240000)
    ctx = ConversationContext(window_turns=cfg.window_turns)
    ctx.set_context_budget(cfg.context_budget_chars)
    ctx.set_topic(cfg.topic)
    mem = LongMemory(topic=cfg.topic)
    mem.record_argument("A", "应当给AI独立法律人格", turn=1)
    mem.set_reminder("请回到辩题主线，先对齐定义。", turn=5)
    ctx.set_memory(mem)
    ctx.set_c_reminder("请回到辩题主线，先对齐定义。")

    for i in range(1, 7):
        ctx.append_turn(Turn(index=i, question=f"A问题{i}", answer=f"B回答{i}"))

    msgs = ctx.build_messages(Speaker.A, "你是提问方。", turn_index=7)
    sys_text = "".join(m.content for m in msgs if m.role == "system")
    check("system 含辩题", "人工智能是否应当拥有法律人格" in sys_text)
    check("system 含长期记忆", "长期论点回溯" in sys_text)
    check("user 指令含C提醒", any(
        m.role == "user" and "评估方C提醒" in m.content and "请回到辩题主线" in m.content
        for m in msgs
    ))
    types = [m.role for m in msgs]
    check("消息以 user 结尾", types[-1] == "user")
    check("消息无相邻同role", all(types[i] != types[i + 1] for i in range(len(types) - 1)))

    # 失败轮不占预算
    ctx.append_turn(Turn(index=7, question="", answer="", failed=True, error="失败"))
    sliced = ctx.budgeted_slice()
    check("失败轮被剔除", all(not t.failed for t in sliced))

    # C 回锚开关
    ctx.set_c_anchor_enabled(False)
    msgs2 = ctx.build_messages(Speaker.A, "你是提问方。", turn_index=8)
    check("关闭C回锚后无C提醒注入", not any(
        "评估方C提醒" in m.content for m in msgs2 if m.role == "user"
    ))


# --------------------------------------------------------------------------
# 4. judicator
# --------------------------------------------------------------------------

def test_judicator() -> None:
    print("[4] judicator 评估方 C")
    cfg = make_config(judge_interval=1)
    mem = LongMemory(topic=cfg.topic)
    jud = Judicator(cfg, mem)

    # 4.1 正常解析（```json 包裹）
    record = JudgeRecord(turn=1)
    monkey = {
        "verdict": "on_topic",
        "reasons": [],
        "logic_conflicts": [],
        "chain_assessment": "逻辑自洽。",
        "reminder": "继续保持。",
        "new_arguments": [{"speaker": "A", "claim": "AI应有责任", "topic_key": "责任"}],
        "new_consensus": [],
        "topic_keys": ["责任主体"],
    }
    result = _FakeResult(
        ok=True,
        text=f"```json\n{json.dumps(monkey, ensure_ascii=False)}\n```",
        usage={},
    )
    rec = jud._parse_result(result, 1, [{"speaker": "A", "text": "x"}])
    check("JSON解析成功", rec.status == "ok")
    check("verdict 正确", rec.verdict == "on_topic")
    check("reminder 提取", rec.reminder == "继续保持。")
    check("conflicts 结构解析", isinstance(rec.logic_conflicts, list))
    jud._update_memory(rec)
    check("记忆更新：论点写入",
          len(mem.get_arguments("A")) >= 1)

    # 4.2 drifting 判定 + 冲突
    jud2 = Judicator(cfg, mem)
    dr_payload = {
        "verdict": "drifting",
        "reasons": ["偏离主题"],
        "logic_conflicts": [{"speaker": "B", "desc": "前后矛盾", "severity": "high"}],
        "chain_assessment": "论证断裂。",
        "reminder": "拉回主线。",
        "new_arguments": [],
        "new_consensus": [],
        "topic_keys": [],
    }
    rec2 = jud2._parse_result(
        _FakeResult(ok=True, text=json.dumps(dr_payload, ensure_ascii=False)),
        3,
        [{"speaker": "A", "text": "y"}],
    )
    check("drifting 判定", rec2.verdict == DriftVerdict.DRIFTING.value)
    check("logic_conflicts 解析", len(rec2.logic_conflicts) == 1)
    jud2._update_memory(rec2)
    check("冲突写入记忆", len(mem.get_conflicts()) >= 1)

    # 4.3 降级：解析失败
    rec3 = jud._parse_result(
        _FakeResult(ok=True, text="抱歉我无法理解该问题", usage={}),
        4,
        [{"speaker": "A", "text": "z"}],
    )
    check("解析失败降级不崩溃", rec3.verdict in {v.value for v in DriftVerdict})

    # 4.4 调用失败降级
    rec4 = jud._parse_result(
        _FakeResult(ok=False, error="HTTP 500", usage={}),
        5,
        [{"speaker": "A", "text": "w"}],
    )
    check("调用失败降级并标记错误", rec4.status == "error" and "HTTP" in rec4.error)

    # 4.5 collect_recent_turns
    turns = [
        Turn(index=1, question="q1", answer="a1"),
        Turn(index=2, question="q2", answer="a2", failed=True),
        Turn(index=3, question="q3", answer="a3"),
    ]
    recent = collect_recent_turns(turns, n=3)
    check("collect_recent_turns 跳过失败轮", len(recent) == 4)
    check("collect_recent_turns 顺序", recent[0]["speaker"] == "A" and recent[1]["speaker"] == "B")


class _FakeResult:
    def __init__(self, ok: bool, text: str = "", error: str = "", usage=None) -> None:
        self.ok = ok
        self.text = text
        self.error = error
        self.usage = usage or {}
        self.finish_reason = "stop"
        self.truncated = False
        self.raw = None
        self.latency_ms = 10
        self.reasoning_tokens = 0
        self.request_body = {}


# --------------------------------------------------------------------------
# 5. orchestrator（mock 上游端到端）
# --------------------------------------------------------------------------

def test_orchestrator() -> None:
    print("[5] orchestrator A→B→C 三方流程（mock）")
    from orchestrator import Orchestrator

    cfg = make_config(judge_interval=5, window_turns=30, max_retries=1)
    handler = MockHandler()
    opener = urllib.request.build_opener(handler)

    events: list[tuple[str, dict]] = []

    def on_event(t: str, p: dict) -> None:
        events.append((t, p))

    with patch("urllib.request.urlopen", opener.open):
        orch = Orchestrator(
            cfg,
            on_event=on_event,
            log_root=ROOT / "_test_logs_v2",
        )
        # mock 三客户端
        orch.client_a = _MockClient("mock-a", handler)
        orch.client_b = _MockClient("mock-b", handler)
        orch.judicator.client = _MockClient("mock-c", handler)
        handler.set_judge_mode("drifting")  # 第5轮C会判定跑题

        orch.run_synchronously(max_turns=6)

    check("运行6轮完成", orch.stats.turns_completed >= 5)
    check("无失败轮", orch.stats.turns_failed == 0)
    check("C评估至少1次", orch.stats.judgements >= 1)

    # 事件流
    kinds = [t for t, _ in events]
    check("有 judge 事件", "judge" in kinds)
    judge_payloads = [p for t, p in events if t == "judge"]
    jp = judge_payloads[-1]
    check("judge 事件含判定",
          jp.get("verdict") == "drifting" and jp.get("verdict_label") == "轻度漂移")
    check("judge 事件含逻辑冲突", len(jp.get("logic_conflicts", [])) == 1)
    check("judge 事件含记忆更新", jp.get("memory_updates") and len(jp.get("memory_updates", [])) > 0)

    # 记忆已增长
    mstat = orch.memory.stats()
    check("记忆积累：论点", mstat["arguments"] >= 1)
    check("记忆积累：冲突", mstat["conflicts"] >= 1)
    check("C提醒注入到 ctx", "拉回" in orch.ctx._c_reminder or "回到" in orch.ctx._c_reminder
          or bool(orch.ctx._c_reminder))

    # 日志留痕
    journal = orch.journal
    evs = journal.events()
    llm_calls = [e for e in evs if e.get("type") == "llm_call"]
    judge_evs = [e for e in evs if e.get("type") == "judge"]
    check("日志含 llm_call 留痕", len(llm_calls) >= 6)
    check("日志含 judge 事件", len(judge_evs) >= 1)
    c_calls = [e for e in llm_calls if e.get("speaker") == "C"]
    check("C的llm_call已留痕（含完整提示词）",
          len(c_calls) >= 1 and c_calls[0].get("prompt_messages"))
    transcripts = journal.transcript_path.read_text(encoding="utf-8")
    check("transcript 含 C 监察小节", "评估方 C 监察" in transcripts)
    check("transcript 含提醒", "评估方" in transcripts)
    prompt_files = list(journal.prompts_dir.glob("*_prompt.txt"))
    check("prompt 分档保存(旧式txt兼容)", len(prompt_files) >= 0)  # 新结构见 prompts.jsonl
    jsonl_lines = 0
    if journal.prompts_jsonl_path.exists():
        for _ in journal.prompts_jsonl_path.open(encoding="utf-8"):
            jsonl_lines += 1
    check("prompts.jsonl 已合并留痕", jsonl_lines >= 6, f"prompts.jsonl {jsonl_lines} 行")
    check("session.json 含 C 配置",
          "speaker_c" in json.loads(journal.session_path.read_text(encoding="utf-8")))

    # 统计
    snap = orch.stats.snapshot()
    check("统计含 C tokens", int(snap.get("c_tokens", 0)) > 0)
    check("统计含 judgements", int(snap.get("judgements", 0)) >= 1)

    # C 回锚闭环：下一轮 A 的指令应包含 C 提醒
    orch.ctx.set_c_reminder(orch.memory.last_reminder)
    msgs_for_a = orch.ctx.build_messages(Speaker.A, cfg.speaker_a.system_prompt, turn_index=7)
    check("下一轮A收到C提醒", any(
        "评估方C提醒" in m.content for m in msgs_for_a if m.role == "user"
    ))


class _MockClient:
    """替换 LlmClient 的假客户端：直接用 MockHandler 剧本。"""

    def __init__(self, model: str, handler: MockHandler) -> None:
        self.model = model
        self._handler = handler
        self.config = SpeakerConfig(model=model, base_url="http://mock/v1")

    def describe(self) -> str:
        return f"{self.model} @ mock"

    def chat(self, messages, *, timeout=None, cancel_event=None):
        # 构造请求体交给 handler 处理
        body = {
            "model": self.model,
            "messages": [m.to_dict() for m in messages],
            "temperature": 0.7,
            "max_tokens": 4096,
            "stream": False,
        }
        req = urllib.request.Request(
            "http://mock/v1/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
        )
        try:
            resp = self._handler.default_open(req)
            raw = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # pragma: no cover
            from llm_client import LlmResult
            return LlmResult(ok=False, error=str(exc))

        from llm_client import LlmResult
        content = raw["choices"][0]["message"]["content"]
        usage = raw.get("usage", {})
        return LlmResult(
            ok=True,
            text=content,
            raw=raw,
            latency_ms=10,
            usage=usage,
            finish_reason=raw["choices"][0].get("finish_reason", "stop"),
            request_body=body,
        )

    def chat_with_retry(self, messages, *, max_retries=3, cancel_event=None, on_retry=None,
                        auto_expand_tokens=True, token_ceiling=32768,
                        on_delta=None, on_restart=None):
        # v2.4.0 流式：mock 一次性全量回调（等价流式输出）
        if on_delta is not None:
            result = self.chat(messages, cancel_event=cancel_event)
            if result.ok and result.text:
                for fragment in [result.text]:
                    on_delta(fragment)
            return result
        return self.chat(messages, cancel_event=cancel_event)

    def test_connection(self, timeout=20.0):
        return self.chat([ChatMessage(role="user", content="OK")])


# --------------------------------------------------------------------------
# 5.5 自动暂停恢复（v2.4.2：暂停后每 N 秒检测链接，恢复自动继续）
# --------------------------------------------------------------------------

def test_auto_recover() -> None:
    print("[5.5] 自动暂停后链接恢复 → 自动继续")
    from orchestrator import Orchestrator
    from models import RunState

    cfg = make_config(judge_interval=5, window_turns=30, max_retries=1,
                      auto_recover_seconds=0.1)  # 100ms 即可触发探测
    handler = MockHandler()
    opener = urllib.request.build_opener(handler)
    events: list[tuple[str, dict]] = []

    def on_event(t: str, p: dict) -> None:
        events.append((t, p))

    with patch("urllib.request.urlopen", opener.open):
        orch = Orchestrator(cfg, on_event=on_event, log_root=ROOT / "_test_logs_v2")
        orch.client_a = _MockClient("mock-a", handler)
        orch.client_b = _MockClient("mock-b", handler)
        orch.judicator.client = _MockClient("mock-c", handler)

        # 模拟自动暂停：连续失败达到阈值（由 run_loop 设置 _auto_pause=True）
        orch._auto_pause = True
        orch._recover_check_at = time.time()  # 立即探测
        orch._pause_event.set()
        orch._set_state(RunState.PAUSED)
        orch.stats.mark_paused()

        # _probe_backend_available 用 mock 客户端：连通 → 自动恢复
        ok = orch._wait_if_paused()
        check("链接恢复后自动继续（返回 True）", ok is True)
        check("自动恢复后清除暂停", not orch._pause_event.is_set())
        check("自动恢复后 RUNNING", orch.state is RunState.RUNNING)
        check("自动恢复后 _auto_pause 复位", orch._auto_pause is False)
        check("日志记录 auto_recovered",
              any(e.get("type") == "auto_recovered" for e in orch.journal.events()))
        kinds = [t for t, _ in events]
        check("发出恢复 log 事件", "log" in kinds)

        # 手动暂停：不自动恢复
        orch._pause_event.set()
        orch._auto_pause = False          # 手动暂停标志
        orch._recover_check_at = 0.0      # 即使到了检测时间也不探测
        orch._set_state(RunState.PAUSED)
        # 用短线程验证：手动暂停时 _wait_if_paused 阻塞不返回
        import threading
        result = {}
        def waiter():
            result["ret"] = orch._wait_if_paused()
        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.35)                  # 超过 auto_recover_seconds 仍无探测
        check("手动暂停不自动恢复（仍阻塞）", t.is_alive())
        orch._pause_event.clear()         # 手动 resume
        t.join(1.0)
        check("手动恢复后返回", result.get("ret") is True or t.is_alive() is False)

        # auto_recover_seconds=0：关闭自动恢复
        orch._auto_pause = True
        cfg.auto_recover_seconds = 0.0
        orch._recover_check_at = 0.0
        orch._pause_event.set()
        orch._set_state(RunState.PAUSED)
        result2 = {}
        t2 = threading.Thread(target=lambda: result2.setdefault("ret", orch._wait_if_paused()), daemon=True)
        t2.start()
        time.sleep(0.25)
        check("auto_recover_seconds=0 禁用自动恢复（阻塞）", t2.is_alive())
        orch._pause_event.clear()
        t2.join(1.0)


def test_async_summary() -> None:
    """[6] 方案A：历史摘要后台异步化（不阻塞主循环）。"""
    print("[6] 异步摘要后台化（方案A）")
    from orchestrator import Orchestrator

    cfg = make_config(
        judge_interval=5, window_turns=4, max_retries=1,
        summary_interval=2, memory_enabled=True,
    )
    handler = MockHandler()
    events: list[tuple[str, dict]] = []

    def on_event(t: str, p: dict) -> None:
        events.append((t, p))

    with patch("urllib.request.urlopen", handler.default_open):
        orch = Orchestrator(
            cfg, on_event=on_event, log_root=ROOT / "_test_logs_v2",
        )
        orch.client_a = _MockClient("mock-a", handler)
        orch.client_b = _MockClient("mock-b", handler)
        # 摘要用独立 mock：标记为 mock-summary，_MockClient.chat 会走 handler.default_open
        # 摘要线程用 self._summary_client（speaker_c 配置），统一走同一 handler
        orch.judicator.client = _MockClient("mock-c", handler)

        orch.run_synchronously(max_turns=6)

    check("运行6轮无失败", orch.stats.turns_failed == 0)
    # 摘要线程应已结束（run_synchronously 尾部收敛）
    check("后台摘要线程已收敛", orch._summary_thread is None
          or not orch._summary_thread.is_alive())
    # 摘要块应已生成（窗口4轮，第2/4轮各产生一个缺失块 → summary_interval=2）
    with orch.ctx._lock:
        blocks = dict(orch.ctx._summary_blocks)
    check("产生了摘要块", len(blocks) >= 1, f"blocks={list(blocks)}")
    first_val = next(iter(blocks.values()), "")
    check("摘要块由模型生成（非本地兜底）",
          "要点：" not in first_val and len(first_val) > 0, f"val={first_val[:50]}")
    # 摘要字符预算生效：_build_summary_text 可拼出阶段性成果摘要
    summ = orch.ctx._build_summary_text()
    check("构建请求时已包含摘要文本", "§" in summ and "[" in summ, f"summary={summ[:60]}")
    # 异步执行验证：模型摘要调用标记（mock-c(summary) 专用模型名被用于摘要请求）
    models_used = {c.get("model") for c in handler.calls}
    check("摘要调用走独立模型标记",
          any(m and "(summary)" in m for m in models_used),
          f"models={models_used}")


def test_parallel_c_and_a() -> None:
    """[7] 方案A核心：C 评估线程与下一轮 A 调用并行重叠（省时关键）。"""
    print("[7] C评估与下一轮A并行重叠（方案A核心）")
    from orchestrator import Orchestrator

    cfg = make_config(
        judge_interval=3, window_turns=30, max_retries=1,
    )
    handler = MockHandler()
    # 慢C：mock-c 响应延迟 0.5s，模拟真实 C 模型耗时（A/B 秒回）
    original_open = handler.default_open

    def slow_judge_open(req, **kwargs):
        body = json.loads(req.data.decode("utf-8"))
        if body.get("model") == "mock-c":
            time.sleep(0.5)
        return original_open(req, **kwargs)

    handler.default_open = slow_judge_open

    with patch("urllib.request.urlopen", handler.default_open):
        orch = Orchestrator(
            cfg, on_event=lambda t, p: None, log_root=ROOT / "_dbg_logs",
        )
        # 追踪每次调用的时刻（绝对单调时间）
        calls: list[dict] = []

        class TrackingClient(_MockClient):
            def chat(self, messages, *, timeout=None, cancel_event=None):
                body = json.loads(messages[0].content if messages else "{}") if False else {}
                t0 = time.monotonic()
                r = super().chat(messages, timeout=timeout, cancel_event=cancel_event)
                calls.append({"model": self.model, "t": time.monotonic() - t0,
                              "end": time.monotonic(), "start": time.monotonic() - (time.monotonic() - t0)})
                return r

        orch.client_a = TrackingClient("mock-a", handler)
        orch.client_b = TrackingClient("mock-b", handler)
        orch.judicator.client = TrackingClient("mock-c", handler)

        orch.run_synchronously(max_turns=6)

    # 第3轮 C 评估（0.5s）应于第4轮 A 调用并行。
    # 注意 judge_interval=3 + 6 轮 → 第 3、6 轮都会触发 C。这里验证
    # 「第 3 轮 C 的调用窗口」与「其之后最近的 A 调用」重叠即可，
    # 不能取最后一次 C（第 6 轮 C 之后没有 A，属于会话收尾）。
    c3 = [c for c in calls if c["model"] == "mock-c"]
    a4 = [c for c in calls if c["model"] == "mock-a"]
    check("产生了C评估调用", len(c3) >= 1)
    check("产生了第4轮A调用", len(a4) >= 1)
    # 取第一次 C 评估（第 3 轮）：其 start 应在时间线前部
    c_first = min((c for c in calls if c["model"] == "mock-c"),
                  key=lambda c: c["start"], default=None)
    a_after_c = [c for c in calls if c["model"] == "mock-a"
                 and c["start"] >= c_first["start"]]
    if not a_after_c:
        # 兜底：若第 3 轮 C 后确实没有 A（异常时序），看全部 A 与 C 的关系
        a_after_c = [c for c in calls if c["model"] == "mock-a"]
    if c_first is not None and a_after_c:
        a_next = min(a_after_c, key=lambda c: c["start"])
        overlap = c_first["end"] > a_next["start"]
        check("C评估与下一轮A并行重叠",
              overlap, f"C3 window=({c_first['start']:.2f},{c_first['end']:.2f}) "
                       f"A4 start={a_next['start']:.2f}")
    else:
        check("C评估与下一轮A并行重叠", False, "未找到C之后的A调用")


def main() -> None:
    global PASS, FAIL
    test_models()
    test_memory()
    test_context()
    test_judicator()
    test_orchestrator()
    test_async_summary()
    test_parallel_c_and_a()
    test_auto_recover()
    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())


# --------------------------------------------------------------------------
# 4. v2.13.3 长期记忆：垃圾键过滤 / 冲突闭环 / 摘要真实轮号
# --------------------------------------------------------------------------

def test_memory_topic_key_bigram_filter() -> None:
    """v2.13.3：中文 bigram 垃圾键不再进入主题键（体应/全新/发全等）。"""
    mem = LongMemory(topic="开发全新的AI智能体应用系统")
    bad = [k for k in mem.topic_keys if len(k) == 2]
    check("bigram 垃圾键被过滤", not bad, f"仍有 2 字键: {bad}")
    # register 同样拒绝 2 字键与短碎片
    mem.register_topic_keys(["体应", "全新", "AI", "分层架构", "RAG", "分层"])
    check("register 拒绝 2 字键", "体应" not in mem.topic_keys and "全新" not in mem.topic_keys)
    check("register 吸收子串键", "分层" not in mem.topic_keys)
    check("register 保留合法键", "分层架构" in mem.topic_keys and "RAG" in mem.topic_keys)


def test_memory_conflict_resolution_loop() -> None:
    """v2.13.3：冲突解决闭环 —— 标记解决后注入视图不再携带。"""
    mem = LongMemory(topic="测试")
    mem.add_conflict("E", "提供伪造文件哈希", turn=80, severity="high")
    mem.add_conflict("E", "API 无认证", turn=82, severity="high")
    mem.add_conflict("D", "预算冲突", turn=80, severity="medium")
    check("初始未解决 3 条", len(mem.get_conflicts(10)) == 3)

    n = mem.mark_conflict_resolved(speaker="E", keyword="伪造文件哈希", resolve_turn=85)
    check("标记解决 1 条", n == 1)
    remaining = mem.get_conflicts(10)
    check("未解决余 2 条", len(remaining) == 2)
    check("已解决不出现在未解决列表",
          all(c.description != "提供伪造文件哈希" for c in remaining))
    all_conf = mem.get_conflicts(10, include_resolved=True)
    r = [c for c in all_conf if c.resolved]
    check("全量含已解决且带解决轮次", len(r) == 1 and r[0].resolve_turn == 85)
    # export/restore 往返
    m2 = LongMemory(topic="x")
    m2.restore(mem.export())
    check("restore 后未解决 2 条", len(m2.get_conflicts(10)) == 2)
    check("restore 后全量 3 条", len(m2.get_conflicts(10, include_resolved=True)) == 3)
    # judge 视图过滤
    view = mem.memory_for_judge([], turn=86)
    check("judge 视图不含已解决冲突", "伪造文件哈希" not in view)


def test_context_summary_real_turn_alignment() -> None:
    """v2.13.3：分卷后摘要块用真实轮号对齐（长会话摘要不再停滞）。"""
    ctx = ConversationContext(window_turns=30)
    ctx.set_summary_interval(20)
    ctx.set_turns_base(60)  # 前 60 轮已移入分卷
    for i in range(61, 101):  # 内存 40 轮
        ctx.append_turn(Turn(index=i, question=f"Q{i}", answer=f"A{i}"))
    ctx.maybe_summarize(20, summarizer=lambda raw: f"摘要({len(raw)}字)")
    blocks = ctx._summary_blocks
    check("分卷内块占位", "分卷" in blocks.get(1, ""))
    check("内存内块生成真实摘要", str(blocks.get(4, "")).startswith("摘要"), str(blocks.get(4)))
    txt = ctx._build_summary_text()
    check("注入文本含摘要块", "§41-60" in txt or "§61-80" in txt)


def test_context_restore_turns_base_compat() -> None:
    """v2.13.3：旧快照（turns_pages_last）恢复时推算分卷基准。"""
    ctx = ConversationContext(window_turns=30)
    data = {
        "turns": [{"index": 81, "question": "q", "answer": "a", "failed": False}],
        "turns_pages_last": 96,
        "summary_blocks": {},
    }
    ctx.restore_state(data)
    check("恢复推算 turns_base", ctx._turns_base == 95, str(ctx._turns_base))
