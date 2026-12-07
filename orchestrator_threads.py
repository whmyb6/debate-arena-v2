"""编排器后台线程管理 mixin（A5：从 orchestrator.py 拆出的线程子模块）。

职责：
- C 评估异步线程（P2-15：B/C 并行）：_judge_if_due / _run_c_judge / _bind_c_stream；
- 历史摘要后台线程（方案A：摘要不阻塞主循环）：_maybe_summarize_async /
  _join_summary_thread / _async_summarizer_callable / _summarizer_callable；
- A2 硬超时看门狗：_bg_mark_started / _bg_check_watchdog。

拆分原则：
- 保持 Orchestrator 类公开接口完全不变（mixin 注入，调用方零改动）；
- 本模块只负责「线程生命周期 + 看门狗」，不持有对弈主循环逻辑；
- 所有方法通过 self 访问宿主 Orchestrator 的既有属性/方法。
"""

from __future__ import annotations

import threading
import time
from typing import Any

from llm_client import LlmClient
from models import ChatMessage, JudgeRecord, Speaker, SpeakerConfig


class OrchestratorThreadsMixin:
    """后台线程管理 mixin。宿主需具备：config / ctx / judicator /
    _summary_lock / _summary_thread / _summary_running / _bg_* 等。"""

    # ------------------------------------------------------------------
    # A2 后台线程硬超时看门狗
    # ------------------------------------------------------------------

    def _bg_mark_started(self, name: str) -> None:
        """登记后台线程启动时刻（A2 看门狗判定基准）。"""
        with self._bg_lock:
            self._bg_started_at[name] = time.monotonic()
            self._bg_abandoned.discard(name)

    def _bg_check_watchdog(self, name: str, thread: threading.Thread | None) -> bool:
        """检查指定后台线程是否超过硬超时；超时则记录并返回 True。

        返回 True 表示该线程已被判定为悬挂（调用方应放弃等待并继续）。
        只做日志与丢弃标记，不强制杀线程（daemon 线程随进程退出自然回收，
        防止在共享锁上误杀导致状态损坏）。
        """
        if thread is None or not thread.is_alive():
            with self._bg_lock:
                self._bg_started_at.pop(name, None)
            return False
        with self._bg_lock:
            started = self._bg_started_at.get(name)
        if started is None or name in self._bg_abandoned:
            return False
        # 线程存活但已运行超过硬超时：视为悬挂，日志留痕后放弃等待
        if time.monotonic() - started >= self._BG_HARD_TIMEOUT:
            with self._bg_lock:
                if name in self._bg_abandoned:
                    return True
                self._bg_abandoned.add(name)
            self._emit("log", {
                "message": (
                    f"后台线程「{name}」运行超过 {int(self._BG_HARD_TIMEOUT)}s "
                    "硬超时，已强制放弃等待（线程随进程回收，不影响主循环）。"
                )
            })
            return True
        return False

    # ------------------------------------------------------------------
    # C 评估异步线程（P2-15：B/C 并行）
    # ------------------------------------------------------------------

    def _judge_if_due(self, turn_index: int, force: bool = False) -> None:
        """按 judge_interval 调用评估方 C（失败不阻断）。

        force=True：忽略 judge_interval 强制评估（dev-team 模式每轮评估，
        保证 F 架构师的指导监督不中断）。

        P2-15：C 评估改为异步线程执行（与下一轮 A 的模型调用并行），
        每轮开头（_run_loop）会收敛上一轮线程，线程数恒 ≤1。
        """
        ji = int(self.config.judge_interval or 0)
        if not force and (ji <= 0 or turn_index % ji != 0):
            # 本轮不评估：清掉"上一轮线程"引用，避免 _run_loop 误 join
            self._judicator_thread = None
            return

        self._emit("calling", {"speaker": "C", "turn": turn_index,
                               "model": self.config.speaker_c.model})
        if self.is_brainstorm:
            label = "引导者"
            msg = f"第 {turn_index} 轮结束，请{label}做阶段性引导/监察…"
        elif self.is_devteam:
            label = "架构评测师F"
            msg = f"第 {turn_index} 轮完成，请{label}对需求与实现做架构/性能/安全评估并指导…"
        else:
            label = "评估方 C"
            msg = f"第 {turn_index} 轮结束，调用评估方 C 监察…"
        self._emit("log", {"message": msg})

        def on_record(record: JudgeRecord, messages, result) -> None:
            self._record_judge(record, messages, result, turn_index)

        self._judicator_thread = threading.Thread(
            target=lambda: self._run_c_judge(turn_index),
            name=f"judicator-c-turn{turn_index}",
            daemon=True,
        )
        self._bg_mark_started(self._judicator_thread.name)
        self._judicator_thread.start()

    def _bind_c_stream(self, turn_index: int | None) -> None:
        """绑定/解绑 C 的流式回调（judicator 在子线程里调用，返回主线程安全）。"""
        if turn_index is None:
            self.judicator.on_delta = None
            self.judicator.on_delta_restart = None
            return
        self.judicator.on_delta = lambda d: self._emit("stream_delta", {
            "speaker": Speaker.C.value, "turn": turn_index, "delta": d,
        })
        self.judicator.on_delta_restart = lambda: self._emit("stream_restart", {
            "speaker": Speaker.C.value, "turn": turn_index,
            "model": self.config.speaker_c.model,
        })

    def _run_c_judge(self, turn_index: int) -> None:
        """在子线程内执行 C 评估（流式回调绑定/解绑在调用前后）。

        方案A（P2-15 增强）：judge 使用 ctx.all_turns 的**快照副本**，
        避免并行时下一轮 A/B 推进把新内容混入本次评估输入——
        评估必须基于"第 N 轮结束瞬间"的对话状态，与下一轮 A 的
        模型调用是真正独立的并行任务。
        """
        snapshot = list(self.ctx.all_turns)
        self._bind_c_stream(turn_index)
        try:
            self.judicator.judge(
                snapshot,
                turn_index=turn_index,
                on_record=lambda r, m, res: self._record_judge(r, m, res, turn_index),
            )
        finally:
            self._bind_c_stream(None)

    # ------------------------------------------------------------------
    # 异步摘要（方案A：历史摘要与 A/B 对弈异步，避免轮次边界阻塞）
    # ------------------------------------------------------------------

    def _join_summary_thread(self, timeout: float = 0.05) -> bool:
        """短超时轮询等待后台摘要线程结束（幂等）。

        摘要线程通常远快于 A/B 模型调用：B 回答期间累积的缺失块
        在下一轮 A 调用尚未结束前就已补完，因此几乎不产生阻塞。
        仅当摘要恰好与 A 调用同时结束、又新产生缺失块时才会短暂等待。
        A2：超过硬超时返回 False（调用方决定是否放弃等待）。
        """
        with self._summary_lock:
            t = self._summary_thread
        if t is None or not t.is_alive():
            with self._summary_lock:
                if self._summary_thread is t:
                    self._summary_thread = None
            return True
        if self._bg_check_watchdog(t.name if t.name else "summary-background", t):
            with self._summary_lock:
                if self._summary_thread is t:
                    self._summary_thread = None
                    self._summary_running = False
            return False
        t.join(timeout=timeout)
        if not t.is_alive():
            with self._summary_lock:
                if self._summary_thread is t:
                    self._summary_thread = None
            return True
        return True

    def _maybe_summarize_async(self, interval: int) -> None:
        """检查并补齐窗口外摘要块；模型调用在后台线程执行，不阻塞主循环。

        与旧同步版（ctx.maybe_summarize with summarizer）的区别：
        - 主线程只做"有哪些缺失块"的轻量判定 + 本地兜底占位；
        - 真实模型摘要（_summarizer_callable）放到 _summary_thread；
        - 线程收敛由 _run_loop 每轮开头 _join_summary_thread(timeout=0.05) 完成。

        并发安全：_summary_blocks 的读写都通过 ctx._lock（RLock），
        线程间天然互斥；to_process 快照避免后台线程与主循环竞态重复。
        """
        with self._summary_lock:
            if interval <= 0 or self._summary_running:
                return
            self._summary_running = True

        def _worker() -> None:
            try:
                # 在后台线程内扫描缺失块并依次摘要（含模型调用）
                self.ctx.maybe_summarize(
                    interval=interval,
                    summarizer=self._async_summarizer_callable,
                )
            except Exception:
                pass
            finally:
                with self._summary_lock:
                    self._summary_running = False

        with self._summary_lock:
            if self._summary_thread is not None and self._summary_thread.is_alive():
                self._summary_running = False
                return
            self._summary_thread = threading.Thread(
                target=_worker, name="summary-background", daemon=True
            )
            self._bg_mark_started(self._summary_thread.name)
            self._summary_thread.start()

    def _maybe_checkpoint_async(self, interval: int) -> None:
        """长期记忆检查点（v2.13.3）：把窗口外历史压成滚动摘要。

        复用后台摘要线程（与 ctx.summary_blocks 同一调度位），
        但结果写入 self.memory 的 checkpoints（LongMemory.set_checkpoint），
        修复"检查点空置"缺陷 —— 长会话早期历史以摘要形式留存，
        不依赖全量 state.json 兜底。幂等：按块号去重。
        """
        mem = getattr(self, "memory", None)
        ctx = getattr(self, "ctx", None)
        if mem is None or ctx is None:
            return
        with self._summary_lock:
            if interval <= 0 or self._summary_running:
                return
            self._summary_running = True

        def _worker() -> None:
            try:
                with ctx._lock:
                    base = getattr(ctx, "_turns_base", 0) or 0
                    turns = list(ctx._turns)
                    n = ctx._window_turns
                    per = interval
                    local_cutoff = len(turns) - n
                    if local_cutoff < 1:
                        return
                    max_global = base + local_cutoff
                    latest = (max_global + per - 1) // per
                    needed = []
                    existing = {c.block_idx for c in mem.get_checkpoints()}
                    for block_idx in range(1, latest + 1):
                        if block_idx in existing:
                            continue
                        s_g = (block_idx - 1) * per + 1
                        e_g = min(block_idx * per, max_global)
                        if e_g < base + 1 or s_g > max_global:
                            continue  # 完全在分卷内，无内存数据
                        lo = max(s_g, base + 1) - (base + 1)
                        hi = max(0, e_g - (base + 1))
                        hi = min(hi, len(turns))
                        texts = turns[lo:hi]
                        lines = []
                        for t in texts:
                            if t.failed:
                                continue
                            if (t.question or "").strip():
                                lines.append(f"A：{t.question.strip()[:60]}")
                            if (t.answer or "").strip():
                                lines.append(f"B：{t.answer.strip()[:60]}")
                        raw = "\n".join(lines)
                        if not raw.strip():
                            continue
                        needed.append((block_idx, s_g, e_g, raw))
                # 已落盘的关键记忆（共识/冲突/提醒）是更可靠的摘要源，
                # 模型摘要失败时仍有本地占位，永不阻断主流程。
                for block_idx, s_g, e_g, raw in needed:
                    summary = self._async_summarizer_callable(
                        raw,
                        system_override=(
                            "你是软件开发团队的迭代综述助手。请把以下迭代区间"
                            "的对话压缩为 120 字以内的工程纪要：保留冻结契约、"
                            "验收标准、发现的缺陷与整改要求。只输出纪要正文。"
                        ),
                    )
                    if not summary:
                        summary = f"{len(raw)} 字迭代记录（区间 §{s_g}-{e_g}）"
                    mem.set_checkpoint(block_idx, f"{s_g}-{e_g}", summary)
            except Exception:
                pass
            finally:
                with self._summary_lock:
                    self._summary_running = False

        with self._summary_lock:
            if self._summary_thread is not None and self._summary_thread.is_alive():
                self._summary_running = False
                return
            self._summary_thread = threading.Thread(
                target=_worker, name="checkpoint-background", daemon=True
            )
            self._bg_mark_started(self._summary_thread.name)
            self._summary_thread.start()

    def _async_summarizer_callable(self, raw_text: str, *,
                                   system_override: str | None = None) -> str | None:
        """后台摘要线程内执行的模型摘要（慢调用，不碰主线程）。

        使用独立的 _summary_client（按 speaker_c 配置惰性创建），
        与 C 评估线程共享的网络端点独立连接，避免流式回调串台。
        模型名标记为 <c_model>(summary)，便于日志区分摘要调用。
        system_override：v2.13.3 checkpoint 摘要自定义 system prompt。
        """
        try:
            with self._summary_lock:
                if self._summary_client is None:
                    # 独立客户端：不绑定 judicator.on_delta，防止与评估线程串流
                    cfg = SpeakerConfig(
                        name="C",
                        label="评估方",
                        base_url=self.config.speaker_c.base_url,
                        api_key=self.config.speaker_c.api_key,
                        model=f"{self.config.speaker_c.model}(summary)",
                        system_prompt="",
                        temperature=0.35,
                        max_tokens=self.config.speaker_c.max_tokens,
                        timeout=self.config.speaker_c.timeout,
                        extra_headers=dict(self.config.speaker_c.extra_headers or {}),
                    )
                    self._summary_client = LlmClient(cfg)
            client = self._summary_client
            system = system_override or (
                "你是头脑风暴摘要助手。请把一段头脑风暴对话压缩为 200 字以内的"
                "阶段成果摘要，保留已产生的候选方案、新角度、双方认可的阶段性结论"
                "与尚未解决的分歧。只输出摘要正文。"
                if self.is_brainstorm
                else (
                    "你是对话摘要助手。请把一段辩论对话压缩为 150 字以内的"
                    "共识摘要，保留双方确立的核心立场、关键定义与分歧点。"
                    "只输出摘要正文。"
                )
            )
            result = client.chat(
                [
                    ChatMessage(role="system", content=system),
                    ChatMessage(role="user", content=raw_text),
                ],
                timeout=90.0,
            )
            # 摘要后台静默完成：不绑定 on_delta，流式增量自然无人消费，
            # 结果与普通调用同构。
            if result.ok and result.text.strip():
                return result.text.strip()
        except Exception:
            return None
        return None

    def _summarizer_callable(self, raw_text: str) -> str | None:
        """兼容旧同步调用路径（外部/测试可能仍直接传 summarizer）。"""
        return self._async_summarizer_callable(raw_text)
