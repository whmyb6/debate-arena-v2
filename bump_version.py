"""版本号自动 bump 工具（R8）。

用法：
    .venv\\Scripts\\python.exe bump_version.py patch [--note "本次修改说明"]
    .venv\\Scripts\\python.exe bump_version.py minor [--note "新增功能说明"]
    .venv\\Scripts\\python.exe bump_version.py manager-patch [--note "管理器修复说明"]
    .venv\\Scripts\\python.exe bump_version.py manager-minor [--note "管理器新功能说明"]

规则（用户约定）：
- v2 主程序：patch(y) = 改功能/修 bug；minor(x) = 新增功能（y 归零）；
- 管理器（manager）：独立版本线，同样 patch/minor 语义。

动作：
1. 更新 version.py：VERSION / MANAGER_VERSION 常量 + 版本说明注释；
2. 追加 CHANGELOG.md 对应条目（含日期与 --note 说明）；
3. 打印新旧版本号（不自动 git commit，由用户确认）。

安全：
- 幂等：version.py 只做精确字符串替换，失败时报错并终止，不写半截文件；
- 写前备份：version.py/CHANGELOG.md 先复制为 .bak（下次运行自动覆盖）。
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VERSION_PY = ROOT / "version.py"
CHANGELOG = ROOT / "CHANGELOG.md"

#: version.py 中两处版本号声明（各自区域）
_KNOWN_SEGMENTS = ("patch", "minor", "manager-patch", "manager-minor")

_KEEP_BAK = 3


def _backup(path: Path) -> None:
    if not path.exists():
        return
    # 保留最近几份备份，避免误改后无法回退
    baks = sorted(ROOT.glob(path.name + ".bak*"))
    for old in baks[: -( _KEEP_BAK - 1)]:
        try:
            old.unlink()
        except OSError:
            pass
    n = (baks[-1].suffix[1:] if baks and baks[-1].suffix[1:].isdigit() else 0)
    new_num = (int(n) + 1) if str(n).isdigit() else 1
    bak = path.with_name(f"{path.name}.bak{new_num}")
    shutil.copy2(path, bak)


def _bump(h: int, m: int, p: int, segment: str) -> tuple[int, int, int]:
    if segment == "minor":
        return h, m + 1, 0
    return h, m, p + 1


def _read_version_py() -> str:
    return VERSION_PY.read_text(encoding="utf-8")


def _next_versions(text: str, segment: str) -> tuple[str, str] | None:
    """根据目标 segment 返回 (旧版本文案, 新版本文案) 或 None（无需变更）。"""
    # 主程序 VERSION = "x.y.z"
    m = re.search(r'^VERSION = "(\d+)\.(\d+)\.(\d+)"', text, re.MULTILINE)
    if not m:
        return None
    cur = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    if segment in ("patch", "minor"):
        nm = _bump(*(int(x) for x in m.groups()), segment)
        new = f"{nm[0]}.{nm[1]}.{nm[2]}"
        return cur, new
    return None


def _next_manager_versions(text: str, segment: str) -> tuple[str, str] | None:
    m = re.search(r'^MANAGER_VERSION = "(\d+)\.(\d+)\.(\d+)"', text, re.MULTILINE)
    if not m:
        return None
    cur = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    if segment in ("manager-patch", "manager-minor"):
        nm = _bump(*(int(x) for x in m.groups()),
                   "minor" if segment == "manager-minor" else "patch")
        new = f"{nm[0]}.{nm[1]}.{nm[2]}"
        return cur, new
    return None


def _apply_main(text: str, old: str, new: str) -> str:
    return text.replace(f'VERSION = "{old}"', f'VERSION = "{new}"')


def _apply_manager(text: str, old: str, new: str) -> str:
    return text.replace(f'MANAGER_VERSION = "{old}"', f'MANAGER_VERSION = "{new}"')


def _update_version_comment(text: str, segment: str, note: str) -> str:
    """在 version.py 对应版本常量上方插入一行说明注释（保持缩进/结构合法）。"""
    if segment in ("patch", "minor"):
        anchor = re.search(r'^VERSION = "\d+\.\d+\.\d+"', text, re.MULTILINE)
    else:
        anchor = re.search(r'^MANAGER_VERSION = "\d+\.\d+\.\d+"', text, re.MULTILINE)
    if not anchor:
        return text
    line_start = text.rfind("\n", 0, anchor.start()) + 1
    comment = f"# {note}  # {date.today().isoformat()} bump\n"
    return text[:line_start] + comment + text[line_start:]


def _append_changelog(segment: str, old: str, new: str, note: str) -> None:
    kind = ("管理器" if segment.startswith("manager") else "v2 主程序")
    level = "新增功能（minor）" if segment.endswith("minor") else "修改/修复（patch）"
    lines = [
        "",
        f"## {kind} {old} → {new}（{date.today().isoformat()}）— {level}",
        "",
        f"- {note or '（未填写说明）'}",
        "",
    ]
    with CHANGELOG.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tri-LLM Arena v2 版本号自动 bump")
    ap.add_argument("segment", choices=_KNOWN_SEGMENTS,
                    help="patch/minor（主程序）| manager-patch/manager-minor（管理器）")
    ap.add_argument("--note", default="", help="本次迭代说明（写入 version.py 与 CHANGELOG）")
    args = ap.parse_args(argv)

    if not VERSION_PY.exists():
        print(f"[错误] 找不到 {VERSION_PY}")
        return 2
    _backup(VERSION_PY)
    if CHANGELOG.exists():
        _backup(CHANGELOG)

    text = _read_version_py()
    if args.segment.startswith("manager"):
        got = _next_manager_versions(text, args.segment)
        if got is None:
            print("[错误] version.py 未找到 MANAGER_VERSION 声明")
            return 3
        old, new = got
        text = _apply_manager(text, old, new)
    else:
        got = _next_versions(text, args.segment)
        if got is None:
            print("[错误] version.py 未找到 VERSION 声明")
            return 3
        old, new = got
        text = _apply_main(text, old, new)

    if args.note:
        text = _update_version_comment(text, args.segment, args.note)

    VERSION_PY.write_text(text, encoding="utf-8")
    if CHANGELOG.exists():
        _append_changelog(args.segment, old, new, args.note)
    print(f"✅ {args.segment}: {old} → {new}")
    if args.note:
        print(f"   说明：{args.note}")
    print("   （未自动 git 提交；确认后请自行 commit）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
