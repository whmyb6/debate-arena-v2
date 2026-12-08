"""子任务运行器：管理多个独立会话进程，支持并发调度、状态轮询与外部任务纳管。

设计：
- 每个子任务 = 一个独立 python 子进程（headless cli.py --log-root <独立目录>）。
- 并发控制：running 计数（非信号量，set_max_concurrent 可动态调整且不失效）。
- 隔离性：每个任务独立日志目录 + 独立进程，互不干扰。
- 状态机：waiting -> running -> finished / error / stopped（stop 可在任意阶段）。
- 外部纳管：adopt_existing() 可将「已在运行的 v2 主会话」注册为受管子任务
  （managed_by="adopted"），停止/删除时对该 PID 发终止动作，而不是由本模块
  重新拉起一个进程（满足“不关闭现有程序、现有 v2 作为子任务”的要求）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from version import (  # noqa: E402
    MANAGER_VERSION,
    TASKS_SCHEMA_VERSION,
    get_data_root,
    task_window_title,
)

# 项目根 = 数据根（源码模式=代码目录；exe 打包模式=exe 所在目录）。
# 所有运行数据（runner_logs/tasks.json/logs）都落在数据根下，
# 保证 PyInstaller 打包后 exe 可整体搬移且数据可见。
PROJECT_DIR = get_data_root()
RUNNER_LOG_DIR = PROJECT_DIR / "runner_logs"
TASKS_FILE = RUNNER_LOG_DIR / "tasks.json"
STALE_AFTER_SECONDS = 20 * 60   # adopted 任务 events.jsonl 超过该时长未写新事件视为停滞

# 永久守护重启熔断参数（v2.11.1）
# 进程退出后自动重启续跑，但「短时间内连续快速崩溃」说明配置/环境有硬伤，
# 无限重启只会烧轮次与 Token。窗口内连续退出超过阈值即熔断为 error 停手。
RESTART_WINDOW_SEC = 60           # 熔断观察窗口（秒）
RESTART_MAX_WITHIN_WINDOW = 5     # 窗口内允许的最大连续退出次数（含首次）

# 外部控制通道：任何外部进程（含 AI 助手）只需写入该文件即可让管理器代为
# 拉起/停止博弈子进程。关键设计：真正 spawn 的是管理器（桌面侧父链），因此
# 子任务进程能独立存活，不随「写入方」的会话退出而消失。
# {"action": "launch", "task_id": "..."} / {"action": "stop", "task_id": "..."}
CONTROL_FILE = RUNNER_LOG_DIR / "control.json"
CONTROL_DONE_FILE = RUNNER_LOG_DIR / "control.done.json"   # 每次处理后残留（供外部确认）


@dataclass
class TaskSpec:
    """一个子任务的定义（持久化为 tasks.json 的一条记录）。"""

    task_id: str
    name: str
    topic: str
    mode: str = "brainstorm"
    max_turns: int = 0       # 0 = 无限（永久执行）；>0 = 达到新增轮数后优雅停止
    managed_by: str = "runner"   # runner=本模块启动 / adopted=纳管的外部进程
    auto_start: bool = True      # 调度器是否自动拉起（resumable 默认 False，手动启动）
    permanent: bool = True       # 永久守护：进程退出（含异常/正常完成）后自动重启续跑
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    restart_count: int = 0       # 连续崩溃/退出次数（重启保护用，不落盘）

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "name": self.name,
            "topic": self.topic,
            "mode": self.mode,
            "max_turns": self.max_turns,
            "managed_by": self.managed_by,
            "auto_start": self.auto_start,
            "permanent": self.permanent,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "TaskSpec":
        managed_by = str(d.get("managed_by", "runner"))
        # 兼容旧记录：resumable 任务必须手动启动（v2 启动权收归管理器），
        # 历史 tasks.json 没有 auto_start 字段时强制为 False。
        auto_start = bool(d.get("auto_start", True))
        if managed_by == "resumable":
            auto_start = False
        return cls(
            task_id=str(d.get("task_id", "")),
            name=str(d.get("name", "")),
            topic=str(d.get("topic", "")),
            mode=str(d.get("mode", "brainstorm")),
            max_turns=int(d.get("max_turns", 0)),
            managed_by=managed_by,
            auto_start=auto_start,
            permanent=bool(d.get("permanent", True)),
            created_at=str(d.get("created_at", "")),
        )


@dataclass
class TaskState:
    """运行期的任务瞬时状态（不持久化，重启后从 tasks.json + 进程/日志重建）。"""

    spec: TaskSpec
    status: str = "waiting"          # waiting / running / stopped / finished / error
    pid: int | None = None
    log_dir: Path | None = None
    started_at: str | None = None
    finished_at: str | None = None
    turns: int = 0
    total_tokens: int = 0
    fail_count: int = 0          # A/B/C 调用失败总数（来自 live_stats 的 a/b/c_failures）
    error: str | None = None
    manual_start: bool = False   # 由 start_task() 手动排队（本次拉起的通行证）
    #: 删除标记：置位后永久守护不会重启（删除过程中避免「删了又拉起」竞态）
    _deleting: bool = field(default=False, repr=False, compare=False)
    #: 熔断观察窗口起点（_finalize_task 重启判定用，不落盘）
    _restart_window_start: float = field(default=0.0, repr=False, compare=False)
    # 事件流增量聚合缓存：_last_ev_tail_off 记录已聚合到的文件字节偏移，
    # 每次只读新增部分，避免全量扫描大文件（主会话 events 已达数十万行）。
    _ev_tail_off: int = field(default=0, repr=False, compare=False)
    _ev_turn_floor: int = field(default=0, repr=False, compare=False)
    _ev_sig: tuple = field(default=(), repr=False, compare=False)
    proc: subprocess.Popen | None = field(default=None, repr=False, compare=False)

    @property
    def adopted(self) -> bool:
        return self.spec.managed_by == "adopted"

    @property
    def last_write_ts(self) -> float | None:
        """会话 events.jsonl 的最后写入时刻（用于 adopted 停滞检测）。"""
        if self.log_dir is None:
            return None
        ev = self.log_dir / "events.jsonl"
        try:
            return ev.stat().st_mtime
        except OSError:
            return None

    def public_dict(self) -> dict:
        return {
            "task_id": self.spec.task_id,
            "name": self.spec.name,
            "topic": self.spec.topic,
            "mode": self.spec.mode,
            "max_turns": self.spec.max_turns,
            "managed_by": self.spec.managed_by,
            "created_at": self.spec.created_at,
            "status": self.status,
            "pid": self.pid,
            "log_dir": str(self.log_dir) if self.log_dir else None,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "turns": self.turns,
            "total_tokens": self.total_tokens,
            "fail_count": self.fail_count,
            "error": self.error,
        }


class TaskRunner:
    """管理多个子任务的调度器。

    用法：
        runner = TaskRunner(max_concurrent=-1)  # -1 = 不限制；N = 同时最多 N 个任务
        runner.start()                     # 启动调度线程（后台守护）
        runner.adopt_existing()            # （可选）把正在运行的 v2 主会话纳管进来
        task = runner.add_task(name, topic, mode, max_turns)
        runner.remove_task(task_id)        # 删除任务（终止进程 + 连带清理数据）
        runner.snapshot() -> list[dict]    # 实时状态（供 UI 刷新）
    退出：
        runner.shutdown()                  # 停止所有受管子任务
    """

    def __init__(self, max_concurrent: int = -1, *, auto_start: bool = True,
                 base_dir: Path | str | None = None) -> None:
        # 最大任务数（同时运行的任务上限）：-1/0 = 不限制（无穷）。
        # 正数 = 同时最多 N 个子任务并发。
        self.max_concurrent = self._normalize_concurrent(max_concurrent)
        self._lock = threading.RLock()
        self._states: dict[str, TaskState] = {}
        self._running_count = 0              # 当前由本模块启动并在运行的进程数
        self._sched_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()       # 新任务/并发变化时唤醒调度循环
        self._logger = logging.getLogger("task_runner")
        # 调度心跳（外部监控判断调度线程是否停摆）
        self._last_beat = time.time()
        self._last_beat_write = 0.0

        # v2.14.2：默认大模型配置模板（首个被拉起子任务的实际 A/B/C 配置）。
        # 用户只需在第一个子任务里填一次 base_url/api_key/model，
        # 后续角色与新建子任务都继承该模板，减少重复输入。
        # 结构：{"speaker_a": {...}, "speaker_b": {...}, "speaker_c": {...}}
        # 持久化到 tasks.json（模板键），重启后保留。
        self._model_template: dict | None = None

        # R9：base_dir 可注入（测试用临时目录，生产默认 PROJECT_DIR）
        self._base_dir = Path(base_dir) if base_dir else PROJECT_DIR
        (self._base_dir / "runner_logs").mkdir(parents=True, exist_ok=True)
        self._load_tasks()
        if auto_start:
            self.start()

    # ------------------------------------------------------------------
    # tasks.json 持久化
    # ------------------------------------------------------------------
    @property
    def _tasks_file(self) -> Path:
        return self._base_dir / "runner_logs" / "tasks.json"

    def _load_tasks(self) -> None:
        try:
            tasks_file = self._tasks_file
            if tasks_file.exists():
                data = json.loads(tasks_file.read_text(encoding="utf-8"))
                # ---- v2.14.2：恢复默认大模型模板 ----
                if isinstance(data.get("model_template"), dict) and \
                        data.get("model_template"):
                    self._model_template = data["model_template"]
                # ---- 版本控制校验 ----
                file_schema = int(data.get("schema_version", 1))  # 旧文件无该字段→v1
                file_mgr = str(data.get("manager_version", "?"))
                if file_schema > TASKS_SCHEMA_VERSION:
                    # 未来版本的任务文件：当前管理器可能不兼容，拒绝加载并告警
                    self._logger.warning(
                        "任务文件 schema_version=%d 高于当前支持 %d（管理器 %s），"
                        "拒绝加载以避免损坏数据；请升级管理器后重试。",
                        file_schema, TASKS_SCHEMA_VERSION, MANAGER_VERSION)
                    return
                if file_schema < TASKS_SCHEMA_VERSION:
                    # 旧版本文件：向前兼容加载（后续 _save_tasks 会升级写入新版）
                    self._logger.info(
                        "任务文件 schema_version=%d（管理器 %s）低于当前 %d，"
                        "按兼容模式加载，保存时将升级。",
                        file_schema, file_mgr, TASKS_SCHEMA_VERSION)
                for item in data.get("tasks", []):
                    spec = TaskSpec.from_dict(item)
                    st = TaskState(spec=spec, status="waiting")
                    # v2.13.2 语义自愈：管理器新增的 GUI 子任务一律无限轮。
                    # GUI 子任务由用户手动停止（或删除任务终止），任何持久化的
                    # max_turns>0（旧数据/外部写入）都会被修正为 0，避免任务
                    # 悄悄跑到 N 轮后自动停止、与「无限」诉求冲突。
                    if spec.managed_by == "gui" and spec.max_turns != 0:
                        self._logger.warning(
                            "任务 %s 携带 max_turns=%d（GUI 任务应为无限），"
                            "强制修正为 0", spec.task_id, spec.max_turns)
                        spec.max_turns = 0
                    # adopted 任务重启后恢复为 running（进程可能仍在），runner 任务无法
                    # 跨重启继续（进程已消亡），恢复为 waiting 由调度器重新拉起。
                    if spec.managed_by == "adopted":
                        st.status = "running"
                        if spec.task_id.startswith("legacy"):
                            st.log_dir = self._find_legacy_log_dir(spec)
                    self._states[spec.task_id] = st
                for d in data.get("states", []):
                    st = self._states.get(d.get("task_id", ""))
                    if st is None:
                        continue
                    if d.get("log_dir"):
                        p = Path(d["log_dir"])
                        if p.is_dir():
                            # legacy adopted 任务：只接受指向 logs/<会话目录> 的 log_dir，
                            # 历史版本可能把它污染成 runner_logs/<id> 空壳（无 state.json），
                            # 那种值一律丢弃、保持 _find_legacy_log_dir 解析出的真实目录。
                            if st.spec.managed_by == "adopted" and \
                                    st.spec.task_id.startswith("legacy-"):
                                if p.parent.name == "logs" and (p / "state.json").exists():
                                    st.log_dir = p
                            else:
                                st.log_dir = p
                    if d.get("pid"):
                        st.pid = int(d["pid"])
                    # 退出状态恢复：重启后状态（finished/stopped/error）与
                    # 轮次/Token 从上次持久化值恢复，显示不归零。
                    saved_status = str(d.get("status", "") or "")
                    if saved_status:
                        st.status = saved_status
                    st.turns = int(d.get("turns", 0) or 0)
                    st.total_tokens = int(d.get("total_tokens", 0) or 0)
                    st.fail_count = int(d.get("fail_count", 0) or 0)
                    # v2.12 永久守护跨重启恢复：permanent 且无限轮的任务，
                    # 管理器重启后自动接续守护（置 manual_start，由调度器拉起）。
                    # 上次 running 的任务若真实进程仍在运行，由 reconcile_running()
                    # 扫描重新识别为 running（不重复拉起，幂等）；已消亡的则经
                    # _finalize_task/_queue_restart 接续。非 permanent / 有限轮任务
                    # 维持旧语义（stopped，需手动启动）。
                    if st.spec.permanent and st.spec.max_turns == 0 \
                            and st.spec.managed_by in ("gui", "runner", "resumable"):
                        st.manual_start = True
                        if st.status in ("running", "waiting", "stopped"):
                            st.status = "waiting"   # 由调度器重新拉起
                            st.pid = None
                            st.proc = None
                    elif st.status == "running":
                        # 结构性改写：不再自动恢复/自动续跑。上次为 running 的
                        # 非永久任务重启后先置 stopped；真实进程是否仍在运行由
                        # reconcile_running() 扫描确认（会重新纳管为 running）。
                        st.status = "stopped"
                        st.pid = None
                        st.proc = None
                self._logger.info("从 %s 载入 %d 条任务定义", tasks_file.name, len(self._states))
        except Exception as e:  # noqa: BLE001
            self._logger.warning("载入 %s 失败（忽略）: %s", TASKS_FILE.name, e)

    def _save_tasks(self) -> None:
        try:
            payload = {
                "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                # 版本控制：管理器版本 + 任务文件格式版本。
                # schema_version 变化时旧版本管理器会给出兼容提示；
                # manager_version 记录由哪个管理器版本写入（便于排查）。
                "manager_version": MANAGER_VERSION,
                "schema_version": TASKS_SCHEMA_VERSION,
                "model_template": self._model_template,  # v2.14.2 默认大模型模板
                "tasks": [st.spec.to_dict() for st in self._states.values()],
                "states": [
                    {
                        "task_id": st.spec.task_id,
                        "log_dir": str(st.log_dir) if st.log_dir else None,
                        "pid": st.pid,
                        # 退出状态持久化：重启后恢复显示退出前的轮次/Token
                        "status": st.status,
                        "turns": st.turns,
                        "total_tokens": st.total_tokens,
                        "fail_count": st.fail_count,
                    }
                    for st in self._states.values()
                ],
            }
            tasks_file = self._tasks_file
            tasks_file.parent.mkdir(parents=True, exist_ok=True)
            tasks_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        except OSError as e:
            self._logger.warning("保存 %s 失败: %s", TASKS_FILE.name, e)

    @staticmethod
    def _find_legacy_log_dir(spec: TaskSpec) -> Path | None:
        """legacy adopted 任务：按 task_id 后缀（会话目录名）找回日志目录。"""
        if spec.task_id.startswith("legacy-"):
            sess = spec.task_id[len("legacy-"):]
            p = PROJECT_DIR / "logs" / sess
            if p.is_dir():
                return p
        return None

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_concurrent(n: int) -> int:
        """规整最大任务数：-1/0/None → -1（不限制）；正数 → 至少 1。"""
        v = int(n or -1)
        return -1 if v <= 0 else v

    @property
    def unlimited_concurrent(self) -> bool:
        """是否不限制并发（最大任务数 = -1）。"""
        return self.max_concurrent <= 0

    def _concurrent_full(self) -> bool:
        """并发闸是否已满（达到最大任务数）。"""
        return (not self.unlimited_concurrent
                and self._running_count >= self.max_concurrent)

    def set_max_concurrent(self, n: int) -> None:
        """动态调整最大任务数。只影响「未启动」的排队任务，不打断运行中的任务。

        -1/0 = 不限制（无穷）；正数 = 同时最多 N 个任务。
        """
        with self._lock:
            self.max_concurrent = self._normalize_concurrent(n)
            self._wake.set()
        if self.unlimited_concurrent:
            self._logger.info("最大任务数调整为不限制（-1）")
        else:
            self._logger.info("最大任务数调整为 %d", self.max_concurrent)

    # ------------------------------------------------------------------
    # 任务增删（runner 管理）
    # ------------------------------------------------------------------
    def add_task(self, name: str, topic: str, mode: str = "brainstorm",
                 max_turns: int = 0, *, managed_by: str = "runner",
                 permanent: bool = True) -> TaskSpec:
        task_id = self._unique_task_id()
        spec = TaskSpec(task_id=task_id, name=name, topic=topic, mode=mode,
                        max_turns=max_turns, managed_by=managed_by,
                        permanent=permanent)
        with self._lock:
            self._states[task_id] = TaskState(spec=spec)
            self._wake.set()
            self._save_tasks()
        self._logger.info("新增子任务 %s: %s（managed_by=%s）", task_id, name, managed_by)
        return spec

    def _unique_task_id(self) -> str:
        """生成全局唯一的任务 id（时间戳 + 递增序号，删除后不撞号）。

        旧实现用 len(self._states)+1 作为序号，删除任务后新任务可能与
        历史已删除任务的 id 撞号（同一秒内重复创建/删除时必现）。
        新实现维护模块级单调计数器 _task_seq：每生成一个 id 自增一次，
        跨秒/跨删除都保证唯一（序号随生成次数单调递增，不因删除回退）。
        """
        with self._lock:
            type(self)._task_seq = getattr(type(self), "_task_seq", 0) + 1
            seq = type(self)._task_seq
            now = datetime.now().strftime("%Y%m%d%H%M%S")
            cand = f"{now}_{seq:02d}"
            # 防御：若同秒撞号（计数器被并发重置/极端情形），递增加一秒
            used: set[str] = set(self._states.keys())
            guard = 0
            while cand in used and guard < 10:
                seq += 1
                type(self)._task_seq = seq
                cand = f"{now}_{seq:02d}"
                guard += 1
            return cand

    def resume_task(self, session_dir: str | Path, *, max_turns: int = 0) -> TaskSpec | None:
        """把一个已落盘的会话目录注册为「断点恢复任务」。

        - task_id 固定为 legacy-<会话目录名>（与 adopt_existing 的 legacy 前缀一致），
          同一会话多次 resume 会复用同一条任务。
        - managed_by="resumable"：由本模块以 `cli.py --resume-session <目录>` 拉起，
          从 state.json 的 last_turn+1 轮继续（原会话日志继续追加，不新建目录）。
        - max_turns<=0 表示继续无限对弈（沿用 max-turns watchdog 由用户 stop 终止）。
        - auto_start=False：注册后处于 waiting，**不会**被调度器自动拉起；
          必须由用户（或调用方）显式调用 start_task() 才启动。
        """
        sdir = Path(session_dir)
        if not (sdir / "state.json").exists():
            return None
        sess_name = sdir.name
        topic = self._read_topic_from_log(sdir) or sdir.name
        task_id = f"legacy-{sess_name}"
        spec = TaskSpec(
            task_id=task_id,
            name=f"现有 v2 会话（resume {sess_name}）",
            topic=topic,
            mode=self._read_mode_from_log(sdir) or "brainstorm",
            max_turns=int(max_turns),
            managed_by="resumable",
            auto_start=False,   # 启动权收归管理器：等待用户手动启动
        )
        with self._lock:
            old = self._states.get(task_id)
            if old is not None:
                # 已在任务清单中（含 _load_tasks 恢复的断点任务）：
                # ① running → 幂等返回（已在运行/正在恢复）
                # ② 永久任务且已获恢复授权（manual_start）→ 保留其排队状态，
                #    不重建、不打断「管理器重启后自动续跑」语义
                # ③ 其他（waiting/stopped/error 且未曾授权）→ 更新定义字段
                #    （topic/mode/max_turns）但不上移状态，保持原 waiting
                if old.status == "running":
                    return old.spec
                if old.manual_start and old.spec.permanent:
                    self._wake.set()
                    self._save_tasks()
                    return old.spec
                old.spec.topic = spec.topic or old.spec.topic
                old.spec.mode = spec.mode or old.spec.mode
                old.spec.max_turns = spec.max_turns if spec.max_turns else old.spec.max_turns
                self._save_tasks()
                return old.spec
            st = TaskState(spec=spec, status="waiting", log_dir=sdir)
            self._states[task_id] = st
            self._wake.set()
            self._save_tasks()
        self._logger.info("注册断点恢复任务 %s（会话 %s），等待手动启动",
                          task_id, sess_name)
        return spec

    def start_task(self, task_id: str) -> bool:
        """显式启动一个任务（手动启动接口）。

        适用于 waiting / stopped / error 状态的任务——尤其是 resumable 断点
        恢复任务（auto_start=False，调度器不会自动拉起，必须由管理器界面
        或代码显式调用本接口排队启动）。

        实现：把任务重新置为 waiting 并打上 manual_start 标记，唤醒调度线程，
        由 _run_pending 统一拉起（受 max_concurrent 槽位约束，与自动任务一致）。
        """
        with self._lock:
            st = self._states.get(task_id)
            if st is None:
                return False
            if st.status == "running":
                # 幂等前提是进程真实存活：pid 活性 + Popen 句柄双重确认。
                # 进程已死（如外部被杀）仍显示 running 时，允许置回 waiting 由
                # 调度器续跑拉起——否则「运行中但窗口不存在」的任务永远无法重启。
                alive = st.proc is not None and st.proc.poll() is None
                if not alive and st.pid:
                    try:
                        check = self._pid_alive_batch([int(st.pid)])
                        alive = int(st.pid) in check
                    except Exception:  # noqa: BLE001
                        alive = False
                if alive:
                    return True             # 已在运行，幂等
                st.status = "waiting"
                st.manual_start = True
                st.proc = None
                self._wake.set()
                self._save_tasks()
                self._logger.info("运行中任务 %s 进程已死，置回等待重启", task_id)
                return True
            if st.status not in ("waiting", "stopped", "error"):
                return False
            if st.proc is not None and st.proc.poll() is None:
                st.status = "running"   # 进程实际存活但状态未同步，直接归位
                return True
            st.status = "waiting"
            st.manual_start = True
            st.error = None
            st.finished_at = None
            st.started_at = None
            self._wake.set()
            self._save_tasks()
            self._logger.info("手动启动任务 %s（%s）已排队", task_id, st.spec.managed_by)
            return True

    @staticmethod
    def _read_mode_from_log(log_dir: Path | None) -> str | None:
        if log_dir is None:
            return None
        try:
            st = log_dir / "state.json"
            if st.exists():
                data = json.loads(st.read_text(encoding="utf-8"))
                return str(data.get("mode") or "")
        except Exception:  # noqa: BLE001
            pass
        return None

    def stop_task(self, task_id: str, *, force: bool = False, remove: bool = False) -> bool:
        """公开停止接口。

        v2.11.1 语义变更：**子任务不允许「只停止不删除」**（用户要求）。
        - remove=False（纯停止）：返回 False 并记录警告——任务只能被删除，
          除非任务本身不是 permanent（临时任务仍可停）；
        - remove=True（删除）：先置 _deleting 防永久守护复活，再终止进程树，
          然后移除记录并**连带清理**该任务的全部数据（日志/会话/配置）。
        """
        with self._lock:
            st = self._states.get(task_id)
            if st is None:
                return False
            if not remove and st.spec.permanent:
                # 永久任务不允许单独停止（删除是唯一终止途径）
                self._logger.warning(
                    "拒绝停止永久子任务 %s（%s）：子任务仅支持删除，不支持停止",
                    task_id, st.spec.name)
                return False
            if remove:
                st._deleting = True      # 防永久守护把刚杀的任务又拉起
            ok = self._stop_task_locked(st, force=force or remove)
            if remove:
                st.status = "stopped"
                del self._states[task_id]
                self._save_tasks()
                self._cleanup_task_data(st)
                self._logger.info("已删除子任务 %s（%s），数据已清理",
                                  task_id, st.spec.name)
            else:
                self._save_tasks()
            return ok

    def remove_task(self, task_id: str, *, force: bool = False) -> bool:
        return self.stop_task(task_id, force=force, remove=True)

    def _cleanup_task_data(self, st: TaskState) -> None:
        """删除任务后连带清理该任务的全部运行数据。

        覆盖：runner_logs/<task_id>/（日志根 + stdout.log + 会话断点）、
        legacy/resumable 指向的 logs/<会话>/（断点状态——删除任务即放弃续跑，
        连同断点一并清除，避免留下孤儿断点被误恢复）。采用回收站式删除
        （改名加 .deleted 标记，稍后由下次清理统一物理删除），避免正在被
        打开的会话窗口写入导致 PermissionError；真实数据仍会物理删除。
        """
        targets = [st.log_dir] if st.log_dir else []
        # 兜底：runner 任务的日志根目录（log_dir 可能未赋值）
        if st.spec.task_id and not any(t and Path(t).name == st.spec.task_id for t in targets if t):
            targets.append(self._base_dir / "runner_logs" / st.spec.task_id)
        import shutil
        for t in targets:
            if not t:
                continue
            p = Path(t)
            if not p.exists():
                continue
            try:
                # 并发写入（子进程窗口可能仍在写）→ 改名 + 延迟物理删除
                marked = p.with_name(p.name + ".deleted-{}".format(
                    datetime.now().strftime("%Y%m%d%H%M%S")))
                p.rename(marked)
                shutil.rmtree(marked, ignore_errors=True)
                self._logger.info("已清理任务数据 %s", p)
            except Exception as e:  # noqa: BLE001
                self._logger.warning("清理任务数据 %s 失败（稍后重试）: %s", p, e)

    def _stop_task_locked(self, st: TaskState, *, force: bool = False) -> bool:
        """按角色停止：adopted / 独立拉起(proc=None 有 pid) -> pid 进程树终止；否则 Popen。"""
        if st.adopted or (st.proc is None and st.pid):
            return self._stop_adopted_locked(st, force=force)
        return self._stop_popen_locked(st, force=force)

    def _stop_popen_locked(self, st: TaskState, *, force: bool = False) -> bool:
        proc = st.proc
        if proc is not None and proc.poll() is None:
            try:
                if not force:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3)
                else:
                    proc.kill()
                    proc.wait(timeout=3)
            except Exception as e:  # noqa: BLE001
                self._logger.warning("终止任务 %s 失败: %s", st.spec.task_id, e)
        if st.status == "running":
            self._running_count = max(0, self._running_count - 1)
        st.status = "stopped"
        st.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return True

    def _stop_adopted_locked(self, st: TaskState, *, force: bool = False) -> bool:
        """纳管的外部进程：发 Windows 终止动作（默认不强制=仅发温和信号）。

        注意：pythonw 是 GUI 进程，不响应 console 信号；要真正结束必须强杀
        （taskkill /F）。这里默认走「温和优先、超时兜底强杀」，与 Popen 语义对齐。
        """
        pid = st.pid
        if pid:
            try:
                if force:
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                   capture_output=True, timeout=10)
                else:
                    # 温和：taskkill 不带 /F 会向进程发 WM_CLOSE；pythonw 若实现
                    # 了窗口消息循环可优雅退出。超时则兜底强杀该任务树。
                    r = subprocess.run(["taskkill", "/PID", str(pid), "/T"],
                                       capture_output=True, timeout=10)
                    # 若未成功（ERROR 128 未知），说明进程可能已不存在，忽略。
                    killed = r.returncode == 0
                    if not killed:
                        pass  # 交给轮询判断；进程不存在视为已停止
            except Exception as e:  # noqa: BLE001
                self._logger.warning("终止纳管任务 %s (PID %s) 失败: %s",
                                     st.spec.task_id, pid, e)
        st.status = "stopped"
        st.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return True

    # ------------------------------------------------------------------
    # 纳管现有 v2 主会话
    # ------------------------------------------------------------------
    def adopt_existing(self) -> dict | None:
        """把当前正在运行的 v2 主会话纳管为 adopted 子任务。

        定位依据（按优先级）：
        1. 进程枚举：包含 debate-arena-v2 的 python/pythonw 进程（cli.py/main.py
           --resume 或 GUI），需有真实 PID；
        2. 最近会话目录（仅在有 PID 证据时兜底补目录）。
        没有真实运行中的 v2 进程（pid=None）时返回 None——避免把「日志最近
        活跃的断点目录」误纳管为 running，让管理器显示假运行状态。
        返回被纳管任务的 public_dict；无候选时返回 None。
        """
        pid, log_dir = self._detect_running_v2()
        if log_dir is None:
            return None
        sess_name = log_dir.name
        topic = self._read_topic_from_log(log_dir) or "现有 v2 主会话（autodetect）"
        task_id = f"legacy-{sess_name}"
        spec = TaskSpec(
            task_id=task_id,
            name="现有 v2 主会话（GUI）",
            topic=topic,
            mode="brainstorm",
            max_turns=0,                 # 0 = 无限（沿用会话自身设定）
            managed_by="adopted",
        )
        st = TaskState(spec=spec, status="running", pid=pid, log_dir=log_dir,
                       started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        with self._lock:
            old = self._states.get(task_id)
            if old is not None and old.status == "running":
                return old.public_dict()   # 已纳管过，避免重复注册
            self._states[task_id] = st
            self._save_tasks()
        self._logger.info("纳管现有 v2 主会话：%s (PID=%s, %s)", sess_name, pid, log_dir)
        return st.public_dict()

    def adopt_running(self, task_id: str, pid: int, log_dir: str | Path | None) -> dict | None:
        """把「由管理器双击拉起的 v2 GUI 进程」转为 adopted 任务（接管状态显示）。

        使用场景：管理器双击任务行 -> 拉起 gui.py --resume <会话目录> 原生界面 ->
        该 GUI 进程独立于 TaskRunner 运行（不被 Popen 托管），需要转成 adopted
        才能被管理器正确展示运行状态、并由「停止」按钮终止。
        调用方已确认 PID 对应的进程真实存在（由 GUI 拉起方负责验证）。
        log_dir 可为 None：无候选会话时（v2 新建会话）也允许纳管。
        """
        sdir = Path(log_dir) if log_dir else None
        task_id_key = task_id if (task_id.startswith("legacy-") or sdir is None) \
            else f"legacy-{sdir.name}"
        sess_label = sdir.name if sdir else "新会话"
        # v2.13.4 幂等：同一会话已被纳管（legacy-<会话名> 已存在）时，
        # 只更新 pid/状态，不重复创建第二个 adopted 任务，避免管理器列表
        # 出现「两个子任务指向同一会话」的重复项。
        with self._lock:
            existing = self._states.get(task_id_key)
            if existing is not None:
                existing.pid = int(pid)
                existing.status = "running"
                existing.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self._save_tasks()
                self._logger.info(
                    "更新已纳管的 adopted 任务 %s（PID=%s）——不重复创建",
                    task_id_key, pid)
                return existing.public_dict()
        spec = TaskSpec(
            task_id=task_id_key,
            name=f"现有 v2 会话（GUI · {sess_label}）",
            topic=self._read_topic_from_log(sdir) or (sess_label if sdir else task_id),
            mode=self._read_mode_from_log(sdir) or "brainstorm",
            max_turns=0,
            managed_by="adopted",
            auto_start=True,
        )
        st = TaskState(spec=spec, status="running", pid=int(pid), log_dir=sdir,
                       started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        with self._lock:
            self._states[task_id_key] = st
            self._save_tasks()
        self._logger.info("接管双击拉起的 v2 GUI：%s (PID=%s, %s)", task_id_key, pid, sdir)
        return st.public_dict()

    def _detect_running_v2(self) -> tuple[int | None, Path | None]:
        """返回 (pid, log_dir)；pid 可能为 None（枚举受限时仅按日志目录纳管）。

        注意：进程枚举只匹配「真正的 v2 会话入口进程」（cli.py / main.py /
        gui.py --resume <会话目录>），显式排除 manager_gui.py / task_runner.py /
        watchdog.py / 内联 -c 脚本等自身进程与辅助进程，避免把管理器自己
        误纳管为 v2 主会话。
        """
        pid: int | None = None

        # 1) 进程枚举（尽力而为，失败不影响日志目录路径）
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'debate-arena-v2' } | ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }"],
                capture_output=True, text=True, timeout=15, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
            for line in out.splitlines():
                line = line.strip()
                if not line or "|" not in line:
                    continue
                p, _, cmd = line.partition("|")
                if "debate-arena-v2" not in cmd:
                    continue
                # 只认真正的 v2 会话入口；管理器/看门狗/调度器/内联脚本都不是会话进程
                # 会话入口：cli.py / main.py（无头），或 gui.py --resume <logs/会话>（GUI 断点恢复）。
                # 重要排除：gui.py --topic <子任务>（管理器拉起的独立子任务窗口，日志在
                # runner_logs/ 下）不是"主会话"，不得纳入 adopted 探测，否则会把子任务
                # 的 pid 误配上主会话的日志目录（pid 撞车，状态显示错乱）。
                if re.search(r"(^|[\s/\\])(cli\.py|main\.py)([\s'\"]|$)", cmd):
                    is_session = True
                elif (re.search(r"(^|[\s/\\])gui\.py([\s'\"]|$)", cmd)
                        and "--resume" in cmd
                        and re.search(r"logs[\\/]", cmd)):
                    is_session = True
                else:
                    is_session = False
                if not is_session:
                    continue
                if re.search(r"(manager_gui|task_runner|watchdog)\.py", cmd):
                    continue
                # 取 CommandLine 中 logs/<session> 片段，或直接匹配目录
                m = re.search(r"logs[\\/]([0-9]{4}-[0-9]{2}-[0-9]{2}_[^\"']+)", cmd)
                if m:
                    cand = PROJECT_DIR / "logs" / m.group(1)
                    if cand.is_dir() and (cand / "events.jsonl").exists():
                        return int(p), cand
                # 无 logs/ 会话片段的进程（gui.py --topic 子任务窗口、runner_logs 下的
                # 进程等）**不**作为主会话证据：若把它记入 pid 并用于下方 logs/ 兜底，
                # 会把子任务的 pid 误配上主会话目录（pid 撞车）。宁可不纳管，
                # 也不要错误配 pid。
        except Exception as e:  # noqa: BLE001
            self._logger.warning("v2 进程枚举不可用：%s", e)

        # 2) 最近活跃会话目录兜底：**仅当**上面确有进程匹配到 logs/<session>
        #    片段（此时已直接 return）才可行；走到这里说明没有进程带 logs/ 证据，
        #    一律返回 None——避免把 logs/ 活跃目录配上无关进程 pid。
        return None, None

    @staticmethod
    def _read_topic_from_log(log_dir: Path | None) -> str | None:
        """从会话 state.json / 会话摘要读取主题。"""
        if log_dir is None:
            return None
        try:
            st = log_dir / "state.json"
            if st.exists():
                data = json.loads(st.read_text(encoding="utf-8"))
                return str(data.get("topic") or data.get("config", {}).get("topic") or "")
        except Exception:  # noqa: BLE001
            pass
        try:
            ev = log_dir / "events.jsonl"
            if ev.exists():
                for line in ev.read_text(encoding="utf-8", errors="replace").splitlines()[:50]:
                    try:
                        obj = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    if obj.get("type") == "session" and obj.get("topic"):
                        return str(obj["topic"])
        except Exception:  # noqa: BLE001
            pass
        return None

    # ------------------------------------------------------------------
    # 调度主循环（后台线程）
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._sched_thread is not None and self._sched_thread.is_alive():
            return
        self._sched_thread = threading.Thread(target=self._scheduler_loop, daemon=True,
                                              name="task-runner-scheduler")
        self._sched_thread.start()
        self._logger.info(
            "任务调度线程已启动（最大任务数=%s）",
            "不限" if self.unlimited_concurrent else self.max_concurrent)

    def _run_pending(self) -> None:
        """把「用户手动请求启动」的 waiting 任务拉起（保留 start_task 兼容路径）。

        结构性改写：调度器不再自动拉起任何任务（auto_start 不再生效），
        只受理 start_task() 显式打上的 manual_start 标记。博弈系统的
        常规启动走 launch_independent()（独立拉起，不经此队列）。
        """
        with self._lock:
            candidates = [st for st in self._states.values() if st.status == "waiting"]
        for st in candidates:
            with self._lock:
                if self._concurrent_full():
                    break
                if st.status != "waiting":
                    continue
                # 结构性改写：仅手动请求的任务才拉起；auto_start 不再自动生效
                if not st.manual_start:
                    continue
                # 两阶段提交：先保留并发额度与 running 态，锁外 spawn；
                # 结果在下一段落盘/回滚，绝不静默丢失（否则内存 running_count
                # 泄漏 → 并发闸永久占满 → 所有 waiting 饿死且 tasks.json 停更）。
                self._running_count += 1
                st.status = "running"
                st.manual_start = False
                st.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if st.spec.managed_by == "resumable":
                    # 断点恢复任务：日志目录=原会话目录（已在 resume_task 赋值），
                    # 不可新建 runner 目录，避免断点续写被移到新目录。
                    assert st.log_dir is not None, "resumable 任务缺失 log_dir"
                else:
                    log_dir = self._base_dir / "runner_logs" / st.spec.task_id
                    try:
                        log_dir.mkdir(parents=True, exist_ok=True)
                    except OSError:
                        pass
                    st.log_dir = log_dir
            try:
                proc, err = self._spawn_process(st)
            except Exception as _e:  # noqa: BLE001
                proc, err = None, f"spawn 异常: {_e}"
            with self._lock:
                st.proc = proc
                if proc is None:
                    # 拉起失败：回滚并发额度并落盘 error（两阶段回滚）
                    st.status = "error"
                    st.error = err
                    st.manual_start = False
                    st.started_at = None
                    self._running_count = max(0, self._running_count - 1)
                else:
                    st.pid = proc.pid
                self._save_tasks()

    @staticmethod
    def _latest_gui_session(log_dir: Path | None) -> Path | None:
        """返回 gui 任务日志根目录下最新的「可恢复会话目录」（含 state.json）。

        gui 任务每个会话目录为 <log_dir>/<session>/，state.json 在会话目录内。
        按目录 mtime 取最新；全部无 state.json（尚未完整跑过）返回 None。
        """
        if log_dir is None or not log_dir.is_dir():
            return None
        best: Path | None = None
        best_mt = 0.0
        try:
            for d in log_dir.iterdir():
                if not d.is_dir():
                    continue
                st_file = d / "state.json"
                if not st_file.exists():
                    continue
                mt = st_file.stat().st_mtime
                if mt > best_mt:
                    best, best_mt = d, mt
        except OSError:
            return None
        return best

    def _spawn_process(self, st: TaskState) -> tuple[subprocess.Popen | None, str | None]:
        cmd = self._spawn_command(st)
        # 子任务环境：frozen 模式业务参数经 LLMA_TASK_ARGS 环境变量传递
        # （onefile bootloader 传 ≥3 命令行参数会静默失败 —— entry.py 约定）。
        env = None
        if getattr(sys, "frozen", False) and getattr(self, "_task_args_env", None):
            env = dict(os.environ)
            env["LLMA_TASK_ARGS"] = self._task_args_env
        # GUI 实例需要显示窗口：不设 CREATE_NO_WINDOW（否则 pythonw 拉起时无窗口）。
        # headless CLI 任务则屏蔽控制台窗口，避免弹出黑框。
        creationflags = 0
        # R3 进程生命周期治理：子任务必须脱离宿主 Job Object，
        # 否则宿主（Bash 后台任务/管理器自身）退出时会被 Windows Job
        # Object 递归终止——这正是「打开后自动退出/创建即消失」的根因之一。
        # CREATE_BREAKAWAY_FROM_JOB：允许子进程脱离当前进程所在 Job 对象
        #   （宿主 Job 未设 JOB_OBJECT_LIMIT_BREAKAWAY_OK 时此标志会被忽略，
        #   需依赖下面两条兜底）；
        # CREATE_NEW_PROCESS_GROUP + DETACHED_PROCESS：让子进程独立于
        #   调用方控制台/进程树，不随调用方退出而结束。
        if hasattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB"):
            creationflags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
        if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
            creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP
        if hasattr(subprocess, "DETACHED_PROCESS"):
            creationflags |= subprocess.DETACHED_PROCESS
        if st.spec.managed_by != "gui" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            creationflags |= subprocess.CREATE_NO_WINDOW
        try:
            # 子进程输出落文件（<log_dir>/stdout.log），不再用 PIPE：
            # gui 任务经 venv shim 派生真实 GUI 时，孙子进程会继承管道写端，
            # shim 退出后写端不关闭 → _finalize_task 里 list(proc.stdout) 永久
            # 阻塞，调度线程死锁，tasks.json 停更（7/23 停摆复现根因）。
            log_root = Path(st.log_dir) if st.log_dir else (self._base_dir / "runner_logs" / st.spec.task_id)
            log_root.mkdir(parents=True, exist_ok=True)
            out_f = open(log_root / "stdout.log", "a", encoding="utf-8", errors="replace")
            try:
                try:
                    proc = subprocess.Popen(
                        cmd, cwd=str(PROJECT_DIR), creationflags=creationflags,
                        env=env,
                        stdout=out_f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                        text=True, encoding="utf-8", errors="replace",
                    )
                except OSError as e:
                    # WinError 5（拒绝访问）：宿主进程处于受限 Job Object 时
                    # CREATE_BREAKAWAY_FROM_JOB 会被拒绝。降级去掉该标志重试，
                    # 保证沙箱/托管环境下仍能拉起子任务（仅失去 Job 脱离能力）。
                    if getattr(e, "winerror", None) == 5 and (
                            creationflags & getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)):
                        self._logger.warning(
                            "CREATE_BREAKAWAY_FROM_JOB 被宿主 Job 拒绝（WinError 5），"
                            "降级重试（去掉 BREAKAWAY）…")
                        _cf = creationflags & ~getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
                        proc = subprocess.Popen(
                            cmd, cwd=str(PROJECT_DIR), creationflags=_cf,
                            env=env,
                            stdout=out_f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            text=True, encoding="utf-8", errors="replace",
                        )
                    else:
                        raise
            finally:
                out_f.close()
            return proc, None
        except Exception as e:  # noqa: BLE001
            return None, f"启动失败: {e}"

    def _ensure_task_config(self, st: TaskState) -> Path:
        """为 gui 子任务生成/复用独立配置文件（R6 会话隔离）。

        逻辑：
        1. 从「默认大模型模板」（首个被拉起子任务的实际 A/B/C 配置）继承
           模型配置；模板未建立时回退全局 config.json（并顺带建立模板）；
        2. 覆盖 topic/mode 为任务值；不存在/已过期时重建。
        返回配置文件路径（父目录由 _run_pending 确保已创建）。
        """
        if st.log_dir is None:
            st.log_dir = self._base_dir / "runner_logs" / st.spec.task_id
        cfg_dir = Path(st.log_dir)
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "config.json"
        try:
            from config import load_config, save_config
            from models import DebateMode
            base = load_config()
            # v2.14.2：模板继承——若已有首个任务的模型模板，用它覆盖 A/B/C
            # 三方 base_url/model（api_key 天然随全局 secrets.dat 共享，模板
            # 不落密钥，防止把掩码 *** 覆盖回真实 key）。
            tmpl = self._model_template
            if tmpl:
                for attr in ("speaker_a", "speaker_b", "speaker_c"):
                    t = tmpl.get(attr) or {}
                    sc = getattr(base, attr)
                    if t.get("base_url"):
                        sc.base_url = t["base_url"]
                    if t.get("model"):
                        sc.model = t["model"]
            else:
                # 模板尚未建立：本任务是「首个被拉起子任务」候选，
                # 生成配置后立即捕获模板（首个任务的实际 A/B/C 配置）。
                # 注意先捕获再存参，保证首个任务也拿到它自己的配置。
                self._capture_model_template(st)
            base.topic = st.spec.topic or base.topic
            if st.spec.mode:
                try:
                    base.mode = DebateMode(st.spec.mode)
                except ValueError:
                    pass
            save_config(base, path=cfg_path, include_secrets=False)
        except Exception as e:  # noqa: BLE001
            self._logger.warning("生成子任务独立配置失败（回退全局 config.json）: %s", e)
        return cfg_path

    def _capture_model_template(self, st: TaskState) -> None:
        """从任务配置捕获「默认大模型模板」（仅首个被拉起子任务触发）。

        首个被拉起子任务（模板尚未建立时）把它实际生效的 A/B/C
        base_url/model 记为模板，供后续所有新角色/新建子任务继承，
        实现「填一次、后续全继承」。

        仅捕获**非空**模型配置；全空配置（如 exe 缺 config.json 的旧缺陷场景）
        不建立模板，避免把空配置当模板扩散。

        为什么不存 api_key：
        - 子任务独立 config 中 api_key 是脱敏掩码（***），真实密钥统一从
          全局 secrets.dat 还原（config.load_config 行为）；
        - 模板若存掩码再覆盖回目标配置，会把真实 key 覆盖成 ***（破坏性）；
        - 模板若存明文，则把密钥落进 tasks.json（泄漏）。
        因此模板只继承 base_url/model，api_key 天然随 secrets.dat 全局共享。
        """
        if self._model_template is not None:
            return  # 模板已建立
        try:
            from config import load_config
            cfg = load_config()  # 全局配置（含 secrets 还原的真实 api_key）
            # 实际生效配置以该任务的独立 config 为准（用户可能只在该任务里改
            # base_url/model；api_key 已由 load_config 从 secrets.dat 还原）。
            if st.log_dir is not None:
                p = Path(st.log_dir) / "config.json"
                if p.exists():
                    try:
                        eff = load_config(p)
                        for attr in ("speaker_a", "speaker_b", "speaker_c"):
                            sc = getattr(eff, attr)
                            g = getattr(cfg, attr)
                            if sc.base_url:
                                g.base_url = sc.base_url
                            if sc.model:
                                g.model = sc.model
                    except Exception:
                        pass
            tmpl: dict = {}
            for attr in ("speaker_a", "speaker_b", "speaker_c"):
                sc = getattr(cfg, attr)
                if not sc.base_url or not sc.model:
                    return  # 任一角色未配置 → 不建模板（避免半成品模板）
                tmpl[attr] = {
                    "base_url": sc.base_url,
                    "model": sc.model,
                }
            self._model_template = tmpl
            self._save_tasks()
            self._logger.info(
                "已建立默认大模型模板（首个任务 %s）：A=%s/%s B=%s/%s C=%s/%s",
                st.spec.task_id,
                tmpl["speaker_a"]["model"], tmpl["speaker_a"]["base_url"],
                tmpl["speaker_b"]["model"], tmpl["speaker_b"]["base_url"],
                tmpl["speaker_c"]["model"], tmpl["speaker_c"]["base_url"])
        except Exception as e:  # noqa: BLE001
            self._logger.warning("捕获模型模板失败: %s", e)

    def _child_entry_gui(self) -> list[str] | None:
        """gui 子任务的可执行入口。

        源码模式：venv pythonw + gui.py（原行为，无控制台）；
        exe 打包模式：复用 **当前 exe 自身** + `--role game` 参数——
        单 exe 同时承载管理器与博弈模块，不再依赖独立的「博弈系统.exe」。
        """
        if getattr(sys, "frozen", False):
            return [str(sys.executable), "--role", "game"]
        py_exec = PROJECT_DIR / ".venv" / "Scripts" / "pythonw.exe"
        return [str(py_exec), str(PROJECT_DIR / "gui.py")]

    def _child_entry_cli(self) -> list[str] | None:
        """headless CLI 子任务入口。

        源码模式：venv python + cli.py（无窗口）；
        exe 打包模式：单 exe 只承载 GUI（管理器+博弈模块），headless CLI
        开发者入口不打包——headless/resumable 任务在 exe 模式下明确不可用，
        管理器新建任务均为 gui 模式，不会触达此分支（兼容防护）。
        """
        if getattr(sys, "frozen", False):
            self._logger.error(
                "exe 模式不支持 headless/resumable CLI 子任务（单 exe 仅含 GUI 角色，"
                "管理器新建任务均为 GUI 模式）")
            return None
        venv_py = PROJECT_DIR / ".venv" / "Scripts" / "python.exe"
        return [str(venv_py), str(PROJECT_DIR / "cli.py")]

    def _spawn_command(self, st: TaskState) -> list[str]:
        """构造子进程启动命令（纯函数，便于单测验证）。"""
        if st.spec.managed_by == "resumable":
            # 断点恢复任务：--resume-session 直接续跑原会话目录（日志继续追加）。
            # 目录名从 task_id 的 legacy- 前缀后取出，或直接取 log_dir 名。
            sess_name = st.log_dir.name if (st.log_dir and st.log_dir.is_dir()) else None
            if sess_name is None and st.spec.task_id.startswith("legacy-"):
                sess_name = st.spec.task_id[len("legacy-"):]
            if sess_name is None:
                sess_name = st.spec.task_id
            # cli.py --resume-session 期望「logs/<会话目录>」形式的相对路径
            # （Path(args.resume_session) 直接解析，不自动拼 logs/ 前缀）。
            # 优先用 log_dir 的完整相对路径（logs/<sess>），保证 cwd=PROJECT_DIR
            # 下解析正确；runner_logs 下的会话（gui 子任务断点）传绝对路径。
            if st.log_dir is not None and st.log_dir.is_dir():
                if PROJECT_DIR in st.log_dir.parents:
                    rel = st.log_dir.relative_to(PROJECT_DIR)
                    sess_arg = str(rel)
                else:
                    sess_arg = str(st.log_dir)
            else:
                sess_arg = f"logs/{sess_name}"
            cli_entry = self._child_entry_cli()
            if cli_entry is None:
                return ["__MISSING_CLI_ENTRY__"]
            cmd = [*cli_entry, "--resume-session", sess_arg]
            if st.spec.max_turns > 0:
                cmd += ["--max-turns", str(st.spec.max_turns)]
            return cmd

        if st.spec.managed_by == "adopted" and st.spec.task_id.startswith("legacy-"):
            # legacy adopted 任务：续跑原 v2 会话（logs/<会话目录>），不新开会话。
            # 与 resumable 分支共用 --resume-session；log_dir 由 _find_legacy_log_dir
            # 解析为 logs/<sess>（存在时），缺失则回退 logs/<sess 名>。
            sess_name = st.spec.task_id[len("legacy-"):]
            if st.log_dir is not None and st.log_dir.is_dir() and st.log_dir.parent.name == "logs":
                sess_arg = str(st.log_dir.relative_to(PROJECT_DIR))
            else:
                sess_arg = f"logs/{sess_name}"
            cli_entry = self._child_entry_cli()
            if cli_entry is None:
                return ["__MISSING_CLI_ENTRY__"]
            cmd = [*cli_entry, "--resume-session", sess_arg]
            if st.spec.max_turns > 0:
                cmd += ["--max-turns", str(st.spec.max_turns)]
            return cmd

        if st.spec.managed_by == "gui":
            # 管理器新建子任务：拉起一个**独立的 v2 GUI 实例**（复用 v2 全部模块，
            # 不新建模块）。窗口标题 = 任务名；主题/模式由管理器传入；
            # 日志目录为该子任务独立 runner_logs/<task_id>/，避免并发会话相互干扰。
            # 用 pythonw.exe（无控制台）保证只出现 GUI 窗口、不弹黑框。
            # 续跑语义：log_dir 下已有会话（<log_dir>/<session>/state.json）时用
            # --resume 从上次断点继续（轮次/Token 连续）；否则 --auto-start 新会话。
            # R6 会话隔离：为每个子任务生成独立 config（从全局复制 + 覆盖 topic），
            # 传 --config <runner_logs/<id>/config.json>，互不踩全局配置。
            # exe 打包模式：入口 = 当前 exe 自身 + --role game（单 exe 多角色），
            # 业务参数经环境变量 LLMA_TASK_ARGS 传递（onefile bootloader 传 ≥3
            # 命令行参数会静默失败）；源码模式直接命令行传（无此限制）。
            entry = self._child_entry_gui()
            if entry is None:
                return ["__MISSING_GUI_ENTRY__"]
            task_args = [
                "--config", str(cfg_path := self._ensure_task_config(st)),
                "--topic", st.spec.topic,
                "--mode", st.spec.mode,
                # 窗口标题 = 任务名 + 版本号（v2.14.0 起：一眼可辨运行版本）
                "--window-title", task_window_title(st.spec.name),
            ]
            resume_sess = self._latest_gui_session(st.log_dir)
            if resume_sess is not None:
                task_args += ["--resume", str(resume_sess)]
                task_args += ["--log-root", str(st.log_dir)]
            else:
                if st.log_dir is not None:
                    task_args += ["--log-root", str(st.log_dir)]
                task_args += ["--auto-start"]
            if getattr(sys, "frozen", False):
                # 单 exe 多角色：命令行只留 --role game，业务参数走环境变量
                cmd = [*entry]  # entry 已是 [exe, --role, game]
                self._task_args_env = json.dumps(task_args, ensure_ascii=False)
            else:
                cmd = [*entry] + task_args
            return cmd

        # R6 会话隔离：所有子任务（含 headless runner 任务）都用独立配置，
        # 避免多任务并发读写全局 config.json 互相覆盖主题/参数。
        cfg_path = self._ensure_task_config(st)
        cli_entry = self._child_entry_cli()
        if cli_entry is None:
            return ["__MISSING_CLI_ENTRY__"]
        cmd = [*cli_entry,
               "--config", str(cfg_path),
               "--topic", st.spec.topic,
               "--mode", st.spec.mode]
        if st.spec.max_turns > 0:
            cmd += ["--max-turns", str(st.spec.max_turns)]
        if st.log_dir is not None:
            cmd += ["--log-root", str(st.log_dir)]
        return cmd

    # ------------------------------------------------------------------
    # 外部控制通道：由管理器代为拉起/停止博弈进程
    # ------------------------------------------------------------------
    @staticmethod
    def _write_control(action: str, task_id: str) -> bool:
        """写控制请求文件（外部进程调用）。manager 轮询消费后删除。"""
        try:
            CONTROL_FILE.parent.mkdir(parents=True, exist_ok=True)
            CONTROL_FILE.write_text(
                json.dumps({"action": action, "task_id": task_id,
                            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                           ensure_ascii=False, indent=2),
                encoding="utf-8")
            return True
        except Exception:  # noqa: BLE001
            return False

    @classmethod
    def request_launch(cls, task_id: str) -> bool:
        """外部请求：让管理器拉起一个已有任务（写入控制文件，5s 内生效）。"""
        return cls._write_control("launch", task_id)

    @classmethod
    def request_stop(cls, task_id: str) -> bool:
        """外部请求：让管理器停止一个任务。"""
        return cls._write_control("stop", task_id)

    @staticmethod
    def control_done() -> dict | None:
        """读取最近一次控制处理的结果（用于外部确认执行成功）。"""
        try:
            if CONTROL_DONE_FILE.exists():
                return json.loads(CONTROL_DONE_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
        return None

    def _handle_control(self) -> None:
        """轮询消费 control.json（只处理一份，处理完即删除，避免重复动作）。

        核心价值：spawn 发生在管理器进程（桌面侧父链）内，子任务进程可独立
        存活于写入方会话之外——解决「AI 沙箱内拉起即随会话回收」的问题。

        支持动作：
        - {"action": "launch",  "task_id": "..."}         单任务拉起
        - {"action": "launch_all", "task_ids": [...]}     批量拉起（串行，避免竞态覆盖）
        - {"action": "stop",    "task_id": "..."}         单任务停止
        - {"action": "stop_all", "task_ids": [...]}       批量停止
        """
        try:
            ctrl = CONTROL_FILE
            if not ctrl.exists():
                return
            try:
                req = json.loads(ctrl.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                self._logger.warning("控制文件解析失败: %s", e)
                try:
                    ctrl.unlink()
                except Exception:  # noqa: BLE001
                    pass
                return
            action = str(req.get("action", ""))
            if not action:
                self._logger.warning("控制文件缺少 action，忽略")
                try:
                    ctrl.unlink()
                except Exception:  # noqa: BLE001
                    pass
                return
            # 归一化为 (action, task_id) 列表：单任务 / 批量统一处理
            items: list[tuple[str, str]] = []
            if action in ("launch_all", "stop_all"):
                ids = req.get("task_ids") or []
                sub_action = "launch" if action == "launch_all" else "stop"
                for tid in ids:
                    items.append((sub_action, str(tid)))
            else:
                task_id = str(req.get("task_id", ""))
                if not task_id:
                    self._logger.warning("控制文件缺少 task_id，忽略")
                    try:
                        ctrl.unlink()
                    except Exception:  # noqa: BLE001
                        pass
                    return
                items.append((action, task_id))

            summary: list[dict] = []
            for sub_action, task_id in items:
                result = {"action": sub_action, "task_id": task_id, "ok": False,
                          "detail": "",
                          "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
                try:
                    if sub_action == "launch":
                        if self._states.get(task_id) is None:
                            result["detail"] = f"任务不存在: {task_id}"
                        elif self.launch_independent(task_id):
                            st = self._states[task_id]
                            now_snap = {"status": st.status, "pid": st.pid,
                                        "turns": st.turns}
                            result.update(ok=True, detail=f"已拉起 PID={st.pid}",
                                          snapshot=now_snap)
                        else:
                            result["detail"] = "launch_independent 返回失败"
                    elif sub_action == "stop":
                        # v2.11.1：子任务取消「只停止不删除」——stop 一律拒绝，
                        # 终止任务的唯一途径是删除（remove_task，连带清理数据）。
                        st = self._states.get(task_id)
                        if st is None:
                            result["detail"] = f"任务不存在: {task_id}"
                        else:
                            result["detail"] = ("子任务不支持停止；如需终止请删除任务"
                                                "（remove_task，连带清理数据）")
                    else:
                        result["detail"] = f"未知动作: {sub_action}"
                except Exception as e:  # noqa: BLE001
                    result["detail"] = f"执行异常: {e}"
                    self._logger.error("控制动作 %s/%s 异常: %s", sub_action, task_id, e)
                summary.append(result)
                self._logger.info("控制动作完成: %s/%s -> %s",
                                  sub_action, task_id, result["detail"])
            # 先删除请求文件，再写 done 结果（避免并发重复执行）
            try:
                ctrl.unlink()
            except Exception:  # noqa: BLE001
                pass
            try:
                CONTROL_DONE_FILE.write_text(
                    json.dumps({"action": action, "results": summary,
                                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                               ensure_ascii=False, indent=2),
                    encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            self._logger.error("处理控制文件异常: %s", e)

    def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._handle_control()
                self._run_pending()
                self._poll_running()
                self._poll_adopted()
            except Exception as e:  # noqa: BLE001
                self._logger.error("调度循环异常: %s", e)
            if self._stop.is_set():
                break
            self._wake.wait(timeout=5)
            self._wake.clear()

    def poll_once(self) -> None:
        """执行一轮状态收敛（R5）：立即清理 stale 的 running 状态。

        管理器启动/刷新时调用，避免「进程已死但 tasks.json 仍是 running」
        的显示与实际不一致；等价于调度线程的一轮 _poll_*，可并发调用。
        """
        try:
            with self._lock:
                self._poll_running()
                self._poll_adopted()
        except Exception as e:  # noqa: BLE001
            self._logger.warning("poll_once 异常: %s", e)

    def _poll_running(self) -> None:
        with self._lock:
            states = [st for st in self._states.values()
                      if st.status == "running" and not st.adopted]
        for st in states:
            # gui 任务：进程可能 re-exec 换解释器（venv pythonw → Python311 pythonw），
            # Popen 原始句柄退出不代表任务结束。以「进程树活性 + 会话 events 活跃度」
            # 双判据：pid 已知时优先看整棵进程树（含 re-exec 子进程），整树死亡即
            # 任务结束（无需等 STALE 窗口，永久守护立即重启）；pid 未知（管理器重启
            # 句柄丢失）时退化为 events 活跃度（20 分钟停滞判定，防误杀仍在写盘进程）。
            if st.spec.managed_by == "gui":
                # 进程树已亡：用会话活跃度兜底（venv shim 的 pid 可能先退，
                # 但真实 GUI 仍在写 live_stats/events）。
                tree_alive = False
                if st.pid:
                    tree_alive = self._pid_tree_alive([int(st.pid)]) != set()
                if tree_alive:
                    continue  # 进程树（含 re-exec 子进程）仍在运行
                sess_alive = False
                sess = self._latest_gui_session(st.log_dir)
                if sess is not None:
                    for fn in ("live_stats.json", "events.jsonl", "state.json"):
                        p = sess / fn
                        try:
                            if p.exists() and time.time() - p.stat().st_mtime <= STALE_AFTER_SECONDS:
                                sess_alive = True
                                break
                        except OSError:
                            pass
                if sess_alive:
                    continue  # 会话仍在写入，任务进行中
                # 进程树已亡 + 会话停滞 → 任务结束。永久守护任务自动重启续跑
                # （gui 窗口崩溃/被关后由管理器重新拉起，保持「永不停止」语义）。
                st.status = "stopped"
                st.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                st.proc = None
                st.pid = None
                self._running_count = max(0, self._running_count - 1)
                if st.spec.permanent and st.spec.max_turns == 0 \
                        and not getattr(st, "_deleting", False):
                    self._queue_restart(st, reason="进程已退出（会话停滞）")
                    continue
                self._logger.info("任务 %s 进程已退出，置 stopped（独立运行不自动重启）",
                                  st.spec.task_id)
                self._save_tasks()
                continue
            proc = st.proc
            if proc is None:
                # R5 状态收敛：Popen 句柄丢失（如管理器重启）但 pid 已知时，
                # 用 PID 活性判定——进程已死则收敛为 stopped，避免 stale running。
                if st.pid:
                    alive = self._pid_alive_batch([st.pid])
                    if st.pid not in alive:
                        st.status = "stopped"
                        st.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        st.proc = None
                        self._running_count = max(0, self._running_count - 1)
                        self._save_tasks()
                continue
            rc = proc.poll()
            if rc is not None:
                self._finalize_task(st, rc)

    def launch_independent(self, task_id: str) -> bool:
        """登记后独立拉起一个博弈进程（脱离 Popen 托管，受并发闸约束）。

        与 start_task（排队、Popen 托管）的区别：
        - 拉起成功后立即脱离托管：st.proc = None，只保留 pid 供监控；
        - 受 _running_count 并发闸约束（v2.11.1 对齐）：超过 max_concurrent
          时返回 False 并置 waiting 排队——避免「最大并发」形同虚设；
        - 博弈进程独立运行：管理器退出不影响它。
        返回 True=拉起成功；False=失败/并发闸满（st.status 置 error 或 waiting）。
        """
        with self._lock:
            st = self._states.get(task_id)
            if st is None:
                return False
            if st.status == "running" and st.pid and self._pid_alive_batch([int(st.pid)]):
                return True  # 已在运行，幂等
            if self._concurrent_full():
                # 并发闸已满：排队等待（不占槽），由 _run_pending 后续拉起
                st.status = "waiting"
                st.manual_start = True
                st.error = None
                self._save_tasks()
                self._logger.info(
                    "任务 %s 最大任务数已满（%d/%s），排队等待拉起",
                    task_id, self._running_count,
                    "不限" if self.unlimited_concurrent else self.max_concurrent)
                return False
            st.status = "running"
            st.manual_start = False
            st.error = None
            st.finished_at = None
            st.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            # 目录语义：resumable 与 legacy adopted 任务复用「原会话日志目录」，
            # 绝不覆盖成 runner_logs/<task_id> 空壳（会丢 state.json 断点）。
            if st.spec.managed_by == "adopted" and st.spec.task_id.startswith("legacy-"):
                # legacy adopted：强制复位为 logs/<会话目录>（task_id 后缀即会话名），
                # 即使 tasks.json 里 log_dir 被历史版本污染成空壳也纠正回来。
                _real = self._find_legacy_log_dir(st.spec)
                if _real is not None and _real.is_dir():
                    st.log_dir = _real
            elif st.spec.managed_by != "resumable":
                st.log_dir = self._base_dir / "runner_logs" / st.spec.task_id
                try:
                    st.log_dir.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
            st.proc = None
            self._running_count += 1
        try:
            proc, err = self._spawn_process(st)
        except Exception as e:  # noqa: BLE001
            proc, err = None, f"spawn 异常: {e}"
        with self._lock:
            if proc is None:
                st.status = "error"
                st.error = err
                st.started_at = None
                self._running_count = max(0, self._running_count - 1)
                self._logger.warning("独立拉起任务 %s 失败: %s", task_id, err)
            else:
                st.pid = proc.pid
                st.proc = None   # 立即脱离托管：不保存 Popen，改按 pid 树+会话活性监控
                self._logger.info("独立拉起任务 %s（PID=%s）", task_id, proc.pid)
            self._save_tasks()
        return proc is not None

    def reconcile_running(self) -> int:
        """管理器启动时对齐真实状态：pid 已记录且进程树仍活 -> running，否则 stopped。

        结构性改写：管理器不自动拉起/续跑任何任务，只把「仍在独立运行的博弈
        进程」重新识别为 running（pid 树探测），其余归 stopped。
        返回识别为 running 的任务数。
        """
        n = 0
        with self._lock:
            for st in self._states.values():
                if st.spec.managed_by not in ("gui", "resumable", "adopted"):
                    continue
                alive = False
                if st.pid:
                    try:
                        alive = int(st.pid) in self._pid_tree_alive([int(st.pid)])
                    except Exception:  # noqa: BLE001
                        alive = False
                if alive:
                    st.status = "running"
                    n += 1
                else:
                    st.pid = None
                    st.proc = None
                    if st.status == "running":
                        st.status = "stopped"
            self._save_tasks()
        return n

    def _poll_adopted(self) -> None:
        """adopted 任务：进程与日志活跃度探测（仅管真正的 adopted；resumable 由 Popen 管）。"""
        with self._lock:
            adopted = [st for st in self._states.values()
                       if st.spec.managed_by == "adopted"]
        if not adopted:
            return
        alive = self._pid_alive_batch([st.pid for st in adopted if st.pid])
        for st in adopted:
            if st.pid and st.pid in alive:
                continue
            # 无 PID 证据：用 events.jsonl 活跃度判断
            ts = st.last_write_ts
            if st.pid is None and ts is not None and time.time() - ts <= STALE_AFTER_SECONDS:
                continue
            if st.status == "running":
                st.status = "stopped"
                st.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self._logger.info("纳管会话 %s 已不在运行（PID %s）", st.spec.task_id, st.pid)
                self._save_tasks()

    def _pid_alive_batch(self, pids: list[int]) -> set[int]:
        """批量探测 pid 是否存活（psutil 实现，免 PowerShell 全表枚举）。"""
        if not pids:
            return set()
        alive: set[int] = set()
        try:
            import psutil  # type: ignore
            for p in pids:
                try:
                    if psutil.pid_exists(int(p)) and psutil.Process(int(p)).status() != psutil.STATUS_ZOMBIE:
                        alive.add(int(p))
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
                except Exception:  # noqa: BLE001
                    continue
            return alive
        except Exception as e:  # noqa: BLE001
            self._logger.debug("psutil 不可用，回退 powershell 探测: %s", e)
        # 回退：PowerShell 探测（psutil 缺失环境）
        try:
            expr = " -or ".join([f"$_.ProcessId -eq {p}" for p in pids])
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"Get-CimInstance Win32_Process | Where-Object {{ {expr} }} | ForEach-Object {{ $_.ProcessId }}"],
                capture_output=True, text=True, timeout=15, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
            return {int(x) for x in out.split() if x.isdigit()}
        except Exception as e:  # noqa: BLE001
            self._logger.debug("PID 探测不可用: %s", e)
            return set(pids)   # 无法探测时假设存活，避免误判

    def _pid_tree_alive(self, pids: list[int]) -> set[int]:
        """探测 pid 及其全部子孙进程的存活（用于 gui 任务进程树判定）。

        gui 子任务存在 venv shim（pythonw → 系统 pythonw）链式拉起，
        单个 pid（shim）可能已退出但子进程（真实 GUI）仍在跑；反过来
        shim 存活但子进程已死也算任务结束。以「进程树任一代存活」为准，
        覆盖 re-exec / shim / 双击拉起的全场景。psutil 实现（O(进程数)），
        不再每轮全表枚举 PowerShell。
        """
        if not pids:
            return set()
        try:
            import psutil  # type: ignore
            out: set[int] = set()
            alive_set: set[int] = set()
            for p in pids:
                try:
                    proc = psutil.Process(int(p))
                except psutil.NoSuchProcess:
                    continue
                # 根进程自身存活
                alive_set.add(int(p))
                # 全部递归子孙
                for child in proc.children(recursive=True):
                    alive_set.add(child.pid)
            # 返回「仍存活的根/子孙集合」（整体非空 = 树仍有进程在跑）
            for pid in alive_set:
                try:
                    pr = psutil.Process(pid)
                    if pr.status() != psutil.STATUS_ZOMBIE:
                        out.add(pid)
                except psutil.NoSuchProcess:
                    continue
            return out
        except Exception as e:  # noqa: BLE001
            self._logger.debug("psutil 树探测不可用，回退 powershell: %s", e)
        # 回退：PowerShell 递归进程树
        try:
            expr = " -or ".join([f"$_.ProcessId -eq {p}" for p in pids])
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"$all = Get-CimInstance Win32_Process; "
                 f"$start = @($all | Where-Object {{ {expr} }} | ForEach-Object {{ $_.ProcessId }}); "
                 f"$current = $start; "
                 f"while ($true) {{ "
                 f"  $children = @($all | Where-Object {{ $current -contains $_.ParentProcessId }} | ForEach-Object {{ $_.ProcessId }}); "
                 f"  if ($children.Count -eq 0) {{ break }}; "
                 f"  $start = @($start) + @($children); $current = @($children); "
                 f"}}; "
                 f"$start | Sort-Object -Unique"],
                capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
            return {int(x) for x in out.split() if x.isdigit()}
        except Exception as e:  # noqa: BLE001
            self._logger.debug("进程树探测不可用: %s", e)
            # 兜底：只探原始 pid 是否存在（进程树能力缺失时保守为「根进程存活」）
            return self._pid_alive_batch(pids)

    def _finalize_task(self, st: TaskState, rc: int) -> None:
        tail = ""
        try:
            log_root = Path(st.log_dir) if st.log_dir else (self._base_dir / "runner_logs" / st.spec.task_id)
            p = log_root / "stdout.log"
            if p.exists():
                tail = p.read_text(encoding="utf-8", errors="replace")[-1500:]
        except Exception:  # noqa: BLE001
            pass
        self._refresh_stats(st, tail)
        with self._lock:
            final_status = "finished" if rc == 0 else ("error" if st.status != "stopped" else "stopped")
            st.status = final_status
            if final_status == "error" and not st.error:
                st.error = f"退出码 {rc}"
            st.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            st.proc = None
            st.pid = None
            self._running_count = max(0, self._running_count - 1)
            # 永久守护（v2.11.1 恢复）：permanent 且「无限轮」任务进程退出后
            # 自动重启续跑。熔断保护：窗口内连续快速崩溃超过阈值即停手。
            # 有限轮次任务（max_turns>0）跑完即 finished，不自动重启（避免
            # 用满 max_turns 后无限重跑烧 Token）。
            if st.spec.permanent and st.spec.max_turns == 0 \
                    and not getattr(st, "_deleting", False) \
                    and st.spec.managed_by in ("gui", "runner", "resumable"):
                self._queue_restart(st, reason=f"退出 rc={rc}")
                return
            self._save_tasks()
        self._logger.info("任务 %s 结束 rc=%s status=%s", st.spec.task_id, rc, st.status)

    def _queue_restart(self, st: TaskState, *, reason: str) -> None:
        """把已退出的永久任务排队重启（带熔断保护）。

        可在持锁（RLock 可重入）或未持锁时调用。判定逻辑：
        - 记录每次退出的时间戳到 restart_count（连续退出计数）；
        - 若与上次退出间隔 < RESTART_WINDOW_SEC：计数 +1，超过阈值熔断为 error；
        - 若间隔 ≥ 窗口：重置计数为 1（长期稳定运行后的偶发退出不累计）。
        """
        with self._lock:
            now = time.time()
            last = getattr(st, "_restart_window_start", 0.0) or 0.0
            if last == 0.0 or (now - last) > RESTART_WINDOW_SEC:
                # 首次 / 距上次退出已超过窗口：重新开窗
                st._restart_window_start = now
                st.restart_count = 1
            else:
                st._restart_window_start = last
                st.restart_count = getattr(st, "restart_count", 0) + 1
            if st.restart_count > RESTART_MAX_WITHIN_WINDOW:
                st.status = "error"
                st.error = f"连续崩溃 {st.restart_count} 次（{RESTART_WINDOW_SEC}s 内），已熔断暂停重启"
                self._save_tasks()
                self._logger.warning(
                    "任务 %s %s 后 %ds 内连续退出 %d 次，熔断为 error（需手动启动）",
                    st.spec.task_id, reason, RESTART_WINDOW_SEC, st.restart_count)
                return
            # 正常重启：置 waiting + manual_start，调度器会拉起
            st.status = "waiting"
            st.manual_start = True
            st.error = None
            self._save_tasks()
            self._wake.set()
            self._logger.info(
                "任务 %s %s → 永久守护自动重启（第 %d 次）",
                st.spec.task_id, reason, st.restart_count)

    def _refresh_stats(self, st: TaskState, tail: str) -> None:
        self._refresh_stats_from_state_file(st)
        if st.total_tokens == 0 and "总 token" in tail:
            for line in tail.splitlines():
                if "总 token" in line:
                    try:
                        st.total_tokens = int(line.split("总 token:")[-1].replace(",", "").strip())
                    except Exception:  # noqa: BLE001
                        pass

    def _refresh_stats_from_state_file(self, st: TaskState) -> None:
        """刷新任务的轮次 / Token（「以子任务为准」）。

        数据通道优先级：
        1. live_stats.json —— v2 子任务窗口每 2s 实时镜像的「窗口卡片当前值」
           （stats.snapshot()），与子任务窗口显示 100% 一致，首选权威源；
        2. state.json 断点快照 —— 窗口关闭/未写 live_stats 时读取最近落盘的
           last_turn / stats.total_tokens（每轮结束才写，会滞后当前轮）；
        3. events.jsonl 增量聚合 —— 上述均不可用/不完整时，对 llm_call(usage)
           累加 total_tokens 作保底（与窗口 stats 同口径）。
        """
        sd = st.log_dir
        if sd is None:
            return
        try:
            # gui 任务：log_dir 是日志根目录（runner_logs/<task_id>/），
            # 会话实际在最新子目录 <log_dir>/<session>/；adopted/runner 直接指向会话目录。
            if st.spec.managed_by == "gui":
                sess = self._latest_gui_session(sd)
                live = sess / "live_stats.json" if sess else None
                st_file = sess / "state.json" if sess else None
                ev_file = sess / "events.jsonl" if sess else None
            else:
                live, st_file, ev_file = (sd / "live_stats.json",
                                          sd / "state.json", sd / "events.jsonl")
            # 1) 权威源：子任务窗口实时镜像（与窗口卡片同值）
            if live is not None and live.exists():
                data = json.loads(live.read_text(encoding="utf-8"))
                if data.get("valid") and data.get("total_tokens", 0):
                    st.turns = int(data.get("turns_completed", st.turns) or st.turns)
                    st.total_tokens = int(data.get("total_tokens", 0))
                    # 失败次数：A/B/C 三方调用失败数之和（与窗口统计同口径）
                    st.fail_count = (
                        int(data.get("a_failures", 0) or 0)
                        + int(data.get("b_failures", 0) or 0)
                        + int(data.get("c_failures", 0) or 0)
                    )
                    return  # 已取到窗口权威值，与子任务完全一致
            # 1b) live_stats 存在但 valid/total_tokens 不满足时也尽量读失败数
            if live is not None and live.exists():
                try:
                    data = json.loads(live.read_text(encoding="utf-8"))
                    st.fail_count = (
                        int(data.get("a_failures", 0) or 0)
                        + int(data.get("b_failures", 0) or 0)
                        + int(data.get("c_failures", 0) or 0)
                    )
                except Exception:  # noqa: BLE001
                    pass
            # 2) 断点兜底：state.json（每轮结束落盘，窗口关闭后仍有最后值）
            if st_file is not None and st_file.exists():
                data = json.loads(st_file.read_text(encoding="utf-8"))
                if st.turns == 0:
                    st.turns = int(data.get("last_turn", 0) or 0)
                stats = data.get("stats") or {}
                if st.total_tokens == 0:
                    st.total_tokens = int(stats.get("total_tokens", 0) or 0)
                # adopted 任务顺带把主题补上（如 autodetect 阶段没读到）
                if (not st.spec.topic) and data.get("topic"):
                    st.spec.topic = str(data["topic"])
            # 3) 保底：events 增量聚合（实时性最好，作为最终兜底；
            #    仅当上面都没取到有效值时执行，避免覆盖窗口/断点权威值）
            if ev_file is not None and ev_file.exists() and st.total_tokens == 0:
                self._aggregate_events_incremental(st, ev_file)
        except Exception:  # noqa: BLE001
            pass

    def _aggregate_events_incremental(self, st: TaskState, ev_file: Path) -> None:
        """增量读取 events.jsonl，累加 llm_call 的 usage.total_tokens。

        primary key = seq（单调递增事件号）：只处理 seq > 上限 的新事件；
        文件被轮转/重建（seq 回退）时自动重置重扫。tail 读新增字节，
        聚合后的总 token 与 v2 窗口内存 stats 同口径（实时且精确）。
        """
        try:
            fsize = ev_file.stat().st_size
            # 会话标识 = events 文件路径：同一文件持续追加时不重建缓存（增量 tail）；
            # 会话切换（gui 续跑换目录 / 文件轮转）路径变化 → 重置缓存后全量重扫，
            # 并把 total_tokens/turns 清零（新会话从 0 开始累计）。
            sig = str(ev_file)
            if st._ev_sig != sig:
                st._ev_sig = sig
                st._ev_tail_off = 0
                st._ev_turn_floor = 0
                st.total_tokens = 0
                # turns 由上层数据源（live_stats/state.json）决定，聚合不改它；
                # 仅当没有任何上层数据时首次聚合才初始化为 0（已是默认值）。
            base = st._ev_tail_off
            if base < 0 or base > fsize:
                base = 0
            with open(ev_file, "rb") as f:
                if base == 0:
                    f.seek(0, os.SEEK_SET)
                else:
                    f.seek(base, os.SEEK_SET)
                new_bytes = f.read()
            if not new_bytes:
                return
            st._ev_tail_off = base + len(new_bytes)
            # 从末尾定位最后一条完整行（文件可能正被并发写入，末尾可能是半行）
            text = new_bytes.decode("utf-8", errors="replace")
            if text and not text.endswith("\n"):
                # 保留半行：回退到换行符边界，下次读取时重读
                cut = text.rfind("\n")
                if cut < 0:
                    # 只有半行数据：全部回退（等价于没读到新内容）
                    st._ev_tail_off = base
                    return
                text = text[: cut + 1]
                st._ev_tail_off = base + len(text.encode("utf-8"))
            floor = st._ev_turn_floor
            ev_max = 0
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    e = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                try:
                    seq = int(e.get("seq", 0) or 0)
                except (TypeError, ValueError):
                    seq = 0
                if seq <= floor:
                    continue
                ev_max = max(ev_max, seq)
                if e.get("type") == "llm_call" and e.get("status") == "ok":
                    usage = e.get("usage") or {}
                    try:
                        tok = int(usage.get("total_tokens", 0) or 0)
                    except (TypeError, ValueError):
                        tok = 0
                    if tok > 0:
                        st.total_tokens += tok
            if ev_max > st._ev_turn_floor:
                st._ev_turn_floor = ev_max
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------
    def snapshot(self) -> list[dict]:
        # 先对带日志目录的任务刷新一次断点状态（resumable-waiting 显示断点轮次，
        # running 显示实时推进）
        for st in self._states.values():
            if st.log_dir is not None:
                self._refresh_stats_from_state_file(st)
        with self._lock:
            return [st.public_dict() for st in self._states.values()]

    def get_task(self, task_id: str) -> dict | None:
        for d in self.snapshot():
            if d["task_id"] == task_id:
                return d
        return None

    # ------------------------------------------------------------------
    # 关闭
    # ------------------------------------------------------------------
    def shutdown(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._sched_thread is not None and self._sched_thread.is_alive():
            self._sched_thread.join(timeout=3)
        # 结构性改写：管理器退出不终止博弈进程（独立运行）。
        # 进程继续运行，下次启动管理器由 reconcile_running() 重新对齐状态。
        self._save_tasks()


def main() -> int:  # 命令行自检用
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")
    runner = TaskRunner(max_concurrent=-1)
    # 先纳管现有 v2（存在则显示），再跑自检任务
    adopted = runner.adopt_existing()
    if adopted:
        print(f"[纳管] 现有 v2 主会话 -> {adopted['task_id']} (PID={adopted['pid']})")
    runner.add_task("自检1", "测试任务A：如何定义智能？", mode="brainstorm", max_turns=2)
    runner.add_task("自检2", "测试任务B：AI 安全边界", mode="brainstorm", max_turns=2)
    deadline = time.time() + 60
    while time.time() < deadline:
        time.sleep(2)
        snap = runner.snapshot()
        print(f"\n--- 当前 {datetime.now().strftime('%H:%M:%S')} ---")
        for s in snap:
            print(f"  {s['task_id']}: {s['status']} turns={s['turns']} "
                  f"tokens={s['total_tokens']} pid={s['pid']}")
        if all(s["status"] in ("finished", "error") for s in snap if not s["task_id"].startswith("legacy")):
            break
    runner.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
