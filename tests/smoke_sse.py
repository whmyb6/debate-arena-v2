"""SSE 流式能力冒烟（P2-14 验证）：mock 网关发 data: 行，验证增量回调与结果解析。"""
import io
import json
import sys
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from llm_client import LlmClient
from models import ChatMessage, SpeakerConfig


class SSEHandler(urllib.request.BaseHandler):
    def default_open(self, req, **kwargs):
        body = json.loads(req.data.decode("utf-8"))
        print(f"接收请求: stream={body.get('stream')} model={body.get('model')}")
        # 模拟 OpenAI SSE 流：两个 content 块 + 一个 usage 块 + DONE
        lines = [
            'data: {"choices":[{"delta":{"role":"assistant","content":"你好"},"finish_reason":null}]}',
            'data: {"choices":[{"delta":{"content":"世界"},"finish_reason":null}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":8,"total_tokens":20}}',
            "data: [DONE]",
            "",
        ]
        payload = "\n".join(lines).encode("utf-8")
        resp = urllib.response.addinfourl(
            io.BytesIO(payload),
            headers={"Content-Type": "text/event-stream"},
            url=req.full_url,
            code=200,
        )
        resp.msg = "OK"
        return resp


def main() -> int:
    cfg = SpeakerConfig(
        base_url="http://mock/v1", model="mock-stream", max_tokens=100,
    )
    client = LlmClient(cfg)
    deltas: list[str] = []
    h = SSEHandler()
    with patch("urllib.request.urlopen", h.default_open):
        result = client.chat_stream(
            [ChatMessage(role="user", content="hi")],
            on_delta=deltas.append,
            timeout=10,
        )
    print(f"ok={result.ok}")
    print(f"deltas={deltas}")
    print(f"text={result.text!r}")
    print(f"usage={result.usage}")
    print(f"finish_reason={result.finish_reason!r}")
    ok = (
        result.ok
        and result.text == "你好世界"
        and deltas == ["你好", "世界"]
        and result.usage.get("total_tokens") == 20
    )
    print("SSE 冒烟:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
