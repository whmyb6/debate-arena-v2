"""头脑风暴模式真实通道验证（5 轮，跑完即停，不启动长对话）。

验证内容：
1. 开场：引导者 C 出题（kickoff）→ 生成子问题与开局路线图；
2. A 作为发散方产出新想法；
3. B 作为挑战方挑战并补强；
4. 第 3 轮（judge_interval=3）C 做阶段引导（纠偏/总结/下一步方向）；
5. 记忆积累、transcript/事件留痕含"引导者"。

注意：会向 8788 网关发起真实调用（少量算力），与 v1 项目共享网关但不影响其运行。
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config import load_config
from context import ConversationContext
from orchestrator import Orchestrator


def main() -> int:
    from models import DebateMode, SessionConfig
    from config import LOG_DIR

    config = load_config()
    # 无论 config.json 是什么，这里显式锁定头脑风暴模式 + 短窗口，5 轮即停
    config.mode = DebateMode.BRAINSTORM
    config.window_turns = 20
    config.context_budget_chars = 160000
    config.judge_interval = 3
    config.summary_interval = 0
    config.anchor_interval = 0
    config.max_retries = 2

    print(f"[verify] 主题: {config.topic}")
    print(f"[verify] A={config.speaker_a.model} B={config.speaker_b.model} C={config.speaker_c.model}")
    print(f"[verify] 模式: {config.mode.label} | judge_interval={config.judge_interval}")

    events: list[tuple[str, dict]] = []

    def on_event(t: str, p: dict) -> None:
        events.append((t, p))

    orch = Orchestrator(config, on_event=on_event, log_root=LOG_DIR)
    orch.run_synchronously(max_turns=5)

    print("\n===== 验证结果 =====")
    print(f"[ok] 完成轮次: {orch.stats.turns_completed} | 失败: {orch.stats.turns_failed}")
    print(f"[ok] C 引导次数: {orch.stats.judgements} (含开场1次 + 第3轮1次 = 2)")

    # 1) 开场出题
    judges = [p for t, p in events if t == "judge"]
    if judges:
        first = judges[0]
        print(f"[ok] 开场出题子问题数: {len(first.get('reasons', []))}")
        for i, r in enumerate(first.get("reasons", []), 1):
            print(f"    子问题{i}: {r[:80]}")
        print(f"[ok] 开场引导: {str(first.get('reminder',''))[:120]}")
    else:
        print("[!!] 未产生 judge 事件")

    # 2) 阶段引导（第3轮）
    if len(judges) >= 2:
        second = judges[-1]
        print(f"[ok] 第{second.get('turn')}轮阶段引导判定: {second.get('verdict_label')}")
        if second.get("logic_conflicts"):
            for c in second["logic_conflicts"]:
                print(f"    逻辑分析: {c[:120]}")
        print(f"[ok] 阶段总结/引导: {str(second.get('chain_assessment',''))[:120]}")
        print(f"[ok] 下一步引导: {str(second.get('reminder',''))[:120]}")

    # 3) 记忆
    mem = orch.memory.stats()
    print(f"[ok] 记忆: 论点{mem['arguments']} 共识{mem['consensus']} 冲突{mem['conflicts']} 检查点{mem['checkpoints']}")
    print(f"[ok] 子议题关键词: {orch.memory.topic_keys[:6]}")

    # 4) transcript 检查
    text = orch.journal.transcript_path.read_text(encoding="utf-8")
    for key in ("头脑风暴记录", "引导者 C 阶段引导", "发散方 A", "挑战方 B", "引导双方"):
        mark = "✔" if key in text else "✘"
        print(f"[{mark}] transcript 含「{key}」")
    evs = orch.journal.events()
    start = next((e for e in evs if e.get("type") == "session_start"), {})
    print(f"[{'✔' if start.get('mode')=='brainstorm' else '✘'}] session_start mode=brainstorm")
    print(f"[✔] 会话目录: {orch.session_dir}")
    # 展示 A/B 发言
    msgs = [p for t, p in events if t == "message"]
    print("\n===== 对话预览（前几轮）=====")
    for m in msgs[:6]:
        print(f"[{m.get('speaker')}·第{m.get('turn')}轮] {m.get('text','')[:100]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
