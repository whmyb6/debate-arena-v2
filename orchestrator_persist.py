"""编排器持久化 mixin（A5：从 orchestrator.py 拆出的快照/恢复子模块）。

职责：
- _persist_config：参数热更新后同步落盘；
- _persist_runtime_state：每轮结束把运行时状态原子写入 state.json（实时保存）；
- resume_from_state：从已落盘快照（含 A3 state_pages 分卷合并）重建编排器。

拆分原则：
- 保持 Orchestrator 类公开接口完全不变（mixin 注入，调用方零改动）；
- 本模块不持有会话业务逻辑，只做「序列化 ↔ 磁盘 ↔ 反序列化」；
- 所有方法通过 self 访问宿主 Orchestrator 的既有属性/方法。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from config import save_config
from models import SessionConfig, SpeakerConfig


class OrchestratorPersistMixin:
    """快照/恢复 mixin。宿主 Orchestrator 需具备：config / ctx / stats /
    memory / journal / session_dir 等属性。"""

    def _persist_config(self) -> None:
        """参数热更新后同步落盘（v2 评估 P2-11），重启后保留运行期调整；
        失败不阻断主流程。"""
        try:
            save_config(self.config, include_secrets=False)
        except Exception:  # noqa: BLE001
            pass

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
        except Exception:  # noqa: BLE001
            pass

    @classmethod
    def resume_from_state(
        cls,
        session_dir: str | Path,
        *,
        config: SessionConfig | None = None,
        on_event=None,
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
        from journal import Journal as _J  # 延迟导入避免模块级循环

        sdir = Path(session_dir)
        state: dict[str, Any] = {}
        try:
            # A3 分卷：通过 Journal 的加载器合并 state_pages 分卷，
            # 得到全量 turns（老会话无分卷时行为与之前完全一致）。
            probe = _J.__new__(_J)
            probe.session_dir = sdir
            state = probe.load_runtime_state()
        except (OSError, json.JSONDecodeError):
            state = {}

        # ---- 配置解析 ----
        resolved = config
        if resolved is None:
            snap_cfg = state.get("config")
            if isinstance(snap_cfg, dict) and snap_cfg:
                try:
                    resolved = SessionConfig.from_dict(snap_cfg)
                except Exception:  # noqa: BLE001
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
            except Exception:  # noqa: BLE001
                pass
        # 延迟导入 Orchestrator 本身以完成类方法绑定
        from orchestrator import Orchestrator, _create_from_state

        inst = _create_from_state(
            resolved, on_event=on_event, log_root=log_root,
        )

        # ---- 会话目录对齐：继续写原会话目录（同一场会话） ----
        if state and sdir.exists():
            try:
                inst.session_dir = sdir
                # 复用原 Journal（resume 模式：不覆盖 transcript，seq 续号）
                inst.journal = _J(sdir, resolved, resume=True)
                # v2.14.0：重建 code_sink 时复用原会话 workspace 仓库，
                # 保证断点续跑后代码历史与 git 提交延续（不是另起空仓库）。
                if inst.code_sink is not None:
                    from code_sink import CodeSink

                    inst.code_sink = CodeSink(
                        sdir / "workspace",
                        topic=resolved.topic,
                        enabled=resolved.code_sink_enabled,
                        auto_commit=resolved.code_sink_auto_commit,
                    )
                # v2.14.3：重建执行沙箱（复用同一 workspace，真实验证继续生效）。
                if inst.exec_sandbox is not None:
                    from exec_sandbox import ExecSandbox

                    inst.exec_sandbox = ExecSandbox(sdir / "workspace")
            except OSError:
                # 目录不可写时回退到新会话目录（快照已无法续写）
                pass

        # ---- 恢复 context / memory / stats ----
        ctx_state = state.get("context")
        if isinstance(ctx_state, dict):
            try:
                inst.ctx.restore_state(ctx_state)
            except Exception:  # noqa: BLE001
                pass
        mem_state = state.get("memory")
        if isinstance(mem_state, dict) and inst.config.memory_enabled:
            try:
                inst.memory.restore(mem_state)
            except Exception:  # noqa: BLE001
                pass
        stats_state = state.get("stats")
        if isinstance(stats_state, dict):
            try:
                inst.stats.restore(stats_state)
            except Exception:  # noqa: BLE001
                pass

        # last_turn / 判定计数与快照对齐（GUI 的 resume 调用 start 即续跑）
        inst._judgement_count = int(inst.stats.judgements)
        return inst
