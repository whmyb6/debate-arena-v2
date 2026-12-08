"""版本号管理（v2.x.y 语义化小版本）。

规则（用户约定）：
- y（patch）：每修改一个功能 / 修复一个 bug，y +1；
- x（minor）：每增加一个新功能，x +1（y 归零）。

当前版本：2.7.0
  - 2.7.0 本次迭代新增（x +1，多任务管理模块）：
      · 新增 manager_gui.py「子任务管理」窗口：表格一览任务名/主题/模式/状态/
        轮次/Token/PID/类型/日志目录，3 秒自动刷新；
      · 新增 task_runner.py 调度器：信号量并发控制（最大并发 1-8 可调）、
        waiting/running/finished/error/stopped 五态机、后台调度线程 5 秒轮询；
      · 子任务=独立进程 headless cli.py + 独立日志目录 runner_logs/<task_id>，
        互不干扰，支持增删（增=新增主题任务，删=优雅停止后移除）；
      · 「现有 v2 作为子任务」两种落地：① adopt_existing() 纳管正在运行的
        v2 主会话（不关闭、不重复拉起，停止时对原 PID 发终止动作）；
        ② resume_task() 把已落盘断点注册为「可恢复任务」，经 cli.py
        --resume-session <会话目录> 从 state.json 的 last_turn+1 轮无缝续跑
        （实测断点 130→131 轮恢复成功，token 15.5M→15.7M）；
      · tasks.json 持久化任务定义，管理器重启后任务列表不丢；
      · cli.py 新增 --resume-session 参数（断点恢复无头入口）与 --log-root
        独立日志目录支持。
  - 2.6.2 本次迭代修改（y +1，看门狗断点目录选择修复）：
      · latest_session_dir 改为优先选有 state.json 的可恢复会话目录；
        此前按目录 mtime 排序，启动失败留下的空壳目录会盖过真实断点，
        导致 --resume 被跳过、每次都 --auto-start 从零开新会话；
      · 实测修复后 v2 正确带 --resume 13-55-43_117 恢复（第 25 轮）。
  - 2.7.3 本次迭代修改（y +1，A3/A5/A6 架构加固）：
      · A3 state.json 分卷：超过 40 轮的历史 turns 转存 state_pages/ 分卷，
        恢复时按 index 去重合并，长期会话快照不再线性膨胀；
      · A5 orchestrator 拆包：1361 行 → orchestrator.py（1014，核心状态机）
        + orchestrator_persist.py（快照/恢复 mixin）
        + orchestrator_threads.py（后台线程 + 看门狗 mixin），净 -211 行，
        清理历史遗留的重复 _summarizer_callable；
      · A6 闭环集成测试：tests/test_e2e_loop.py 真实拉起 cli.py 子进程 +
        mock LLM 网关，验证「调度器→子进程→LLM→日志→断点恢复」全链路；
      · CLI/调度器 --config 隔离：cli.py 新增 --config；task_runner 的
        headless runner 子任务也走独立配置，多任务彻底不互踩全局 config。
  - 2.7.2 本次迭代修改（y +1，A1/A2/A4 架构加固）：
      · A2 后台线程硬超时看门狗：C 评估/摘要线程超过 480s 强制放弃等待，
        主循环不再被悬挂线程拖住（发 log 事件留痕，daemon 线程自然回收）；
      · A4 config 写入统一收敛原子化：save_config 走同目录临时文件 +
        跨进程 .config.lock（O_EXCL）+ os.replace，杜绝多进程并发写
        config.json 竞态/残片；
      · 修复 R6 残留缺口：gui _on_start 的 autosave 也遵守 --config 独立
        配置路径，子任务启动不再污染全局 config.json；
      · 修复测试断言缺陷：test_parallel_c_and_a 取「第一次 C」而非
        「最后一次 C」（judge_interval=3 + 6 轮时最后一次 C 后无 A）。
  - 2.7.1 本次迭代修改（y +1，评估后 11 项优化）：
      · Journal._recover_last_seq 改尾部逆序扫描 + events.seq 游标（O(1)）；
      · events.jsonl 超 50MB 自动轮转归档（保留 10 份）；
      · 管理器 Win32 命名互斥体单实例锁；
      · 子进程 CREATE_BREAKAWAY_FROM_JOB 防 Job Object 回收；
      · 子任务独立 config.json + --config 隔离。
  - 2.6.1 本次迭代修改（y +1，对话区文字对比度修复）：
      · A/B 正文色提亮（#8ecbff→#c4e6ff、#9ce7b5→#d2f5dd），
        深底 #0d0f12 上 WCAG 对比度 11.09:1→14.72:1（A）、13.26:1→16.31:1（B）；
      · 角色头/时间戳/轮次号同步提亮，轮次号对比度 4.17:1→6.41:1；
      · 澄清：AB 区文字此前一直在正常渲染（离屏实测内容行 436/520），
        "空白"误判源于像素分析阈值 over 180 滤掉了深色主题 157-170 亮度的文字。
  - 2.6.0 本次迭代新增（x +1，实时保存 + 断点恢复）：
      · 实时状态快照：每轮结束把 context（全量 turns/摘要块/提醒）、
        长期记忆、统计计数、运行参数原子写入会话目录 state.json；
        进程被强杀/意外退出后不丢失对话进度；
      · 断点恢复：新增 Orchestrator.resume_from_state() 从快照重建
        上下文/记忆/统计，GUI 支持 python gui.py --resume <会话目录>
        启动即恢复历史渲染并从 last_turn+1 轮自动续跑；
      · Journal(resume=True) 续写模式：不覆盖已有 transcript、
        seq 从既有事件流续号、事件流写入 resume 标记；
      · RunStats.restore / LongMemory.restore / ConversationContext
        .restore_state 全量重建支持（含调用次数/失败数、started_at
        前移模拟已运行时长）。
  - 2.5.1 本次迭代修改（y +1，2 项修复）：
      · GUI 全量渲染瀑布修复：对话区只渲染最近 24 个片段 + 300ms
        流式节流 + try/finally 冻结标志保护，压缩比 46.8x；
      · 看门狗依赖 psutil（缺失时 find_target 恒空导致无限拉起堆积）。
  - 2.5.0 本次迭代新增（x +1，并行化提速）：
      · 历史摘要后台异步化：摘要模型调用不再阻塞主循环（原在轮次边界同步插队 60-90s），
        改为独立后台线程 + 独立客户端，B 回答期间完成，主循环几乎无感知；
      · C 评估与下一轮 A 调用并行叠加（快照隔离，评估基于轮次结束瞬间的对话状态），
        每 judge_interval 轮隐藏约 1 分钟 C 耗时；
      · 会话结束/同步运行统一收敛后台摘要线程与 C 评估线程，保证同步语义与日志完整。
  - 2.4.2 本次迭代修改（y +1，2 项功能 + 1 项修复）：
      · A 正文文字改为浅蓝色，B 正文文字改为浅绿色（保留 Markdown 结构解析）；
      · 流式输出防闪动：SSE 高频 chunk 合并为 50ms 批量重渲染，渲染期间冻结视口；
      · 自动暂停恢复：系统自动暂停后每 3 分钟检测后端链接，恢复后自动继续对话。
  - 2.4.1 本次迭代修改（y +1）：
      · A/B/C 每条消息落定后显示日期时间戳（🕐 YYYY-MM-DD HH:MM:SS）；
      · 角色文字采用不同亮色（A 蓝 / B 绿 / C 金，时间戳用同系亮色）；
      · 大模型流式输出过程中滚动条自动定位到底部（新内容实时可见）。
  - 2.4.0 本次迭代新增（x +1）：
      · 主题对话界面改为黑色背景 + 亮色文字，支持 Markdown 渲染；
      · C 角色输出区改为深色暖色背景 + 浅色文字，支持 Markdown 渲染；
      · 大模型输出全部改为流式输出（A/B/C 与降级路径）；
      · 大模型设置集中到「设置」按钮窗口；
      · 新增 v2.x.y 版本号机制（本文件）。
"""

APP_NAME = "大模型对话博弈系统 v2"
# 永久守护：子任务不限轮次+进程退出自动重启续跑；修复 cli max-turns 断点秒退；进程树探测即时收敛；网关流式失败自动降级非流式  # 2026-12-03 bump
# 根治调度线程死锁：子进程输出落文件不再阻塞读管道；_run_pending 两阶段提交防并发额度泄漏；gui 活性改 psutil 进程树判定；调度心跳 10s 落盘  # 2026-12-03 bump
# 修复 GUI live_stats 原子写触发安全层删除拦截导致每2-4分钟rc=1退出循环  # 2026-12-03 bump
# 结构性改写v2.8：博弈独立运行，管理器纯控制平面(建/删/监控)，移除看门狗与永久守护  # 2026-12-03 bump
# v2.8 结构性改写：博弈系统独立运行，管理器降为纯控制平面(新建/删除/指标监控)；移除看门狗、心跳、永久守护自动重启  # 2026-12-03 bump
# 开始/暂停合并单开关按钮；修复连接测试按钮无反应；子任务表新增失败列与行高可调  # 2026-12-04 bump
# v2.10 新增「多人开发团队」模式：A=业务需求方D/B=开发工程师E/C=架构评测师F，
#   三人 D→E→F 迭代轮回、永不停止——F 每轮从架构/性能/安全/测试验证评估现实现指
#   导 D 提新需求与 E 改代码（devteam_accept_interval 门控）；开场发布技术基线；
#   记忆/上下文/GUI/CLI(devteam)/管理器新建任务模式全部接入  # 2026-12-05 bump
# 新增 tests/test_v2_devteam.py（35 断言 + pytest 4 项）  # 2026-12-05 bump
# v2.11 模型名选择器：设置窗口模型名由文本框改为「可编辑下拉框 + 刷新模型」按钮——
#   GET {base_url}/models 拉取接口下全部模型名（OpenAI 标准 / catalog 分组 /
#   entries 兜底三格式解析、保序去重），下拉选择或手工输入均可；models_url
#   规范化（/v1、/chat/completions、裸地址三形态）；刷新失败保留现有列表与
#   当前值；新增 tests/test_model_selector.py（10 项）+ 修复离屏测试过期颜色断言  # 2026-12-05 bump
# v2.12 子任务管理机制增强（用户需求：永不停止 + 删除即清理）：
#   · 永久守护重启：无限轮 permanent 子任务进程退出后自动重启续跑（原 v2.8 移除，
#     本次要求恢复），带熔断保护（60s 内连续崩溃 >5 次转 error 停手）；
#   · 取消「只停止」：永久子任务 stop_task 被拒，唯一终止途径=删除任务；
#     控制通道 stop/stop_all 也拒绝并提示改为删除；
#   · 删除连带清理：remove_task 强杀进程树后删除 runner_logs/<task_id>/
#     与 legacy/resumable 断点目录（回收站式改名+及时物理删除）；
#   · task_id 唯一化：单调计数器替代 len+1，删除后重建不撞号；
#   · 并发闸对齐：launch_independent 同样受 max_concurrent 约束（超限排队），
#     「最大并发」旋钮不再形同虚设；GUI 移除「停止选中」按钮；
#   · 新增 tests/test_task_manager_enhance.py（8 项）  # 2026-12-05 bump
# v2.13 界面全面中文化：管理器状态列/模式列显示中文（运行中/等待/已完成/失败/已停止、
#   对抗辩论/头脑风暴/多人开发团队），设置窗口标签（接口密钥/模型名/最大令牌数）、
#   统计卡片（A/B/C 令牌数/合计令牌数）、窗口标题品牌（Tri-LLM Arena → 三人博弈）、
#   CLI 日志级别显示（[警告]/[错误]）、工具/文档品牌名全部改为中文  # 2026-12-05 bump
# v2.13.1 修复子任务自动启动崩溃：v2.12 起「开始/暂停/继续」合并为单开关后，
#   gui.run_app 的 --auto-start 分支仍调用已删除的 _on_start（AttributeError 秒崩），
#   _on_start_toggle 内也残留 self._on_start() 死亡调用——子任务窗口被管理器拉起即崩，
#   跨重启恢复的永久守护因子进程秒退而循环重启。修复为统一走 _on_start_toggle  # 2026-12-05 bump
# v2.13.2 ① 设置窗口增加右侧垂直滚动条（内容整体放入 QScrollArea，底部按钮固定）；
#   ② GUI 子任务强制无限轮（_load_tasks 对 managed_by=gui 的任务自愈 max_turns→0，
#   杜绝旧数据/外部写入把任务设成有限轮导致「跑 N 轮自动停止」；
#   有限轮语义仅保留给 CLI/runner 任务）。测试 72/72 + 离屏 42/42  # 2026-12-07 bump
# v2.13.3 长期记忆系统修复（审查驱动，P0/P1）：
#   · 主题键 bigram 垃圾键过滤：_extract_topic_keys 弃用 2 字 bigram（「开发全新
#     的AI智能体应用系统」曾切出 体应/全新/发全 等碎片挤占 64 键上限、污染匹配
#     与漂移判定），改为 ≥3 字连续中文短语；register_topic_keys 拒绝 2 字键 +
#     子串去重（「分层」⊂「分层架构」只留长键）；restore 时清洗历史遗留垃圾键；
#   · 冲突解决闭环：ConflictEntry 增 resolved/resolve_turn，新增
#     mark_conflict_resolved()，C 判定修复后可标记；get_conflicts 默认过滤已解决，
#     judge/speaker 注入视图不再携带已解决冲突（同题不反复指摘）；
#   · 上下文摘要真实轮号对齐：context 增加 _turns_base（state_pages 分卷基准），
#     maybe_summarize/_build_summary_text 用真实轮号算块边界——修复长会话
#     summary_interval 停滞（turns 分卷后 only 块1 生成、后续永不滚动）；
#     恢复时从 turns_pages_last 兼容推算基准（旧快照无缝升级）；
#   · 长期记忆检查点启用：orchestrator 每轮触发 _maybe_checkpoint_async（后台线程，
#     复用 summary 独立客户端），把窗口外迭代区间压成滚动纪要写入 memory.checkpoints，
#     修复 set_checkpoint 无调用点（功能死代码）；
#   · 新增测试 4 项（bigram 过滤 / 冲突闭环 / 摘要真实轮号 / 恢复基准兼容）。
#     测试 76/76 + 离屏 42/42  # 2026-12-07 bump
# v2.13.4 修复「双击子任务产生第二个子任务」：
#   · 双击 gui/runner/resumable 任务改为 task_runner.launch_independent 复用
#     原 task_id 拉起（--resume 续跑原会话），不再 _open_v2_gui+adopt_running
#     新建 legacy- 副本 —— 消除「管理器出现两个子任务、双击原任务却创建
#     第二个任务」的缺陷；
#   · adopt_running 幂等化：同一会话（legacy-<会话名>）已纳管时只更新 pid，
#     不重复创建 adopted 任务（防历史版本双进程/双记录残留叠床架屋）；
#   · 现场收敛：单一任务单一进程写同一会话，杜绝双写 events 损坏断点。
#     测试 78/78 + 离屏 42/42  # 2026-12-08 bump
# v2.14.0 开发模式代码落盘 + 本地版本控制（新功能，x+1）：
#   · 新增 code_sink.py：解析 devteam 模式 E（开发工程师）输出中的代码块，
#     按路径标注（**修改**（`app/x/y.py`）/ #### config.py / // file: 行首注释）
#     写入会话目录 workspace/ 仓库；无定位的代码块丢弃，防正文碎片噪声；
#   · 路径安全：穿越/绝对路径/盘符/非法字符拒绝（_safe_rel_path + resolve
#     双保险），单文件 10MB / 总量 100MB / 单轮 50 文件上限；
#   · git 本地版本控制：每轮自动 git add+commit（提交信息含轮次与文件名），
#     缺失 git 时降级为只落盘不提交（journal 留痕不阻断对弈）；
#   · orchestrator 接入：B 回答后 _code_sink_after_b 解析落盘 + commit，
#     journal 记录 code_sink_files/code_sink_commit 事件，GUI 状态栏通报；
#     断点恢复复用原会话 workspace 仓库（git 历史延续）；
#   · SessionConfig 新增 code_sink_enabled / code_sink_auto_commit（GUI 设置
#     窗口开关，默认开，仅 devteam 生效）；旧快照兼容补默认值；
#   · 新增 tests/test_code_sink.py 46 项（路径识别/落盘幂等/安全/git/序列化/
#     orchestrator 接入/恢复复用），真实生产数据验证：核心文件
#     app/agents/root_cause_analyzer.py、app/memory/memory_store.py、
#     data/labeled_tickets.json、tests/*.py 全部正确落盘 + git 17 条按轮提交。
#     测试 86/86 + 离屏 42/42  # 2026-12-08 bump
# v2.14.1 子任务窗口标题增加版本号：
#   · 新增 version.task_window_title()：任务名 →「任务名 vX.Y.Z」
#     （如「开发全新的AI智能体应用系统 v2.14.0」）；
#   · task_runner._spawn_command / manager_gui._open_v2_gui 的
#     --window-title 统一走 task_window_title；双击前置 _focus_v2_window
#     的 new_title 同步带版本号——三个入口的窗口标题格式一致；
#   · 默认（非子任务）窗口标题不变（仍含品牌+版本）；
#     子任务标题无品牌前缀，管理器 PID 树匹配优先不依赖标题特征，
#     兜底匹配（含「大模型对话博弈系统/三人博弈」）仅作极端 fallback；
#   · 新增测试 2 项（spawn 命令 window-title 带版本 / helper 函数）。
#     测试 88/88 + 离屏 42/42  # 2026-12-08 bump
# v2.14.2 最大任务数（默认不限）+ 默认大模型配置模板：
#   · 管理器的「最大并发」改名「最大任务数」，语义=同时运行的任务上限，
#     默认 -1（不限，创建多少跑多少）；设为 N 时第 N+1 个任务排队等待，
#     有空位自动拉起（原默认 2 常让第三个任务莫名排队）；
#   · 默认大模型模板：首个被拉起子任务的实际 A/B/C base_url/model 被记为
#     模板（持久化 tasks.json.model_template），后续角色与新建子任务自动
#     继承——用户只需在第一个子任务填一次大模型配置，减少重复输入；
#   · 模板只继承 base_url/model，不落 api_key（防掩码污染/明文泄漏），
#     密钥继续走全局 secrets.dat DPAPI 还原；
#   · 修复 exe 打包模式 config.py ROOT 指向 _MEI 临时解压目录导致
#     load_config 返回空配置的 bug（frozen 时改走 get_data_root()）；
#   · GUI 并发旋钮范围 -1~8，-1 显示「不限」，状态栏区分语义。
#     测试 97/97 + 离屏 42/42  # 2026-12-08 bump
# v2.14.3 devteam 真实执行沙箱（exec_sandbox）：
#   · 新增 exec_sandbox.py：E 代码落盘后在 workspace 内**真实执行**
#     py_compile（本轮新 .py 语法校验）+ pytest（存在 tests/ 则运行）+
#     git（提交状态），白名单命令/工作目录限定/单命令超时(60s)/输出截断；
#   · 真实结果经 ctx.set_exec_result 注入 E 下一轮与 F 判定的 system 段
#     （【真实验证结果（执行沙箱，非模型声称）】块），E 必须基于 pytest
#     通过数/语法错误修复，不能只写「已修复」——戳破虚假证据链；
#   · 修复评估 P0：生产审计发现的残缺文件（duplicate_detector.py /
#     multi_agent_processor.py，await 在函数外）被沙箱精确捕获；
#   · SessionConfig + exec_sandbox_enabled（默认开，仅 devteam）；
#     GUI 设置窗口「执行沙箱(真跑pytest)」开关 + 事件通报；
#     resume_from_state 重建沙箱复用原 workspace。
#     测试 108/108 + 离屏 42/42  # 2026-12-08 bump
VERSION = "2.14.3"
VERSION_MAJOR, VERSION_MINOR, VERSION_PATCH = (int(p) for p in VERSION.split("."))

# --------------------------------------------------------------------------
# 多任务管理模块版本（manager_gui.py / task_runner.py 独立演进）
# 与 v2 主程序版本解耦：管理器新增/修改功能时在此 +1，不影响主程序版本。
# 规则：
#   - patch(y)：修改一个功能 / 修复一个 bug；
#   - minor(x)：新增一个功能（y 归零）。
# 当前版本 1.0.3：
#   - 1.0.3（2026-12-02，A6）：task_runner 的 headless runner 子任务也走
#     独立配置（--config 注入，与 gui 分支一致），多任务彻底不互踩全局 config；
#   - 1.0.2（2026-12-02，A1）：进程生命周期集成验证脚本
#     tools/verify_process_lifecycle.py（真实进程拉起+存活断言+单实例验证）；
#   - 1.0.1（2026-12-02，评估 R2/R3/R5/R6）：单实例锁、子进程防 Job Object 回收、
#     poll_once 状态收敛、子任务独立配置隔离；
#   - 1.0.0 初始版：多任务管理模块（manager_gui + task_runner）独立版本号，
#     tasks.json 引入 schema_version + manager_version 版本控制字段；
#     窗口标题/界面显示管理器版本。
# --------------------------------------------------------------------------
# 永久守护重启恢复逻辑（resumable 恢复通行证 + resume_task 不覆盖旧任务）  # 2026-12-03 bump
# 调度心跳 heartbeat_at 落盘 + psutil 进程树探测  # 2026-12-03 bump
# 同上(goroutine无关,manager侧无改动,版本同步)  # 2026-12-03 bump
# 新架构：reconcile_running对齐/launch_independent独立拉起/最近活跃监控列  # 2026-12-03 bump
# v1.1 管理器纯控制平面：reconcile_running 对齐、launch_independent 独立拉起、最近活跃监控列  # 2026-12-03 bump
# v1.2 外部控制通道：control.json 轮询（manager 代为拉起/停止博弈进程，进程父链在桌面侧，解决 AI 沙箱内拉起即随会话回收）；adopted legacy 任务改 --resume-session 续跑原会话  # 2026-12-03 bump
# v1.2.1 修复 legacy adopted 任务 log_dir 被污染成 runner_logs/<id> 空壳：
#   launch_independent 强制复位 logs/<会话目录> + _load_tasks 拒绝污染值 + manager 双击空壳回退  # 2026-12-03 bump
# v1.2.2 双击任务直接显示子任务窗口（不再校验目录/断点存在性，无断点则由 v2 新建）；
#   表格列宽可拖拽调整 + QSettings 持久化（重启保留）  # 2026-12-03 bump
# 子任务表新增失败次数列（A/B/C 调用失败总数），行高可拖拽调整并持久化  # 2026-12-04 bump
# v1.4 单 exe 一体化：管理器与博弈模块打包进同一个 exe（entry.py 角色分派）。
#   - 无参数启动 = 管理器；--role game + LLMA_TASK_ARGS 环境变量 = 博弈子任务
#   - PyInstaller onefile bootloader 传 ≥3 命令行参数会静默失败 → 业务参数
#     改走环境变量 LLMA_TASK_ARGS（JSON），命令行只留 --role game（2 参数）
#   - 子任务拉起 = sys.executable 自身复用，不再依赖独立「博弈系统.exe」
#   - gui.apply_cli_config 修复 DebateMode 局部作用域 UnboundLocalError
#   - _spawn_process 支持 env 透传 + WinError5 降级（去 BREAKAWAY）重试  # 2026-12-04 bump
# v1.4.1 发布前回归闭环（2026-12-04）：
#   - tools/verify_single_exe.py 一键验收单 exe 全链路（管理器窗口/双实例互斥/
#     game+env 传参/博弈多开/control 拉起子任务/窗口图标 AHash 一致性，7 项）
#   - 修复 tests/test_resume_restore.py 未注册 fixture `tmp`（pytest 收集失败），
#     断点恢复路径回归保护恢复（6/6 通过）；任务拉起不再依赖子进程 __file__ 目录  # 2026-12-04 bump
# v1.5 子任务管理机制增强（2026-12-05）：
#   - 永久守护重启：无限轮 permanent 子任务退出自动续跑 + 熔断保护；
#   - 取消「只停止」：仅删除任务才终止（control stop 拒绝）；
#   - 删除连带清理数据（runner_logs / 断点目录）；
#   - task_id 唯一化 + 并发闸对齐（launch_independent 受 max_concurrent 约束）；
#   - GUI 移除「停止选中」按钮  # 2026-12-05 bump
# v1.6 管理器界面中文化：表格状态列/模式列显示中文、列头「令牌数」、
#   状态栏通报状态/令牌中文（运行中/等待/已完成/失败/已停止）  # 2026-12-05 bump
# v1.6.1（2026-12-08，v2.14.2 管理器侧）：
#   - 「最大并发」→「最大任务数」，默认 -1（不限），QSpinBox 范围 -1~8，
#     -1 显示「不限」；状态栏按语义通报
#   - 首个子任务大模型配置记录为默认模板（tasks.json.model_template），
#     管理器恢复后模板仍在，新建子任务自动继承  # 2026-12-08 bump
MANAGER_VERSION = "1.6.1"
MANAGER_VERSION_MAJOR, MANAGER_VERSION_MINOR, MANAGER_VERSION_PATCH = (
    int(p) for p in MANAGER_VERSION.split(".")
)
#: tasks.json 持久化格式版本（数据结构变化时 +1；不兼容变更才需要迁移）
TASKS_SCHEMA_VERSION = 1


def get_data_root() -> "Path":
    """返回运行时的「数据根目录」。

    规则（exe 打包适配）：
    - 源码/venv 模式（sys.frozen=False）：数据根 = 代码目录（__file__ 的父目录）；
    - PyInstaller 打包模式（sys.frozen=True）：数据根 = **exe 所在目录**，
      而不是临时解压目录（_MEIxxxx）。这保证 runner_logs/tasks.json/日志/
      任务断点都落在 exe 旁边，用户能直接看到与管理，且 exe 可整体搬移。

    调用方（task_runner / manager_gui / gui 的资源与数据定位）统一走此函数，
    不要直接使用 __file__ 定位运行数据。
    """
    from pathlib import Path
    import sys as _sys
    if getattr(_sys, "frozen", False):
        # 打包模式：exe 所在目录（sys.executable 是 exe 绝对路径）
        return Path(_sys.executable).resolve().parent
    return Path(__file__).resolve().parent



def manager_version_string() -> str:
    """管理器版本号，形如 v1.0.0。"""
    return f"v{MANAGER_VERSION}"


def manager_full_title() -> str:
    """管理器窗口标题用：三人博弈管理器 · 多任务管理器 v1.0.0。"""
    return f"三人博弈 · 多任务管理器 {manager_version_string()}"


def task_window_title(task_name: str) -> str:
    """子任务窗口标题：任务名 + 主程序版本号。

    格式「任务名 v2.14.0」（如「开发全新的AI智能体应用系统 v2.14.0」），
    供 --window-title / 双击前置改名统一使用，保证：
    - 窗口标题一眼可辨运行的主程序版本；
    - 多个同名子任务（不同版本程序）可区分；
    - PID 精确匹配不受影响（该路径标题可任意）。

    ⚠️ 注意：子任务窗口标题不再含「大模型对话博弈系统」品牌前缀，
    管理器 _focus_v2_window 的**标题兜底**段（按品牌前缀找窗口）将无法
    识别此类窗口——但 PID 树匹配是首段且总能命中（子进程父子关系完整），
    兜底仅作极端 fallback，风险可接受。
    """
    name = (task_name or "").strip()
    if not name:
        return f"三人博弈 v{VERSION}"
    return f"{name} v{VERSION}"


def bump_manager(segment: str = "patch") -> str:
    """按规则生成下一个管理器版本号字符串（不写入本文件，仅提示）。"""
    mj, mn, pt = MANAGER_VERSION_MAJOR, MANAGER_VERSION_MINOR, MANAGER_VERSION_PATCH
    if segment == "major":
        mj, mn, pt = mj + 1, 0, 0
    elif segment == "minor":
        mn, pt = mn + 1, 0
    else:
        pt += 1
    return f"{mj}.{mn}.{pt}"


def version_string() -> str:
    """形如 v2.4.0。"""
    return f"v{VERSION}"


def full_title() -> str:
    """窗口标题用：三人博弈 v2.4.0。"""
    return f"三人博弈 {version_string()}"


def bump(segment: str = "patch") -> str:
    """按规则生成下一个版本号字符串（不写入本文件，仅提示）。

    segment: 'major' | 'minor' | 'patch'
      修改功能 -> patch(y+1)；新增功能 -> minor(x+1)；大版本 -> major。
    """
    global VERSION
    mj, mn, pt = VERSION_MAJOR, VERSION_MINOR, VERSION_PATCH
    if segment == "major":
        mj, mn, pt = mj + 1, 0, 0
    elif segment == "minor":
        mn, pt = mn + 1, 0
    else:
        pt += 1
    return f"{mj}.{mn}.{pt}"


__all__ = [
    "APP_NAME",
    "VERSION",
    "VERSION_MAJOR",
    "VERSION_MINOR",
    "VERSION_PATCH",
    "version_string",
    "full_title",
    "bump",
    "MANAGER_VERSION",
    "MANAGER_VERSION_MAJOR",
    "MANAGER_VERSION_MINOR",
    "MANAGER_VERSION_PATCH",
    "TASKS_SCHEMA_VERSION",
    "manager_version_string",
    "manager_full_title",
    "task_window_title",
    "bump_manager",
    "get_data_root",
]
