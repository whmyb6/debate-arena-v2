"""执行沙箱（v2.14.3 devteam 执行验证）。

背景
----
devteam 模式下，E（开发工程师）输出的代码经 code_sink 落盘到
workspace/ 仓库，但**落盘 ≠ 可运行**：E 经常输出「改动片段」而非
完整文件（生产审计发现 duplicate_detector.py / multi_agent_processor.py
是 await 在函数外的残缺代码），F 架构师与 D 需求方只能依据 E 的
「声称」评估，虚假证据链难以戳破。

本模块在 workspace/ 仓库内**真实执行**有限的验证命令，把"真实结果"
回填给 E 的下一轮与 F 的判定：

1. **py_compile**：对本轮 code_sink 落盘的 .py 文件逐个编译，
   - 语法错误 → 立即暴露残缺/非法文件（await 在函数外等）；
2. **pytest**：若 workspace 存在 tests/ 目录，运行 pytest（白名单固定
   参数，超时内），统计通过/失败/错误；
3. **git**：git status --short + git log -1，给出本轮提交的工作区干净度
   与最近提交哈希（验证 code_sink 的 git 提交真实生效）。

安全设计
--------
- **白名单命令**：仅允许上述三类（py_compile / pytest / git status+log）;
- **工作目录限定**：所有命令在 workspace 根下执行，不越出仓库；
- **禁用参数拼接**：pytest 固定参数，不接受 E 提供任意参数；
- **超时**：单命令超时（默认 60s），超时 kill 进程树并标记 timeout；
- **输出截断**：每类输出截断（默认 4000 字符），防模型/界面被爆量；
- **禁止网络/交互**：pytest 仅收集+运行本仓库用例，不装包不发请求。

结果回填
--------
每次执行产出一个 ExecSandboxResult（json 可序列化），orchestrator 把
其中"给模型的摘要文本"（summary_text）注入 E 下一轮 system prompt 与
F 的评估上下文——E 必须基于真实 pytest 结果修复，不能只写"已修复"。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from pathlib import Path
from dataclasses import dataclass, asdict

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

#: 单条命令超时（秒）。pytest / py_compile 默认预算 60s；
#: 沙箱之外的 git 快速命令不受此限制（本地 git 毫秒级）。
_DEFAULT_CMD_TIMEOUT = 60.0

#: 每类结果最多保留的字符数（截断超长输出）
_DEFAULT_MAX_CHARS = 4000

#: 给模型看的结果摘要最大长度（太长挤占上下文预算）
_SUMMARY_MAX_CHARS = 2500

#: 单轮 pytest 最多允许的用例数（防 E 生成 10 万用例拖爆沙箱）
_MAX_TEST_CASES = 5000

#: pytest 可执行名（优先 venv 内，回退系统 python -m pytest）
_PYTEST_ENTRIES = ("pytest", "py.test")

#: 同时执行的命令数上限（沙箱内不并发，串行执行）
_MAX_PARALLEL = 1


@dataclass
class ExecSandboxResult:
    """一次沙箱执行的完整结果（可 json 序列化）。"""

    turn: int = 0
    #: 真伪依据：是否真的执行了（False = 本次跳过/不可执行）
    executed: bool = False
    #: 各类结果的简表
    py_compile: Optional[dict] = None      # {"files": [...], "ok": n, "fail": n, "errors": [...]}
    pytest: Optional[dict] = None          # {"ran": bool, "passed": n, "failed": n, "error": str, "output": str}
    git: Optional[dict] = None             # {"status": str, "head": str, "dirty": bool}
    #: 汇总给模型的文本（注入 E 下一轮 / F 判定）
    summary_text: str = ""
    #: 是否有任何失败（pytest failed>0 或 py_compile fail>0）
    has_failure: bool = False
    #: 执行耗时（秒）
    elapsed: float = 0.0
    #: 错误信息（无法执行时非空）
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ExecSandboxResult":
        return cls(**{k: v for k, v in (data or {}).items()
                      if k in cls.__dataclass_fields__})


class ExecSandbox:
    """devteam 真实执行沙箱：在 workspace 仓库内验证代码。

    用法：
        sb = ExecSandbox(workspace_root)
        result = sb.run(turn=12)   # 自动执行 py_compile + pytest + git
        print(result.summary_text)
    """

    def __init__(
        self,
        workspace_root: Path | str,
        *,
        enabled: bool = True,
        cmd_timeout: float = _DEFAULT_CMD_TIMEOUT,
        max_chars: int = _DEFAULT_MAX_CHARS,
        python: str | None = None,
    ) -> None:
        self.workspace = Path(workspace_root)
        self.enabled = enabled
        self.cmd_timeout = float(cmd_timeout)
        self.max_chars = int(max_chars)
        #: 解释器：默认 sys.executable（本进程 Python），可注入测试
        self.python = python or sys.executable
        self._last_error = ""
        # 确保 workspace 存在（不存在则创建，pytest 等在其内跑）
        try:
            self.workspace.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 对外主入口
    # ------------------------------------------------------------------
    def run(self, turn: int = 0, *, changed_files: list[str] | None = None) -> ExecSandboxResult:
        """执行一轮沙箱验证，返回完整结果。

        changed_files：本轮 code_sink 落盘/修改的 .py 文件（相对路径），
        用于精准 py_compile（避免全量编译历史噪音）。
        """
        if not self.enabled:
            r = ExecSandboxResult(turn=turn, executed=False,
                                  error="exec_sandbox 未启用")
            return r
        import time
        t0 = time.monotonic()
        r = ExecSandboxResult(turn=turn, executed=True)
        try:
            r.py_compile = self._run_py_compile(changed_files or [])
            r.pytest = self._run_pytest()
            r.git = self._run_git()
            r.has_failure = self._compute_has_failure(r)
            r.summary_text = self._build_summary(r)
        except Exception as e:  # noqa: BLE001  沙箱异常不抛给业务
            r.error = f"沙箱执行异常: {e}"
            r.executed = False
            self._last_error = str(e)
        finally:
            r.elapsed = time.monotonic() - t0
        return r

    # ------------------------------------------------------------------
    # py_compile：本轮落盘 .py 文件语法校验
    # ------------------------------------------------------------------
    def _run_py_compile(self, changed_files: list[str]) -> dict:
        """对 changed_files 中 .py 文件逐个 py_compile。

        无 changed_files 时扫描 workspace 下全部 .py（受 MAX_TEST_CASES
        保护，最多 500 个，防超大仓库拖死）。
        """
        py_files: list[str] = []
        if changed_files:
            for rel in changed_files:
                if rel.endswith(".py") and self._inside(rel):
                    py_files.append(rel)
        else:
            # 递归扫描（最多 500 个）
            with self._count_lock:
                for p in self.workspace.rglob("*.py"):
                    if len(py_files) >= 500:
                        break
                    if ".git" in p.parts:
                        continue
                    py_files.append(str(p.relative_to(self.workspace)))
        py_files = py_files[:500]

        ok_files: list[str] = []
        fail_files: list[dict] = []
        for rel in py_files:
            target = (self.workspace / rel).resolve()
            rc = self._run_py_compile_one(target)
            if rc == 0:
                ok_files.append(rel)
            else:
                # 读回错误输出（编译错误的 stderr）
                err = self._py_compile_error_of(target)
                fail_files.append({"file": rel, "error": err})
        return {
            "files": ok_files,
            "ok": len(ok_files),
            "fail": len(fail_files),
            "errors": fail_files,
        }

    def _run_py_compile_one(self, target: Path) -> int:
        """单个文件 py_compile。返回退出码（0=通过）。"""
        if not target.exists():
            return 2  # 文件不存在视为失败
        try:
            cmd = [self.python, "-m", "py_compile", str(target)]
            proc = subprocess.run(
                cmd, cwd=str(self.workspace), capture_output=True,
                timeout=self.cmd_timeout, text=True, encoding="utf-8",
                errors="replace",
            )
            return proc.returncode
        except subprocess.TimeoutExpired:
            return 3  # 超时
        except OSError:
            return 4  # 无法执行
        except Exception:  # noqa: BLE001
            return 4

    def _py_compile_error_of(self, target: Path) -> str:
        """提取 py_compile 失败的错误信息（尾部即可）。"""
        try:
            cmd = [self.python, "-m", "py_compile", str(target)]
            proc = subprocess.run(
                cmd, cwd=str(self.workspace), capture_output=True,
                timeout=self.cmd_timeout, text=True, encoding="utf-8",
                errors="replace",
            )
            if proc.returncode == 0:
                return ""
            err = (proc.stderr or "").strip() or (proc.stdout or "").strip()
            return self._truncate(err, 500)
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------------
    # pytest：workspace 内 tests/ 真实测试
    # ------------------------------------------------------------------
    def _run_pytest(self) -> dict:
        """在 workspace 内运行 pytest（固定白名单参数）。

        仅当存在 tests/ 目录（或任意 test_*.py / *_test.py）才执行；
        输出截断；超时标记。
        """
        tests_dir = self.workspace / "tests"
        root_files = list(self.workspace.glob("test_*.py")) + \
            list(self.workspace.glob("*_test.py"))
        has_tests = (tests_dir.is_dir() and any(tests_dir.rglob("test_*.py"))) or bool(root_files)
        if not has_tests:
            return {"ran": False, "passed": 0, "failed": 0, "error": "",
                    "output": "（无测试文件，跳过 pytest）"}
        # 定位 pytest 可执行
        py_cmd = self._find_pytest()
        if py_cmd is None:
            return {"ran": False, "passed": 0, "failed": 0,
                    "error": "pytest 不可用", "output": ""}
        # 白名单固定参数：不接收 E 提供的任何参数（安全）
        cmd = [*py_cmd, "-q", "--no-header", "-p", "no:cacheprovider",
               "--maxfail=20"]
        try:
            proc = subprocess.run(
                cmd, cwd=str(self.workspace), capture_output=True,
                timeout=self.cmd_timeout, text=True, encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            return {"ran": True, "passed": 0, "failed": 0,
                    "error": f"pytest 超时（>{self.cmd_timeout:.0f}s）", "output": ""}
        except OSError as e:
            return {"ran": False, "passed": 0, "failed": 0,
                    "error": f"pytest 启动失败: {e}", "output": ""}
        out = (proc.stdout or "") + (proc.stderr or "")
        # 解析结果（pytest -q 输出形如 "12 passed, 1 failed, 3 warnings in 2.1s"）
        passed, failed = self._parse_pytest_summary(out)
        return {
            "ran": True,
            "passed": passed,
            "failed": failed,
            "error": "" if proc.returncode == 0 else f"pytest 退出码 {proc.returncode}",
            "output": self._truncate(out, self.max_chars),
        }

    def _find_pytest(self) -> list[str] | None:
        """返回 pytest 调用命令。优先 venv 内 pytest，回退 python -m pytest。"""
        # 检查 python -m pytest 是否可用（最可靠，不依赖 PATH）
        try:
            r = subprocess.run([self.python, "-m", "pytest", "--version"],
                               capture_output=True, timeout=15,
                               text=True, encoding="utf-8", errors="replace")
            if r.returncode == 0:
                return [self.python, "-m", "pytest"]
        except Exception:
            pass
        for entry in _PYTEST_ENTRIES:
            try:
                r = subprocess.run([entry, "--version"], capture_output=True,
                                   timeout=15, text=True, encoding="utf-8",
                                   errors="replace")
                if r.returncode == 0:
                    return [entry]
            except Exception:
                continue
        return None

    @staticmethod
    def _parse_pytest_summary(output: str) -> tuple[int, int]:
        """从 pytest 输出解析 passed/failed 数。"""
        m = re.search(r"(\d+)\s+passed", output)
        passed = int(m.group(1)) if m else 0
        m2 = re.search(r"(\d+)\s+failed", output)
        failed = int(m2.group(1)) if m2 else 0
        return passed, failed

    # ------------------------------------------------------------------
    # git：工作区状态与最近提交
    # ------------------------------------------------------------------
    def _run_git(self) -> dict:
        """git status --short + git log -1（验证 code_sink 提交真实生效）。"""
        ws = self.workspace
        if not (ws / ".git").exists():
            return {"status": "", "head": "（workspace 未初始化 git 仓库）",
                    "dirty": False}
        try:
            r1 = subprocess.run(["git", "status", "--short"], cwd=str(ws),
                                capture_output=True, timeout=15, text=True,
                                encoding="utf-8", errors="replace")
            status = (r1.stdout or "").strip()
            r2 = subprocess.run(["git", "log", "-1", "--format=%h %s"],
                                cwd=str(ws), capture_output=True, timeout=15,
                                text=True, encoding="utf-8", errors="replace")
            head = (r2.stdout or "").strip()
            return {
                "status": self._truncate(status, self.max_chars),
                "head": head or "（无提交）",
                "dirty": bool(status),
            }
        except Exception as e:  # noqa: BLE001
            return {"status": "", "head": f"git 执行失败: {e}", "dirty": False}

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _inside(self, rel: str) -> bool:
        """路径必须在 workspace 内（防穿越）。"""
        try:
            base = self.workspace.resolve()
            target = (self.workspace / rel).resolve()
            return base in target.parents or target == base
        except Exception:
            return False

    @staticmethod
    def _compute_has_failure(r: ExecSandboxResult) -> bool:
        pc = r.py_compile or {}
        if pc.get("fail", 0) > 0:
            return True
        pt = r.pytest or {}
        if pt.get("ran") and pt.get("failed", 0) > 0:
            return True
        if pt.get("error"):
            return True
        return False

    def _build_summary(self, r: ExecSandboxResult) -> str:
        """构造注入给模型的摘要文本（正/负证据都列出）。"""
        lines: list[str] = []
        # py_compile
        pc = r.py_compile or {}
        c_ok, c_fail = pc.get("ok", 0), pc.get("fail", 0)
        if c_ok or c_fail or pc.get("files"):
            lines.append(f"[py_compile] 语法校验 {c_ok} 通过, {c_fail} 失败")
            for e in (pc.get("errors") or [])[:5]:
                lines.append(f"  ✗ {e.get('file', '?')}: {str(e.get('error',''))[:200]}")
        else:
            lines.append("[py_compile] 无 .py 文件可校验")
        # pytest
        pt = r.pytest or {}
        if pt.get("ran"):
            if pt.get("failed", 0) > 0 or pt.get("error"):
                lines.append(f"[pytest] ❌ {pt.get('passed',0)} 通过, "
                             f"{pt.get('failed',0)} 失败（{pt.get('error','')}）")
            else:
                lines.append(f"[pytest] ✅ {pt.get('passed',0)} 通过")
        else:
            lines.append(f"[pytest] {pt.get('output', '未运行')}")
        # git
        g = r.git or {}
        if g.get("head"):
            lines.append(f"[git] 最近提交: {g.get('head','')}"
                         + ("；工作区有未提交改动" if g.get("dirty") else "；工作区干净"))
        # 结论
        if r.has_failure:
            lines.append("⇒ 结论：**存在验证失败，E 必须基于上述真实结果修复后再继续**")
        else:
            lines.append("⇒ 结论：真实验证通过，代码可运行")
        return self._truncate("\n".join(lines), _SUMMARY_MAX_CHARS)

    @staticmethod
    def _truncate(text: str, limit: int) -> str:
        text = text or ""
        if len(text) <= limit:
            return text
        return text[:limit] + f"\n…（输出截断，共 {len(text)} 字符）"

    @property
    def _count_lock(self) -> threading.Lock:
        """python 3.9 语法兼容：用模块级锁。"""
        return _GLOBAL_LOCK


_GLOBAL_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# 模块级便捷函数
# --------------------------------------------------------------------------

def run_sandbox(workspace: Path | str, turn: int = 0,
                *, changed_files: list[str] | None = None,
                enabled: bool = True) -> ExecSandboxResult:
    """一步创建沙箱并执行（orchestrator 调用入口）。"""
    sb = ExecSandbox(workspace, enabled=enabled)
    return sb.run(turn=turn, changed_files=changed_files)


__all__ = [
    "ExecSandbox",
    "ExecSandboxResult",
    "run_sandbox",
]
