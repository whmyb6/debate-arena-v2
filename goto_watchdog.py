"""外部自愈看门狗：监视多任务管理器调度心跳，停摆自动重启。

原理
----
task_runner 调度循环每 10s 把 heartbeat_at 写入 tasks.json（heartbeat_at 字段，
v2.7.5/manager1.0.5 起）。本进程每 30s 检查一次：若 heartbeat_at 距离当前时间
超过 HEARTBEAT_STALE（默认 90s），判定调度线程停摆/死锁 → 杀掉 manager 进程树
并用修复版代码重启 —— 即便调度线程被某次调用永久卡死，最长约 2 分钟自愈。

用法
----
  .venv\\Scripts\\pythonw.exe goto_watchdog.py      # 后台常驻（或 python.exe 前台看输出）
停止：任务管理器结束 goto_watchdog 进程，或删除本文件后重启。

日志：runner_logs\\goto_watchdog.log
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TASKS = ROOT / "runner_logs" / "tasks.json"
LOG = ROOT / "runner_logs" / "goto_watchdog.log"
VENV_PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
MANAGER = ROOT / "manager_gui.py"

CHECK_INTERVAL = 30          # 检查周期（秒）
HEARTBEAT_STALE = 90         # 心跳超过该秒数未更新 → 判定停摆
RESTART_COOLDOWN = 120       # 重启冷却：避免连续误判反复重启


def log(msg: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except Exception:
        pass


def read_heartbeat() -> float:
    """返回 heartbeat_at 的 epoch 秒；文件缺失/解析失败返回 0。"""
    try:
        d = json.loads(TASKS.read_text(encoding="utf-8"))
        hb = d.get("heartbeat_at") or d.get("saved_at")
        if not hb:
            return 0.0
        return datetime.strptime(hb, "%Y-%m-%d %H:%M:%S").timestamp()
    except Exception:
        return 0.0


def find_manager_pids() -> list[int]:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "$ps = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'manager_gui\\.py' }; "
             "if ($ps) { $ps | ForEach-Object { $_.ProcessId } }"],
            capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace",
        ).stdout
        return [int(x) for x in out.split() if x.isdigit()]
    except Exception:
        return []


def kill_manager() -> None:
    pids = find_manager_pids()
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=20)
            log(f"已终止 manager PID {pid}")
        except Exception as e:
            log(f"终止 manager PID {pid} 失败: {e}")
    time.sleep(3)


def launch_manager() -> None:
    try:
        subprocess.Popen(
            [str(VENV_PYTHONW), str(MANAGER)],
            cwd=str(ROOT),
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log("已启动 manager（修复版）")
    except Exception as e:
        log(f"启动 manager 失败: {e}")


def main() -> None:
    log(f"看门狗启动（check={CHECK_INTERVAL}s, stale={HEARTBEAT_STALE}s）")
    last_restart = 0.0
    while True:
        try:
            hb = read_heartbeat()
            age = time.time() - hb
            if age > HEARTBEAT_STALE:
                now = time.time()
                if now - last_restart < RESTART_COOLDOWN:
                    log(f"心跳过期 age={age:.0f}s 但冷却中，跳过")
                else:
                    log(f"HEARTBEAT 停摆：age={age:.0f}s（> {HEARTBEAT_STALE}s），重启 manager")
                    kill_manager()
                    launch_manager()
                    last_restart = now
            else:
                log(f"心跳正常 age={age:.0f}s")  # 调试期可注释；运行稳定后可删
        except Exception as e:
            log(f"看门狗异常: {e}")
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("看门狗手动停止")
        sys.exit(0)
