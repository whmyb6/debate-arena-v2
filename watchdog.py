"""V2 对弈系统看门狗守护进程（watchdog）。

⚠️ 2026-12-02 起：v2 会话启动权已收归多任务管理器（manager_gui.py / task_runner.py）。
本 watchdog 不再作为 v2 的拉起源使用——v2 的启动/恢复/停止一律通过管理器
（「启动选中」按钮 / TaskRunner.start_task()）执行，外部直接运行 cli.py /
main.py 续跑会话不再受支持。本文件保留仅供历史参考与调试。

用途（历史）
----
守护 debate-arena-v2 的无头长跑会话（main.py --auto-start）：
1. 进程不复存在  -> 自动拉起
2. 进程存在但日志停滞（events.jsonl 超过 stale_mins 分钟未更新）-> 记录并强杀、重启
3. 连续失败超过 max_crash 次 -> 停止自动拉起并告警（避免循环死重启）

独立启动方式（不挂 WorkBuddy 后台 shell，防宿主回收）：
    python watchdog.py --project D:/MobileWork/debate-arena-v2

依赖：系统 Python（psutil）。可用参数见 argparse --help。
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import psutil
except ImportError:  # 兜底：不加 psutil 也能用（只按 pidfile/cmdline 粗判）
    psutil = None

PROJECT_TAG = "debate-arena-v2"  # 用于从命令行区分 v2 与 v1
ENTRY = "main.py"


def setup_log(path: Path) -> logging.Logger:
    logger = logging.getLogger("watchdog")
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(fmt)
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def find_target(project: Path) -> int | None:
    """返回匹配 debate-arena-v2 的 v2 会话进程 PID（main.py / cli.py / gui.py --resume），无则 None。

    判定：cmdline[0] 可执行路径含 debate-arena-v2（或 exe 路径含），
    且 cmdline 其余部分含 main.py / cli.py / `gui.py`。
    关键：**管理器（manager_gui.py）不是会话进程**，不算被守护目标；
    同时显式排除 `gui.py --topic`（管理器子任务，其生命周期由管理器管理），
    只认 `gui.py --resume …logs/` 的主会话 GUI。
    """
    tag = PROJECT_TAG
    for p in psutil.process_iter(["pid", "cmdline", "exe", "name"]) if psutil else []:
        try:
            cmd = p.info.get("cmdline") or []
            exe = p.info.get("exe") or ""
            name = (p.info.get("name") or "").lower()
            if "python" not in name:
                continue
            joined = " ".join(cmd) + " " + exe
            if tag not in joined:
                continue
            if any(blk in joined for blk in ("manager_gui", "watchdog.py", "task_runner")):
                continue
            if ENTRY in joined:
                return p.info["pid"]
            if re.search(r"(^|[\s/\\])gui\.py([\s'\"]|$)", joined) and "--resume" in joined:
                return p.info["pid"]
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return None


def manager_running() -> bool:
    """管理器（manager_gui.py 常驻进程）是否在运行。

    R3：管理器启动后，v2 会话拉起权唯一由管理器掌握；此时 watchdog
    不再自行拉起，避免「双拉」导致进程互相残杀/重复会话。
    """
    tag = PROJECT_TAG
    for p in psutil.process_iter(["pid", "cmdline", "name"]) if psutil else []:
        try:
            cmd = p.info.get("cmdline") or []
            name = (p.info.get("name") or "").lower()
            if "python" not in name:
                continue
            joined = " ".join(cmd)
            if tag in joined and "manager_gui.py" in joined:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return False


def latest_session_dir(project: Path) -> Path | None:
    """选择会话目录：优先最近有 state.json 的可恢复会话。

    v2.6.2：此前按目录 mtime 排序，被杀/启动失败留下的空壳目录
    （无 state.json、无 events）会盖过真实断点会话，导致 --resume
    被跳过、每次都从 --auto-start 新会话重来（丢失长期进度）。
    现在先筛出有 state.json 的目录；只有全部无断点时才回退到 mtime 最新。
    """
    logs = project / "logs"
    if not logs.exists():
        return None
    dirs = sorted(logs.glob("20*/"), key=lambda d: d.stat().st_mtime, reverse=True)
    resumable = [d for d in dirs if (d / "state.json").exists()]
    return resumable[0] if resumable else (dirs[0] if dirs else None)


def last_event_mtime(project: Path) -> float | None:
    """返回最近一个会话目录内 events.jsonl（或目录本身）的 mtime。"""
    d = latest_session_dir(project)
    if d is None:
        return None
    ev = d / "events.jsonl"
    if ev.exists():
        return ev.stat().st_mtime
    return d.stat().st_mtime


def spawn(project: Path, pythonw: Path, logger: logging.Logger) -> bool:
    """拉起 V2 无头会话，脱离当前进程组（防宿主回收）。

    v2.6.0：若最新会话目录存在 state.json（有实时保存的断点），
    则带 `--resume <目录>` 拉起，进程崩溃/被杀重启后自动恢复到
    中断前状态并从 last_turn+1 续跑；否则普通 `--auto-start` 新会话。
    """
    resume_dir = latest_session_dir(project)
    cmd = [str(pythonw), ENTRY]
    if resume_dir is not None and (resume_dir / "state.json").exists():
        cmd += ["--resume", str(resume_dir)]
        logger.info(
            "检测到断点快照 state.json（%s），将以 --resume 拉起。",
            resume_dir / "state.json",
        )
    else:
        cmd += ["--auto-start"]
    flags = subprocess.CREATE_NEW_PROCESS_GROUP
    if hasattr(subprocess, "DETACHED_PROCESS"):  # Windows
        flags |= subprocess.DETACHED_PROCESS
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(project),
            creationflags=flags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        logger.info("已拉起 V2 进程 pid=%s cmd=%s", proc.pid, " ".join(cmd))
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("拉起 V2 失败: %s", e)
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="debate-arena-v2 看门狗")
    ap.add_argument("--project", default=r"D:\MobileWork\debate-arena-v2",
                    help="V2 项目根目录")
    ap.add_argument("--pythonw", default=r"D:\MobileWork\debate-arena-v2\.venv\Scripts\pythonw.exe",
                    help="无头启动解释器（pythonw.exe）")
    ap.add_argument("--interval", type=int, default=30,
                    help="检测间隔秒（默认 30）")
    ap.add_argument("--stale-mins", type=int, default=20,
                    help="events.jsonl 超过该分钟数未更新视为卡死（默认 20，0=禁用）")
    ap.add_argument("--max-crash", type=int, default=3,
                    help="连续失败（拉起后很快又死/卡）退避上限（默认 3）")
    ap.add_argument("--log", default=r"D:\MobileWork\debate-arena-v2\watchdog.log",
                    help="守护日志路径")
    args = ap.parse_args()

    project = Path(args.project)
    pythonw = Path(args.pythonw)
    logger = setup_log(Path(args.log))
    logger.info("看门狗启动 project=%s interval=%ss stale=%smin max_crash=%s",
                project, args.interval, args.stale_mins, args.max_crash)
    logger.info("psutil=%s", "可用" if psutil else "不可用")

    crash_count = 0
    while True:
        pid = find_target(project)
        mtime = last_event_mtime(project)
        stale = False
        if mtime is not None and args.stale_mins > 0:
            age = time.time() - mtime
            stale = age > args.stale_mins * 60

        if pid is None:
            # R3：管理器在位时，v2 会话启动权唯一由管理器掌握——watchdog 只观察不拉起，
            # 避免双拉（manager + watchdog 各拉起一个 gui 进程）互相打架。
            if manager_running():
                crash_count = 0
                logger.info("[%s] 管理器在位，跳过自动拉起（由管理器负责启动会话）",
                            now())
                time.sleep(args.interval)
                continue
            logger.warning("[%s] 进程不存在，执行拉起（连续失败计数=%s）", now(), crash_count)
            if crash_count >= args.max_crash:
                logger.error("连续失败达 %s 次，停止自动拉起，请人工检查。退出。", args.max_crash)
                return 2
            ok = spawn(project, pythonw, logger)
            # 无论拉起是否成功都累计计数，直到进程被确认"活过一轮"
            # （见下方健康分支的递减逻辑），以此熔断反复起不来的场景
            crash_count += 1
            if not ok:
                logger.error("拉起失败，crash_count=%s", crash_count)
        elif stale:
            logger.warning("[%s] 进程 pid=%s 存在但 events 已停滞 %.0f 分钟（>%s）",
                           now(), pid, (time.time() - mtime) / 60, args.stale_mins)
            try:
                victim = psutil.Process(pid)
                victim.terminate()
                try:
                    victim.wait(timeout=8)
                except psutil.TimeoutExpired:
                    victim.kill()
                logger.warning("已强杀停滞进程 pid=%s", pid)
            except Exception as e:  # noqa: BLE001
                logger.error("强杀失败: %s", e)
            crash_count += 1
            if crash_count >= args.max_crash:
                logger.error("累计强杀/失败达 %s 次，停止自动拉起，请人工检查。退出。", args.max_crash)
                return 3
            spawn(project, pythonw, logger)
        else:
            # 正常运行：进程存活且日志未停滞 => 健康，清零崩溃计数（熔断被解除）
            crash_count = 0

        time.sleep(args.interval)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("watchdog 手动停止")
        sys.exit(0)
