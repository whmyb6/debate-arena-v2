# V2 版源代码全方位深度评估报告

> 评估对象：`D:\MobileWork\debate-arena-v2`（Tri-LLM Arena，A/B/C 三方对弈 + 头脑风暴）
> 评估基准：commit `a37e3b9`（main 分支，本地干净）
> 代码规模：11 个模块 5959 行（`*.py`+`config.json`+测试），其中核心 7 模块 4074 行
> 评估日期：2026-11-30
> 评估方法：全量源码精读 + 93 项离线单测 + 30 项 GUI 离屏断言 + 真实运行 1 小时日志取证（22 次 llm_call / 4 次 judge / 平均延迟 94.4s）

---

## 一、总览与综合评级

| 维度 | 评级 | 一句话结论 |
| --- | --- | --- |
| 架构 | ★★★★☆ A- | 分层清晰、单一职责、扩展点预留充分，但存在轻微状态双写与热更新不彻底 |
| 功能 | ★★★★★ A | 三类角色 × 两种模式 × 四层记忆 × 热更新，覆盖度极高，v1 痛点全部闭环 |
| 性能 | ★★★☆☆ B | 上下文管理高效（O(窗口)），但整场吞吐 = 串行轮询 + 模型延迟，无并发 |
| 效率 | ★★★☆☆ B | 日志留痕 7 个落点但单行 26KB、DPAPI 每次调用重算 3 次、无缓存 |
| 应用场景 | ★★★★☆ A- | 头脑风暴/辩论双模式已产品化，自动运维场景清晰；但缺导出分析工具链 |
| 安全性 | ★★★★☆ A- | 密钥 DPAPI 加密 + 全链路脱敏 + Scrubbing，工程严谨；少量残留问题 |
| 可扩展性 | ★★★★☆ A- | 角色/模式/记忆层均为字典驱动，新增第四角色近乎零成本 |
| 通用性 | ★★★☆☆ B | 强绑定 Windows + 本地网关（OA 兼容但有特殊情况），跨平台仅密钥降级 |
| 界面显示 | ★★★★☆ A- | 信息密度与视觉层次优秀，但无图表、无比特级 UI 测试、无主题 |
| **综合** | **★★★★☆ A-** | **生产可用级单机工具，优化 8 项可到 A+** |

---

## 二、架构分析

### 2.1 模块拓扑与依赖关系

```
                    ┌──────────────┐
                    │   main.py    │ 入口：Python 版本/依赖自检
                    └──────┬───────┘
                           ▼
                    ┌──────────────┐
     用户交互  ◄── │   gui.py     │ 界面层：主窗口 / C 面板 / 统计卡
                    └──────┬───────┘
                           │ on_event 回调（跨线程 QtBridge 队列）
                    ┌──────▼───────┐
     编排层  ┌──── │ orchestrator │ 状态机(6态) + 主循环 + 热更新 API
            │      └──┬───┬───┬───┘
            │         │   │   │
   ┌────────▼──┐ ┌────▼───▼─▼─────────┐   ┌──────────────┐
   │ context.py│ │   judicator.py    │   │   journal.py │
   │ 上下文构造 │ │ 角色C(JSON解析/   │   │  日志留痕     │
   │ 窗口+预算   │ │ 降级/记忆回写)    │   │ (0-prompt分档) │
   └─────┬─────┘ └────┬───────────────┘   └──────┬───────┘
         │            │        │                 │
   ┌─────▼─────┐ ┌────▼────────▼─┐   ┌───────────▼───────┐
   │memory.py  │ │ llm_client.py │   │  stats.py         │
   │长期记忆(4层)│ │ OpenAI 兼容   │   │  RunStats(线程安全)│
   └─────┬─────┘ │ 重试/退避/截断 │   └───────────────────┘
         │       └──────┬───────┘
   ┌─────▼─────┐        │
   │models.py  │ ◄──────┘ 数据模型/枚举/脱敏
   │config.py  │ ◄── config.json + secrets.dat(DPAPI)
   └───────────┘
```

**架构优点：**
1. **依赖单向无环**：models → config/llm_client；context/memory/stats 只依赖 models；judicator 依赖 llm_client+memory；orchestrator 依赖全部下层。无环、无反向依赖，符合依赖倒置。
2. **解耦彻底**：GUI 通过 `on_event` 回调（事件类型字符串 + payload 字典）与编排层沟通，`QtBridge` 用 QueuedConnection 保证跨线程安全，编排层**不感知 Qt**——可无 GUI headless 运行（`run_synchronously` + `--auto-start` 已证明）。
3. **状态机完善**：IDLE/RUNNING/PAUSED/STOPPING/STOPPED/ERROR 六态，暂停/停止/恢复路径完整，`cancel_event` 贯穿重试等待（分段 sleep 0.1s）。
4. **可追溯性设计为架构级需求**：`LlmCallRecord.prompt_messages` 全量留痕承诺"裁剪不得影响它"，日志在请求构造后独立落盘，与上下文裁剪解耦。

**架构问题：**
1. **状态双写**：`context.py` 同时维护 `window_turns` 与 `_window_turns`（context.py:31-38），`orchestrator.update_window_turns` 又写 `self.config.window_turns`（orchestrator.py:169）。同一参数三处镜像，靠调用点纪律保持一致，未来易漂移。
2. **热更新不彻底**：`anchr_interval`、`summary_interval`、`stop_mode` 等 GUI 中可改，但 `memory_enabled/c_anchor_enabled` 只能启动前配置；且热更新只改 context/config，**未落盘**（journal 只写 log_event），重启丢失。
3. **编排层过胖**：`orchestrator.py` 710 行同时承担状态管理、轮次流程、C 留痕、摘要回调、关键词兜底、测试入口 6 项职责，可拆。
4. **judicator 回调反传**：`judge()` 通过 `on_record(record, messages, result)` 把内部产物回调给编排层，耦合较隐晦，可用返回值替换。

---

## 三、功能分析

### 3.1 功能清单与实现证据

| 功能域 | 具体能力 | 实现位置 | 证据 |
| --- | --- | --- | --- |
| 双模式 | 对抗辩论（A提问/B回答/C评估） | `DebateMode` + `SpeakerRole._SCHEMA` | models.py:46-105 |
| | 头脑风暴（A发散/B挑战/C出题引导） | `judicator.kickoff()` | judicator.py:186-264 |
| 角色 C | 语义离题三档判定 | `_parse_result` → `DriftVerdict` | judicator.py:282-334 |
| | 逻辑矛盾识别（speaker/severity 结构化） | `logic_conflicts` | judicator.py:301-311 |
| | 推理链/产出评估 + 提醒注入 | `chain_assessment`/`reminder` | judicator.py:313-320 |
| | JSON 容错解析（```json 块、脏前缀、括号截断） | `_extract_json` | judicator.py:337-356 |
| | 失败降级（关键词启发式、绝不阻断） | `_fallback_heuristic` | judicator.py:358-379 |
| 长期记忆 | 4 层：论点库/共识/冲突/检查点 | `LongMemory` | memory.py:118-443 |
| | 论点演变追踪（30→新立场存 history） | `record_argument` + `_similar` | memory.py:191-247 |
| | 主题键（bigram + 停用词 + 去子串） | `_extract_topic_keys` | memory.py:149-171 |
| | C 提炼主题键回流注册 | `register_topic_keys` | memory.py:178-187 |
| | 双视角视图（judge 全量 / speaker 裁剪） | `memory_for_judge/speaker` | memory.py:341-418 |
| | 审计导出 `memory.json` | `export()` | memory.py:431-443 |
| 上下文 | 滑动窗口 + 字符预算 + 失败轮优先裁剪 | `budgeted_slice` | context.py:122-149 |
| | C 提醒注入/强制回锚/摘要块 | `_with_c_reminder/_with_anchor` | context.py:224-257 |
| | 消息规范化（合并连续同角色） | `_normalize` | context.py:384-402 |
| 客户端 | 指数退避重试（1,2,4,8,16s 封顶） | `chat_with_retry` | llm_client.py:373-454 |
| | 推理模型截断自动放大 max_tokens | auto_expand（2× 至 32768） | llm_client.py:407-440 |
| | 错误分类（429/5xx 重试，4xx 不重试） | `chat()` retryable 判定 | llm_client.py:139-149 |
| | 连接测试语义修正（截断≠失败） | `test_connection` | llm_client.py:466-498 |
| | 请求体留痕 + 密钥脱敏 describe | `request_body`/`describe` | llm_client.py:41,500-506 |
| 运维 | 停止/暂停/恢复/热更新 5 项参数 | `Orchestrator.*` | orchestrator.py:139-200 |
| | 连续失败自动暂停（空转保护） | stall_pause_threshold | orchestrator.py:246-260 |
| | 日志导出（transcript/events） | `export_*` | journal.py:278-290 |
| | 4 秒 force-stop 兜底 | `_force_stop_check` | gui.py:649-654 |
| 测试 | 93 项离线单测 + 30 项 GUI 离屏 + 2 套真实通道验证 | tests/ | 见第五章 |

### 3.2 功能问题

1. **穷竭模式缺失**：无限对弈无"达到目标自动收敛"机制——用户只能手动停。头脑风暴场景下 C 判定"主题已充分挖掘"时无法自动收束。
2. **摘要间隔与窗口交叠漏洞**：`maybe_summarize` 的块边界 `start=(block_idx-1)*interval`，但当 `window_turns=40`、`summary_interval=30` 时，第 70 轮 `cutoff=30`，块 1 覆盖 [0,30) 与窗口 [30,70) 无缝，逻辑正确；但 `_build_summary_text` 只渲染 `range(1, cutoff//per+1)`——若 `cutoff` 恰为 59，`cutoff//30=1` 只渲染块 1（[1-30]），而 30-59 未覆盖又未入窗口，**存在少量历史真空**（边界情形）。
3. **GUI 清空显示只清内存**：`_on_clear` 仅清 QTextBrowser，无"重新渲染历史"能力，刷新式恢复不可行。

---

## 四、性能分析

### 4.1 实测数据（1 小时真实运行取证）

| 指标 | 实测值 | 说明 |
| --- | --- | --- |
| 单次调用平均延迟 | **94.4 秒** | 22 次 llm_call；最大 180s（推理模型 reasoning 占大头） |
| 单轮总耗（A+B+C/3） | ~190s | C 每 3 轮一次，约合 1.9~2.5 调用/轮 |
| 吞吐 | ~0.5 轮/分钟 | 串行 A→B→C，无并发、无流式 |
| events.jsonl 体积 | 1.52MB / 27 行 | 平均单行 **56KB+**（含 response_raw 截断 20KB） |
| prompts 分档 | 22 个 txt | 每调用一个文件 |
| 内存（运行期） | ~100-200MB | 全量历史 `_turns` 常驻（用户要求上下文最大） |

### 4.2 CPU/时间开销定位

| 热点 | 复杂度 | 分析 |
| --- | --- | --- |
| `budgeted_slice` + `_turns_chars` | O(k²) 最坏 | 每轮调用 2 次（A/B 各 1），预算超限时 while 循环每次全量重算字符数（`_turns_chars` 遍历整个 effective 列表），窗口 500 轮时轻微；可增量维护 |
| `memory.record_argument._similar` | O(n·m) 片段扫描 | 每轮 2 次（A/B 发言），短文本，可忽略 |
| `memory_for_speaker` / `_match_topic_key` | O(主题键数 × 文本长) | 每轮 2 次，文本截断 200 字后成本可控，但 `_overlap` 是 O(key_len × 每 2 字子串查找)，主题键到 64 个时累积 |
| 日志落盘 | 每次调用 3+ 文件 IO | prompt txt + events.jsonl 追加 + transcript 追加；prompt 文件**每调用新建**，1 万轮 = 2-3 万个小文件 |
| DPAPI | 每次 save 调 1 次 | 低频，无碍 |
| QtBridge 排队 | 高频事件 | `stats` 事件每轮 3+ 次 + GUI 内部 QTimer 每秒快照，双通道轻微重复 |

### 4.3 性能瓶颈结论

- **墙钟时间 90%+ 花在模型推理**。代码自身非瓶颈，但**串行轮询 + 非流式**决定了每轮 ~2 分钟的下限。
- 若需要更高吞吐（如研究长周期行为），当前架构需改造为：① 流式（SSE）边读边显；② A/B 预取并行（下一轮 A 提问与上一轮 C 评估并行）；③ max_tokens 由 4096→2048 可降延迟 30-50%（用户已接受截断风险可控）。

---

## 五、效率分析

### 5.1 代码质量度量

| 度量项 | 数值 | 评价 |
| --- | --- | --- |
| 模块数 / 行数 | 11 模块 / 4074 行（不含测试） | 单文件最大 gui.py 979 行 |
| 注释密度 | 极高（模块 docstring + 关键算法注释） | 每个私有方法有 docstring |
| 复杂循环类 | 有界（`while` 均有退出条件） | 无死循环风险 |
| 未完成标记 | 0 个 TODO/FIXME | 无半成品 |
| 异常处理 | 分级：429/5xx 重试；4xx 立即上抛；C 失败降级 | 策略正确 |
| 测试覆盖 | 93 断言（核心+头脑风暴）+ 30 GUI 断言 | 覆盖 models/memory/context/judicator/orchestrator/UI |
| 魔法数 | 少量（`1.6` 字符/token 估算、`0.25` 命中阈值、`200/20` 记忆上限） | 可集中为常量 |
| 文档 | README 205 行含架构图/测试手册 | 良好 |

### 5.2 效率问题（时间/空间/成本）

1. **response_raw 双倍存储**：`events.jsonl` 内嵌 `response_raw`（截断 20KB）+ `response_text` 全文重复，且 `log_raw_response=True` 默认开 → **日志 ≈ 2.5× 内容体积**。v1 长跑 2716 轮后 events 数百 MB 的元凶之一。建议 raw 只写 prompts 分档或不写（`response_text` 已够）。
2. **prompts 目录小文件风暴**：每调用一个 `NNNN_X_prompt.txt`，1 万轮约 2 万+ 文件，NTFS 目录项膨胀、备份慢。建议改为单个 `prompts.jsonl`。
3. **无缓存**：`chat_url` 每次计算（O(1) 可忽略）；`memory._match_topic_key` 对同一 claim 在 judge/speaker 两路径重复计算。
4. **token 估算失真**：`1.6 字符/token` 对中文接近（中文字符≈1-1.5 token），但英文/代码偏差 2-3×；统计卡显示"估算"标记已诚实，但预算裁剪基于估算可能过裁。
5. **GUI 双通道刷新**：`stats` 事件每轮 3 次 + QTimer 1 秒轮询，`_apply_stats` 全量写 8 张卡片，1 秒 3 次无谓重绘，可节流为 2s 或仅事件驱动。

---

## 六、应用场景分析

### 6.1 已覆盖场景

| 场景 | 支持度 | 典型用法 |
| --- | --- | --- |
| AI 议题对抗推演 | ✅ 完整 | 辩论模式：A 质询/B 论证/C 裁判，适合法理、伦理、技术论证预演 |
| 复杂问题头脑风暴 | ✅ 完整 | 头脑风暴模式：C 拆题 → AB 发散/挑战 → C 阶段总结，适合创意生产 |
| 无人值守长跑研究 | ✅ 完整 | 无限轮 + 自动暂停（空转保护）+ 停止/恢复 + 日志全留痕 |
| 多模型对比 | ⚠️ 部分 | A/B/C 可配不同 base_url/model，但同会话内三方固定 |
| 团队协作/多人观看 | ❌ 不支持 | 无 Web 端/分享链接，只能单机 GUI |
| 自动化触发 | ⚠️ 部分 | `--auto-start` 支持，但无 CLI 参数化会话（题目/间隔需改 config.json） |

### 6.2 场景扩展建议

1. **CLI headless 模式**：`main.py --headless --topic ... --mode brainstorm --max-turns 200`，对接定时任务/CI，跑完生成 Markdown 报告。
2. **导出分析包**：日志已含全部结构化事件，缺一个 `analyze.py` 把 events.jsonl 转成 HTML 时间线/主题漂移曲线。
3. **A/B 换人策略**：支持"每 N 轮调换 A/B 立场"（辩论模式）促进双面论证。

---

## 七、安全性分析

### 7.1 安全设计（做得好的）

| 项 | 实现 | 评价 |
| --- | --- | --- |
| 密钥存储 | Windows DPAPI（`CryptProtectData`，当前用户 scope） | ✅ 业界标准做法，绑定了 Windows 用户账户 |
| 非 Windows 降级 | `OBF1:` base64 伪混淆 | ⚠️ 非真加密，但代码有注释说明且仅 fallback |
| 配置脱敏 | config.json 只存 `sk-***` 掩码 + secrets.dat 分离 | ✅ 双文件分离设计正确 |
| 日志 Scrubbing | `_collect_secrets` → `_scrub` 全路径替换 | ✅ 覆盖 prompt 文件/events/transcript/error 四类落点 |
| 明文自检 | `verify_no_plaintext_secret` | ✅ 启动可检测配置是否泄露 |
| 会话快照 | session.json 用 to_dict(mask=True) | ✅ 密钥不落盘 |
| 网络最小化 | 仅 urllib POST 到 base_url，无其他网络行为 | ✅ 无遥测/无外链 |

### 7.2 安全弱点（按严重度）

| 级别 | 问题 | 位置 |
| --- | --- | --- |
| 中 | **GUI 测试按钮在非 Windows 平台崩溃**：`os.startfile` 仅 Windows，`_on_open_logs` 直接调用（gui.py:765），跨平台即抛 AttributeError | gui.py:760-765 |
| 中 | **extra_headers 未纳入 scrubbing**：header 中若含 token 类值（如网关 X-Api-Key），`_scrub` 只擦 config 里三个 api_key，extra_headers 值不擦 | llm_client.py:105-106 / journal.py:53-59 |
| 低 | **`load_secrets` 对损坏文件静默返回 {}**：若 secrets.dat 损坏，密钥静默丢失且无提示，用户可能误配 | config.py:133-155 |
| 低 | **headless/日志目录无权限校验**：session_dir.mkdir 失败会抛 OSError 冒泡到 GUI（_on_start 无 try），异常未翻译 | journal.py:46 |
| 低 | **`secrets.dat` 文件权限**：DPAPI 加密但文件 ACL 默认继承，同机其他管理员用户可读 blob（加密本身保护内容，风险很低） | config.py:127 |
| 低 | **导出路径无校验**：`export_transcript` 接受任意目标路径，可覆盖用户指定文件 | journal.py:278-283 |

### 7.3 安全结论

核心资产（API Key）保护是**本机单用户场景下可靠的**：DPAPI + 掩码 + scrub + 自检四道防线，已远超同类工具。弱点集中在**跨平台边界（os.startfile）与 extra_headers 遗漏**，均为低成本可修项。

---

## 八、可扩展性分析

### 8.1 扩展点盘点

| 扩展方向 | 现状 | 改动量 | 说明 |
| --- | --- | --- | --- |
| 新增第四角色 D | 字典驱动 | **极小** | `Speaker` 枚举 + `SpeakerConfig` + `SpeakerRole._SCHEMA` + stats 加字段，全局无硬编码分支（除 _invoke 双客户端） |
| 新增运行模式 | `DebateMode` + `SpeakerRole` + prompt 模板 | 中 | 只需加模式枚举值 + 各方法 if 分支（judicator 两套 prompt 已示范） |
| 换模型后端 | OpenAI 兼容协议 | 零 | base_url 指向任意兼容网关；若协议不同仅改 llm_client 一层 |
| 加记忆层 | `memory.py` 导入新类即可 | 小 | 视图构造集中在 memory_for_judge/speaker 两函数 |
| 加事件类型 | `_on_event` 加 elif | 小 | 事件契约字符串宽松，向前兼容 |
| 分布式/多进程 | 无设计 | 大 | stats/journal/context 均线程级，需重构为进程级 |
| 流式输出 | 改造 chat() | 中 | 仅 llm_client + GUI 渲染受影响，编排/记忆/日志不变 |

### 8.2 扩展性缺陷

1. **`_invoke` 双客户端耦合**：`self.client_a / self.client_b` 硬编码两句判断（orchestrator.py:543），若加 D 角色需改成 `self._clients[speaker]` 字典。
2. **C 与 A/B 客户端分离**：C 在 judicator 内自建 client，A/B 在 orchestrator 内，未来共享请求级中间件（计费/限流）需收敛。
3. **无插件/回调扩展点**：事件流是唯一扩展点；若想加"每轮后执行 webhook"需改 orchestrator 主循环。

---

## 九、通用性分析

### 9.1 环境依赖矩阵

| 依赖 | 类型 | 通用性评价 |
| --- | --- | --- |
| Python 3.9-3.12（3.13/3.14 显式拦截） | 解释器 | ✅ 合理，PySide6 兼容区间 |
| PySide6 6.12 | GUI | ⚠️ 仅 GUI 需要；headless 可去（但代码未做条件导入） |
| Windows | 密钥 DPAPI + os.startfile | ⚠️ 核心功能在 Windows 完整，macOS/Linux 密钥降级为弱混淆 |
| 本地 OpenAI 兼容网关（8788） | 模型通道 | ⚠️ 依赖本地网关，换公有云只需改 base_url+key |
| 中文字符集 | 主题键 bigram / 停用词表 | ⚠️ **强中文**：英文主题 `_extract_topic_keys` 直接返回 text[:6]（无英文分词），`_overlap` 子串逻辑也偏中文 |

### 9.2 通用性结论

- **中文场景通用性 A**：词法（bigram 主题键、停用词、摘要关键词）完全按中文设计，中文环境是它的主场。
- **跨平台 B-**：密钥安全在非 Windows 降级明显，GUI 打开日志目录直接崩；若需跨平台，建议 `keyring` 库 + `QDesktopServices.openUrl`。
- **模型供应商 C+**：绑定 OpenAI 兼容协议 + 本地网关，换供应商要处理：协议差异（如 Google 的 `generateContent`）、推理字段差异（reasoning_tokens 解析仅一种）。

---

## 十、界面显示分析

### 10.1 界面结构（与 README ASCII 图一致）

```
┌──────────────────────────────────────────────────────────────┐
│ 运行指标条（8 卡片 + 估算注记）—— 状态/时长/轮次/C次数/A·B·C tokens/合计 │
├───────────────────────────────┬──────────────────────────────┤
│ 主题标签 + 自动滚动勾选        │ ▣ 标签页：发散方A/挑战方B/引导者C │
│ ┌───────────────────────────┐ │ ▣ 辩题+运行设置（模式/窗口/预算/  │
│ │ 对话流（A蓝/B绿/C紫卡片）  │ │   C间隔/回锚/摘要/停止/重试/开关）│
│ ├───────────────────────────┤ │ 保存/加载/复制A→B→C/打开日志    │
│ │ C 角色输出面板（判定配色）  │ │                              │
│ └───────────────────────────┘ │                              │
├───────────────────────────────┴──────────────────────────────┤
│ [开始][暂停][停止] [导出][清空]            日志路径            │
└──────────────────────────────────────────────────────────────┘
```

### 10.2 界面优点

1. **信息密度合理**：8 张统计卡一次看完全运行状态（含 C token 与评估次数），失败/中断/估算注记不占卡片位。
2. **视觉编码统一**：A 蓝 / B 绿 / C 紫三色 + 背景浅色气泡 + 状态色（绿=无题/琥珀=漂移/红=离题/错误），一眼分清角色与风险。
3. **模式敏感文案**：同一定制面板随模式切换「提问方/发散方」「评估方/引导者」，标签与提示词 placeholder 同步（`_apply_mode_ui`）。
4. **运行中热更新反馈**：SpinBox 变化即生效并回写（`_on_hot_update_*`），状态栏即时提示。
5. **HTML 注入防护**：`_esc()` 转义 `& < >` 三字符，模型输出中的 HTML 不会注入界面（XSS 面收口）。
6. **监视面板分层**：判定→证据→矛盾→评估→提醒→记忆更新 6 段结构化渲染，chronological 滚动。

### 10.3 界面缺陷

1. **无图表**：tokens 趋势/轮次速度/评估判定分布均无可视化，只有卡片数字——长跑 1000 轮时"漂移频率上升"这类信号肉眼抓不到。
2. **无高 DPI 标定**：固定 1500×960 + 无 `QApplication.setHighDpiScaleFactorRoundingPolicy`，4K 屏偏小、150% 缩放可能模糊。
3. **无暗色主题**：样式表硬编码浅色，深夜长跑刺眼；PySide6 可用 palette 切换。
4. **无消息检索/过滤**：几千轮后对话区无法搜索关键词、按角色过滤。
5. **C 面板无折叠**：300+ 轮 C 监察记录全部堆叠，无法收起历史只看最新。
6. **无导出格式选择**：只能导出 Markdown/文本，无 JSON/HTML 选项。

---

## 十一、优化建议清单（按优先级）

### P0 · 建议立即修复（低风险高收益）

| # | 优化项 | 位置 | 收益 |
| --- | --- | --- | --- |
| 1 | **extra_headers 纳入脱敏**：`_collect_secrets` 遍历 `cfg.extra_headers` 值一并 scrub | journal.py:53-59 | 消除网关自定义头泄露面 |
| 2 | **_on_open_logs 跨平台**：`sys.platform=="win32"` 用 `os.startfile`，否则 `QDesktopServices.openUrl` | gui.py:760-765 | 修复 macOS/Linux 崩溃 |
| 3 | **session_dir.mkdir 失败捕获**：GUI `_on_start` 包 try 并翻译错误 | gui.py:618 / journal.py:46 | 权限错误不再裸抛 |
| 4 | **secrets.dat 损坏提示**：`load_secrets` 检测 DPAPI/JSON 双失败时打印警告（headless）或状态栏提示 | config.py:133-155 | 避免静默丢密钥 |

### P1 · 性能与空间（强烈建议）

| # | 优化项 | 位置 | 预期收益 |
| --- | --- | --- | --- |
| 5 | **events.jsonl 去重 response_raw**：llm_call 只保留 `response_text` + 摘要字段，raw 改存 prompts 目录（或默认关闭 `log_raw_response`） | journal.py:130-155 / models.py:390 | 日志体积 ↓~60%，1 万轮省数百 MB |
| 6 | **prompts 分档合并为 prompts.jsonl**（或按 100 轮滚动分片） | journal.py:118 | 小文件数 ↓99%，备份加速 |
| 7 | **max_tokens 4096→2048（A/B）** + `context_budget` 由 28 万→18 万 | config.json | 单轮延迟 ↓30-50%（用户已确认可接受截断风险） |
| 8 | **GUI 统计节流**：统计刷新间隔 1s→2s，事件 `stats` 触发限制 1 次/轮 | gui.py:256-259 / orchestrator.py:416 | 减少无谓重绘 |
| 9 | **budgeted_slice 增量字符数**：维护 `_chars_cache`，append_turn 时增量更新 | context.py:58-60,122-149 | 窗口大时 O(k)→O(1) |

### P2 · 架构与体验（中期）

| # | 优化项 | 位置 | 说明 |
| --- | --- | --- | --- |
| 10 | **收敛状态双写**：删除 `window_turns` 冗余字段，统一读 `_window_turns` | context.py:31-38 | 消除漂移隐患 |
| 11 | **热更新落盘**：update_* 时同步写 config.json（save_config） | orchestrator.py:167-200 | 重启保留运行期调整 |
| 12 | **CLI headless 入口**：`--headless --topic --mode --max-turns --export-md` | 新增 cli.py | 场景 6.2.1 |
| 13 | **analyze.py 导出工具**：events.jsonl → HTML 时间线/漂移曲线/令牌趋势 | 新增文件 | 场景 6.2.2 |
| 14 | **流式输出**：llm_client 增 SSE 分支（stream=True + 增量 emit） | llm_client.py:111-264 | GUI 每轮首字延迟 ↓至秒级 |
| 15 | **C 评估与 B 回答并行**（judge_interval 轮：B 返回后不等 C 即开始下轮 A，C 结果延迟注入） | orchestrator.py:346-419 | 吞吐 ↑~30% |

### P3 · 扩展与通用性（按需）

| # | 优化项 | 位置 | 说明 |
| --- | --- | --- | --- |
| 16 | 第四角色 D 就绪化：`_invoke` 改 `self._clients[speaker]` 字典 | orchestrator.py:543 | 让"支持 D"从隐性变显性 |
| 17 | keyring 替代 DPAPI fallback（跨平台真加密） | config.py:36-108 | macOS/Linux 密钥安全 |
| 18 | 英文主题支持：`_extract_topic_keys` 增加英文分词回退（words 而非 bigram） | memory.py:149-171 | 通用性扩展 |
| 19 | 聊天气泡检索/过滤框 + C 面板折叠 | gui.py | 长跑体验 |
| 20 | 暗色主题 + 高 DPI 适配 | gui.py STYLE | 可读性 |

---

## 十二、九维评分汇总

| 维度 | 分数(10) | 关键扣分项 |
| --- | --- | --- |
| 架构 | 8.5 | 状态双写、编排层过胖、热更新不落盘 |
| 功能 | 9.5 | 穷竭停机缺失、边界摘要真空 |
| 性能 | 7.0 | 串行+非流式、日志双倍存储拖累长跑 |
| 效率 | 7.0 | 26KB 单行事件、小文件风暴、估算失真 |
| 应用场景 | 8.5 | 无 headless CLI、无导出分析链 |
| 安全性 | 8.5 | extra_headers 漏 scrub、跨平台密钥降级 |
| 可扩展性 | 8.5 | 客户端字典化未完成、扩展点仅事件流 |
| 通用性 | 7.0 | 强中文绑定、Windows 绑定、网关绑定 |
| 界面显示 | 8.5 | 无图表/检索/主题/高DPI |
| **加权综合** | **8.2 / 10（A-）** | — |

**结论**：v2 作为单机研究工具已达生产可用级。架构层面的"可追溯性、可降级性、线程安全"三原则贯彻透彻，93+30 项自动化测试证明工程质量扎实。若执行 P0+P1 的 9 项优化（预计 1-2 个工作日），综合评级可升 A+；P2 的 6 项（约 3-5 个工作日）可使其从"工具"升级为"产品"。

---

*报告生成：2026-11-30 · 基于源码精读 + 运行时日志取证 · 无外部依赖主观成分*

---

## 附录 A：优化实施记录（2026-11-30 已落地）

用户确认实施范围：**P0（排除跨平台） + P1（排除 max_tokens 下调） + P2 全部**。

| 编号 | 项目 | 状态 | 变更点 |
| --- | --- | --- | --- |
| P0-1 | extra_headers 纳入脱敏 | ✅ | journal.py `_collect_secrets` 遍历三方 extra_headers 值（过滤 User-Agent/Content-Type 等白名单） |
| P0-3 | 日志目录创建失败友好化 | ✅ | orchestrator 包装 OSError 为可读信息，gui `_on_start` 弹 critical 而非裸回溯 |
| P0-4 | secrets.dat 损坏提示 | ✅ | config.py `load_secrets`：DPAPI 解密失败 / JSON 非法时打印警告 + 修复指引 |
| P1-5 | events 去重 response_raw | ✅ | llm_call 事件不再内嵌 response_raw，改 `response_raw_saved/bytes` 标记；完整 raw 入 prompts.jsonl |
| P1-6 | prompts 合并 prompts.jsonl | ✅ | 单文件 JSONL 替代每调用一个小 txt（小文件数 ↓99%） |
| P1-8 | GUI 统计节流 | ✅ | QTimer 1s→2s |
| P1-9 | budgeted_slice 线性化 | ✅ | `_chars_cache` 增量字符缓存，预算裁剪 O(k²)→O(k) |
| P2-10 | 状态单写 | ✅ | `window_turns/_window_turns` 双写收敛为 property 只读视图，唯一真源 `_window_turns` |
| P2-11 | 热更新落盘 | ✅ | 5 个 update_* 方法统一走 `_persist_config()`（include_secrets=False） |
| P2-12 | CLI headless 入口 | ✅ | 新增 `cli.py`：--topic/--mode/--max-turns/--judge-interval/--window/--budget/--memory/--export-md/--quiet；看门狗线程达轮数自动优雅停止 |
| P2-13 | analyze.py 日志分析 | ✅ | 新增 `analyze.py`：token/延迟/按发言方/漂移占比/逻辑冲突/记忆统计，Markdown 或 --json 输出 |
| P2-14 | SSE 流式能力 | ✅ | llm_client 新增 `chat_stream()`：SSE 解析 + on_delta 增量回调 + usage/finish_reason；GUI/编排默认仍非流式（增量能力，测试 smoke_sse.py PASS） |
| P2-15 | C 评估与 B 并行 | ✅ | `_judge_if_due` 异步线程启动 C；`_run_loop` 每轮开头收敛；run_synchronously/_run_loop 结尾 join 保证同步语义 |
| P2-16 | 客户端字典化 | ✅ | `_clients[Speaker]` 字典 + `_resolve_client`（兼容测试直接替换 client_a/client_b） |

**排除项**：P0-2（跨平台 open_logs，用户明确不需要）；P1-7（max_tokens 下调，用户保留 4096 预算）。

### 回归验证

- 编译：13 个模块 py_compile 全部通过 ✅
- 单元测试：`test_v2_core.py` **56/56**（原 55 + 新 prompts.jsonl 断言）、`test_v2_brainstorm.py` **38/38**、`check_gui_offscreen.py` **30/30** ✅
- SSE 冒烟：`smoke_sse.py` PASS（增量回调 + usage 解析）✅
- CLI 端到端 mock：127 轮/128 次 C 评估/1s 完成/导出 Markdown 含主题 ✅
- analyze.py 对真实会话：token 分发言方统计正确（A 144,476 / B 122,128 / C 52,955）✅
- config.json 未污染（git 确认干净）✅

### 遗留说明

- 正在运行的 v2 会话（09:51 启动）在 11:06 被外部终止（进程消失，events 无 session_end/fatal_error），与本次代码改动无关（旧进程运行旧字节码）；v1 会话（15844/19152）不受影响持续运行。
- prompts/ 旧分档目录保留兼容读取（`prompt_file_count` 兼容计数）；新会话只写 prompts.jsonl。
