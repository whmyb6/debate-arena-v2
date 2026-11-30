---
AIGC:
  Label: '1'
  ContentProducer: '中移九天人工智能科技（北京）有限公司'
  ContentPropagator: '中移九天人工智能科技（北京）有限公司'
  ProduceID: 'v2-enhance-debate-arena'
---
# 大模型对话博弈系统 v2（增强版）—— Tri-LLM Arena (A/B/C · 辩论/头脑风暴)

在 v1（`D:\MobileWork\debate-arena`，A/B 双角色无限对弈）基础上增强的独立项目，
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

默认 `config.json` 已切换为**头脑风暴模式**并以「如何让AI像哲学家一样提出问题…」为主题；
在 GUI 中可随时切换两种模式（切换即生效于下一次启动）。

### 三方配置

| 角色 | 默认值（config.json · 头脑风暴） | 说明 |
| --- | --- | --- |
| A 发散方 | `auto` @ 8788 | 温度 0.9，每轮一个新的具体想法/角度 |
| B 挑战方 | `moma-vip-dsv4-flash/*` @ 8788 | 温度 0.75，挑战漏洞/反例/补强 |
| C 引导者 | `moma-vip-dsv4-flash/*` @ 8788 | 温度 0.35，**system prompt 留空即可**——系统自动生成引导指令 |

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
├── transcript.md     对话稿 + 「⚖ 引导者 C 阶段引导 / 评估方 C 监察」小节
├── prompts/NNNN_?_prompt.txt  每次调用（含 C）的完整提示词
├── memory.json       长期记忆快照（审计用，需要时导出）
└── session.json      配置快照（含 mode，密钥脱敏）
```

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

## 测试

```powershell
# 离线核心测试（辩论模式：55 项断言 + 新 prompts.jsonl 断言，Mock 上游，不耗算力）
.venv\Scripts\python.exe tests\test_v2_core.py

# 离线核心测试（头脑风暴模式：38 项断言，含 kickoff 出题/纠偏/引导）
.venv\Scripts\python.exe tests\test_v2_brainstorm.py

# 真实通道 5 轮验证（辩论模式，耗少量算力）
.venv\Scripts\python.exe tests\verify_live_v2.py

# 真实通道 5 轮验证（头脑风暴模式：开场出题 + A发散/B挑战 + 阶段引导）
.venv\Scripts\python.exe tests\verify_brainstorm_live.py

# GUI 离屏 30 项断言
.venv\Scripts\python.exe tests\check_gui_offscreen.py

# SSE 流式能力冒烟（mock 网关）
.venv\Scripts\python.exe tests\smoke_sse.py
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
├── orchestrator.py   A→B→C 编排（kickoff 出题 + judge_interval 引导/监察 + C异步并行）
├── judicator.py      角色 C（引导者/评估方，JSON 解析 / 降级 / 记忆更新）★
├── memory.py         长期记忆（论点/共识/冲突/检查点）★
├── context.py        上下文管理（最大预算 + 记忆与 C 提醒注入 + 增量字符缓存）
├── llm_client.py     OpenAI 兼容客户端（复用 v1 + SSE 流式 chat_stream）
├── journal.py        日志（prompts.jsonl 合并留痕 + 事件流轻量化 + 密钥scrub扩展）
├── stats.py          统计（C tokens / judgements）
├── models.py         数据模型（Speaker.C / JudgeRecord / DebateMode / SpeakerRole）
├── config.py         配置（三方密钥 + mode 持久化）
├── config.json       默认配置（头脑风暴模式 · AI哲学家提问主题 · C 每 3 轮）
└── tests/
    ├── test_v2_core.py         56 项离线测试（辩论，含 prompts.jsonl 断言）
    ├── test_v2_brainstorm.py   38 项离线测试（头脑风暴）★
    ├── check_gui_offscreen.py  30 项 GUI 离屏断言
    ├── smoke_sse.py            SSE 流式冒烟（mock 网关）★
    ├── verify_live_v2.py       真实通道 5 轮验证（辩论）
    └── verify_brainstorm_live.py 真实通道 5 轮验证（头脑风暴）★
```

---

*本项目位于 `D:\MobileWork\debate-arena-v2`，与 v1 完全隔离，可并行运行。
若 .venv 硬链接失效：`"C:\Users\Administrator\AppData\Local\Programs\Python\Python311\python.exe" -m venv .venv` 后 `.venv\Scripts\python.exe -m pip install PySide6`。*
