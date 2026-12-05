---
AIGC:
  Label: '1'
  ContentProducer: '中移九天人工智能科技（北京）有限公司'
  ContentPropagator: '中移九天人工智能科技（北京）有限公司'
  ProduceID: 'v2-enhance-debate-arena'
---
# 大模型对话博弈系统 v2（增强版）—— Tri-LLM Arena (A/B/C · 辩论/头脑风暴)

在 v1（A/B 双角色无限对弈，项目已迁移至
`C:\Users\Administrator\WorkBuddy\2026-12-02-17-40-54\V1版`）基础上增强的独立项目，
**完全不影响 v1 运行**。新增评估方 C，解决 v1 的三大痛点：

| v1 痛点 | v2 解决方案 |
| --- | --- |
| 无外部监督，主题漂移 1879 轮无人察觉（关键词启发式 0 次触发） | **角色 C（评估方 / 引导者）**：每 N 轮对 A/B 做语义级离题判定 + 前后逻辑一致性分析 + 推理链/产出评估，判定跑题即强制回锚 |
| 距测无法追踪"谁先提出了什么、是否自相矛盾"（上下文窗口全丢） | **长期记忆系统**：论点库（含演变历史）、共识点、逻辑冲突，注入双方上下文 + C 评估视图 |
| 上下文裁剪过紧（6 轮 / 24000 字符） | 默认 **30~40 轮 / 24~28 万字符**（用户要求：上下文使用到最大，不考虑 Token 用量） |

**v2.1 新增：头脑风暴模式（run mode: brain storm）** —— 由 C 出题并指导 A/B 开启无限头脑风暴。
详见下文【头脑风暴模式】章节。

---

## 快速开始

```powershell
cd D:\MobileWork\debate-arena-v2
.venv\Scripts\python.exe main.py
```

> 虚拟环境由 v1 的 `.venv` 硬链接复制而来（Python 3.11 + PySide6 6.12.0），
> 已就绪可用。若链接失效，重建方式见 README 底部。

### 运行模式（GUI「运行模式」下拉）

| 模式 | 角色 A | 角色 B | 角色 C | 用途 |
| --- | --- | --- | --- | --- |
| **对抗辩论**（debate） | 提问方 | 回答方 | 评估方 | A/B 正反交锋，C 判定跑题/逻辑/推理链 |
| **头脑风暴**（brainstorm） | 发散方 | 挑战方 | 引导者 | C 开场出题，A 发散新想法，B 挑战补强，C 阶段总结与引导下一步 |
| **多人开发团队**（devteam） | 业务需求方D | 开发工程师E | 架构评测师F | D 提需求 → E 代码实现 → F 架构/性能/安全评估并指导，三人迭代永不停 |

默认 `config.json` 已切换为**头脑风暴模式**并以「如何让AI像哲学家一样提出问题…」为主题；
在 GUI 中可随时切换三种模式（切换即生效于下一次启动）。

> ⚠️ 注意：全局 config.json 可能被子任务会话改写（v2.7.1 起子任务改用独立配置，
> 全局仅主界面使用）。当前全局主题为 `具身智能`（最近一次子任务写入）。

### 三方配置

| 角色 | 默认值（config.json · 头脑风暴） | 说明 |
| --- | --- | --- |
| A 发散方 | `auto` @ 8788 | 温度 0.9，每轮一个新的具体想法/角度 |
| B 挑战方 | `moma-coding-auto/moma/coding-auto` @ 8788 | 温度 0.75，挑战漏洞/反例/补强（角色级上下文预算 24K，防 502） |
| C 引导者 | `moma-coding-auto/moma/coding-auto` @ 8788 | 温度 0.35，**system prompt 留空即可**——系统自动生成引导指令 |

**模型名选择器（v2.11.0）**：设置窗口每个角色面板的「模型名」是**可编辑下拉框**——
填写接口地址后点「**刷新模型**」，系统会 `GET {接口地址}/models` 拉取该接口下
**全部可用模型名**填入下拉列表（兼容 OpenAI 标准 `data[].id`、catalog 分组与
`entries` 三种响应格式，自动去重）。既可从列表选择，也可**直接手工输入**任意
模型名；刷新失败不会清空已有列表与当前值。

C 的 system_prompt 留空时，系统自动注入内置引导/评估指令（要求输出固定 JSON）：
`verdict`（on_topic/drifting/severe_off）、`reasons`、`logic_conflicts`、
`chain_assessment`、`reminder`、`new_arguments`、`new_consensus`、`topic_keys`。

---

## 头脑风暴模式（v2.1 新增）

**适用场景**：通过 A/B 无限头脑风暴，为"复杂未知问题"产生新想法、新方法。

工作流程：

```
[开场] C（引导者）出题
   ├─ reasons    → 2~4 个拆解后的子问题/切入角度
   ├─ chain_assessment → 开局路线图（A 往哪发散、B 从哪挑战）
   └─ reminder   → 开场引导语（注入 A 第一轮指令）

[每轮] A（发散方）提出新想法/新角度 → B（挑战方）挑战漏洞/反例并补强

[每 judge_interval 轮] C（引导者）阶段引导
   ├─ verdict    → on_topic / drifting / severely_off（重复/跑题/原地打转）
   ├─ logic_conflicts → 前后矛盾、自相矛盾识别
   ├─ chain_assessment → 阶段产出总结（哪些有前景、哪些被证伪）
   ├─ reminder   → 下一步引导（新视角/反例/边界条件）
   └─ 记忆更新   → 新想法入论点库、阶段性共识、子议题关键词
```

关键增强：
- **C 开场出题** = 解决"从哪开始"：自动把大主题拆成可攻克的子问题并布置给 A/B；
- **纠偏（而非仅离题）**：头脑风暴把"重复/原地打转"与"跑题"同等对待，C 会点名指出，
  引导回主线而非简单否定；
- **阶段总结**：C 每 N 轮把产出归类，标注有前景方向与已证伪方向，推进不空转；
- 长期记忆在两种模式下共用同一套分层（论点/共识/冲突/检查点）。

---

## 多人开发团队模式（v2.10 新增，devteam）

**适用场景**：让三个 AI 角色扮演「业务需求方 D / 开发工程师 E / 架构评测师 F」，
围绕一个软件业务主题**三人迭代、永不停止**，自动产出 需求→实现→评估 的连续开发循环。

角色映射（复用 A/B/C 三通道）：

| 通道 | 角色 | 职责 |
| --- | --- | --- |
| A | **业务需求方 D** | 提出新的业务应用需求、细化需求文档、明确验收标准 |
| B | **开发工程师 E** | 把需求落地为代码实现，遵循架构，保证功能正确可测试 |
| C | **架构评测师 F** | 从架构/性能/安全/测试验证多维度评估实现并指导改进 |

迭代流程：

```
[开场] F 发布技术基线（架构约束/验收框架/性能与安全底线）→ 引导 D 提出第一个需求
    │
    ▼
[每轮] D 提出/精化业务需求（含验收标准）            ← F 的评估结论注入 D 下一轮
    │
    ▼
       E 给出技术方案 + 代码实现（附验证方式）        ← F 的评估结论注入 E 下一轮
    │
    ▼
[每轮] F 工程评估（devteam 下每轮强制评估）
   ├─ verdict      → accept（达标，D 提新需求）/ needs_fix（E 修代码）/ needs_req（D 补需求）
   ├─ logic_conflicts → 架构短板/性能隐患/安全风险（含对 D 或 E 的指向与严重度）
   ├─ chain_assessment → 需求与实现的整体工程评估
   ├─ reminder     → 给 D 的下一迭代新需求建议 + 给 E 的代码修改指导
   └─ 记忆更新     → 设计决策入共识、需求项入论点库、工程关键词
    │
    └────────── 回到 [每轮]（永不停止）
```

关键特性：
- **永不停止**：三通道无限迭代（与辩论/头脑风暴一致的无限循环语义，可由用户手动停止）；
- **F 每轮评估**：devteam 模式下忽略 `judge_interval`，F 每轮都评估（保证指导的连续性）；
- **需求规格锚点**：`requirements_spec` 字段承载需求规格书演进基线，防止口头需求漂移；
- **验收门控**：`devteam_accept_interval` 可设验收轮次门槛（F 判定 accept 后 D 才提新需求，
  否则 E 修到通过；设为 0 则不设门槛、永续迭代新需求）；
- 长期记忆/上下文/日志（journal）/GUI 显示全部按 D/E/F 措辞适配。

运行方式：
- GUI：设置 → 运行模式 选「多人开发团队」；
- 无头：`cli.py --mode devteam --topic "..." --max-turns N`；
- 管理器新建子任务：模式下拉选「多人开发团队」。

---

## 新增特性细节

### 1. 角色 C（每 judge_interval 轮监察/引导一次）

- 辩论模式下 C 做**离题判定（3 档）+ 逻辑矛盾识别 + 推理链评估 + 提醒**；
- 头脑风暴模式下 C 做**纠偏 + 阶段总结 + 下一步引导**（开场还会出题）；
- 判定为 `drifting` / `severely_off` 时：
  1. 下一轮 A/B 的指令自动附加 C 的 reminder（**外部监督闭环**）；
  2. 强制注入回锚/纠偏指令（可在 GUI 关闭「C可强制回锚」）；
  3. 事件流记录 `c_drift_verdict`。
- C 调用失败**绝不阻断**会话，自动降级为关键词启发式兜底。

### 2. 长期记忆（memory.py）

| 记忆层 | 内容 | 消费方 |
| --- | --- | --- |
| 论点库 | 每轮 A/B 发言自动登记（含**演变历史**：何时立场/想法转为新方向） | C 评估视图 + A/B 上下文回溯 |
| 共识点 | C 提炼的共识/阶段性结论，防止"翻旧账" | C + A/B |
| 逻辑冲突 | C 发现的前后矛盾、偷换概念、循环论证 | C 评估时参考历史欠账 |
| 检查点摘要 | 窗口外历史滚动摘要（每 summary_interval 轮） | C + A/B |

- 每轮 A/B 发言自动记入论点库；
- C 每次评估后把新论点/共识/冲突/子议题关键词写回记忆；
- A/B 的上下文注入「长期论点回溯 + 共识 + 历史冲突 + C 最近提醒」。

### 3. 最大化上下文（用户要求）

- 辩论模式默认 `window_turns=30` + `context_budget_chars=240000`；
  头脑风暴默认 `window_turns=40` + `context_budget_chars=280000`；
- 预算裁剪优先剔除**失败轮**（不再浪费预算），单轮超长内容不会被截断成半句；
- `judge_interval`、`memory_enabled`、`c_anchor_enabled` 等可在 GUI 运行中热更新。

### 4. 修复 v1 的已知问题

- **调用成功但正文为空**（推理模型只返回 reasoning 的极端情况）：v2 按失败处理并
  告警，不再把「（模型返回空内容）」占位符写进对话历史；
- C 判定优先于关键词启发式：关键词漂移检测仅作 C 不可用时的兜底。

---

## 界面

```
┌──────────────────────────────────────────────────────────────────┐
│ 运行指标：状态 / 时长 / 轮次 / C评估次数 / A·B·C tokens / 合计    │
├──────────────────────────────────┬───────────────────────────────┤
│ 对话展示区（A蓝 B绿）             │ 配置：发散方A / 挑战方B /     │
│ C 角色输出面板（实时滚动）：       │       引导者C（可按模式切换）  │
│  判定 / 纠偏证据 / 逻辑矛盾 /     │ 辩题+运行设置：               │
│  产出评估 / 引导提醒 / 记忆更新   │  【运行模式】+窗口/预算/回锚/  │
│                                   │   摘要/C间隔                  │
├──────────────────────────────────┴───────────────────────────────┤
│ [开始对话][暂停][停止对话] [导出记录][清空显示]  日志路径           │
└──────────────────────────────────────────────────────────────────┘
```

---

## 日志留痕（与 v1 一致 + C 记录）

```
logs/<会话id>/
├── events.jsonl      全量事件（llm_call / judge / c_drift_verdict / session_start(mode) ...）
│                     超过 50MB 自动轮转为 events.1.jsonl / events.2.jsonl（保留 10 份）
├── events.seq        事件序列号游标（断点恢复 O(1) 续号，不再全量扫描）
├── transcript.md     对话稿 + 「⚖ 引导者 C 阶段引导 / 评估方 C 监察」小节
├── prompts/NNNN_?_prompt.txt  每次调用（含 C）的完整提示词
├── memory.json       长期记忆快照（审计用，需要时导出）
└── session.json      配置快照（含 mode，密钥脱敏）
```

---

## 多任务管理器（v2.7 新增，manager_gui.py / task_runner.py）

v2 会话启动权已收归管理器：**不要直接运行 main.py / cli.py 拉起会话**，
一律通过管理器「启动选中」续跑断点，或新建子任务。

```powershell
cd D:\MobileWork\debate-arena-v2
start_manager.bat        # 或直接双击
```

| 能力 | 说明 |
| --- | --- |
| 子任务列表 | 任务名/主题/模式/状态/轮次/Token/PID/日志目录，3 秒自动刷新，列宽可调 |
| 新建子任务 | 指定任务名+主题（任务名 = 子任务窗口标题），复用 v2 全部模块，独立进程+独立日志目录 |
| 轮次控制 | 默认无限轮；进程退出自动重启续跑（永久守护） |
| **永久守护** | 无限轮子任务进程退出后由管理器自动重启（60s 内连续崩溃 >5 次熔断为 error 停手），管理器重启后同样自动接续 |
| **删除即终止** | 子任务**不支持单独停止**——只有删除任务才会终止进程，并**连带清理**该任务的日志/断点数据 |
| 断点恢复 | 把已有会话注册为可恢复任务，`--resume` 从 last_turn+1 无缝续跑 |
| 单实例 | 管理器单实例锁：重复启动自动前置已有窗口并退出 |
| Token 一致性 | 以子任务窗口为准（live_stats.json 2s 权威镜像），三通道兜底 |
| 并发 | 最大并发 1-8 可调（新拉起任务同样受此闸约束，超限自动排队） |

### 版本控制（v2.7.1 起自动 bump）

`version.py` 统一管理两套版本线（v2 主程序 + 管理器），修改功能后执行：

```powershell
.venv\Scripts\python bump_version.py patch --note "本次修改说明"        # 主程序 y+1
.venv\Scripts\python bump_version.py minor --note "新增功能说明"         # 主程序 x+1（y 归零）
.venv\Scripts\python bump_version.py manager-patch --note "管理器修复"   # 管理器 y+1
.venv\Scripts\python bump_version.py manager-minor --note "管理器新功能" # 管理器 x+1
```

工具自动：写回 version.py 版本常量 + 记录说明 + 追加 CHANGELOG.md + 自动备份。
改代码 → bump → commit（合并消息建议带新旧版本号）。

### 会话清理（tools/cleanup_sessions.py）

```powershell
.venv\Scripts\python tools/cleanup_sessions.py                # 报告（dry-run）
.venv\Scripts\python tools/cleanup_sessions.py --archive      # 过期会话移入 logs/_archive/
.venv\Scripts\python tools/cleanup_sessions.py --delete --yes # 直接删除（危险，确认后执行）
```

默认保留最近 7 天 + 最近 20 个会话，主会话（2026-12-01_13-55-43_117，218 轮核心资产）豁免。

---

## 会话配置隔离（v2.7.1 起）

- 全局 `config.json`：主界面/GUI 使用；
- 每个子任务 | 独立配置 `runner_logs/<task_id>/config.json`（从全局复制 + 覆盖 topic），
  通过 `--config` 传给子任务 GUI —— 多任务不再互相改写对方的主题/参数；
- 密钥始终存全局 `secrets.dat`（DPAPI 加密），独立配置永不落明文密钥。

---

## 无头运行与日志分析（v2 评估优化新增）

```powershell
# 无头 CLI：不打开 GUI 直接跑一场会话（复用 config.json 三方配置）
.venv\Scripts\python.exe cli.py --topic "AI 是否拥有法律人格" `
    --mode debate --max-turns 20 --judge-interval 5 --export-md out.md

# 头脑风暴无头跑
.venv\Scripts\python.exe cli.py --topic "如何让AI像哲学家一样提问" `
    --mode brainstorm --max-turns 50 --window 40

# 会话日志分析（token/延迟/漂移占比/记忆统计）
.venv\Scripts\python.exe analyze.py logs/<会话目录> [-o report.md] [--json]
```

- `--max-turns`：跑到指定轮数自动优雅停止（Orchestrator 本身是无限对弈）；
- `--quiet`：不实时打印对话内容；`--no-memory` 可关闭长期记忆；
- `analyze.py` 输出 Markdown 报告：时间分布 / 按发言方统计 / 漂移占比 / 逻辑冲突数。

### 长跑守护（watchdog.py，v2.2 新增）

GUI 无头会话若由 `run_in_background` 挂到宿主 shell，可能被宿主回收（曾发生在 2026-11-30，
事件流无任何收尾事件即整体消失）。推荐用看门狗独立守护：

```powershell
# 用系统 Python（含 psutil）启动看门狗，独立守护 V2 无头会话
python watchdog.py ^
    --project D:\MobileWork\debate-arena-v2 ^
    --pythonw D:\MobileWork\debate-arena-v2\.venv\Scripts\pythonw.exe ^
    --interval 30 --stale-mins 20 --max-crash 3
```

- 检测间隔 `--interval`（默认 30s）；
- 进程不存在 → 自动用 pythonw `--auto-start` 拉起（DETACHED_PROCESS，脱离宿主 shell）；
- 进程存在但 `events.jsonl` 超过 `--stale-mins` 分钟未更新 → 判定卡死，强杀后重启；
- 连续拉起/强杀失败达 `--max-crash` 次 → 熔断退出，避免循环死重启；
- 运行日志：`watchdog.log`（项目根目录）。

# 调度器/管理模块 + 调度器单元测试（含五态机/并发闸/增量聚合/bump 工具）
.venv\Scripts\python.exe -m unittest tests.test_task_runner_plus
```

---

## 目录结构

```
debate-arena-v2/
├── .venv/            venv（硬链接自 v1，Python 3.11 + PySide6 6.12.0）
├── main.py           入口（版本/依赖自检 + --auto-start）
├── cli.py            无头 CLI 入口（--topic/--max-turns/--export-md）★
├── analyze.py        会话日志分析（token/延迟/漂移/记忆统计）★
├── gui.py            三方 GUI（模式下拉 + A/B/C 标签 + C 输出面板 + C 统计）
├── manager_gui.py    多任务管理器窗口（单实例锁 + 子任务增删/启停 + Token 通报）★
├── task_runner.py    子任务调度器（五态机 / 并发闸 / 增量统计聚合 / 独立配置生成）★
├── watchdog.py       崩溃守护（30s 探测 / 断点拉起 / manager 在位则不自拉）★
├── bump_version.py   版本号自动 bump 工具（写回 version.py + CHANGELOG）★
├── orchestrator.py   A→B→C 编排（kickoff 出题 + judge_interval 引导/监察 + C异步并行）
├── judicator.py      角色 C（引导者/评估方，JSON 解析 / 降级 / 记忆更新）★
├── memory.py         长期记忆（论点/共识/冲突/检查点）★
├── context.py        上下文管理（最大预算 + 记忆与 C 提醒注入 + 增量字符缓存）
├── llm_client.py     OpenAI 兼容客户端（复用 v1 + SSE 流式 chat_stream）
├── journal.py        日志（prompts.jsonl 合并留痕 + 事件流轻量化 + seq 游标 + 轮转）
├── stats.py          统计（C tokens / judgements）
├── models.py         数据模型（Speaker.C / JudgeRecord / DebateMode / SpeakerRole）
├── config.py         配置（三方密钥 + mode 持久化 + 独立路径读写）
├── config.json       默认配置（全局；子任务用独立 config）
├── runner_logs/      子任务数据（tasks.json + <task_id>/ 各日志与会话）
├── tools/
│   └── cleanup_sessions.py   会话清理/归档（dry-run 默认，--archive/--delete）★
└── tests/
    ├── test_v2_core.py         56 项离线测试（辩论，含 prompts.jsonl 断言）
    ├── test_v2_brainstorm.py   38 项离线测试（头脑风暴）★
    ├── test_task_runner_plus.py 17 项（调度器/Journal 轮转/bump 工具）★
    ├── check_gui_offscreen.py  30 项 GUI 离屏断言
    ├── smoke_sse.py            SSE 流式冒烟（mock 网关）★
    ├── verify_live_v2.py       真实通道 5 轮验证（辩论）
    └── verify_brainstorm_live.py 真实通道 5 轮验证（头脑风暴）★
```

---

*本项目位于 `D:\MobileWork\debate-arena-v2`，与 v1 完全隔离，可并行运行。
若 .venv 硬链接失效：`"C:\Users\Administrator\AppData\Local\Programs\Python\Python311\python.exe" -m venv .venv` 后 `.venv\Scripts\python.exe -m pip install PySide6`。*
