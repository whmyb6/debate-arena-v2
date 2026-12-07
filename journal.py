"""日志留痕（v2）：完整提示词、原始响应、结构化事件流、C 评估记录。

在 v1 基础上新增：
- log_judge(record)：把评估方 C 的一次评估写入 transcript 与事件流
  （verdict / reasons / logic_conflicts / chain_assessment / reminder）；
- 会话信息中加入 C 方配置与记忆开关描述。

性能优化（v2.7.1，评估 R1+R7）：
- _recover_last_seq：改为**尾部逆序扫描**（从文件末尾向前读最后 64KB，
  逆序找最后一个 "seq":N 整数字段），不再全量逐行 json.loads 125MB 事件流，
  断点恢复从秒级降到毫秒级；
- seq 游标文件 events.seq：每次写事件时顺带把最新 seq 落盘（原子 tmp+rename），
  _recover_last_seq 优先读游标，无游标/损坏时回退尾部逆序扫描；
- 事件流轮转：events.jsonl 超过 EVENTS_ROTATE_BYTES（默认 50MB）时自动轮转
  归档为 events.1.jsonl / events.2.jsonl …（保留 EVENTS_KEEP_ARCHIVES=10 份），
  当前活动文件始终是 events.jsonl，长期运行不再无限膨胀；
- 轮转后 scanning 兜底跨归档文件找最大 seq（保持续号正确）。

安全约定与 v1 一致：密钥一律脱敏后才写盘。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

#: 事件流轮转阈值：当前 events.jsonl 超过该大小后轮转（归档 1 份 + 开新文件）
EVENTS_ROTATE_BYTES = 50 * 1024 * 1024
#: 保留的归档事件文件份数（events.N.jsonl，不含当前 events.jsonl）
EVENTS_KEEP_ARCHIVES = 10
#: 尾部逆序扫描时读取的窗口大小（bytes）
_RECOVER_TAIL_WINDOW = 64 * 1024

from models import (
    DebateMode,
    DriftVerdict,
    JudgeRecord,
    LlmCallRecord,
    SessionConfig,
    Speaker,
    SpeakerRole,
    Turn,
    mask_secret,
)


class Journal:
    """一场会话的日志记录器。线程安全。"""

    def __init__(
        self,
        session_dir: Path,
        config: SessionConfig,
        *,
        resume: bool = False,
    ) -> None:
        self.session_dir = Path(session_dir)
        self.prompts_dir = self.session_dir / "prompts"
        self.events_path = self.session_dir / "events.jsonl"
        self.prompts_jsonl_path = self.session_dir / "prompts.jsonl"
        self.transcript_path = self.session_dir / "transcript.md"
        self.session_path = self.session_dir / "session.json"
        self.mode = config.mode

        self._lock = threading.Lock()
        self._seq = 0
        self._secrets: list[str] = self._collect_secrets(config)
        self._events_fh: Any = None   # 惰性打开的事件文件句柄（写时打开，避免跨轮转悬挂）

        # 目录/文件创建失败（权限、磁盘满等）不静默：抛给上层做友好提示，
        # 避免后续所有写盘操作收到难以理解的原始 OSError。
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.prompts_dir.mkdir(parents=True, exist_ok=True)
        self._write_session_snapshot(config)
        if resume and self.transcript_path.exists():
            # 断点续跑：保留已有 transcript，序列号从既有日志续接，
            # 避免覆盖历史对话正文。
            self._seq = self._recover_last_seq()
            self._append_event({
                "type": "resume",
                "timestamp": datetime.now(timezone.utc).astimezone().isoformat(),
                "from": "state.json",
            })
        else:
            self._init_transcript(config)

    # -- 事件 seq 恢复（R1：尾部逆序 + 游标，避免全量扫描） ----------------
    SEQ_CURSOR = "events.seq"

    def _recover_last_seq(self) -> int:
        """找回事件流中最后使用的 seq（断点续跑续号）。

        优先级（从快到慢）：
        1. events.seq 游标文件（每次写事件时原子更新）——O(1)；
        2. 尾部逆序扫描当前 events.jsonl 最后 64KB——O(常数)；
        3. 跨归档全量扫描兜底（仅游标缺失且尾部未命中时）。
        """
        last = self._read_seq_cursor()
        if last > 0:
            return last
        tail = self._scan_tail_seq()
        if tail > 0:
            return tail
        return self._scan_all_archives()

    def _read_seq_cursor(self) -> int:
        try:
            cursor = self.session_dir / self.SEQ_CURSOR
            if not cursor.exists():
                return 0
            val = int(cursor.read_text(encoding="utf-8").strip() or "0")
            return val if val > 0 else 0
        except (OSError, ValueError):
            return 0

    def _scan_tail_seq(self) -> int:
        """逆序扫描当前事件文件尾部窗口，找最后一个整型 seq。"""
        if not self.events_path.exists():
            return 0
        try:
            size = self.events_path.stat().st_size
            with self.events_path.open("rb") as fh:
                fh.seek(max(0, size - _RECOVER_TAIL_WINDOW))
                chunk = fh.read().decode("utf-8", errors="replace")
        except OSError:
            return 0
        return self._extract_last_seq_from_text(chunk)

    def _scan_all_archives(self) -> int:
        """兜底：跨当前文件 + 全部归档文件找最大 seq（只读行内 "seq" 字段）。"""
        last = 0
        for path in self._event_files_ordered():
            try:
                with path.open("rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    step = _RECOVER_TAIL_WINDOW
                    for offset in range(max(0, size - step), -1, -step):
                        fh.seek(offset)
                        data = fh.read(min(step, size - offset) + 1)
                        found = self._extract_last_seq_from_text(
                            data.decode("utf-8", errors="replace"))
                        if found > last:
                            last = found
                        if offset == 0:
                            break
            except OSError:
                continue
        return last

    @staticmethod
    def _extract_last_seq_from_text(text: str) -> int:
        """在文本片段中逆序找最后一个 `"seq":<int>` 字段（兼容冒号后空格）。"""
        idx = len(text)
        while idx > 0:
            pos = text.rfind('"seq"', 0, idx)
            if pos < 0:
                return 0
            rest = text[pos + 5:].lstrip()
            if not rest or rest[0] != ":":
                idx = pos
                continue
            num_start = pos + 5
            # 跳过冒号与可能的空白
            k = num_start
            while k < len(text) and text[k] in " \t:":
                k += 1
            j = k
            while j < len(text) and text[j].isdigit():
                j += 1
            if j > k:
                try:
                    val = int(text[k:j])
                except ValueError:
                    idx = pos
                    continue
                if val > 0:
                    return val
            idx = pos
        return 0

    def _event_files_ordered(self) -> list[Path]:
        """当前事件文件在前、归档在后（events.jsonl, events.1.jsonl, …）。"""
        out = [self.events_path]
        arch = sorted(
            self.session_dir.glob("events.*.jsonl"),
            key=lambda p: int(p.stem.split(".")[1]) if p.stem.split(".")[1].isdigit() else 0,
        )
        out.extend(arch)
        return out

    def _rotate_events_if_needed(self) -> None:
        """当前 events.jsonl 超过阈值时轮转归档，保持活动文件体积受控。"""
        try:
            if not self.events_path.exists():
                return
            if self.events_path.stat().st_size < EVENTS_ROTATE_BYTES:
                return
            # 已有归档整体后移一格：events.1 → events.2 …（保留上限份）
            for n in range(EVENTS_KEEP_ARCHIVES, 0, -1):
                src = self.session_dir / (f"events.{n}.jsonl" if n else "events.jsonl")
                if n == EVENTS_KEEP_ARCHIVES and src.exists():
                    try:
                        src.unlink()
                    except Exception:  # noqa: BLE001  安全层拦截/占用等一律跳过
                        pass
                    continue
                dst = self.session_dir / (f"events.{n + 1}.jsonl" if n else "events.1.jsonl")
                if src.exists():
                    try:
                        src.replace(dst)
                    except OSError:
                        pass
            try:
                (self.session_dir / "events.jsonl").replace(
                    self.session_dir / "events.1.jsonl")
            except OSError:
                pass
            # 轮转后活动文件必须存在（空文件），后续事件继续追加
            try:
                self.events_path.touch(exist_ok=True)
            except OSError:
                pass
        except OSError:
            pass

    def _persist_seq_cursor(self, seq: int) -> None:
        """把最新 seq 原子写入游标文件。"""
        try:
            tmp = self.session_dir / (self.SEQ_CURSOR + ".tmp")
            tmp.write_text(str(seq), encoding="utf-8")
            tmp.replace(self.session_dir / self.SEQ_CURSOR)
        except OSError:
            pass

    # -- 初始化 ------------------------------------------------------------

    def _collect_secrets(self, config: SessionConfig) -> list[str]:
        """收集需要脱敏的敏感串：三方 api_key + extra_headers 中的值。

        防止网关自定头部（如 X-Api-Key）以明文形式进入日志。
        """
        out: list[str] = []
        for cfg in (config.speaker_a, config.speaker_b, config.speaker_c):
            key = (cfg.api_key or "").strip()
            if len(key) >= 8:
                out.append(key)
            for k, v in (cfg.extra_headers or {}).items():
                val = str(v or "").strip()
                if val and len(val) >= 8 and k.lower() not in {
                    "user-agent", "content-type", "accept", "x-request-id",
                }:
                    out.append(val)
        return out

    def _scrub(self, text: str) -> str:
        if not text:
            return text
        out = text
        for secret in self._secrets:
            if secret and secret in out:
                out = out.replace(secret, mask_secret(secret))
        return out

    def _write_session_snapshot(self, config: SessionConfig) -> None:
        data = config.to_dict(mask=True)
        self.session_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _init_transcript(self, config: SessionConfig) -> None:
        mode = config.mode
        if mode is DebateMode.DEVTEAM:
            title = "多人开发团队迭代记录"
        elif mode is DebateMode.BRAINSTORM:
            title = "头脑风暴记录"
        else:
            title = "对话博弈记录"
        a_label = SpeakerRole.label(Speaker.A, mode)
        b_label = SpeakerRole.label(Speaker.B, mode)
        c_label = SpeakerRole.label(Speaker.C, mode)
        lines = [
            f"# {title}（增强版 v2 · {mode.label}模式）",
            "",
            "## 会话信息",
            "",
            f"- 主题：{config.topic or '（未填写）'}",
            f"- 运行模式：{mode.label}",
            f"- A 方配置（{a_label}）：{config.speaker_a.model or '（未配置）'}"
            f" @ {config.speaker_a.base_url or '（未配置）'}",
            f"- B 方配置（{b_label}）：{config.speaker_b.model or '（未配置）'}"
            f" @ {config.speaker_b.base_url or '（未配置）'}",
            f"- C 方配置（{c_label}）：{config.speaker_c.model or '（未配置）'}"
            f" @ {config.speaker_c.base_url or '（未配置）'}",
            f"- 滑动窗口：最近 {config.window_turns} 轮",
            f"- 评估间隔：每 {config.judge_interval} 轮由 C 监察一次",
            f"- 长期记忆：{'启用' if config.memory_enabled else '关闭'}",
            f"- 停止模式：{config.stop_mode.label}",
            "",
            "> 完整提示词见 prompts/ 目录，结构化事件见 events.jsonl。",
            f"> 下方为逐轮对话正文与 {c_label} C 的监查记录。",
            "",
        ]
        with self._lock:
            self.transcript_path.write_text("\n".join(lines), encoding="utf-8")

    # -- 事件写入 ----------------------------------------------------------

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def log_call(self, record: LlmCallRecord) -> None:
        """记录一次模型调用的全量留痕。

        存储优化（v2 评估 P1-5/P1-6）：
        - 完整提示词 + 原始响应（response_raw）写入单个 prompts.jsonl 分档
          （每个调用一行 JSONL），替代"每调用一个小 txt 文件"的小文件风暴；
        - events.jsonl 的 llm_call 事件不再内嵌 response_raw 大文本，
          只保留轻量字段（prompt_messages / response_text / usage / 等），
          并把原始响应标记为「存于 prompts.jsonl 的 seq=N」。
        原始信息完全没有丢：完整提示词与原始响应仍按 seq 可查。
        """
        seq = record.seq
        speaker = record.speaker

        # --- prompts.jsonl：完整提示词 + 原始响应（审查级留痕） ---
        prompt_blob = {
            "seq": seq,
            "turn": record.turn,
            "speaker": speaker,
            "timestamp": record.timestamp,
            "params": record.params,
            "prompt_messages": [
                {
                    "role": m.get("role"),
                    "content": self._scrub(str(m.get("content", ""))),
                }
                for m in record.prompt_messages
            ],
        }
        if record.response_raw is not None:
            prompt_blob["response_raw"] = self._scrub(
                json.dumps(record.response_raw, ensure_ascii=False)
            )
        line = json.dumps(prompt_blob, ensure_ascii=False)
        with self._lock:
            with self.prompts_jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

        # --- events.jsonl：轻量事件（不再带 response_raw 全量） ---
        event = {
            "type": "llm_call",
            "seq": seq,
            "turn": record.turn,
            "speaker": speaker,
            "timestamp": record.timestamp,
            "endpoint": record.endpoint,
            "model": record.model,
            "params": record.params,
            "prompt_messages": [
                {"role": m.get("role"), "content": self._scrub(str(m.get("content", "")))}
                for m in record.prompt_messages
            ],
            "prompt_file": f"prompts.jsonl#{seq}",
            "response_text": self._scrub(record.response_text),
            "latency_ms": record.latency_ms,
            "usage": record.usage,
            "status": record.status,
            "error": self._scrub(record.error),
        }
        if record.response_raw is not None:
            event["response_raw_saved"] = True
            event["response_raw_bytes"] = len(
                json.dumps(record.response_raw, ensure_ascii=False)
            )

        self._append_event(event)
        self._append_transcript_call(record)

    def log_judge(self, record: JudgeRecord) -> None:
        """把评估方 C 的一次评估写进事件流与对话稿。"""
        verdict = record.verdict
        label = DriftVerdict(verdict).label if verdict in {
            v.value for v in DriftVerdict
        } else verdict
        event = {
            "type": "judge",
            "turn": record.turn,
            "timestamp": record.timestamp,
            "verdict": verdict,
            "verdict_label": label,
            "reasons": list(record.reasons),
            "logic_conflicts": list(record.logic_conflicts),
            "chain_assessment": self._scrub(record.chain_assessment),
            "reminder": self._scrub(record.reminder),
            "memory_updates": [self._scrub(u) for u in record.memory_updates],
            "status": record.status,
            "error": self._scrub(record.error or ""),
        }
        self._append_event(event)

        if self.mode is DebateMode.DEVTEAM:
            c_title = "架构评测师 F 工程评估"
            reasons_title = "工程评估结论："
            chain_title = "架构·性能·安全评估："
            remind_title = "**指导 D 与 E：**"
        elif self.mode is DebateMode.BRAINSTORM:
            c_title = "引导者 C 阶段引导"
            reasons_title = "纠偏/判定理由："
            chain_title = "产出评估："
            remind_title = "**引导双方：**"
        else:
            c_title = "评估方 C 监察"
            reasons_title = "离题判定理由："
            chain_title = "推理链评估："
            remind_title = "**提醒双方：**"
        block = [
            "",
            f"### ⚖ {c_title}",
            "",
            f"- 轮次：第 {record.turn} 轮｜判定：**{label}**"
            f"｜状态：{record.status}",
            "",
        ]
        if record.error:
            block.append(f"> C 本次未能正常评估：{self._scrub(record.error)}")
            block.append("")
        if record.reasons:
            block.append(reasons_title)
            for r in record.reasons:
                block.append(f"- {self._scrub(r)}")
            block.append("")
        if record.logic_conflicts:
            block.append("逻辑/工程问题分析：")
            for c in record.logic_conflicts:
                block.append(f"- ⚠ {self._scrub(c)}")
            block.append("")
        if record.chain_assessment:
            block.append(f"{chain_title}{self._scrub(record.chain_assessment)}")
            block.append("")
        if record.reminder:
            block.append(f"{remind_title} {self._scrub(record.reminder)}")
            block.append("")
        if record.memory_updates:
            block.append("已更新长期记忆：")
            for u in record.memory_updates:
                block.append(f"- {self._scrub(u)}")
            block.append("")
        with self._lock:
            with self.transcript_path.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(block))

    def log_event(self, event_type: str, **fields: Any) -> None:
        """记录非调用类事件。"""
        event = {"type": event_type}
        event.update({k: self._scrub(str(v)) if isinstance(v, str) else v
                      for k, v in fields.items()})
        self._append_event(event)

    def log_turn_start(self, turn_index: int) -> None:
        """在轮次开始时写入标题。"""
        block = ["", f"## 第 {turn_index} 轮", ""]
        with self._lock:
            with self.transcript_path.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(block))

    def log_turn_end(self, turn: Turn, *, interrupted: bool = False) -> None:
        if interrupted:
            text = "本轮因用户停止而中止（未继续请求回答方）"
            block = ["", f"> ⏹ {text}", ""]
        elif turn.failed:
            block = ["", f"> ⚠ 本轮发生调用失败：{self._scrub(turn.error)}", ""]
        else:
            return
        with self._lock:
            with self.transcript_path.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(block))

    def _append_event(self, event: dict[str, Any]) -> None:
        line = json.dumps(event, ensure_ascii=False)
        with self._lock:
            self._rotate_events_if_needed()
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            seq = event.get("seq")
            if isinstance(seq, int) and seq > 0:
                self._persist_seq_cursor(seq)

    # -- 运行时状态快照（v2.6.0 实时保存 + 断点恢复） ---------------------

    STATE_FILE = "state.json"
    # A3 分卷：state.json 只保留最近 N 轮 turns，更早的轮次转存
    # state_pages/<turns_page_%03d.json> 分卷文件。恢复时按序合并，
    # 避免长时间运行后单文件线性膨胀（主会话 222 轮 → 3.2MB 诊断案例）。
    STATE_KEEP_TURNS = 40
    STATE_PAGES_DIR = "state_pages"
    STATE_PAGE_PREFIX = "turns_page_"

    def save_runtime_state(
        self,
        *,
        last_turn: int,
        stats_snapshot: dict[str, Any] | None = None,
        memory_export: dict[str, Any] | None = None,
        context_export: dict[str, Any] | None = None,
        c_reminder: str = "",
        mode: str = "",
        config_snapshot: dict[str, Any] | None = None,
    ) -> None:
        """把运行时状态原子写入会话目录 state.json。

        每轮结束 / 每次 C 判定后调用（实时保存）：即使程序被强杀，
        重启后也能从 state.json 恢复到中断前状态。

        context_export：ConversationContext.export_state() 的结果
        （全量 turns + 摘要块 + reminder + topic + mode）。
        config_snapshot：脱敏版配置快照（config.to_dict(mask=True)），
        恢复时用于还原运行期热更新参数（窗口/预算/摘要间隔等）。
        """
        payload = {
            "saved_at": datetime.now(timezone.utc).astimezone().isoformat(),
            "last_turn": int(last_turn or 0),
            "stats": stats_snapshot or {},
            "memory": memory_export or {},
            "context": context_export or {},
            "c_reminder": c_reminder or "",
            "mode": mode or self.mode.value if hasattr(self.mode, "value") else mode or "",
            "config": config_snapshot or {},
        }
        # ---- A3 分卷：turns 超过保留数时，旧轮移入 state_pages/ 分卷 ----
        ctx = payload.get("context") or {}
        turns_raw = ctx.get("turns") or []
        if len(turns_raw) > self.STATE_KEEP_TURNS:
            keep = self.STATE_KEEP_TURNS
            old_part = turns_raw[:-keep]   # 最早的部分 → 分卷
            recent_part = turns_raw[-keep:]  # 最近 keep 轮 → state.json
            if old_part:
                self._append_turns_page(old_part, payload.get("last_turn", 0))
            ctx["turns"] = recent_part
            # 记录分卷偏移量：恢复时按序拼接分卷 + 近期
            payload["context"]["turns_pages_last"] = payload.get("last_turn", 0)
            # v2.13.3：基准轮号 = 移入分卷的轮数（供摘要块真实轮号对齐）
            # 通过 state.json 落盘；恢复时 restore_state 依据
            # turns_pages_last - len(turns) 推算，此处无需额外字段。
        tmp = self.session_dir / (self.STATE_FILE + ".tmp")
        final = self.session_dir / self.STATE_FILE
        try:
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(final)  # 原子替换：避免写一半崩溃产生损坏文件
        except OSError:
            # 快照失败不阻断主流程；日志目录磁盘满时事件流照常工作。
            pass

    def _pages_dir(self) -> Path:
        return self.session_dir / self.STATE_PAGES_DIR

    def _turns_page_files(self) -> list[Path]:
        """按序号返回分卷文件（turns_page_001.json ... 排序）。"""
        d = self._pages_dir()
        if not d.is_dir():
            return []
        return sorted(d.glob(self.STATE_PAGE_PREFIX + "*.json"),
                      key=lambda p: int(p.stem.rsplit("_", 1)[-1]))

    def _append_turns_page(self, turns: list[dict[str, Any]], last_turn: int) -> None:
        """把旧轮 turns 追加进分卷（幂等：按 index 去重，不重复/不覆盖）。

        - 无分卷 → 新建第 001 卷；
        - 已有分卷 → 合并到最后卷（超过一容量则开新卷），
          合并前按 index 去重：已在任意分卷的轮不再写入；
        - 每次接收的是「全量窗口 turns 的前段（旧轮）」，去重保证
          分批写入（每轮实时保存）不会因轮次前移而重复或覆盖。
        """
        try:
            if not turns:
                return
            # 已存在的全部 index（分卷 ∪ 近期 state.json）
            known: dict[int, dict[str, Any]] = {}
            for pf in self._turns_page_files():
                try:
                    page = json.loads(pf.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                for t in page.get("turns") or []:
                    if isinstance(t, dict) and "index" in t:
                        known[int(t["index"])] = t
            new_turns = [
                t for t in turns
                if isinstance(t, dict) and "index" in t
                and int(t["index"]) not in known
            ]
            if not new_turns:
                return
            # 与既有分卷按 index 排序合并
            merged = sorted(known.values(), key=lambda t: int(t["index"]))
            merged.extend(new_turns)
            merged.sort(key=lambda t: int(t["index"]))
            # 按容量分卷
            d = self._pages_dir()
            d.mkdir(parents=True, exist_ok=True)
            cap = self.STATE_KEEP_TURNS
            chunks = [merged[i:i + cap] for i in range(0, len(merged), cap)]
            for idx, chunk in enumerate(chunks, start=1):
                self._write_page_file(idx, chunk, last_turn)
            # 删除多余旧卷（容量缩减时）
            files = self._turns_page_files()
            for pf in files[len(chunks):]:
                try:
                    pf.unlink()
                except Exception:  # noqa: BLE001  安全层拦截/占用等一律跳过
                    pass
        except OSError:
            # 分卷失败不阻断主流程（state.json 仍含最近轮）
            pass

    def _write_page_file(self, idx: int, turns: list[dict[str, Any]],
                         last_turn: int) -> None:
        try:
            d = self._pages_dir()
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"{self.STATE_PAGE_PREFIX}{idx:03d}.json"
            f.write_text(
                json.dumps({"last_turn": last_turn, "turns": turns},
                           ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass

    def load_runtime_state(self) -> dict[str, Any]:
        """读取最近一次运行时快照；无快照或损坏返回 {}。

        A3 分卷：state.json 只保留最近 N 轮，若存在 state_pages/ 分卷，
        则按序读取并拼回全量 turns（旧轮在前、近期在后），兼容旧格式
        （无分卷时直接返回既有内容）。
        """
        path = self.session_dir / self.STATE_FILE
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        # ---- A3 分卷合并 ----
        if data.get("context", {}).get("turns_pages_last"):
            try:
                seen: dict[int, dict[str, Any]] = {}
                for pf in self._turns_page_files():
                    try:
                        page = json.loads(pf.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    pt = page.get("turns") or []
                    if isinstance(pt, list):
                        for t in pt:
                            if isinstance(t, dict) and "index" in t:
                                idx = int(t["index"])
                                # 分卷只承载旧轮；同 index 以最近内容为准
                                seen[idx] = t
                recent = data.get("context", {}).get("turns") or []
                for t in recent:
                    if isinstance(t, dict) and "index" in t:
                        seen[int(t["index"])] = t
                merged = [seen[i] for i in sorted(seen)]
                data["context"]["turns"] = merged
                data["context"].pop("turns_pages_last", None)
            except Exception:  # noqa: BLE001
                # 分卷合并失败：保留 state.json 近期轮（可恢复核心状态）
                pass
        return data

    def _append_transcript_call(self, record: LlmCallRecord) -> None:
        mode = self.mode
        who = {
            Speaker.A.value: SpeakerRole.label(Speaker.A, mode) + " A",
            Speaker.B.value: SpeakerRole.label(Speaker.B, mode) + " B",
            Speaker.C.value: SpeakerRole.label(Speaker.C, mode) + " C",
        }[record.speaker]
        block = [
            f"### {who}（{record.model}）",
            "",
            f"- 耗时：{record.latency_ms} ms｜状态：{record.status}"
            f"｜tokens：{record.usage.get('total_tokens', 0)}",
            "",
        ]
        if record.status != "ok":
            block.append(f"> 错误：{self._scrub(record.error)}")
            block.append("")
        text = self._scrub(record.response_text or "（无内容）")
        block.append(text)
        block.append("")
        with self._lock:
            with self.transcript_path.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(block))

    # -- 导出 --------------------------------------------------------------

    def export_transcript(self, target: Path) -> Path:
        target = Path(target)
        target.write_text(
            self.transcript_path.read_text(encoding="utf-8"), encoding="utf-8"
        )
        return target

    def export_events(self, target: Path) -> Path:
        target = Path(target)
        target.write_text(
            self.events_path.read_text(encoding="utf-8"), encoding="utf-8"
        )
        return target

    def prompt_file_count(self) -> int:
        """已留痕的提示词条数（prompts.jsonl 行数，含历史的 prompts/ 分档）。"""
        count = 0
        if self.prompts_jsonl_path.exists():
            try:
                for _ in self.prompts_jsonl_path.open(encoding="utf-8"):
                    count += 1
            except OSError:
                pass
        count += len(list(self.prompts_dir.glob("*_prompt.txt")))
        return count

    def events(self) -> list[dict[str, Any]]:
        """读取全部事件（当前活动文件 + 归档），保持轮转后读取完整。"""
        out: list[dict[str, Any]] = []
        for path in self._event_files_ordered():
            if not path.exists():
                continue
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
            except OSError:
                continue
        return out


def create_session_dir(log_root: Path, session_id: str) -> Path:
    path = Path(log_root) / session_id
    path.mkdir(parents=True, exist_ok=True)
    return path
