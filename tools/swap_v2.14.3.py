"""v2.14.3 生产部署脚本：把 dist_tmp/ 新 exe 替换 dist/ 旧 exe。

用法：python tools/swap_v2.14.3.py
前提：dist/大模型三人博弈系统.exe 未被任何进程占用（所有子任务/管理器已退出）。
流程：备份旧 exe（.bak_v2.14.2）→ 复制新 exe → 校验 sha256 → 输出结果。
绝不会杀任何进程；若被占用会在第一步检测并中止（提示先退出子任务）。
"""
import hashlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OLD = ROOT / "dist" / "大模型三人博弈系统.exe"
NEW = ROOT / "dist_tmp" / "大模型三人博弈系统.exe"
BAK = ROOT / "dist" / "大模型三人博弈系统.exe.bak_v2.14.2"

#: 本次发布的 sha256（与 GitHub Release 资产一致，防替换错文件）
EXPECTED_SHA256 = "b9ece65e09e6975972715142f5bb4eca36656d95903276c931f2d47552114a15"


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
        print(f"[错误] 未找到新 exe: {NEW}（先构建 v2.14.3）")
        return 1
    d_new = sha256(NEW)
    if d_new != EXPECTED_SHA256:
        print(f"[警告] 新 exe sha256 与发布不一致：\n  期望 {EXPECTED_SHA256}\n  实际 {d_new}")
        print("  继续前请确认 dist_tmp 是新构建的 v2.14.3！")
        ans = input("  仍要替换？(y/N): ").strip().lower()
        if ans != "y":
            return 1
    if occupied(OLD):
        print("[错误] dist/大模型三人博弈系统.exe 仍被进程占用！")
        print("       请先退出【管理器 + 全部子任务窗口】，再运行本脚本。")
        return 1
    if BAK.exists():
        BAK.unlink()
    shutil.copy2(OLD, BAK)
    print(f"[备份] {OLD.name} → {BAK.name}  ({sha256(BAK)[:12]}…)")
    shutil.copy2(NEW, OLD)
    print(f"[替换] dist/大模型三人博弈系统.exe ← dist_tmp 新 exe")
    print(f"[校验] sha256={sha256(OLD)}")
    # 配置迁移兜底
    for fname in ("config.json", "secrets.dat"):
        src = ROOT / fname
        dst = ROOT / "dist" / fname
        if src.exists() and not dst.exists():
            shutil.copy2(src, dst)
            print(f"[配置] {src.name} → dist/（继承历史配置）")
    print(f"[完成] 版本 v2.14.3 已部署。重新打开管理器即可生效。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
