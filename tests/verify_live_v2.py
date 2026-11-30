"""真实通道验证（v2）：经 8788 网关跑 5 轮三方对弈（1 次 C 评估）。

仅用于交付前确认真实链路（A/B 模型调用 + C JSON 解析 + 记忆更新闭环）。
5 轮即停，不消耗大量算力。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config import load_config  # noqa: E402
from orchestrator import Orchestrator  # noqa: E402


def main() -> int:
    cfg = load_config()
    # 强制只跑 5 轮，且第 5 轮触发 C 评估
    cfg.judge_interval = 5
    cfg.max_retries = 1
    cfg.stall_pause_threshold = 3
    cfg.window_turns = 10

    print("=== v2 真实通道验证 ===")
    print(f"辩题：{cfg.topic}")
    print(f"A/B/C 模型：{cfg.speaker_a.model} / {cfg.speaker_b.model} / {cfg.speaker_c.model}")

    events: list[tuple[str, dict]] = []

    def on_event(t: str, p: dict) -> None:
        events.append((t, p))
        if t in ("log", "judge"):
            if p.get("level") in ("warning", "error"):
                print(f"  [!] {t}: {p.get('message', p)}")
        if t == "judge":
            print(f"  [判决] 第{p.get('turn')}轮 C判定={p.get('verdict_label')}")
            if p.get("logic_conflicts"):
                print(f"        逻辑矛盾: {p.get('logic_conflicts')}")
            if p.get("reminder"):
                print(f"        提醒: {p.get('reminder')}")

    orch = Orchestrator(cfg, on_event=on_event)
    # 提权到真实网关
    orch.client_a = orch.client_a
    orch.client_b = orch.client_b
    orch.judicator.client = orch.judicator.client

    orch.run_synchronously(max_turns=5)

    snap = orch.stats.snapshot()
    print("\n=== 结果 ===")
    print(f"完成轮次：{snap['turns_completed']}  失败：{snap['turns_failed']}")
    print(f"C 评估次数：{snap['judgements']}")
    print(f"tokens：A={snap['a_tokens']} B={snap['b_tokens']} C={snap['c_tokens']}")
    print(f"累计：{snap['total_tokens']}（估算={snap['estimated']}）")
    mstat = orch.memory.stats()
    print(f"长期记忆：论点{mstat['arguments']}/共识{mstat['consensus']}/冲突{mstat['conflicts']}")

    judge_evs = [p for t, p in events if t == "judge"]
    result = 0 if (snap["judgements"] >= 1 and mstat["arguments"] >= 1) else 1
    if judge_evs:
        jp = judge_evs[-1]
        print(f"\n最新C判定详情：{json.dumps(jp.get('reasons'), ensure_ascii=False)}")

    # 展示对话开头两轮
    up = orch.journal.transcript_path.read_text(encoding="utf-8")
    print(f"\n记录文件：{orch.session_dir}")
    print("（对话见 transcript.md / events.jsonl）")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
