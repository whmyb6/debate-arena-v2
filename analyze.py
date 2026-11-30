"""会话日志分析工具（v2 评估 P2-13）。

从一次会话的 events.jsonl / transcript.md / memory.json 生成结构化统计报告：
- 基础情况：时间跨度、轮次、C 评估次数、token 用量；
- 时间分布：每轮耗时、累计曲线；
- C 评估历史：判定分布（on_topic/drifting/severely_off）、逻辑矛盾数；
- 记忆概况：论点/共识/冲突/检查点（若 memory.json 存在）；
- 话题漂移预警：统计 drifting+severely_off 占比与出现轮次。

用法：
    .venv\\Scripts\\python.exe analyze.py logs/<会话目录> [-o report.md]
    .venv\\Scripts\\python.exe analyze.py logs/<会话目录> --json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path


def load_events(session_dir: Path) -> tuple[list[dict], list[dict], list[dict]]:
    """返回 (llm_calls, judges, others)。事件缺失时返回空列表不报错。"""
    events_path = session_dir / "events.jsonl"
    if not events_path.exists():
        return [], [], []
    llm: list[dict] = []
    judge: list[dict] = []
    other: list[dict] = []
    for line in events_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "llm_call":
            llm.append(ev)
        elif ev.get("type") == "judge":
            judge.append(ev)
        else:
            other.append(ev)
    return llm, judge, other


def build_report(session_dir: Path) -> dict:
    llm, judges, others = load_events(session_dir)
    out: dict = {
        "session": str(session_dir),
        "llm_calls": len(llm),
        "judgements": len(judges),
        "events_total": len(llm) + len(judges) + len(others),
        "by_speaker": {},
        "latency_ms": {"mean": 0, "max": 0, "median": 0},
        "tokens": {"prompt": 0, "completion": 0, "total": 0},
        "verdicts": {"on_topic": 0, "drifting": 0, "severely_off": 0},
        "logic_conflicts": sum(len(j.get("logic_conflicts") or []) for j in judges),
        "drift_turns": [],
        "error_calls": 0,
        "memory": None,
    }

    for e in llm:
        sp = e.get("speaker", "?")
        b = out["by_speaker"].setdefault(sp, {"calls": 0, "tokens": 0, "errors": 0})
        b["calls"] += 1
        usage = e.get("usage") or {}
        pt = int(usage.get("prompt_tokens", 0) or 0)
        ct = int(usage.get("completion_tokens", 0) or 0)
        out["tokens"]["prompt"] += pt
        out["tokens"]["completion"] += ct
        out["tokens"]["total"] += pt + ct
        b["tokens"] += pt + ct
        if e.get("status") != "ok":
            out["error_calls"] += 1
            b["errors"] += 1
        lat = int(e.get("latency_ms") or 0)
        out["latency_ms"]["max"] = max(out["latency_ms"]["max"], lat)
        out["latency_ms"]["mean"] += lat
    if llm:
        out["latency_ms"]["mean"] = int(out["latency_ms"]["mean"] / len(llm))
        lats = sorted(int(e.get("latency_ms") or 0) for e in llm)
        out["latency_ms"]["median"] = lats[len(lats) // 2]

    for j in judges:
        verdict = j.get("verdict", "on_topic")
        if verdict in out["verdicts"]:
            out["verdicts"][verdict] += 1
            if verdict in ("drifting", "severely_off"):
                out["drift_turns"].append(int(j.get("turn", 0)))

    mem_path = session_dir / "memory.json"
    if mem_path.exists():
        try:
            mem = json.loads(mem_path.read_text(encoding="utf-8"))
            out["memory"] = {
                "topic": mem.get("topic", ""),
                "arguments": len(mem.get("arguments", [])),
                "consensus": len(mem.get("consensus", [])),
                "conflicts": len(mem.get("conflicts", [])),
                "checkpoints": len(mem.get("checkpoints", [])),
            }
        except (OSError, json.JSONDecodeError):
            out["memory"] = None
    return out


def render_markdown(r: dict) -> str:
    drift_ratio = 0.0
    if r["judgements"]:
        drift_ratio = (
            r["verdicts"]["drifting"] + r["verdicts"]["severely_off"]
        ) / r["judgements"] * 100
    rows = [
        "# 会话分析报告",
        "",
        f"- 会话目录：`{r['session']}`",
        f"- 模型调用：{r['llm_calls']} 次　·　C 评估：{r['judgements']} 次"
        f"　·　事件总数：{r['events_total']}",
        "",
        "## Token 用量",
        "",
        f"| 项 | 值 |",
        "| --- | --- |",
        f"| prompt tokens | {r['tokens']['prompt']:,} |",
        f"| completion tokens | {r['tokens']['completion']:,} |",
        f"| **合计** | **{r['tokens']['total']:,}** |",
        "",
    ]
    if r["by_speaker"]:
        rows += ["## 按发言方统计", "", "| 发言方 | 调用数 | token | 失败 |", "| --- | --- | --- | --- |"]
        for sp in sorted(r["by_speaker"]):
            b = r["by_speaker"][sp]
            rows.append(
                f"| {sp} | {b['calls']} | {b['tokens']:,} | {b['errors']} |"
            )
        rows.append("")
    rows += [
        "## 延迟",
        "",
        f"- 平均 {r['latency_ms']['mean']} ms　·　中位数 {r['latency_ms']['median']} ms"
        f"　·　最大 {r['latency_ms']['max']} ms",
        "",
        "## C 评估",
        "",
        f"- 判定：未离题 {r['verdicts']['on_topic']} / 轻度漂移 {r['verdicts']['drifting']}"
        f" / 严重离题 {r['verdicts']['severely_off']}",
        f"- 漂移占比：**{drift_ratio:.1f}%**（C 评估中）",
        f"- 逻辑冲突：共 {r['logic_conflicts']} 条",
    ]
    if r["drift_turns"]:
        rows.append(f"- 漂移轮次：{r['drift_turns']}")
    rows.append("")
    if r["memory"]:
        m = r["memory"]
        rows += [
            "## 长期记忆",
            "",
            f"- 论点 {m['arguments']} ／ 共识 {m['consensus']} ／ 冲突 {m['conflicts']}"
            f" ／ 检查点 {m['checkpoints']}",
            f"- 主题：{m['topic'][:80]}",
            "",
        ]
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="v2 会话日志分析")
    p.add_argument("session_dir", help="会话日志目录（含 events.jsonl）")
    p.add_argument("-o", "--output", default=None, help="输出 Markdown 报告路径")
    p.add_argument("--json", action="store_true", help="输出 JSON 统计")
    args = p.parse_args(argv)

    session_dir = Path(args.session_dir)
    if not session_dir.exists():
        print(f"[错误] 目录不存在：{session_dir}", file=sys.stderr)
        return 2
    report = build_report(session_dir)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    md = render_markdown(report)
    if args.output:
        Path(args.output).write_text(md, encoding="utf-8")
        print(f"已写出报告：{args.output}")
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
