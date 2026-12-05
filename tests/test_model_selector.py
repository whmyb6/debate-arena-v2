"""模型选择器测试：下拉列表 + 刷新模型（v2.11.0）。

覆盖：
- SpeakerConfig.models_url 三种形态规范化；
- LlmClient.list_models 解析 OpenAI 标准格式 / catalog 分组格式（含异常路径）；
- gui.SpeakerPanel 的 model 为可编辑 QComboBox、load/dump 往返、
  _apply_models 填充保留当前值（GUI 用 QT_QPA_PLATFORM=offscreen）。

运行：.venv/Scripts/python.exe -m pytest tests/test_model_selector.py -v
"""

from __future__ import annotations

import json
import os
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from models import Speaker, SpeakerConfig  # noqa: E402


# --------------------------------------------------------------------------
# models_url
# --------------------------------------------------------------------------

def test_models_url_three_forms() -> None:
    assert SpeakerConfig(base_url="http://x/v1").models_url == "http://x/v1/models"
    assert (
        SpeakerConfig(base_url="http://x/v1/chat/completions").models_url
        == "http://x/v1/models"
    )
    assert SpeakerConfig(base_url="http://x").models_url == "http://x/v1/models"
    assert SpeakerConfig(base_url="").models_url == ""


# --------------------------------------------------------------------------
# list_models 解析（不依赖真实网络，直接打桩 urllib）
# --------------------------------------------------------------------------

class _FakeResp:
    def __init__(self, payload: Any) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def _patch_urlopen(payload: Any, monkeypatch: Any) -> None:
    import urllib.request

    def _fake_urlopen(req: Any, timeout: float | None = None) -> _FakeResp:
        return _FakeResp(payload)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)


def test_list_models_openai_standard(monkeypatch: Any) -> None:
    from llm_client import LlmClient

    payload = {
        "object": "list",
        "data": [{"id": "gpt-4o"}, {"id": "gpt-4o-mini"}, {"id": "auto"}],
    }
    _patch_urlopen(payload, monkeypatch)
    ok, ids, err = LlmClient(SpeakerConfig(base_url="http://x/v1")).list_models()
    assert ok, err
    assert ids == ["gpt-4o", "gpt-4o-mini", "auto"]


def test_list_models_catalog_groups(monkeypatch: Any) -> None:
    from llm_client import LlmClient

    payload = {
        "object": "catalog",
        "groups": [
            {
                "provider_id": "mw-auto",
                "models": [{"id": "auto", "full_id": "mw-auto/auto"}],
            },
            {
                "provider_id": "moma-coding-auto",
                "models": [{"id": "moma/coding-auto", "full_id": "moma-coding-auto/moma/coding-auto"}],
            },
        ],
    }
    _patch_urlopen(payload, monkeypatch)
    ok, ids, err = LlmClient(SpeakerConfig(base_url="http://x/v1")).list_models()
    assert ok, err
    assert ids == [
        "mw-auto/auto",
        "moma-coding-auto/moma/coding-auto",
    ]


def test_list_models_dedupe_and_entries_fallback(monkeypatch: Any) -> None:
    from llm_client import LlmClient

    payload = {
        "entries": [
            {"id": "mw-auto/auto"},
            {"id": "mw-auto/auto"},  # 重复应去重
            {"id": "auto"},
        ]
    }
    _patch_urlopen(payload, monkeypatch)
    ok, ids, err = LlmClient(SpeakerConfig(base_url="http://x/v1")).list_models()
    assert ok, err
    assert ids == ["mw-auto/auto", "auto"]


def test_list_models_unparseable(monkeypatch: Any) -> None:
    from llm_client import LlmClient

    _patch_urlopen({"foo": "bar"}, monkeypatch)
    ok, ids, err = LlmClient(SpeakerConfig(base_url="http://x/v1")).list_models()
    assert not ok
    assert ids == []
    assert "未解析到任何模型" in err


def test_list_models_no_base_url() -> None:
    from llm_client import LlmClient

    ok, ids, err = LlmClient(SpeakerConfig()).list_models()
    assert not ok
    assert err


# --------------------------------------------------------------------------
# GUI SpeakerPanel 控件形态
# --------------------------------------------------------------------------

def test_speaker_panel_model_is_editable_combo() -> None:
    from PySide6.QtWidgets import QApplication, QComboBox

    from gui import SpeakerPanel

    app = QApplication.instance() or QApplication([])
    panel = SpeakerPanel(Speaker.A)
    assert isinstance(panel.model, QComboBox)
    assert panel.model.isEditable()
    assert panel.btn_refresh_models is not None


def test_speaker_panel_load_dump_roundtrip() -> None:
    from PySide6.QtWidgets import QApplication

    from gui import SpeakerPanel

    app = QApplication.instance() or QApplication([])
    panel = SpeakerPanel(Speaker.A)
    cfg = SpeakerConfig(base_url="http://x/v1", model="手输模型名")
    panel.load(cfg)
    assert panel.model.currentText() == "手输模型名"
    dumped = panel.dump()
    assert dumped.base_url == "http://x/v1"
    assert dumped.model == "手输模型名"


def test_speaker_panel_apply_models_keeps_current() -> None:
    from PySide6.QtWidgets import QApplication

    from gui import SpeakerPanel

    app = QApplication.instance() or QApplication([])
    panel = SpeakerPanel(Speaker.A)
    panel._apply_models(True, ["a-model", "b-model", "c-model"], "")
    assert panel.model.count() == 3
    # 预设当前值后，再刷新不应把它冲掉
    panel.load(SpeakerConfig(base_url="http://x/v1", model="b-model"))
    assert panel.model.currentText() == "b-model"
    panel._apply_models(True, ["a-model", "b-model", "new-model"], "")
    assert panel.model.currentText() == "b-model"
    # 手工输入不在列表中的值，刷新后保留
    panel.load(SpeakerConfig(base_url="http://x/v1", model="手输值"))
    panel._apply_models(True, ["a-model"], "")
    assert panel.model.currentText() == "手输值"


def test_speaker_panel_apply_models_failure_keeps_list() -> None:
    from PySide6.QtWidgets import QApplication

    from gui import SpeakerPanel

    app = QApplication.instance() or QApplication([])
    panel = SpeakerPanel(Speaker.A)
    # 已有选中值后再刷新失败：当前值保持
    panel.load(SpeakerConfig(base_url="http://x/v1", model="old-model"))
    panel._apply_models(False, [], "HTTP 500")
    assert panel.model.count() == 0
    assert panel.model.currentText() == "old-model"
    # 成功填充一次后失败：列表不丢、当前值不丢（当前值不在新列表时保留手工输入）
    panel._apply_models(True, ["only-one"], "")
    assert panel.model.count() == 1
    assert panel.model.currentText() == "old-model"
    panel._apply_models(False, [], "HTTP 500")
    assert panel.model.count() == 1
    assert panel.model.currentText() == "old-model"
