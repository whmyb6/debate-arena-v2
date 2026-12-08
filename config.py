"""配置读写（v2）：GUI 配置的持久化 + A/B/C 三方密钥保护。

在 v1 基础上：
- secrets 扩展到 a / b / c 三方；
- config.json 存三方脱敏配置（含 C 的评估间隔、记忆开关等）。

安全约定与 v1 完全一致：
1. config.json 中的 api_key 一律脱敏；
2. 真实密钥以 Windows DPAPI 加密存于 secrets.dat；
3. 日志目录绝不出现明文密钥。
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
from pathlib import Path

from models import SessionConfig, SpeakerConfig, mask_secret


def _resolve_root() -> Path:
    """运行时数据根目录（兼容 exe 打包）。

    - 源码/venv 模式：代码目录（__file__ 的父目录）；
    - PyInstaller 打包模式：**exe 所在目录**（不是 _MEI 临时解压目录——
      那里只有打包进去的内存文件，config.json 是运行期在 exe 旁创建的
      真实文件，用户可直接编辑）。统一走 version.get_data_root()。
    """
    import sys as _sys
    if getattr(_sys, "frozen", False):
        # 延迟导入避免环形依赖（version 不依赖 config）
        from version import get_data_root
        return get_data_root()
    return Path(__file__).resolve().parent


ROOT = _resolve_root()
CONFIG_PATH = ROOT / "config.json"
SECRETS_PATH = ROOT / "secrets.dat"
LOG_DIR = ROOT / "logs"


# --------------------------------------------------------------------------
# 跨进程原子写（A4：多任务/多会话并发写 config.json 的竞态收敛）
# --------------------------------------------------------------------------
# 写入统一收敛到 save_config：先写同目录临时文件 + 跨进程互斥锁，再
# 原子 replace。杜绝「A 写一半、B 读到残片」或「B 覆盖 A 的整段内容」。
# 跨进程锁用创建独占锁文件（O_EXCL）实现，避免额外依赖第三方库
# （portalocker/msvcrt 在 Windows 可用，但 O_EXCL 方案跨平台且零依赖）。
_CONFIG_WRITE_LOCK = threading.Lock()
_CONFIG_LOCK_FILE = ROOT / ".config.lock"


def _locked_write_text(target: Path, text: str) -> None:
    """带跨进程互斥的原子写：临时文件 + 锁 + rename。

    - 进程内：threading.Lock 防同进程多线程并发写；
    - 跨进程：独占创建 .config.lock 文件（O_EXCL），获取失败时短忙等重试；
    - 原子性：写同目录 .tmp 文件后 os.replace（同卷 rename 原子，不会出现残片）。
    """
    with _CONFIG_WRITE_LOCK:
        # 跨进程互斥：尝试独占创建锁文件
        deadline = _monotonic() + 5.0
        lock_fd: int | None = None
        while lock_fd is None:
            try:
                lock_fd = os.open(
                    str(_CONFIG_LOCK_FILE),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o644,
                )
            except FileExistsError:
                if _monotonic() >= deadline:
                    # 锁超时：锁文件可能来自崩溃残留，直接覆盖写入（最后写者胜）
                    try:
                        _CONFIG_LOCK_FILE.unlink()
                    except OSError:
                        pass
                    lock_fd = os.open(
                        str(_CONFIG_LOCK_FILE),
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                        0o644,
                    )
                    if lock_fd is None:
                        break
                else:
                    import time as _t

                    _t.sleep(0.05)
            except OSError:
                break
        try:
            # 同目录临时文件 → 原子替换（Windows 上 os.replace 覆盖现文件）
            fd, tmp_name = tempfile.mkstemp(
                prefix=".config-", suffix=".tmp", dir=str(target.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                os.replace(tmp_name, target)
            finally:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        finally:
            # 释放跨进程锁
            if lock_fd is not None:
                os.close(lock_fd)
            try:
                _CONFIG_LOCK_FILE.unlink()
            except OSError:
                pass


def _monotonic() -> float:
    import time as _t

    return _t.monotonic()


# --------------------------------------------------------------------------
# DPAPI
# --------------------------------------------------------------------------

def _dpapi_available() -> bool:
    return os.name == "nt"


def _dpapi_protect(plain: str) -> bytes | None:
    if not _dpapi_available():
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32

        raw = plain.encode("utf-8")
        blob_in = DATA_BLOB(len(raw), ctypes.cast(
            ctypes.create_string_buffer(raw, len(raw)), ctypes.POINTER(ctypes.c_char)))
        blob_out = DATA_BLOB()

        if not crypt32.CryptProtectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
        ):
            return None

        try:
            buf = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
        return buf
    except Exception:
        return None


def _dpapi_unprotect(cipher: bytes) -> str | None:
    if not _dpapi_available():
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32

        blob_in = DATA_BLOB(len(cipher), ctypes.cast(
            ctypes.create_string_buffer(cipher, len(cipher)), ctypes.POINTER(ctypes.c_char)))
        blob_out = DATA_BLOB()

        if not crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
        ):
            return None
        try:
            buf = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
        return buf.decode("utf-8")
    except Exception:
        return None


def _fallback_obfuscate(plain: str) -> bytes:
    return b"OBF1:" + base64.b64encode(plain.encode("utf-8"))


def _fallback_deobfuscate(data: bytes) -> str | None:
    if data.startswith(b"OBF1:"):
        try:
            return base64.b64decode(data[5:]).decode("utf-8")
        except Exception:
            return None
    return None


# --------------------------------------------------------------------------
# 密钥存取
# --------------------------------------------------------------------------

def save_secrets(config: SessionConfig) -> bool:
    """保存三方真实密钥到本机加密文件。"""
    payload = {
        "a": config.speaker_a.api_key or "",
        "b": config.speaker_b.api_key or "",
        "c": config.speaker_c.api_key or "",
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    blob = _dpapi_protect(raw.decode("utf-8"))
    if blob is None:
        blob = _fallback_obfuscate(raw.decode("utf-8"))
    try:
        SECRETS_PATH.write_bytes(blob)
        return True
    except OSError:
        return False


def load_secrets() -> dict[str, str]:
    """读取三方真实密钥。

    安全约定（v2 评估 P0-4）：密钥文件损坏（DPAPI 解密失败且伪混淆回退也失败，
    或内容不是合法 JSON）时**不再静默返回空**——打印警告并附恢复建议，
    避免用户误以为"从未保存过密钥"而重复录入，或带上一个残缺的 key 上线。
    """
    if not SECRETS_PATH.exists():
        return {}
    try:
        blob = SECRETS_PATH.read_bytes()
    except OSError as exc:
        print(f"[警告] 读取密钥文件失败（{SECRETS_PATH}）：{exc}")
        return {}
    plain = _dpapi_unprotect(blob)
    if plain is None:
        plain = _fallback_deobfuscate(blob)
    if not plain:
        print(
            f"[警告] 密钥文件（{SECRETS_PATH}）无法解密，可能已损坏或被篡改。\n"
            "       请在界面重新填写三方 API Key 并再次「保存配置」以修复。"
        )
        return {}
    try:
        data = json.loads(plain)
    except json.JSONDecodeError:
        print(
            f"[警告] 密钥文件（{SECRETS_PATH}）内容损坏（非法 JSON），"
            "已忽略损坏内容。请重新保存配置以覆盖。"
        )
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "a": str(data.get("a", "")),
        "b": str(data.get("b", "")),
        "c": str(data.get("c", "")),
    }


# --------------------------------------------------------------------------
# 配置读写
# --------------------------------------------------------------------------

def save_config(
    config: SessionConfig,
    *,
    include_secrets: bool = True,
    path: Path | str | None = None,
) -> bool:
    """保存配置到指定路径（默认全局 config.json）。

    R6 会话隔离：子任务可以把独立配置写到自己 runner_logs/<task_id>/config.json，
    避免多会话共享一个全局 config.json 互相覆盖主题/参数。
    """
    target = Path(path) if path else CONFIG_PATH
    try:
        data = config.to_dict(mask=True)
        # A4：原子写 + 跨进程互斥（临时文件 + 锁 + rename），
        # 杜绝多进程并发写 config.json 的竞态/残片覆盖。
        _locked_write_text(
            target, json.dumps(data, ensure_ascii=False, indent=2)
        )
    except OSError:
        return False
    if include_secrets and not path:
        # 密钥仍存全局 secrets.dat（本机用户级），子任务配置不落明文密钥
        save_secrets(config)
    return True


def load_config(path: Path | str | None = None) -> SessionConfig:
    """读取配置；path 为空读全局 config.json，否则读指定独立配置文件。

    R6 会话隔离：子任务带 --config <runner_logs/<id>/config.json> 启动时，
    只读取该任务自己的配置（从全局复制而来，topic 换成了任务主题），
    不再读/写全局 config.json，杜绝多任务互踩。
    """
    cfg_path = Path(path) if path else CONFIG_PATH
    config = SessionConfig()
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            config = SessionConfig.from_dict(raw)
        except (OSError, json.JSONDecodeError):
            config = SessionConfig()
    # 密钥：子任务配置只存脱敏值，真实密钥统一从全局 secrets.dat 还原
    secrets = load_secrets()
    for key, attr in (("a", "speaker_a"), ("b", "speaker_b"), ("c", "speaker_c")):
        if secrets.get(key):
            setattr(config, attr).api_key = secrets[key]
    return config


def verify_no_plaintext_secret() -> tuple[bool, list[str]]:
    """自检：确认 config.json 中不含明文密钥。"""
    problems: list[str] = []
    if not CONFIG_PATH.exists():
        return True, problems
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, [f"config.json 无法解析: {exc}"]

    for key in ("speaker_a", "speaker_b", "speaker_c"):
        sub = data.get(key) or {}
        value = str(sub.get("api_key", ""))
        if value and "***" not in value:
            problems.append(f"{key}.api_key 疑似明文（未脱敏）")
    return (not problems), problems


__all__ = [
    "ROOT",
    "CONFIG_PATH",
    "SECRETS_PATH",
    "LOG_DIR",
    "save_config",
    "load_config",
    "save_secrets",
    "load_secrets",
    "mask_secret",
    "verify_no_plaintext_secret",
]
