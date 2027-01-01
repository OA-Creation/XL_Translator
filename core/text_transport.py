"""Bounded, same-origin OpenAI text protocol negotiation.

The cache is process-local (10 minute success / 2 second failure TTL), never
stores credentials, and shares only a route/capabilities, never business output.
One leader per identity negotiates; waiting workers remain cancellable.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import random
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

import httpx

from loguru import logger

from core import http_pool
from core.batch_errors import ResponseParseError
from core.call_ledger import folded_length
from core.local_endpoint import is_this_computer_url
from core.request_stop import _SHOULD_STOP, cancellable_text_operation  # noqa: F401 - 引擎从这里引用
from core.thinking_capabilities import (
    THINKING_REQUEST_PARAM_NAMES,
    build_openai_compatible_thinking_params,
    is_thinking_unsupported,
    mark_thinking_unsupported,
)
from core.prompt_cache import (
    FAMILY_CLAUDE,
    FAMILY_GROK,
    FAMILY_OPENAI,
    grok_conversation_id,
    model_cache_family,
    prompt_cache_key,
    record_usage,
    split_system,
)

CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = 120.0  # idle read, separately from the whole operation's deadline
TOTAL_TIMEOUT = 180.0
# 流式接收（工作包 3c，细则第八节；本地模型不走）。
# 超时的含义是「多久没收到新内容」：开始写正文（或思考过程）以后，这么久没有新内容就算超时【初始值】。
IDLE_TIMEOUT = 60.0
# 开着思考的模型很久才吐第一个字：第一段内容之前单独算，和原来的读超时一样长。
FIRST_CONTENT_TIMEOUT = READ_TIMEOUT
# 正文已经写完（chat 给了结束原因），再等这么久收用量；等不到就不等了，正文照收。
AFTER_FINISH_WAIT = 5.0
# 总时长上限随批的大小放宽：TOTAL_TIMEOUT 起，每多 1,000 折算字加 60 秒，最长 600 秒。
TOTAL_TIMEOUT_STEP_CHARS = 1000
TOTAL_TIMEOUT_STEP_SECONDS = 60.0
MAX_TOTAL_TIMEOUT = 600.0
MAX_SENDS = 6  # includes protocol negotiation and authorized connection failover
# A failed leader's error is handed to identical requests for this long, so a
# burst of parallel batches does not stampede a server that just failed.  A
# deliberate resend has to wait past it or it only gets the cached error back.
FAILED_REQUEST_CACHE_SECONDS = 2.0
# Failures that belong to the leader's own request body, not to the server or
# the route: a slow or cut-off answer to one batch says nothing about the
# next batch.  Waiters do not inherit them; they elect a new leader instead.
_OWN_REQUEST_FAILURES = frozenset({"read_timeout", "total_timeout", "incomplete", "truncated", "context_length_exceeded"})
# 先发的那个碰上这些，换谁发都一样（密钥被拒、模型不认、线路和参数都协商完了还不行），
# 在等的请求直接照收。其余的失败（限流、5xx、连不上、被它自己的任务停掉）不照收，
# 各自错开 0 到 REPROBE_SPREAD_SECONDS 秒重新探路。
_SHARED_FAILURES = frozenset({"credential", "model", "route", "parameter", "budget_exhausted"})
REPROBE_SPREAD_SECONDS = 1.0  # 【初始值】
ROUTE_TTL_SECONDS = 600.0
# The model stopped because it hit its output-length limit.  Resending the same
# batch gets the same cut-off answer (and the same bill); only a smaller batch
# helps, so the dispatcher splits on this kind instead of resending.
TRUNCATED_ANSWER = "truncated"
TRUNCATED_MESSAGE = "模型回答超出输出长度上限，被截断。"
CONTEXT_LENGTH_EXCEEDED = "context_length_exceeded"
_TRUNCATED_RESPONSE_REASONS = frozenset({"max_output_tokens", "max_tokens", "length"})


def streaming_enabled(url: str) -> bool:
    """这个地址走流式接收和空闲超时。本地模型不改，沿用原来的做法（细则第八节）。"""
    return not is_this_computer_url(url)


def total_seconds_for(user: str) -> float:
    """一次请求的总时长上限：按这次发出去的内容的折算字数放宽（细则第八节）。"""
    steps = folded_length(user) // TOTAL_TIMEOUT_STEP_CHARS
    return min(MAX_TOTAL_TIMEOUT, TOTAL_TIMEOUT + TOTAL_TIMEOUT_STEP_SECONDS * steps)


class TextTransportError(ValueError):
    """A transport failure that must not be replayed by batch splitting."""
    no_replay = True

    def __init__(self, message: str, *, kind: str = "invalid_response", partial_text: str = ""):
        super().__init__(message)
        self.kind = kind
        # 回答被截断时已经写出来的那部分（工作包 2b：带编号返回从里面捞完整的几条）。
        # 是客户文件的译文：只给调用方解析用，不进报错文字、不进日志。
        self.partial_text = partial_text


class TextTransportHTTPError(httpx.HTTPStatusError):
    """A completed HTTP failure that callers may classify but must not replay."""

    no_replay = True

    def __init__(self, message: str, *, request: httpx.Request,
                 response: httpx.Response, kind: str):
        super().__init__(message, request=request, response=response)
        self.kind = kind


@dataclass
class RequestBudget:
    deadline: float = field(default_factory=lambda: time.monotonic() + TOTAL_TIMEOUT)
    remaining: int = MAX_SENDS
    should_stop: Callable[[], bool] | None = None
    seconds: float = TOTAL_TIMEOUT
    # 正在流式接收的那次发送到目前收到的正文（工作包 3c）。超总时长时由外面的轮询先发现、
    # 先取消，靠它把已收到的部分带出去。只给调用方解析用，不进报错文字、不进日志。
    received: Callable[[], str] | None = None

    def check(self) -> float:
        if _APP_CLOSING.is_set() or (self.should_stop and self.should_stop()):
            raise TextTransportError("请求已取消。", kind="cancelled")
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise self.total_timeout_error()
        return left

    def total_timeout_error(self) -> TextTransportError:
        return TextTransportError(
            f"模型服务在 {round(self.seconds)} 秒内未返回完整结果，服务端可能正在排队。", kind="total_timeout"
        )

    def take(self) -> None:
        self.check()
        if self.remaining <= 0:
            raise TextTransportError("本次请求尝试预算已用尽。", kind="budget_exhausted")
        self.remaining -= 1


# 应用正在关闭：在途的模型请求每 0.1 秒看一次预算（``http_pool.run`` 的 check），看到这个就
# 立刻取消，不再等服务端返回。任务自己的 should_stop 到不了语言预检这类在线程池里发的
# 请求，所以关闭用进程级的开关。只由 api/launcher.py 在引擎退出时设置。
_APP_CLOSING = threading.Event()


def cancel_all_requests() -> None:
    """引擎要退出了：取消所有在途和之后的模型文字请求。"""
    _APP_CLOSING.set()


_BUDGET: ContextVar[RequestBudget | None] = ContextVar("text_request_budget", default=None)


@contextmanager
def request_budget(*, seconds=TOTAL_TIMEOUT, should_stop=None):
    existing = _BUDGET.get()
    if existing is not None:
        yield existing
        return
    budget = RequestBudget(
        deadline=time.monotonic() + seconds,
        should_stop=should_stop or _SHOULD_STOP.get(),
        seconds=seconds,
    )
    token = _BUDGET.set(budget)
    try:
        yield budget
    finally:
        _BUDGET.reset(token)


@dataclass(frozen=True)
class Route:
    mode: str
    url: str
    omitted: frozenset[str] = frozenset()


@dataclass
class _Entry:
    event: threading.Event = field(default_factory=threading.Event)
    route: Route | None = None
    error: Exception | None = None
    expires: float = 0


_CACHE: dict[str, _Entry] = {}
_LOCK = threading.Lock()


def _response_body(response: httpx.Response) -> str:
    try:
        return response.text
    except httpx.ResponseNotRead:
        return ""


def _decoded_headers(headers: httpx.Headers) -> list[tuple[str, str]]:
    """重建响应时用：正文已经是解开的字，去掉「已压缩」和原来的长度，不然 httpx 会再解一次
    （讲义 Mac 复查 2026-11-29：DeepSeek 余额不足的 402 压缩过，重建时报「Error -3 while decompressing data」）。"""
    return [(key, value) for key, value in headers.items()
            if key.lower() not in {"content-encoding", "content-length"}]


def _copy_cached_error(exc: Exception) -> Exception:
    """Give every caller an equivalent exception with its own traceback."""
    if isinstance(exc, httpx.HTTPStatusError):
        request = httpx.Request(exc.request.method, exc.request.url)
        response = httpx.Response(
            exc.response.status_code,
            headers=_decoded_headers(exc.response.headers),
            text=_response_body(exc.response),
            request=request,
        )
        return TextTransportHTTPError(
            str(exc),
            request=request,
            response=response,
            kind=getattr(exc, "kind", classify_http_error(exc)[0]),
        )
    copied = TextTransportError(
        str(exc),
        kind=getattr(exc, "kind", "request_failed"),
        partial_text=getattr(exc, "partial_text", "") or "",
    )
    if hasattr(exc, "status_code"):
        copied.status_code = exc.status_code
    return copied


def _sanitize_error(exc: Exception, api_key: str) -> Exception:
    def replacement(value: str) -> str:
        return value.replace(api_key, "***") if api_key else value
    if isinstance(exc, httpx.HTTPStatusError):
        request = httpx.Request(exc.request.method, exc.request.url)
        response = httpx.Response(
            exc.response.status_code,
            headers=_decoded_headers(exc.response.headers),
            text=replacement(_response_body(exc.response)),
            request=request,
        )
        return TextTransportHTTPError(
            replacement(str(exc)),
            request=request,
            response=response,
            kind=classify_http_error(exc)[0],
        )
    sanitized = TextTransportError(
        replacement(str(exc)),
        # 连不上单独标明：2 秒内照收这次失败的请求拿到的副本不带原因，只能看 kind。
        kind=getattr(exc, "kind", "unreachable" if issubclass(type(exc), httpx.TransportError) else "request_failed"),
        partial_text=getattr(exc, "partial_text", "") or "",
    )
    if hasattr(exc, "status_code"):
        sanitized.status_code = exc.status_code
    return sanitized


def _failure_kind(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_http_error(exc)[0]
    return getattr(exc, "kind", "")


def clear_protocol_cache():
    """Explicit revalidation hook; in-flight leaders still wake their waiters."""
    with _LOCK:
        _CACHE.clear()


def normalize_api_mode(value: str) -> str:
    value = str(value or "auto").strip()
    value = {"codex_responses": "responses", "chat_completions": "chat"}.get(value, value)
    if value not in {"auto", "chat", "responses"}:
        raise ValueError("api_mode 必须为 auto、chat 或 responses")
    return value


def candidate_routes(base_url: str, mode: str) -> list[Route]:
    parsed = urlsplit(base_url.strip().rstrip("/"))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("文本服务地址必须是无内嵌凭据的 HTTP(S) URL")
    if parsed.query or parsed.fragment:
        raise ValueError("文本服务 Base URL 不支持查询参数或片段")
    base = urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
    # Explicit endpoint URLs are also a way of locking a custom path.
    suffix = next((s for s in ("/chat/completions", "/responses") if base.endswith(s)), "")
    if suffix:
        detected = "responses" if suffix == "/responses" else "chat"
        if mode != "auto" and mode != detected:
            raise ValueError("显式协议与请求地址后缀不一致")
        return [Route(detected, base)]
    if mode != "auto":
        return [Route(mode, base + ("/responses" if mode == "responses" else "/chat/completions"))]
    # Preserve old root -> /v1 behavior in auto; never strip a custom prefix.
    primary = base + "/v1" if not parsed.path else base
    routes = [Route("chat", primary + "/chat/completions"), Route("responses", primary + "/responses")]
    if parsed.path in {"", "/v1"}:
        root = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
        routes.append(Route("responses", root + "/responses"))
    return routes


def _responses_truncated(payload: object) -> bool:
    if not isinstance(payload, dict) or payload.get("status") != "incomplete":
        return False
    details = payload.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    return str(reason or "") in _TRUNCATED_RESPONSE_REASONS


def _responses_output_text(payload: object) -> str:
    chunks = []
    for item in (payload.get("output") if isinstance(payload, dict) else None) or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
                chunks.append(part["text"])
    return "".join(chunks)


def _response_text(payload: object) -> str:
    if _responses_truncated(payload):
        raise TextTransportError(TRUNCATED_MESSAGE, kind=TRUNCATED_ANSWER, partial_text=_responses_output_text(payload))
    if not isinstance(payload, dict) or payload.get("status") != "completed":
        raise TextTransportError("Responses 返回未完成或失败的结果。", kind="incomplete")
    chunks = []
    for item in payload.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        if item.get("status") not in {None, "completed"}:
            raise TextTransportError("Responses 消息未完成。", kind="incomplete")
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
                chunks.append(part["text"])
    text = "".join(chunks)
    if not text.strip():
        raise TextTransportError("Responses 返回成功但未包含可解析正文")
    return text


def answer_without_thinking(text: str, request: str) -> str:
    """去掉写进正文的思考过程：里面的草稿会被当成译文收下。只留最后一个 ``</think>`` 后面的。

    ``<think>`` 后面没有结束标记的，答案还没写出来，返回空。请求里本来就有这种标记的（要翻的就是它），
    分不清是思考还是译文，原样返回。
    """
    if "think>" in request:
        return text
    answer = text.rpartition("</think>")[2]
    if "<think>" in answer:
        return ""
    return answer.lstrip() if answer != text else text


@contextmanager
def partial_without_thinking(request: str) -> Iterator[None]:
    """回答被截断或中途断开时，带出来的那部分正文也去掉思考过程。"""
    try:
        yield
    except TextTransportError as exc:
        exc.partial_text = answer_without_thinking(exc.partial_text, request)
        raise


def usable_answer(text: str, request: str) -> str:
    """去掉思考过程后的答案；只有思考、没有答案的，照「回答认不出来」报错：重试，再拆小了问。"""
    answer = answer_without_thinking(text, request)
    if text.strip() and not answer.strip():
        raise ResponseParseError("响应解析失败：返回的正文只有思考过程，没有答案")
    return answer


def extract_chat_text(payload: object) -> str:
    if not isinstance(payload, dict):
        raise TextTransportError("Chat Completions 返回格式异常")
    choices = payload.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    if isinstance(first, dict) and first.get("finish_reason") == "length":
        message = first.get("message") or {}
        partial = message.get("content") if isinstance(message, dict) else None
        if isinstance(partial, list):
            partial = "".join(
                part["text"] for part in partial
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        raise TextTransportError(
            TRUNCATED_MESSAGE, kind=TRUNCATED_ANSWER, partial_text=partial if isinstance(partial, str) else ""
        )
    if not isinstance(first, dict) or first.get("finish_reason") != "stop":
        raise TextTransportError("Chat Completions 结果为空或未正常完成", kind="incomplete")
    message = first.get("message") or {}
    content = message.get("content") if isinstance(message, dict) else None
    content_type = type(content).__name__
    # 部分兼容网关把正文放成分段数组 [{"type": "text", "text": "..."}]。这一次请求
    # 已经付过钱、答案就在里面，以前只认字符串，整批当解析失败丢掉再二分重发
    # （审计 高-3）。
    if isinstance(content, list):
        content = "".join(
            part["text"]
            for part in content
            if isinstance(part, dict)
            and part.get("type") in {"text", "output_text"}
            and isinstance(part.get("text"), str)
        )
    if not isinstance(content, str) or not content.strip():
        raise TextTransportError(
            f"Chat Completions 返回未包含可用正文（content 类型：{content_type}）"
        )
    return content


class ResponsesEvents:
    def __init__(self):
        self.deltas: list[str] = []
        self.text: str | None = None
        self.usage: object = None
        # 收到了新内容（正文或思考过程的增量）：流式接收按它算空闲超时。
        self.progressed = False
        self.error: object = None  # 流里的错误事件（服务端写的说明，不是译文）

    @property
    def partial(self) -> str:
        return "".join(self.deltas)

    @property
    def done(self) -> bool:
        return self.text is not None

    def feed(self, line: str):
        self.progressed = False
        if not line.startswith("data:"):
            return
        raw = line[5:].strip()
        if raw == "[DONE]":
            return
        try:
            event = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise TextTransportError("Responses 事件不是有效 JSON") from exc
        if not isinstance(event, dict):
            raise TextTransportError("Responses 事件格式异常")
        kind = event.get("type")
        if kind == "response.incomplete" and _responses_truncated(event.get("response")):
            partial = _responses_output_text(event.get("response")) or "".join(self.deltas)
            raise TextTransportError(TRUNCATED_MESSAGE, kind=TRUNCATED_ANSWER, partial_text=partial)
        if kind == "error":
            self.error = event.get("error") if isinstance(event.get("error"), dict) else event
        elif kind == "response.failed" and isinstance(event.get("response"), dict):
            self.error = event["response"].get("error") or {"type": "response.failed"}
        if kind in {"response.failed", "response.incomplete", "error"}:
            raise TextTransportError("Responses 返回失败或未完成事件", kind="incomplete")
        if isinstance(kind, str) and kind.endswith(".delta") and event.get("delta"):
            self.progressed = True
        if kind == "response.output_text.delta" and isinstance(event.get("delta"), str):
            self.deltas.append(event["delta"])
        if kind == "response.completed":
            # Completed output is authoritative: never append it to deltas.
            self.text = _response_text(event.get("response"))
            self.usage = event["response"].get("usage")

    def finish(self) -> str:
        if self.text is None:
            raise TextTransportError("Responses 流在完成事件前中断；部分正文未采用。", kind="incomplete")
        return self.text


def _delta_text(value: object) -> str:
    """chat 流里一段增量的正文：字符串，或部分网关用的分段数组。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            part["text"] for part in value
            if isinstance(part, dict) and part.get("type") in {None, "text", "output_text"}
            and isinstance(part.get("text"), str)
        )
    return ""


class ChatEvents:
    """chat 路线的流式回答（工作包 3c）。按行喂进来，最后 :meth:`finish` 拿正文。

    正文完整只认两种标记：结束原因是 stop，或收到 ``[DONE]``。连接关了两样都没有，按中途断开算：
    已收到的部分放进 ``partial_text``，由调用方收下完整的几条、重问剩下的。
    """

    def __init__(self):
        self.parts: list[str] = []
        self.finish_reason: str | None = None
        self.done = False
        self.usage: object = None
        self.progressed = False
        self.error: object = None  # 流里的错误事件（服务端写的说明，不是译文）

    @property
    def partial(self) -> str:
        return "".join(self.parts)

    @property
    def finished(self) -> bool:
        return self.finish_reason is not None

    def feed(self, line: str):
        self.progressed = False
        if not line.startswith("data:"):
            return
        raw = line[5:].strip()
        if not raw:
            return
        if raw == "[DONE]":
            self.done = True
            return
        try:
            event = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise TextTransportError(
                "Chat 流事件不是有效 JSON", kind="incomplete", partial_text=self.partial
            ) from exc
        if not isinstance(event, dict):
            raise TextTransportError("Chat 流事件格式异常", kind="incomplete", partial_text=self.partial)
        if event.get("error"):
            self.error = event["error"]
            raise TextTransportError("Chat 流返回了错误事件", kind="incomplete", partial_text=self.partial)
        if isinstance(event.get("usage"), dict):
            self.usage = event["usage"]
        choices = event.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else None
        if not isinstance(first, dict):
            return
        delta = first.get("delta")
        if isinstance(delta, dict):
            text = _delta_text(delta.get("content"))
            if text:
                self.parts.append(text)
                self.progressed = True
            # 思考过程不进正文，但说明模型还在写，算新内容。
            if any(isinstance(delta.get(k), str) and delta.get(k) for k in ("reasoning_content", "reasoning")):
                self.progressed = True
        reason = first.get("finish_reason")
        if isinstance(reason, str) and reason:
            self.finish_reason = reason

    def finish(self) -> str:
        if self.finish_reason in _TRUNCATED_RESPONSE_REASONS:
            raise TextTransportError(TRUNCATED_MESSAGE, kind=TRUNCATED_ANSWER, partial_text=self.partial)
        complete = self.finish_reason == "stop" or (self.finish_reason is None and self.done)
        if not complete:
            raise TextTransportError(
                "Chat 流未正常完成；已收到的部分只收下完整的条目。", kind="incomplete", partial_text=self.partial
            )
        text = self.partial
        if not text.strip():
            raise TextTransportError("Chat Completions 流返回成功但未包含可用正文")
        return text


def extract_responses_events(lines) -> str:
    parser = ResponsesEvents()
    for line in lines:
        parser.feed(line.decode("utf-8") if isinstance(line, bytes) else str(line))
    return parser.finish()


_STREAM_REFUSALS = (
    "stream is not supported", "streaming is not supported", "stream not supported",
    "streaming not supported", "does not support stream", "not support stream",
    "unsupported parameter: stream", "unknown parameter: stream",
)


def classify_http_error(exc: httpx.HTTPStatusError) -> tuple[str, str]:
    response = exc.response
    status = response.status_code
    body = response.text.casefold()
    try:
        error = response.json().get("error", {})
        error = error if isinstance(error, dict) else {}
    except (ValueError, AttributeError):
        error = {}
    code = str(error.get("code") or "").casefold()
    if status in {401, 402, 403} or any(s in body for s in ("insufficient_quota", "quota exceeded", "余额不足", "额度不足")):
        return "credential", ""
    if status == 413:
        return CONTEXT_LENGTH_EXCEEDED, ""
    if status in {400, 422}:
        from engines.base_engine import is_context_length_message

        if is_context_length_message(body, code):
            return CONTEXT_LENGTH_EXCEEDED, ""
    if status == 429 or status >= 500:
        return "transient", ""
    if code in {"model_not_found", "invalid_model"} or ("model" in body and any(s in body for s in ("not found", "does not exist", "not exist", "unknown model"))):
        return "model", ""
    # Only known optional parameters are removable; input and JSON contracts aren't.
    if status in {400, 422} and any(s in body for s in ("unsupported", "unknown parameter", "unrecognized", "not supported", "extra inputs", "additional properties", "not permitted", "unexpected")):
        param = str(error.get("param") or "")
        if param in {"store", "stream", "stream_options", "response_format", "temperature"}:
            return "parameter", param
        if param in THINKING_REQUEST_PARAM_NAMES:
            return "parameter", param
        if param.startswith("reasoning"):
            return "parameter", "reasoning" if param == "reasoning" else "reasoning_effort"
        if param.startswith("thinking"):
            return "parameter", "thinking"
        if param.startswith("text"):
            return "parameter", "text"
    # 「只返回 JSON」参数（工作包 2b，开关 json_output）：不认就去掉重发并记住。
    if status in {400, 422} and "response_format" in body:
        return "parameter", "response_format"
    if status in {400, 422} and "text.format" in body:
        return "parameter", "text"
    # 采样温度（细则 Q6）：只能思考的模型常只认默认值。
    if status in {400, 422} and "temperature" in body:
        return "parameter", "temperature"
    # 深度思考 / 推理强度参数：全服务商 400/422 静默剥离兜底。
    if status in {400, 422}:
        for thinking_param in (
            "enable_thinking",
            "thinking_budget",
            "reasoning_effort",
            "thinking_config",
            "thinkingbudget",
        ):
            if thinking_param in body:
                return "parameter", "thinking_config" if thinking_param == "thinkingbudget" else thinking_param
        if any(s in body for s in ("unsupported", "unknown", "unrecognized", "not supported", "invalid", "extra", "unexpected", "not permitted", "not allowed")):
            if "reasoning" in body:
                return "parameter", "reasoning"
            if "thinking" in body:
                return "parameter", "thinking"
    # 流式接收（工作包 3c）：chat 路线要求流式、并在最后返回用量。不认就去掉重发并记住，
    # 不认流式的退回原来的非流式。
    if status in {400, 422} and "stream_options" in body:
        return "parameter", "stream_options"
    if status in {400, 422} and any(s in body for s in _STREAM_REFUSALS):
        return "parameter", "stream"
    if status in {400, 404, 405, 410, 422}:
        if code in {"unsupported_protocol", "unsupported_endpoint", "route_not_found", "endpoint_not_found"}:
            return "route", ""
        if any(s in body for s in ("cannot post ", "unknown endpoint", "unknown route", "no route", "route not found", "endpoint not found", "unsupported endpoint", "unsupported protocol")):
            return "route", ""
        if any(s in body for s in ("chat/completions", "responses api", "wire_api", "/responses")) and any(s in body for s in ("not supported", "unsupported", "use ", "only supports")):
            return "route", ""
    return "request", ""


# 按模型名加的官方缓存标识（core.prompt_cache）。第三方平台不认、退回 400/422 时，
# 去掉标识重发，并随协议路线记住（10 分钟），之后同一连接不再带。
_CACHE_HINTS = frozenset({"cache_control", "prompt_cache_key"})
# 请求头不在请求体里发出：_send 发送前取出。
_HEADERS_KEY = "_xlt_headers"


# chat_extra 里的这个键表示「只返回 JSON」（工作包 2b，开关 json_output）：不原样发出去，
# 按线路换成 chat 的 response_format 或 Responses 的 text.format。服务商不认就去掉重发并记住。
JSON_OUTPUT_KEY = "_xlt_json_output"
# 这个键是翻译请求的采样温度（细则 Q6，core.sampling）：chat 和 Responses 都写成 temperature。
# 服务商不认就去掉重发并记住。
TEMPERATURE_KEY = "_xlt_temperature"
# 这个键是跨服务商自适应思考档位上下文（provider / base_url / thinking），按路线翻译为
# reasoning_effort / reasoning.effort / enable_thinking / thinking 等参数；400/422 静默剥离并记住。
THINKING_KEY = "_xlt_thinking"


def _thinking_params_in(payload: dict) -> frozenset[str]:
    return frozenset(k for k in payload if k in THINKING_REQUEST_PARAM_NAMES)


def _payload(route: Route, model: str, system: str, user: str, extra: dict | None = None, *, base_url: str = "") -> dict:
    extra = dict(extra or {})
    json_output = bool(extra.pop(JSON_OUTPUT_KEY, False))
    temperature = extra.pop(TEMPERATURE_KEY, None)
    thinking_spec = extra.pop(THINKING_KEY, None)
    stable, volatile = split_system(system)
    text = "\n\n".join(part for part in (stable, volatile) if part)
    family = model_cache_family(model)
    resolved_base_url = base_url or (
        str(thinking_spec.get("base_url") or "") if isinstance(thinking_spec, dict) else ""
    )
    thinking_blocked = is_thinking_unsupported(resolved_base_url, model)
    if route.mode == "chat":
        system_content: str | list = text
        if family == FAMILY_CLAUDE and stable and "cache_control" not in route.omitted:
            # Claude 只缓存打了标记的那段之前的内容：标记打在固定段末尾。
            system_content = [{"type": "text", "text": stable, "cache_control": {"type": "ephemeral"}}]
            if volatile:
                system_content.append({"type": "text", "text": volatile})
        body = {"model": model, "messages": [{"role": "system", "content": system_content}, {"role": "user", "content": user}]}
        # 服务商自有的 chat 参数（百炼的 enable_thinking）。只加在 chat 上：Responses
        # 不认这些写法。
        body.update(extra)
        if json_output:
            body["response_format"] = {"type": "json_object"}
        if streaming_enabled(route.url) and "stream" not in route.omitted:
            # 流式接收，最后带上用量给账本（细则第八节）。服务商不认就按参数协商去掉。
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
    else:
        body = {"model": model, "instructions": text, "input": [{"role": "user", "content": [{"type": "input_text", "text": user}]}], "store": False, "stream": True}
        if json_output:
            body["text"] = {"format": {"type": "json_object"}}
    if isinstance(thinking_spec, dict) and not thinking_blocked:
        thinking_params = build_openai_compatible_thinking_params(
            provider=str(thinking_spec.get("provider") or ""),
            base_url=resolved_base_url,
            model=model,
            thinking=str(thinking_spec.get("thinking") or "auto"),
            route_mode=route.mode,
        )
        for key, value in thinking_params.items():
            body.setdefault(key, value)
    if thinking_blocked:
        for key in THINKING_REQUEST_PARAM_NAMES:
            body.pop(key, None)
    if temperature is not None:
        body["temperature"] = temperature
    if family == FAMILY_OPENAI:
        body["prompt_cache_key"] = prompt_cache_key(model, stable)
    elif family == FAMILY_GROK:
        # Grok 靠这个请求头把同一前缀的请求送到同一台机器，不带时命中率可能接近零。
        body[_HEADERS_KEY] = {"x-grok-conv-id": grok_conversation_id(model, stable)}
    return {k: v for k, v in body.items() if k not in route.omitted}


def _sent_cache_hints(route: Route, payload: dict) -> frozenset[str]:
    """这次请求实际带了、还没被这条路线去掉的缓存标识。"""
    sent = set()
    if "prompt_cache_key" in payload:
        sent.add("prompt_cache_key")
    messages = payload.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[0].get("content"), list):
        sent.add("cache_control")
    return frozenset(sent - route.omitted)


def _request_headers(payload: dict, api_key: str) -> tuple[dict, dict]:
    payload = dict(payload)
    headers = {"Content-Type": "application/json", **(payload.pop(_HEADERS_KEY, None) or {})}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers, payload


def _timeout() -> httpx.Timeout:
    return httpx.Timeout(connect=CONNECT_TIMEOUT, read=READ_TIMEOUT, write=30.0, pool=CONNECT_TIMEOUT)


async def _exchange(client, route: Route, headers: dict, payload: dict, budget: RequestBudget,
                    on_response: Callable[[], None] | None = None) -> str:
    async with client.stream("POST", route.url, headers=headers, json=payload, timeout=_timeout()) as response:
        if on_response is not None:
            on_response()
        if response.status_code >= 300:
            try:
                await response.aread()
            except httpx.DecodingError:
                # 错误正文解不开（反馈 #35：DeepSeek 拒绝密钥的 401 标着压缩、正文却没压缩），
                # 正文只是补充说明，结论在状态码上：丢掉正文、保留状态码，不让一句
                # 「Error -3 while decompressing data」盖掉「密钥被拒」。
                response = httpx.Response(
                    response.status_code,
                    headers=_decoded_headers(response.headers),
                    request=response.request,
                )
            response.raise_for_status()
        if "text/event-stream" in response.headers.get("content-type", "").lower():
            if streaming_enabled(route.url):
                return await _read_stream(response, route, budget)
            if route.mode != "responses":
                raise TextTransportError("非流式 Chat 请求返回了未约定的事件流")
            parser = ResponsesEvents()
            async for line in response.aiter_lines():
                budget.check()
                parser.feed(line)
                if parser.text is not None:
                    break
            text = parser.finish()
            record_usage(parser.usage)
            return text
        await response.aread()
        try:
            payload = response.json()
        except ValueError as exc:
            raise TextTransportError("HTTP 200 正文不是有效 JSON 或 Responses 事件流") from exc
        text = _response_text(payload) if route.mode == "responses" else extract_chat_text(payload)
        if isinstance(payload, dict):
            record_usage(payload.get("usage"))
        return text


async def _stream_lines(response: httpx.Response):
    """按字节攒到换行再解码：分片切在一个字中间也不会解坏（细则第八节）。"""
    buffer = b""
    async for chunk in response.aiter_bytes():
        buffer += chunk
        while (cut := buffer.find(b"\n")) >= 0:
            line, buffer = buffer[:cut], buffer[cut + 1:]
            yield line.rstrip(b"\r").decode("utf-8", errors="replace")
    if buffer:
        yield buffer.rstrip(b"\r").decode("utf-8", errors="replace")


async def _read_stream(response: httpx.Response, route: Route, budget: RequestBudget) -> str:
    """一边收一边解析流式回答（工作包 3c）。

    超时按「多久没收到新内容」算：第一段内容前最多等 FIRST_CONTENT_TIMEOUT，之后每段之间
    最多 IDLE_TIMEOUT；总时长仍归 ``budget`` 管。中途断开、超时、超总时长时，已收到的正文
    放进错误的 ``partial_text``，由调用方收下完整的几条、只重问剩下的。用户按停止时不带。
    """
    parser = ChatEvents() if route.mode == "chat" else ResponsesEvents()
    budget.received = lambda: parser.partial
    lines = _stream_lines(response)
    got_content = False
    started = last_line = last_progress = time.monotonic()
    finished_at: float | None = None
    # 只记形状不记内容（客户文件的译文不进日志）：给「流为什么没正常结束」留个底。
    stats = {"lines": 0, "data": 0, "bytes": 0, "max_gap": 0.0, "last_keys": ""}
    try:
        return await _read_stream_body(
            parser, lines, budget, stats, started=started, last_line=last_line,
            last_progress=last_progress, got_content=got_content, finished_at=finished_at,
        )
    except TextTransportError as exc:
        error = getattr(parser, "error", None)
        if error and not parser.partial:
            # 还没写正文就在流里报错（中转站限流时回 200 加一个错误事件，不回 429）：
            # 当成同样的 HTTP 错误处理，限流、密钥被拒、服务端出错各走原来的路。
            status = _stream_error_status(error)
            logger.debug(f"[网络] 流里报错，按 HTTP {status} 处理：{_error_summary(error)}")
            body = httpx.Response(status, json={"error": error}, request=response.request)
            raise httpx.HTTPStatusError(
                f"流式回答报错（按 HTTP {status} 处理）", request=response.request, response=body,
            ) from exc
        if exc.kind != "cancelled":
            logger.warning(
                f"[网络] 流式回答没有正常结束（{exc.kind}）：{route.mode}，"
                f"{round(time.monotonic() - started, 1)} 秒，{stats['lines']} 行 / {stats['data']} 个事件 / "
                f"{stats['bytes']} 字节，最长间隔 {round(stats['max_gap'], 1)} 秒，"
                f"结束原因 {getattr(parser, 'finish_reason', None)!r}，[DONE] {getattr(parser, 'done', None)}，"
                f"用量 {'有' if parser.usage else '无'}，最后一个事件的键 {stats['last_keys'] or '-'}，"
                f"已收到 {len(parser.partial)} 字；{type(exc.__cause__).__name__ if exc.__cause__ else '-'}"
                + (f"；错误事件 {_error_summary(getattr(parser, 'error', None))}" if getattr(parser, "error", None) else "")
            )
        raise
    finally:
        await lines.aclose()


def _stream_error_status(error: object) -> int:
    """流里错误事件相当于哪个 HTTP 状态码：有就用它给的，没有按类型猜，猜不出算 502（服务端出错）。"""
    if isinstance(error, dict):
        for key in ("status", "status_code", "code"):
            value = error.get(key)
            if isinstance(value, int | str) and str(value).isdigit() and 400 <= int(value) <= 599:
                return int(value)
        text = " ".join(str(error.get(k) or "") for k in ("type", "code")).casefold()
    else:
        text = str(error or "").casefold()
    if "insufficient_quota" in text or "billing" in text:
        return 402
    if "rate_limit" in text or "too_many" in text or "concurrency" in text:
        return 429
    if "invalid_api_key" in text or "authentication" in text or "unauthorized" in text:
        return 401
    if "permission" in text:
        return 403
    if "invalid_request" in text or "bad_request" in text or "context_length" in text:
        return 400
    return 502


def _error_summary(error: object) -> str:
    """流里错误事件的类型、代码和开头一段说明（服务端写的，截短）。"""
    if not isinstance(error, dict):
        return str(error)[:160]
    return " / ".join(str(error.get(k))[:160] for k in ("type", "code", "status", "message") if error.get(k) is not None)


def _idle_timeout_error(limit: float, parser) -> TextTransportError:
    return TextTransportError(
        f"read_timeout：模型 {round(limit)} 秒没有返回新内容；已收到的完整条目先收下。",
        kind="read_timeout",
        partial_text=parser.partial,
    )


async def _read_stream_body(parser, lines, budget: RequestBudget, stats: dict, *, started: float,
                            last_line: float, last_progress: float, got_content: bool,
                            finished_at: float | None) -> str:
    try:
        while True:
            left = budget.check()
            if finished_at is not None:
                limit, since = AFTER_FINISH_WAIT, finished_at
            else:
                limit, since = (IDLE_TIMEOUT if got_content else FIRST_CONTENT_TIMEOUT), last_progress
            wait = since + limit - time.monotonic()
            if wait <= 0:
                if finished_at is not None:
                    break
                raise _idle_timeout_error(limit, parser)
            try:
                line = await asyncio.wait_for(lines.__anext__(), timeout=min(wait, left))
            except StopAsyncIteration:
                break
            except TimeoutError:
                # 超时会取消正在读的那一行，这条流就读不下去了，不能回到开头接着读（接着读只会
                # 读到「流已结束」，被当成中途断开）。Windows 的时钟粒度约 15 毫秒，回到开头时
                # 可能还差一点没「到点」，所以在这里直接按先到的那个限额报。
                if left <= wait:
                    budget.check()
                    raise budget.total_timeout_error() from None
                if finished_at is not None:
                    break
                raise _idle_timeout_error(limit, parser) from None
            now = time.monotonic()
            stats["lines"] += 1
            stats["bytes"] += len(line.encode("utf-8")) + 1
            stats["max_gap"] = max(stats["max_gap"], now - last_line)
            last_line = now
            if line.startswith("data:"):
                stats["data"] += 1
                try:
                    shape = json.loads(line[5:].strip())
                    stats["last_keys"] = ",".join(sorted(shape)) if isinstance(shape, dict) else type(shape).__name__
                except ValueError:
                    stats["last_keys"] = "[DONE]" if line[5:].strip() == "[DONE]" else "(不是 JSON)"
            parser.feed(line)
            if parser.progressed:
                got_content = True
                last_progress = time.monotonic()
            if isinstance(parser, ResponsesEvents) and parser.done:
                break
            if isinstance(parser, ChatEvents):
                if parser.done:
                    break
                if parser.finished and finished_at is None:
                    finished_at = time.monotonic()
    except TextTransportError as exc:
        if exc.kind == "cancelled" or exc.partial_text:
            raise
        raise TextTransportError(str(exc), kind=exc.kind, partial_text=parser.partial) from exc
    except httpx.TimeoutException as exc:
        raise TextTransportError(
            "read_timeout：请求超时，已收到的完整条目先收下。", kind="read_timeout", partial_text=parser.partial
        ) from exc
    except (httpx.ReadError, httpx.RemoteProtocolError) as exc:
        raise TextTransportError(
            "响应读取中断，已收到的完整条目先收下，其余重问。", kind="incomplete", partial_text=parser.partial
        ) from exc
    text = parser.finish()
    record_usage(parser.usage)
    return text


# 复用的连接被对面悄悄断了：请求刚发出去就断、一个字节的回复都没收到。这种在多少秒内
# 出现才算「坏连接」、换新连接重发一次【初始值】。坏连接是一发出去就断（一个来回的时间），
# 而真的处理了半天才断的不能重发（服务端可能已经算过、计过费），所以只认很快就断的。
STALE_CONNECTION_SECONDS = 2.0
_STALE_CONNECTION_ERRORS = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)


async def _send_pooled(client, route: Route, headers: dict, payload: dict, budget: RequestBudget) -> str:
    for attempt in (1, 2):
        answered = False

        def mark() -> None:
            nonlocal answered
            answered = True

        started = time.monotonic()
        try:
            return await _exchange(client, route, headers, payload, budget, on_response=mark)
        except _STALE_CONNECTION_ERRORS as exc:
            if answered or attempt > 1 or time.monotonic() - started > STALE_CONNECTION_SECONDS:
                raise
            # 不计入失败、不占重试次数（budget.take 只在 _send 开头调一次）。
            logger.debug(f"[网络] 复用的连接已被对面断开（{type(exc).__name__}），换新连接重发一次")
    raise AssertionError("unreachable")


def _send(route, api_key, payload, budget):
    budget.take()
    budget.received = None
    try:
        headers, body = _request_headers(payload, api_key)
        return http_pool.run(
            route.url,
            lambda client: _send_pooled(client, route, headers, body, budget),
            check=budget.check,
        )
    except httpx.TimeoutException as exc:
        kind = "connect_timeout" if isinstance(exc, httpx.ConnectTimeout) else "read_timeout"
        raise TextTransportError(f"{kind}：请求超时，未确定服务是否已执行；不自动切换协议。", kind=kind) from exc
    except (httpx.ReadError, httpx.RemoteProtocolError) as exc:
        raise TextTransportError("响应读取中断，未取得完整结果；不自动重发。", kind="incomplete") from exc
    except concurrent.futures.CancelledError as exc:
        # 常驻连接池被关掉（引擎退出）时在途的请求。
        raise TextTransportError("请求已取消。", kind="cancelled") from exc
    except TextTransportError as exc:
        # 超了总时长、由外面的轮询先发现：带上流式已收到的部分（用户按停止的不带）。
        if exc.kind == "total_timeout" and not exc.partial_text and budget.received is not None:
            raise TextTransportError(str(exc), kind=exc.kind, partial_text=budget.received()) from exc
        raise
    finally:
        budget.received = None


def _sleep_within(budget: RequestBudget, seconds: float) -> None:
    """睡 ``seconds`` 秒，期间照样响应停止和总时限。"""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        time.sleep(min(0.05, left, budget.check()))


def request_text(*, base_url: str, api_key: str, model: str, system: str, user: str,
                 api_mode: str = "auto", connection_id: str = "", total_seconds=None,
                 should_stop=None, model_role: str = "translation",
                 chat_extra: dict | None = None) -> tuple[str, Route]:
    if connection_id:
        from core.model_auto_upgrade import effective_model_after_rollback

        model = effective_model_after_rollback(connection_id, model, base_url, model_role)
    if total_seconds is None:
        # 没指定就按这批的大小放宽（工作包 3c）；本地模型照旧 TOTAL_TIMEOUT。
        total_seconds = total_seconds_for(user) if streaming_enabled(base_url) else TOTAL_TIMEOUT
    mode = normalize_api_mode(api_mode)
    routes = candidate_routes(base_url, mode)
    identity = hashlib.sha256(json.dumps([connection_id, base_url, model, mode, hashlib.sha256(api_key.encode()).hexdigest(), chat_extra or {}], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    tried_first_route = False
    with request_budget(seconds=total_seconds, should_stop=should_stop) as budget:
        while True:
            with _LOCK:
                now = time.monotonic()
                for key, entry in list(_CACHE.items()):
                    if entry.event.is_set() and entry.expires <= now:
                        del _CACHE[key]
                found = _CACHE.get(identity)
                leader = found is None
                entry = _Entry() if found is None else found
                if leader:
                    _CACHE[identity] = entry
            if leader:
                break
            if not tried_first_route and not entry.event.is_set():
                # 线路还没定（冷启动）：不干等先发的那个整批译完，自己先按第一条候选线路发。
                # 绝大多数服务第一条就对，30 路同时开头不再变成「1 路 + 29 路」两轮。
                # 只有碰上要协商的回复（线路不对、参数不认、模型不认）才回头等先发的结论。
                tried_first_route = True
                first = routes[0]
                try:
                    return _send(first, api_key, _payload(first, model, system, user, chat_extra, base_url=base_url), budget), first
                except httpx.HTTPStatusError as exc:
                    if classify_http_error(exc)[0] in {"credential", "transient"}:
                        raise _sanitize_error(exc, api_key) from exc
                except Exception as exc:
                    raise _sanitize_error(exc, api_key) from exc
            # Time spent waiting for the leader's answer is not this request's
            # own: give it back, or a burst of parallel batches all start their
            # real send with whatever the leader's slow batch left them.
            wait_started = time.monotonic()
            waited = not entry.event.is_set()
            while not entry.event.wait(min(0.05, budget.check())):
                pass
            budget.deadline += time.monotonic() - wait_started
            if not entry.error and entry.route is None:
                # 先发的那个既没拿到结果也没留下错误（被中断了）：不是这一个请求的结论，重新选一个先发
                # （以前接着用它的 route，报「'NoneType' object has no attribute 'mode'」，讲义 Mac 复查 2026-11-29）
                continue
            if not entry.error:
                break
            failure = _failure_kind(entry.error)
            if failure in _OWN_REQUEST_FAILURES:
                # The leader's own batch was too slow or cut off; that is no reason
                # to fail this one.  Elect again: the leader dropped its entry.
                continue
            if not waited or failure in _SHARED_FAILURES:
                # 刚失败 2 秒内新来的请求照收这个失败，免得一窝蜂冲向刚出错的服务。
                break
            # 在等的时候先发的那个失败了，但这个失败不是每个请求都必然碰上的（限流、5xx、连不上、
            # 被它自己的任务停掉……）：不原样照收，错开一点各自重新探路。
            _sleep_within(budget, random.uniform(0.0, REPROBE_SPREAD_SECONDS))
            with _LOCK:
                if _CACHE.get(identity) is entry:
                    del _CACHE[identity]
            tried_first_route = False
        if not leader:
            if entry.error:
                error_kind = (
                    classify_http_error(entry.error)[0]
                    if isinstance(entry.error, httpx.HTTPStatusError)
                    else getattr(entry.error, "kind", "")
                )
                if error_kind == "model" and connection_id:
                    from core.model_auto_upgrade import effective_model_after_rollback

                    predecessor = effective_model_after_rollback(
                        connection_id, model, base_url, model_role,
                    )
                    if predecessor != model:
                        return request_text(
                            base_url=base_url, api_key=api_key, model=predecessor,
                            system=system, user=user, api_mode=api_mode,
                            connection_id=connection_id, total_seconds=total_seconds,
                            should_stop=should_stop, model_role=model_role,
                            chat_extra=chat_extra,
                        )
                raise _copy_cached_error(entry.error)
            routes = [entry.route] + [r for r in routes if r != entry.route]
        try:
            # Cached success runs concurrently. If capability changes, invalidate and
            # fail this call; the next call elects a single revalidation leader.
            if not leader:
                route = routes[0]
                sent_payload = _payload(route, model, system, user, chat_extra, base_url=base_url)
                try:
                    text = _send(route, api_key, sent_payload, budget)
                    # 线路记录用着就续期：成功一次就把 10 分钟往后推，长任务不再每 10 分钟排一次队。
                    with _LOCK:
                        entry.expires = max(entry.expires, time.monotonic() + ROUTE_TTL_SECONDS)
                    return text, route
                except httpx.HTTPStatusError as exc:
                    err_kind, err_param = classify_http_error(exc)
                    thinking_sent = _thinking_params_in(sent_payload)
                    if (
                        thinking_sent
                        and exc.response.status_code in {400, 422}
                        and err_kind not in {"credential", "transient", "model", CONTEXT_LENGTH_EXCEEDED}
                        and budget.remaining > 0
                    ):
                        mark_thinking_unsupported(base_url, model)
                        logger.warning(
                            f"[网络] 缓存路线收到 HTTP {exc.response.status_code}，"
                            f"已静默剥离思考参数 {sorted(thinking_sent)} 并重发（{model}）"
                        )
                        fallback_route = Route(route.mode, route.url, route.omitted | thinking_sent)
                        with _LOCK:
                            if _CACHE.get(identity) is entry:
                                entry.route = fallback_route
                        text = _send(
                            fallback_route,
                            api_key,
                            _payload(fallback_route, model, system, user, chat_extra, base_url=base_url),
                            budget,
                        )
                        return text, fallback_route
                    if err_kind in {"route", "parameter"}:
                        with _LOCK:
                            if _CACHE.get(identity) is entry:
                                del _CACHE[identity]
                            if budget.remaining <= 0:
                                raise TextTransportError("协议候选已耗尽。", kind="budget_exhausted") from exc
                    raise
            # Keep a local attempt cap as well as the wall-clock budget. The
            # latter is deliberately consumed by _send; the local counter
            # also protects callers that replace _send in tests/integrations.
            send_attempts = 0
            for route_index, route in enumerate(routes):
                if route is None:
                    continue
                while True:
                    sent_payload = _payload(route, model, system, user, chat_extra, base_url=base_url)
                    try:
                        send_attempts += 1
                        text = _send(route, api_key, sent_payload, budget)
                        entry.route = route
                        entry.expires = time.monotonic() + ROUTE_TTL_SECONDS
                        return text, route
                    except httpx.HTTPStatusError as exc:
                        kind, param = classify_http_error(exc)
                        if budget.remaining <= 0 or send_attempts >= MAX_SENDS:
                            raise TextTransportError("协议候选已耗尽。", kind="budget_exhausted") from exc
                        if kind == "parameter" and param in sent_payload and param not in route.omitted:
                            drop = {param}
                            if param in THINKING_REQUEST_PARAM_NAMES:
                                drop |= _thinking_params_in(sent_payload)
                                mark_thinking_unsupported(base_url, model)
                                logger.warning(
                                    f"[网络] 网关拒绝思考参数 {param}，已静默剥离并记住该端点（{model}）"
                                )
                            route = Route(route.mode, route.url, route.omitted | drop)
                            continue
                        thinking_sent = _thinking_params_in(sent_payload) - route.omitted
                        if (
                            thinking_sent
                            and exc.response.status_code in {400, 422}
                            and kind not in {"credential", "transient", "model", CONTEXT_LENGTH_EXCEEDED}
                        ):
                            mark_thinking_unsupported(base_url, model)
                            logger.warning(
                                f"[网络] 网关返回 HTTP {exc.response.status_code}，"
                                f"已静默剥离思考参数 {sorted(thinking_sent)} 并重发（{model}）"
                            )
                            route = Route(route.mode, route.url, route.omitted | thinking_sent)
                            continue
                        hints = _sent_cache_hints(route, sent_payload)
                        if hints and exc.response.status_code in {400, 422} and kind not in {"credential", "transient", "model"}:
                            route = Route(route.mode, route.url, route.omitted | hints)
                            continue
                        if mode == "auto" and kind == "route" and route != routes[-1]:
                            break
                        raise
            raise TextTransportError("协议候选已耗尽。", kind="budget_exhausted")
        except Exception as exc:
            if leader:
                # Retain only sanitized failures; no request payloads or credentials.
                entry.error = _sanitize_error(exc, api_key)
                entry.expires = time.monotonic() + FAILED_REQUEST_CACHE_SECONDS
                if _failure_kind(entry.error) in _OWN_REQUEST_FAILURES:
                    with _LOCK:
                        if _CACHE.get(identity) is entry:
                            del _CACHE[identity]
            # A candidate promoted by this app can become unavailable
            # unavailable after startup.  Restore its predecessor only for a
            # definitive model error, then safely retry this same text request.
            # A rejected model has not processed the user's request, unlike a
            # timeout or incomplete response, so this replay cannot duplicate
            # a translation that may already have run.
            kind = (
                classify_http_error(exc)[0]
                if isinstance(exc, httpx.HTTPStatusError)
                else getattr(exc, "kind", "")
            )
            if kind == "model" and connection_id:
                from core.model_auto_upgrade import rollback_upgraded_model

                try:
                    previous_model = rollback_upgraded_model(
                        connection_id, model, base_url, api_key=api_key,
                        model_role=model_role,
                    )
                except Exception:
                    previous_model = ""
                if previous_model and budget.remaining > 0:
                    return request_text(
                        base_url=base_url, api_key=api_key, model=previous_model,
                        system=system, user=user, api_mode=api_mode,
                        connection_id=connection_id, total_seconds=total_seconds,
                        should_stop=should_stop, model_role=model_role,
                        chat_extra=chat_extra,
                    )
            if leader:
                raise _copy_cached_error(entry.error) from exc
            raise _sanitize_error(exc, api_key) from exc
        finally:
            if leader:
                if entry.route is None and entry.error is None:
                    with _LOCK:
                        if _CACHE.get(identity) is entry:
                            del _CACHE[identity]
                entry.event.set()
