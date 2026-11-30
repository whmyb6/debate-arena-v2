"""大模型对话博弈系统 v2（增强版）—— 程序入口。

与 v1 的差异：新增评估方 C（三方对弈 A/B/C）。
运行方式（必须使用项目自带的虚拟环境）：
    .venv\\Scripts\\python.exe main.py

self-check 与 v1 一致：版本自检 + 依赖自检。
"""

from __future__ import annotations

import sys
from pathlib import Path

MIN_PY = (3, 9)
KNOWN_BAD = {(3, 13), (3, 14)}


def check_python() -> None:
    ver = sys.version_info[:2]
    if ver < MIN_PY:
        print(f"[错误] 需要 Python {MIN_PY[0]}.{MIN_PY[1]} 或更高，当前 {ver[0]}.{ver[1]}")
        raise SystemExit(2)
    if ver in KNOWN_BAD:
        print(
            f"[警告] 当前 Python {ver[0]}.{ver[1]} 与 PySide6 不兼容。\n"
            f"       请改用项目虚拟环境运行：\n"
            f"         .venv\\Scripts\\python.exe main.py"
        )


def check_dependency() -> None:
    try:
        import PySide6  # noqa: F401
    except ImportError:
        print(
            "[错误] 未找到 PySide6。\n"
            "       项目已自带虚拟环境，请用它运行：\n"
            "         .venv\\Scripts\\python.exe main.py\n"
            "       若虚拟环境缺失，重建方式：\n"
            '         "C:\\Users\\Administrator\\AppData\\Local\\Programs\\Python\\Python311\\python.exe" -m venv .venv\n'
            "         .venv\\Scripts\\python.exe -m pip install PySide6"
        )
        raise SystemExit(3)


def main() -> int:
    check_python()
    check_dependency()

    root = Path(__file__).resolve().parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    from gui import run_app

    return run_app()


if __name__ == "__main__":
    raise SystemExit(main())
