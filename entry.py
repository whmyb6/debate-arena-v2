"""唯一启动入口：单 exe 同时承载「管理器」与「博弈模块」两个角色。

角色分派规则（PyInstaller 打包后即 dist/大模型三人博弈系统.exe）：
- 无特殊参数启动            → 管理器（manager_gui.run_manager）
- 带 --role game 启动       → 博弈模块（gui.run_app）——管理器拉起子任务时
  用 `当前 exe + --role game` 复用它自己，不再依赖独立博弈 exe。

参数传递（重要，PyInstaller onefile 兼容约束）：
- PyInstaller onefile bootloader 在 Windows 上**传递 ≥3 个命令行参数时子进程
  会静默启动失败**（2 个参数 - 如 `--role game` - 正常）。因此业务参数
  （--config/--topic/--window-title/...）一律由管理器通过**环境变量**
  `LLMA_TASK_ARGS`（JSON 数组）传给子进程，命令行只保留 `--role game`。
- 子进程启动时：命令行参数与 LLMA_TASK_ARGS 合并（命令行优先）。

源码模式下同样可用：python entry.py [--role game ...] / pythonw entry.py。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# ---------------------------------------------------------------- 角色判定
ROLE_MANAGER = "manager"   # 默认：管理器（主窗口）
ROLE_GAME = "game"         # 博弈模块（gui.py 主界面）

_ROLE_FLAG = "--role"
_TASK_ARGS_ENV = "LLMA_TASK_ARGS"   # 环境变量传参通道（JSON 数组，命令行后续拼接）


def _probe(msg: str) -> None:
    """调试探针：windowed exe 无控制台，日志写到 exe 同目录/runner_logs/entry_probe.log。"""
    try:
        from pathlib import Path
        import sys as _sys
        _base = Path(_sys.executable).resolve().parent if getattr(_sys, "frozen", False) \
            else Path(__file__).resolve().parent
        _d = _base / "runner_logs"
        _d.mkdir(parents=True, exist_ok=True)
        with open(_d / "entry_probe.log", "a", encoding="utf-8") as f:
            f.write(f"{msg}\n")
    except Exception:
        pass


def _extract_role(argv: list[str]) -> tuple[str, list[str]]:
    """从 argv 提取 --role <值>，返回 (role, 剩余 argv)。

    --role 后一个 token 是角色值；两者都从返回值里移除。
    """
    role = ROLE_MANAGER
    rest: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == _ROLE_FLAG:
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                role = argv[i + 1]
                i += 2
                continue
            i += 1  # 缺值：忽略该 flag
            continue
        rest.append(arg)
    return role, rest


def _merge_env_task_args(rest: list[str]) -> list[str]:
    """合并环境变量 LLMA_TASK_ARGS 中的业务参数（命令行 rest 优先）。

    管理器把子任务业务参数写入该环境变量（JSON 数组），避免 onefile
    bootloader 多参数传递失败。返回合并后的参数列表：
       env_args + rest（rest 在后面，重复参数以 rest 为准）。
    """
    raw = os.environ.get(_TASK_ARGS_ENV, "")
    if not raw.strip():
        return rest
    try:
        env_args = json.loads(raw)
        if not isinstance(env_args, list):
            return rest
    except Exception:
        return rest
    # 命令行参数优先：剔除 env 中与 rest 重复的 --key 对
    rest_keys = {a for a in rest if a.startswith("--")}
    merged: list[str] = []
    i = 0
    while i < len(env_args):
        a = env_args[i]
        if a.startswith("--") and a in rest_keys:
            i += 2  # 跳过该 flag 及其值（以命令行为准）
            continue
        merged.append(a)
        i += 1
    return merged + rest


def main(argv: list[str] | None = None) -> int:
    argv = list(argv if argv is not None else sys.argv)
    # 剥离 argv[0]（脚本/exe 路径本身），后续统一处理业务参数
    args = argv[1:] if argv else []
    role, rest = _extract_role(args)
    _probe("entry.main: argv=%s role=%s rest=%s" % (argv, role, rest))

    if role == ROLE_GAME:
        # 博弈模块：gui.run_app 期望 argv 形式为 [程序名, ...业务参数]。
        # rest 已剥离 --role；再合并环境变量通道的 LLMA_TASK_ARGS。
        rest = _merge_env_task_args(rest)
        _probe("entry: role=game, merged_rest=%s" % (rest,))
        import gui
        _probe("entry: gui imported")
        try:
            _argv = [argv[0] if argv else __file__] + rest
            _probe("entry: calling gui.run_app(%s)" % (_argv,))
            return gui.run_app(_argv)
        except Exception:
            # windowed exe 无控制台：异常落盘到 runner_logs/gui_crash.log 便于排查
            import traceback
            try:
                from version import get_data_root
                _crash_dir = get_data_root() / "runner_logs"
                _crash_dir.mkdir(parents=True, exist_ok=True)
                (_crash_dir / "gui_crash.log").write_text(
                    "".join(traceback.format_exc()), encoding="utf-8")
            except Exception:
                pass
            raise

    # 默认：管理器
    import manager_gui
    return manager_gui.run_manager()


if __name__ == "__main__":
    raise SystemExit(main())
