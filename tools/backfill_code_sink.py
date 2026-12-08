"""devteam 历史代码回溯补落盘工具（v2.14.0）。

背景
----
code_sink（v2.14.0）只对**之后**的新轮次生效。生产会话 20261207083756_01
从 turn 1 起 E 输出的代码一直以纯文本存在于 prompts.jsonl，磁盘上没有
真实文件。本工具把指定会话的全部 B 输出重放给 CodeSink，一次性把历史
代码落盘到 workspace/ 并建立 git 版本历史。

用法
----
    python tools/backfill_code_sink.py <会话目录> [--dry-run] [--turn 起始轮]

会话目录 = 任务日志根下含 prompts.jsonl / state.json 的会话目录
（如 dist/runner_logs/20261207083756_01/2026-12-07_09-33-55_497）。

输出
----
- 会话目录/workspace/（不存在则创建，含 .git 仓库）；
- 每轮一条 git commit（devteam turn N: ...）；
- 控制台逐块打印落盘/丢弃统计。

注意
----
- 只读 prompts.jsonl，不修改会话其他任何文件；
- 已存在的 workspace/ 会增量合并（按内容哈希去重，不覆写已一致文件）；
- 缺失 git 时降级为只落盘不提交。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from code_sink import CodeSink  # noqa: E402


def load_b_outputs(sess_dir: Path) -> list[tuple[int, str]]:
    """从 prompts.jsonl 读取全部 B（E 角色）回答文本。"""
    prompts = sess_dir / "prompts.jsonl"
    if not prompts.exists():
        print(f"[错误] 找不到 {prompts}")
        return []
    out: list[tuple[int, str]] = []
    with prompts.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("speaker") != "B":
                continue
            turn = int(obj.get("turn") or 0)
            for m in obj.get("prompt_messages", []) or []:
                if m.get("role") == "assistant" and m.get("content"):
                    out.append((turn, m["content"]))
            rt = obj.get("response_text") or ""
            if rt:
                out.append((turn, rt))
    out.sort(key=lambda x: x[0])
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="devteam 历史代码回溯补落盘")
    p.add_argument("session_dir", help="会话目录（含 prompts.jsonl）")
    p.add_argument("--dry-run", action="store_true", help="只统计不写盘")
    p.add_argument("--turn", type=int, default=1, help="从第几轮开始（默认 1）")
    args = p.parse_args(argv)

    sess = Path(args.session_dir)
    if not sess.exists():
        print(f"[错误] 会话目录不存在：{sess}")
        return 1

    texts = load_b_outputs(sess)
    if not texts:
        print("[警告] 未读取到任何 B 输出")
        return 1

    ws_root = sess / "workspace"
    if args.dry_run:
        # dry-run：解析到临时目录，验证提取能力但不触碰会话
        import tempfile
        tmp_ws = Path(tempfile.mkdtemp(prefix="cs_dryrun_"))
        sink = CodeSink(tmp_ws, enabled=True, auto_commit=False)
        ws_label = f"{ws_root}  [dry-run → 临时 {tmp_ws}]"
    else:
        sink = CodeSink(ws_root, enabled=True, auto_commit=True)
        ws_label = str(ws_root)
    print(f"会话：{sess}")
    print(f"B 文本块：{len(texts)}（从 turn {texts[0][0]} 到 {texts[-1][0]}）")
    print(f"目标工作区：{ws_label}")

    all_written: set[str] = set()
    by_turn: dict[int, int] = {}
    skipped = 0
    for turn, text in texts:
        if turn < args.turn:
            continue
        wfs = sink.process_b_output(text, turn=turn)
        for w in wfs:
            all_written.add(w.rel_path)
            by_turn[turn] = by_turn.get(turn, 0) + 1
        if wfs and not args.dry_run:
            sink.commit(turn=turn, files=wfs)
        if not wfs:
            skipped += 1

    print()
    print(f"落盘的唯一文件：{len(all_written)}")
    for f in sorted(all_written):
        print(f"  {f}")
    print(f"落盘轮次数：{len(by_turn)}（共写 {sum(by_turn.values())} 次）")
    print(f"无代码块/无路径标注的 B 输出块：{skipped}")
    if args.dry_run:
        print("\n[dry-run] 未写入任何文件。")
    else:
        n_commits = 0
        try:
            import subprocess
            r = subprocess.run(["git", "rev-list", "--count", "HEAD"],
                               cwd=str(ws_root), capture_output=True, text=True,
                               timeout=15)
            if r.returncode == 0:
                n_commits = int(r.stdout.strip() or 0)
        except Exception:
            pass
        print(f"\ngit 提交数：{n_commits}")
        print("完成。workspace 即为该会话的代码仓库。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
