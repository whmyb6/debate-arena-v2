"""滑动窗口 + 长期记忆 + C 监督提醒的上下文管理（v2）。

相对 v1 的增强：
1. 默认窗口与预算大幅调大（用户要求"上下文使用到最大、不考虑 Token 用量"）：
   - 默认 30 轮窗口 + 240000 字符预算，远超 v1 的 6 轮 / 24000；
   - 预算不足时也不把"单轮超长"截断（v1 会把最旧轮整轮丢弃）；
2. 注入 LongMemory 视图：A/B 的长期论点回溯、双方共识、历史逻辑冲突、
   C 最近一次监查提醒 —— 相当于给双方装上"远距离记忆 + 实时外部监督"；
3. 修复 v1 已知问题：C 判定的离题（drifting/severely_off）会强制注入回锚
   指令（取代 v1 仅在 A 侧做关键词启发式漂移检测）；
4. 摘要块保留窗口外历史（检查点摘要）。

裁剪只发生在请求构造阶段；全量历史始终保留在 _turns 中并写入日志。
"""

from __future__ import annotations

import re
import threading
from collections import Counter
from typing import Any

from memory import LongMemory
from models import ChatMessage, DebateMode, Speaker, Turn


class ConversationContext:
    """线程安全：核心读写通过 _lock 保护。"""

    def __init__(self, window_turns: int = 30) -> None:
        self._lock = threading.RLock()
        #: 全量历史（永不裁剪），用于日志与统计
        self._turns: list[Turn] = []
        #: 用户设定的开场议题
        self.topic: str = ""
        #: 当前生效的窗口大小
        self._window_turns = max(1, int(window_turns))
        #: 上下文预算（字符数）。0 = 不启用
        self.context_budget_chars: int = 0
        #: 回锚间隔（轮）：0 = 不启用
        self.anchor_interval: int = 0
        #: 摘要间隔（轮）：0 = 不启用
        self.summary_interval: int = 0
        #: 摘要块缓存 {block_idx: text}
        self._summary_blocks: dict[int, str] = {}
        #: 摘要基准轮（v2.13.3）：state_pages 分卷移走旧轮后，_turns 的
        #: 起点不再是第 1 轮。此处记录已移入分卷的轮数，使摘要块索引
        #: 与真实轮号对齐（修复长会话 summary_interval 停滞）。
        self._turns_base: int = 0
        #: 长期记忆（v2）
        self.memory: LongMemory | None = None
        #: 注入 A/B 的长期记忆字符预算（v2 修复 P1：控制 prompt 规模，
        #: 防止全量回溯把 B 的上下文推到 16K 字符触发网关 180s 超时）
        self.memory_budget_chars: int = 6000
        #: C 监督提醒是否启用（默认开）
        self.c_anchor_enabled: bool = True
        #: C 最近一次提醒文本（judicator 写入）
        self._c_reminder: str = ""
        #: 执行沙箱最近一次真实验证结果（v2.14.3，exec_sandbox 写入）。
        #: 仅 devteam 模式注入 build_messages 的 system 段，让 A/B/C 三方
        #: （尤其 E 开发工程师）基于「真实 pytest / py_compile 结果」决策，
        #: 而非依赖模型的"声称已测试"。
        self._exec_result: str = ""
        #: 运行模式（对抗辩论 / 头脑风暴）
        self.mode: DebateMode = DebateMode.DEBATE
        #: 增量字符数缓存（v2 评估 P1-9）：与本轮失败状态对齐，
        #: 使 budgeted_slice 的预算裁剪从 O(k²) 降为 O(k)。
        self._chars_cache: list[tuple[int, int]] = []  # (chars, failed_flag)

    def _turn_chars(self, turn: Turn) -> int:
        return len(turn.question or "") + len(turn.answer or "")

    # -- 写入 --------------------------------------------------------------

    def append_turn(self, turn: Turn) -> None:
        with self._lock:
            self._turns.append(turn)
            self._chars_cache.append((self._turn_chars(turn), turn.failed))

    def _refresh_chars_cache(self) -> None:
        """与 _turns 失步时重建（防御：外部直接改 turn.failed 等场景）。"""
        self._chars_cache = [
            (self._turn_chars(t), t.failed) for t in self._turns
        ]

    def set_topic(self, topic: str) -> None:
        with self._lock:
            self.topic = topic or ""

    def set_mode(self, mode: DebateMode | None) -> None:
        """设置运行模式（决定角色称谓与默认指令措辞）。"""
        with self._lock:
            self.mode = mode if mode is not None else DebateMode.DEBATE

    def set_memory(self, memory: LongMemory | None) -> None:
        with self._lock:
            self.memory = memory

    def set_memory_budget_chars(self, budget_chars: int) -> None:
        """热更新 A/B 的长期记忆注入预算（字符）。0 视为默认 6000。"""
        with self._lock:
            val = int(budget_chars or 0)
            self.memory_budget_chars = val if val > 0 else 6000

    def set_c_reminder(self, reminder: str) -> None:
        """注入 C 最近一次监查提醒（judicator 在每次评估后调用）。"""
        with self._lock:
            self._c_reminder = (reminder or "").strip()

    def set_exec_result(self, summary_text: str) -> None:
        """注入执行沙箱最近一次真实验证结果（devteam，orchestrator 调用）。

        summary_text 为 exec_sandbox 生成的简洁结论（失败文件清单/
        pytest 通过数等）。写入后，下一次 build_messages 的 system 段
        会出现【真实验证结果】块，供 E 基于事实修复。
        """
        with self._lock:
            self._exec_result = (summary_text or "").strip()

    def set_c_anchor_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.c_anchor_enabled = bool(enabled)

    @property
    def window_turns(self) -> int:
        """窗口大小只读视图（v2 评估 P2-10：唯一真源为 _window_turns）。"""
        return self._window_turns

    def update_window_turns(self, window_turns: int) -> int:
        with self._lock:
            val = max(1, int(window_turns))
            self._window_turns = val
            return val

    def set_context_budget(self, budget_chars: int) -> None:
        with self._lock:
            self.context_budget_chars = max(0, int(budget_chars))

    def set_anchor_interval(self, interval: int) -> None:
        with self._lock:
            self.anchor_interval = max(0, int(interval))

    def set_summary_interval(self, interval: int) -> None:
        with self._lock:
            self.summary_interval = max(0, int(interval))

    # -- 读取 --------------------------------------------------------------

    @property
    def total_turns(self) -> int:
        with self._lock:
            return len(self._turns)

    # -- 运行时状态导出/恢复（v2.6.0 断点恢复） ---------------------------

    def export_state(self) -> dict[str, Any]:
        """导出可重建上下文的最小状态（turns + 摘要块 + 提醒）。"""
        with self._lock:
            return {
                "turns": [t.to_dict() for t in self._turns],
                "summary_blocks": dict(self._summary_blocks),
                "c_reminder": self._c_reminder,
                "topic": self.topic,
                "mode": self.mode.value if hasattr(self.mode, "value") else str(self.mode),
            }

    def restore_state(self, data: dict[str, Any]) -> None:
        """从 export_state 结果重建上下文（断点恢复用）。"""
        with self._lock:
            # Turns
            turns_raw = data.get("turns") or []
            turns = []
            for t in turns_raw:
                if isinstance(t, Turn):
                    turns.append(t)
                    continue
                tt = Turn(
                    index=int(t.get("index", 0)),
                    question=str(t.get("question", "")),
                    answer=str(t.get("answer", "")),
                    failed=bool(t.get("failed", False)),
                    error=str(t.get("error", "")),
                )
                turns.append(tt)
            self._turns = turns
            self._refresh_chars_cache()
            # 分卷基准轮（v2.13.3）：turns 的全局轮号偏移
            tb = data.get("turns_base") or 0
            if data.get("turns_pages_last"):
                # 兼容旧快照：turns_pages_last 是最后写入分卷的轮号，
                # base ≈ 移走的轮数 = turns_pages_last - len(当前 turns)
                tb = int(data["turns_pages_last"]) - len(turns)
            self._turns_base = max(0, int(tb or 0))
            # 摘要块
            blocks = data.get("summary_blocks") or {}
            if isinstance(blocks, dict):
                self._summary_blocks = {
                    int(k): str(v) for k, v in blocks.items() if str(v)
                }
            # C 提醒
            if data.get("c_reminder"):
                self._c_reminder = str(data["c_reminder"])
            # 主题
            if data.get("topic"):
                self.topic = str(data["topic"])
            # 运行模式（debate / brainstorm）
            mode_val = data.get("mode")
            if mode_val:
                try:
                    self.mode = DebateMode(mode_val)
                except (ValueError, TypeError):
                    self.mode = DebateMode.DEBATE

    @property
    def all_turns(self) -> list[Turn]:
        with self._lock:
            return list(self._turns)

    def window_turns_slice(self) -> list[Turn]:
        with self._lock:
            n = self._window_turns
            if n <= 0:
                return list(self._turns)
            return self._turns[-n:]

    def budgeted_slice(self, budget: int | None = None) -> list[Turn]:
        """窗口 + 预算双重裁剪。

        budget：角色级预算覆盖（None = 使用全局 context_budget_chars）。
        用于给推理慢模型（B）配更小上下文（v2 错误报告 P1 根治）。

        v2 改进：预算不足时先裁掉"失败轮"（无用占用），
        仍超限才从远向近丢弃整轮。单轮超长内容不会被截断成半句。
        v2 评估 P1-9：字符计数走增量缓存，预算裁剪整体 O(k)（窗口大小），
        不再在 while 循环里对剩余列表反复全量求和（原 O(k²)）。
        """
        with self._lock:
            turns = self.window_turns_slice()
            effective = int(budget) if budget and budget > 0 else self.context_budget_chars
            if effective <= 0:
                return turns
            budget_val = effective
            n = len(turns)
            base = len(self._turns) - n  # turns[0] 在 _turns 中的下标

            # 缓存与 _turns 失步（长度不符）时重建
            if len(self._chars_cache) != len(self._turns):
                self._refresh_chars_cache()

            # 单遍过滤失败轮，同时累计有效字符数
            pairs: list[tuple[Turn, int, int]] = []  # (turn, chars, cache_index)
            total = 0
            for i, t in enumerate(turns):
                chars, failed = self._chars_cache[base + i]
                if failed or t.failed:
                    continue
                pairs.append((t, chars, base + i))
                total += chars
            if total <= budget_val or len(pairs) <= 1:
                return [t for t, _, _ in pairs]
            # 第二步：从远向近丢弃最旧轮（单遍前缀抠除）
            drop = 0
            for _, chars, _ in pairs:
                total -= chars
                drop += 1
                if total <= budget_val or drop >= len(pairs) - 1:
                    break
            return [t for t, _, _ in pairs[drop:]]

    @staticmethod
    def _turns_chars(turns: list[Turn]) -> int:
        total = 0
        for t in turns:
            if t.failed:
                continue
            total += len(t.question or "") + len(t.answer or "")
        return total

    # -- 构造请求 ----------------------------------------------------------

    def build_messages(
        self,
        speaker: Speaker,
        system_prompt: str,
        *,
        extra_instruction: str = "",
        include_topic_in_system: bool = True,
        turn_index: int | None = None,
        force_anchor: bool = False,
        memory_enabled: bool = True,
        context_budget: int | None = None,
    ) -> list[ChatMessage]:
        """构造发给指定说话人的完整提示词。

        context_budget：角色级上下文预算（字符），None = 使用全局
        context_budget_chars。用于给推理慢模型（B）配更小的上下文窗口，
        防止完整窗口历史触发网关 180s 超时（v2 错误报告 P1 根治）。

        结构（按顺序）：
          1. system：说话人系统提示词（含身份规则） + 辩题 + 历史共识摘要
             + 长期记忆视图（含 C 监查提醒）
          2. 历史：窗口内最近 N 轮（角色级预算内）
          3. 最后一条 user：本轮指令（可能含回锚）
        """
        with self._lock:
            turn_index = max(0, int(turn_index or 0))
            effective_budget = (
                int(context_budget) if context_budget and context_budget > 0
                else self.context_budget_chars
            )
            messages: list[ChatMessage] = []

            # --- 1. system ---
            sys_text = (system_prompt or "").strip()
            if self.mode is DebateMode.DEVTEAM:
                topic_label = "本次开发业务主题"
            elif self.mode is DebateMode.DEBATE:
                topic_label = "本次辩题"
            else:
                topic_label = "本次头脑风暴主题"
            if include_topic_in_system and self.topic.strip():
                sys_text = (
                    f"{sys_text}\n\n【{topic_label}】{self.topic.strip()}"
                    if sys_text
                    else f"【{topic_label}】{self.topic.strip()}"
                )
            summary = self._build_summary_text()
            if summary:
                if self.mode is DebateMode.DEVTEAM:
                    summary_label = "工程演进摘要"
                elif self.mode is DebateMode.DEBATE:
                    summary_label = "历史共识摘要"
                else:
                    summary_label = "阶段性成果摘要"
                if sys_text:
                    sys_text = f"{sys_text}\n\n【{summary_label}】{summary}"
                else:
                    sys_text = summary

            memory_view = ""
            if memory_enabled and self.memory is not None:
                memory_view = self.memory.memory_for_speaker(
                    speaker,
                    turn_index,
                    budget_chars=self.memory_budget_chars,
                )
            if memory_view.strip():
                sys_text = (
                    f"{sys_text}\n\n【长期记忆与监查】\n{memory_view.strip()}"
                    if sys_text
                    else memory_view.strip()
                )

            # devteam 执行沙箱结果（v2.14.3）：注入最近一次真实验证输出，
            # 让 E 必须基于真实 pytest/py_compile 结果修复，而非"声称完成"。
            if self._exec_result and self.mode is DebateMode.DEVTEAM:
                exec_block = (
                    f"【真实验证结果（执行沙箱，非模型声称）】\n"
                    f"{self._exec_result}"
                )
                sys_text = (
                    f"{sys_text}\n\n{exec_block}"
                    if sys_text
                    else exec_block
                )
            if sys_text:
                messages.append(ChatMessage(role="system", content=sys_text))

            # --- 2. 窗口内历史（预算裁剪；B 等慢角色用角色级预算） ---
            for turn in self.budgeted_slice(effective_budget):
                if turn.failed:
                    continue
                if speaker is Speaker.A:
                    if turn.question:
                        messages.append(ChatMessage(role="assistant", content=turn.question))
                    if turn.answer:
                        messages.append(ChatMessage(role="user", content=turn.answer))
                else:
                    if turn.question:
                        messages.append(ChatMessage(role="user", content=turn.question))
                    if turn.answer:
                        messages.append(ChatMessage(role="assistant", content=turn.answer))

            # --- 3. 本轮指令 ---
            instruction = (extra_instruction or "").strip()
            if not instruction:
                instruction = self.default_instruction(speaker)
            if force_anchor:
                instruction = self._with_anchor(instruction)
            elif self.c_anchor_enabled and self._c_reminder:
                instruction = self._with_c_reminder(instruction)
            elif self.anchor_interval and turn_index and turn_index % self.anchor_interval == 0:
                instruction = self._with_anchor(instruction)
            messages.append(ChatMessage(role="user", content=instruction))

            return self._normalize(messages)

    def _with_anchor(self, instruction: str) -> str:
        if not self.topic.strip():
            return instruction
        if self.mode is DebateMode.DEVTEAM:
            return (
                f"{instruction}\n\n"
                f"【回锚提醒】本次开发业务主题是「{self.topic.strip()}」。"
                "请停止纠缠与实现无关的枝节，回到业务需求主线，"
                "继续推进 D 的需求演进、E 的落地与 F 的评估闭环。"
            )
        if self.mode is DebateMode.BRAINSTORM:
            return (
                f"{instruction}\n\n"
                f"【引导纠偏】本次头脑风暴主题是「{self.topic.strip()}」。"
                "请停止原地打转，回到主题本身，从已提出的想法/角度继续推进，"
                "不要重复已经说过的新点。"
            )
        return (
            f"{instruction}\n\n"
            f"【回锚提醒】本次辩题是「{self.topic.strip()}」。"
            "若对话已明显偏离该议题，请立即把讨论拉回辩题本身，"
            "并从双方已确立的共识继续。"
        )

    def _with_c_reminder(self, instruction: str) -> str:
        """把评估方 C / 引导者 C / 架构评测师 F 的最近提醒附加到本轮指令（监督闭环）。"""
        if self.mode is DebateMode.DEVTEAM:
            label = "架构评测师F指导"
        elif self.mode is DebateMode.BRAINSTORM:
            label = "引导者C提醒"
        else:
            label = "评估方C提醒"
        return (
            f"{instruction}\n\n"
            f"【{label}】{self._c_reminder}"
        )

    def _real_turn_base(self) -> int:
        """当前 _turns 中第一条在全局轮号序列中的偏移（v2.13.3）。

        分卷移走旧轮后，_turns[0] 的真实轮号 = self._turns_base + 1。
        摘要块的轮号区间用真实轮号表述，保证长会话持续滚动摘要。
        """
        return max(0, int(getattr(self, "_turns_base", 0) or 0))

    def set_turns_base(self, base: int) -> None:
        """设置分卷基准轮（journal 分卷后由恢复/保存流程同步）。"""
        with self._lock:
            self._turns_base = max(0, int(base or 0))

    def _build_summary_text(self) -> str:
        with self._lock:
            if not self._turns or self.summary_interval <= 0:
                return ""
            base = self._real_turn_base()
            n = self._window_turns
            local_cutoff = len(self._turns) - n
            max_global = base + local_cutoff
            if local_cutoff < 1 or not self._summary_blocks:
                return ""
            per = self.summary_interval
            parts: list[str] = []
            for block_idx in range(1, (max_global + per - 1) // per + 1):
                text = self._summary_blocks.get(block_idx)
                if text:
                    parts.append(f"[§{(block_idx - 1) * per + 1}-{block_idx * per}] {text}")
            return "\n".join(parts)

    def maybe_summarize(self, interval: int, summarizer=None) -> None:
        """在轮次结束时检查并补齐窗口外摘要块（幂等，按块去重）。

        块索引 = 真实轮号对齐（含分卷基准）：分卷移走旧轮后，摘要仍
        按全局轮号推进，但只对内存中仍持有的 turns 生成内容；已移入
        分卷的区间用占位标记，避免误标"无内容"且不重复生成。
        """
        with self._lock:
            if interval <= 0:
                return
            self.summary_interval = interval
            base = self._real_turn_base()
            n = self._window_turns
            # 内存中已滚出窗口的轮数（仅内存 turns 参与内容生成）
            local_cutoff = len(self._turns) - n
            if local_cutoff < 1:
                return
            # 这些滚出窗口的轮在全局轮号里的上限 = base + local_cutoff
            max_global = base + local_cutoff
            # 覆盖到 max_global 的最后一个块（可能部分在内存内）
            latest_block = (max_global + interval - 1) // interval
            for block_idx in range(1, latest_block + 1):
                if block_idx in self._summary_blocks:
                    continue
                start_global = (block_idx - 1) * interval + 1
                end_global = min(block_idx * interval, max_global)
                # 与内存 turns 的交集（内存轮号范围 base+1 .. base+len）
                if end_global < base + 1 or start_global > base + local_cutoff:
                    # 区间完全在分卷内 / 超出内存：占位，不生成
                    self._summary_blocks[block_idx] = "（历史区间已移入分卷）"
                    continue
                lo_local = max(start_global, base + 1) - (base + 1)
                hi_local = max(0, end_global - (base + 1))
                hi_local = min(hi_local, len(self._turns))
                texts = self._turns[lo_local:hi_local]
                lines: list[str] = []
                for t in texts:
                    if t.failed:
                        continue
                    if (t.question or "").strip():
                        lines.append(f"A：{t.question.strip()}")
                    if (t.answer or "").strip():
                        lines.append(f"B：{t.answer.strip()}")
                raw = "\n".join(lines)
                if not raw.strip():
                    self._summary_blocks[block_idx] = "（本轮区间全部失败，无有效内容）"
                    continue
                if summarizer is not None:
                    try:
                        out = summarizer(raw)
                        if out and str(out).strip():
                            self._summary_blocks[block_idx] = str(out).strip()
                            continue
                    except Exception:
                        pass
                self._summary_blocks[block_idx] = self._local_summarize(raw)

    @staticmethod
    def _local_summarize(text: str) -> str:
        """本地抽取式摘要：取前 3 个非空句 + 最高频关键词。"""
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        preview = "；".join(lines[:3])[:240]
        words = re.findall(r"[\u4e00-\u9fa5]{2,4}", text)
        top = [w for w, _ in Counter(words).most_common(8) if len(w) >= 2]
        return f"要点：{preview}" + (f"；关键词：{'、'.join(top)}" if top else "")

    def default_instruction(self, speaker: Speaker) -> str:
        """默认本轮指令：第一轮与后续轮不同（按运行模式措辞）。

        对抗辩论：A 提问 / B 回答。
        头脑风暴：A 发散 / B 挑战。
        多人开发团队：A=业务需求方D 提/精化需求 / B=开发工程师E 落地实现。
        """
        with self._lock:
            is_first = not any(not t.failed for t in self._turns)
        devteam = self.mode is DebateMode.DEVTEAM
        brainstorm = self.mode is DebateMode.BRAINSTORM

        if speaker is Speaker.A:
            if devteam:
                if is_first:
                    return (
                        "请作为业务需求方 D，基于架构评测师 F 的技术基线，"
                        "提出第一个可验收的业务应用需求："
                        "明确需求描述、业务价值、验收标准（含用户故事/功能点/边界条件）。"
                        "直接输出需求内容，不要复述本条指令。"
                    )
                return (
                    "请作为业务需求方 D，基于架构评测师 F 对上一迭代的评估与指导，"
                    "提出下一迭代的新需求或对既有需求做细化修订："
                    "若 F 判定 needs_fix，先补充/澄清缺失的验收标准与边界条件；"
                    "若 F 判定 accept，则提出新的业务应用需求（严禁重复已提出的需求）。"
                    "直接输出需求内容，不要复述本条指令。"
                )
            if brainstorm:
                if is_first:
                    return (
                        "请作为发散方 A，围绕引导者 C 的开场任务，"
                        "大胆提出你的第一个新想法/新角度/候选方案。"
                        "要求具体、有原创性、可被讨论。直接输出内容，不要复述本条指令。"
                    )
                return (
                    "请作为发散方 A，基于双方已讨论的内容继续发散："
                    "提出新的视角、新的候选方案，或对 B 的挑战做出回应并补强想法。"
                    "禁止重复已经提过的想法。直接输出内容，不要复述本条指令。"
                )
            if is_first:
                return (
                    "请作为提问方，围绕本次辩题提出你的第一个问题或核心论点。"
                    "要求观点明确、有追问价值。直接输出内容，不要复述本条指令。"
                )
            return (
                "请针对对方刚才的回答，提出下一个问题或发起反驳。"
                "必须直接针对对方上一轮的具体观点，禁止重复你已经提过的内容。"
                "直接输出内容，不要复述本条指令。"
            )

        if devteam:
            if is_first:
                return (
                    "请作为开发工程师 E，针对业务需求方 D 提出的第一个需求："
                    "先给出简要技术方案（架构思路/技术选型），再输出可落地的代码实现，"
                    "并说明如何验证它满足验收标准。"
                    "直接输出设计与实现，不要复述本条指令。"
                )
            return (
                "请作为开发工程师 E，针对业务需求方 D 的最新需求与架构评测师 F 的评估："
                "若 F 判定 needs_fix，按 F 的指导修改代码（修复架构/性能/安全问题、补测试）；"
                "若 F 判定 accept，为新需求设计并实现新功能（或演进既有模块），"
                "保持架构一致、附验证方式。直接输出实现与修改说明，不要复述本条指令。"
            )
        if brainstorm:
            if is_first:
                return (
                    "请作为挑战方 B，针对 A 的第一个想法做出回应："
                    "先指出其亮点与可行性，再从风险、反例、边界条件等角度进行挑战，"
                    "并给出补强建议。直接输出内容，不要复述本条指令。"
                )
            return (
                "请作为挑战方 B，针对 A 的最新思路进行挑战与补强："
                "指出漏洞、反例、成本或伦理问题，或提出可执行的改进方向。"
                "禁止空洞附和。直接输出内容，不要复述本条指令。"
            )

        if is_first:
            return (
                "请作为回答方，针对本次辩题直接给出你的应答或反方立场。"
                "要求论证充分、逻辑清晰。直接输出内容，不要复述本条指令。"
            )
        return (
            "请回应对方刚才的提问，给出你的回答或反驳。"
            "必须直接针对对方上一轮的具体观点展开，禁止回避或复读。"
            "直接输出内容，不要复述本条指令。"
        )

    # -- 内部 --------------------------------------------------------------

    @staticmethod
    def _normalize(messages: list[ChatMessage]) -> list[ChatMessage]:
        """规范化消息序列，避免触发部分网关的严格校验。"""
        merged: list[ChatMessage] = []
        for msg in messages:
            content = (msg.content or "").strip()
            if not content:
                continue
            if merged and merged[-1].role == msg.role:
                merged[-1] = ChatMessage(
                    role=msg.role, content=merged[-1].content + "\n\n" + content
                )
            else:
                merged.append(ChatMessage(role=msg.role, content=content))

        if not merged:
            merged.append(ChatMessage(role="user", content="请继续。"))
        elif merged[-1].role != "user":
            merged.append(ChatMessage(role="user", content="请继续。"))
        return merged
