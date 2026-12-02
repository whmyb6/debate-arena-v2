@echo off
rem debate-arena-v2 管理模块启动器（由计划任务/资源管理器双击调用）
rem 使用项目 venv pythonw 运行 manager_gui.py，脱离调用方进程树存活
cd /d D:\MobileWork\debate-arena-v2
start "" "D:\MobileWork\debate-arena-v2\.venv\Scripts\pythonw.exe" "manager_gui.py"
