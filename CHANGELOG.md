# 更新日志（CHANGELOG）

版本规则（用户约定）：
- **x（minor）**：每增加一个功能 +1，y 归零；
- **y（patch）**：每修改/修复一个功能 +1。

---

## v2.14.3（2026-12-08）— devteam 真实执行沙箱（真跑 pytest/git）

### 背景
评估审计发现 code_sink 的 **P0 缺陷**：落盘≠可运行。生产会话中
`app/agents/duplicate_detector.py`、`app/orchestrator/multi_agent_processor.py`
是 `await` 在函数外的残缺片段（E 输出「改动片段」而非完整文件），但 D/F
只能依据 E 的「声称已实现/已测试」评估——虚假证据链无法戳破。

### 变更
- **新增 `exec_sandbox.py` 执行沙箱**：E 代码落盘 + git 提交后，在
  workspace 仓库内**真实执行**：
  - `py_compile`：本轮落盘的 .py 逐个语法校验（无 changed_files 时扫描
    全库，上限 500 个）；
  - `pytest`：存在 tests/ 时运行（固定白名单参数 `-q --no-header -p
    no:cacheprovider --maxfail=20`，不接收 E 提供的任何参数），解析
    通过/失败数；
  - `git status --short + log -1`：验证 code_sink 提交真实生效、工作区
    是否干净
- **安全设计**：命令白名单（仅上述三类）；工作目录限定 workspace 内；
  单命令超时 60s（超时 kill 进程树）；每类输出截断 4000 字符；pytest
  不安装包/不发网络请求
- **真实结果回填**：`ctx.set_exec_result()` 把沙箱摘要注入 `build_messages`
  的 system 段【真实验证结果（执行沙箱，非模型声称）】块（**仅 devteam
  模式**）——E 下一轮与 F 判定都看到 pytest 通过数/语法错误明细，E 必须
  基于事实修复，不能只写「已修复」
- **orchestrator 接入**：`_code_sink_after_b` 返回 changed_files →
  `_run_exec_sandbox` 触发验证 → journal `exec_sandbox` 事件 + GUI 状态栏
  「沙箱验证：py_compile 失败 N · pytest M通过/K失败」；异常不阻断对弈
- **配置**：`SessionConfig.exec_sandbox_enabled`（默认开，仅 devteam）；
  GUI 设置窗口「执行沙箱(真跑pytest)」开关；旧快照兼容补默认
- **断点恢复**：`resume_from_state` 重建 sandbox 复用原 workspace
- **测试**：新增 `tests/test_exec_sandbox.py` 11 项（好/坏 py 编译、pytest
  运行/跳过/失败、git 未初始化、summary 证据、禁用跳过、配置序列化与
  兼容、ctx 注入仅 devteam、orchestrator 创建）；全量 pytest 108/108 +
  离屏 42/42
- **实战验证**：在真实生产 workspace 上运行沙箱，**精确捕获**评估报告的
  2 个残缺文件（await 在函数外）→ has_failure=True → E 将被迫基于真实
  结果修复

---

## v2.14.2（2026-12-08）— 最大任务数（默认不限） + 默认大模型配置模板

### 变更
- **「最大并发」→「最大任务数」**：语义从并发上限改为同时运行的任务
  上限，**默认 -1 = 不限**（原来默认 2，第三个任务创建后莫名排队等待，
  用户需手动调大才知道原因）；设为 N 时第 N+1 个任务显示「等待」，
  有空位自动拉起
  - `TaskRunner(max_concurrent=-1)`：`-1/0/None → -1`（`_normalize_concurrent`），
    新增 `unlimited_concurrent` / `_concurrent_full()` 属性统一闸判断
  - 管理器 GUI 旋钮范围 `-1~8`，`-1` 显示「不限」，tooltip 说明排队语义；
    状态栏区分「最大任务数已设为不限（-1）/ N」
- **默认大模型配置模板**：新建第一个子任务并启动后，其实际 A/B/C 三方
  `base_url` / `model` 被记为模板（持久化到 `tasks.json.model_template`，
  管理器重启后保留）；后续角色与新建子任务自动继承该模板——
  **用户只需在第一个子任务填一次大模型配置**，其余任务零重复输入
  - `_capture_model_template`：首个被拉起子任务触发捕获；
    `_ensure_task_config` 模板存在时覆盖 A/B/C base_url/model
  - 模板**只继承 base_url/model，不落 api_key**：子任务独立 config 中
    api_key 是脱敏掩码（`***`），真实密钥统一由全局 `secrets.dat`（DPAPI）
    还原，模板若带 key 会把真实 key 覆盖成掩码或明文落盘泄漏
  - 全空配置（旧 exe 缺 config.json 的缺陷场景）不建立半成品模板
- **修复 exe 打包模式配置路径 bug**：`config.py.ROOT` 在 PyInstaller 打包后
  指向 `_MEI` 临时解压目录（无 config.json）→ `load_config()` 返回空配置 →
  子任务配置被清空；`_resolve_root()` frozen 时改走
  `version.get_data_root()`（exe 所在目录），源码模式不变
- **测试**：新增 `tests/test_v2_142.py` 9 项（默认不限 / 规整函数 / 闸边界 /
  不限模式并发拉起两个任务 / 首任务捕获 / 空配置不建模板 / 次任务继承 /
  tasks.json 持久化与恢复 / 密钥不污染）；全量 pytest 97/97 + 离屏 42/42

---

## v2.14.1（2026-12-08）— 子任务窗口标题增加版本号

### 变更
- **新增 `version.task_window_title()`**：把任务名统一构造为
  「任务名 + v版本」（如 `开发全新的AI智能体应用系统 v2.14.0`）
- **三个入口同步**：`task_runner._spawn_command` 与 `manager_gui._open_v2_gui`
  的 `--window-title` 参数、双击前置 `_focus_v2_window(new_title=...)` 全部
  走 `task_window_title`——拉起与聚焦时窗口标题格式一致
- **默认窗口标题不受影响**：非子任务启动仍为
  「大模型对话博弈系统 三人博弈 vX.Y.Z | 三人博弈 (A/B/C · 辩论/头脑风暴)」
- **兼容性说明**：子任务窗口标题不再含品牌前缀，管理器定位窗口以
  PID 树精确匹配为主（标题可任意，不受影响）；标题兜底匹配仅作极端
  fallback（多开且 PID 树断裂时）
- **测试**：新增 2 项（spawn 命令断言 window-title 带版本号 / helper
  函数格式）；全量 pytest 88/88 + 离屏 42/42

---

## v2.14.0（2026-12-08）— 开发模式代码落盘 + 本地版本控制

### 变更
- **新增 `code_sink.py` 代码落盘模块**：devteam 模式下解析 E（开发工程师）
  输出中的 Markdown 代码块，按路径标注识别目标文件并**真实写入磁盘**——
  验证：解析生产会话（20261207083756_01）E 输出，`app/agents/
  root_cause_analyzer.py`、`app/memory/memory_store.py`、`app/orchestrator/
  agentic_processor.py`、`data/labeled_tickets.json`、`scripts/*.py`、
  `tests/*.py` 等核心文件全部正确落盘（此前仅以纯文本存在于 transcript）
- **路径识别策略**（真实数据驱动，22315 个代码块分析）：
  - `**修改**（\`app/tools/circuit_breaker.py\`）` → path_hint
  - `#### config.py`（行首标题）→ title_hint
  - `// file: src/util.ts`（首行注释）→ header_hint
  - `### 配置模块` + python → 语言兜底 `配置模块.py`
  - 正文碎片抑制：`_strong_enough_hint` 要求路径含目录/反引号/行首/动作词，
    标题行强锚定行首——防 `aw.js`/`lidator.py` 式段落截断噪声（噪声率
    实测 ≤3%，全部真实文件命中）
- **路径安全**：穿越（`../`）/绝对路径（`/etc`）/Windows 盘符（`C:`）/
  非法字符（`\0`/`:`）拒绝，`_safe_rel_path` + `resolve` 双保险；单文件
  10MB、仓库总量 100MB、单轮 50 文件上限
- **git 本地版本控制**：workspace/ 即 git 仓库，每轮自动
  `git add -A && git commit`（提交信息含轮次与文件名）；缺 user.name/email
  时局部配置（不改全局）；本机无 git 时降级为只落盘不提交
- **orchestrator 接入**：`__init__` 在 devteam 模式建 CodeSink（会话目录
  workspace/）；`_run_one_turn` B 回答后调 `_code_sink_after_b` 解析落盘 +
  commit；journal 记录 `code_sink_files`/`code_sink_commit` 事件；GUI 状态栏
  通报「代码落盘（第 N 轮）：文件清单」；落盘失败不阻断对弈
- **断点恢复**：`resume_from_state` 重建 code_sink 时复用原会话 workspace
  仓库，git 历史与已落盘文件延续（不另起空仓库）
- **配置**：`SessionConfig` 新增 `code_sink_enabled`/`code_sink_auto_commit`
  （默认开，仅 devteam 生效）；设置窗口新增「代码落盘」「git自动提交」开关；
  旧 state.json 快照兼容补默认值
- **测试**：新增 `tests/test_code_sink.py` 46 项（路径识别/落盘幂等/安全
  防护/git 提交/序列化兼容/orchestrator 接入/恢复复用）；全量 pytest 86/86
  + 离屏 42/42

---

## v2.13.4（2026-12-08）— 修复双击子任务产生第二个子任务

### 变更
- **双击 gui 任务改为复用原任务拉起**：`_on_cell_double_clicked` 对
  `managed_by=gui/runner/resumable` 的任务改走 `task_runner.launch_independent`，
  以**原 task_id** 拉起 `--role game --resume` 续跑原会话——此前走
  `_open_v2_gui` + `adopt_running` 会以 `legacy-<会话名>` 创建**新的 adopted 任务**，
  导致管理器出现两个子任务、双击第一个却产生第二个子任务
- **adopt_running 幂等化**：同一会话（`legacy-<会话名>`）已纳管时只更新 pid/
  状态，不重复创建 adopted 任务（adopted/legacy 外部进程语义保留）
- **现场收敛**：修复前「两个 game 进程 resume 同一会话」双写风险已消除——
  单一任务单一进程写同一会话，断点不再被双写损坏
- **测试**：新增 2 项（adopt_running 幂等不重复建任务 / gui 双击走
  launch_independent 复用原 task_id）；全量 78/78 + 离屏 42/42

---

## v2.13.3（2026-12-07）— 长期记忆系统修复（主题键/冲突闭环/摘要滚动/检查点）

### 变更
- **主题键 bigram 垃圾键过滤**：`_extract_topic_keys` 弃用 2 字 bigram（原会把
  「开发全新的AI智能体应用系统」切出 体应/全新/发全 等无语义碎片，挤占 64 条键
  上限、污染话题匹配与漂移判定），改为提取 ≥3 字连续中文短语；`register_topic_keys`
  拒绝 2 字键并与既有键做子串去重（「分层」⊂「分层架构」只保留长键）；
  断点恢复时自动清洗历史遗留垃圾键
- **冲突解决闭环**：`ConflictEntry` 新增 `resolved`/`resolve_turn`；
  新增 `mark_conflict_resolved()`；`get_conflicts` 默认只返回未解决冲突，
  注入 judge/speaker 视图不再携带已解决项——同一问题不被反复指摘
- **上下文摘要真实轮号对齐**：`ConversationContext` 新增 `_turns_base`
  （state_pages 分卷基准轮），`maybe_summarize`/`_build_summary_text` 用真实轮号
  计算块边界——修复长会话摘要停滞（turns 移入分卷后只剩块 1、后续永不滚动）；
  旧快照从 `turns_pages_last` 兼容推算基准，无缝升级
- **长期记忆检查点启用**：每轮触发 `_maybe_checkpoint_async`（后台线程，复用摘要
  独立客户端），把窗口外迭代区间压成滚动工程纪要写入 `memory.checkpoints`——
  修复 `set_checkpoint` 无调用点的功能死代码，长会话不再只靠全量 state.json 兜底
- **测试**：新增 4 项（bigram 过滤 / 冲突闭环 / 摘要真实轮号 / 恢复基准兼容）；
  全量 76/76 + 离屏 42/42

---

## v2.13.2（2026-12-07）— 设置窗口滚动条 + GUI 子任务强制无限轮

### 变更
- **设置窗口滚动条**：内容整体放入滚动区（QScrollArea），右侧出现垂直滚动条，
  底部「保存/取消」按钮固定在窗口底部不随内容滚动；窗口收缩时设置项不再被截断
- **GUI 子任务强制无限轮**：管理器加载任务时，对 `managed_by=gui` 的任务自动
  把 `max_turns` 修正为 0（无限）——杜绝旧数据/外部写入把任务设成有限轮，
  导致「跑 N 轮后悄悄自动停止、与无限诉求冲突」；有限轮语义仅保留给 CLI 任务
- **测试**：新增 GUI 无限轮自愈测试；修正既有测试用 runner 类型表达有限轮语义；
  全量 72/72 + 离屏 42/42

---

## v2.13.1（2026-12-05）— 修复子任务自动启动崩溃

### 变更
- 修复 `--auto-start` 子任务窗口启动即崩（AttributeError：回调已删除的 `_on_start`），
  auto_start 分支统一走 `_on_start_toggle`；新增回归测试 4 项
- 跨重启恢复端到端验证通过（永久任务退出前 running → 重启后自动拉起）

---

## v2.13.0（2026-12-05）— 界面全面中文化

### 变更
- **管理器表格**：状态列显示中文（运行中 / 等待 / 已完成 / 失败 / 已停止），
  模式列显示中文（对抗辩论 / 头脑风暴 / 多人开发团队），列头「Token」→「令牌数」
- **设置窗口**：接口密钥（原 API Key）、最大令牌数（原 max_tokens）
- **统计卡片**：A/B/C 令牌数、合计令牌数（原 tokens）
- **窗口标题**：品牌名 Tri-LLM Arena → 三人博弈（主窗口 / 管理器 / 版本标题一致，
  窗口识别匹配同步更新）
- **CLI**：日志级别显示 `[警告]` / `[错误]`（原 WARNING/ERROR）
- **工具与文档**：bump_version / cleanup_sessions / desktop_bootstrap 描述与
  横幅、README 品牌名全部改为中文

---

## v2.12.0（2026-12-05）— 子任务管理机制增强：永久守护 + 删除即清理

### 需求背景
用户要求：子任务应「永不停止」（进程退出后自动重启恢复）；取消子任务的「停止」能力，
只有被管理服务删除才算终止；删除任务时相关信息一并删除。

### 变更
- **永久守护重启（跨重启恢复）**：无限轮 permanent 子任务进程退出后自动重排队拉起；
  管理器重启后从 tasks.json 恢复任务定义并**自动接续守护**（不必手动启动）；
  带熔断保护——60s 内连续退出 >5 次转 error 停手（防配置错误死循环烧 Token）。
- **取消子任务「只停止」**：`stop_task` 对永久任务返回拒绝；GUI 移除「停止选中」按钮；
  外部控制通道 `stop`/`stop_all` 同样拒绝并提示使用删除。终止任务的唯一途径 = 删除。
- **删除连带清理**：`remove_task` 强杀进程树后，连带删除 `runner_logs/<task_id>/`
  日志根、stdout.log、会话断点（legacy/resumable 的 logs/<会话>）——回收站式改名+
  物理删除，避免正在写入导致 PermissionError。
- **task_id 唯一化**：单调计数器替代原来的 `len+1`，删除任务后重建不再撞号。
- **并发闸对齐**：`launch_independent` 同样受 `max_concurrent` 约束，超限自动排队
  （原实现绕过并发闸，「最大并发」旋钮形同虚设）。
- **新增测试** `tests/test_task_manager_enhance.py`（10 项，覆盖以上全部行为）。

### 验证
- 全量 pytest **67/67 通过**（原 57 + 新 10）
- GUI 离屏冒烟 **42/42 通过**
- 单 exe 一键验收（verify_single_exe）7/7 通过
- 版本：主程序 v2.11.0 → **2.12.0**；管理器 v1.4.1 → **1.5.0**

---

## v2.5.0（2026-12-01）— 运行提速：C 评估与摘要后台异步化

### 新增（性能优化，实测提速 15~25%）
- **历史摘要后台异步化**：旧版在轮次边界（`summary_interval` 到期时）**同步**调用 C 模型
  生成窗口外摘要，单次阻塞 60~90 秒；新版改为 **独立后台线程 + 独立模型客户端**
  （模型名标记 `*(summary)`，与 C 评估共享端点但不串流），主循环继续推进下一轮，
  摘要完成后回填上下文，几乎零阻塞。
- **C 评估与下一轮 A 并行**：评估线程基于「轮次结束瞬间」的对话**快照**（`ctx.all_turns`
  副本），B 回答完成后立即发起 C 评估线程，主循环不等待、直接进入下一轮 A 调用，
  C 评估与 A 调用在时间上重叠执行，每个 `judge_interval` 周期隐藏约 1 分钟 C 耗时。
- **线程收敛统一**：`run_synchronously`（测试/脚本路径）与会话结束统一 join 后台摘要
  线程与 C 评估线程，保证同步语义、统计与日志完整。

### 工程
- `ConcurrentSummary` 并发保护：摘要线程互斥（`_summary_lock`）、块写入走 `ctx._lock`，
  C 评估 / 摘要双线程可安全共存（judge_interval 与 summary_interval 重叠时验证通过）。
- 新增专项测试 10 项：异步摘要后台化（模型回填、独立模型标记、线程收敛）、
  **C 评估与下一轮 A 并行重叠**（慢 C mock 验证时间窗重叠）、并发压力（8 轮 + 双线程共存无残留）。

---

## v2.4.2（2026-11-30）— 正文浅色 + 流式防闪动 + 自动暂停恢复

### 修改（功能优化）
- **A 正文文字改为浅蓝色（`#8ecbff`），B 正文文字改为浅绿色（`#9ce7b5`）**：
  正文文字与头部角色色区分，一眼识别发言方；块级 Markdown（标题/列表/引用/表格/代码块）
  保持引擎原样解析，内联格式（**加粗**/`代码`/*斜体*/链接）手工转换后同样着色；
- **流式输出防闪动**：SSE 高频 chunk 不再逐条重建 document，改为 **50ms 批量合并重渲染**，
  且渲染期间冻结视口（`setUpdatesEnabled(False)` + 不透明绘制），彻底消除 A/B 对话过程中的
  输出窗口闪烁。

### 新增
- **自动暂停恢复**：系统因连续失败自动暂停后，**每隔 3 分钟检测一次后端链接**
  （配置 `auto_recover_seconds`，默认 180 秒），链接恢复后**立即自动继续对话**；
  用户手动暂停不会触发自动恢复（仅自动暂停生效），`auto_recover_seconds=0` 可关闭该功能。

---

## v2.4.1（2026-11-30）— 时间戳 + 角色亮色 + 流式自动滚动

### 修改（功能优化）
- A/B/C **每条消息落定后显示日期时间戳**（`🕐 YYYY-MM-DD HH:MM:SS`）：
  提问/回答/判定完成后即可看到该条消息的生成时间；
- **角色文字采用不同亮色**：A 消息蓝色系（`#6fa8ff`），B 消息绿色系（`#6fd08a`），
  C 判定金色系（`#e0a84c`），各自时间戳用同系更亮的浅色区分；
- **流式输出过程中滚动条自动定位到底部**：大模型逐 token 输出时新内容实时可见，
  无需手动滚动；定稿/非流式渲染仍尊重「自动滚动」复选框（未勾选则保持阅读位置）。

---

## v2.4.0（2026-11-30）— 新功能

### 新增
- 引入 v2.x.y 语义化小版本号机制（`version.py`），界面/日志统一显示当前版本；
- 大模型设置集中到「设置」按钮弹出窗口（模型/接口/密钥/温度/max_tokens/超时/系统提示词）；
- A/B/C 三方与降级路径的大模型输出全部改为 **SSE 流式输出**，界面逐 token 实时渲染。

### 修改（功能优化）
- 主题对话界面：**黑色背景 + 亮色文字**，消息支持 **Markdown 渲染**（标题/粗体/列表/引用/代码块/表格）；
- C 角色输出区：**深色暖色背景 + 浅色文字**，支持 **Markdown 渲染**；
- 界面整体切换为深色主题，与对话区视觉一致。

---

## v2.3.0（2026-11-30）— 修复 GUI 配置覆盖

- 修复：GUI 启动时 `collect_config` 用默认值覆盖磁盘已配置的
  `max_context_chars` 等进阶字段（继承磁盘配置 + panel 合并进阶字段）。

## v2.2.0（2026-11-30）— 502 网关超时专项修复

- 修复：B 角色 `max_context_chars=24000` 角色级上下文预算（prompt 65K→23.7K）；
- 新增：B 失败自动降级 auto 模型顶一轮（`b_fallback_enabled`）；
- 修复：重试过程落盘 `llm_retry` 事件；
- 修改：三方 timeout 300s→165s（错开网关 180s 硬断）；
- 新增：记忆注入字符预算（`memory_budget_chars=6000`）。

## v2.1.0（2026-11-29）— 头脑风暴模式

- 新增：头脑风暴运行模式（A 发散 / B 挑战 / C 引导出题+纠偏+总结）。

## v2.0.0（2026-11-27）— 三方对弈

- 新增：评估方/引导者 **C**（独立模型配置、离题判定、逻辑一致性分析、推理链评估、长期记忆反馈）；
- 新增：长期记忆（`memory.py`）、C 监察面板、看门狗守护。

## v2 主程序 2.7.0 → 2.7.1（2026-12-02）— 修改/修复（patch）

- R1+R7 Journal 尾部扫描/O(1)游标/日志轮转 + R3 防Job回收 + R5 状态收敛 + R6 会话配置隔离

## 管理器 1.0.0 → 1.0.1（2026-12-02）— 修改/修复（patch）

- R2 单实例锁 + R3 防回收 + R5 poll_once 收敛 + R6 子任务独立配置

## v2 主程序 2.7.1 → 2.7.2（2026-12-02）— 修改/修复（patch）

- A2 后台线程硬超时看门狗(480s) + A4 config 原子写跨进程锁

## 管理器 1.0.1 → 1.0.2（2026-12-02）— 修改/修复（patch）

- A1 进程生命周期集成验证脚本

## v2 主程序 2.7.2 → 2.7.3（2026-12-02）— 修改/修复（patch）

- A3 state.json分卷 + A5 orchestrator拆包 + A6闭环集成测试 + CLI/调度器--config隔离

## 管理器 1.0.2 → 1.0.3（2026-12-02）— 修改/修复（patch）

- task_runner runner分支也走独立配置(--config)

## v2 主程序 2.7.3 → 2.7.4（2026-12-03）— 修改/修复（patch）

- 永久守护：子任务不限轮次+进程退出自动重启续跑；修复 cli max-turns 断点秒退；进程树探测即时收敛；网关流式失败自动降级非流式

## 管理器 1.0.3 → 1.0.4（2026-12-03）— 修改/修复（patch）

- 永久守护重启恢复逻辑（resumable 恢复通行证 + resume_task 不覆盖旧任务）

## v2 主程序 2.7.4 → 2.7.5（2026-12-03）— 修改/修复（patch）

- 根治调度线程死锁：子进程输出落文件不再阻塞读管道；_run_pending 两阶段提交防并发额度泄漏；gui 活性改 psutil 进程树判定；调度心跳 10s 落盘

## 管理器 1.0.4 → 1.0.5（2026-12-03）— 修改/修复（patch）

- 调度心跳 heartbeat_at 落盘 + psutil 进程树探测

## v2 主程序 2.7.5 → 2.7.6（2026-12-03）— 修改/修复（patch）

- 修复 GUI live_stats 原子写触发安全层删除拦截导致每2-4分钟rc=1退出循环

## 管理器 1.0.5 → 1.0.6（2026-12-03）— 修改/修复（patch）

- 同上(goroutine无关,manager侧无改动,版本同步)

## v2 主程序 2.7.6 → 2.7.7（2026-12-03）— 修改/修复（patch）

- 结构性改写v2.8：博弈独立运行，管理器纯控制平面(建/删/监控)，移除看门狗与永久守护

## 管理器 1.0.6 → 1.0.7（2026-12-03）— 修改/修复（patch）

- 新架构：reconcile_running对齐/launch_independent独立拉起/最近活跃监控列

## v2 主程序 2.7.7 → 2.8.0（2026-12-03）— 新增功能（minor）

- v2.8 结构性改写：博弈系统独立运行，管理器降为纯控制平面(新建/删除/指标监控)；移除看门狗、心跳、永久守护自动重启

## 管理器 1.0.7 → 1.1.0（2026-12-03）— 新增功能（minor）

- v1.1 管理器纯控制平面：reconcile_running 对齐、launch_independent 独立拉起、最近活跃监控列

## v2 主程序 2.8.0 → 2.9.0（2026-12-04）— 新增功能（minor）

- 开始/暂停合并单开关按钮；修复连接测试按钮无反应；子任务表新增失败列与行高可调

## 管理器 1.2.2 → 1.3.0（2026-12-04）— 新增功能（minor）

- 子任务表新增失败次数列（A/B/C 调用失败总数），行高可拖拽调整并持久化
