"""v2.14.2 生产部署脚本：把 dist_tmp/ 新 exe 替换 dist/ 旧 exe。

用法：python tools/swap_v2.14.2.py
前提：dist/大模型三人博弈系统.exe 未被任何进程占用（所有子任务/管理器已退出）。
流程：备份旧 exe（.bak_v2.14.1）→ 复制新 exe → 校验 sha256 → 输出结果。
绝不会杀任何进程；若被占用会在第一步检测并中止（提示先退出子任务）。
"""
import hashlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OLD = ROOT / "dist" / "大模型三人博弈系统.exe"
NEW = ROOT / "dist_tmp" / "大模型三人博弈系统.exe"
BAK = ROOT / "dist" / "大模型三人博弈系统.exe.bak_v2.14.1"

def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def occupied(p: Path) -> bool:
    try:
        with open(p, "rb"):
            pass
        return False
    except PermissionError:
        return True
    except OSError:
        return True

def main() -> int:
    if not OLD.exists():
        print(f"[错误] 未找到旧 exe: {OLD}")
        return 1
    if not NEW.exists():
        print(f"[错误] 未找到新 exe: {NEW}（先构建 v2.14.2）")
        return 1
    if occupied(OLD):
        print("[错误] dist/大模型三人博弈系统.exe 仍被进程占用！")
        print("       请先退出【管理器 + 全部子任务窗口】，再运行本脚本。")
        return 1
    # 备份旧版
    if BAK.exists():
        BAK.unlink()  # 覆盖旧备份
    shutil.copy2(OLD, BAK)
    print(f"[备份] {OLD.name} → {BAK.name}  ({sha256(BAK)[:12]}…)")
    # 复制新版
    shutil.copy2(NEW, OLD)
    d = sha256(OLD)
    print(f"[替换] dist/大模型三人博弈系统.exe ← dist_tmp 新 exe")
    print(f"[校验] sha256={d}")
    # 配置迁移：若 dist/ 无 config.json/secrets.dat 而项目根有（历史源码模式
    # 管理器留痕），复制过去，保证新 exe 管理器首次启动继承用户配置。
    for fname in ("config.json", "secrets.dat"):
        src = ROOT / fname
        dst = ROOT / "dist" / fname
        if src.exists() and not dst.exists():
            shutil.copy2(src, dst)
            print(f"[配置] {src.name} → dist/（继承历史配置）")
    print(f"[完成] 版本 v2.14.2 已部署。重新打开管理器即可生效。")
    return 0

if __name__ == "__main__":
    sys.exit(main())
