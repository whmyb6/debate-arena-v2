# Tri-LLM Arena v2 项目架构系统分析报告

> 分析时间：2026-12-02 20:55　|　分析对象：`D:/MobileWork/debate-arena-v2`（v2.7.1 / manager 1.0.1）
> 分析基线：commit `544437d`（11 项优化已入库）

---

## 1. 架构总览

### 1.1 系统全景

```
┌─────────────────────────── 用户入口层 ───────────────────────────┐
│                                                                  │
│   manager_gui.py    gui.py             cli.py        main.py     │
│   多任务管理器       三方对话窗口        无头运行       兼容入口     │
│   （子任务控制）     （A/B/C 博弈界面）   （断点续跑）   （转 gui）  │
└────────┬─────────────────┬──────────────────┬────────────────────┘
         │ 拉子进程          │ on_event 事件     │ 直接调用
         ▼                  ▼                  ▼
┌─────────────────────────────────────────────────────────────────┐
│                      编排与调度层                                  │
│                                                                  │
│   task_runner.py  ──►  独立进程：gui.py / cli.py 子任务            │
│   （五态机调度）                                                  │
│   orchestrator.py ──►  A→B→C 博弈循环（状态机 RUNNING/PAUSED/…）  │
│   （核心编排器，独立线程 _run_loop）                               │
└────────┬─────────────────────────────────────────────────────────┘
         ▼
┌─────────────────────────────────────────────────────────────────┐
│                      领域层                                        │
│  context.py       memory.py       judicator.py                   │
│  上下文预算/窗口    长期记忆         C 角色评估                     │
│  摘要/回锚/提醒     论点/共识/冲突    JSON解析/降级/记忆更新         │
└────────┬─────────────────────────────────────────────────────────┘
         ▼
┌─────────────────────────────────────────────────────────────────┐
│                      基础设施层                                    │
│  llm_client.py    journal.py      stats.py       config.py       │
│  LLM调用/重试     事件流/快照      统计             DPAPI 密钥     │
│  流式/降级        轮转/游标        （线程安全）     独立配置路径     │
└────────┬─────────────────────────────────────────────────────────┘
         ▼
┌─────────────────────────────────────────────────────────────────┐
│                      数据与配置层                                  │
│  config.json + secrets.dat（DPAPI）                               │
│  logs/<session>/{events.jsonl*, events.seq, state.json, …}        │
│  runner_logs/<task_id>/{config.json, <session>/…}                 │
└─────────────────────────────────────────────────────────────────┘
```

### 1.2 模块职责与规模（17 模块，9,200+ 行）

| 层 | 模块 | 行数 | 核心职责 |
|---|---|---|---|
| **入口** | manager_gui.py | 700 | 子任务管理窗口、单实例锁、双击拉起 GUI、纳管外部 v2 |
| | gui.py | 1,555 | 三方对话界面、流式渲染、断点恢复入口 |
| | cli.py | 195 | 无头 CLI（--resume-session 断点续跑） |
| | main.py | 61 | 环境自检 + 转 gui（兼容入口） |
| **编排** | orchestrator.py | 1,282 | 博弈循环、状态机、异步 C 评估/摘要、快照持久化 |
| | task_runner.py | 1,100 | 子任务调度、五态机、并发闸、增量统计、独立配置 |
| **领域** | context.py | 517 | 上下文窗口/预算/摘要/回锚/提醒注入 |
| | memory.py | 572 | 长期记忆四件套（论点/共识/冲突/检查点） |
| | judicator.py | 477 | C 角色：评估/出题/JSON 容错解析/降级 |
| **基础** | llm_client.py | 739 | OpenAI 兼容客户端、指数退避、流式、连接测试 |
| | journal.py | 500 | 事件流、seq 游标、50MB 轮转、state 快照原子写 |
| | stats.py | 194 | 线程安全统计（时间/轮次/token/失败） |
| | config.py | 260 | DPAPI 密钥、多路径配置读写、明文自检 |
| **支撑** | models.py | 454 | 数据模型全集中（枚举/dataclass/序列化） |
| | watchdog.py | 240 | 崩溃守护（manager 在位检测/断点拉起/熔断） |
| | version.py | 165 | 双版本线 + bump 工具底座 |
| | analyze.py | 195 | 会话日志分析（token/延迟/漂移） |
| **工具** | bump_version.py | 210 | 版本自动 bump（写回+CHANGELOG+备份） |
| | tools/cleanup_sessions.py | 150 | 会话归档清理 |
| | tests/ | 17+ | 测试套件（详见 §5） |

---

## 2. 分层架构评估

### 2.1 依赖方向（无环验证）

实测依赖矩阵（模块间 `from` 引用）：

```
models.py          ← 全局最底层（0 依赖）
stats.py           ← 无依赖
version.py         ← 无依赖
config.py          → models
llm_client.py      → models
stats.py/context.py/memory.py/journal.py → models（+memory 交叉）
judicator.py       → llm_client, memory, models
orchestrator.py    → config, context, journal, judicator,
                     llm_client, memory, models, stats   【汇聚点】
task_runner.py     → version（+ 子进程隔离，不 import 编排层）
manager_gui.py     → version, task_runner
gui.py             → config, models, version
cli.py             → config, models（运行时才 import orchestrator）
```

**结论**：`models` 是唯一底层依赖源，`orchestrator` 是领域汇聚点，UI/CLI 层反向依赖编排层——**严格单向、无环**。这是本架构最健康的部分。唯一需注意：`context → memory` 存在领域层内部交叉依赖（`ConversationContext` 直接持有 `LongMemory`），属合理组合而非环。

### 2.2 三个关键设计决策

| 决策 | 实现 | 评估 |
|---|---|---|
| **多进程隔离** | 每个子任务 = 独立 `gui.py`/`cli.py` 进程 + 独立日志目录 | ✅ 崩溃隔离、配置隔离、日志隔离；代价是内存占用随子任务数线性增长 |
| **事件驱动 GUI** | orchestrator 发事件（`message/stream_delta/log/judge/stats/finished`），QtBridge 转发到 GUI 槽 | ✅ 表现层与编排层彻底解耦，GUI 可被 cli 无缝替换 |
| **快照式断点恢复** | 每轮原子写 `state.json`（context+memory+stats+config 全量），resume 时重建 | ✅ 强一致；R1 优化后恢复 229ms（此前全量扫描 125MB 秒级+） |

---

## 3. 核心运行时架构

### 3.1 博弈主循环（orchestrator._run_loop）

```
_start ──► RUNNING
            │
            ├─[头脑风暴+新会话] → _kickoff()：C 出题
            │
            ▼
    ┌──► 等待 C 评估线程收敛（join 0.05s）──────────────┐
    │         │                                          │
    │         ▼                                          │
    │   _run_one_turn(turn)：                            │
    │     A 调用（发散方）──► B 调用（挑战方）             │
    │         │                                          │
    │         ├─ 异步发起 C 评估线程（快照隔离）◄──→ 与下轮 A 并行
    │         ├─ 异步发起历史摘要线程（summary_interval）│
    │         └─ _persist_runtime_state(last_turn)       │
    │         │                                          │
    │  ┌── 连续失败 ≥ stall_pause_threshold？            │
    │  │     ├─ 是 → auto_paused：每 auto_recover_seconds 探测后端
    │  │     │       恢复后自动 continue                 │
    │  │     └─ 否 → 正常                              │
    └── turn+1 ──────────────────────────────────────────┘
            │
            ▼
      stop(immediate) / 异常 → fatal_error / 收敛线程
            ▼
       session_end + memory.json 审计快照 → STOPPED
```

**并发模型**：主循环单线程 + 3 类后台线程（C 评估、历史摘要、CLI max-turns watchdog），
通过 `_judicator_thread` / `_summary_thread` 引用 + join 超时 + `_summary_lock` 互斥收敛。
C 评估与下一轮 A 并行是 v2.5 的核心提速（实测 +15-25%）。

### 3.2 调度器状态机（task_runner）

```
                   add_task
                      │
                      ▼
    ┌─ waiting ──► running（_run_pending 拉起，受 max_concurrent 闸）
    │    │              │
    │    │              ├─ 进程退出 rc=0 ──► finished
    │    │              ├─ 进程崩溃 rc≠0 ──► error
    │    │              ├─ stop_task ──────► stopped（优雅/强杀）
    │    │              └─ R5: pid 已死 + 无 Popen → poll_once 收敛 stopped
    │    │
    └─ 手动 start_task（manual_start=True，resumable 断点恢复）
```

**并发闸**：`_running_count >= max_concurrent` 阻塞排队，动态可调（1-8）。
**R5 增强**：Popen 句柄丢失（管理器重启）后按 PID 活性收敛，杜绝「死进程显示 running」。

### 3.3 事件总线（解耦核心）

| 事件 | 发射方 | 消费方（GUI） | 持久化 |
|---|---|---|---|
| `message` | orchestrator | 追加对话区 | journal |
| `stream_delta` | orchestrator（流式） | 节流渲染 | — |
| `judge` | orchestrator | C 面板渲染 | journal |
| `stats` | orchestrator | 统计卡片刷新 | live_stats.json 镜像 |
| `state` | orchestrator | 状态指示 | journal |
| `log` | orchestrator | 系统消息 | journal |
| `finished` | orchestrator | 结束提示 | journal + memory.json |

事件类型全集（实测 18 种）：`session_start/end/resume/paused/resumed/auto_paused/auto_recovered/fatal_error/config_hot_updated/llm_call/judge/message/calling/stream_delta/stream_restart/state/stats/finished/log`。

---

## 4. 数据流与存储架构

### 4.1 存储布局

```
项目根/
├── config.json              全局配置（脱敏，密钥在 secrets.dat）
├── secrets.dat              DPAPI 加密三方真实密钥（248B）
├── logs/                    主会话日志根（81 个会话，513MB）
│   └── <session>/
│       ├── events.jsonl     事件流（llm_call/judge/…，超 50MB 轮转 events.N.jsonl）
│       ├── events.seq       seq 游标（O(1) 断点续号）★R1
│       ├── prompts.jsonl    完整提示词+原始响应（审查级留痕，按 seq 查）
│       ├── transcript.md    可读对话稿
│       ├── state.json       断点快照（原子写 tmp+replace）
│       ├── session.json     配置快照（脱敏）
│       ├── live_stats.json  窗口统计镜像（2s，token 一致性权威源）
│       └── memory.json      记忆审计快照
├── runner_logs/             子任务数据
│   ├── tasks.json           任务定义+状态（schema_version 版本控制）
│   └── <task_id>/
│       ├── config.json      独立配置（R6，从全局复制+覆盖 topic）
│       └── <session>/       子会话（同上结构）
```

### 4.2 三条关键数据通路

1. **Token 一致性**（管理器 ⇄ 子任务窗口）：
   `窗口 stats.snapshot() → live_stats.json（2s） → task_runner 优先读取`
   → 三通道兜底（live_stats → state.json → events 增量聚合）

2. **断点恢复**：
   `每轮结束 → state.json 原子写（全量 context+memory+stats） → resume_from_state 重建`
   → R1 后 seq 续号走 `events.seq` 游标（229ms 实测）

3. **配置隔离**：
   `task_runner._ensure_task_config() → runner_logs/<id>/config.json → gui.py --config`
   → 多任务互不改写全局配置（R6）

---

## 5. 质量属性评估

### 5.1 六个架构维度评分

| 维度 | 评分 | 关键证据 |
|---|---|---|
| **可维护性** | ★★★★★ | 无环依赖、单一职责、docstring 详尽（每个模块含版本演进史）、命名规范 |
| **可扩展性** | ★★★★☆ | 角色扩展只改 orchestrator 注册行（`_clients` 字典 P2-16 设计）；新模型加 models.py 枚举即可；子任务=新增任务定义零代码 |
| **可靠性** | ★★★☆☆ | 断点恢复+看门狗+自动暂停恢复+原子快照四层保障；**但多进程生命周期仍是薄弱点**（已 R3 缓解，需实例验证） |
| **性能** | ★★★★☆ | 异步 C/摘要、流式节流渲染、增量聚合、O(1) 恢复——单会话万轮级无忧；多实例内存线性增长需关注 |
| **安全性** | ★★★★★ | DPAPI、无明文密钥自检 PASS、日志 scrub、.gitignore 双层防护 |
| **可移植性** | ★★☆☆☆ | 深度绑定 Windows（ctypes/PySide6/pythonw/DPAPI/taskkill）；跨平台需重写 30%+ |

### 5.2 架构级风险（按改进优先级）

| # | 风险 | 说明 | 建议 |
|---|---|---|---|
| A1 | **多进程生命周期黑盒** | 进程由 Bash 后台任务/管理器拉起，Job Object 回收曾在 6 次 resume 中扮演杀手（已 R3 缓解但未实机复验） | 做一个「拉起→存活 60s→窗口标题核对」的集成验证脚本 |
| A2 | **或chestrator 线程模型脆弱** | 3 类后台线程靠 join 超时收敛，极端慢模型下可能残留 | C 评估/摘要线程加超时上限（如单次调用 8 分钟强制放弃） |
| A3 | **state.json 持续膨胀** | 3.2MB 且随记忆增长，恢复时全量读入 222 轮历史 | 快照分卷：近期轮次全量 + 旧轮次只存摘要/指针 |
| A4 | **config 双写竞态** | 全局 config.json 可被 GUI 自动化保存 + 主界面手动保存并发写 | 加文件锁或让 GUI 只读快照、写操作统一走 config.py |
| A5 | **monolith 编排层** | orchestrator 1282 行承载博弈/持久化/线程/热更新四职责，已到拆分阈值 | 拆分：`RuntimePersistor`（快照）/`ThreadCoordinator`（线程收敛） |
| A6 | **测试只到单元层** | 无集成测试覆盖「调度器→子进程→事件回传」闭环 | 用 mock 网关 + 真进程跑 5 轮子任务集成测试 |

---

## 6. 架构演进建议

### 6.1 短期（下次迭代）

1. **A1 集成验证**：`tests/integration_spawn.py` —— 实测 R3 防回收后子任务进程在
   Bash 后台宿主退出时能否存活（绕过 Job Object）；
2. **A4 配置写入统一**：所有 `save_config` 调用收敛到 config.py 单一入口 + 线程锁；
3. **A2 线程超时上限**：C 评估单次调用加入硬超时，避免无限等待。

### 6.2 中期

4. **A5 编排层拆分**：`orchestrator/` 包（`core.py` 博弈 + `persist.py` 快照 +
   `threads.py` 线程协调），保持对外 API 不变；
5. **A3 快照分卷**：state.json 拆 `state.live.json`（近期轮次）+ `state.hist.json`（归档摘要），
   恢复时按需加载；
6. **子任务 GUI 收养语义**：adopted/gui 两种管理路径统一为「进程注册表」，
   消除 `_detect_running_v2` 的启发式匹配。

### 6.3 远期

7. 若需多机/云端：抽 `engine` 无界面核心 + `transport`（本地进程/SSH/HTTP），
   UI 与引擎走协议而非直接调用——当前事件总线设计已为此预留了良好接口形状。

---

## 7. 结论

**这是个人/小团队项目中罕见的规整架构**：

- ✅ **依赖秩序**：17 模块 9,200+ 行，依赖严格单向无环；
- ✅ **解耦**：事件总线让 GUI/CLI/调度器三种姿态共享同一编排内核；
- ✅ **韧性设计**：断点恢复 + 原子快照 + 看门狗 + 自动暂停恢复 + B 降级，五层故障预案；
- ✅ **可观测**：18 种结构化事件 + 完整 prompts 留痕 + 三通道统计，任何时刻可复盘；
- ⚠️ **当前短板集中在「进程生命周期」与「monolith 编排层」**，前者已通过 R1-R7 缓解，
  后者是下一次架构重构（A5）的自然目标。

架构健康度：**8.5 / 10**。修复 A1-A4 后可达 9.5。

---

*报告生成：2026-12-02 20:55　|　方法：静态依赖分析（实测 import 矩阵）+ 运行时数据取证（事件流/状态机/存储布局）+ 调用链追踪*
