"""桌面一键启动引导（双击运行，父链在桌面会话，子进程可独立存活）。

背景：AI 助手（如 WorkBuddy）的沙箱会话内 Start-Process 拉起的进程，
在会话结束后会被 Windows Job Object / 会话回收。而桌面用户双击本脚本
启动的进程父链在桌面会话（explorer），可以稳定存活。

本脚本职责（幂等，可重复执行）：
1. 若 manager_gui 未运行 → 以 pythonw 拉起（venv shim → 真实解释器）；
2. 等 manager 就绪（轮询 tasks.json 内的 manager_version 字段）后，
   把控制请求写入 runner_logs/control.json：
   - launch legacy-2026-12-01_13-55-43_117（主会话，续跑断点）
   - launch 20261202150304_02（具身智能；若已是 running 则幂等跳过）
3. 不做任何监控/守护 —— 博弈独立运行，管理器退出生效与否由管理器自身
   控制平面处理。脚本执行完即退出，不留后台进程。

用法：
  双击 desktop_bootstrap.py（或 python desktop_bootstrap.py）
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
VENV_PYTHONW = PROJECT_DIR / ".venv" / "Scripts" / "pythonw.exe"
MANAGER_GUI = PROJECT_DIR / "manager_gui.py"
TASKS_FILE = PROJECT_DIR / "runner_logs" / "tasks.json"
CONTROL_FILE = PROJECT_DIR / "runner_logs" / "control.json"

# 需要保证处于独立运行的任务（写入 control.json 由 manager 代为拉起）
LAUNCH_REQUESTS = [
    "legacy-2026-12-01_13-55-43_117",
    "20261202150304_02",
]


def manager_running() -> bool:
    """manager_gui 是否在运行（单实例锁文件 + 进程枚举兜底）。"""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq pythonw.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10).stdout
        # tasklist 输出：'"pythonw.exe","1234","Console","1","N/A"'
        for line in out.splitlines():
            if "pythonw.exe" not in line:
                continue
            # 粗查：manager 一定带 manager_gui（命令行无法从 tasklist 拿到，
            # 精确检测用第二个方法：读取 manager.log 是否有最近 30s 心跳/任务文件更新时间）
        return False
    except Exception:  # noqa: BLE001
        return False


def manager_alive_via_log() -> bool:
    """更可靠的检测：manager 每 5s 轮询写 tasks.json，文件最近 15s 更新说明在跑。"""
    try:
        return (time.time() - TASKS_FILE.stat().st_mtime) < 15.0
    except OSError:
        return False


def start_manager() -> bool:
    """以 pythonw 拉起 manager_gui（若已运行则跳过）。"""
    if manager_alive_via_log():
        return True
    try:
        subprocess.Popen(
            [str(VENV_PYTHONW), str(MANAGER_GUI)],
            cwd=str(PROJECT_DIR),
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        return True
    except Exception as e:  # noqa: BLE001
        print(f"拉起 manager 失败: {e}")
        return False


def wait_manager_ready(timeout: float = 30.0) -> bool:
    """等待 manager 就绪：tasks.json 出现 manager_version 字段且持续更新。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if TASKS_FILE.exists():
                data = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
                if str(data.get("manager_version", "")).startswith("1.2"):
                    return True  # 1.2.x = 新代码（含控制通道）
                # 老版本 manager 也能处理（轮询已加载），只是无 control 通道
                if (time.time() - TASKS_FILE.stat().st_mtime) < 15.0:
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    return False


def request_launch_all(task_ids: list[str]) -> bool:
    """写批量控制请求（manager 消费后删除；一次写完避免多写竞态覆盖）。"""
    try:
        CONTROL_FILE.write_text(
            json.dumps({"action": "launch_all", "task_ids": task_ids,
                        "ts": time.strftime("%Y-%m-%d %H:%M:%S")},
                       ensure_ascii=False, indent=2),
            encoding="utf-8")
        return True
    except Exception as e:  # noqa: BLE001
        print(f"写控制请求失败: {e}")
        return False


def wait_control_done(timeout: float = 20.0) -> dict | None:
    """等待 manager 消费控制请求并写回 done 文件。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        done = CONTROL_FILE.parent / "control.done.json"
        if done.exists():
            # 确认 done 是本次请求后写的（ts 距现在 < 30s）
            try:
                mtime_diff = time.time() - done.stat().st_mtime
                if mtime_diff < 30.0:
                    return json.loads(done.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                pass
        time.sleep(1)
    return None


def main() -> int:
    print("=" * 60)
    print("Tri-LLM Arena 桌面引导（幂等，可重复执行）")
    print("=" * 60)

    # 1. 拉起 manager（若未运行）
    if manager_alive_via_log():
        print("[1/3] manager 已在运行，跳过拉起")
    else:
        print("[1/3] 拉起 manager ...")
        if not start_manager():
            print("   !! 拉起 manager 失败")
            return 1
        # 等待其就绪
        if not wait_manager_ready():
            print("   !! manager 长时间未就绪，请检查 runner_logs/manager.log")
            return 1
        print("   OK")

    # 2. 批量请求拉起（一次写完，避免逐条写入被覆盖的竞态）
    print(f"[2/3] 请求批量拉起 {len(LAUNCH_REQUESTS)} 个博弈任务 ...")
    if not request_launch_all(LAUNCH_REQUESTS):
        print("   !! 写入控制请求失败")
        return 1
    print("   已写入 launch_all 请求，等待 manager 处理...")

    # 3. 等待并展示结果
    done = wait_control_done()
    print("[3/3] 结果：")
    print("-" * 60)
    if done:
        for r in done.get("results", []):
            print(f"  {r['task_id']}: {r['detail']}")
    else:
        print("  !! manager 未在期限内写回结果（请检查 manager 是否运行）")
    print("-" * 60)
    try:
        data = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
        states = {s["task_id"]: s for s in data.get("states", [])}
        for tid in LAUNCH_REQUESTS:
            st = states.get(tid, {})
            print(f"  [tasks.json] {tid}: {st.get('status', '?')} pid={st.get('pid')} turns={st.get('turns')}")
    except Exception:  # noqa: BLE001
        pass
    print("-" * 60)
    print("完成。博弈任务独立运行，manager 仅负责监控。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
