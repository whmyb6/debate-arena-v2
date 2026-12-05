"""v2.9-devteam 多人开发团队模式测试。

覆盖：
1. models：DebateMode.DEVTEAM 枚举/角色映射/配置序列化往返
2. context：D（业务需求方）/E（开发工程师）指令、F 指导提醒措辞
3. judicator：架构评测师 F 的评估 JSON 解析（accept/needs_fix/needs_req）
4. judicator.kickoff_devteam：开场技术基线
5. orchestrator 单轮迭代闭环（mock）：D 提需求 → E 实现 → F 评估
"""

from __future__ import annotations

import io
import json
import sys
import urllib.request
import urllib.response
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from context import ConversationContext
from judicator import Judicator, _build_system_prompt
from memory import LongMemory
from models import DebateMode, SessionConfig, Speaker, SpeakerConfig, SpeakerRole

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


def make_devteam_config(**over) -> SessionConfig:
    cfg = SessionConfig(
        topic="企业级低代码应用开发平台",
        mode=DebateMode.DEVTEAM,
        requirements_spec="第一期：可视化表单引擎（拖拽式表单设计、字段校验、发布）。",
    )
    cfg.speaker_a = SpeakerConfig(
        name="A", label="业务需求方D",
        base_url="http://mock/v1", model="mock-d",
        system_prompt="你是业务需求方D。",
    )
    cfg.speaker_b = SpeakerConfig(
        name="B", label="开发工程师E",
        base_url="http://mock/v1", model="mock-e",
        system_prompt="你是开发工程师E。",
    )
    cfg.speaker_c = SpeakerConfig(
        name="C", label="架构评测师F",
        base_url="http://mock/v1", model="mock-f",
        system_prompt="",
    )
    for k, v in over.items():
        if hasattr(cfg, k):
            setattr(cfg, k, v)
    return cfg


# --------------------------------------------------------------------------
# Mock 上游（开发团队剧本）
# --------------------------------------------------------------------------

class DevTeamMockHandler(urllib.request.BaseHandler):
    """按模型名返回剧本：mock-d（需求方D）/ mock-e（开发E）/ mock-f（架构师F）。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.f_verdict = "needs_fix"  # 可切换：accept / needs_fix / needs_req

    def set_f_verdict(self, mode: str) -> None:
        self.f_verdict = mode

    def default_open(self, req: urllib.request.Request, **kwargs):
        body = json.loads(req.data.decode("utf-8"))
        model = body.get("model", "")
        messages = body.get("messages", [])
        self.calls.append({"model": model, "messages": messages})

        if model == "mock-d":
            n = sum(1 for c in self.calls if c["model"] == "mock-d")
            content = f"D第{n}个需求：新增表单条件渲染（字段A控制字段B显隐），验收：配置后即时生效。"
        elif model == "mock-e":
            n = sum(1 for c in self.calls if c["model"] == "mock-e")
            content = (
                f"E第{n}次实现：\n```python\ndef render_visible(form, a, b):\n"
                "    # 条件渲染：字段A的值控制字段B显隐\n"
                '    return b if form.get(a) else None\n```\n说明：无副作用，可单测。'
            )
        elif model == "mock-f":
            user_text = " ".join(m.get("content", "") for m in messages if m.get("role") == "user")
            if "第一轮" in user_text or "技术基线" in user_text or "开场" in user_text:
                content = self._kickoff_response()
            else:
                content = self._review_response()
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
                "架构基线：前后端分离，表单引擎以配置驱动渲染",
                "验收框架：每个需求须含可执行的验收标准",
                "安全底线：字段表达式白名单校验，杜绝注入",
            ],
            "logic_conflicts": [],
            "chain_assessment": "开局路线：D 先提出第一个可验收的业务需求，E 按配置驱动实现，F 从架构/安全评估。",
            "reminder": "请D先围绕'表单引擎'提出第一个可验收业务需求并写明验收标准，E 给出设计与实现。",
            "new_arguments": [],
            "new_consensus": [],
            "topic_keys": ["表单引擎", "配置驱动", "验收标准"],
        }
        return "技术基线：\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"

    def _review_response(self) -> str:
        payload = {
            "verdict": self.f_verdict,
            "reasons": [{
                "accept": "实现符合验收标准，架构一致",
                "needs_fix": "条件渲染未覆盖表达式注入场景，需加白名单校验",
                "needs_req": "需求缺少边界条件（字段A不存在时行为）",
            }.get(self.f_verdict, "待评估")],
            "logic_conflicts": [{
                "speaker": "E",
                "desc": {"accept": "", "needs_fix": "字段值直接参与比较，存在注入面",
                         "needs_req": "需求未定义字段A缺失/非法的兜底行为"}[self.f_verdict],
                "severity": "medium",
            }],
            "chain_assessment": {
                "accept": "整体实现质量良好，可进入下一迭代。",
                "needs_fix": "功能正确但安全与健壮性不足。",
                "needs_req": "需求描述不够完备，需 D 补充验收细节。",
            }.get(self.f_verdict, ""),
            "reminder": {
                "accept": "D 请提出下一迭代新需求，E 继续按架构演进。",
                "needs_fix": "E 请为字段值比较增加白名单校验；D 补充注入类验收标准。",
                "needs_req": "D 请补充边界条件与异常路径的验收标准，E 待需求明确后再实现。",
            }.get(self.f_verdict, ""),
            "new_arguments": [{
                "speaker": "D",
                "claim": {
                    "accept": "下一迭代：新增表单导入导出（JSON 格式）功能",
                    "needs_fix": "把'表达式白名单'纳入全局验收基线",
                    "needs_req": "明确字段A不存在时的降级显示策略",
                }.get(self.f_verdict, ""),
                "topic_key": "表单引擎",
            }],
            "new_consensus": ["采用配置驱动的渲染模式"],
            "topic_keys": ["条件渲染", "安全校验"],
        }
        return "评估：\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"


class _MockClient:
    """替换 LlmClient 的假客户端（供 orchestrator/judicator 替换用）。"""

    def __init__(self, model: str, handler: DevTeamMockHandler) -> None:
        self.model = model
        self._handler = handler
        self.config = SpeakerConfig(model=model, base_url="http://mock/v1")

    def describe(self) -> str:
        return f"{self.model} @ mock"

    def chat(self, messages, *, timeout=None, cancel_event=None):
        from llm_client import LlmResult
        handler = self._handler
        # 直接构造 http 请求体，走 handler.default_open 模拟服务端
        req = urllib.request.Request(
            "http://mock/v1/chat/completions",
            data=json.dumps({"model": self.model,
                             "messages": [m.to_dict() for m in messages]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            resp = handler.default_open(req)
            raw = json.loads(resp.read().decode("utf-8"))
            text = raw["choices"][0]["message"]["content"]
            return LlmResult(ok=True, text=text,
                             usage=raw.get("usage"), finish_reason="stop")
        except Exception as e:  # noqa: BLE001
            from llm_client import LlmResult
            return LlmResult(ok=False, error=str(e))

    def chat_with_retry(self, messages, *, max_retries=0, cancel_event=None,
                        on_retry=None, on_delta=None, on_restart=None):
        r = self.chat(messages, cancel_event=cancel_event)
        if r.ok:
            if on_delta and r.text:
                on_delta(r.text)
            return r
        # mock 剧本失败也重试一次（与真实客户端语义一致：失败不抛）
        return r

    def test_connection(self, timeout=None):
        from llm_client import LlmResult
        return LlmResult(ok=True, text="OK", latency_ms=1)


def build_judge_prompt(speaker_c: SpeakerConfig, topic: str, mode: DebateMode) -> str:
    """测试辅助：直接调 judicator 的系统提示词构造器。"""
    return _build_system_prompt(speaker_c, topic, mode)


def build_kickoff_prompt(speaker_c: SpeakerConfig, topic: str) -> str:
    """测试辅助：dev-team 开场的 user 提示词（从 kickoff_devteam 用户提示中抽样）。"""
    return (
        "这是本次多人开发团队的第一轮。请作为架构评测师 F 开场：\n"
        f"围绕业务主题「{topic}」，请：\n"
        "1. 发布初始技术基线：给出建议的架构约束、验收框架、性能与安全底线\n"
        "2. 给出首轮开发路线图\n"
        "3. 给 D、E 一段 120 字内的开场指导语\n"
    )


# --------------------------------------------------------------------------
# 1. models
# --------------------------------------------------------------------------

def test_models() -> None:
    print("[1] models 多人开发团队模式")
    cfg = make_devteam_config()
    check("mode devteam", cfg.mode is DebateMode.DEVTEAM)
    check("label 多人开发团队", DebateMode.DEVTEAM.label == "多人开发团队")
    check("A=业务需求方D", SpeakerRole.label(Speaker.A, cfg.mode) == "业务需求方D")
    check("B=开发工程师E", SpeakerRole.label(Speaker.B, cfg.mode) == "开发工程师E")
    check("C=架构评测师F", SpeakerRole.label(Speaker.C, cfg.mode) == "架构评测师F")
    check("debate 角色不受影响", SpeakerRole.label(Speaker.A, DebateMode.DEBATE) == "提问方")
    d = cfg.to_dict(mask=True)
    check("to_dict 含 mode=devteam", d.get("mode") == "devteam")
    check("to_dict 含 requirements_spec", "表单引擎" in d.get("requirements_spec", ""))
    cfg2 = SessionConfig.from_dict(d)
    check("from_dict 还原 mode", cfg2.mode is DebateMode.DEVTEAM)
    check("from_dict 还原 spec", cfg2.requirements_spec == cfg.requirements_spec)


# --------------------------------------------------------------------------
# 2. judicator（F 架构评测师）
# --------------------------------------------------------------------------

def test_judicator() -> None:
    print("[2] judicator 架构评测师F")
    cfg = make_devteam_config()
    mem = LongMemory(topic=cfg.topic, mode=cfg.mode)
    jud = Judicator(cfg, mem)

    prompt = build_judge_prompt(cfg.speaker_c, cfg.topic, DebateMode.DEVTEAM)
    check("系统提示词含'架构评测师F'", "架构评测师" in prompt)
    check("系统提示词含'性能评估'", "性能评估" in prompt)
    check("系统提示词含'安全评估'", "安全评估" in prompt)
    check("系统提示词含验收标准/指导闭环", "验收标准" in prompt and "指导" in prompt)

    # kickoff_devteam
    handler = DevTeamMockHandler()
    jud.client = _MockClient("mock-f", handler)
    rec_list = []
    rec = jud.kickoff_devteam(turn_index=0,
                              on_record=lambda r, m, res: rec_list.append((r, m, res)))
    check("kickoff 状态 ok", rec.status == "ok")
    check("kickoff 发布技术基线", len(rec.reasons) == 3)
    check("kickoff 含架构约束(安全底线)", any("安全" in r for r in rec.reasons))
    check("kickoff 注册工程关键词", len(mem.topic_keys) >= 3)

    # 普通评估（needs_fix）
    jud2 = Judicator(cfg, LongMemory(topic=cfg.topic, mode=cfg.mode))
    jud2.client = _MockClient("mock-f", handler)
    recent = [
        {"speaker": "A", "text": "D需求：新增条件渲染"},
        {"speaker": "B", "text": "E实现：render_visible()"},
    ]
    rec2 = jud2.judge(turns=[], turn_index=1)
    # judge 空 turns 时返回占位记录，改走 _parse_result 直接验证
    from llm_client import LlmResult as RL  # noqa: F401

    # 直接解析模拟 F 的 verdict=needs_fix
    handler.set_f_verdict("needs_fix")
    jud3 = Judicator(cfg, LongMemory(topic=cfg.topic, mode=cfg.mode))
    jud3.client = _MockClient("mock-f", handler)
    rec3 = jud3._parse_result(
        jud3.client.chat([], cancel_event=None), 1, recent)
    check("F verdict=needs_fix", rec3.verdict == "needs_fix")
    check("F 给E的指导含安全修复", "白名单" in rec3.reminder)
    check("F 给D的下一步建议（new_arguments）",
          any((a.get("claim") or "") for a in (rec3._parse_payload or {}).get("new_arguments", [])))

    # verdict=accept
    handler.set_f_verdict("accept")
    jud4 = Judicator(cfg, LongMemory(topic=cfg.topic, mode=cfg.mode))
    jud4.client = _MockClient("mock-f", handler)
    rec4 = jud4._parse_result(jud4.client.chat([], cancel_event=None), 2, recent)
    check("F verdict=accept", rec4.verdict == "accept")
    check("accept 下提醒指向下一需求", "新需求" in rec4.reminder)

    # 失败降级
    jud5 = Judicator(cfg, LongMemory(topic=cfg.topic, mode=cfg.mode))
    jud5.client = _FaultClient()
    rec5 = jud5.judge(turns=[], turn_index=3)
    check("F 调用失败降级不崩溃", rec5.status in ("ok", "error"))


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
    print("[3] context dev-team 指令与措辞")
    cfg = make_devteam_config()
    ctx = ConversationContext(window_turns=10)
    ctx.set_mode(DebateMode.DEVTEAM)
    ctx.topic = cfg.topic

    a_first = ctx.default_instruction(Speaker.A)
    check("D首轮指令=提需求", "业务需求方 D" in a_first and "可验收" in a_first)
    b_first = ctx.default_instruction(Speaker.B)
    check("E首轮指令=实现", "开发工程师 E" in b_first and "代码实现" in b_first)

    # 模拟首轮失败后（is_first=False 的后续轮）
    from models import Turn
    ctx.append_turn(Turn(index=1, question="D需求1", answer="E实现1"))
    a_next = ctx.default_instruction(Speaker.A)
    check("D后续指令含F指导", "架构评测师 F" in a_next and "新需求" in a_next)
    b_next = ctx.default_instruction(Speaker.B)
    check("E后续指令按F判定处理", "needs_fix" in b_next or "accept" in b_next)

    # C 指导措辞
    r = ctx._with_c_reminder("请修复注入面")
    check("F指导标签", "架构评测师F指导" in r)
    anchor = ctx._with_anchor("继续")
    check("回锚提醒面向需求主线", "开发业务主题" in anchor and "需求" in anchor)


# --------------------------------------------------------------------------
# 4. orchestrator 迭代闭环
# --------------------------------------------------------------------------

def test_orchestrator_devteam() -> None:
    print("[4] orchestrator 多人开发团队迭代闭环")
    from orchestrator import Orchestrator

    cfg = make_devteam_config()
    handler = DevTeamMockHandler()
    orch = Orchestrator(cfg, log_root=Path(".") / "_devteam_test_logs",
                        on_event=lambda t, p: None)
    # 替换三通道客户端为 mock
    orch.client_a = _MockClient("mock-d", handler)
    orch.client_b = _MockClient("mock-e", handler)
    orch.judicator.client = _MockClient("mock-f", handler)
    # 同步 _clients 字典（_resolve_client 会主动同步，这里也补一次保险）
    orch._clients[Speaker.A] = orch.client_a
    orch._clients[Speaker.B] = orch.client_b
    orch.judicator.config = cfg
    orch.memory.set_mode(DebateMode.DEVTEAM)

    orch.run_synchronously(max_turns=2)

    st = orch.stats.snapshot()
    check("完成 2 轮", st.get("turns_completed", 0) == 2, str(st))
    check("成功轮次=2", int(st.get("turns_completed", 0)) - int(st.get("turns_failed", 0)) == 2, str(st))
    check("F 评估发生（devteam 每轮评估）", st.get("judgements", 0) >= 2, str(st))
    # 记忆被写入（F 的评估写入共识/提醒等）
    m = orch.memory.stats()
    check("记忆有内容（共识/论点）", (m.get("consensus", 0) + m.get("arguments", 0)) > 0, str(m))
    # D/E/F 调用都发生过
    models_called = {c["model"] for c in handler.calls}
    check("三角色都被调用", {"mock-d", "mock-e", "mock-f"} <= models_called, str(models_called))

    # 清理测试日志
    import shutil
    shutil.rmtree(Path(".") / "_devteam_test_logs", ignore_errors=True)


# --------------------------------------------------------------------------
# 主入口
# --------------------------------------------------------------------------

def main() -> int:
    for fn in (test_models, test_judicator, test_context, test_orchestrator_devteam):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            import traceback
            print(f"  !! {fn.__name__} 抛异常: {e}")
            traceback.print_exc()
            global FAIL
            FAIL += 1
    print(f"\n结果: PASS={PASS} FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
