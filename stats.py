"""运行时统计（v2）：运行时长、轮次、token 累计、C 评估次数。

用户要求：界面显示累计 token 预算与运行时长（不设自动熔断）。
v2 增加评估方 C 的统计项（c_tokens / judgements）。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

_CHARS_PER_TOKEN = 1.6


def estimate_tokens(text: str) -> int:
    """按字符数粗略估算 token。仅作兜底。"""
    if not text:
        return 0
    return max(1, int(len(text) / _CHARS_PER_TOKEN))


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


@dataclass
class SpeakerUsage:
    """单个说话人的累计用量。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    failures: int = 0
    estimated: bool = False

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class RunStats:
    """整场运行的统计。线程安全（内部加锁）。"""

    started_at: float | None = None
    paused_accum: float = 0.0
    paused_since: float | None = None
    turns_completed: int = 0
    turns_failed: int = 0
    turns_interrupted: int = 0
    judgements: int = 0            # v2：C 评估完成次数
    a: SpeakerUsage = field(default_factory=SpeakerUsage)
    b: SpeakerUsage = field(default_factory=SpeakerUsage)
    c: SpeakerUsage = field(default_factory=SpeakerUsage)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def start(self) -> None:
        with self._lock:
            self.started_at = time.time()
            self.paused_accum = 0.0
            self.paused_since = None

    def mark_paused(self) -> None:
        with self._lock:
            if self.paused_since is None:
                self.paused_since = time.time()

    def mark_resumed(self) -> None:
        with self._lock:
            if self.paused_since is not None:
                self.paused_accum += time.time() - self.paused_since
                self.paused_since = None

    @property
    def elapsed_seconds(self) -> float:
        with self._lock:
            if self.started_at is None:
                return 0.0
            now = time.time()
            total = now - self.started_at - self.paused_accum
            if self.paused_since is not None:
                total -= now - self.paused_since
            return max(0.0, total)

    def record_call(
        self,
        speaker_key: str,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        estimated: bool = False,
        failed: bool = False,
    ) -> None:
        """记录一次模型调用。speaker_key 为 'a' / 'b' / 'c'。"""
        with self._lock:
            usage = {"a": self.a, "b": self.b, "c": self.c}.get(speaker_key)
            if usage is None:
                usage = self.c
            usage.calls += 1
            if failed:
                usage.failures += 1
                return
            usage.prompt_tokens += int(prompt_tokens)
            usage.completion_tokens += int(completion_tokens)
            if estimated:
                usage.estimated = True

    def record_turn(self, *, failed: bool = False) -> None:
        with self._lock:
            if failed:
                self.turns_failed += 1
            else:
                self.turns_completed += 1

    def record_interrupted(self) -> None:
        with self._lock:
            self.turns_interrupted += 1

    def record_judge(self) -> None:
        with self._lock:
            self.judgements += 1

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            total = self.a.total_tokens + self.b.total_tokens + self.c.total_tokens
            return {
                "elapsed": format_duration(self.elapsed_seconds),
                "elapsed_seconds": self.elapsed_seconds,
                "turns_completed": self.turns_completed,
                "turns_failed": self.turns_failed,
                "turns_interrupted": self.turns_interrupted,
                "judgements": self.judgements,
                "a_tokens": self.a.total_tokens,
                "b_tokens": self.b.total_tokens,
                "c_tokens": self.c.total_tokens,
                "total_tokens": total,
                "a_prompt": self.a.prompt_tokens,
                "a_completion": self.a.completion_tokens,
                "b_prompt": self.b.prompt_tokens,
                "b_completion": self.b.completion_tokens,
                "c_prompt": self.c.prompt_tokens,
                "c_completion": self.c.completion_tokens,
                "estimated": self.a.estimated or self.b.estimated or self.c.estimated,
            }
