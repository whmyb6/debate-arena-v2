"""数据模型：说话人配置、对话轮次、评估记录、日志事件。

增强版（debate-arena-v2）相对 v1 的变更：
1. 在 A（提问方）、B（回答方）基础上新增 C（评估方/裁判）：
   - C 由独立的 SpeakerConfig 配置（base_url / model / prompt 可独立指定），
   - C 定期对 A/B 最新对话做「离题判定 + 前后逻辑一致性分析 + 推理链评估」，
   - C 的评估结果既注入 A/B 的下一轮上下文（提醒双方不要跑题），
     又写入长期记忆（Memory），构成系统的"外部监督"闭环。
2. JudgeRecord：保存一次 C 评估的完整结构化结果（离题判定、逻辑冲突清单、
   推理链评估、提醒文本、对记忆的更新），供界面展示与日志留痕。
3. 用户要求"长期记忆能力、不用考虑 Token 用量、上下文使用到最大"：
   因此 v2 默认把窗口与上下文预算调大（见 config.json），并引入 memory.py。

安全约定与 v1 完全一致：
- 任何含密钥字段导出时统一走 mask_secret()，绝不落盘明文；
- 模型通道统一为 OpenAI 兼容协议。
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


# --------------------------------------------------------------------------
# 脱敏
# --------------------------------------------------------------------------

def mask_secret(value: str | None) -> str:
    """把密钥脱敏为可安全落盘的字符串。"""
    if not value:
        return ""
    text = str(value)
    if len(text) <= 6:
        return "***"
    return f"{text[:3]}***{text[-2:]}"


# --------------------------------------------------------------------------
# 枚举
# --------------------------------------------------------------------------

class DebateMode(str, Enum):
    """运行模式：对抗辩论 / 头脑风暴 / 多人开发团队。"""

    DEBATE = "debate"        # 对抗辩论：A 提问 / B 回答 / C 评估裁判
    BRAINSTORM = "brainstorm"  # 头脑风暴：A 发散 / B 挑战 / C 引导出题+纠偏+总结
    DEVTEAM = "devteam"      # 多人开发团队：A(业务需求方D) 提需求 / B(开发工程师E)
                             #  写代码 / C(架构评测师F) 架构·性能·安全评估+指导，三人迭代永不停

    @property
    def label(self) -> str:
        return {
            DebateMode.DEBATE: "对抗辩论",
            DebateMode.BRAINSTORM: "头脑风暴",
            DebateMode.DEVTEAM: "多人开发团队",
        }[self]


class Speaker(str, Enum):
    """对话三方。"""

    A = "A"  # 提问方 / 发散方
    B = "B"  # 回答方 / 挑战方
    C = "C"  # 评估方 / 引导者

    @property
    def label(self) -> str:
        """默认称谓（辩论模式）。头脑风暴模式请用 SpeakerRole.label(speaker, mode)。"""
        return {
            Speaker.A: "提问方",
            Speaker.B: "回答方",
            Speaker.C: "评估方",
        }[self]

    @classmethod
    def combatants(cls) -> list["Speaker"]:
        """返回真正交锋的双方（A/B），不含第三方。"""
        return [cls.A, cls.B]


class SpeakerRole:
    """按运行模式给出 A/B/C 的角色称谓与说明（用于提示词/界面/日志）。

    读取时统一使用 label/description(speaker, mode)，避免各处硬编码。
    内部用字符串键，避免枚举定义顺序耦合。
    """

    _DEBATE = {
        "A": ("提问方", "提出尖锐问题与质询"),
        "B": ("回答方", "直接回应质询并论证立场"),
        "C": ("评估方", "判定跑题、分析逻辑、给出提醒"),
    }
    _BRAINSTORM = {
        "A": ("发散方", "大胆提出新想法、新角度、候选方案"),
        "B": ("挑战方", "从可行性、风险、漏洞等角度挑战并补强想法"),
        "C": ("引导者", "出题、纠偏、总结阶段成果、引导下一步"),
    }
    # 多人开发团队（devteam）：A→业务需求方D / B→开发工程师E / C→架构评测师F。
    # 三人按 D→E→F 循环迭代、永不停止：D 持续提出/精化业务需求与验收标准；
    # E 负责实现（含代码）；F 从架构、性能、安全、测试验证多维度评估并
    # 指导 D 提新需求、指导 E 修改代码——评估结论作为下一轮监督闭环注入。
    _DEVTEAM = {
        "A": ("业务需求方D", "提出新的业务应用需求、细化需求文档、明确验收标准"),
        "B": ("开发工程师E", "把需求落地为代码实现，遵循架构，保证功能正确可测试"),
        "C": ("架构评测师F", "从架构/性能/安全/功能测试验证多个维度评估实现并指导改进"),
    }
    _SCHEMA = {
        DebateMode.DEBATE: _DEBATE,
        DebateMode.BRAINSTORM: _BRAINSTORM,
        DebateMode.DEVTEAM: _DEVTEAM,
    }

    @staticmethod
    def label(speaker: "Speaker", mode: DebateMode = DebateMode.DEBATE) -> str:
        return SpeakerRole._SCHEMA[mode][speaker.value][0]

    @staticmethod
    def description(speaker: "Speaker", mode: DebateMode = DebateMode.DEBATE) -> str:
        return SpeakerRole._SCHEMA[mode][speaker.value][1]


class RunState(str, Enum):
    """编排状态机的全部状态。"""

    IDLE = "IDLE"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    ERROR = "ERROR"

    @property
    def label(self) -> str:
        return {
            RunState.IDLE: "空闲",
            RunState.RUNNING: "运行中",
            RunState.PAUSED: "已暂停",
            RunState.STOPPING: "停止中",
            RunState.STOPPED: "已停止",
            RunState.ERROR: "错误",
        }[self]


class StopMode(str, Enum):
    """停止模式。"""

    GRACEFUL = "graceful"
    IMMEDIATE = "immediate"

    @property
    def label(self) -> str:
        return "优雅停止" if self is StopMode.GRACEFUL else "立即停止"


class DriftVerdict(str, Enum):
    """C 的离题判定结论。"""

    ON_TOPIC = "on_topic"          # 未离题
    DRIFTING = "drifting"          # 正在漂移
    SEVERELY_OFF = "severely_off"  # 严重离题

    @property
    def label(self) -> str:
        return {
            DriftVerdict.ON_TOPIC: "未离题",
            DriftVerdict.DRIFTING: "轻度漂移",
            DriftVerdict.SEVERELY_OFF: "严重离题",
        }[self]


# --------------------------------------------------------------------------
# 模型通道配置
# --------------------------------------------------------------------------

@dataclass
class SpeakerConfig:
    """单个说话人所用的模型配置（OpenAI 兼容）。"""

    name: str = "A"
    label: str = "提问方"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    system_prompt: str = ""
    temperature: float = 0.7
    #: 默认给足预算：推理模型会把大量 token 花在 reasoning 字段上，
    #: 预算过小会导致 content 为 null（finish_reason=length）。
    max_tokens: int = 4096
    #: 客户端超时。网关 180s 硬断（upstream connect timeout after 180000ms），
    #: 客户端必须低于 180s 才能在网关断开前自行超时进入重试，
    #: 避免"等 300s + 网关 180s 断开 + 空等 120s"的时间浪费。
    timeout: float = 165.0
    #: 本角色注入的上下文预算上限（字符）。0 = 继承全局 context_budget_chars。
    #: 用于给"推理慢模型"（如 B 的 moma-vip-dsv4-flash）设置更小的上下文，
    #: 避免完整窗口历史让推理链超长，触发网关 180s 硬超时（v2 错误报告 P1 根治）。
    max_context_chars: int = 0
    #: 附加请求头，形如 {"X-Foo": "bar"}，用于特殊网关
    extra_headers: dict[str, str] = field(default_factory=dict)

    # -- 派生 --------------------------------------------------------------

    @property
    def chat_url(self) -> str:
        """规范化出真正的补全地址。"""
        raw = (self.base_url or "").strip().rstrip("/")
        if not raw:
            return ""
        if raw.endswith("/chat/completions"):
            return raw
        if raw.endswith("/v1"):
            return f"{raw}/chat/completions"
        return f"{raw}/v1/chat/completions"

    @property
    def models_url(self) -> str:
        """规范化出模型目录地址（GET {base_url}/models）。

        与 chat_url 规则对齐：显式 /chat/completions → 同级 models；
        /v1 结尾 → /v1/models；
        其他 → 补 /v1/models。供「刷新模型」下拉列表使用。
        """
        raw = (self.base_url or "").strip().rstrip("/")
        if not raw:
            return ""
        if raw.endswith("/chat/completions"):
            return raw.rsplit("/chat/completions", 1)[0] + "/models"
        if raw.endswith("/v1"):
            return f"{raw}/models"
        return f"{raw}/v1/models"

    def to_dict(self, *, mask: bool = True) -> dict[str, Any]:
        data = asdict(self)
        data["api_key"] = mask_secret(self.api_key) if mask else self.api_key
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SpeakerConfig":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        clean = {k: v for k, v in (data or {}).items() if k in known}
        return cls(**clean)


# --------------------------------------------------------------------------
# 会话配置
# --------------------------------------------------------------------------

@dataclass
class SessionConfig:
    """一次完整博弈会话的配置。"""

    topic: str = ""
    #: 运行模式：对抗辩论(debate) / 头脑风暴(brainstorm)
    mode: DebateMode = DebateMode.DEBATE
    speaker_a: SpeakerConfig = field(default_factory=lambda: SpeakerConfig(
        name="A", label="提问方",
    ))
    speaker_b: SpeakerConfig = field(default_factory=lambda: SpeakerConfig(
        name="B", label="回答方",
    ))
    speaker_c: SpeakerConfig = field(default_factory=lambda: SpeakerConfig(
        name="C", label="评估方",
    ))
    #: 滑动窗口保留的最近轮数
    window_turns: int = 30
    #: 上下文预算（字符数）：窗口内消息超限时从远向近裁剪；0 = 不启用
    #: 用户要求"上下文使用到最大"，故默认给很大的预算（见 config.json）。
    context_budget_chars: int = 240000
    #: 回锚间隔（轮）：每 N 轮在指令中重申辩题；0 = 不启用
    anchor_interval: int = 0
    #: 摘要间隔（轮）：每 N 轮对窗口外历史生成滚动摘要；0 = 不启用
    summary_interval: int = 50
    #: 评估间隔（轮）：每 N 轮调用一次评估方 C；0 = 不启用
    judge_interval: int = 5
    #: 停止模式
    stop_mode: StopMode = StopMode.GRACEFUL
    #: 单次调用失败的最大重试次数
    max_retries: int = 3
    #: 连续失败多少轮后自动暂停（空转保护，非长度限制）
    stall_pause_threshold: int = 5
    #: 自动暂停后每 N 秒检测一次后端链接，恢复后自动继续（0 = 不自动恢复）
    auto_recover_seconds: float = 180.0
    #: 是否保存原始响应全文到日志
    log_raw_response: bool = True
    #: 是否把长期记忆注入 A/B 的上下文（默认开）
    memory_enabled: bool = True
    #: A/B 长期记忆注入的字符预算（默认 6000）。控制 prompt 规模，
    #: 防止全量回溯导致推理模型触发网关 180s 超时（v2 错误报告 P1）。
    memory_budget_chars: int = 6000
    #: B 方（推理模型）失败时是否自动用 A 的快速模型临时顶替（P2 降级）
    b_fallback_enabled: bool = True
    #: C 判定"轻度漂移/严重离题"后是否强制注入回锚指令（默认开）
    c_anchor_enabled: bool = True
    #: 会话日志根目录（运行时字段，不持久化到 config.json）：
    #: 管理器多实例场景每个子任务传独立目录，避免并发会话日志互相干扰。
    #: 空字符串表示使用默认 logs/。
    log_root: str = ""

    # -- dev-team 模式专属 ---------------------------------------------------
    #: 多人开发团队：需求规格书的演进基线（把"业务需求"与"工程实现"解耦，
    #: 让 D 迭代需求时以规格书为锚点，防止口头需求漂移）。
    requirements_spec: str = ""
    #: dev-team 每轮验收门槛（F 判定通过后才能进入"下一迭代新需求"，
    #: 否则 E 继续修到通过；0 = 不设门槛，永续迭代新需求）。
    devteam_accept_interval: int = 3
    #: devteam 代码落盘开关（v2.14.0）：把 E 输出的代码块解析写入
    #: 会话目录 workspace/ 仓库并做本地 git 版本控制。
    code_sink_enabled: bool = True
    #: code_sink 自动提交开关（git add+commit，需本机 git 可用；
    #: 关闭时仅落盘不做版本控制）。
    code_sink_auto_commit: bool = True
    #: devteam 执行沙箱开关（v2.14.3）：每轮 E 输出落盘后，在 workspace
    #: 仓库内真实执行 py_compile + pytest + git，把"真实结果"回填 E 下一轮
    #: 与 F 判定——戳破"声称已实现/已测试"的虚假证据链。
    exec_sandbox_enabled: bool = True

    @property
    def is_devteam(self) -> bool:
        return self.mode is DebateMode.DEVTEAM

    @property
    def is_brainstorm(self) -> bool:
        return self.mode is DebateMode.BRAINSTORM

    def to_dict(self, *, mask: bool = True) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "mode": self.mode.value,
            "speaker_a": self.speaker_a.to_dict(mask=mask),
            "speaker_b": self.speaker_b.to_dict(mask=mask),
            "speaker_c": self.speaker_c.to_dict(mask=mask),
            "window_turns": self.window_turns,
            "context_budget_chars": self.context_budget_chars,
            "anchor_interval": self.anchor_interval,
            "summary_interval": self.summary_interval,
            "judge_interval": self.judge_interval,
            "stop_mode": self.stop_mode.value,
            "max_retries": self.max_retries,
            "stall_pause_threshold": self.stall_pause_threshold,
            "auto_recover_seconds": self.auto_recover_seconds,
            "log_raw_response": self.log_raw_response,
            "memory_enabled": self.memory_enabled,
            "memory_budget_chars": self.memory_budget_chars,
            "b_fallback_enabled": self.b_fallback_enabled,
            "c_anchor_enabled": self.c_anchor_enabled,
            "requirements_spec": self.requirements_spec,
            "devteam_accept_interval": self.devteam_accept_interval,
            "code_sink_enabled": self.code_sink_enabled,
            "code_sink_auto_commit": self.code_sink_auto_commit,
            "exec_sandbox_enabled": self.exec_sandbox_enabled,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SessionConfig":
        data = data or {}
        cfg = cls(topic=data.get("topic", ""))
        try:
            cfg.mode = DebateMode(data.get("mode", DebateMode.DEBATE.value))
        except ValueError:
            cfg.mode = DebateMode.DEBATE
        if isinstance(data.get("speaker_a"), dict):
            cfg.speaker_a = SpeakerConfig.from_dict(data["speaker_a"])
        if isinstance(data.get("speaker_b"), dict):
            cfg.speaker_b = SpeakerConfig.from_dict(data["speaker_b"])
        if isinstance(data.get("speaker_c"), dict):
            cfg.speaker_c = SpeakerConfig.from_dict(data["speaker_c"])
        cfg.window_turns = int(data.get("window_turns", cfg.window_turns))
        cfg.context_budget_chars = int(
            data.get("context_budget_chars", cfg.context_budget_chars)
        )
        cfg.anchor_interval = int(data.get("anchor_interval", cfg.anchor_interval))
        cfg.summary_interval = int(data.get("summary_interval", cfg.summary_interval))
        cfg.judge_interval = int(data.get("judge_interval", cfg.judge_interval))
        try:
            cfg.stop_mode = StopMode(data.get("stop_mode", cfg.stop_mode.value))
        except ValueError:
            pass
        cfg.max_retries = int(data.get("max_retries", cfg.max_retries))
        cfg.stall_pause_threshold = int(
            data.get("stall_pause_threshold", cfg.stall_pause_threshold)
        )
        cfg.auto_recover_seconds = float(
            data.get("auto_recover_seconds", cfg.auto_recover_seconds)
        )
        cfg.log_raw_response = bool(data.get("log_raw_response", True))
        cfg.memory_enabled = bool(data.get("memory_enabled", True))
        cfg.memory_budget_chars = int(
            data.get("memory_budget_chars", cfg.memory_budget_chars)
        )
        cfg.b_fallback_enabled = bool(data.get("b_fallback_enabled", True))
        cfg.c_anchor_enabled = bool(data.get("c_anchor_enabled", True))
        cfg.requirements_spec = str(data.get("requirements_spec", "") or "")
        cfg.devteam_accept_interval = int(
            data.get("devteam_accept_interval", cfg.devteam_accept_interval)
        )
        cfg.code_sink_enabled = bool(data.get("code_sink_enabled", True))
        cfg.code_sink_auto_commit = bool(
            data.get("code_sink_auto_commit", True)
        )
        cfg.exec_sandbox_enabled = bool(data.get("exec_sandbox_enabled", True))
        return cfg

    def get_speaker(self, speaker: Speaker) -> SpeakerConfig:
        return {
            Speaker.A: self.speaker_a,
            Speaker.B: self.speaker_b,
            Speaker.C: self.speaker_c,
        }[speaker]


# --------------------------------------------------------------------------
# 对话轮次与消息
# --------------------------------------------------------------------------

@dataclass
class Turn:
    """一轮对话：A 的提问 + B 的回答（C 的评估单独存于 JudgeRecord）。"""

    index: int
    question: str = ""
    answer: str = ""
    #: 本轮是否发生了调用失败
    failed: bool = False
    #: 失败原因（失败时非空）
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ChatMessage:
    """一条待发送给模型的消息。"""

    role: str
    content: str

    def to_dict(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


# --------------------------------------------------------------------------
# C 评估记录
# --------------------------------------------------------------------------

@dataclass
class JudgeRecord:
    """评估方 C 的一次完整评估结果。"""

    turn: int
    verdict: str = DriftVerdict.ON_TOPIC.value       # DriftVerdict.value
    reasons: list[str] = field(default_factory=list)  # 判定理由（离题证据）
    logic_conflicts: list[str] = field(default_factory=list)  # 逻辑冲突/前后不一
    chain_assessment: str = ""                        # 推理链整体评估
    reminder: str = ""                                # 给 A/B 的提醒（注入下一轮）
    memory_updates: list[str] = field(default_factory=list)  # 本次对长期记忆的更新
    status: str = "ok"
    error: str = ""
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).astimezone().isoformat()
    )

    @property
    def is_valid(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------
# 日志事件
# --------------------------------------------------------------------------

@dataclass
class LlmCallRecord:
    """一次模型调用的完整留痕记录。

    核心字段是 prompt_messages —— 发送给该模型的完整提示词（逐条 role+content）。
    这是本项目"可追溯"要求的落点，任何裁剪逻辑都不得影响它。
    """

    seq: int
    turn: int
    speaker: str
    endpoint: str
    model: str
    params: dict[str, Any]
    prompt_messages: list[dict[str, str]]
    response_text: str = ""
    response_raw: Any = None
    latency_ms: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    status: str = "ok"
    error: str = ""
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).astimezone().isoformat()
    )

    @property
    def prompt_full_text(self) -> str:
        """把完整提示词渲染为人类可读文本（用于 prompts/ 分档存档）。"""
        lines: list[str] = []
        for i, msg in enumerate(self.prompt_messages, 1):
            role = msg.get("role", "?")
            content = msg.get("content", "")
            lines.append(f"===== message[{i}] role={role} =====")
            lines.append(content if isinstance(content, str) else str(content))
            lines.append("")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------

def now_stamp() -> str:
    """本地时间戳，用于目录名。"""
    return time.strftime("%Y-%m-%d_%H-%M-%S")


def new_session_id() -> str:
    """生成会话 id：时间戳 + 毫秒，避免同一秒重复。"""
    return f"{now_stamp()}_{int(time.time() * 1000) % 1000:03d}"
