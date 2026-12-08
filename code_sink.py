"""代码落盘 + 本地版本控制（v2.14.0 devteam 开发模式）。

背景
----
devteam 模式下，开发工程师 E 的「代码实现」是大模型生成的 Markdown
文本块（python/bash/json/yaml 等），只存于 transcript.md /
prompts.jsonl / events.jsonl，磁盘上并没有真实文件。需求方 D 与
评测师 F 围绕"虚拟文件"自证，E 甚至可以伪造证据链（见生产会话
20261207083756_01：E 声称提交的 app/ 目录实际不存在）。

本模块把 E 输出的代码块**真正落盘**到会话目录下的 workspace/ 仓库：

1. 解析 B（E 角色）回答文本，提取所有 ``` 代码块；
2. 识别每个代码块对应的**目标路径**（优先级从高到低）：
   a. 代码块前 500 字符内的显式路径标注 —— E 输出的常见模式：
      「**修改**（`app/tools/circuit_breaker.py`）」「新增 `app/agents/planner.py`」
      「#### config.py」（标题行）；
   b. 首行特殊注释（`# path/to/file.py`、`// file: xxx`、`# -*- file: xxx -*-`）；
   c. 语言兜底：python→`<标题>.py`、bash→`<标题>.sh`、json→`<标题>.json`；
   d. 无任何上下文的代码块 → 丢弃（不猜测路径）。
3. 按路径写入 workspace/ 根目录（路径穿越校验，禁止 .. 逃逸）；
4. 每轮 commit：git add -A && git commit（本地版本控制，绝不 push）。

版本控制细节
------------
- 仓库根 = workspace/（该目录本身就是 git 仓库，.git 位于其内）；
- commit 使用命令行 git（PyInstaller 打包环境不保证 git 存在，缺失时
  静默降级为"只落盘、不 commit"，并在日志留痕）；
- user.name / user.email 取全局/局部 git 配置，缺失则用环境变量
  CODE_SINK_GIT_NAME / CODE_SINK_GIT_EMAIL，再缺失用固定默认值；
- 每轮提交一条：`devteam turn N: <摘要>`（摘要取被修改文件的短名）；
- 幂等：同轮重复处理（回调重放）不会重复写文件（按内容哈希去重）。

安全性
------
- 路径穿越防护：target 必须解析后仍位于 workspace 根内；
- 绝对路径拒绝；Windows 盘符（C:\）拒绝；
- 非法字符（\0）拒绝；文件总大小/个数上限防爆库。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

#: 代码块识别：```lang\n ... ```（语言可为空）
_FENCE_RE = re.compile(r"```([A-Za-z0-9_+-]*)[ \t]*\n(.*?)```", re.DOTALL)

#: 目标文件扩展名白名单（决定"像代码文件"）
_CODE_EXTS = {
    "py", "pyw", "ts", "js", "jsx", "tsx", "go", "java", "rb", "php",
    "sh", "bash", "zsh", "ps1", "bat", "cmd",
    "json", "yaml", "yml", "toml", "ini", "cfg", "conf",
    "md", "markdown", "txt",
    "sql", "css", "html", "htm", "vue", "svelte",
    "dockerfile", "makefile",
}

#: 语言 → 兜底扩展名（无路径标注时用标题生成文件名）
_LANG_EXT = {
    "python": "py", "py": "py",
    "bash": "sh", "sh": "sh", "shell": "sh",
    "javascript": "js", "js": "js",
    "typescript": "ts", "ts": "ts",
    "jsx": "jsx", "tsx": "tsx",
    "go": "go", "golang": "go",
    "java": "java",
    "json": "json",
    "yaml": "yaml", "yml": "yaml",
    "toml": "toml", "ini": "ini",
    "sql": "sql",
    "css": "css", "html": "html",
    "markdown": "md", "md": "md",
    "text": "txt", "txt": "txt",
}

#: 兜底时生成「标题」的已知小节关键词（#### 标题 / ### 标题）
#: 标题行路径：仅接受「行首 + #+/【/或独立行的 `路径`:」格式。
#: 正文中间的反引号引用（如 "sha256sum data/matching_results.json 存在"）
#: 是噪声主要来源，必须排除——标题行模式：
#:   #### config.py
#:   ### app/agents/planner.py
#:   `app/utils/mask.py`：
#: （要求扩展名后是行尾/冒号/空白，且整体在行首位置）
_TITLE_RE = re.compile(
    r"(?m)^[ \t]*(?:#{2,6}[ \t]+|【)?`?([A-Za-z_][\w./\-]*?"
    r"\.(?:pyw|py|tsx|jsx|json|yaml|yml|markdown|js|ts|go|java|rb|php|sh|bash|zsh|toml|ini|sql|css|html|md|txt))"
    r"`?[:：]?[ \t]*(?:\n|$)",
)

#: 显式路径标注（代码块前 500 字符内找）：
#: 「新增 `app/agents/validator.py`」「修改（`app/tools/x.py`）」
#: 「保存至 path/x.py」「写入 path/x.py」「位于 path/x.py」
#: 捕获组包含可选前缀（../、绝对路径、盘符），供 _safe_rel_path 安全拒绝。
#: 扩展名整体锚定：`[\w./\-]*?` 非贪婪 + 尾部扩展名交替（长优先），
#: 并以"扩展名后必须是反引号/空白/标点"前瞻保证 schema.json 不被截成 schema.js。
_PATH_HINT_RE = re.compile(
    r"(?:新增|创建|更新|修改|改写|保存|写入|生成|提交|放到|位于|在|路径为|文件为|文件名[:：]|####|###|##|#)"
    r"[^\n，。；]{0,36}?"
    r"`?((?:(?:\.\./)+|/|[A-Za-z]:[\\/])?[A-Za-z_][\w./\-]*?"
    r"\.(?:pyw|py|tsx|jsx|json|yaml|yml|markdown|js|ts|go|java|rb|php|sh|bash|zsh|toml|ini|sql|css|html|md|txt))"
    r"(?=[`\s，。；：)）\]】])",
    re.IGNORECASE,
)

#: 首行特殊注释路径：`# path/to/x.py` / `// file: path` / `# -*- file: path -*-`
_HEADER_HINT_RE = re.compile(
    r"^[ \t]*(?:#|//|--|;|\*)[ \t]*"
    r"(?:file|path|保存至|保存到|路径)[:：= \t]+"
    r"((?:(?:\.\./)+|/|[A-Za-z]:[\\/])?[A-Za-z_][\w./\-]*\.\w+)",
    re.IGNORECASE | re.MULTILINE,
)

#: 识别"代码块前是否有路径标注语境的窗口"
_HINT_WINDOW = 500

#: 仓库内文件总大小上限（100 MB，防 E 疯狂输出爆盘）
MAX_TOTAL_BYTES = 100 * 1024 * 1024
#: 单文件大小上限（10 MB）
MAX_FILE_BYTES = 10 * 1024 * 1024
#: 单轮最多落盘文件数（防一回合 200 个代码块全部刷盘）
MAX_FILES_PER_TURN = 50

#: git 现场配置（缺失全局配置时使用，不写全局 .gitconfig，仅当前仓库）
_FALLBACK_GIT_NAME = "tri-llm-arena-devbot"
_FALLBACK_GIT_EMAIL = "devbot@tri-llm-arena.local"


class CodeSinkError(Exception):
    """code_sink 内部错误（路径非法/超出上限等）。"""


# --------------------------------------------------------------------------
# 落盘结果
# --------------------------------------------------------------------------

class WrittenFile:
    """一次成功落盘的记录。"""

    __slots__ = ("rel_path", "abs_path", "language", "bytes", "sha256",
                 "source", "written")

    def __init__(self, rel_path: str, abs_path: str, language: str,
                 size: int, sha256: str, source: str, written: bool) -> None:
        self.rel_path = rel_path            #: 仓库相对路径（POSIX 风格）
        self.abs_path = abs_path            #: 磁盘绝对路径
        self.language = language            #: 代码块语言（可能为空）
        self.bytes = size                   #: 字节数
        self.sha256 = sha256                #: 内容哈希
        self.source = source                #: 路径来源（path_hint/title_hint/header/drop）
        self.written = written              #: 本次是否真正写入（False=内容未变）

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "abs_path": self.abs_path,
            "language": self.language,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "source": self.source,
            "written": self.written,
        }


# --------------------------------------------------------------------------
# 核心类
# --------------------------------------------------------------------------

class CodeSink:
    """把 E（B 角色）输出中的代码块解析、落盘并纳入本地 git 版本控制。

    用法（orchestrator 每轮 B 回答后调用）：:

        sink = CodeSink(session_dir / "workspace", topic=topic)
        sink.process_b_output(b_answer, turn=42)
        sink.commit(turn=42, files=written)
    """

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        topic: str = "",
        enabled: bool = True,
        auto_commit: bool = True,
        git_name: str | None = None,
        git_email: str | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root)
        self.topic = topic or ""
        self.enabled = bool(enabled)
        self.auto_commit = bool(auto_commit)
        self.git_name = git_name or os.environ.get("CODE_SINK_GIT_NAME") or ""
        self.git_email = git_email or os.environ.get("CODE_SINK_GIT_EMAIL") or ""

        #: 已落盘文件集合（内容哈希 → rel_path），防同轮/历史重复落盘
        self._seen_hashes: set[str] = set()
        #: 累计落盘字节数
        self._total_bytes = 0
        #: 是否已尝试过 git（git 缺失时置 False 降级）
        self._git_available: bool | None = None
        self._last_error: str = ""

        if self.enabled:
            try:
                self.workspace_root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self._last_error = f"workspace 目录创建失败：{exc}"
                self.enabled = False

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------

    def process_b_output(
        self,
        b_text: str,
        turn: int = 0,
        *,
        return_dropped: bool = False,
    ) -> list["WrittenFile"]:
        """解析 B（E 角色）的整段回答文本，落盘其中所有可识别路径的代码块。

        - 返回本次实际写入（含内容未变但路径命中的确认）的文件记录；
        - dropped：无路径/无标题可定位的代码块（其内容仍可能落回
          transcript，这里只是不落盘）。
        """
        if not self.enabled or not b_text:
            return []
        written: list["WrittenFile"] = []
        dropped: list[str] = []
        fenced = list(_FENCE_RE.finditer(b_text))
        if not fenced:
            return []

        for i, m in enumerate(fenced):
            lang = (m.group(1) or "").strip().lower()
            code = m.group(2)
            # 空代码块跳过
            if not code.strip():
                continue
            # 代码块总数超限：只处理前 MAX_FILES_PER_TURN 个可定位的
            if len(written) >= MAX_FILES_PER_TURN:
                dropped.append(f"[超限] 第 {i + 1} 个代码块被跳过")
                break

            # ---- 定位目标路径 ----
            pre = b_text[max(0, m.start() - _HINT_WINDOW):m.start()]
            rel_path, source = self._resolve_path(pre, code, lang)

            if rel_path is None:
                dropped.append(f"[{lang or '?'}] 无路径标注")
                continue

            # ---- 路径安全校验 ----
            try:
                safe_rel = self._safe_rel_path(rel_path)
            except CodeSinkError:
                dropped.append(f"[{lang or '?'}] 非法路径 {rel_path}")
                continue

            # ---- 写入 ----
            try:
                wf = self._write_file(safe_rel, code, lang, source)
            except CodeSinkError as exc:
                dropped.append(str(exc))
                continue
            written.append(wf)

        if return_dropped:
            self._dropped = dropped
        return written

    def commit(
        self,
        turn: int = 0,
        *,
        files: list["WrittenFile"] | None = None,
        message: str = "",
    ) -> bool:
        """git add -A && git commit（本地版本控制）。

        - 无 git / 无改动 / 仓库尚未初始化 → 返回 False（不抛异常）；
        - 返回 True 表示本次产生了一次提交。
        """
        if not self.enabled or not self.auto_commit:
            return False
        if not self._ensure_git_repo():
            return False
        # 无实际写入则跳过提交（避免空 commit 污染历史）
        if files is not None:
            real = [f for f in files if getattr(f, "written", True)]
            if not real:
                return False
        proj = self._ident()
        if not proj:
            # 缺 user.name/email 时给当前仓库做局部配置（不改全局）
            ok = self._git(["config", "user.name", self.git_name or _FALLBACK_GIT_NAME])
            ok2 = self._git(["config", "user.email", self.git_email or _FALLBACK_GIT_EMAIL])
            if ok is None or ok2 is None:
                return False
        # git add -A && git commit（add 失败返回 None 或退出码非 0）
        add = self._git(["add", "-A"])
        if add is None or add[0] != 0:
            return False
        msg = message or self._default_commit_message(turn, files)
        cm = self._git(["commit", "-m", msg])
        # commit 退出码 0 = 提交成功；1 = 无改动（也视为幂等成功）
        return cm is not None and cm[0] in (0, 1)

    # ------------------------------------------------------------------
    # 路径识别
    # ------------------------------------------------------------------

    def _resolve_path(self, pre: str, code: str, lang: str) -> tuple[str | None, str]:
        """返回 (相对路径, 来源标记)；无法定位返回 (None, '')。

        优先级：
        1. 前文显式路径标注（_PATH_HINT_RE，取最后一个命中——越靠近代码块越准）；
           但若路径标注与代码块之间隔了其他代码块围栏（````），则不适用
           （避免多个代码块共享同一路径标注的串扰）；
        2. 首行注释携带的路径（# file: xxx / // path: xxx）；
        3. 前文小节标题（_TITLE_RE：#### agent.py / ### config.py）；
        4. 语言兜底（python → <最近小节名>.py）；
        5. 都无法定位 → None（丢弃）。

        噪声抑制：
        - 显式 hint 只接受「含目录的路径」或「反引号包裹的裸文件名」——
          裸文件名出现在正文段落中间（如 "…collaborative_orchestrator" 后
          跟 py）极易是段落截断碎片（aw.js/esults.js/lidator.py），
          需要反引号或标题行这样的强锚定才可信。
        """
        # 1) 显式路径标注（近邻约束：路径标注必须在最近的围栏之前）
        hints = list(_PATH_HINT_RE.finditer(pre))
        if hints:
            # 找 pre 中最后一个代码块围栏位置（```），若在路径标注之后则视为
            # "隔了另一个代码块"，路径标注不再适用于当前块。
            last_fence = pre.rfind("```")
            if last_fence == -1 or hints[-1].start() > last_fence:
                cand = hints[-1].group(1).strip()
                if self._strong_enough_hint(cand, pre, hints[-1]):
                    return cand, "path_hint"

        # 2) 首行注释
        hm = _HEADER_HINT_RE.search(code)
        if hm:
            return hm.group(1).strip(), "header_hint"

        # 3) 前文小节标题（同样受近邻约束：标题本身常是 "#### xxx.py" 直立文本）
        tm = _TITLE_RE.search(pre)
        if tm:
            return tm.group(1).strip(), "title_hint"

        # 4) 语言兜底：用最近的小节（#### / ### + 大标题）转文件名
        ext = _LANG_EXT.get(lang)
        if ext:
            fallback = self._lang_fallback_name(pre, ext, lang)
            if fallback:
                return fallback, "lang_fallback"

        return None, ""

    @staticmethod
    def _strong_enough_hint(cand: str, pre: str, m: re.Match) -> bool:
        """判断路径 hint 是否足够可信（防正文碎片噪声）。

        可信条件（任一）：
        a. 含目录分隔（app/x.py、tests/…）→ 结构性完整；
        b. 反引号包裹（`config.py`）→ 模型显式标注；
        c. 位于行首（标题行 #### config.py）→ 结构上下文；
        d. 前文是「新增/修改/保存」等动作动词且紧跟（≤6 字符内）。
        """
        # a. 含目录
        if "/" in cand or "\\" in cand:
            return True
        # b. 反引号包裹
        start = m.start() - 1
        if start >= 0 and pre[start] == "`":
            return True
        # c. 行首标题
        if m.start() == 0 or pre[m.start() - 1] == "\n":
            return True
        # d. 动作动词紧跟
        tail = pre[max(0, m.start() - 8):m.start()]
        if any(k in tail for k in ("新增", "修改", "更新", "保存", "写入", "创建", "文件")):
            return True
        return False

    def _lang_fallback_name(self, pre: str, ext: str, lang: str) -> str | None:
        """语言兜底：从前文找「#### Xxx」「### Xxx」「## Xxx」小标题。"""
        # 最近一个三级/四级标题
        m = re.search(
            r"^[ \t]*#{2,4}[ \t]+([^\n#]{2,40}?)[ \t]*$",
            pre,
            re.MULTILINE,
        )
        if not m:
            return None
        title = m.group(1).strip()
        # 去掉已有的扩展名
        base = re.sub(r"\.\w+$", "", title)
        # 只保留词法安全的片段
        base = re.sub(r"[^\w\u4e00-\u9fff\-]+", "_", base)
        base = base.strip("_")
        if not base:
            return None
        return f"{base}.{ext}"

    # ------------------------------------------------------------------
    # 写入与安全
    # ------------------------------------------------------------------

    def _safe_rel_path(self, rel_path: str) -> str:
        """规范化并校验相对路径（防穿越/防绝对路径/防盘符）。"""
        p = rel_path.strip().replace("\\", "/")
        # 去反引号与引号
        p = p.strip("`\"' ")
        if not p:
            raise CodeSinkError("空路径")
        # 绝对路径 / Windows 盘符拒绝
        if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
            raise CodeSinkError(f"绝对路径拒绝：{p}")
        # 解析后必须在仓库内
        norm = Path(p)
        parts = norm.parts
        if any(part == ".." for part in parts):
            raise CodeSinkError(f"路径穿越拒绝：{p}")
        # 非法字符
        if "\x00" in p or ":" in p:
            raise CodeSinkError(f"非法字符：{p}")
        # 目录路径（带尾部 /）拒绝
        if p.endswith("/"):
            raise CodeSinkError(f"目录路径拒绝：{p}")
        return p

    def _write_file(
        self, rel_path: str, code: str, lang: str, source: str,
    ) -> "WrittenFile":
        """把代码块内容写入仓库，返回落盘记录。

        - 内容哈希去重：同路径同内容不再覆写（written=False）；
        - 大小上限校验（单文件/总量）。
        """
        target = self.workspace_root / rel_path
        # 规范化后再解析一次，双保险防 ../ 逃逸
        resolved = target.resolve()
        root_resolved = self.workspace_root.resolve()
        if not str(resolved).startswith(str(root_resolved)):
            raise CodeSinkError(f"路径逃逸拒绝：{rel_path}")

        data = code.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise CodeSinkError(f"单文件超限：{rel_path} {len(data)}B")
        sha = hashlib.sha256(data).hexdigest()
        key = f"{rel_path}:{sha}"

        written = False
        if key not in self._seen_hashes:
            if self._total_bytes + len(data) > MAX_TOTAL_BYTES:
                raise CodeSinkError(f"仓库总量超限：{rel_path}")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() and target.read_bytes() == data:
                    # 内容一致：不覆写（保留 mtime），但仍登记
                    pass
                else:
                    target.write_bytes(data)
                    written = True
            except OSError as exc:
                raise CodeSinkError(f"写入失败 {rel_path}: {exc}") from exc
            self._seen_hashes.add(key)
            self._total_bytes += len(data)

        return WrittenFile(
            rel_path=rel_path,
            abs_path=str(target),
            language=lang,
            size=len(data),
            sha256=sha,
            source=source,
            written=written,
        )

    # ------------------------------------------------------------------
    # git 封装
    # ------------------------------------------------------------------

    def _ensure_git_repo(self) -> bool:
        """确保 workspace 是 git 仓库（.git 存在则跳过，否则 git init）。"""
        if not self.workspace_root.exists():
            return False
        if (self.workspace_root / ".git").exists():
            return True
        try:
            r = self._git(["init", "-q"])
            return r is not None and r[0] == 0
        except CodeSinkError:
            return False

    def _ident(self) -> bool:
        """是否已有 user.name / user.email（局部或全局）。"""
        nm = self._git(["config", "user.name"])
        em = self._git(["config", "user.email"])
        return bool(nm and em and nm[0] == 0 and em[0] == 0)

    def _git(self, args: list[str], *, _retry: bool = False) -> tuple[int, str] | None:
        """执行 git 命令。

        - git 不可用/超时 → None（调用方降级"只落盘不提交"）；
        - 成功 → (returncode, stdout)。
        注意：调用方需自行区分 returncode 的业务含义（如
        `git diff --cached --quiet` 退出码 1 = 有差异，属正常）。
        """
        if self._git_available is False:
            return None
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=str(self.workspace_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except FileNotFoundError:
            self._git_available = False
            self._last_error = "git 命令不可用，落盘不提交"
            return None
        except subprocess.TimeoutExpired:
            self._last_error = "git 命令超时"
            return None
        if not _retry:
            self._git_available = True
        if proc.returncode != 0:
            self._last_error = f"git {args[0]} 失败: {proc.stderr.strip()[:200]}"
        return proc.returncode, proc.stdout.strip()

    def _default_commit_message(self, turn: int, files: list["WrittenFile"] | None = None) -> str:
        """生成默认提交信息：devteam turn N: 文件1, 文件2…"""
        names = [f.rel_path for f in files or []]
        names = sorted(set(names))
        if not names:
            return f"devteam turn {turn}: 代码落盘"
        joined = ", ".join(names[:5])
        if len(names) > 5:
            joined += f" (+{len(names) - 5} 个文件)"
        return f"devteam turn {turn}: {joined}"

    # ------------------------------------------------------------------
    # 状态导出（供断点恢复 / 界面展示）
    # ------------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """输出可持久化的状态摘要（供 state.json 与界面）。"""
        return {
            "workspace": str(self.workspace_root),
            "enabled": self.enabled,
            "auto_commit": self.auto_commit,
            "total_bytes": self._total_bytes,
            "seen_files": len(self._seen_hashes),
            "last_error": self._last_error,
        }

    @classmethod
    def count_files(cls, root: str | Path) -> int:
        """统计仓库内非 .git 的文件数（供界面展示）。"""
        try:
            r = Path(root)
            if not r.exists():
                return 0
            n = 0
            for p in r.rglob("*"):
                if p.is_file() and ".git" not in p.parts:
                    n += 1
            return n
        except OSError:
            return 0
