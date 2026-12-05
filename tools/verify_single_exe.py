# -*- coding: utf-8 -*-
"""单 exe 一体化验收脚本（发布前回归工具）。

对 dist/大模型三人博弈系统.exe（v1.4.0+ 单 exe 多角色架构）做全链路自动化验收：

  1. 无参启动        → 管理器主窗口（Tri-LLM Arena · 多任务管理器）
  2. 双实例互斥      → 第二个实例被拦截（窗口数不增、弹"已在运行"）
  3. game 角色启动   → exe --role game + LLMA_TASK_ARGS(env) = 博弈窗口
  4. 博弈多开        → 两个 game 窗口可并发（不触发单实例互斥）
  5. 管理器拉起子任务 → 写 tasks.json + control.json → 管理器消费后拉起
                       exe --role game（命令行仅 2 参数，业务参数走 env）
  6. 窗口图标一致性   → 窗口 WM_GETICON 位图与 exe 图标 AHash 相似度 ≥ 阈值

用法:
  python tools/verify_single_exe.py [--exe <path>] [--keep] [--skip-icons] [--verbose]

退出码: 0 = 全部通过；1 = 任一项失败。

设计要点（沉淀于历次排障，勿回退）:
  - PyInstaller onefile 传 >=3 个命令行参数时 bootloader 静默失败
    → 业务参数一律经环境变量 LLMA_TASK_ARGS(JSON) 传递，命令行仅 --role game
  - 窗口探测用 EnumWindows + GetWindowTextW（不依赖 PowerShell/截图，
    WorkBuddy 安全层会拦截 Add-Type / CopyFromScreen）
  - 窗口图标验证：WM_GETICON 取 HICON → GetIconInfo 取位图 → Pillow AHash
    对比 exe 图标（句柄必然不同，须像素级对比）
  - 进程清理须覆盖 onefile 父子进程 + 管理器互斥体释放，避免跨测混叠
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EXE = PROJECT_ROOT / "dist" / "大模型三人博弈系统.exe"
RUNNER_LOG = PROJECT_ROOT / "dist" / "runner_logs"

# ---------------------------------------------------------------- Win32 封装
user32 = ctypes.windll.user32
shell32 = ctypes.windll.shell32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32

GCLP_HICON = -14          # 窗口类小图标
WM_GETICON = 0x007F
ICON_SMALL = 0            # 16x16
ICON_BIG = 1              # 32x32
ICON_SMALL2 = 2
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010


def _win_text(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def visible_titles() -> list[str]:
    """枚举当前所有可见窗口标题（主线程安全，仅收集文本）。"""
    out: list[str] = []
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    @EnumProc
    def cb(hwnd: int, _lparam: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            t = _win_text(hwnd)
            if t:
                out.append(t)
        return True

    user32.EnumWindows(cb, 0)
    return out


def kill_all(proc_name: str = "大模型三人博弈系统.exe") -> None:
    """清理 onefile 父子进程（taskkill /T 递归），并等待互斥体释放。"""
    subprocess.run(
        ["taskkill", "/F", "/T", "/IM", proc_name],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=30)
    time.sleep(2.5)  # 等待 bootloader 父进程退出 → 命名互斥体释放


def spawn(exe: Path, args: list[str], env_extra: dict | None = None) -> subprocess.Popen:
    """后台启动 exe（DETACHED，避免与验证进程同组被信号干扰）。"""
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.Popen(
        [str(exe)] + args,
        creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS
        env=env, close_fds=True,
    )


def wait_title(substr: str, timeout: float = 25.0) -> str | None:
    """轮询等待含 substr 的可见窗口标题出现，返回标题或 None。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for t in visible_titles():
            if substr in t:
                return t
        time.sleep(0.5)
    return None


# ---------------------------------------------------------------- 图标验证
def _exe_icon_bitmap(exe: Path) -> "object | None":
    """从 exe 提取首个图标位图（32x32 RGB），返回 PIL Image 或 None。"""
    try:
        from PIL import Image
    except ImportError:
        return None
    # 单次提取大图标：ExW 返回 PHICON 数组，设置 restype 为指针数组
    PHICON = ctypes.POINTER(ctypes.c_void_p)
    _extract = shell32.ExtractIconExW
    _extract.restype = ctypes.c_uint
    n = _extract(str(exe), 0, None, None, 1)
    if n <= 0:
        return None
    hicon_big = ctypes.c_void_p()
    hicon_small = ctypes.c_void_p()
    got = _extract(str(exe), 0, ctypes.byref(hicon_big), ctypes.byref(hicon_small), 1)
    if got == 0 or not hicon_big.value:
        return None
    try:
        info = _get_icon_info(hicon_big.value)
        bmp = info.get("hbmColor")
        return _bmp_to_image(bmp) if bmp else None
    finally:
        user32.DestroyIcon(hicon_big.value)
        if hicon_small.value:
            user32.DestroyIcon(hicon_small.value)


def _get_icon_info(hicon: int) -> dict:
    class ICONINFO(ctypes.Structure):
        _fields_ = [
            ("fIcon", wt.BOOL), ("xHotspot", wt.DWORD), ("yHotspot", wt.DWORD),
            ("hbmMask", wt.HANDLE), ("hbmColor", wt.HANDLE),
        ]
    info = ICONINFO()
    if not user32.GetIconInfo(hicon, ctypes.byref(info)):
        return {}
    return {
        "hbmMask": info.hbmMask,
        "hbmColor": info.hbmColor,
    }


def _bmp_to_image(hbmp: int) -> "object | None":
    """把 GDI 位图句柄转 PIL Image（按 32bpp BGRA 读取像素）。"""
    try:
        from PIL import Image
    except ImportError:
        return None
    class BITMAP(ctypes.Structure):
        _fields_ = [
            ("bmType", wt.LONG), ("bmWidth", wt.LONG), ("bmHeight", wt.LONG),
            ("bmWidthBytes", wt.LONG), ("bmPlanes", wt.WORD), ("bmBitsPixel", wt.WORD),
            ("bmBits", ctypes.c_void_p),
        ]
    bmp = BITMAP()
    # 64 位句柄：必须显式声明 HGDIOBJ/指针类型，否则 ctypes 按 32 位收参溢出
    gdi32.GetObjectW.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p]
    gdi32.GetObjectW.restype = ctypes.c_int
    if not gdi32.GetObjectW(hbmp, ctypes.sizeof(BITMAP), ctypes.byref(bmp)) or bmp.bmWidth <= 0:
        return None
    w, h = bmp.bmWidth, bmp.bmHeight
    stride = w * 4
    buf = ctypes.create_string_buffer(stride * h)
    # 用 GetDIBits 读 BGRA 像素
    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
            ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
            ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
            ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
        ]
    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h  # top-down
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0  # BI_RGB
    hdc = user32.GetDC(0)
    gdi32.GetDIBits.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wt.UINT, wt.UINT,
        ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
    gdi32.GetDIBits.restype = ctypes.c_int
    try:
        ok = gdi32.GetDIBits(
            hdc, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
    finally:
        user32.ReleaseDC(0, hdc)
    if not ok:
        return None
    img = Image.frombytes("RGBA", (w, h), bytes(buf), "raw", "BGRA")
    return img.convert("RGB")


def _window_icon_bitmap(hwnd: int, big: bool = False) -> "object | None":
    """读取窗口 WM_GETICON 位图（16x16 或 32x32）。"""
    try:
        from PIL import Image
    except ImportError:
        return None
    fidx = ICON_BIG if big else ICON_SMALL
    hicon = user32.SendMessageW(hwnd, WM_GETICON, fidx, 0)
    if not hicon:
        hicon = user32.GetClassLongPtrW(hwnd, GCLP_HICON)
    if not hicon:
        return None
    try:
        info = _get_icon_info(hicon)
        if not info:
            return None
        img = _bmp_to_image(info["hbmColor"])
        if img is None:
            img = _bmp_to_image(info["hbmMask"])
        return img
    except ctypes.ArgumentError:
        return None


def _ahash(img: "object") -> int:
    """8x8 灰度平均哈希，返回 64-bit 整型。"""
    from PIL import Image
    g = img.convert("L").resize((8, 8), Image.LANCZOS)
    px = list(g.tobytes())  # L 模式 = 每像素 1 字节，等价 getdata 且无弃用警告
    avg = sum(px) / len(px)
    h = 0
    for i, v in enumerate(px):
        if v >= avg:
            h |= 1 << i
    return h
def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def verify_icon(exe: Path, hwnd: int, threshold: float = 0.78) -> tuple[bool, float]:
    """验证窗口小图标与 exe 图标一致性（AHash 相似度）。"""
    exe_img = _exe_icon_bitmap(exe)
    win_img = _window_icon_bitmap(hwnd)
    if exe_img is None or win_img is None:
        return False, 0.0
    ha, hw = _ahash(exe_img), _ahash(win_img)
    sim = 1.0 - _hamming(ha, hw) / 64.0
    return sim >= threshold, sim


# ---------------------------------------------------------------- 用例
class Result:
    def __init__(self) -> None:
        self.cases: list[tuple[str, bool, str]] = []

    def case(self, name: str, ok: bool, detail: str = "") -> bool:
        self.cases.append((name, ok, detail))
        tag = "PASS" if ok else "FAIL"
        print(f"  [{tag}] {name}" + (f"  ({detail})" if detail else ""))
        return ok

    @property
    def failed(self) -> list[tuple[str, str]]:
        return [(n, d) for n, ok, d in self.cases if not ok]

    @property
    def all_pass(self) -> bool:
        return not self.failed


def find_main_window_hwnd(substr: str, timeout: float = 25.0) -> int | None:
    """等待并返回含 substr 可见窗口的 hwnd（含 onefile 父子进程中 UI 进程）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for t in visible_titles():
            if substr in t:
                # 通过标题反查 hwnd
                hwnd = _hwnd_by_title(t)
                if hwnd:
                    return hwnd
        time.sleep(0.5)
    return None


def _hwnd_by_title(title: str) -> int | None:
    found: list[int] = []
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    @EnumProc
    def cb(hwnd: int, _l: int) -> bool:
        if _win_text(hwnd) == title and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(cb, 0)
    return found[0] if found else None


def case_manager_window(exe: Path, r: Result) -> None:
    print("[1] 无参启动 = 管理器窗口")
    kill_all()
    p = spawn(exe, [])
    try:
        title = wait_title("多任务管理器", 30)
        ok = title is not None
        r.case("管理器窗口出现", ok, title or "无窗口")
        r.mgr_hwnd = find_main_window_hwnd("多任务管理器", 3) if ok else None  # type: ignore[attr-defined]
    finally:
        kill_all()


def case_dual_instance(exe: Path, r: Result) -> None:
    print("[2] 双实例互斥拦截")
    kill_all()
    p1 = spawn(exe, [])
    time.sleep(7)
    b1 = wait_title("多任务管理器", 5)
    p2 = spawn(exe, [])
    time.sleep(7)
    titles = visible_titles()
    mgr_count = len([t for t in titles if "多任务管理器" in t])
    popup = any(t == "已在运行" for t in titles)
    ok = b1 is not None and mgr_count == 1 and popup
    r.case("第二实例被拦截（窗口数=1 + 弹框）", ok,
           f"manager窗口={mgr_count} 已在运行弹框={popup}")
    kill_all()


def case_game_window(exe: Path, r: Result) -> None:
    print("[3] game 角色 + env 传参 = 博弈窗口")
    kill_all()
    env = {"LLMA_TASK_ARGS": json.dumps([
        "--window-title", "验收-博弈窗口",
        "--mode", "brainstorm",
        "--topic", "验收测试主题",
    ], ensure_ascii=False)}
    p = spawn(exe, ["--role", "game"], env)
    try:
        title = wait_title("验收-博弈窗口", 30)
        r.case("博弈窗口出现（中文标题 + 多业务参数走 env）",
               title is not None, title or "无窗口")
        r.game_hwnd = find_main_window_hwnd("验收-博弈窗口", 3) if title else None  # type: ignore[attr-defined]
    finally:
        kill_all()


def case_game_multi(exe: Path, r: Result) -> None:
    print("[4] 博弈多开（不触发单实例互斥）")
    kill_all()
    e1 = {"LLMA_TASK_ARGS": json.dumps(["--window-title", "多开-窗口A"], ensure_ascii=False)}
    e2 = {"LLMA_TASK_ARGS": json.dumps(["--window-title", "多开-窗口B"], ensure_ascii=False)}
    g1 = spawn(exe, ["--role", "game"], e1)
    g2 = spawn(exe, ["--role", "game"], e2)
    try:
        t1 = wait_title("多开-窗口A", 30)
        t2 = wait_title("多开-窗口B", 10)
        r.case("两个博弈窗口并发", t1 is not None and t2 is not None,
               f"A={t1 is not None} B={t2 is not None}")
    finally:
        kill_all()


def case_manager_launch_task(exe: Path, r: Result) -> None:
    print("[5] 管理器 control 通道拉起子任务（端到端）")
    kill_all()
    RUNNER_LOG.mkdir(parents=True, exist_ok=True)
    # 预写一个 gui 任务，写 control 请求拉起
    task_id = "verify_task_01"
    tasks = {
        "tasks": [{
            "task_id": task_id, "name": "验收-任务A", "topic": "AI 与人类的协作",
            "mode": "brainstorm", "managed_by": "gui", "status": "registered",
        }],
        "states": [{"task_id": task_id, "status": "registered"}],
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (RUNNER_LOG / "tasks.json").write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
    ctrl = {"action": "launch", "task_id": task_id, "ts": time.time()}
    (RUNNER_LOG / "control.json").write_text(json.dumps(ctrl, ensure_ascii=False), encoding="utf-8")
    for f in ("control.done.json", "manager.log", "entry_probe.log", "gui_crash.log"):
        (RUNNER_LOG / f).unlink(missing_ok=True)

    p = spawn(exe, [])
    try:
        title = wait_title("验收-任务A", 60)
        r.case("子任务窗口出现（标题=任务名，证明 --window-title 走 env 生效）",
               title is not None, title or "无窗口")
    finally:
        kill_all()
        # 清理验收数据
        for f in ("tasks.json", "control.json", "control.done.json", "entry_probe.log", "gui_crash.log"):
            (RUNNER_LOG / f).unlink(missing_ok=True)
        d = RUNNER_LOG / task_id
        if d.exists():
            import shutil
            shutil.rmtree(d, ignore_errors=True)


def case_icons(exe: Path, r: Result) -> None:
    print("[6] 窗口图标与 exe 图标一致性")
    kill_all()
    # 管理器窗口
    p = spawn(exe, [])
    try:
        wait_title("多任务管理器", 30)
        hwnd = find_main_window_hwnd("多任务管理器", 5)
        if hwnd is None:
            r.case("管理器图标验证", False, "主窗口未找到")
        else:
            ok, sim = verify_icon(exe, hwnd)
            r.case("管理器窗口图标", ok, f"AHash 相似度 {sim:.2%}")
    finally:
        kill_all()
    # 博弈窗口
    env = {"LLMA_TASK_ARGS": json.dumps(["--window-title", "图标验证-博弈"], ensure_ascii=False)}
    g = spawn(exe, ["--role", "game"], env)
    try:
        wait_title("图标验证-博弈", 30)
        hwnd = find_main_window_hwnd("图标验证-博弈", 5)
        if hwnd is None:
            r.case("博弈窗口图标验证", False, "博弈窗口未找到")
        else:
            ok, sim = verify_icon(exe, hwnd)
            r.case("博弈窗口图标", ok, f"AHash 相似度 {sim:.2%}")
    finally:
        kill_all()


# ---------------------------------------------------------------- 主流程
def main() -> int:
    args = [a for a in sys.argv[1:]]
    exe = DEFAULT_EXE
    skip_icons = "--skip-icons" in args
    verbose = "--verbose" in args
    if "--exe" in args:
        i = args.index("--exe")
        exe = Path(args[i + 1])

    if not exe.exists():
        print(f"exe 不存在: {exe}")
        return 1
    print(f"=== 单 exe 验收: {exe} ===")
    print(f"    大小: {exe.stat().st_size / 1024 / 1024:.1f} MB  "
          f"时间: {time.strftime('%Y-%m-%d %H:%M', time.localtime(exe.stat().st_mtime))}")

    r = Result()
    case_manager_window(exe, r)
    case_dual_instance(exe, r)
    case_game_window(exe, r)
    case_game_multi(exe, r)
    case_manager_launch_task(exe, r)
    if not skip_icons:
        case_icons(exe, r)
    else:
        print("[6] 跳过图标验证（--skip-icons）")

    print("\n=== 结果汇总 ===")
    for name, ok, detail in r.cases:
        print(f"  {'✔' if ok else '✘'} {name}")
    failed = r.failed
    if failed:
        print(f"\nFAILED {len(failed)} 项:")
        for n, d in failed:
            print(f"  - {n}: {d}")
    else:
        print(f"\n全部通过（{len(r.cases)}/{len(r.cases)}）")
    return 0 if r.all_pass else 1


if __name__ == "__main__":
    sys.exit(main())
