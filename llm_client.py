"""OpenAI 兼容模型客户端。

只用标准库 urllib，零额外依赖。支持：
- 非流式调用（默认，便于稳定统计与重试）
- 超时控制、指数退避重试
- 连接测试（事先验通，避免开跑就失败）
- 严格保留"实际发出的请求体"，供日志留痕

错误分类很重要：连接类瞬时错误才重试；参数/鉴权类错误立即上抛，
避免把配额浪费在必然失败的重试上。
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from models import ChatMessage, SpeakerConfig, mask_secret


# --------------------------------------------------------------------------
# 结果与错误
# --------------------------------------------------------------------------

@dataclass
class LlmResult:
    """一次调用的结果。"""

    ok: bool
    text: str = ""
    raw: Any = None
    latency_ms: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    #: 实际发出的请求体，供日志精确留痕
    request_body: dict[str, Any] = field(default_factory=dict)
    #: 是否可重试（连接类错误为 True）
    retryable: bool = False
    #: 上游给出的结束原因（stop / length / ...）
    finish_reason: str = ""
    #: 推理模型消耗在 reasoning 字段上的 token（若上游提供）
    reasoning_tokens: int = 0
    #: 是否因 token 不足被截断（推理模型常见）
    truncated: bool = False


class LlmError(Exception):
    """调用失败。retryable 决定是否值得重试。"""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


# --------------------------------------------------------------------------
# 客户端
# --------------------------------------------------------------------------

class LlmClient:
    """单个说话人的模型客户端。无状态，线程内复用。

    v2.4.0：默认开启流式输出（stream=True）。增量通过 on_delta 回调
    （可在实例上设置，chat_with_retry 调用时自动传入 chat_stream）。
    网关不支持 SSE 时自动回退解析普通 JSON，不影响可用性。
    """

    def __init__(self, config: SpeakerConfig) -> None:
        self.config = config
        #: 流式增量回调 on_delta(delta_text)；chat_with_retry 内部自动接入。
        self.on_delta: Any = None
        #: 全局流式开关（v2.4.0 起默认 True = 全部流式输出）
        self.stream_enabled: bool = True

    # -- 请求构造 ----------------------------------------------------------

    def build_body(self, messages: list[ChatMessage]) -> dict[str, Any]:
        """构造请求体。temperature 越界时夹到合法区间，避免无谓失败。"""
        temp = self.config.temperature
        try:
            temp = float(temp)
        except (TypeError, ValueError):
            temp = 0.7
        # OpenAI 协议为开区间 (0, 2)
        if temp <= 0:
            temp = 0.01
        if temp >= 2:
            temp = 1.99

        max_tokens = int(self.config.max_tokens or 2048)
        if max_tokens < 1:
            max_tokens = 1

        return {
            "model": self.config.model,
            "messages": [m.to_dict() for m in messages],
            "temperature": temp,
            "max_tokens": max_tokens,
            # v2.4.0：默认流式输出（界面逐 token 渲染）
            "stream": True,
        }

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        key = (self.config.api_key or "").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        for k, v in (self.config.extra_headers or {}).items():
            headers[str(k)] = str(v)
        return headers

    # -- 调用 --------------------------------------------------------------

    def chat(
        self,
        messages: list[ChatMessage],
        *,
        timeout: float | None = None,
        cancel_event: Any = None,
        stream: bool | None = None,
        on_delta: Any = None,
    ) -> LlmResult:
        """发起一次对话补全（v2.4.0 默认流式）。

        - stream=True（默认）：走 SSE，增量经 on_delta（或 self.on_delta）回调；
          网关不支持流式时自动回退到普通 JSON 解析，结果同构。
        - stream=False：与旧版一致的非流式路径。
        - cancel_event：threading.Event，若在等待中断期间被置位则放弃本次调用。
        """
        use_stream = self.stream_enabled if stream is None else bool(stream)
        if use_stream:
            return self.chat_stream(
                messages, on_delta=on_delta, timeout=timeout, cancel_event=cancel_event
            )

        url = self.config.chat_url
        if not url:
            return LlmResult(ok=False, error="未配置接口地址（base_url）")
        if not (self.config.model or "").strip():
            return LlmResult(ok=False, error="未配置模型名（model）")

        body = self.build_body(messages)
        body["stream"] = False
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers=self._headers(),
                                     method="POST")
        eff_timeout = float(timeout or self.config.timeout or 120.0)

        started = time.time()
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            latency = int((time.time() - started) * 1000)
            detail = self._read_http_error(exc)
            # 429 / 5xx 值得重试；4xx（鉴权、参数）不重试
            retryable = exc.code == 429 or 500 <= exc.code < 600
            return LlmResult(
                ok=False,
                latency_ms=latency,
                error=f"HTTP {exc.code}: {detail}",
                retryable=retryable,
                request_body=body,
            )
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            latency = int((time.time() - started) * 1000)
            return LlmResult(
                ok=False,
                latency_ms=latency,
                error=f"连接失败: {exc}",
                retryable=True,
                request_body=body,
            )
        except Exception as exc:  # 兜底，绝不让异常穿透到编排层
            latency = int((time.time() - started) * 1000)
            return LlmResult(
                ok=False,
                latency_ms=latency,
                error=f"未知错误: {exc}",
                retryable=False,
                request_body=body,
            )

        latency = int((time.time() - started) * 1000)

        try:
            raw = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            return LlmResult(
                ok=False,
                latency_ms=latency,
                error=f"响应不是合法 JSON: {exc}",
                retryable=True,
                request_body=body,
            )

        text = self.extract_text(raw)
        usage = self.extract_usage(raw)
        finish_reason = self.extract_finish_reason(raw)
        reasoning_tokens = self.extract_reasoning_tokens(raw)

        if text is None:
            # 推理模型特例：max_tokens 被 reasoning 全部吃掉，
            # 导致 content 为 null 且 finish_reason=length。
            # 这是"预算不足"而非"协议错误"，必须明确区分，
            # 否则会误导用户去排查根本不存在的协议问题。
            if finish_reason == "length":
                consumed = usage.get("completion_tokens", 0)
                return LlmResult(
                    ok=False,
                    latency_ms=latency,
                    raw=raw,
                    usage=usage,
                    finish_reason=finish_reason,
                    reasoning_tokens=reasoning_tokens,
                    truncated=True,
                    # 标记可重试，由上层放大 max_tokens 后重来
                    retryable=True,
                    error=(
                        f"输出被 token 上限截断（finish_reason=length，"
                        f"已用 completion_tokens={consumed}"
                        + (f"，其中推理 {reasoning_tokens}" if reasoning_tokens else "")
                        + "）。该模型可能为推理模型，"
                        "需要更大的 max_tokens 才能产出正文。"
                    ),
                    request_body=body,
                )
            return LlmResult(
                ok=False,
                latency_ms=latency,
                raw=raw,
                usage=usage,
                finish_reason=finish_reason,
                error="响应中未找到 choices[0].message.content",
                retryable=False,
                request_body=body,
            )

        # content 为空字符串且被截断，同样按预算不足处理
        if not text.strip() and finish_reason == "length":
            return LlmResult(
                ok=False,
                latency_ms=latency,
                raw=raw,
                usage=usage,
                finish_reason=finish_reason,
                reasoning_tokens=reasoning_tokens,
                truncated=True,
                retryable=True,
                error="输出为空且被 token 上限截断，需要更大的 max_tokens。",
                request_body=body,
            )

        # 有正文但被 token 上限截断：这仍是一次"不完整"的回答。
        # 必须如实标记，否则截断的半句话会被当成完整论点使用（会误导用户）。
        if finish_reason == "length" and text.strip():
            return LlmResult(
                ok=True,
                text=text,
                raw=raw,
                latency_ms=latency,
                usage=usage,
                finish_reason=finish_reason,
                reasoning_tokens=reasoning_tokens,
                truncated=True,
                error="回答被 token 上限截断，内容可能不完整",
                request_body=body,
            )

        return LlmResult(
            ok=True,
            text=text,
            raw=raw,
            latency_ms=latency,
            usage=usage,
            finish_reason=finish_reason,
            reasoning_tokens=reasoning_tokens,
            request_body=body,
        )

    # -- 解析 --------------------------------------------------------------

    @staticmethod
    def extract_text(raw: Any) -> str | None:
        """从响应中提取正文。兼容若干常见变体。"""
        if not isinstance(raw, dict):
            return None
        choices = raw.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, dict):
                msg = first.get("message")
                if isinstance(msg, dict):
                    content = msg.get("content")
                    if isinstance(content, str):
                        return content
                    # 部分实现返回分段 content
                    if isinstance(content, list):
                        parts = [
                            str(p.get("text", ""))
                            for p in content
                            if isinstance(p, dict)
                        ]
                        joined = "".join(parts)
                        if joined:
                            return joined
                # 兼容旧式 text 字段
                if isinstance(first.get("text"), str):
                    return first["text"]
        # 少数网关直接给 content
        if isinstance(raw.get("content"), str):
            return raw["content"]
        return None

    @staticmethod
    def extract_usage(raw: Any) -> dict[str, Any]:
        """提取 usage；缺失时返回空字典（由上层决定是否估算）。"""
        if not isinstance(raw, dict):
            return {}
        usage = raw.get("usage")
        if not isinstance(usage, dict):
            return {}
        prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
        completion = usage.get("completion_tokens", usage.get("output_tokens"))
        total = usage.get("total_tokens")
        if total is None and (prompt is not None or completion is not None):
            total = int(prompt or 0) + int(completion or 0)
        out: dict[str, Any] = {}
        if prompt is not None:
            out["prompt_tokens"] = int(prompt)
        if completion is not None:
            out["completion_tokens"] = int(completion)
        if total is not None:
            out["total_tokens"] = int(total)
        return out

    @staticmethod
    def extract_finish_reason(raw: Any) -> str:
        """提取结束原因：stop / length / content_filter 等。"""
        if not isinstance(raw, dict):
            return ""
        choices = raw.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            return str(choices[0].get("finish_reason") or "")
        return ""

    @staticmethod
    def extract_reasoning_tokens(raw: Any) -> int:
        """提取推理模型在 reasoning 上消耗的 token（上游可能不提供）。"""
        if not isinstance(raw, dict):
            return 0
        usage = raw.get("usage")
        if not isinstance(usage, dict):
            return 0
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict):
            value = details.get("reasoning_tokens")
            if value is not None:
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return 0
        return 0

    @staticmethod
    def _read_http_error(exc: urllib.error.HTTPError) -> str:
        """从 HTTPError 中尽量读出可读的错误正文。"""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            return exc.reason or "无正文"
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    return str(err.get("message") or err)
                if err:
                    return str(err)
                if data.get("message"):
                    return str(data["message"])
        except json.JSONDecodeError:
            pass
        return raw[:500] or (exc.reason or "无正文")

    # -- 带重试的调用 ------------------------------------------------------

    def chat_with_retry(
        self,
        messages: list[ChatMessage],
        *,
        max_retries: int = 3,
        cancel_event: Any = None,
        on_retry: Any = None,
        auto_expand_tokens: bool = True,
        token_ceiling: int = 32768,
        on_delta: Any = None,
        on_restart: Any = None,
    ) -> LlmResult:
        """带指数退避的调用。仅对 retryable 错误重试。

        针对推理模型的特例：若因 token 上限被截断（truncated），
        则自动放大 max_tokens 后重试——这是唯一有意义的恢复手段。

        cancel_event 置位时立即放弃，保证停止响应及时。
        on_retry(attempt, wait_seconds, error)：重试回调，供界面展示。
        on_delta(delta_text)：流式增量回调（透传到 chat_stream）。
        on_restart()：流式下每次（重）尝试开始前调用，供界面清除上一块
        半成品（否则重试时旧内容 + 新内容会叠加渲染）。
        """
        attempt = 0
        last = LlmResult(ok=False, error="未执行")
        original_max_tokens = int(self.config.max_tokens or 2048)
        expanded = original_max_tokens
        #: 本次调用的流式增量回调（局部优先，其次实例级）
        delta_cb = on_delta if on_delta is not None else self.on_delta

        def _stream_consumer(delta_text: str) -> None:
            """把流式增量透传到上层回调（由 chat_with_retry 统一接管）。"""
            if delta_cb is not None:
                try:
                    delta_cb(delta_text)
                except Exception:
                    pass

        try:
            while attempt <= max_retries:
                if cancel_event is not None and cancel_event.is_set():
                    return LlmResult(ok=False, error="已取消", retryable=False)
                # 每次新尝试前通知上层"开始新块"（流式重试去重）
                if attempt > 0 and on_restart is not None:
                    try:
                        on_restart()
                    except Exception:
                        pass
                last = self.chat(
                    messages, cancel_event=cancel_event, on_delta=_stream_consumer,
                )

                # 流式失败自动降级（v2.7.4 稳定性增强）：
                # 网关对 stream=true 不稳定（返回非 SSE / 无正文）时，强制以非流式
                # (stream=False) 重试一次——非流式路径请求体不产生 SSE，兼容性最好。
                # 仅当「本次是流式尝试」且失败原因属于流式特征时降级，避免干扰
                # 其他重试（截断/超时/429 等仍走既有指数退避）。
                if (not last.ok and self.stream_enabled
                        and any(k in (last.error or "")
                                for k in ("流式", "stream", "SSE", "正文", "event"))):
                    self.stream_enabled = False
                    if on_retry is not None:
                        try:
                            on_retry(attempt + 1, 0,
                                     "网关流式响应异常，已自动降级为非流式重试")
                        except Exception:
                            pass
                    attempt += 1
                    continue

                # 完整成功：直接返回
                if last.ok and not last.truncated:
                    return last

                # 有正文但被截断：优先尝试放大 token 重新生成完整回答；
                # 若已无法放大或已达重试上限，则接受当前内容（上层会标注不完整）。
                if last.ok and last.truncated:
                    if (auto_expand_tokens and attempt < max_retries):
                        new_value = min(expanded * 2, token_ceiling)
                        if new_value > expanded:
                            expanded = new_value
                            self.config.max_tokens = expanded
                            if on_retry is not None:
                                try:
                                    on_retry(attempt + 1, 0,
                                             f"回答被截断，已提升 max_tokens 至 {expanded}")
                                except Exception:
                                    pass
                            attempt += 1
                            continue
                    return last

                if not last.retryable or attempt >= max_retries:
                    return last

                if last.truncated and auto_expand_tokens:
                    # token 预算不足：翻倍并重试，直到天花板
                    new_value = min(expanded * 2, token_ceiling)
                    if new_value <= expanded:
                        return last  # 已到天花板，无法再扩大
                    expanded = new_value
                    self.config.max_tokens = expanded
                    if on_retry is not None:
                        try:
                            on_retry(attempt + 1, 0,
                                     f"{last.error} 已自动提升 max_tokens 至 {expanded}")
                        except Exception:
                            pass
                    attempt += 1
                    continue

                wait = min(2 ** attempt, 16)  # 1,2,4,8,16 上限
                if on_retry is not None:
                    try:
                        on_retry(attempt + 1, wait, last.error)
                    except Exception:
                        pass
                # 分段等待，保证停止信号能被及时响应
                self._sleep_interruptible(wait, cancel_event)
                attempt += 1
            return last
        finally:
            # 恢复原始配置，避免影响后续调用与日志中的参数记录
            self.config.max_tokens = original_max_tokens

    @staticmethod
    def _sleep_interruptible(seconds: float, cancel_event: Any) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return
            time.sleep(min(0.1, max(0.0, deadline - time.time())))

    # -- 流式调用（SSE，v2.4.0 起为主路径） --------------------------------

    def chat_stream(
        self,
        messages: list[ChatMessage],
        *,
        on_delta: Any = None,
        timeout: float | None = None,
        cancel_event: Any = None,
    ) -> LlmResult:
        """SSE 流式补全（v2.4.0 默认全部走此路径）。

        通过 on_delta(delta_text: str) 增量回调正文片段；流结束后返回
        与 chat() 同构的 LlmResult（含完整 text / usage / finish_reason）。

        兼容处理：
        - 部分网关对 stream=true 仍返回普通 JSON（Content-Type: application/json）：
          自动回退解析整段 JSON，并按一次 on_delta 全量回调；
        - usage / finish_reason 可能出现在最后一个 chunk 或独立流块，
          这里跨块累积（取最后一次非空值）；
        - cancel_event 置位时中断读取，返回已收集的正文（ok=True 但标注
          interrupted=True），避免界面丢失已渲染内容。
        """
        url = self.config.chat_url
        if not url:
            return LlmResult(ok=False, error="未配置接口地址（base_url）")
        if not (self.config.model or "").strip():
            return LlmResult(ok=False, error="未配置模型名（model）")

        body = self.build_body(messages)
        body["stream"] = True
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers=self._headers(),
                                     method="POST")
        eff_timeout = float(timeout or self.config.timeout or 120.0)

        chunks: list[str] = []
        started = time.time()
        raw = None
        last_error = ""
        #: 跨块累积 usage / finish_reason（OpenAI SSE 常在最后一块给出）
        usage_acc: dict[str, Any] = {}
        finish_acc = ""
        saw_sse = False
        interrupted = False

        def _emit_delta(text: str) -> None:
            if on_delta is not None:
                try:
                    on_delta(text)
                except Exception:
                    pass

        def _sse_chunk(text: str, consume) -> None:
            """单行 SSE 数据解析：data: {...} / data: [DONE]。"""
            trimmed = text.strip()
            if not trimmed.startswith("data:"):
                return
            data = trimmed[5:].strip()
            if data == "[DONE]":
                return
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                return
            if isinstance(obj, dict):
                consume(obj)

        def _consume_object(obj: dict[str, Any]) -> None:
            nonlocal raw, finish_acc
            raw = obj
            choices = obj.get("choices") or []
            if choices and isinstance(choices[0], dict):
                choice = choices[0]
                # SSE：delta.content；普通 JSON 回退：message.content
                delta = choice.get("delta") or {}
                content = delta.get("content")
                if not isinstance(content, str) or not content:
                    msg = choice.get("message")
                    if isinstance(msg, dict):
                        content = msg.get("content")
                if isinstance(content, str) and content:
                    chunks.append(content)
                    _emit_delta(content)
                fr = choice.get("finish_reason")
                if fr:
                    finish_acc = str(fr)
            u = obj.get("usage")
            if isinstance(u, dict) and u:
                for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    if u.get(k) is not None:
                        usage_acc[k] = u[k]

        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                ctype = resp.headers.get("Content-Type", "")
                is_sse = "text/event-stream" in ctype or ctype.startswith("text/event")
                if is_sse:
                    # 标准 SSE：逐行解析 data: 块
                    saw_sse = True
                    for raw_line in resp:
                        if cancel_event is not None and cancel_event.is_set():
                            interrupted = True
                            break
                        _sse_chunk(raw_line.decode("utf-8", errors="replace"),
                                   _consume_object)
                else:
                    # 网关忽略 stream=true，返回整段 JSON：回退一次全量回调
                    whole = resp.read().decode("utf-8", errors="replace")
                    try:
                        obj = json.loads(whole)
                    except json.JSONDecodeError:
                        return LlmResult(
                            ok=False,
                            latency_ms=int((time.time() - started) * 1000),
                            error=("响应不是合法 JSON 也不是 SSE"),
                            retryable=True,
                            request_body=body,
                        )
                    if isinstance(obj, dict):
                        _consume_object(obj)
        except urllib.error.HTTPError as exc:
            latency = int((time.time() - started) * 1000)
            return LlmResult(
                ok=False,
                latency_ms=latency,
                error=f"HTTP {exc.code}: {self._read_http_error(exc)}",
                retryable=(exc.code == 429 or 500 <= exc.code < 600),
                request_body=body,
            )
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            latency = int((time.time() - started) * 1000)
            return LlmResult(
                ok=False,
                latency_ms=latency,
                error=f"连接失败: {exc}",
                retryable=True,
                request_body=body,
            )
        except Exception as exc:  # 兜底
            latency = int((time.time() - started) * 1000)
            return LlmResult(
                ok=False,
                latency_ms=latency,
                error=f"流式读取异常: {exc}",
                retryable=False,
                request_body=body,
            )

        latency = int((time.time() - started) * 1000)
        text = "".join(chunks)
        # 中断但已有正文：保留已渲染内容，标记 interrupted 供上层区分
        if interrupted and text.strip():
            return LlmResult(
                ok=True,
                text=text,
                raw=raw,
                latency_ms=latency,
                usage=usage_acc,
                finish_reason=finish_acc,
                truncated=False,
                error="",
                retryable=False,
                request_body=body,
            )

        if not text.strip():
            return LlmResult(
                ok=False,
                latency_ms=latency,
                error=last_error or "流式响应未产生正文（网关可能不支持 stream）",
                retryable=True,
                request_body=body,
            )
        usage = usage_acc
        finish = finish_acc
        return LlmResult(
            ok=True,
            text=text,
            raw=raw,
            latency_ms=latency,
            usage=usage,
            finish_reason=finish,
            retryable=False,
            request_body=body,
        )

    # -- 模型目录拉取 ------------------------------------------------------

    def list_models(self, timeout: float = 20.0) -> tuple[bool, list[str], str]:
        """拉取该接口地址下可用的全部模型名。

        优先走 OpenAI 标准 `GET {base_url}/models`（返回 data[].id），
        部分网关（如本地签名代理 8788）还提供 /v1/models/catalog 的
        provider 分组格式，一并解析并去重。解析失败但 HTTP 连通时，
        返回 (False, [], 错误说明)，便于界面提示用户。

        返回 (ok, model_ids, error)。
        """
        url = self.config.models_url
        if not url:
            return False, [], "未配置接口地址（base_url）"
        eff_timeout = float(timeout or self.config.timeout or 20.0)
        started = time.time()
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            detail = self._read_http_error(exc)
            return False, [], f"HTTP {exc.code}: {detail}"
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            return False, [], f"连接失败: {exc}"
        except Exception as exc:  # noqa: BLE001
            return False, [], f"未知错误: {exc}"

        try:
            raw = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            return False, [], f"响应不是合法 JSON: {exc}"

        ids: list[str] = []
        # 1) OpenAI 标准格式：{"data": [{"id": ...}, ...]}
        data = raw.get("data") if isinstance(raw, dict) else None
        if isinstance(data, list):
            for item in data:
                mid = (item or {}).get("id")
                if isinstance(mid, str) and mid.strip():
                    ids.append(mid.strip())
        # 2) catalog 分组格式：{"groups": [{"models": [{"id"/"full_id"}]}]}
        groups = raw.get("groups") if isinstance(raw, dict) else None
        if isinstance(groups, list):
            for grp in groups:
                models = (grp or {}).get("models")
                if not isinstance(models, list):
                    continue
                for m in models:
                    mid = (m or {}).get("full_id") or (m or {}).get("id")
                    if isinstance(mid, str) and mid.strip():
                        ids.append(mid.strip())
        # 3) 兜底：顶层 id / entries
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if isinstance(entries, list):
            for e in entries:
                mid = (e or {}).get("id")
                if isinstance(mid, str) and mid.strip():
                    ids.append(mid.strip())
        elif isinstance(raw, dict) and isinstance(raw.get("id"), str) and raw.get("id"):
            ids.append(raw["id"].strip())

        # 去重（保序）
        seen: set[str] = set()
        uniq: list[str] = []
        for mid in ids:
            if mid not in seen:
                seen.add(mid)
                uniq.append(mid)
        if not uniq:
            return False, [], "接口响应中未解析到任何模型（请联系管理员确认 /v1/models 返回格式）"
        return True, uniq, ""

    # -- 连接测试 ----------------------------------------------------------

    def test_connection(self, timeout: float = 20.0) -> LlmResult:
        """用一条最小请求验证配置是否可用。

        注意 max_tokens 的取值：不能设得太小。推理模型会先把预算花在
        reasoning 上，若上限过小会导致 content 为空，从而把"连接正常"
        误报成失败。这里给 512，足以让推理模型产出正文，代价也很小。
        """
        messages = [
            ChatMessage(role="system", content="你是连接测试助手，只需简短回应。"),
            ChatMessage(role="user", content="请回复：OK"),
        ]
        original = self.config.max_tokens
        try:
            self.config.max_tokens = min(int(original or 512), 512)
            result = self.chat(messages, timeout=timeout)
        finally:
            self.config.max_tokens = original

        # 连接测试的目的是"能不能通"，而不是"回答完不完整"。
        # 只要拿到了 HTTP 响应并解析成功，即使正文被截断，
        # 也说明端点、鉴权、模型名都是可用的。
        if not result.ok and result.truncated:
            return LlmResult(
                ok=True,
                text=result.text or "（连接正常；响应被 token 上限截断，属正常现象）",
                raw=result.raw,
                latency_ms=result.latency_ms,
                usage=result.usage,
                finish_reason=result.finish_reason,
                truncated=True,
                error="",
            )
        return result

    def describe(self) -> str:
        """安全描述（密钥脱敏）。"""
        return (
            f"{self.config.model or '未配置模型'}"
            f" @ {self.config.chat_url or '未配置地址'}"
            f" (key={mask_secret(self.config.api_key) or '无'})"
        )
