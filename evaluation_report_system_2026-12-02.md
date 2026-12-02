# Tri-LLM Arena v2 系统全方位评估报告

> 评估时间：2026-12-02 19:15　|　评估对象：`D:/MobileWork/debate-arena-v2`（v2.7.0 / manager 1.0.0）
> 评估方法：静态代码阅读 + 运行时数据取证 + 进程/日志交叉验证 + git 历史审计

---

## 0. 评估总览（TL;DR）

| 维度 | 评分 | 一句话结论 |
|---|---|---|
| 架构设计 | ★★★★★ | 分层清晰、模块单一职责、状态机完备，成熟度明显高于一般个人项目 |
| 功能完备度 | ★★★★☆ | A/B/C 三方博弈 + 头脑风暴 + 长期记忆 + 断点恢复 + 多任务管理已闭环 |
| 稳定性 | ★★☆☆☆ | **主会话 6 次 resume 全部立即退出（18:09→19:02），当前最紧急问题** |
| 性能与规模 | ★★☆☆☆ | 单会话 events 125MB / prompts 122MB 线性膨胀，resume 重复全量扫描 |
| 安全 | ★★★★★ | DPAPI 密钥保护、无明文密钥、日志脱敏、.gitignore 完整，无可挑剔 |
| 工程质量 | ★★★★☆ | 8992 行 17 模块、21 个测试、git 历史完整；但 manager 1600+ 行未提交 |
| 可维护性 | ★★★★☆ | 注释详尽、模块边界清晰、命名规范；版本管理散落 version.py/CHANGELOG 两处 |

**核心结论**：系统设计优秀，但正被**两个工程问题**拖累——①会话文件无限膨胀导致断点恢复脆弱（可能是 6 次 resume 失败的诱因之一）；②进程生命周期管理（Job Object 回收 / 多实例并发）缺乏硬约束，导致子任务拉起后神秘消失。两者修复优先级均为 P0。

---

## 1. 系统概况

### 1.1 代码规模

| 模块 | 行数 | 职责 |
|---|---|---|
| gui.py | 1,555 | PySide6 主界面（流式渲染/设置/断点恢复） |
| orchestrator.py | 1,282 | 核心编排器（A/B/C 博弈循环、状态机、异步 C 评估/摘要） |
| task_runner.py | 1,060 | 多任务调度器（五态机、并发闸、增量统计聚合） |
| llm_client.py | 739 | LLM 客户端（urllib、指数退避重试、流式、降级） |
| manager_gui.py | 626 | 多任务管理窗口 |
| memory.py | 572 | 长期记忆（论点/共识/冲突/检查点） |
| context.py | 517 | 对话上下文（窗口/预算/摘要/锚点） |
| judicator.py | 477 | C 角色评估方 |
| models.py | 454 | 数据模型（SessionConfig/Speaker/Turn） |
| journal.py | 452 | 会话日志（events/prompts/transcript/快照） |
| config.py | 235 | 配置读写 + DPAPI 密钥保护 |
| watchdog.py | 217 | 崩溃守护（30s 探测 / 断点恢复拉起） |
| 其余 5 个 | 806 | cli/analyze/stats/main/version |
| **合计** | **8,992** | 17 个模块 |

### 1.2 运行入口矩阵

| 入口 | 用途 | 说明 |
|---|---|---|
| `manager_gui.py` | 多任务管理器 | 唯一被推荐的会话控制入口（v2.7 起启动权收归） |
| `gui.py` | v2 原生窗口 | 管理器双击任务行拉起（`--resume --window-title`） |
| `cli.py` | 无头 CLI | `--resume-session` 断点续跑（resumable 任务用） |
| `main.py` | 旧入口 | 环境自检后直启 GUI（保留兼容） |
| `watchdog.py` | 崩溃守护 | 30s 探测 + state.json 断点拉起 + 3 次熔断 |

### 1.3 数据规模（运行至今）

| 项目 | 数值 |
|---|---|
| 总会话数（logs/） | 81 个目录，共 **513MB** |
| 主会话（2026-12-01_13-55-43_117） | **253MB** 单目录 |
| 　└ events.jsonl | **125MB**（已 524+ 次 LLM 调用、218 轮） |
| 　└ prompts.jsonl | **122MB** |
| 　└ state.json | 3.2MB（断点快照） |
| 主会话累计 | 218 轮 / **27,491,803 tokens**（A 22.0M / B 3.9M / C 1.6M） |
| 具身智能子任务 | 18 轮 / 844,842 tokens（16:08 会话 5.1MB events） |
| 工作区磁盘余量 | 810GB 可用（12% 使用，充裕） |

---

## 2. 架构评估

### 2.1 分层架构

```
┌─────────────────────────────────────────────────────────────┐
│  表现层    manager_gui (管理) │ gui (对话窗口) │ cli (无头)   │
├─────────────────────────────────────────────────────────────┤
│  编排层    orchestrator（博弈循环/状态机/线程收敛）           │
├─────────────────────────────────────────────────────────────┤
│  领域层    context(上下文) │ memory(记忆) │ judicator(C评估) │
├─────────────────────────────────────────────────────────────┤
│  基础设施  llm_client(调用) │ journal(留痕) │ stats(统计)    │
├─────────────────────────────────────────────────────────────┤
│  支撑层    config+DPAPI │ models │ task_runner │ watchdog    │
└─────────────────────────────────────────────────────────────┘
```

**优点**
- 严格单向依赖：表现层→编排层→领域层→基础设施，无循环依赖；
- 数据流闭环：`_run_loop → _run_one_turn → _judge_if_due/异步摘要 → _persist_runtime_state`，
  每轮结束原子落盘 state.json，支撑断点恢复；
- 状态机完备：编排层 4 态（RUNNING/PAUSED/STOPPED/ERROR）+ 调度层 5 态
  （waiting/running/finished/error/stopped），各有明确迁移路径；
- 并发设计有思考：C 评估与下一轮 A 并行（快照隔离）、摘要后台线程（`_summary_lock` 互斥）、
  主从线程收敛统一 join——这是本项目最亮眼的部分。

**不足**
- **Journal._recover_last_seq() 每次 resume 全量扫描 125MB events 文件**（逐行 json.loads 找最大 seq），
  断点恢复耗时随会话规模线性增长（详见 §3 性能）；
- 调度器的 `_lock` 是 `threading.RLock`，而 `TaskState` 内部还有 `_ev_sig/_ev_tail_off` 增量游标，
  状态字段被多个线程读写的边界靠约定而非封装，后续改动易踩并发坑。

### 2.2 协作时序（正常路径）

```
Manager ──start_task──▶ TaskRunner._run_pending
   │                        │ _spawn_command（--resume 最新会话）
   │                        ▼
   │                   gui.py 子进程（独立进程/独立日志目录）
   │                        │ 每 2s 写 live_stats.json（窗口权威值）
   │◀────── 3s 轮询 ────────┤
   └─ _refresh_stats: live_stats.json → state.json → events 增量聚合
```

---

## 3. 性能与规模评估

### 3.1 会话文件膨胀曲线（P0 隐患）

| 文件 | 18 轮子任务 | 218 轮主会话 | 增长因子 |
|---|---|---|---|
| events.jsonl | 1.5→5.1MB | 125MB | ~25x / 轮数 |
| prompts.jsonl | — | 122MB | 同量级 |
| state.json | 2KB | 3.2MB | 快照随记忆/上下文膨胀 |

**风险链条**：
```
每次 resume → Journal._recover_last_seq() 全量扫描 125MB + 逐行 json.loads
             → 单次耗时秒级~十秒级、内存峰值高
             → 「断点恢复脆弱」+ 与外部进程回收叠加 → 表现为”打开后立即退出“
```

**建议**（P0）：
1. `_recover_last_seq` 改为**尾部逆序扫描**（seek 尾部 N 字节找最后一个 `"seq":`），复杂度从 O(全量) 降为 O(常数)；
2. 引入**按周/按 500 轮切分**日志（`events-2026-W49.jsonl`），Journal 维护当前活动文件；
3. state.json 分离「运行快照」与「审计快照」，界面只读轻量快照。

### 3.2 运行时性能（已优化的部分）

- 流式渲染：300ms 节流 + 24 片段窗口 + `setUpdatesEnabled(False)` 冻结视口（压缩比 46.8x）——
  813K 渲染瀑布问题已修复；
- C 评估/摘要异步化：主循环不再被 60-90s 摘要阻塞，实测提速 15-25%；
- Token 统计三通道：窗口权威值（live_stats 2s 镜像）→ 断点快照 → events 增量聚合，避免全量重扫。

### 3.3 内存与磁盘

- 单会话 253MB 是**落盘**规模，运行时 `ctx.all_turns` 全量在内存（280K 字符预算内受控）；
- 磁盘 810GB 余量充裕，短期无压力；但 81 个会话目录累积 513MB，建议引入清理策略（保留最近 N = 历史快照/导出归档）。

---

## 4. 稳定性评估（重点）

### 4.1 事件时间线取证（主会话 2026-12-01_13-55-43_117）

| 时间 | 事件 | 证据 |
|---|---|---|
| 17:39:21 | state.json 落盘 last_turn=222 | saved_at 字段 |
| 17:50:17 | 最后一次成功 LLM 调用（A, seq=524） | events.jsonl |
| 18:09:19 | resume 尝试 #1 | events: resume → session_start |
| 18:19:57 | resume 尝试 #2 | 同上 |
| 18:26:43 | resume 尝试 #3 | 同上 |
| 18:27:40 | resume 尝试 #4 | 同上 |
| 18:54:29 | resume 尝试 #5 | 同上 |
| 19:02:14 | resume 尝试 #6 | 同上 |

**每次 resume 后只写 `resume` + `session_start` 两个事件，随后进程消失，无 `fatal_error`、无 llm_call。**

### 4.2 根因判断

**排除**：代码异常（异常会被 `_run_loop` 的 `except` 捕获并写 `fatal_error`）；
**指向**：进程在 session_start 之后、第一轮模型调用完成之前被**外部终止**——
最可能是 Job Object 回收（manager 由 Bash 后台任务拉起时，任务结束即递归杀子孙）。

**佐证**：
1. 子任务「具身智能」同样出现 `resume(18:35:20) → session_start → 无后续` 模式；
2. 进程列表中 18:29 曾同时存在两个 `manager_gui.py`（venv 引导进程 16336 + re-exec 系统 Python 15640），
   双实例并发调度会抢写 tasks.json（双写竞争）；
3. tasks.json 中主会话 pid=10972、具身智能 pid=22856 在 19:00 均已 DEAD，但状态仍为 stopped/waiting——
   说明进程死亡后状态收敛存在延迟窗口。

### 4.3 稳定性风险清单

| # | 风险 | 等级 | 现状 |
|---|---|---|---|
| S1 | 进程被 Job Object 回收 | **P0** | 无规避机制；管理器必须由「长期存活宿主」承载 |
| S2 | 管理器无单实例锁 | **P0** | 双实例并发 → 双写 tasks.json + 重复拉起 |
| S3 | resume 脆弱（大文件全量扫描） | **P0** | 6 次失败的直接候选诱因之一 |
| S4 | tasks.json pid 状态 stale | P1 | 进程死后状态未及时收敛（`_poll_running` 依赖 5s 轮询） |
| S5 | 全局 config.json 被子任务覆盖 | P1 | 当前 topic=「具身智能」，主会话主题已不在 config（幸有 state.json 快照兜底） |
| S6 | 看门狗与调度器职责边界 | P1 | watchdog 与 manager 都可能拉 v2，需明确唯一拉起者 |

---

## 5. 安全评估（★★★★★）

| 项 | 结论 |
|---|---|
| 密钥存储 | config.json 存脱敏值；真实密钥 DPAPI 加密存 secrets.dat ✅ |
| 明文密钥自检 | `verify_no_plaintext_secret()` 实测 **PASS** ✅ |
| 日志脱敏 | Journal._collect_secrets 收集三方 key/header，写入时 mask ✅ |
| .gitignore | secrets.dat/logs/*.log/_test_logs*/ 全部排除 ✅ |
| 会话目录权限 | logs/ 内事件含完整提示词，属敏感数据——建议确认目录 ACL |
| 遗留 | .git 846KB 历史干净；secrets.dat 246B 已排除 |

**唯一注意点**：`secrets.dat` 采用 DPAPI + base64 伪混淆回退（非 Windows 平台）——若未来跨平台部署需重新设计；当前 Windows-only 场景无问题。

---

## 6. 工程质量评估

### 6.1 代码质量

- 注释密度高（模块 docstring 均含设计意图与版本关联），命名规范，`# noqa` 精准；
- 异常处理有梯度：`except Exception` 在 orchestrator/task_runner 中用于**外缘兜底**，
  内部关键路径（如 Journal OSError）会上抛转为用户可读信息（P0-3 设计）；
- 未提交的工作区改动：**265+ 行修改 + 4 个新文件（manager 模块 1600+ 行）**——manager 模块从未提交过 git，
  一旦磁盘故障即丢失，应尽快提交。

### 6.2 测试

| 套件 | 用例数 | 说明 |
|---|---|---|
| tests/test_v2_core.py | 9 | 核心对弈断言 |
| tests/test_v2_brainstorm.py | 6 | 头脑风暴模式 |
| tests/test_resume_restore.py | 6 | 断点恢复核心路径 |
| tests/verify_live_v2 / brainstorm_live | — | 真实通道冒烟 |
| tests/check_gui_offscreen / smoke_sse | — | GUI 离屏 / SSE 冒烟 |

**缺口**：多任务管理器（task_runner/manager_gui）**零自动化测试**；job object 生命周期、
双实例互斥、resume 大文件扫描均无回归保护。

### 6.3 版本管理

- git 16 次提交历史清晰（feat/fix/chore 规范）；
- version.py 语义化版本 + CHANGELOG.md 双轨维护；
- **问题**：`bump_manager()` 与 `bump()` 只返回下一个版本号、**不写回文件**，版本实际更新靠手工；
  且 manager 1.0.0 之后的所有修复（单实例/标题保护/重启等）尚未 bump——**版本号已落后于实际功能**。

---

## 7. 功能评估

| 能力 | 状态 | 备注 |
|---|---|---|
| A/B/C 三方博弈 | ✅ | 辩论/头脑风暴双模式 |
| C 角色监察/引导 | ✅ | judge_interval 可调，异步并行 |
| 长期记忆 | ✅ | 论点/共识/冲突/检查点 + memory.json 审计 |
| 上下文预算 | ✅ | 280K 字符 + B 角色 24K 专项（502 修复） |
| 断点恢复 | ✅ 实现 / ⚠️ 脆弱 | state.json 全量重建；但依赖大文件扫描 |
| 多任务管理 | ✅ | 五态机、并发 1-8、独立日志目录 |
| 任务名=窗口标题 | ✅ | --window-title 传导 |
| Token 一致性（窗口为准） | ✅ | live_stats.json 2s 镜像权威通道 |
| 崩溃守护 | ✅ | watchdog 30s/20min/3 次熔断（依赖 psutil） |
| 版本控制 | ⚠️ | 有机制，未自动化，版本落后 |

---

## 8. 风险优先级与改进路线图

### P0（立即，阻塞性）

| # | 动作 | 预期收益 |
|---|---|---|
| R1 | **修复 resume 全量扫描**：`_recover_last_seq` 尾部逆序定位 | 大会话断点恢复从秒级→毫秒级，消除 6 次失败诱因 |
| R2 | **管理器单实例锁**（QMutex/命名互斥体） | 杜绝双实例双写 tasks.json |
| R3 | **进程生命周期治理**：明确唯一拉起者（manager 或 watchdog 择一），
  对子进程设置 JOB_OBJECT 防回收或由常驻宿主承载 | 解决”打开后自动退出” |
| R4 | **提交 git**：manager_gui/task_runner/start_manager.bat + 全部未提交修改 | 防丢失 |

### P1（本周）

| # | 动作 | 预期收益 |
|---|---|---|
| R5 | tasks.json 状态收敛加速：进程死亡即时翻转（轮询间隔 5s→1s 或事件驱动） | 状态显示准确 |
| R6 | config.json 按会话隔离（子任务用独立配置副本） | 避免主/子会话配置互踩 |
| R7 | 日志轮转/归档策略（events 按 500 轮或 50MB 切分） | 长期运行可控 |
| R8 | version bump 自动化脚本（写回 version.py + CHANGELOG） | 版本与功能同步 |

### P2（优化）

| # | 动作 |
|---|---|
| R9 | task_runner/manager 补单元测试（状态机/并发闸/增量聚合） |
| R10 | 会话清理策略（保留最近 N 个快照，旧日志导出归档） |
| R11 | README 更新至 2.7（当前文档仍停留在 2.5/2.6 章节） |

---

## 9. 评估结论

**系统设计与实现处于优秀水平**：模块化架构、状态机完备、异步并行、安全实践、断点恢复机制——
这些在个人/小团队项目中都属于上乘。**当前真正的敌人不是设计，而是运行时的三件事**：
文件规模失控、进程生命周期失守、状态持久化不同步。

- 若先解决 R1-R4（resume 扫描优化 + 单实例锁 + 生命周期治理 + git 提交），
  系统即可稳定长跑；
- 本轮评估同时**暂停了相关进程**（当前无任何 v2/manager 进程运行，数据完好，
  tasks.json 中主会话 218 轮 / 27.5M tokens、具身智能 18 轮 / 845K tokens 均已落盘，可无损恢复）。

---

*报告生成：2026-12-02 19:15　|　证据来源：代码静态审计 + 运行时数据取证（events/state/live_stats/tasks.json）+ 进程枚举 + git 历史*
