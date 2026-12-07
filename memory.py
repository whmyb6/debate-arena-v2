"""长期记忆系统（v2 新增核心模块）。

职责：为评估方 C 与对弈双方 A/B 提供跨窗口的长期记忆，解决 v1 中
"窗口外内容被裁剪后，双方与监督者都只能看到最近几轮"导致的
主题漂移无察觉、前后逻辑矛盾无追溯问题。

记忆分层（全部线程安全，写入加锁）：
1. arguments（论点库）：按角色 + 主题键记录核心论点及其演变，
   例如 A 在某一分支上先后提出过哪些立场、是否有转折；
2. consensus（共识点）：双方已明示/默认接受的共识（C 提炼）；
3. conflicts（逻辑冲突）：C 发现的前后矛盾、偷换概念、循环论证等；
4. checkpoints（检查点摘要）：周期性把窗口外对话压成滚动摘要（兜底）。

对外两个视角：
- memory_for_judge()   ：给 C 评估用 —— 全量记忆 + 结构化映射；
- memory_for_speaker() ：给 A/B 注入上下文用 —— 按主题裁剪的最相关记忆，
  附加 C 最近一次提醒（reminder），在每一轮都起到"拉回主线"的作用。

用户要求"长期记忆能力、不用考虑 Token 用量、上下文使用到最大"：
- 记忆按主题键聚合，查询时把全部相关记忆返回（不做硬裁剪），
  由上层语境提示词明确区分优先级，避免信息丢失。
"""

from __future__ import annotations

import re
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from models import DebateMode, Speaker, Turn


# --------------------------------------------------------------------------
# 记忆条目模型
# --------------------------------------------------------------------------

@dataclass
class ArgumentEntry:
    """一个角色在某主题键下的论点，含演变历史。"""

    speaker: str                  # A / B
    topic_key: str                # 主题键（如"法律人格定义"）
    claim: str                    # 当前主张（最新版本）
    history: list[dict[str, Any]] = field(default_factory=list)  # [{turn, claim, note}]
    first_turn: int = 0
    last_turn: int = 0
    mentions: int = 0             # 出现次数（热力）

    def to_dict(self) -> dict[str, Any]:
        return {
            "speaker": self.speaker,
            "topic_key": self.topic_key,
            "claim": self.claim,
            "history": list(self.history),
            "first_turn": self.first_turn,
            "last_turn": self.last_turn,
            "mentions": self.mentions,
        }


@dataclass
class ConsensusEntry:
    """一条双方共识。"""

    topic_key: str
    statement: str
    turn: int
    to_dict = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic_key": self.topic_key,
            "statement": self.statement,
            "turn": self.turn,
        }


@dataclass
class ConflictEntry:
    """一条逻辑冲突记录（C 发现）。

    v2.13.3 增加解决闭环：resolved=True 表示该冲突已被 C 判定修复，
    注入视图时过滤，避免同一问题反复指摘、耗尽注意力预算。
    """

    speaker: str
    description: str
    turn: int
    severity: str = "medium"      # low / medium / high
    resolved: bool = False
    resolve_turn: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "speaker": self.speaker,
            "description": self.description,
            "turn": self.turn,
            "severity": self.severity,
            "resolved": self.resolved,
            "resolve_turn": self.resolve_turn,
        }


@dataclass
class Checkpoint:
    """窗口外历史的滚动摘要。"""

    block_idx: int
    turn_range: str
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_idx": self.block_idx,
            "turn_range": self.turn_range,
            "summary": self.summary,
        }


# --------------------------------------------------------------------------
# 长期记忆
# --------------------------------------------------------------------------

class LongMemory:
    """分层长期记忆。线程安全。"""

    #: 主题键提取时忽略的停用词
    _STOP = {
        "是否", "应当", "应该", "一个", "什么", "如何", "可以", "我们",
        "这个", "那个", "以及", "或者", "关于", "对于", "拥有", "享有",
        "问题", "不是", "不能", "也是", "就是", "所谓", "认为", "因为",
        "所以", "如果", "那么", "而言", "来说", "到底", "究竟", "根本",
        "最终", "实际", "其实", "同时", "另外", "并且", "但是", "而是",
        "进行", "通过", "根据", "按照", "作为", "成为", "存在", "属于",
    }

    def __init__(self, topic: str = "", *, mode: DebateMode | None = None) -> None:
        self._lock = threading.RLock()
        self.topic = topic or ""
        #: 运行模式（dev-team 时 C 的措辞用"架构评测师F指导"；None=旧版语义）
        self._mode: DebateMode | None = mode
        self._topic_keys: list[str] = self._extract_topic_keys(self.topic)
        # speaker -> topic_key -> ArgumentEntry
        self._arguments: dict[str, dict[str, ArgumentEntry]] = defaultdict(dict)
        # topic_key -> [ConsensusEntry]
        self._consensus: dict[str, list[ConsensusEntry]] = defaultdict(list)
        # 全部冲突（按时间序）
        self._conflicts: list[ConflictEntry] = []
        # 检查点摘要块 {block_idx: Checkpoint}
        self._checkpoints: dict[int, Checkpoint] = {}
        # C 最近一次提醒（注入 A/B 上下文的"监查手记"）
        self._last_reminder: str = ""
        self._last_reminder_turn: int = 0

    def set_mode(self, mode: DebateMode | None) -> None:
        """设置运行模式（影响 C 角色的措辞，如 dev-team 下为 F 架构师）。"""
        with self._lock:
            self._mode = mode

    def _c_role_label(self) -> str:
        """按模式返回第三方监督者措辞（dev-team=架构评测师F，brainstorm=引导者C）。"""
        mode = self._mode
        if mode is DebateMode.DEVTEAM:
            return "架构评测师F"
        if mode is DebateMode.BRAINSTORM:
            return "引导者C"
        return "评估方C"

    # -- 主题键 ------------------------------------------------------------

    @classmethod
    def _extract_topic_keys(cls, topic: str) -> list[str]:
        """从辩题中提取主题键（≥3 字的连续中文短语，去停用词、去子串重复）。

        v2.13.3：弃用 2 字 bigram —— 中文 bigram 会把「开发全新的AI智能体
        应用系统」切出「体应/全新/发全」等无语义碎片，污染 _match_topic_key
        匹配与漂移判定、挤占 64 条键上限。改为提取长度 ≥3 的连续中文字段，
        并剔除停用词与纯通用词，保留短语级键（如「分层架构」「Agent编排」）。
        """
        if not topic:
            return []
        text = topic.strip()
        segments: list[str] = re.findall(r"[\u4e00-\u9fa5]{3,}", text)
        ranked: list[str] = []
        seen: set[str] = set()
        # 按出现次序去重（保持原顺序，优先完整短语；子串重复只留较长的）
        for seg in segments:
            if not seg or len(seg) < 3:
                continue
            if any(stop in seg for stop in cls._STOP):
                continue
            if any(seg in s for s in seen) or any(s in seg for s in seen):
                continue
            seen.add(seg)
            ranked.append(seg)
        return ranked or ([text[:6]] if text else [])

    @property
    def topic_keys(self) -> list[str]:
        with self._lock:
            return list(self._topic_keys)

    @classmethod
    def _is_valid_topic_key(cls, key: str) -> bool:
        """主题键合法性校验（v2.13.3 新增）。

        拒绝三类无效键，避免污染匹配与漂移判定：
        1. 纯 2 字中文 bigram（如「体应/全新/发全」——无语义碎片）；
        2. 纯英数但过短（长度 < 3，如 "AI" 级碎片）；
        3. 空 / 空白键。
        """
        key = (key or "").strip()
        if not key or len(key) < 2:
            return False
        # 中文 2 字 bigram：仅当它是已知概念词才保留（白名单式太脆，
        # 直接拒绝全部纯 2 字中文 —— 语义键应由 C 提供 ≥3 字短语/术语）。
        if re.fullmatch(r"[\u4e00-\u9fa5]{2}", key):
            return False
        # 纯数字/符号
        if not re.search(r"[\u4e00-\u9fa5A-Za-z]", key):
            return False
        return True

    def register_topic_keys(self, keys: list[str]) -> None:
        """C 提炼出新的主题键后追加（合法性过滤、子串去重、限量）。"""
        with self._lock:
            for k in keys:
                k = (k or "").strip()
                if not self._is_valid_topic_key(k):
                    continue
                # 子串去重：与既有键是子串/父串关系时，只保留较长的那个；
                # 完全相同则跳过（幂等）。
                matched = False
                for i, exist in enumerate(self._topic_keys):
                    if k == exist:
                        matched = True
                        break
                    if k in exist or exist in k:
                        matched = True
                        if len(k) > len(exist):
                            self._topic_keys[i] = k  # 新键更长，替换旧键
                        break
                if not matched:
                    self._topic_keys.append(k)
            self._topic_keys = self._topic_keys[:64]

    # -- 论点记录 ----------------------------------------------------------

    def record_argument(
        self,
        speaker: str,
        claim: str,
        turn: int,
        topic_key: str | None = None,
        *,
        note: str = "",
    ) -> None:
        """记录/更新某角色的一条论点。

        若 claim 与已存论点同名主题键下 20 字内不相似，则追加为新论点；
        若相似则视为同一论点的重申（更新 last_turn / mentions）。
        """
        if not claim or not claim.strip():
            return
        with self._lock:
            key = topic_key or self._match_topic_key(claim)
            sp = speaker.strip().upper()
            entry = self._arguments[sp].get(key)
            claim_clean = claim.strip()
            if entry is None:
                entry = ArgumentEntry(
                    speaker=sp, topic_key=key, claim=claim_clean,
                    first_turn=turn, last_turn=turn, mentions=1,
                )
                self._arguments[sp][key] = entry
                return
            # 相似度判断：若旧主张是新主张的子串或编辑距离很小，视为重申
            if self._similar(entry.claim, claim_clean):
                entry.mentions += 1
                entry.last_turn = turn
                return
            # 否则是演变：旧观点 → 新观点
            entry.history.append({
                "turn": turn,
                "claim": claim_clean,
                "note": note,
            })
            entry.claim = claim_clean
            entry.last_turn = turn
            entry.mentions += 1

    @staticmethod
    def _similar(a: str, b: str, window: int = 24) -> bool:
        """粗略相似度：公共子串占比。"""
        if not a or not b:
            return False
        short, long = (a, b) if len(a) <= len(b) else (b, a)
        # 取短串的每 6 字片段，看是否命中长串
        hits = 0
        total = max(1, len(short) - 5)
        for i in range(0, max(1, len(short) - 5), 6):
            seg = short[i : i + 6]
            if seg in long:
                hits += 1
        return hits / total >= 0.5

    # -- 共识与冲突 --------------------------------------------------------

    def add_consensus(self, statement: str, turn: int, topic_key: str | None = None) -> None:
        if not statement or not statement.strip():
            return
        with self._lock:
            key = topic_key or self._match_topic_key(statement)
            self._consensus[key].append(
                ConsensusEntry(topic_key=key, statement=statement.strip(), turn=turn)
            )
            # 每条共识只保留最近 20 条，防止无限膨胀
            if len(self._consensus[key]) > 20:
                self._consensus[key] = self._consensus[key][-20:]

    def add_conflict(
        self, speaker: str, description: str, turn: int, severity: str = "medium"
    ) -> None:
        if not description or not description.strip():
            return
        with self._lock:
            self._conflicts.append(ConflictEntry(
                speaker=speaker.strip().upper(),
                description=description.strip(),
                turn=turn,
                severity=severity,
            ))
            if len(self._conflicts) > 200:
                self._conflicts = self._conflicts[-200:]

    def mark_conflict_resolved(
        self,
        *,
        speaker: str | None = None,
        keyword: str = "",
        resolved: bool = True,
        resolve_turn: int = 0,
    ) -> int:
        """把匹配的冲突标记为已解决（v2.13.3 冲突闭环）。

        匹配规则：未解决冲突中，speaker 相同（若指定）且 description 包含
        keyword（若指定）。任一条件为空则不参与过滤 —— 未指定 keyword 时
        标记该 speaker 全部未解决冲突。返回被标记条数。
        调用时机：C 判定某类问题已修复后（如 F 确认 E 的 CI 证据链闭环）。
        """
        with self._lock:
            n = 0
            for c in self._conflicts:
                if c.resolved:
                    continue
                if speaker and c.speaker != speaker.strip().upper():
                    continue
                if keyword and keyword not in c.description:
                    continue
                c.resolved = bool(resolved)
                if resolved:
                    c.resolve_turn = int(resolve_turn or c.resolve_turn)
                n += 1
            return n

    # -- 检查点摘要 --------------------------------------------------------

    def set_checkpoint(self, block_idx: int, turn_range: str, summary: str) -> None:
        with self._lock:
            self._checkpoints[block_idx] = Checkpoint(
                block_idx=block_idx, turn_range=turn_range, summary=summary
            )

    # -- C 提醒 ------------------------------------------------------------

    def set_reminder(self, reminder: str, turn: int) -> None:
        with self._lock:
            self._last_reminder = (reminder or "").strip()
            self._last_reminder_turn = turn

    @property
    def last_reminder(self) -> str:
        with self._lock:
            return self._last_reminder

    @property
    def last_reminder_turn(self) -> int:
        with self._lock:
            return self._last_reminder_turn

    # -- 查询 --------------------------------------------------------------

    def _match_topic_key(self, text: str) -> str:
        """把一段文本归入最匹配的主题键；无匹配则归入"综合"。"""
        for key in self._topic_keys:
            if key and (key in text or _overlap(key, text)):
                return key
        return "综合"

    def get_arguments(self, speaker: str | None = None) -> list[ArgumentEntry]:
        """返回按热力降序的全部/某人论点。"""
        with self._lock:
            args: list[ArgumentEntry] = []
            for sp, tab in self._arguments.items():
                if speaker is not None and sp != speaker.strip().upper():
                    continue
                args.extend(tab.values())
            args.sort(key=lambda e: (-e.mentions, e.last_turn))
            return args

    def get_consensus(self, limit: int = 10) -> list[ConsensusEntry]:
        with self._lock:
            out: list[ConsensusEntry] = []
            for lst in self._consensus.values():
                out.extend(lst)
            out.sort(key=lambda e: -e.turn)
            return out[:limit]

    def get_conflicts(self, limit: int = 12, *, include_resolved: bool = False) -> list[ConflictEntry]:
        """返回最近的未解决冲突（默认排除已解决的）。

        v2.13.3：冲突解决闭环 —— 已解决的冲突不再注入上下文，
        避免「同一问题反复指摘」耗尽双方注意力；audit 场景可用
        include_resolved=True 查看全量。
        """
        with self._lock:
            pool = self._conflicts if include_resolved else [
                c for c in self._conflicts if not c.resolved
            ]
            return list(pool[-limit:])

    def get_checkpoints(self) -> list[Checkpoint]:
        with self._lock:
            return sorted(self._checkpoints.values(), key=lambda c: c.block_idx)

    # -- 记忆视图（供提示词构造） ------------------------------------------

    def memory_for_judge(self, recent_turns: list[dict[str, Any]], turn: int) -> str:
        """给评估方 C 的完整记忆视图（不裁剪，最大上下文）。

        recent_turns: 最近几轮的 {speaker, text} 列表。
        """
        with self._lock:
            lines: list[str] = []
            # 1) 检查点摘要（最远的历史）
            cps = self.get_checkpoints()
            if cps:
                lines.append("【窗口外历史摘要（检查点）】")
                for cp in cps:
                    lines.append(f"- 第{cp.turn_range}轮：{cp.summary}")
                lines.append("")
            # 2) 双方论点演变
            args = self.get_arguments()
            if args:
                lines.append("【双方论点库（按热度排序，含演变）】")
                for a in args[:24]:
                    tail = ""
                    if a.history:
                        rev = " → ".join(h["claim"][:40] for h in a.history[-3:])
                        tail = f" | 演变: {rev}"
                    lines.append(
                        f"- {a.speaker}@{a.topic_key}（提及{a.mentions}次，"
                        f"第{a.first_turn}-{a.last_turn}轮）：{a.claim[:120]}{tail}"
                    )
                lines.append("")
            # 3) 共识
            cons = self.get_consensus(8)
            if cons:
                lines.append("【双方共识点】")
                for c in cons:
                    lines.append(f"- 第{c.turn}轮：{c.statement[:100]}")
                lines.append("")
            # 4) 已知逻辑冲突（历史欠账）
            conf = self.get_conflicts(10)
            if conf:
                lines.append("【历史逻辑冲突记录（此前已指出）】")
                for c in conf:
                    lines.append(f"- 第{c.turn}轮 {c.speaker}：{c.description[:100]}")
                lines.append("")
            return "\n".join(lines)

    def memory_for_speaker(self, speaker: Speaker, turn: int, *,
                           budget_chars: int = 6000) -> str:
        """给 A/B 注入上下文的相关记忆 + C 最近提醒。

        只挑选与当前话题相关的论点（避免 A/B 上下文被无关历史淹没），
        但量级放宽 —— 用户要求上下文用满，因此保留最多 16 条论点。

        修复 v2 错误报告 P1（502 根因之一）：
        长期记忆全量回溯会把 B 的 prompt 从数百字符推到 1.6 万字符，
        推理模型生成时长随之概率性突破网关 180s 硬超时。本方法现在按
        budget_chars（默认 6000 字符）对注入体做预算裁剪 —— 优先保留
        C 监查提醒与共识，论点库按热度取前缀并截断 claim，冲突限量，
        确保 A/B 上下文规模稳定可控。
        """
        with self._lock:
            parts: list[str] = []

            # 1) 论点回溯（最高优先级考虑截断但不丢弃：按热度取前 N 条）
            args = self.get_arguments(speaker.value)
            if args:
                arg_lines = [f"【{speaker.label}{speaker.value}的长期产出回溯】"]
                for a in args[:14]:
                    arg_lines.append(
                        f"- 主题'{a.topic_key}'（第{a.first_turn}轮起的立场）："
                        f"{a.claim[:80]}"
                    )
                parts.append("\n".join(arg_lines))

            # 2) 共识（他方不应推翻）—— 保持语义完整，限量
            cons = self.get_consensus(4)
            if cons:
                cons_lines = ["【已确立的共识（他方不应推翻）】"]
                for c in cons:
                    cons_lines.append(f"- 第{c.turn}轮：{c.statement[:60]}")
                parts.append("\n".join(cons_lines))

            # 3) 历史逻辑冲突 —— 限量
            cerr = self.get_conflicts(4)
            if cerr:
                conf_lines = [f"【{self._c_role_label()}指出的历史工程/逻辑问题（避免重犯）】"]
                for c in cerr:
                    conf_lines.append(f"- 第{c.turn}轮 {c.speaker}：{c.description[:60]}")
                parts.append("\n".join(conf_lines))

            # 4) C 监查提醒 —— 最高优先级，绝不截断（含/不含取决于预算）
            reminder = ""
            if self._last_reminder:
                reminder = (
                    f"【{self._c_role_label()}监查提醒（第{self._last_reminder_turn}轮）】"
                    f"{self._last_reminder}"
                )

            # 预算裁剪：先拼装论点 + 共识 + 冲突，若超预算则逐步截断，
            # 终保 C 提醒完整（它是下一轮动作的关键指导）。
            base = "\n\n".join(parts)
            budget = max(1000, int(budget_chars or 0))
            if reminder:
                if len(base) + len(reminder) + 2 <= budget:
                    return f"{base}\n\n{reminder}"
                # 预算不足：压缩各段，优先保留提醒
                if len(reminder) + 2 <= budget:
                    head = base[: max(400, budget - len(reminder) - 20)] + "…"
                    return f"{head}\n\n{reminder}"
                # 极端情况：提醒本身都超预算，截断提醒
                return f"{reminder[: max(200, budget - 2)]}…" if len(reminder) > budget else reminder
            if len(base) <= budget:
                return base
            return base[: budget - 3] + "…"

    # -- 快照 --------------------------------------------------------------

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "arguments": sum(len(t) for t in self._arguments.values()),
                "consensus": sum(len(v) for v in self._consensus.values()),
                "conflicts": len(self._conflicts),
                "checkpoints": len(self._checkpoints),
            }

    def export(self) -> dict[str, Any]:
        """导出全量记忆（审计用）。"""
        with self._lock:
            return {
                "topic": self.topic,
                "topic_keys": list(self._topic_keys),
                "arguments": [a.to_dict() for a in self.get_arguments()],
                "consensus": [c.to_dict() for c in self.get_consensus(200)],
                "conflicts": [c.to_dict() for c in self._conflicts],
                "checkpoints": [c.to_dict() for c in self.get_checkpoints()],
                "last_reminder": self._last_reminder,
                "last_reminder_turn": self._last_reminder_turn,
            }

    def restore(self, data: dict[str, Any]) -> None:
        """从 export() 结果重建记忆对象（v2.6.0 断点恢复用）。"""
        with self._lock:
            self.topic = str(data.get("topic") or "")
            keys = data.get("topic_keys") or []
            # v2.13.3：恢复时过滤历史遗留的无效键（2 字 bigram 垃圾碎片）
            self._topic_keys = [str(k) for k in keys
                                if self._is_valid_topic_key(str(k))][:64]

            self._arguments = defaultdict(dict)
            for a in data.get("arguments") or []:
                try:
                    entry = ArgumentEntry(
                        speaker=str(a.get("speaker", "")).upper(),
                        topic_key=str(a.get("topic_key", "综合")),
                        claim=str(a.get("claim", "")),
                        history=list(a.get("history") or []),
                        first_turn=int(a.get("first_turn", 0)),
                        last_turn=int(a.get("last_turn", 0)),
                        mentions=int(a.get("mentions", 0)),
                    )
                    if entry.speaker and entry.claim:
                        self._arguments[entry.speaker][entry.topic_key] = entry
                except (TypeError, ValueError):
                    pass

            self._consensus = defaultdict(list)
            for c in data.get("consensus") or []:
                try:
                    self._consensus[str(c.get("topic_key", "综合"))].append(
                        ConsensusEntry(
                            topic_key=str(c.get("topic_key", "综合")),
                            statement=str(c.get("statement", "")),
                            turn=int(c.get("turn", 0)),
                        )
                    )
                except (TypeError, ValueError):
                    pass

            self._conflicts = []
            for c in data.get("conflicts") or []:
                try:
                    self._conflicts.append(
                        ConflictEntry(
                            speaker=str(c.get("speaker", "")),
                            description=str(c.get("description", "")),
                            turn=int(c.get("turn", 0)),
                            severity=str(c.get("severity", "medium")),
                            resolved=bool(c.get("resolved", False)),
                            resolve_turn=int(c.get("resolve_turn", 0) or 0),
                        )
                    )
                except (TypeError, ValueError):
                    pass

            self._checkpoints = {}
            for c in data.get("checkpoints") or []:
                try:
                    cp = Checkpoint(
                        block_idx=int(c.get("block_idx", 0)),
                        turn_range=str(c.get("turn_range", "")),
                        summary=str(c.get("summary", "")),
                    )
                    if cp.summary:
                        self._checkpoints[cp.block_idx] = cp
                except (TypeError, ValueError):
                    pass

            self._last_reminder = str(data.get("last_reminder") or "")
            self._last_reminder_turn = int(data.get("last_reminder_turn") or 0)


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------

def _overlap(key: str, text: str) -> bool:
    """判断主题键与文本是否有至少一个 2 字片段重叠。"""
    if not key or not text:
        return False
    for i in range(max(1, len(key) - 1)):
        seg = key[i : i + 2]
        if seg and seg in text:
            return True
    return False


def collect_recent_turns(turns: list[Turn], n: int = 6) -> list[dict[str, Any]]:
    """把最近 n 轮 Turn 转成 {speaker, text} 序列（用于评估方）。"""
    out: list[dict[str, Any]] = []
    for t in turns[-n:]:
        if t.failed:
            continue
        if t.question and t.question.strip():
            out.append({"speaker": "A", "text": t.question.strip()})
        if t.answer and t.answer.strip():
            out.append({"speaker": "B", "text": t.answer.strip()})
    return out
