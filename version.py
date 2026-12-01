"""版本号管理（v2.x.y 语义化小版本）。

规则（用户约定）：
- y（patch）：每修改一个功能 / 修复一个 bug，y +1；
- x（minor）：每增加一个新功能，x +1（y 归零）。

当前版本：2.6.0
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
VERSION = "2.6.0"
VERSION_MAJOR, VERSION_MINOR, VERSION_PATCH = (int(p) for p in VERSION.split("."))


def version_string() -> str:
    """形如 v2.4.0。"""
    return f"v{VERSION}"


def full_title() -> str:
    """窗口标题用：Tri-LLM Arena v2.4.0。"""
    return f"Tri-LLM Arena {version_string()}"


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
]
