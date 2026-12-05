"""CLI 无头运行入口（v2 评估 P2-12）。

⚠️ 2026-12-02 起：v2 会话启动权已收归多任务管理器（manager_gui.py / task_runner.py）。
请通过管理器窗口新增/启动子任务，或注册断点后点击「启动选中」续跑；
不要直接在命令行运行本文件拉起 v2 会话。

用途（历史）：
不打开 GUI，直接以命令行参数驱动一次辩论/头脑风暴会话，
适合定时任务、CI、脚本化批量跑题。

用法示例：
    .venv\\Scripts\\python.exe cli.py --topic "AI 是否拥有法律人格" \
        --mode debate --max-turns 20 --judge-interval 5 --export-md out.md
    .venv\\Scripts\\python.exe cli.py --topic "如何让AI像哲学家一样提问" \
        --mode brainstorm --max-turns 50 --window 40

说明：
- 复用 config.json 中已保存的三方模型配置（base_url/model/key 均读取）；
- 仅覆盖命令行给出的参数，未给出的沿用 config.json / 代码默认值；
- 会话结束后把 transcript 导出为 Markdown（--export-md 指定路径），
  并在终端打印会话摘要（轮次 / C 评估次数 / token / 记忆统计）。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import load_config  # noqa: E402
from models import DebateMode, SessionConfig  # noqa: E402


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="cli.py",
        description="大模型对话博弈系统 v2 —— 无头运行入口",
    )
    p.add_argument("--topic", default=None, help="辩题/头脑风暴主题（覆盖 config.json）")
    p.add_argument("--mode", choices=["debate", "brainstorm", "devteam"], default=None,
                   help="运行模式（默认读 config.json）")
    p.add_argument("--max-turns", type=int, default=0,
                   help="最多运行轮数（0=无限；断点恢复时以「断点前累计轮数」为基数，"
                        "0 表示永久执行，达到上限后由看门狗优雅停止）")
    p.add_argument("--judge-interval", type=int, default=None, help="C 评估间隔（轮），0=关闭")
    p.add_argument("--window", type=int, default=None, help="滑动窗口轮数")
    p.add_argument("--budget", type=int, default=None, help="上下文预算字符数，0=不启用")
    p.add_argument("--memory", dest="memory_enabled", action="store_true", default=None,
                   help="强制启用长期记忆")
    p.add_argument("--no-memory", dest="memory_enabled", action="store_false",
                   help="强制关闭长期记忆")
    p.add_argument("--export-md", default=None, help="会话结束后导出的 Markdown 路径")
    p.add_argument("--quiet", action="store_true", help="不实时打印对话内容")
    p.add_argument("--log-root", default=None,
                   help="会话日志根目录（默认 config.py 的 logs/）。多任务管理器用其为"
                        "每个子任务分配独立日志目录，避免并发写入互相干扰。")
    p.add_argument("--config", default=None,
                   help="独立配置文件路径（R6 会话隔离：子任务/测试注入专用配置，"
                        "默认读全局 config.json）。")
    p.add_argument("--resume-session", default=None,
                   help="从指定会话目录的 state.json 断点恢复（logs/<session> 目录名即可），"
                        "从 last_turn+1 轮继续。与 --topic/--mode 同时给时以断点快照为准。")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    # R6：--config 指向独立配置文件时读取它（A/B/C 密钥从全局 secrets 还原），
    # 便于子任务/集成测试注入 mock 网关等专用配置，不触碰全局 config.json。
    cfg = load_config(args.config) if args.config else load_config()
    if args.topic:
        cfg.topic = args.topic
    if args.mode:
        cfg.mode = DebateMode(args.mode)
    if args.judge_interval is not None:
        cfg.judge_interval = int(args.judge_interval)
    if args.window is not None:
        cfg.window_turns = int(args.window)
    if args.budget is not None:
        cfg.context_budget_chars = int(args.budget)
    if args.memory_enabled is not None:
        cfg.memory_enabled = args.memory_enabled

    if not cfg.topic.strip():
        print("[错误] 未指定 --topic 且 config.json 无主题。")
        return 2
    if args.resume_session and not (Path(args.resume_session) / "state.json").exists():
        print(f"[错误] --resume-session 目录无 state.json：{args.resume_session}")
        return 4
    for sp, name in ((cfg.speaker_a, "A"), (cfg.speaker_b, "B")):
        if not sp.base_url.strip() or not sp.model.strip():
            print(f"[错误] 说话方 {name} 的接口地址或模型名未配置（可在 GUI 保存后重试）。")
            return 3

    from orchestrator import Orchestrator

    lines: list[str] = []

    def on_event(event_type: str, payload: dict) -> None:
        if event_type == "message":
            if args.quiet:
                return
            speaker = payload.get("speaker", "?")
            turn = payload.get("turn", "?")
            text = str(payload.get("text", ""))
            preview = text.replace("\n", " ")[:140]
            print(f"[{speaker} 第{turn}轮] {preview}")
        elif event_type == "judge":
            verdict = payload.get("verdict_label", payload.get("verdict", "?"))
            print(f"[C 评估 第{payload.get('turn','?')}轮] 判定：{verdict}"
                  f"；{str(payload.get('reminder',''))[:80]}")
        elif event_type == "log":
            msg = str(payload.get("message", ""))
            lines.append(f"[系统] {msg}")
            if payload.get("level") in ("warning", "error"):
                _lvl = "警告" if payload.get("level") == "warning" else "错误"
                print(f"[{_lvl}] {msg}")
        elif event_type == "finished":
            lines.append(
                f"[完成] 共 {payload.get('turns', 0)} 轮，"
                f"C 评估 {payload.get('judgements', 0)} 次，"
                f"记忆 {payload.get('memory', {}).get('arguments', 0)} 论点。"
            )

    log_root_path = Path(args.log_root).resolve() if args.log_root else None
    if args.resume_session:
        # 断点恢复：以快照为准续跑原会话（Orchestrator 内部会把配置文件里的
        # secret 用磁盘 config 覆盖，保证调用不被网关拒绝）
        resume_dir = Path(args.resume_session).resolve()
        orch = Orchestrator.resume_from_state(
            resume_dir, config=cfg, on_event=on_event, log_root=log_root_path,
        )
        print(f"会话恢复：{cfg.mode.label}模式 · 从断点 {resume_dir.name} 继续")
    else:
        orch = Orchestrator(cfg, on_event=on_event, log_root=log_root_path)
        print(f"会话启动：{cfg.mode.label}模式 · 主题：{cfg.topic[:60]}")
    print(f"日志目录：{orch.session_dir}")
    orch.start()

    started = time.time()

    def _turn_limit_watchdog(limit: int) -> None:
        """再跑 limit 轮后优雅停止会话（Orchestrator 本身是无限对弈）。

        --max-turns 语义为「新增轮数」（增量），与断点恢复时的历史累计轮次无关：
        base = 启动时已完成的轮数（新会话 0 / 断点恢复 = 断点轮次）。
        """
        base = orch.stats.turns_completed
        target = base + limit
        while orch.is_running:
            if orch.stats.turns_completed >= target:
                orch.stop(immediate=False)
                return
            if orch.state.value in ("STOPPED", "ERROR"):
                return
            time.sleep(0.5)

    import threading as _th
    watchdog: _th.Thread | None = None
    if args.max_turns and args.max_turns > 0:
        watchdog = _th.Thread(
            target=_turn_limit_watchdog, args=(int(args.max_turns),),
            name="cli-max-turns-watchdog", daemon=True,
        )
        watchdog.start()

    try:
        # 无 GUI 事件循环：轮询线程状态
        while orch.is_running:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[中断] 正在停止会话…")
        orch.stop(immediate=True)
        orch.join(timeout=5.0)
    if watchdog is not None:
        watchdog.join(timeout=2.0)

    elapsed = time.time() - started
    snap = orch.stats.snapshot()
    mem = orch.memory.stats()

    print("\n===== 会话摘要 =====")
    print(f"运行时长：{snap['elapsed']}（墙钟 {elapsed:.0f}s）")
    print(f"完成轮次：{snap['turns_completed']}　失败：{snap['turns_failed']}"
          f"　中断：{snap['turns_interrupted']}")
    print(f"C 评估次数:{snap['judgements']}　总 token:{snap['total_tokens']:,}"
          f"（A {snap['a_tokens']:,} / B {snap['b_tokens']:,} / C {snap['c_tokens']:,}）")
    print(f"记忆：论点 {mem['arguments']} / 共识 {mem['consensus']}"
          f" / 冲突 {mem['conflicts']} / 检查点 {mem['checkpoints']}")
    print(f"日志目录：{orch.session_dir}")

    if args.export_md:
        target = Path(args.export_md)
        try:
            orch.journal.export_transcript(target)
            print(f"已导出对话记录：{target}")
        except OSError as exc:
            print(f"[错误] 导出失败：{exc}")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
