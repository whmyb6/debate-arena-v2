# debate-arena-v2 结构性改写方案

**版本**：v2.7.6 → v2.8.0（草案）  
**日期**：2026-12-03  
**状态**：待评审

---

## 1. 背景与问题

当前 v2 项目管理器（`manager_gui.py` + `task_runner.py`）承担了过重的职责：
把博弈系统（`gui.py` / `cli.py`）当作**被托管的子进程**，由调度器统一
`spawn / 监控 / 自动重启`。这带来了三层问题：

| # | 问题 | 表现 |
|---|---|---|
| P1 | **过度托管** | 博弈窗口由调度器拉起，管理者退出会连带杀进程；进程异常退出会被永久守护自动重启，形成「拉起→1 次 A 调用→退出→重启」死循环 |
| P2 | **依赖复杂** | 需要看门狗（goto_watchdog.py）+ 心跳（heartbeat_at）+ 进程树探测（PowerShell/psutil 双实现）来维持控制平面自身存活，复杂度失控 |
| P3 | **职责混乱** | 调度器同时管「创建任务」和「运行博弈」，博弈不能独立于管理器存在 |

**用户诉求**：博弈系统**独立运行、自决生死**；管理器降为**纯控制平面**，
只做三件事：**新建**（登记 + 拉起）、**删除**（终止 + 清理）、**监控**
（轮次 / Token / PID / 活跃度）。

---

## 2. 目标架构

```
┌──────────────────────────────────────────────────────┐
│            Manager（管理器 · 纯控制平面）              │
│    职能：① 新建博弈任务（登记 + 独立拉起）              │
│          ② 删除博弈任务（杀进程树 + 清理记录）          │
│          ③ 指标监控（轮次/Token/PID/最近活跃/状态）     │
│    不负责：自动拉起、永久守护、心跳、看门狗             │
└──────────────┬───────────────────────────────────────┘
               │ Popen 拉起后立即脱离托管（只留 pid）
               │ 轮询只读采样 live_stats/events/state
┌──────────────▼───────────────────────────────────────┐
│        博弈系统（gui.py / cli.py · 独立进程）          │
│    自决生死：启动后独立运行，直到自己停止/被用户删除     │
│    ✓ 不随管理器退出而终止                              │
│    ✓ 崩溃/正常结束 → 管理器仅显示 stopped，不重启      │
│    ✓ 主会话 GUI / headless cli / 子任务 GUI 一视同仁   │
└──────────────────────────────────────────────────────┘
```

**关键语义变化**：

| 项 | 旧 | 新 |
|---|---|---|
| 子进程生命周期 | 调度器托管 Popen，退出自动重启 | **Popen 拉起后立即脱离**，只记 pid；退出显示 stopped，**无自动重启** |
| 管理器重启 | 自动续跑 + 心跳自愈 | **只对齐状态**（reconcile_running），不拉起任何任务 |
| 管理器退出 | 强杀全部子任务 | **博弈独立继续运行**（进程树不随管理器终止） |
| 看门狗 | 外部 goto_watchdog.py 常驻重启 manager | **删除** |
| 心跳 | heartbeat_at 每 10s 落盘 | **删除**（控制平面不再需要自愈） |
| 并发闸 | max_concurrent 队列限制 | **移除**（每个任务独立拉起，互不排队） |

---

## 3. 文件改动清单

### 3.1 `task_runner.py`（核心）

| # | 改动 | 位置 | 说明 |
|---|---|---|---|
| T1 | `_load_tasks` 去掉恢复续跑 | L231-253 | 重启后上次 running 一律先置 stopped，再由 `reconcile_running()` 按 pid 树认回 running |
| T2 | `_finalize_task` 去掉永久守护 | L1142-1178 | 进程退出 → 置 stopped/error，不置 waiting、不唤醒重启 |
| T3 | `_poll_running` gui 分支不自动续跑 | L943-970 | 进程树已亡 + 会话停滞 → 置 stopped，不丢回 waiting |
| T4 | `_run_pending` 去掉 auto_start 拉起 | L690 | 只有 `manual_start=True`（用户显式操作）才拉起；调度器不再自动启动任何任务 |
| T5 | `_stop_task_locked` 支持 pid 树强杀 | L461-465 | `proc=None 但 pid` 的任务（独立拉起）也走进程树终止 |
| T6 | **新增 `launch_independent()`** | 调度区前 | 登记后 Popen 拉起博弈进程，**成功后立即 `st.proc=None` 脱离托管**（留 pid）；不占并发闸 |
| T7 | **新增 `reconcile_running()`** | adop 区前 | 管理器启动时对齐真实状态：pid 树活 → running，否则 stopped |
| T8 | `shutdown()` 不杀博弈进程 | L1334+ | 管理器退出时遍历停止改为**仅保存状态**，不动子进程 |
| T9 | 删除 `_beat()` 心跳 | L904-918 | 不再写 heartbeat_at；`_scheduler_loop` 精简为纯轮询监控 |

### 3.2 `manager_gui.py`（界面）

| # | 改动 | 位置 | 说明 |
|---|---|---|---|
| M1 | 新建任务 = 登记 + 独立拉起 | `_on_add` L556 | `add_task()` 后立即 `launch_independent()`，打开独立窗口 |
| M2 | 启动按钮 = 独立拉起 | `_on_start` L571 | `start_task()` → `launch_independent()` |
| M3 | 停止按钮 = 强杀进程树 | `_on_stop` L593 | `force=False` → `force=True` |
| M4 | 删除按钮 = 强杀+清理 | `_on_delete` L607 | `force=False` → `force=True` |
| M5 | 表格增加「最近活跃」列 | L367-377 | 9 列；显示 `live_stats/events/state` 最新 mtime 距今（`12s 前 ●`） |
| M6 | 启动时对齐真实进程 | `run_manager` L689 | 加 `reconcile_running()` 再 `adopt_existing()` |
| M7 | 标题/提示文案更新 | 多处 | 「子任务管理」→「博弈系统管理」；按钮文案与提示同步 |

### 3.3 删除文件

- **`goto_watchdog.py`**（看门狗）——整个删除
- `runner_logs/` 下的 `goto_watchdog.log` 清理

### 3.4 配置

- `tasks.json`：`heartbeat_at` 字段废弃（保留读取兼容，不再写入）
- `TaskSpec`：`permanent` 字段保留但**不再被使用**（兼容旧数据，语义变更为「是否保留记录」，默认 True 不变）

---

## 4. 接口设计（新增方法签名）

```python
# task_runner.py
def launch_independent(self, task_id: str) -> bool:
    """登记后独立拉起博弈进程（不托管生命周期、不受并发队列约束）。
    成功：st.status=running, st.pid=proc.pid, st.proc=None（脱离托管）。
    失败：st.status=error, st.error=原因。
    """

def reconcile_running(self) -> int:
    """管理器启动时对齐真实状态：
    pid 已记录且进程树仍活 -> running；否则 -> stopped（pid 清空）。
    返回识别为 running 的任务数（供界面提示）。
    """
```

---

## 5. 实施步骤

1. **改造 `task_runner.py`**（T1-T9）
2. **改造 `manager_gui.py`**（M1-M7）
3. **删除 `goto_watchdog.py`**，停掉运行中的看门狗进程
4. **清理 tasks.json**：`max_turns=0`、`permanent=True` 保留；重建为最小结构
5. **编译 + 测试回归**（test_task_runner_plus / test_e2e_loop，22 项基线）
6. **端到端验证**：
   - 管理器新建博弈任务 → 独立窗口弹出
   - 关闭管理器 → **博弈窗口不消失**，继续运行
   - 重新打开管理器 → 任务自动记为 running（reconcile）
   - 手动停止/删除 → 进程树被杀，状态 stopped
   - 人为杀进程 → 管理器显示 stopped，**不自动重启**
7. **bump 版本** v2.8.0 / manager 1.1.0，git 提交推送

---

## 6. 风险与取舍

| 风险 | 说明 | 缓解 |
|---|---|---|
| R1 `venv shim` pid 失效 | `pythonw.exe`（venv）启动后立即派生系统 Python，shim 可能退出 → `reconcile_running` 认不回 | 走 `_pid_tree_alive` 树探测；shim 死但真实 GUI 活仍可认回；最差显示 stopped，用户点启动即可 |
| R2 管理器退出后进程变孤儿 | 博弈进程失去父进程会话 | 已是设计目标（独立运行）；进程不挂任何 Job Object，可独立存活 |
| R3 删除时误杀 | `remove_task(force=True)` 杀 pid 树可能波及无关进程 | 树探测严格限制在 debate-arena-v2 相关进程；删除前二次确认弹窗保留 |
| R4 旧任务 stopped 后需手动 | 存量任务（主会话/具身智能）改版后显示 stopped | 数据完好（218/39 轮断点），点启动按钮按 resume 续跑 |

---

## 7. 验收标准

- [ ] 管理器可**新建**博弈任务并独立拉起窗口（不排队）
- [ ] **关闭管理器**后博弈窗口继续运行、继续产出对话
- [ ] 重新打开管理器，运行中的博弈**自动显示 running**（指标准确）
- [ ] **停止/删除**能真正终止博弈进程树
- [ ] 博弈**异常退出/崩溃**后管理器仅显示 stopped，**不自动重启**
- [ ] 无 `goto_watchdog.py`、无 `heartbeat_at` 心跳写入
- [ ] 22 项测试全过，无回归

---

*等待评审。确认后按第 5 节实施。*
