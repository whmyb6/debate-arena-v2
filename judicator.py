"""评估方 C（v2 新增核心模块）。

角色定位：
  C 不直接参与辩论，而是对 A/B 的对话进行"外部监督"——
  1. 语义级离题判定：对比最近几轮与辩题（及 C 自己提炼的子议题），
     给出 on_topic / drifting / severely_off 三档结论（取代 v1 的关键词启发式）；
  2. 前后逻辑一致性分析：借助 LongMemory 中的论点库、共识、历史冲突，
     检查 A/B 是否自相矛盾、偷换概念、重复已驳倒的论点、推翻已确立的共识；
  3. 推理链评估：对 A/B 最近几轮的论证链做整体评估；
  4. 生成提醒：把结果整理为给 A/B 的"监查手记"，注入下一轮上下文；
  5. 更新长期记忆：把新论点、共识、发现的冲突写回 LongMemory。

工程约束：
  - C 的模型调用失败时**绝不阻断** A/B 对弈主流程，降级为本地启发式判定；
  - C 要求返回 JSON 结构（可解析），解析失败时自动降级；
  - 每次 C 评估都作为一条 llm_call 留痕（含完整提示词），可追溯。
"""

from __future__ import annotations

import json
import re
from typing import Any

from llm_client import LlmClient, LlmResult
from memory import LongMemory, collect_recent_turns
from models import (
    ChatMessage,
    DebateMode,
    DriftVerdict,
    JudgeRecord,
    SessionConfig,
    Speaker,
    SpeakerConfig,
    Turn,
)

#: 用于从 C 的回复中提取 JSON 标记块的正则（兼容 ```json ... ``` 包裹）
_JSON_BLOCK_RE = re.compile(
    r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL
)
#: 兜底：无标记块时直接寻找可疑 JSON 对象
_JSON_LOOSE_RE = re.compile(r"\{.*\}", re.DOTALL)


def _build_system_prompt(speaker_c: SpeakerConfig, topic: str, mode=DebateMode.DEBATE) -> str:
    """构造 C 的系统提示词（按运行模式给出不同角色）。

    - 辩论模式：评估方 —— 离题判定 / 逻辑一致性 / 推理链评估 / 提醒；
    - 头脑风暴模式：引导者 —— 出题、纠偏、总结阶段成果、引导下一步。
    """
    base = (speaker_c.system_prompt or "").strip()
    if mode is DebateMode.DEVTEAM:
        core = (
            "你是多人开发团队系统的「架构评测师 F」。你不写业务需求、不直接实现代码，"
            "而是从工程全局把关并持续指导：\n"
            "1. 架构评估：需求方 D 提出的需求是否清晰可验收、是否与既有规格演进一致、"
            "是否有架构冲突（可维护性/扩展性/耦合度）；\n"
            "2. 性能评估：开发工程师 E 的实现是否存在性能隐患（复杂度/资源/延迟/并发），"
            "给出量化改进建议；\n"
            "3. 安全评估：实现是否存在安全风险（输入校验/注入/越权/敏感信息/依赖风险），"
            "给出修复建议；\n"
            "4. 测试验证：判断实现是否满足 D 的验收标准，指出缺失的测试用例/边界条件；\n"
            "5. 指导闭环：给出「给 D 的下一轮新需求/需求细化建议」与「给 E 的代码修改指导」，"
            "让三人迭代持续演进、永不停止。\n\n"
            f"【当前业务需求规格】{getattr(speaker_c, 'requirements_spec', '') or ''}\n\n"
            f"【项目主题】{topic.strip()}\n\n"
            "输出要求：只输出一个 JSON 对象（不要任何解释文字），字段如下：\n"
            "{\n"
            '  "verdict": "accept|needs_fix|needs_req",\n'
            '  "reasons": ["评估结论（架构/实现是否达标的关键证据，可空）"],\n'
            '  "logic_conflicts": [{"speaker":"D|E","desc":"具体工程问题（架构短板/性能隐患/安全风险）","severity":"low|medium|high"}],\n'
            '  "chain_assessment": "对最新一轮需求与实现整体的工程评估（150字内）",\n'
            '  "reminder": "给 D、E 两方的指导语（100字内：D 下一步应提什么新需求/细化什么，E 应改哪里/加什么测试）",\n'
            '  "new_arguments": [{"speaker":"D","claim":"建议 D 下一轮提出的新需求或需求修订","topic_key":"需求项"}],\n'
            '  "new_consensus": ["已确认的设计/架构决策（可空）"],\n'
            '  "topic_keys": ["你认为新增的重要工程/业务关键词"]\n'
            "}\n"
        )
        return f"{base}\n\n{core}".strip() if base else core

    if mode is DebateMode.BRAINSTORM:
        core = (
            "你是三方头脑风暴系统中的「引导者 C」。你不直接参与发散，而是主持整场风暴：\n"
            "1. 出题引导：为 A（发散方）与 B（挑战方）布置本轮要攻克的子问题，"
            "确保问题聚焦、有挑战性、彼此承接；\n"
            "2. 纠偏判定：判断双方最近讨论是否偏离「本次主题」，是否在重复已经提过的想法"
            "（重复/原地打转是头脑风暴的头号杀手），是否有前后矛盾；\n"
            "3. 阶段总结：把新产生的想法按主题归类成「候选方案/新角度」，"
            "指出哪些有前景、哪些被 A/B 自己证伪了；\n"
            "4. 引导下一步：给出下一步发散方向（新视角、反例、可行性、边界条件等），"
            "让风暴持续推进而不是空转。\n\n"
            f"【本次主题】{topic.strip()}\n\n"
            "输出要求：只输出一个 JSON 对象（不要任何解释文字），字段如下：\n"
            "{\n"
            '  "verdict": "on_topic|drifting|severely_off",\n'
            '  "reasons": ["纠偏理由（重复/跑题/原地打转证据，可空）"],\n'
            '  "logic_conflicts": [{"speaker":"A|B","desc":"具体矛盾描述","severity":"low|medium|high"}],\n'
            '  "chain_assessment": "对双方近几轮产出质量的整体评估（150字内）",\n'
            '  "reminder": "给A、B双方的引导提示（100字内，指出下一步应攻克的子问题或新角度）",\n'
            '  "new_arguments": [{"speaker":"A|B","claim":"新产生的想法/方案/角度","topic_key":"子议题"}],\n'
            '  "new_consensus": ["双方共同认可的阶段性结论（可空）"],\n'
            '  "topic_keys": ["你认为新增的重要子议题关键词"]\n'
            "}\n"
        )
        return f"{base}\n\n{core}".strip() if base else core

    core = (
        "你是三方辩论系统中的「评估方 C」。你不参与辩论，只做监督与评估。\n"
        "你的职责：\n"
        "1. 判定 A（提问方）与 B（回答方）最近的对话是否偏离本次辩题；\n"
        "2. 分析双方发言与各自历史立场、双方既有共识是否矛盾，指出逻辑问题"
        "（前后矛盾、偷换概念、循环论证、回避问题、推翻共识等）；\n"
        "3. 评估双方近几轮的论证链条质量。\n\n"
        f"【本次辩题】{topic.strip()}\n\n"
        "输出要求：只输出一个 JSON 对象（不要任何解释文字），字段如下：\n"
        "{\n"
        '  "verdict": "on_topic|drifting|severely_off",\n'
        '  "reasons": ["离题判定理由（命中证据，可与空）"],\n'
        '  "logic_conflicts": [{"speaker":"A|B","desc":"具体矛盾描述","severity":"low|medium|high"}],\n'
        '  "chain_assessment": "对双方近几轮推理链的整体评估（150字内）",\n'
        '  "reminder": "给A、B双方的提醒（100字内，指出应回到哪条主线/纠正哪个矛盾）",\n'
        '  "new_arguments": [{"speaker":"A|B","claim":"新确立的核心论点","topic_key":"子议题"}],\n'
        '  "new_consensus": ["双方新达成的共识（可为空）"],\n'
        '  "topic_keys": ["你认为新增的重要子议题关键词（如法律授权、伦理责任等）"]\n'
        "}\n"
    )
    return f"{base}\n\n{core}".strip() if base else core


def _build_user_prompt(memory_view: str, recent: list[dict[str, Any]], mode=DebateMode.DEBATE) -> str:
    """构造 C 的评估请求正文（按模式措辞）。"""
    lines: list[str] = []
    if mode is DebateMode.DEVTEAM:
        lines.append(
            "请评估以下多人开发团队的迭代产出：D 业务需求方提的需求是否清晰可验收、"
            "E 开发工程师的实现是否满足需求，并给出架构/性能/安全/测试验证结论，"
            "以及给 D 的下一迭代需求建议与给 E 的代码修改指导。"
        )
    elif mode is DebateMode.BRAINSTORM:
        lines.append("请评估以下头脑风暴内容：是否跑题/重复、是否存在前后矛盾，"
                     "并总结产出、给双方下一步引导。")
    else:
        lines.append("请评估以下辩论内容是否跑题、是否存在前后逻辑矛盾，并给出提醒。")
    if memory_view.strip():
        lines.append("\n===== 长期记忆（此前要点）=====")
        lines.append(memory_view.strip())
    lines.append("\n===== 最近对话 =====")
    for item in recent:
        lines.append(f"{item['speaker']}：{item['text']}")
    lines.append("\n请严格按系统提示的 JSON 格式输出。")
    return "\n".join(lines)


class Judicator:
    """评估方 C：一次评估 = 构造提示词 → 调用模型 → 解析 → 更新记忆。"""

    def __init__(
        self,
        config: SessionConfig,
        memory: LongMemory,
        *,
        on_log=None,
        on_calling=None,
        on_delta=None,
        on_delta_restart=None,
    ) -> None:
        self.config = config
        self.memory = memory
        self.client = LlmClient(config.speaker_c)
        self.on_log = on_log or (lambda *args, **kwargs: None)
        self.on_calling = on_calling or (lambda *args, **kwargs: None)
        #: 流式增量回调（v2.4.0），透传给 C 的模型调用
        self.on_delta = on_delta
        #: 流式重试时通知界面清空上一块半成品（v2.4.0）
        self.on_delta_restart = on_delta_restart

    # -- 主入口 ------------------------------------------------------------

    def judge(
        self,
        turns: list[Turn],
        *,
        turn_index: int,
        on_record=None,
    ) -> JudgeRecord:
        """对最近几轮做一次完整评估。

        turns      : 全量历史（内部取最近 N 轮）
        on_record  : 回调(record, prompt_messages, result) 用于留痕/注入。
                     回调内可以拉取 result 消解后续依赖。
        """
        recent = collect_recent_turns(turns, n=6)
        if not recent:
            rec = JudgeRecord(
                turn=turn_index,
                verdict=DriftVerdict.ON_TOPIC.value,
                chain_assessment="（暂无有效对话内容可供评估）",
            )
            return rec

        memory_view = self.memory.memory_for_judge(recent, turn=turn_index)

        system = _build_system_prompt(
            self.config.speaker_c, self.config.topic, self.config.mode
        )
        user = _build_user_prompt(memory_view, recent, self.config.mode)
        messages = [
            ChatMessage(role="system", content=system),
            ChatMessage(role="user", content=user),
        ]

        result = self._call_c(messages, on_log=self.on_log)
        record = self._parse_result(result, turn_index, recent)

        # 更新 C 的监查提醒（供 A/B 下一轮注入）
        self.memory.set_reminder(record.reminder, turn_index)
        # 把解析出的新论点/共识/冲突写入长期记忆
        self._update_memory(record)

        # 留给上层留痕（回调里包含本次调用的原始信息）
        on_record = on_record or (lambda *a, **k: None)
        on_record(record, messages, result)
        return record

    # -- 头脑风暴开场出题 --------------------------------------------------

    def kickoff(self, *, turn_index: int = 0, on_record=None) -> JudgeRecord:
        """头脑风暴开场：C 先出题并给出引导框架（当次会话第一轮）。

        生成一条结构化的"引导记录"：
        - verdict 固定为 on_topic；
        - reminder 为给 A/B 的开场任务与拆解出的子问题；
        - chain_assessment 为本次头脑风暴的推进路线图。
        """
        cfg = self.config
        sys_prompt = _build_system_prompt(cfg.speaker_c, cfg.topic, cfg.mode)
        user_prompt = (
            "这是本次头脑风暴的第一轮。请作为引导者出题：\n"
            f"围绕主题「{cfg.topic}」，请：\n"
            "1. 用 2~4 个拆解后的子问题/切入角度作为开场任务（reasons 字段逐条列出）；\n"
            "2. 给出开局路线图：建议 A 先发散哪个方向、B 从哪个角度去挑战（chain_assessment）；\n"
            "3. 给双方一段 120 字内的开场引导语（reminder），要求 A 以此展开第一轮发散。\n"
            "其余字段（logic_conflicts/new_arguments/new_consensus/topic_keys）可按需填空。\n"
            "请严格按系统提示的 JSON 格式输出。"
        )
        messages = [
            ChatMessage(role="system", content=sys_prompt),
            ChatMessage(role="user", content=user_prompt),
        ]
        result = self._call_c(messages, on_log=self.on_log)
        payload = self._extract_json(result.text) if result.ok and result.text else None

        if payload is None:
            # 降级：至少给出一句可用的开场引导
            record = JudgeRecord(
                turn=turn_index,
                verdict=DriftVerdict.ON_TOPIC.value,
                status="ok" if result.ok else "error",
                error="" if result.ok else (result.error or "开场引导调用失败"),
                reasons=["开场引导未能结构化输出，已使用降级文本"],
                chain_assessment=(
                    "请 A 从主题定义与现状开始发散，B 从可行性与反例角度挑战。"
                ),
                reminder=(
                    f"【开场任务】请围绕「{cfg.topic}」展开头脑风暴："
                    "A 先提出至少 3 个新想法或切入角度，B 逐一评估可行性并补强。"
                ),
                memory_updates=["已建立开场引导（降级文本）"],
            )
            self.memory.set_reminder(record.reminder, 0)
            on_record = on_record or (lambda *a, **k: None)
            on_record(record, messages, result)
            return record

        reasons = _as_str_list(payload.get("reasons"))
        chain = str(payload.get("chain_assessment") or "").strip()
        reminder = str(payload.get("reminder") or "").strip()
        if not reminder:
            reminder = (
                f"请围绕「{cfg.topic}」开始头脑风暴："
                "A 先发散新想法，B 从可行性与反例角度挑战。"
            )

        # 开场即注册 C 提炼的子议题关键词
        keys = payload.get("topic_keys", [])
        if isinstance(keys, list):
            self.memory.register_topic_keys([str(k) for k in keys if str(k).strip()])
        self.memory.set_reminder(reminder, 0)

        record = JudgeRecord(
            turn=turn_index,
            verdict=DriftVerdict.ON_TOPIC.value,
            reasons=reasons,
            chain_assessment=chain,
            reminder=reminder,
            memory_updates=[f"开场引导已生成：{reminder[:60]}"
                            + (f"（{len(reasons)} 个子问题）" if reasons else "")],
            status="ok",
        )
        # 也接受模型额外给出的开场论点/共识（供 _update_memory 判读）
        if isinstance(payload, dict):
            record._parse_payload = payload  # type: ignore[attr-defined]
        on_record = on_record or (lambda *a, **k: None)
        on_record(record, messages, result)
        return record

    # -- 多人开发团队开场：F 发布技术基线 ----------------------------------

    def kickoff_devteam(self, *, turn_index: int = 0, on_record=None) -> JudgeRecord:
        """dev-team 开场：架构评测师 F 先发布初始技术基线与首轮开发目标。

        语义与 brainstorm 的 kickoff 对应——F 不写需求也不写代码，而是先
        确立工程基线（架构约束/验收框架/安全底线），引导 D 提出第一个需求。
        """
        cfg = self.config
        sys_prompt = _build_system_prompt(cfg.speaker_c, cfg.topic, cfg.mode)
        user_prompt = (
            "这是本次多人开发团队的第一轮。请作为架构评测师 F 开场：\n"
            f"围绕业务主题「{cfg.topic}」，请：\n"
            "1. 发布初始技术基线：给出建议的架构约束、验收框架、性能与安全底线"
            "（reasons 字段逐条列出，每条含一项基线或验收原则）；\n"
            "2. 给出首轮开发路线图：建议 D 业务需求方先提出哪类需求、E 开发工程师"
            "从哪个模块开始落地（chain_assessment）；\n"
            "3. 给 D、E 一段 120 字内的开场指导语（reminder），要求 D 据此提出第一个"
            "可验收的业务需求。\n"
            "其余字段（logic_conflicts/new_arguments/new_consensus/topic_keys）可按需填空。\n"
            "请严格按系统提示的 JSON 格式输出。"
        )
        messages = [
            ChatMessage(role="system", content=sys_prompt),
            ChatMessage(role="user", content=user_prompt),
        ]
        result = self._call_c(messages, on_log=self.on_log)
        payload = self._extract_json(result.text) if result.ok and result.text else None

        if payload is None:
            record = JudgeRecord(
                turn=turn_index,
                verdict=DriftVerdict.ON_TOPIC.value,
                status="ok" if result.ok else "error",
                error="" if result.ok else (result.error or "技术基线调用失败"),
                reasons=["技术基线未能结构化输出，已使用降级文本"],
                chain_assessment=(
                    "建议 D 先提出可量化的最小业务需求，E 优先保证功能正确与可测试性，"
                    "F 再从架构/性能/安全逐轮把关。"
                ),
                reminder=(
                    f"【开场任务】围绕「{cfg.topic}」：D 提出第一个具体可验收的业务需求"
                    "（含验收标准），E 给出对应设计并实现，F 首轮以架构基线评估。"
                ),
                memory_updates=["已建立开发团队技术基线（降级文本）"],
            )
            self.memory.set_reminder(record.reminder, 0)
            on_record = on_record or (lambda *a, **k: None)
            on_record(record, messages, result)
            return record

        reasons = _as_str_list(payload.get("reasons"))
        chain = str(payload.get("chain_assessment") or "").strip()
        reminder = str(payload.get("reminder") or "").strip()
        if not reminder:
            reminder = (
                f"请围绕「{cfg.topic}」开始开发迭代："
                "D 先提出第一个具体可验收的需求并明确验收标准，E 给出设计与实现。"
            )

        keys = payload.get("topic_keys", [])
        if isinstance(keys, list):
            self.memory.register_topic_keys([str(k) for k in keys if str(k).strip()])
        self.memory.set_reminder(reminder, 0)

        record = JudgeRecord(
            turn=turn_index,
            verdict=DriftVerdict.ON_TOPIC.value,
            reasons=reasons,
            chain_assessment=chain,
            reminder=reminder,
            memory_updates=[f"技术基线已发布：{reminder[:60]}"
                            + (f"（{len(reasons)} 条基线/验收原则）" if reasons else "")],
            status="ok",
        )
        if isinstance(payload, dict):
            record._parse_payload = payload  # type: ignore[attr-defined]
        on_record = on_record or (lambda *a, **k: None)
        on_record(record, messages, result)
        return record

    # -- 调用 --------------------------------------------------------------

    def _call_c(
        self, messages: list[ChatMessage], *, on_log=None
    ) -> LlmResult:
        """调用 C 模型（带重试，失败不抛出；v2.4.0 流式输出）。"""
        try:
            return self.client.chat_with_retry(
                messages,
                max_retries=max(0, int(self.config.max_retries)),
                on_delta=self.on_delta,
                on_restart=self.on_delta_restart,
            )
        except Exception:
            return LlmResult(ok=False, error="评估方调用异常")

    # -- 解析 --------------------------------------------------------------

    def _parse_result(
        self, result: LlmResult, turn_index: int, recent: list[dict[str, Any]]
    ) -> JudgeRecord:
        """把 C 的响应解析为 JudgeRecord；失败时降级为启发式判定。"""
        if not result.ok or not (result.text or "").strip():
            return self._fallback_heuristic(result, turn_index, recent)

        payload = self._extract_json(result.text)
        if payload is None:
            return self._fallback_heuristic(result, turn_index, recent)

        try:
            verdict_raw = str(payload.get("verdict", "on_topic")).strip().lower()
            if self.config.is_devteam:
                # dev-team：F 的判定语汇（accept/needs_fix/needs_req），
                # 存入 JudgeRecord.verdict 供界面/日志展示（不参与离题回锚）
                if verdict_raw in {"accept", "needs_fix", "needs_req"}:
                    verdict = verdict_raw
                elif verdict_raw in {"drifting", "severely_off", "on_topic"}:
                    verdict = verdict_raw
                else:
                    verdict = "needs_fix"
            elif verdict_raw in {"drifting", "severely_off", "on_topic"}:
                verdict = verdict_raw
            else:
                verdict = DriftVerdict.ON_TOPIC.value

            reasons = _as_str_list(payload.get("reasons"))
            conflicts_raw = payload.get("logic_conflicts")
            conflicts: list[str] = []
            if isinstance(conflicts_raw, list):
                for c in conflicts_raw:
                    if isinstance(c, dict):
                        desc = str(c.get("desc") or "")
                        severity = str(c.get("severity") or "medium")
                        speaker = str(c.get("speaker") or "?")
                        if desc:
                            conflicts.append(f"{speaker}[{severity}] {desc}")
                    elif c:
                        conflicts.append(str(c))
            reminder = str(payload.get("reminder") or "").strip()
            if not reminder:
                reminder = (
                    "请双方继续围绕「{}」展开，勿偏离主线。".format(self.config.topic)
                    if verdict != DriftVerdict.ON_TOPIC.value
                    else ""
                )
            chain = str(payload.get("chain_assessment") or "").strip()
            record = JudgeRecord(
                turn=turn_index,
                verdict=verdict,
                reasons=reasons,
                logic_conflicts=conflicts,
                chain_assessment=chain,
                reminder=reminder,
                status="ok",
            )
            # 携带解析出的记忆更新，供 _update_memory 消费
            record._parse_payload = payload  # type: ignore[attr-defined]
            return record
        except Exception:
            return self._fallback_heuristic(result, turn_index, recent)

    @staticmethod
    def _extract_json(text: str) -> dict[str, Any] | None:
        """从回复中提取 JSON 对象。"""
        m = _JSON_BLOCK_RE.search(text)
        if m:
            try:
                return json.loads(m.group(1))
            except json.JSONDecodeError:
                pass
        m = _JSON_LOOSE_RE.search(text)
        if m:
            # 尝试截断到平衡括号
            candidate = m.group(0)
            for cut in range(len(candidate), 1, -1):
                try:
                    obj = json.loads(candidate[:cut])
                    if isinstance(obj, dict):
                        return obj
                except json.JSONDecodeError:
                    continue
        return None

    def _fallback_heuristic(
        self, result: LlmResult, turn_index: int, recent: list[dict[str, Any]]
    ) -> JudgeRecord:
        """降级：关键词启发式（v1 同款思路，仅作兜底，不阻断流程）。"""
        record = JudgeRecord(
            turn=turn_index,
            verdict=DriftVerdict.ON_TOPIC.value,
            status="error" if not result.ok else "ok",
            error=result.error if not result.ok else "评估响应无法解析JSON，已降级为启发式判定",
        )
        # 若 C 至少能说句话，把正文作为提醒保留
        if result.text and result.text.strip():
            record.reminder = result.text.strip()[:200]
        # 基础关键词漂移检查
        keys = self.memory.topic_keys
        if keys:
            text_all = " ".join(i.get("text", "") for i in recent)
            hit = sum(1 for k in keys if k and k in text_all)
            if hit / max(1, len(keys)) < 0.25:
                record.verdict = DriftVerdict.DRIFTING.value
                record.reasons.append("（降级判定）近期文本命中辩题关键词比例过低")
        return record

    # -- 记忆更新 ----------------------------------------------------------

    def _update_memory(self, record: JudgeRecord) -> None:
        """把 C 识别到的新论点、共识、冲突写入长期记忆。"""
        payload = getattr(record, "_parse_payload", None)
        if not isinstance(payload, dict):
            return
        turn = record.turn
        # 新论点
        for item in payload.get("new_arguments", []):
            if isinstance(item, dict):
                sp = str(item.get("speaker") or "").strip().upper()
                claim = str(item.get("claim") or "").strip()
                key = str(item.get("topic_key") or "").strip() or None
                if sp in {"A", "B"} and claim:
                    self.memory.record_argument(
                        sp, claim, turn, topic_key=key, note="评估方C提炼"
                    )
                    record.memory_updates.append(f"论点[{sp}]：{claim[:50]}")
        # 共识
        for cons in payload.get("new_consensus", []):
            if isinstance(cons, str) and cons.strip():
                self.memory.add_consensus(cons.strip(), turn)
                record.memory_updates.append(f"共识：{cons.strip()[:50]}")
        # 子议题关键词注册
        keys = payload.get("topic_keys", [])
        if isinstance(keys, list):
            self.memory.register_topic_keys([str(k) for k in keys if str(k).strip()])
        # 冲突记录
        for item in payload.get("logic_conflicts", []):
            if isinstance(item, dict):
                sp = str(item.get("speaker") or "?").strip().upper()
                desc = str(item.get("desc") or "").strip()
                severity = str(item.get("severity") or "medium")
                if desc:
                    self.memory.add_conflict(sp, desc, turn, severity)
                    record.memory_updates.append(
                        f"冲突[{sp}]：{desc[:50]}"
                    )


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------

def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        out: list[str] = []
        for v in value:
            if isinstance(v, str) and v.strip():
                out.append(v.strip())
            elif isinstance(v, dict):
                for k in ("desc", "reason", "text"):
                    if v.get(k):
                        out.append(str(v[k]).strip())
                        break
        return out
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


__all__ = [
    "Judicator",
    "JudgeRecord",
    "DriftVerdict",
    "collect_recent_turns",
    "build_judge_prompt",
    "build_kickoff_prompt",
]


def build_judge_prompt(speaker_c: SpeakerConfig, topic: str, mode=DebateMode.DEBATE) -> str:
    """供测试/界面预览使用的系统提示词构造入口。"""
    return _build_system_prompt(speaker_c, topic, mode)


def build_kickoff_prompt(speaker_c: SpeakerConfig, topic: str) -> str:
    """供测试/界面预览使用的头脑风暴开场出题提示词（user 部分）。"""
    return (
        "这是本次头脑风暴的第一轮。请作为引导者出题：\n"
        f"围绕主题「{topic}」，请：\n"
        "1. 用 2~4 个拆解后的子问题/切入角度作为开场任务（reasons 字段逐条列出）；\n"
        "2. 给出开局路线图：建议 A 先发散哪个方向、B 从哪个角度去挑战（chain_assessment）；\n"
        "3. 给双方一段 120 字内的开场引导语（reminder），要求 A 以此展开第一轮发散。\n"
        "其余字段（logic_conflicts/new_arguments/new_consensus/topic_keys）可按需填空。\n"
        "请严格按系统提示的 JSON 格式输出。"
    )
