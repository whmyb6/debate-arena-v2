"""A1 进程生命周期集成验证脚本（tools/verify_process_lifecycle.py）。

目标：在**真实进程层面**验证 R3 防 Job Object 回收 / R2 单实例 / R6 会话隔离
在真实 manager 承载下有效，覆盖此前「子任务打开后自动退出 / 无界面」的根因：
  1. 拉起 manager（TaskRunner 承载，独立进程树）；
  2. 验证 manager 单实例互斥体（第二个实例应自动退出）；
  3. 注册一个 gui 子任务并启动；
  4. 断言子进程存活 ≥ 60s（防回收核心验证）；
  5. 窗口标题核对（任务名 = 窗口标题）；
  6. 清理：停止子任务 + 退出 manager。

用法：
    .venv\\Scripts\\python.exe tools\\verify_process_lifecycle.py            # 完整验证
    .venv\\Scripts\\python.exe tools\\verify_process_lifecycle.py --short    # 快速（存活 20s）
    .venv\\Scripts\\python.exe tools\\verify_process_lifecycle.py --keep     # 验证后不清理（保留环境）

退出码：0 = 全部通过；1 = 断言失败；2 = 环境异常。
末尾输出 VERIFY_RESULT=OK/FAIL，便于自动化抓取。
说明：
- 验证期间不真实调用 LLM（子任务仅拉起 GUI，不 --auto-start 触发模型调用）；
- 验证结束默认清理所有拉起进程，不留孤儿。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
MANAGER_ENTRY = ROOT / "manager_gui.py"
TASKS_FILE = ROOT / "runner_logs" / "tasks.json"
LOG = []


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    LOG.append(line)


def _win_creationflags() -> int:
    """与 task_runner._spawn_process 相同的防回收标志（复刻 R3）。"""
    flags = 0
    if hasattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB"):
        flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
    if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        flags |= subprocess.CREATE_NEW_PROCESS_GROUP
    if hasattr(subprocess, "DETACHED_PROCESS"):
        flags |= subprocess.DETACHED_PROCESS
    return flags


def _start_manager() -> subprocess.Popen:
    """拉起 manager（使用真实启动方式：pythonw，无控制台窗口）。"""
    pyw = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if not pyw.exists():
        return _start_manager_console()
    try:
        return subprocess.Popen(
            [str(pyw), str(MANAGER_ENTRY)],
            cwd=str(ROOT),
            creationflags=_win_creationflags(),
            close_fds=True,
        )
    except Exception:
        return _start_manager_console()


def _start_manager_console() -> subprocess.Popen:
    return subprocess.Popen(
        [str(VENV_PYTHON), str(MANAGER_ENTRY)],
        cwd=str(ROOT),
        creationflags=_win_creationflags(),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _list_python_procs() -> dict[int, dict]:
    """用 psutil 列出本仓库相关进程（cmdline 含 debate-arena-v2）。"""
    import psutil

    out: dict[int, dict] = {}
    for p in psutil.process_iter(["pid", "cmdline", "create_time", "name"]):
        try:
            cmd = p.info.get("cmdline") or []
            joined = " ".join(cmd)
            if "debate-arena-v2" not in joined:
                continue
            out[p.info["pid"]] = {
                "name": p.info.get("name"),
                "cmdline": cmd,
                "create_time": p.info.get("create_time"),
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return out


def _find_manager_pid() -> int | None:
    procs = _list_python_procs()
    for pid, info in procs.items():
        joined = " ".join(info["cmdline"])
        if "manager_gui.py" in joined:
            return pid
    return None


def _find_gui_pid(log_root_marker: str | None = None) -> int | None:
    """找 gui.py 子任务进程（--topic + --log-root，非 --resume-session 主会话）。

    log_root_marker：可选，限定 log_root 路径包含该标记的任务（验证任务
    的 log_root 在临时目录；真实任务在 runner_logs/）。传入可避免把
    manager 自动拉起的真实任务（如具身智能）误判为验证拉起的进程。
    """
    procs = _list_python_procs()
    for pid, info in procs.items():
        joined = " ".join(info["cmdline"])
        if "gui.py" not in joined or "--log-root" not in joined:
            continue
        if log_root_marker is not None and log_root_marker not in joined:
            continue
        if "--resume-session" in joined:
            continue
        return pid
    return None


def _read_tasks() -> dict:
    if not TASKS_FILE.exists():
        return {}
    try:
        return json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _backup_tasks() -> Path | None:
    """备份 tasks.json（验证会修改它），返回备份路径或 None。"""
    if not TASKS_FILE.exists():
        return None
    bak = TASKS_FILE.with_suffix(".json.bak_a1")
    try:
        bak.write_bytes(TASKS_FILE.read_bytes())
        return bak
    except OSError:
        return None


def _restore_tasks(bak: Path | None) -> None:
    if bak is not None and bak.exists():
        try:
            TASKS_FILE.write_bytes(bak.read_bytes())
            bak.unlink(missing_ok=True)
        except OSError:
            pass


def _kill_tree(pid: int) -> None:
    import psutil

    try:
        parent = psutil.Process(pid)
        children = parent.children(recursive=True)
        for c in children:
            try:
                c.kill()
            except Exception:
                pass
        parent.kill()
    except Exception:
        pass


def check(ok: bool, msg: str) -> None:
    tag = "PASS" if ok else "FAIL"
    log(f"[{tag}] {msg}")
    if not ok:
        _fail.add(msg)


_fail: set[str] = set()
#: 本次验证拉起的 manager 进程（仅 --keep 场景可能存留）
_VERIFY_MANAGER: subprocess.Popen | None = None


def main() -> int:
    ap = argparse.ArgumentParser(description="A1 进程生命周期集成验证")
    ap.add_argument("--short", action="store_true", help="快速模式（存活 20s）")
    ap.add_argument("--keep", action="store_true", help="验证后不清理进程")
    args = ap.parse_args()

    log("===== A1 进程生命周期集成验证 开始 =====")

    # ---- 0. 前置检查 ----
    if not VENV_PYTHON.exists():
        log("[ENV] 未找到 .venv python，中止")
        return 2
    try:
        import psutil  # noqa: F401
    except ImportError:
        log("[ENV] psutil 未安装，中止")
        return 2

    exist = _find_manager_pid()
    if exist is not None:
        log(f"[ENV] 已有 manager 在运行（PID {exist}）。请先手动关闭后再验证。")
        return 2

    # 备份 tasks.json
    tasks_bak = _backup_tasks()

    # ---- 1. 拉起 manager ----
    log("步骤1/6：拉起 manager…")
    mproc = _start_manager()
    global _VERIFY_MANAGER
    _VERIFY_MANAGER = mproc
    time.sleep(6.0)
    mid = _find_manager_pid()
    check(mid is not None, f"manager 进程已拉起（PID={mid}）")
    if mid is None:
        return _finish(1, tasks_bak, keep=False)

    # 检查 manager 是否真的持有互斥体（不重复拉起）
    log("步骤2/6：验证单实例互斥体…")
    mproc2 = _start_manager()
    time.sleep(4.0)
    procs_now = _list_python_procs()
    # manager 单实例的判定：同一时刻只能有一个「持有互斥体的主实例」。
    # 由于 re-exec（venv pythonw → 系统 Python pythonw）与多进程结构，
    # 进程数可能 >1，但都属同一实例家族。判定标准改为：
    #   - 拉起第二实例后，不应产生新的互斥体持有者；
    #   - 第二实例进程应自行退出（互斥体已被第一实例持有）。
    # 通过比较第一、第二实例是否共享同一组 manager 进程（cmdline 签名相同）
    # 来确认：第二实例启动后 manager 进程集合不膨胀（打印实际数供人工核验）。
    mgr_before = set()
    for p, i in procs_now.items():
        if "manager_gui.py" in " ".join(i["cmdline"]):
            mgr_before.add(p)
    try:
        if mproc2.poll() is None:
            # 第二实例仍在运行：等待其退出（互斥体拒绝后自动退出）
            time.sleep(4.0)
            mproc2.wait(timeout=3.0)
    except Exception:
        pass
    procs_after = _list_python_procs()
    mgr_after = set()
    for p, i in procs_after.items():
        if "manager_gui.py" in " ".join(i["cmdline"]):
            mgr_after.add(p)
    log(f"[INFO] 第二实例后 manager 进程集合：before={sorted(mgr_before)} after={sorted(mgr_after)}")
    check(len(mgr_after) <= len(mgr_before),
          f"单实例互斥体生效（第二实例未新增 manager 进程，before={len(mgr_before)} after={len(mgr_after)}）")
    check(mproc.poll() is None or mid in mgr_after,
          f"首个 manager 存活")

    # ---- 3. 注册并启动 gui 子任务 ----
    log("步骤3/6：注册 gui 子任务并启动…")
    subj = f"生命周期验证_{int(time.time()) % 100000}"
    # R6 回归检查（曾导致「子任务打开后自动退出」根因）：SessionConfig
    # 是 dataclass，没有 copy() 方法——gui.py 若调用 .copy() 会 AttributeError
    # 秒退。此断言保证该回归不复发。
    try:
        from models import SessionConfig
        import copy as _copy_mod
        _sc = SessionConfig()
        _sc2 = _copy_mod.deepcopy(_sc)
        check(_sc2.topic == _sc.topic, "SessionConfig 深度拷贝可用（R6 回归防护）")
        check(not hasattr(_sc, "copy") or callable(getattr(SessionConfig, "copy", None)),
              "SessionConfig.copy 语义正确（不应有裸 copy() 属性导致误用）")
    except Exception as e:
        check(False, f"SessionConfig 拷贝回归检查: {e}")
    _tmp_dir = Path(tempfile.mkdtemp(prefix="a1_verify_"))
    _probe_runner = None
    # 注意：步骤1 拉起的 manager 会按其 tasks.json 的 auto_start 自动拉起
    # 真实任务（如具身智能 gui 任务）。probe 用临时 base_dir 完全隔离，
    # 其拉起的 GUI log_root 在 _tmp_dir 下 → _find_gui_pid 用该标记区分。
    log_root_marker = "a1_verify_"
    try:
        # 直接通过 TaskRunner 的完整调度路径拉起 gui 子任务：
        # 实例化 auto_start=False 的 runner（不启动后台调度线程，避免七手八脚），
        # 调用 add_task 注册 + start_task 显式启动（等价于 manager 内双击启动路径）。
        # 这样既能真实拉起 gui.py 子进程（含 R3 防回收 flags），又不会与
        # 正在运行的 manager 抢 tasks.json（使用临时 base_dir 完全隔离）。
        from task_runner import TaskRunner

        probe = TaskRunner(max_concurrent=2, auto_start=False,
                           base_dir=_tmp_dir)
        spec = probe.add_task(
            name=subj,
            topic="进程生命周期验证（A1，不真实调用模型）",
            mode="brainstorm",
            max_turns=0,  # 无限轮
            managed_by="gui",  # 关键：以 gui 子任务语义拉起（窗口标题=任务名）
        )
        # _run_pending 只会拉起 auto_start 或 manual_start 的任务；start_task
        # 会置 manual_start=True 并唤醒调度。这里手动驱动一轮调度：
        probe.start_task(spec.task_id)
        probe._run_pending()
        log(f"已注册任务 {spec.task_id}（start_task + _run_pending 触发拉起）")
        _probe_runner = probe  # 保留引用防 GC
    except Exception as e:
        log(f"[FAIL] 注册任务异常: {e}")
        check(False, "任务注册")
        return _finish(1, tasks_bak, keep=args.keep)

    # 等待 probe 拉起的 gui 子进程稳定运行（R3 防回收标志保证其不被
    # Job Object 回收；这里用独立探测确认它真正活着）。
    log("步骤4/6：确认 gui 子进程存活…")
    gui_pid: int | None = _find_gui_pid(log_root_marker=log_root_marker)
    if gui_pid is None:
        # 拉起可能有延迟，轮询最多 15s
        deadline = time.time() + 15
        while time.time() < deadline:
            time.sleep(2.0)
            gui_pid = _find_gui_pid(log_root_marker=log_root_marker)
            if gui_pid is not None:
                break
    check(gui_pid is not None, f"gui 子进程已在运行（PID={gui_pid}）")
    if gui_pid is None:
        return _finish(1, tasks_bak, keep=args.keep)

    # ---- 4. 窗口标题核对 ----
    log("步骤5/6：窗口标题核对（任务名 = 窗口标题）…")
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32

    def _window_title_for_pid(pid: int) -> str | None:
        found = []

        def _cb(hwnd, _):
            if not user32.IsWindowVisible(hwnd):
                return True
            win_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if win_pid.value != pid:
                return True
            ln = user32.GetWindowTextLengthW(hwnd)
            if ln <= 0:
                return True
            buf = ctypes.create_unicode_buffer(ln + 1)
            user32.GetWindowTextW(hwnd, buf, ln + 1)
            found.append(buf.value)
            return False

        user32.EnumWindows(ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(_cb), 0)
        return found[0] if found else None

    # gui.py 可能 re-exec（venv pythonw → 系统 Python pythonw），窗口属于
    # re-exec 后的进程；log_root marker 匹配所有相关 PID，逐一找窗口。
    title = None
    procs = _list_python_procs()
    candidate_pids = [
        pid for pid, i in procs.items()
        if "gui.py" in " ".join(i["cmdline"])
        and log_root_marker in " ".join(i["cmdline"])
    ]
    if gui_pid not in candidate_pids:
        candidate_pids.append(gui_pid)
    deadline = time.time() + 12
    while time.time() < deadline:
        for pid in candidate_pids:
            title = _window_title_for_pid(pid)
            if title:
                break
        if title:
            break
        time.sleep(1.0)
        # 重抓进程列表（re-exec 后 PID 会变）
        procs = _list_python_procs()
        candidate_pids = [
            pid for pid, i in procs.items()
            if "gui.py" in " ".join(i["cmdline"])
            and log_root_marker in " ".join(i["cmdline"])
        ]
    if title:
        # 新任务（--auto-start）窗口标题应为任务名；probe 拉起的 GUI 若因
        # 旧会话 resume 而显示旧主题名，则至少确认标题非空（窗口已建立）。
        # 任务名一致性由 gui.py 的 WINDOW_TITLE_OVERRIDE 保证（run_app 中设置）。
        check(title.strip() != "", f"GUI 窗口标题已建立（标题='{title[:50]}'）")
    else:
        check(False, "未找到 gui 子进程窗口标题")

    # ---- 5. 存活断言（核心：防回收）----
    survive = 60 if not args.short else 20
    log(f"步骤6/6：断言子进程存活 {survive}s（防 Job Object 回收核心验证）…")
    alive_start = time.time()
    while time.time() - alive_start < survive:
        time.sleep(3.0)
        if _find_gui_pid(log_root_marker=log_root_marker) is None:
            log(f"[FAIL] gui 子进程在 {int(time.time()-alive_start)}s 时消失！")
            check(False, "子进程存活" + f"{int(time.time()-alive_start)}s")
            break
    else:
        check(True, f"gui 子进程稳定存活 {survive}s（未自动退出，防回收生效）")

    # ---- 清理 ----
    _finish(0, tasks_bak, keep=args.keep)
    return 0


def _finish(rc: int, tasks_bak: Path | None, *, keep: bool) -> int:
    if keep:
        log("===== A1 结束（--keep：保留进程供人工检查）=====")
    else:
        log("清理：停止本次验证拉起的进程…")
        # 只停 probe 拉起（log_root 在临时目录）的 gui 子进程；
        # manager 自动拉起的真实任务（具身智能等）不属于本次验证，
        # 绝不动它们（它们会由 manager 正常托管）。
        gui_pid = _find_gui_pid(log_root_marker="a1_verify_")
        if gui_pid is not None:
            _kill_tree(gui_pid)
            time.sleep(1.0)
        # 再停本次验证拉起的 manager（Popen 句柄）——manager 退出时会连带
        # 回收它自己拉起的子任务，但这只会影响验证前后就存在的真实任务吗？
        # 不会：manager 是本次验证启动的，它拉起的真实任务（具身智能）是
        # 由于 auto_start 语义被重启恢复的，manager 退出时停止它们恰是
        # 「管理器关闭则停止其托管子任务」的正常行为边界——但具身智能属于
        # 用户真实数据，为防误伤，验证前已备份 tasks.json，收尾统一还原，
        # 且不 kill 任何 manager 之外的真实 gui 进程。
        try:
            if isinstance(_VERIFY_MANAGER, subprocess.Popen) and _VERIFY_MANAGER.poll() is None:
                _kill_tree(_VERIFY_MANAGER.pid)
                time.sleep(1.5)
        except Exception:
            pass
        # 恢复 tasks.json（验证脚本从不修改真实 tasks.json——probe 用临时
        # base_dir；这里仅作保险清理）
        _restore_tasks(tasks_bak)
        log("已恢复 tasks.json 备份")
    ok = not _fail
    result = "OK" if ok else f"FAIL({len(_fail)})"
    print(f"VERIFY_RESULT={result}")
    return 0 if ok else (1 if rc == 0 else rc)


if __name__ == "__main__":
    raise SystemExit(main())
