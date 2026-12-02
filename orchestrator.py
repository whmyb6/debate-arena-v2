"""对话编排（v2）：A 提问 → B 回答 →（每 judge_interval 轮）C 评估。

相对 v1 的增强：
1. 每轮仍是 A → B 无限循环；每 judge_interval 轮在 B 回答完成后调用
   评估方 C，对最近 6 轮做"离题判定 + 逻辑一致性分析 + 推理链评估"；
2. C 的评估结果：
   - 写入 logger（judge 事件 + transcript 小节）；
   - 更新 LongMemory（论点/共识/冲突/主题键）；
   - 把 reminder 注入 Context._c_reminder，下一轮 A/B 的指令中自动附带；
   - verdict 为 drifting / severely_off 时，下一轮强制回锚（c_anchor_enabled）。
3. C 调用失败绝不阻断主流程（降级为本地启发式判定）。
4. 空内容修复：调用成功但正文为空时（如某些推理模型只返回 reasoning），
   会如实记录并做重试，而不是把占位符写进对话历史。

线程模型与 v1 一致：run() 在后台线程执行；所有对外通知经 on_event 回调发回。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from config import LOG_DIR, save_config
from context import ConversationContext
from journal import Journal, create_session_dir
from judicator import Judicator
from llm_client import LlmClient
from memory import LongMemory
from models import (
    ChatMessage,
    DebateMode,
    DriftVerdict,
    JudgeRecord,
    LlmCallRecord,
    RunState,
    SessionConfig,
    Speaker,
    SpeakerConfig,
    StopMode,
    Turn,
    new_session_id,
)
from stats import RunStats, estimate_tokens


#: 事件回调签名：(event_type: str, payload: dict) -> None
EventCallback = Callable[[str, dict[str, Any]], None]


class Orchestrator:
    """驱动 A/B 无限对弈 + C 定期监督。"""

    def __init__(
        self,
        config: SessionConfig,
        *,
        on_event: EventCallback | None = None,
        log_root: Path | None = None,
    ) -> None:
        self.config = config
        self.on_event = on_event or (lambda *_: None)
        self.log_root = Path(log_root or LOG_DIR)

        self.ctx = ConversationContext(window_turns=config.window_turns)
        self.ctx.set_context_budget(config.context_budget_chars)
        self.ctx.set_memory_budget_chars(config.memory_budget_chars)
        self.ctx.set_anchor_interval(config.anchor_interval)
        self.ctx.set_summary_interval(config.summary_interval)
        self.ctx.set_c_anchor_enabled(config.c_anchor_enabled)
        self.ctx.set_mode(config.mode)
        self.stats = RunStats()

        # 长期记忆（v2 核心）
        self.memory = LongMemory(topic=config.topic)
        self.ctx.set_memory(self.memory)
        self.ctx.set_topic(config.topic)

        self.client_a = LlmClient(config.speaker_a)
        self.client_b = LlmClient(config.speaker_b)
        #: 客户端字典（v2 评估 P2-16）：_invoke 统一走字典取值，
        #: 新增角色 D 只需在 __init__ 注册一行，无需改 _invoke 分支。
        #: client_a / client_b 保留为兼容属性（测试会直接替换）。
        self._clients: dict[Speaker, LlmClient] = {
            Speaker.A: self.client_a,
            Speaker.B: self.client_b,
        }
        self.judicator = Judicator(
            config,
            self.memory,
            on_log=lambda **kw: self._emit("log", kw),
        )

        self.session_id = new_session_id()
        self.session_dir = create_session_dir(self.log_root, self.session_id)
        try:
            self.journal = Journal(self.session_dir, config)
        except OSError as exc:
            # 日志目录/文件创建失败（磁盘满、权限不足等）——
            # v2 评估 P0-3：把底层 I/O 错误翻译为可读信息后上抛，
            # 由 GUI 层提示用户，而不是让原始回溯裸奔。
            raise OSError(
                f"无法在日志目录创建会话文件（{self.session_dir}）：{exc}\n"
                "请检查磁盘空间与目录写权限后重试。"
            ) from exc

        self._state = RunState.IDLE
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._immediate_event = threading.Event()
        self._pause_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._consecutive_failures = 0
        self._judgement_count = 0
        # A2：C 评估/摘要等后台线程的单次硬超时（秒）。单次模型调用默认 120s
        # 超时、网关双阶段 180s 上限，但重试串行叠加/流死亡可能让线程悬挂更久；
        # 看门狗超过该时间即强制放弃，保证会话侧线程恒可收敛、不堆积。
        self._BG_HARD_TIMEOUT = 480.0
        # A2：后台线程启动时刻登记表（线程名 → 启动时间戳），供看门狗判定。
        self._bg_started_at: dict[str, float] = {}
        # A2：记录被看门狗强制放弃过的线程名（避免同一线程重复记日志刷屏）
        self._bg_abandoned: set[str] = set()
        # A2：后台线程登记表并发访问锁
        self._bg_lock = threading.Lock()
        #: 是否为"连续失败自动暂停"（True）而非用户手动暂停（False）。
        #: 仅自动暂停才启用"每隔 N 秒检测链接、恢复后自动继续"。
        self._auto_pause = False
        #: 自动暂停后的链接检测时间戳（用于每隔 auto_recover_seconds 探测一次）
        self._recover_check_at = 0.0
        #: 上一轮异步启动的 C 评估线程（P2-15：B/C 并行）
        self._judicator_thread: threading.Thread | None = None
        #: 后台摘要线程（方案A：历史摘要与 A/B 对弈异步，避免第 N 轮边界阻塞）
        self._summary_thread: threading.Thread | None = None
        #: summary 线程专用客户端（独立于 judicator.client，避免流式回调串台）
        #: 惰性创建：仅当摘要线程需要真实调用时实例化。
        self._summary_client: LlmClient | None = None
        #: 摘要线程当前是否正在运行（防止并发重复摘要同一块）
        self._summary_running = False
        self._summary_lock = threading.Lock()

    # -- 状态 --------------------------------------------------------------

    @property
    def is_brainstorm(self) -> bool:
        """是否为头脑风暴模式。"""
        return self.config.mode is DebateMode.BRAINSTORM

    @property
    def state(self) -> RunState:
        with self._state_lock:
            return self._state

    def _set_state(self, state: RunState) -> None:
        with self._state_lock:
            self._state = state
        self._emit("state", {"state": state.value, "label": state.label})

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        try:
            self.on_event(event_type, payload)
        except Exception:
            pass

    # -- 控制 --------------------------------------------------------------

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return False
        self._stop_event.clear()
        self._immediate_event.clear()
        self._pause_event.clear()
        self._consecutive_failures = 0
        self._auto_pause = False
        self._recover_check_at = 0.0
        # v2.6.0：断点恢复场景严禁重置统计（restore 已把 started_at 前移
        # 以续算已运行时长）；仅全新会话才初始化统计。
        if self.stats.started_at is None:
            self.stats.start()
        self._thread = threading.Thread(
            target=self._run_loop, name="debate-orchestrator-v2", daemon=True
        )
        self._thread.start()
        return True

    def stop(self, *, immediate: bool = False) -> None:
        self._emit("log", {"message": f"收到停止指令（{'立即' if immediate else '优雅'}）"})
        self.journal.log_event(
            "stop_requested", mode="immediate" if immediate else "graceful"
        )
        self._stop_event.set()
        if immediate:
            self._immediate_event.set()
        self._pause_event.clear()
        if self._thread is None or not self._thread.is_alive():
            self._set_state(RunState.STOPPED)

    def pause(self) -> None:
        if self.state is RunState.RUNNING:
            self._auto_pause = False  # 用户手动暂停 → 不自动恢复
            self._pause_event.set()
            self.stats.mark_paused()
            self._set_state(RunState.PAUSED)
            self.journal.log_event("paused")

    def resume(self) -> None:
        if self.state is RunState.PAUSED:
            self._auto_pause = False  # 用户手动恢复 → 关闭自动恢复标记
            self._pause_event.clear()
            self.stats.mark_resumed()
            self._set_state(RunState.RUNNING)
            self.journal.log_event("resumed")

    # -- 运行中热更新 ------------------------------------------------------

    def update_window_turns(self, window_turns: int) -> int:
        value = self.ctx.update_window_turns(window_turns)
        self.config.window_turns = value
        self.journal.log_event("config_hot_updated", field="window_turns", value=value)
        self._emit("log", {"message": f"滑动窗口已热更新为 {value} 轮（运行中生效）"})
        self._persist_config()
        return value

    def update_context_budget(self, budget_chars: int) -> None:
        self.ctx.set_context_budget(budget_chars)
        self.config.context_budget_chars = budget_chars
        self.journal.log_event("config_hot_updated", field="context_budget_chars",
                               value=budget_chars)
        self._emit("log", {"message": f"上下文预算已热更新为 {budget_chars} 字符"})
        self._persist_config()

    def update_anchor_interval(self, interval: int) -> None:
        self.ctx.set_anchor_interval(interval)
        self.config.anchor_interval = interval
        self.journal.log_event("config_hot_updated", field="anchor_interval",
                               value=interval)
        self._emit("log", {"message": f"回锚间隔已热更新为每 {interval} 轮"})
        self._persist_config()

    def update_summary_interval(self, interval: int) -> None:
        self.ctx.set_summary_interval(interval)
        self.config.summary_interval = interval
        self.journal.log_event("config_hot_updated", field="summary_interval",
                               value=interval)
        self._emit("log", {"message": f"摘要间隔已热更新为每 {interval} 轮"})
        self._persist_config()

    def update_judge_interval(self, interval: int) -> None:
        """运行中热更新评估间隔（0 关闭 C）。"""
        self.config.judge_interval = max(0, int(interval))
        self.journal.log_event("config_hot_updated", field="judge_interval",
                               value=interval)
        self._emit("log", {"message": f"评估间隔已热更新为每 {interval} 轮"})
        self._persist_config()

    def _persist_config(self) -> None:
        """参数热更新后同步落盘（v2 评估 P2-11），重启后保留运行期调整；
        失败不阻断主流程。"""
        try:
            save_config(self.config, include_secrets=False)
        except Exception:
            pass

    # -- 运行时状态快照 / 断点恢复（v2.6.0） ------------------------------

    def _persist_runtime_state(self, *, last_turn: int) -> None:
        """把当前所有运行时状态原子写入会话目录 state.json（实时保存）。

        每轮结束 / 每次 C 判定后调用。之后即使进程被强杀，重启时
        可通过 resume_from_state() 恢复上下文、记忆与统计后继续。
        写盘失败不阻断主流程（下一轮会再次尝试）。
        """
        try:
            ctx_export = self.ctx.export_state()
            self.journal.save_runtime_state(
                last_turn=int(last_turn or 0),
                stats_snapshot=self.stats.snapshot(),
                memory_export=self.memory.export() if self.config.memory_enabled else {},
                context_export=ctx_export,
                c_reminder=ctx_export.get("c_reminder", ""),
                mode=self.config.mode.value,
                config_snapshot=self.config.to_dict(mask=True),
            )
        except Exception:
            pass

    @classmethod
    def resume_from_state(
        cls,
        session_dir: str | Path,
        *,
        config: SessionConfig | None = None,
        on_event: EventCallback | None = None,
        log_root: Path | None = None,
    ) -> "Orchestrator":
        """从已落盘的 state.json 快照重建编排器（断点恢复入口）。

        流程：
        1. 读取快照（无快照/损坏 → 等价于新建会话）；
        2. 快照携带 config（mask 脱敏版）时，与调用方传入的 config
           合并：以传入的 config 为基底，仅嵌套覆盖快照确存的字段；
           若既无传入也无快照 config，则回退到磁盘 config.json；
        3. 恢复 context（turns/summary/reminder/topic/mode）、
           memory（论点/共识/冲突/检查点）、stats（计数/时长）；
        4. 返回编排器。调用方调用 start() 即从 ctx.total_turns+1 轮继续。
        """
        sdir = Path(session_dir)
        state: dict[str, Any] = {}
        try:
            state = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = {}

        # ---- 配置解析 ----
        resolved = config
        if resolved is None:
            snap_cfg = state.get("config")
            if isinstance(snap_cfg, dict) and snap_cfg:
                try:
                    resolved = SessionConfig.from_dict(snap_cfg)
                except Exception:
                    resolved = None
            if resolved is None:
                from config import load_config

                resolved = load_config()
            # 快照 config 中 api_key 是脱敏的（mask_secret 后不含原值）；
            # 用磁盘 config 的真实 secret 覆盖，避免恢复后的调用被网关拒绝。
            try:
                from config import load_config as _lc

                disk_cfg = _lc()
                for key in ("speaker_a", "speaker_b", "speaker_c"):
                    sc = getattr(resolved, key)
                    dc = getattr(disk_cfg, key)
                    if sc.base_url == dc.base_url:
                        sc.api_key = dc.api_key
                        sc.extra_headers = dict(dc.extra_headers or {})
            except Exception:
                pass
        inst = cls(resolved, on_event=on_event, log_root=log_root)

        # ---- 会话目录对齐：继续写原会话目录（同一场会话） ----
        if state and sdir.exists():
            try:
                inst.session_dir = sdir
                # 复用原 Journal（resume 模式：不覆盖 transcript，seq 续号）
                inst.journal = Journal(sdir, resolved, resume=True)
            except OSError:
                # 目录不可写时回退到新会话目录（快照已无法续写）
                pass

        # ---- 恢复 context / memory / stats ----
        ctx_state = state.get("context")
        if isinstance(ctx_state, dict):
            try:
                inst.ctx.restore_state(ctx_state)
            except Exception:
                pass
        mem_state = state.get("memory")
        if isinstance(mem_state, dict) and inst.config.memory_enabled:
            try:
                inst.memory.restore(mem_state)
            except Exception:
                pass
        stats_state = state.get("stats")
        if isinstance(stats_state, dict):
            try:
                inst.stats.restore(stats_state)
            except Exception:
                pass

        # last_turn / 判定计数与快照对齐（GUI 的 resume 调用 start 即续跑）
        inst._judgement_count = int(inst.stats.judgements)
        return inst

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, timeout: float = 3.0) -> bool:
        if self._thread is None:
            return True
        self._thread.join(timeout=timeout)
        return not self._thread.is_alive()

    # -- 主循环 ------------------------------------------------------------

    def _run_loop(self) -> None:
        self._set_state(RunState.RUNNING)
        self.journal.log_event(
            "session_start",
            topic=self.config.topic,
            mode=self.config.mode.value,
            speaker_a=self.client_a.describe(),
            speaker_b=self.client_b.describe(),
            speaker_c=self.judicator.client.describe(),
            window_turns=self.config.window_turns,
            judge_interval=self.config.judge_interval,
            memory_enabled=self.config.memory_enabled,
        )
        self._emit("log", {
            "message": (
                f"会话开始（v2 增强版，{self.config.mode.label}模式），"
                f"日志目录：{self.session_dir}"
            )
        })

        # 断点续跑：若已恢复历史轮次，从下一轮开始（不重放旧轮）。
        # 新会话时 ctx.total_turns == 0，与旧行为一致。
        resumed_turns = self.ctx.total_turns
        # 头脑风暴开场 C 出题：仅新会话执行一次；断点恢复后不再重复。
        if self.is_brainstorm and resumed_turns == 0:
            self._kickoff()

        turn_index = resumed_turns
        if resumed_turns:
            self._emit("log", {
                "message": (
                    f"已从断点恢复：会话共 {resumed_turns} 轮，"
                    f"即将从第 {resumed_turns + 1} 轮继续。"
                )
            })
        try:
            while not self._stop_event.is_set():
                # C 评估线程收敛检查（P2-15）：上一轮异步 C 若仍在跑，
                # 等它结束再做本轮（避免评估基于不完整快照，且线程不堆积）。
                if self._judicator_thread is not None:
                    self._judicator_thread.join(timeout=0.05)
                    # A2：超过硬超时仍未结束 → 放弃等待并清理引用，主循环继续。
                    if self._judicator_thread.is_alive():
                        name = self._judicator_thread.name or "judicator-c"
                        if self._bg_check_watchdog(name, self._judicator_thread):
                            self._emit("log", {
                                "message": (
                                    "C 评估线程「%s」超时未收敛，已放弃等待，"
                                    "主循环继续运行（评估结果将不同步显示）。" % name
                                )
                            })
                            self._judicator_thread = None
                # 摘要线程收敛检查（方案A）：若上一轮异步摘要仍占坑，
                # 用短超时轮询等待——摘要通常远快于 A/B 调用，几乎无感知。
                self._join_summary_thread(timeout=0.05)
                if not self._wait_if_paused():
                    break
                turn_index += 1
                self._run_one_turn(turn_index)

                threshold = max(2, int(self.config.stall_pause_threshold or 5))
                if self._consecutive_failures >= threshold:
                    self.journal.log_event(
                        "auto_paused", consecutive_failures=self._consecutive_failures
                    )
                    self._emit("log", {
                        "message": (
                            f"连续失败 {self._consecutive_failures} 轮，已自动暂停。"
                            "将每隔 3 分钟检测链接，恢复后自动继续。"
                        ),
                        "level": "warning",
                    })
                    self._auto_pause = True
                    self._recover_check_at = time.time() + float(
                        self.config.auto_recover_seconds or 180.0
                    )
                    self._pause_event.set()
                    self.stats.mark_paused()
                    self._set_state(RunState.PAUSED)
        except Exception as exc:
            self.journal.log_event("fatal_error", error=str(exc))
            self._emit("log", {"message": f"发生致命错误：{exc}", "level": "error"})
            self._set_state(RunState.ERROR)
            return

        self._emit("stats", self.stats.snapshot())
        # 会话结束前收敛最后一批异步 C 评估线程 + 后台摘要线程（方案A）
        if self._judicator_thread is not None:
            self._judicator_thread.join(timeout=15.0)
            # A2：硬超时看门狗——会话结束也绝不让悬挂线程拖住退出流程
            if self._judicator_thread.is_alive():
                self._bg_check_watchdog(
                    self._judicator_thread.name or "judicator-c",
                    self._judicator_thread,
                )
            self._judicator_thread = None
        self._join_summary_thread(timeout=15.0)
        self.journal.log_event("session_end", turns=turn_index)
        # 长期记忆审计快照
        try:
            (self.session_dir / "memory.json").write_text(
                json.dumps(self.memory.export(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
        self._set_state(RunState.STOPPED)
        self._emit("finished", {
            "session_dir": str(self.session_dir),
            "turns": turn_index,
            "stats": self.stats.snapshot(),
            "memory": self.memory.stats(),
            "judgements": self._judgement_count,
        })

    def _wait_if_paused(self) -> bool:
        """暂停时阻塞等待；若为自动暂停，则每隔 auto_recover_seconds 检测链接，
        恢复后自动 continue（自动继续运行）。返回 False 表示应结束会话。"""
        while self._pause_event.is_set():
            if self._stop_event.is_set():
                return False
            # 自动暂停：按间隔检测后端链接，恢复即自动继续
            if self._auto_pause and self.config.auto_recover_seconds > 0:
                now = time.time()
                if now >= self._recover_check_at:
                    self._recover_check_at = now + float(
                        self.config.auto_recover_seconds
                    )
                    if self._probe_backend_available():
                        self._auto_pause = False
                        self._pause_event.clear()
                        self._consecutive_failures = 0
                        self.stats.mark_resumed()
                        self._set_state(RunState.RUNNING)
                        self.journal.log_event("auto_recovered")
                        self._emit("log", {
                            "message": "后端链接已恢复，自动继续对话。",
                        })
                        return not self._stop_event.is_set()
            time.sleep(0.1)
        return not self._stop_event.is_set()

    def _probe_backend_available(self) -> bool:
        """探测主通道（A 的 base_url）是否可用：用于自动暂停后的恢复判定。

        仅做一次轻量 test_connection，超时取 10s；任一通道返回 ok 即视为恢复。
        """
        for client in (self.client_a, self.client_b, self.judicator.client):
            try:
                if hasattr(client, "test_connection"):
                    r = client.test_connection(timeout=10.0)
                    if r.ok:
                        return True
            except Exception:
                continue
        return False

    # -- 单轮流程 ----------------------------------------------------------

    def _kickoff(self) -> None:
        """头脑风暴开场：C 出题并给出引导框架（会话第一轮前执行）。

        结果与普通评估一样完整留痕，但只作为"开场引导"，不计数为正式监察。
        """
        self._emit("calling", {"speaker": "C", "turn": 0,
                               "model": self.config.speaker_c.model, "purpose": "kickoff"})
        self._emit("log", {"message": "头脑风暴开场：引导者 C 正在出题…"})

        def on_record(record: JudgeRecord, messages, result) -> None:
            self._record_judge(record, messages, result, 0)
            self._emit("log", {
                "message": (
                    "引导者 C 已出题：" + "；".join(record.reasons)[:160]
                    if record.reasons else "引导者 C 已发布开场任务"
                )
            })

        self._bind_c_stream(0)
        try:
            self.judicator.kickoff(
                turn_index=0,
                on_record=on_record,
            )
        finally:
            self._bind_c_stream(None)

    # -- A2 后台线程硬超时看门狗 ------------------------------------------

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

    def _judge_if_due(self, turn_index: int) -> None:
        """按 judge_interval 调用评估方 C（失败不阻断）。

        P2-15：C 评估改为异步线程执行（与下一轮 A 的模型调用并行），
        每轮开头（_run_loop）会收敛上一轮线程，线程数恒 ≤1。
        """
        ji = int(self.config.judge_interval or 0)
        if ji <= 0 or turn_index % ji != 0:
            # 本轮不评估：清掉"上一轮线程"引用，避免 _run_loop 误 join
            self._judicator_thread = None
            return

        self._emit("calling", {"speaker": "C", "turn": turn_index,
                               "model": self.config.speaker_c.model})
        label = "引导者" if self.is_brainstorm else "评估方 C"
        self._emit("log", {
            "message": (
                f"第 {turn_index} 轮结束，请{label}做阶段性引导/监察…"
                if self.is_brainstorm
                else f"第 {turn_index} 轮结束，调用评估方 C 监察…"
            )
        })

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

    def _run_one_turn(self, turn_index: int) -> None:
        """执行一轮：A 提问 → B 回答 →（按需）C 评估。"""
        turn = Turn(index=turn_index)
        turn_start = time.time()

        self.journal.log_turn_start(turn_index)

        # ---- A 提问 / 发散 ----
        q = self._invoke(Speaker.A, turn_index)
        if self._stopped_before_continue() or q is None:
            turn.failed = True
            turn.error = "发散方调用失败或已停止" if self.is_brainstorm else "提问方调用失败或已停止"
            self._consecutive_failures += 1
            self.stats.record_turn(failed=True)
            self.ctx.append_turn(turn)
            self.journal.log_turn_end(turn)
            self._emit("turn_done", {"turn": turn_index, "failed": True})
            self._emit("stats", self.stats.snapshot())
            return
        turn.question = q
        self._record_memory_argument(Speaker.A, q, turn_index)
        self._emit("message", {
            "speaker": Speaker.A.value, "role": "question",
            "turn": turn_index, "text": q,
        })

        # ---- B 回答 / 挑战 ----
        if self._stop_event.is_set():
            turn.failed = True
            turn.error = "用户停止：未继续请求挑战方" if self.is_brainstorm else "用户停止：未继续请求回答方"
            self.stats.record_interrupted()
            self.ctx.append_turn(turn)
            self.journal.log_turn_end(turn, interrupted=True)
            self._emit("turn_done", {"turn": turn_index, "failed": True,
                                     "interrupted": True})
            self._emit("stats", self.stats.snapshot())
            return

        a = self._invoke(Speaker.B, turn_index)
        if not self._stopped_before_continue() and a is not None:
            turn.answer = a
            self._record_memory_argument(Speaker.B, a, turn_index)
            self._emit("message", {
                "speaker": Speaker.B.value, "role": "answer",
                "turn": turn_index, "text": a,
            })

        # ---- 收尾判定 ----
        ok = bool(turn.question) and bool(turn.answer)
        if ok:
            self._consecutive_failures = 0
            self.stats.record_turn(failed=False)
        else:
            turn.failed = True
            turn.error = turn.error or ("挑战方调用失败" if self.is_brainstorm else "回答方调用失败")
            self._consecutive_failures += 1
            self.stats.record_turn(failed=True)

        self.ctx.append_turn(turn)
        self.journal.log_turn_end(turn)
        if self.config.summary_interval > 0:
            self._maybe_summarize_async(
                interval=self.config.summary_interval,
            )

        # C 评估（每 judge_interval 轮）
        self._judge_if_due(turn_index)

        # 实时保存：每轮结束即把运行时状态原子写盘（v2.6.0 断点恢复）。
        # C 评估若与本轮同批，则评估线程完成前此快照可能不含最新 C 记忆；
        # 下一次 C 判定轮的快照会补齐——恢复仅丢失"最后一批评估增量"，
        # 对话正文与轮次数绝不少。
        self._persist_runtime_state(last_turn=turn_index)

        self._emit("turn_done", {"turn": turn_index, "failed": turn.failed})
        self._emit("stats", self.stats.snapshot())
        self._emit("log", {
            "message": f"第 {turn_index} 轮完成，耗时 {int(time.time() - turn_start)}s"
        })

    # -- 异步摘要（方案A） ------------------------------------------------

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

    def _async_summarizer_callable(self, raw_text: str) -> str | None:
        """后台摘要线程内执行的模型摘要（慢调用，不碰主线程）。

        使用独立的 _summary_client（按 speaker_c 配置惰性创建），
        与 C 评估线程共享的网络端点独立连接，避免流式回调串台。
        模型名标记为 <c_model>(summary)，便于日志区分摘要调用。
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
            system = (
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

    # -- C 评估留痕 --------------------------------------------------------

    def _record_judge(self, record: JudgeRecord, messages, result, turn_index: int) -> None:
        """把一次 C 评估完整留痕（llm_call + judge 事件 + transcript）。"""
        self._judgement_count += 1
        self.stats.record_judge()
        usage = dict(result.usage or {}) if result is not None else {}
        if not usage and result is not None and result.ok:
            prompt_text = "\n".join(m.content for m in messages)
            usage = {
                "prompt_tokens": estimate_tokens(prompt_text),
                "completion_tokens": estimate_tokens(record.reminder or record.chain_assessment),
                "total_tokens": estimate_tokens(prompt_text)
                + estimate_tokens(record.reminder or record.chain_assessment),
                "estimated": True,
            }
        cfg = self.config.speaker_c
        rec = LlmCallRecord(
            seq=self.journal.next_seq(),
            turn=turn_index,
            speaker=Speaker.C.value,
            endpoint=cfg.chat_url,
            model=cfg.model,
            params={
                "purpose": "judge",
                "temperature": cfg.temperature,
                "max_tokens": cfg.max_tokens,
                "timeout": cfg.timeout,
                "stream": False,
                "finish_reason": getattr(result, "finish_reason", "") if result else "",
                "truncated": getattr(result, "truncated", False) if result else False,
            },
            prompt_messages=[m.to_dict() for m in messages],
            response_text=record.reminder or getattr(result, "text", "") or "",
            response_raw=getattr(result, "raw", None) if self.config.log_raw_response else None,
            latency_ms=getattr(result, "latency_ms", 0) if result else 0,
            usage=usage,
            status=record.status,
            error=record.error,
        )
        self.journal.log_call(rec)
        self.stats.record_call(
            "c",
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            estimated=bool(usage.get("estimated")),
            failed=record.status != "ok",
        )

        verdict = record.verdict
        verdict_label = DriftVerdict(verdict).label if verdict in {
            v.value for v in DriftVerdict
        } else verdict
        self.journal.log_judge(record)

        # C 判定结果影响下一轮：
        #  - 只要 C 给了提醒，就注入下一轮 A/B 的指令
        if record.reminder:
            self.ctx.set_c_reminder(record.reminder)
        #  - 严重离题时强制回锚
        if verdict in (DriftVerdict.DRIFTING.value, DriftVerdict.SEVERELY_OFF.value):
            who = "引导者" if self.is_brainstorm else "评估方 C"
            self.journal.log_event(
                "c_drift_verdict", turn=turn_index, verdict=verdict,
                reasons=record.reasons,
            )
            self._emit("log", {
                "message": (
                    f"{who}判定第 {turn_index} 轮附近对话"
                    f"「{verdict_label}」：{('；'.join(record.reasons))[:120]}"
                ),
                "level": "warning",
            })

        self._emit("judge", {
            "turn": turn_index,
            "verdict": verdict,
            "verdict_label": verdict_label,
            "reasons": record.reasons,
            "logic_conflicts": record.logic_conflicts,
            "chain_assessment": record.chain_assessment,
            "reminder": record.reminder,
            "memory_updates": record.memory_updates,
            "memory": self.memory.stats(),
        })

    def _summarizer_callable(self, raw_text: str) -> str | None:
        """用评估方/引导者模型（C）生成窗口外历史摘要。失败返回 None 降级。"""
        try:
            if self.is_brainstorm:
                system = (
                    "你是头脑风暴摘要助手。请把一段头脑风暴对话压缩为 200 字以内的"
                    "阶段成果摘要，保留已产生的候选方案、新角度、双方认可的阶段性结论"
                    "与尚未解决的分歧。只输出摘要正文。"
                )
            else:
                system = (
                    "你是对话摘要助手。请把一段辩论对话压缩为 150 字以内的"
                    "共识摘要，保留双方确立的核心立场、关键定义与分歧点。"
                    "只输出摘要正文。"
                )
            result = self.judicator.client.chat(
                [
                    ChatMessage(role="system", content=system),
                    ChatMessage(role="user", content=raw_text),
                ],
                timeout=90.0,
            )
            if result.ok and result.text.strip():
                return result.text.strip()
        except Exception:
            return None
        return None

    def _stopped_before_continue(self) -> bool:
        return self._immediate_event.is_set()

    # -- 单次调用 ----------------------------------------------------------

    def _resolve_client(self, speaker: Speaker) -> LlmClient:
        """取指定说话人的客户端。

        v2 评估 P2-16：优先读字典；若字典里的实例与被测试/外部替换的
        client_a/client_b 属性不一致（对象被整体替换），则同步字典。
        """
        client = self._clients.get(speaker)
        attr = self.client_a if speaker is Speaker.A else self.client_b
        if client is None or client is not attr:
            self._clients[speaker] = attr
        return self._clients[speaker]

    def _invoke(self, speaker: Speaker, turn_index: int) -> str | None:
        """构造提示词 → 留痕 → 调用 → 返回正文。空正文按失败重试一次。

        v2 错误报告 P2 降级：B 方（推理模型）失败且配置允许时，自动用
        A 方的 auto 模型（快、从未 502）临时顶替一轮，避免整轮空转；
        降级同样完整留痕（b_fallback 事件），并保留原失败信息。
        """
        cfg = self.config.get_speaker(speaker)
        client = self._resolve_client(speaker)

        force_anchor = False
        if speaker is Speaker.A and self.config.anchor_interval > 0:
            try:
                force_anchor = self.ctx.budgeted_slice() and self._keyword_drift_detected()
            except Exception:
                force_anchor = False
            if force_anchor:
                self.journal.log_event("drift_detected", turn=turn_index,
                                       action="force_anchor")
                action_label = "引导纠偏" if self.is_brainstorm else "已强制回锚"
                self._emit("log", {
                    "message": f"检测到话题漂移，第 {turn_index} 轮{action_label}",
                    "level": "warning",
                })

        messages = self.ctx.build_messages(
            speaker, cfg.system_prompt,
            turn_index=turn_index,
            force_anchor=force_anchor,
            memory_enabled=self.config.memory_enabled,
            context_budget=cfg.max_context_chars,
        )
        seq = self.journal.next_seq()

        self._emit("calling", {
            "speaker": speaker.value, "turn": turn_index, "model": cfg.model,
        })

        def _on_retry(attempt: int, wait: float, err: str) -> None:
            # v2 错误报告 P1：重试过程必须落盘，让 502 等错误"尝试了几次"
            # 完整可见（此前只有最后一次结果，看不出重试轨迹）。
            safe_err = (err or "")[:300]
            self.journal.log_event(
                "llm_retry",
                turn=turn_index,
                speaker=speaker.value,
                attempt=attempt,
                wait_seconds=min(float(wait or 0), 9999.99),
                error=safe_err,
            )
            self._emit("log", {
                "message": f"{speaker.label} 第 {attempt} 次重试（等待 {wait}s）：{err}",
                "level": "warning",
            })

        def _on_delta(delta_text: str) -> None:
            """流式增量 → 界面实时渲染（v2.4.0 全量流式）。"""
            self._emit("stream_delta", {
                "speaker": speaker.value,
                "turn": turn_index,
                "delta": delta_text,
            })

        def _on_restart() -> None:
            """流式重试时通知界面清空上一块半成品。"""
            self._emit("stream_restart", {
                "speaker": speaker.value,
                "turn": turn_index,
                "model": cfg.model,
            })

        result = client.chat_with_retry(
            messages,
            max_retries=max(0, int(self.config.max_retries)),
            cancel_event=self._immediate_event,
            on_retry=_on_retry,
            on_delta=_on_delta,
            on_restart=_on_restart,
        )

        usage = dict(result.usage or {})
        estimated = False
        if result.ok and not usage:
            prompt_text = "\n".join(m.content for m in messages)
            pt = estimate_tokens(prompt_text)
            ct = estimate_tokens(result.text)
            usage = {
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "total_tokens": pt + ct,
                "estimated": True,
            }
            estimated = True

        record = LlmCallRecord(
            seq=seq,
            turn=turn_index,
            speaker=speaker.value,
            endpoint=cfg.chat_url,
            model=cfg.model,
            params={
                "temperature": result.request_body.get("temperature", cfg.temperature),
                "max_tokens": result.request_body.get("max_tokens", cfg.max_tokens),
                "timeout": cfg.timeout,
                "stream": False,
                "finish_reason": result.finish_reason,
                "truncated": result.truncated,
                "reasoning_tokens": result.reasoning_tokens,
            },
            prompt_messages=[m.to_dict() for m in messages],
            response_text=result.text,
            response_raw=result.raw if self.config.log_raw_response else None,
            latency_ms=result.latency_ms,
            usage=usage,
            status="ok" if result.ok else "error",
            error=result.error,
        )
        self.journal.log_call(record)

        self.stats.record_call(
            "a" if speaker is Speaker.A else "b",
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            estimated=estimated,
            failed=not result.ok,
        )

        if not result.ok:
            # ---- B 方失败降级（v2 错误报告 P2） ----
            # 触发器：仅 B 方、且主模型确实失败、且降级开关开启且 A/B 模型不同
            if (
                speaker is Speaker.B
                and self.config.b_fallback_enabled
                and self._can_fallback_b()
            ):
                degraded = self._invoke_b_fallback(turn_index, original_error=result.error)
                if degraded is not None:
                    self.journal.log_event(
                        "b_fallback",
                        turn=turn_index,
                        cause=result.error[:200],
                        model=self.config.speaker_a.model,
                    )
                    self._emit("log", {
                        "message": (
                            f"挑战方 B 主模型失败，已用快速模型（auto）临时顶替一轮。"
                            f"原因：{result.error}"
                        ),
                        "level": "warning",
                    })
                    return degraded
            self._emit("log", {
                "message": f"{speaker.label} 调用失败：{result.error}",
                "level": "error",
            })
            return None

        # v2 修复：调用成功但正文为空（推理模型只返回 reasoning 的极端情况）
        text = (result.text or "").strip()
        if not text:
            self._emit("log", {
                "message": (
                    f"{speaker.label} 返回了空正文（reasoning/token 可能被耗尽）。"
                    "本轮按失败处理，下轮自动重试。"
                ),
                "level": "warning",
            })
            return None

        if result.truncated:
            self._emit("log", {
                "message": (
                    f"{speaker.label} 的回答被 token 上限截断（可能不完整）。"
                    "可增大 max_tokens 或改用简洁的提示词。"
                ),
                "level": "warning",
            })
        return text

    def _can_fallback_b(self) -> bool:
        """B 降级可行性：A 有有效模型且与 B 不同（否则无意义）。"""
        a_model = (self.config.speaker_a.model or "").strip()
        b_model = (self.config.speaker_b.model or "").strip()
        return bool(a_model) and a_model != b_model

    def _invoke_b_fallback(self, turn_index: int, *, original_error: str) -> str | None:
        """用 A 方的快速模型（auto）临时顶替 B 完成本轮回复。

        独立于 _invoke 主流程：临时构造一份"快速挑战"配置与 client，
        使用更小的上下文窗口与更短超时，尽量在网关 180s 内完成。
        """
        a_cfg = self.config.speaker_a
        fallback_cfg = SpeakerConfig(
            name="B",
            label="挑战方",
            base_url=a_cfg.base_url,
            api_key=a_cfg.api_key,
            # auto 是快速路由模型，A 方从未 502
            model=a_cfg.model or "auto",
            system_prompt=(
                "你是一位严谨的头脑风暴挑战方（角色 B，降级模式）。"
                "针对发散方 A 的最新想法，从可行性、风险、反例、边界条件等角度"
                "快速挑战，指出漏洞并给出补强方向。要求精炼，300 字以内，"
                "直接输出内容。"
            ),
            temperature=0.7,
            max_tokens=1536,   # 轻负载，快速返回
            timeout=120.0,     # 降级请求必须更短超时
            extra_headers=dict(a_cfg.extra_headers or {}),
        )
        client = LlmClient(fallback_cfg)

        # 用更小的注入预算，进一步压缩降级请求；完成后恢复原值
        saved_budget = self.ctx.memory_budget_chars
        self.ctx.set_memory_budget_chars(3000)
        try:
            messages = self.ctx.build_messages(
                Speaker.B, fallback_cfg.system_prompt,
                turn_index=turn_index,
                memory_enabled=self.config.memory_enabled,
            )
        finally:
            self.ctx.set_memory_budget_chars(saved_budget)
        seq = self.journal.next_seq()

        def _fb_delta(delta_text: str) -> None:
            self._emit("stream_delta", {
                "speaker": Speaker.B.value, "turn": turn_index,
                "delta": delta_text, "fallback": True,
            })

        result = client.chat_with_retry(
            messages,
            max_retries=1,  # 降级只重试一次，避免再次长时间等待
            cancel_event=self._immediate_event,
            on_delta=_fb_delta,
        )

        # 降级调用同样完整留痕（模型名标记 auto-fallback）
        usage = dict(result.usage or {})
        estimated = False
        if result.ok and not usage:
            pt = estimate_tokens("\n".join(m.content for m in messages))
            ct = estimate_tokens(result.text)
            usage = {
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "total_tokens": pt + ct,
                "estimated": True,
            }
            estimated = True
        record = LlmCallRecord(
            seq=seq,
            turn=turn_index,
            speaker=Speaker.B.value,
            endpoint=fallback_cfg.chat_url,
            model=f"{fallback_cfg.model}(fallback)",
            params={
                "temperature": fallback_cfg.temperature,
                "max_tokens": fallback_cfg.max_tokens,
                "timeout": fallback_cfg.timeout,
                "stream": False,
                "finish_reason": result.finish_reason,
                "truncated": result.truncated,
                "reasoning_tokens": result.reasoning_tokens,
                "fallback": True,
                "original_error": (original_error or "")[:200],
            },
            prompt_messages=[m.to_dict() for m in messages],
            response_text=result.text,
            response_raw=result.raw if self.config.log_raw_response else None,
            latency_ms=result.latency_ms,
            usage=usage,
            status="ok" if result.ok else "error",
            error=result.error,
        )
        self.journal.log_call(record)
        self.stats.record_call(
            "b",
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            estimated=estimated,
            failed=not result.ok,
        )

        text = (result.text or "").strip()
        if result.ok and text:
            return text
        return None

    # -- 记忆辅助 ----------------------------------------------------------

    def _record_memory_argument(self, speaker: Speaker, text: str, turn_index: int) -> None:
        """每轮把 A/B 的发言记入长期记忆论点库（供 C 逻辑分析与回看）。"""
        try:
            if not self.config.memory_enabled:
                return
            self.memory.record_argument(speaker.value, text[:200], turn_index)
        except Exception:
            pass

    def _keyword_drift_detected(self) -> bool:
        """v1 式关键词兜底（仅在 C 不可用时才真正有意义；C 启用时以 C 为准）。"""
        if not self.memory.topic_keys:
            return False
        recent = self.ctx.budgeted_slice()[-3:]
        effective = [t for t in recent if not t.failed]
        if len(effective) < 2:
            return False
        hits = 0
        for t in effective:
            sample = ((t.question or "") + " " + (t.answer or ""))[:240]
            if any(k and k in sample for k in self.memory.topic_keys):
                hits += 1
        return (hits / len(effective)) < 0.3

    # -- 测试辅助 ----------------------------------------------------------

    def run_synchronously(self, max_turns: int = 1) -> None:
        """同步执行有限轮次，仅供自动化测试使用。"""
        self._judgement_count = 0
        self.stats.start()
        self._set_state(RunState.RUNNING)
        self.journal.log_event(
            "session_start",
            topic=self.config.topic,
            mode=self.config.mode.value,
            speaker_a=self.client_a.describe(),
            speaker_b=self.client_b.describe(),
            speaker_c=self.judicator.client.describe(),
            judge_interval=self.config.judge_interval,
            memory_enabled=self.config.memory_enabled,
        )
        if self.is_brainstorm:
            self._kickoff()
        for i in range(1, max_turns + 1):
            if self._stop_event.is_set():
                break
            self._run_one_turn(i)
        # 收敛异步 C 评估线程 + 后台摘要线程，保证同步语义（测试/脚本可立即读 stats）
        if self._judicator_thread is not None:
            self._judicator_thread.join(timeout=30.0)
            self._judicator_thread = None
        self._join_summary_thread(timeout=30.0)
        self._set_state(RunState.STOPPED)
