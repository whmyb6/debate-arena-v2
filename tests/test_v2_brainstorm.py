"""头脑风暴模式（v2.1 新增）离线测试（Mock 上游，不消耗真实算力）。

覆盖：
1. models：DebateMode / SpeakerRole 角色映射 / SessionConfig.mode 序列化；
2. judicator：头脑风暴引导者系统提示词、kickoff 开场出题 JSON 解析、降级；
3. context：头脑风暴指令措辞（发散方/挑战方）、引导者C提醒标签、纠偏回锚；
4. orchestrator：brainstorm 模式端到端（mock）—— 开场 C 出题 + A/B 发散挑战
   + 按 judge_interval 阶段引导 + transcript/事件留痕含"引导者"。
"""

from __future__ import annotations

import io
import json
import sys
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from judicator import Judicator, build_judge_prompt, build_kickoff_prompt  # noqa: E402
from memory import LongMemory  # noqa: E402
from models import (  # noqa: E402
    DebateMode,
    JudgeRecord,
    SessionConfig,
    Speaker,
    SpeakerConfig,
    SpeakerRole,
    Turn,
)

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


def make_brainstorm_config(**over) -> SessionConfig:
    cfg = SessionConfig(
        topic="如何让AI像哲学家一样提出问题，而不是仅仅限于解决问题",
        mode=DebateMode.BRAINSTORM,
    )
    cfg.speaker_a = SpeakerConfig(
        name="A", label="发散方",
        base_url="http://mock/v1", model="mock-a",
        system_prompt="你是发散方A。",
    )
    cfg.speaker_b = SpeakerConfig(
        name="B", label="挑战方",
        base_url="http://mock/v1", model="mock-b",
        system_prompt="你是挑战方B。",
    )
    cfg.speaker_c = SpeakerConfig(
        name="C", label="引导者",
        base_url="http://mock/v1", model="mock-c",
        system_prompt="",
    )
    for k, v in over.items():
        if hasattr(cfg, k):
            setattr(cfg, k, v)
    return cfg


# --------------------------------------------------------------------------
# Mock 上游（头脑风暴剧本）
# --------------------------------------------------------------------------

class BrainstormMockHandler(urllib.request.BaseHandler):
    """按模型名返回剧本；kickoff（model=mock-c 且无最近对话）返回出题 JSON。"""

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

        if model == "mock-a":
            n = sum(1 for c in self.calls if c["model"] == "mock-a")
            content = f"A第{n}个想法：用苏格拉底式诘问让AI追问定义的前提。"
        elif model == "mock-b":
            n = sum(1 for c in self.calls if c["model"] == "mock-b")
            content = f"B第{n}次挑战：诘问可能产生无限回溯，需限定提问的效用边界。"
        elif model == "mock-c":
            # kickoff：user 提示词含"第一轮/开场任务"；judge：含"评估以下头脑风暴"
            user_text = " ".join(m.get("content", "") for m in messages if m.get("role") == "user")
            if "开场任务" in user_text or "第一轮" in user_text:
                content = self._kickoff_response()
            else:
                content = self._judge_response()
        else:
            content = "这是一句围绕主题的回应。"
        raw = {
            "choices": [{
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 100 + len(messages),
                "completion_tokens": 50,
                "total_tokens": 150 + len(messages),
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

    def _kickoff_response(self) -> str:
        payload = {
            "verdict": "on_topic",
            "reasons": [
                "子问题1：什么是'真正的好问题'，如何定义？",
                "子问题2：AI现在为何只会解题不会提问？",
                "子问题3：哲学家提问的方法能否形式化为AI可执行的策略？",
            ],
            "logic_conflicts": [],
            "chain_assessment": "开局路线：先定义好问题的标准，再诊断AI提问缺陷，最后探索实现路径。",
            "reminder": "请A先围绕'什么是好问题'发散3个想法，B从可操作性角度挑战。",
            "new_arguments": [],
            "new_consensus": [],
            "topic_keys": ["好问题标准", "提问策略", "哲学方法"],
        }
        return "开场出题：\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"

    def _judge_response(self) -> str:
        if self.judge_mode == "drifting":
            payload = {
                "verdict": "drifting",
                "reasons": ["最近讨论陷入实现细节，偏离'像哲学家一样提问'的主题"],
                "logic_conflicts": [{"speaker": "A", "desc": "A先说要规避工程细节，后又深入实现", "severity": "medium"}],
                "chain_assessment": "产出进入重复区，需要新角度。",
                "reminder": "请回到'哲学提问方法'主线，尝试从认识论角度给出新切入。",
                "new_arguments": [{"speaker": "B", "claim": "提问能力=问题空间搜索+价值排序", "topic_key": "提问策略"}],
                "new_consensus": [],
                "topic_keys": ["认识论", "问题空间"],
            }
        else:
            payload = {
                "verdict": "on_topic",
                "reasons": [],
                "logic_conflicts": [],
                "chain_assessment": "围绕主题推进，产出有新意。",
                "reminder": "继续保持，下一步可尝试从反例角度挑战已提出的方案。",
                "new_arguments": [{"speaker": "A", "claim": "让AI先学习'提问的质量准则'", "topic_key": "提问策略"}],
                "new_consensus": [],
                "topic_keys": ["提问质量"],
            }
        return "引导：\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"


class _MockClient:
    """替换 LlmClient 的假客户端。"""

    def __init__(self, model: str, handler: BrainstormMockHandler) -> None:
        self.model = model
        self._handler = handler
        self.config = SpeakerConfig(model=model, base_url="http://mock/v1")

    def describe(self) -> str:
        return f"{self.model} @ mock"

    def chat(self, messages, *, timeout=None, cancel_event=None):
        from llm_client import LlmResult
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
            return LlmResult(ok=False, error=str(exc))
        content = raw["choices"][0]["message"]["content"]
        return LlmResult(
            ok=True, text=content, raw=raw, latency_ms=10,
            usage=raw.get("usage", {}),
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
                on_delta(result.text)
            return result
        return self.chat(messages, cancel_event=cancel_event)

    def test_connection(self, timeout=20.0):
        return self.chat([__import__("models").ChatMessage(role="user", content="OK")])


# --------------------------------------------------------------------------
# 1. models
# --------------------------------------------------------------------------

def test_models() -> None:
    print("[1] models 模式枚举与角色映射")
    cfg = make_brainstorm_config()
    check("mode 默认 brainstorm", cfg.mode is DebateMode.BRAINSTORM)
    check("SpeakerRole A 发散方", SpeakerRole.label(Speaker.A, cfg.mode) == "发散方")
    check("SpeakerRole B 挑战方", SpeakerRole.label(Speaker.B, cfg.mode) == "挑战方")
    check("SpeakerRole C 引导者", SpeakerRole.label(Speaker.C, cfg.mode) == "引导者")
    check("debate 角色不受影响", SpeakerRole.label(Speaker.A, DebateMode.DEBATE) == "提问方")
    d = cfg.to_dict(mask=True)
    check("to_dict 含 mode", d.get("mode") == "brainstorm")
    cfg2 = SessionConfig.from_dict(d)
    check("from_dict 还原 mode", cfg2.mode is DebateMode.BRAINSTORM)


# --------------------------------------------------------------------------
# 2. judicator
# --------------------------------------------------------------------------

def test_judicator() -> None:
    print("[2] judicator 头脑风暴引导者")
    cfg = make_brainstorm_config()
    mem = LongMemory(topic=cfg.topic)
    jud = Judicator(cfg, mem)

    prompt = build_judge_prompt(cfg.speaker_c, cfg.topic, DebateMode.BRAINSTORM)
    check("系统提示词含引导者", "引导者" in prompt)
    check("系统提示词含纠偏/总结", "纠偏" in prompt and "阶段总结" in prompt)
    kickoff_user = build_kickoff_prompt(cfg.speaker_c, cfg.topic)
    check("kickoff 含子问题/路线图", "子问题" in kickoff_user and "路线图" in kickoff_user)

    # kickoff JSON 解析
    handler = BrainstormMockHandler()
    jud.client = _MockClient("mock-c", handler)
    record_list = []
    rec = jud.kickoff(turn_index=0, on_record=lambda r, m, res: record_list.append((r, m, res)))
    check("kickoff 状态 ok", rec.status == "ok")
    check("kickoff 生成子问题", len(rec.reasons) == 3)
    check("kickoff 生成开场引导", "请A先围绕" in rec.reminder)
    check("kickoff 产生调用留痕", len(record_list) == 1 and len(record_list[0][1]) == 2)
    check("kickoff 注册子议题关键词", len(mem.topic_keys) >= 3)

    # kickoff 降级（调用失败）
    jud2 = Judicator(cfg, LongMemory(topic=cfg.topic))
    jud2.client = _FaultClient()
    rec2 = jud2.kickoff(turn_index=0)
    check("kickoff 失败降级不崩溃", rec2.status == "error")
    check("kickoff 降级给出开场引导", "开场任务" in rec2.reminder)


class _FaultClient:
    config = SpeakerConfig()

    def chat(self, messages, **kwargs):
        from llm_client import LlmResult
        return LlmResult(ok=False, error="HTTP 500")

    def chat_with_retry(self, messages, **kwargs):
        return self.chat(messages)

    def test_connection(self, **kwargs):
        return self.chat([])


# --------------------------------------------------------------------------
# 3. context
# --------------------------------------------------------------------------

def test_context() -> None:
    print("[3] context 头脑风暴措辞")
    from context import ConversationContext

    ctx = ConversationContext()
    ctx.set_mode(DebateMode.BRAINSTORM)
    ctx.set_topic("如何让AI像哲学家一样提问")

    i_a = ctx.default_instruction(Speaker.A)
    check("A首轮是发散方", "发散方" in i_a and "开场任务" in i_a)
    i_b = ctx.default_instruction(Speaker.B)
    check("B是挑战方", "挑战方" in i_b)

    ctx.set_c_reminder("请从认识论角度切入")
    msgs = ctx.build_messages(Speaker.A, "你是发散方。", turn_index=1)
    sys_text = "".join(m.content for m in msgs if m.role == "system")
    check("system 含头脑风暴主题标签", "头脑风暴主题" in sys_text)
    check("user 含引导者C提醒", any(
        m.role == "user" and "引导者C提醒" in m.content and "认识论" in m.content
        for m in msgs
    ))
    anch = ctx._with_anchor("请继续")
    check("回锚为引导纠偏（重复/原地打转）", "引导纠偏" in anch and "原地打转" in anch)

    # 辩论模式不受影响
    ctx2 = ConversationContext()
    check("debate A 指令保持提问方", "提问方" in ctx2.default_instruction(Speaker.A))
    ctx2.set_c_reminder("提醒")
    msgs2 = ctx2.build_messages(Speaker.A, "你是提问方。", turn_index=1)
    check("debate 仍用评估方C提醒", any(
        m.role == "user" and "评估方C提醒" in m.content for m in msgs2
    ))


# --------------------------------------------------------------------------
# 4. orchestrator（头脑风暴端到端 mock）
# --------------------------------------------------------------------------

def test_orchestrator() -> None:
    print("[4] orchestrator 头脑风暴 A→B→C（mock）")
    from orchestrator import Orchestrator

    cfg = make_brainstorm_config(judge_interval=3, window_turns=40, max_retries=1)
    handler = BrainstormMockHandler()
    events: list[tuple[str, dict]] = []

    def on_event(t: str, p: dict) -> None:
        events.append((t, p))

    with patch("urllib.request.urlopen", handler.default_open):
        orch = Orchestrator(
            cfg, on_event=on_event, log_root=ROOT / "_test_logs_brainstorm",
        )
        orch.client_a = _MockClient("mock-a", handler)
        orch.client_b = _MockClient("mock-b", handler)
        orch.judicator.client = _MockClient("mock-c", handler)
        handler.set_judge_mode("on_topic")

        orch.run_synchronously(max_turns=6)

    check("is_brainstorm=True", orch.is_brainstorm is True)
    check("共运行6轮无失败", orch.stats.turns_completed == 6 and orch.stats.turns_failed == 0)
    check("C 引导至少2次（kickoff+第3轮+第6轮",
          orch.stats.judgements >= 2)

    # 事件流
    kinds = [t for t, _ in events]
    check("有 judge 事件", "judge" in kinds)
    first_judge = next(p for t, p in events if t == "judge")
    # 开场 kickoff 的 reminder 注入（含发动发散引导）
    check("开场 judge 含子问题", len(first_judge.get("reasons", [])) == 3)
    check("开场 judge 含引导语", "发散" in (first_judge.get("reminder") or "")
          or "先围绕" in (first_judge.get("reminder") or ""))

    # 记忆
    mstat = orch.memory.stats()
    check("记忆含论点", mstat["arguments"] >= 1)
    check("子议题关键词已注册", any("提问" in k for k in orch.memory.topic_keys))

    # 日志留痕（引导者小节 + 角色名）
    transcripts = orch.journal.transcript_path.read_text(encoding="utf-8")
    check("transcript 含引导者C阶段引导", "引导者 C 阶段引导" in transcripts)
    check("transcript 含发散方A称呼", "发散方 A" in transcripts)
    check("transcript 含挑战方B称呼", "挑战方 B" in transcripts)
    check("transcript 含引导双方措辞", "引导双方" in transcripts)
    evs = orch.journal.events()
    start_ev = next((e for e in evs if e.get("type") == "session_start"), {})
    check("session_start 记录 mode=brainstorm", start_ev.get("mode") == "brainstorm")

    # 下一轮收到引导者C提醒
    orch.ctx.set_c_reminder(orch.memory.last_reminder)
    msgs = orch.ctx.build_messages(Speaker.A, "你是发散方。", turn_index=7)
    check("下一轮A收到引导者C提醒", any(
        m.role == "user" and "引导者C提醒" in m.content for m in msgs
    ))


def main() -> None:
    global PASS, FAIL
    test_models()
    test_judicator()
    test_context()
    test_orchestrator()
    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
