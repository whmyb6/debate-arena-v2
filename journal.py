"""日志留痕（v2）：完整提示词、原始响应、结构化事件流、C 评估记录。

在 v1 基础上新增：
- log_judge(record)：把评估方 C 的一次评估写入 transcript 与事件流
  （verdict / reasons / logic_conflicts / chain_assessment / reminder）；
- 会话信息中加入 C 方配置与记忆开关描述。

安全约定与 v1 一致：密钥一律脱敏后才写盘。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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

    def _recover_last_seq(self) -> int:
        """从既有事件流中找回最后已用的 seq（断点续跑时续号）。"""
        last = 0
        if not self.events_path.exists():
            return 0
        try:
            with self.events_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    seq = item.get("seq")
                    if isinstance(seq, int) and seq > last:
                        last = seq
        except OSError:
            return 0
        return last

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
        title = "头脑风暴记录" if mode is DebateMode.BRAINSTORM else "对话博弈记录"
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

        c_title = "引导者 C 阶段引导" if self.mode is DebateMode.BRAINSTORM else "评估方 C 监察"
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
            reasons_title = "纠偏/判定理由：" if self.mode is DebateMode.BRAINSTORM else "离题判定理由："
            block.append(reasons_title)
            for r in record.reasons:
                block.append(f"- {self._scrub(r)}")
            block.append("")
        if record.logic_conflicts:
            block.append("逻辑一致性分析：")
            for c in record.logic_conflicts:
                block.append(f"- ⚠ {self._scrub(c)}")
            block.append("")
        if record.chain_assessment:
            chain_title = "产出评估：" if self.mode is DebateMode.BRAINSTORM else "推理链评估："
            block.append(f"{chain_title}{self._scrub(record.chain_assessment)}")
            block.append("")
        if record.reminder:
            remind_title = "**引导双方：**" if self.mode is DebateMode.BRAINSTORM else "**提醒双方：**"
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
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    # -- 运行时状态快照（v2.6.0 实时保存 + 断点恢复） ---------------------

    STATE_FILE = "state.json"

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

    def load_runtime_state(self) -> dict[str, Any]:
        """读取最近一次运行时快照；无快照或损坏返回 {}。"""
        path = self.session_dir / self.STATE_FILE
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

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
        if not self.events_path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self.events_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out


def create_session_dir(log_root: Path, session_id: str) -> Path:
    path = Path(log_root) / session_id
    path.mkdir(parents=True, exist_ok=True)
    return path
