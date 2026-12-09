"""v2.14.3 生产部署脚本：把 dist_tmp/ 新 exe 替换 dist/ 旧 exe。

用法：python tools/swap_v2.14.3.py
前提：优先两段式热替换（重命名旧 exe → 复制新 exe），运行中进程不受影响；
      仅当旧 exe 连重命名也被拒（真正锁死）时才需要先退出全部子任务/管理器。
流程：备份旧 exe（.bak_v2.14.2）→ 复制新 exe → 校验 sha256 → 输出结果。
热替换原理：PyInstaller 6.x bootloader 以 FILE_SHARE_DELETE 打开 exe——
  可重命名但不可就地写；os.replace 到备份名后再 copy2 新名即可绕过。
"""
import hashlib
import os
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
    # 备份旧版：先试重命名（两段式热替换；os.replace 需 FILE_SHARE_DELETE，
    # PyInstaller bootloader 满足；若连重命名都被拒才真正锁死）
    if BAK.exists():
        BAK.unlink()
    try:
        os.replace(OLD, BAK)
        print(f"[备份] os.replace 重命名 → {BAK.name}  ({sha256(BAK)[:12]}…)")
    except PermissionError:
        print("[错误] dist/大模型三人博弈系统.exe 被进程锁死（重命名被拒）！")
        print("       请先退出【管理器 + 全部子任务窗口】，再运行本脚本。")
        return 1
    # 复制新版（新文件名无共享冲突，运行中进程不受影响）
    try:
        shutil.copy2(NEW, OLD)
        print(f"[替换] dist/大模型三人博弈系统.exe ← dist_tmp 新 exe（热替换）")
    except PermissionError as e:
        print(f"[错误] 复制新 exe 失败: {e}")
        # 回滚：把备份名改回
        try:
            os.replace(BAK, OLD)
            print("[回滚] 已还原旧 exe")
        except OSError as e2:
            print(f"[警告] 回滚失败: {e2}（旧 exe 仍在 .bak_v2.14.2）")
        return 1
    d = sha256(OLD)
    print(f"[校验] sha256={d}")
    # 配置迁移兜底
    for fname in ("config.json", "secrets.dat"):
        src = ROOT / fname
        dst = ROOT / "dist" / fname
        if src.exists() and not dst.exists():
            shutil.copy2(src, dst)
            print(f"[配置] {src.name} → dist/（继承历史配置）")
    print(f"[完成] 版本 v2.14.3 已部署。运行中的进程不受影响；"
          f"重新打开管理器即用新版。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
