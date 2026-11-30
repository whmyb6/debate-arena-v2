"""GUI 离屏功能测试：验证 v2 GUI 启动、模式切换、配置收集、状态面板。

用法（项目 venv）：
    .venv/Scripts/python.exe tests/check_gui_offscreen.py
"""
import os
import sys
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from gui import MainWindow  # noqa: E402
from models import DebateMode, SpeakerRole  # noqa: E402

results = []


def check(name, cond, detail=""):
    mark = "✔" if cond else "✘"
    results.append((cond, name, detail))
    print(f"[{mark}] {name} {('— ' + detail) if detail else ''}")


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    win = MainWindow()
    win.show()

    # 1. 启动后基础状态
    check("窗口创建并显示", win.isVisible())
    check("主题已预填", "如何让AI像哲学家一样" in win.topic.toPlainText())
    check("默认模式为头脑风暴", win.mode_select.currentData() == DebateMode.BRAINSTORM.value)

    # 2. 模式切换
    idx_debate = win.mode_select.findData(DebateMode.DEBATE.value)
    win.mode_select.setCurrentIndex(idx_debate)
    win._on_mode_changed(idx_debate)
    check("切换到辩论模式", win.mode_select.currentData() == DebateMode.DEBATE.value)
    check(
        "辩论模式角色标题(A=提问方)",
        "提问方" in win.panel_a.title(),
        win.panel_a.title(),
    )

    idx_bs = win.mode_select.findData(DebateMode.BRAINSTORM.value)
    win.mode_select.setCurrentIndex(idx_bs)
    win._on_mode_changed(idx_bs)
    check("切回头脑风暴模式", win.mode_select.currentData() == DebateMode.BRAINSTORM.value)
    check(
        "头脑风暴角色标题(A=发散方)",
        "发散方" in win.panel_a.title(),
        win.panel_a.title(),
    )

    # 3. collect_config 完整性
    cfg = win.collect_config()
    check("collect_config 模式正确", cfg.mode is DebateMode.BRAINSTORM)
    check("A label=发散方", cfg.speaker_a.label == "发散方", cfg.speaker_a.label)
    check("B label=挑战方", cfg.speaker_b.label == "挑战方", cfg.speaker_b.label)
    check("C label=引导者", cfg.speaker_c.label == "引导者", cfg.speaker_c.label)
    check("题目正确", cfg.topic == win.topic.toPlainText().strip())
    check(
        "A 模型非空",
        bool(cfg.speaker_a.model.strip()),
        cfg.speaker_a.model,
    )
    check(
        "B 模型非空",
        bool(cfg.speaker_b.model.strip()),
        cfg.speaker_b.model,
    )
    check(
        "C 模型非空",
        bool(cfg.speaker_c.model.strip()),
        cfg.speaker_c.model,
    )
    check("window_turns=40", cfg.window_turns == 40, str(cfg.window_turns))
    check("context_budget>0", cfg.context_budget_chars > 0, str(cfg.context_budget_chars))
    check("judge_interval=3", cfg.judge_interval == 3, str(cfg.judge_interval))
    check("memory_enabled", cfg.memory_enabled is True)
    check("c_anchor_enabled", cfg.c_anchor_enabled is True)

    # 4. _validate 通过（返回空字符串=通过）
    err = win._validate(cfg)
    check("配置校验通过", err == "", str(err) if err else "")

    # 5. 状态卡片存在
    check("卡片: 状态", win.card_status is not None)
    check("卡片: 轮次", win.card_turns is not None)
    check("卡片: 耗时", win.card_elapsed is not None)
    check("卡片: 总量token", win.card_total_tokens is not None)

    # 6. 按钮存在
    for btn_name, expected in [
        ("btn_start", True),
        ("btn_stop", True),
        ("btn_pause", True),
    ]:
        btn = getattr(win, btn_name, None)
        check(f"按钮 {btn_name} 存在", btn is not None)

    # 7. SpeakerRole 静态方法
    from models import Speaker
    check(
        "SpeakerRole.label(A, brainstorm)=发散方",
        SpeakerRole.label(Speaker.A, DebateMode.BRAINSTORM) == "发散方",
    )
    check(
        "SpeakerRole.label(A, debate)=提问方",
        SpeakerRole.label(Speaker.A, DebateMode.DEBATE) == "提问方",
    )

    failed = [r for r in results if not r[0]]
    print(f"\n结果：{len(results) - len(failed)} 通过 / {len(failed)} 失败")
    win.close()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
