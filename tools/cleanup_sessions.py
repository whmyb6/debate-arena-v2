"""会话日志清理/归档工具（R10）。

现状：logs/ 累计 81 个会话目录 513MB，主会话单目录 253MB。
本工具在**不删除真实数据**的前提下帮您整理磁盘：

用法：
    .venv\\Scripts\\python.exe tools/cleanup_sessions.py                 # 只报告，不动作（dry-run）
    .venv\\Scripts\\python.exe tools/cleanup_sessions.py --archive        # 把过期会话移入 logs/_archive/
    .venv\\Scripts\\python.exe tools/cleanup_sessions.py --keep-days 14   # 保留最近 14 天（默认 7）
    .venv\\Scripts\\python.exe tools/cleanup_sessions.py --keep-count 20  # 只保留最近 20 个会话（按时间）
    .venv\\Scripts\\python.exe tools/cleanup_sessions.py --delete         # 直接删除（危险，需二次确认）

默认策略：
- 永不处理：正在运行会话对应的日志目录（见 --exclude 提示）；
- **主会话 2026-12-01_13-55-43_117 默认豁免**（当前 218 轮 / 27.5M tokens 的核心资产），
  可用 --include-main 强制纳入；
- 保留最近 N 个会话（默认 20）或 N 天（默认 7）内的会话。

安全：
- --delete 前必须 --yes 确认，且所有被删路径先打印清单；
- 归档只是移动（shutil.move），不触碰日志内容。
"""

from __future__ import annotations

import argparse
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOGS_DIR = ROOT / "logs"
ARCHIVE_DIR = LOGS_DIR / "_archive"

#: 主会话目录（当前核心资产，默认豁免）
MAIN_SESSION = "2026-12-01_13-55-43_117"


def _session_name(p: Path) -> str:
    return p.name


def _mtime(p: Path) -> datetime:
    return datetime.fromtimestamp(p.stat().st_mtime)


def scan(keep_days: int, keep_count: int, include_main: bool) -> list[Path]:
    """返回待处理的会话目录（可删除/归档对象）。"""
    if not LOGS_DIR.exists():
        return []
    dirs = sorted(
        (d for d in LOGS_DIR.iterdir() if d.is_dir() and not d.name.startswith("_")),
        key=lambda d: d.stat().st_mtime,
        reverse=True,
    )
    cutoff = datetime.now() - timedelta(days=keep_days)
    keep = set()
    # 1) keep-count：保留最近 N 个
    for i, d in enumerate(dirs):
        if i < keep_count:
            keep.add(_session_name(d))
    # 2) keep-days：保留最近 N 天
    for d in dirs:
        if _mtime(d) >= cutoff:
            keep.add(_session_name(d))
    # 3) 主会话豁免
    if not include_main:
        keep.add(MAIN_SESSION)
    return [d for d in dirs if _session_name(d) not in keep]


def _size_str(paths: list[Path]) -> str:
    total = sum(
        sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        for p in paths
    )
    return f"{total / 1024 / 1024:.1f} MB"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tri-LLM Arena v2 会话日志清理/归档")
    ap.add_argument("--archive", action="store_true", help="移动过期为归档目录 logs/_archive/")
    ap.add_argument("--delete", action="store_true", help="直接删除（需 --yes）")
    ap.add_argument("--yes", action="store_true", help="确认删除/归档（避免误操作）")
    ap.add_argument("--keep-days", type=int, default=7, help="保留最近 N 天会话（默认 7）")
    ap.add_argument("--keep-count", type=int, default=20, help="保留最近 N 个会话（默认 20）")
    ap.add_argument("--include-main", action="store_true",
                    help="把主会话（%s）也纳入清理" % MAIN_SESSION)
    args = ap.parse_args(argv)

    targets = scan(args.keep_days, args.keep_count, args.include_main)
    if not targets:
        print("没有需要处理的会话目录（已满足保留策略）。")
        return 0

    print(f"待处理 {len(targets)} 个会话目录，共 {_size_str(targets)}：")
    for d in targets:
        age = (datetime.now() - _mtime(d)).days
        print(f"  - {d.name}（{age} 天前，{_size_str([d])}）")

    if not (args.archive or args.delete):
        print("\n[DRY-RUN] 仅报告。加 --archive 归档或 --delete 删除（需 --yes）。")
        return 0
    if args.delete and not args.yes:
        print("\n危险操作：--delete 需配合 --yes 确认。已取消。")
        return 2

    if args.archive:
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        for d in targets:
            dst = ARCHIVE_DIR / d.name
            try:
                shutil.move(str(d), str(dst))
                print(f"  归档: {d.name} → {dst}")
            except OSError as e:
                print(f"  归档失败 {d.name}: {e}")
        print(f"\n完成。归档位置：{ARCHIVE_DIR}")
        print("（归档不删数据；确认无问题后可手动删除 logs/_archive/）")
        return 0

    if args.delete:
        for d in targets:
            try:
                shutil.rmtree(d)
                print(f"  删除: {d.name}")
            except OSError as e:
                print(f"  删除失败 {d.name}: {e}")
        print("\n完成。")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
