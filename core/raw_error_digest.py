"""接口出错时给任务日志留的一小段「原话」：HTTP 状态码 + 接口返回正文的开头（脱敏）。

任务日志（运行日志、反馈包里的 log.txt）以前只留换成人话的那句，比如「接口所在的服务暂时
不可用」。反馈 #39 里用户的中转站每次都回 503，可日志里看不到中转站到底说了什么（「没有
可用渠道」还是「分组已停用」），只能猜。反馈 #40 里生图接口两次回 200 却没有图，也看不出
它回了什么。

这里只拼那一小段，不决定给用户看哪句话：人话照旧由 ``core.user_facing_errors`` 给，
这段附在同一行后面的括号里。拼的时候：

* 正文只取前 200 个字；
* 密钥、Bearer 令牌、``key=…`` 一类的参数、32 位以上的长串都换成 ``[redacted]``；
* 「content: / text: / prompt:」这类写法里的半角冒号换成全角，免得整行被任务日志当成
  「引用了正文」整条换掉（``core.task_logger.sanitize_task_log_message``）。
"""
from __future__ import annotations

import json
import re
from typing import Any

from loguru import logger

from core.task_logger import _API_SECRET_RE, _CONTENT_MARKER_RE

__all__ = [
    "BODY_LIMIT",
    "ImageResponseWithoutImage",
    "raw_error_digest",
    "summarize_payload",
    "with_raw_digest",
]

BODY_LIMIT = 200

_QUERY_SECRET_RE = re.compile(
    r"(?i)\b((?:api[_-]?)?key|access_token|refresh_token|id_token|token|secret|password|x-management-key|management_key)=([^&\s\"']+)"
)
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-+/=]{32,}")


class ImageResponseWithoutImage(ValueError):
    """生图接口回了（HTTP 200），内容里却没有图片。

    消息照旧是「……已响应，但没有返回可用图片。」：``looks_like_wrong_image_model`` 认的就是这
    句话。``summary`` 是回的内容的脱敏摘要，写进任务日志用。
    """

    def __init__(self, message: str, *, summary: str = "", status_code: int | None = 200) -> None:
        super().__init__(message)
        self.summary = summary
        self.status_code = status_code


def _clean(text: str, limit: int = BODY_LIMIT) -> str:
    text = " ".join(str(text or "").split())
    text = _API_SECRET_RE.sub("[redacted]", text)
    text = _QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}=[redacted]", text)
    text = _LONG_TOKEN_RE.sub("[redacted]", text)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    # 半角冒号/等号换成全角：日志里看得懂，又不会被当成「引用正文」整行丢掉。
    return _CONTENT_MARKER_RE.sub(lambda m: m.group(0)[:-1] + ("：" if m.group(0)[-1] == ":" else "＝"), text)


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in seen and len(seen) < 8:
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


def _status_and_body(item: BaseException) -> tuple[int | None, str] | None:
    response = getattr(item, "response", None)
    status = getattr(response, "status_code", None) if response is not None else None
    if status is None:
        status = getattr(item, "status_code", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    body = ""
    if response is not None:
        try:
            body = str(getattr(response, "text", "") or "")
        except Exception as exc:  # noqa: BLE001 - 读过一次的流读不回来，只留状态码
            logger.debug(f"读不到接口返回的正文：{exc!r}")
            body = ""
    if not body:
        raw_body = getattr(item, "body", None)
        if raw_body:
            try:
                body = json.dumps(raw_body, ensure_ascii=False)
            except (TypeError, ValueError):
                body = str(raw_body)
    if status is None and not body:
        return None
    return status, body


def raw_error_digest(exc: BaseException | None) -> str:
    """「HTTP 503，接口原文：{...}」；认不出 HTTP 状态或正文时返回空串。"""
    if exc is None or not isinstance(exc, BaseException):
        return ""
    for item in _chain(exc):
        if isinstance(item, ImageResponseWithoutImage):
            status = f"HTTP {item.status_code}，" if item.status_code else ""
            return f"{status}接口返回：{_clean(item.summary) or '（空）'}"
    for item in _chain(exc):
        found = _status_and_body(item)
        if found is None:
            continue
        status, body = found
        parts = []
        if status is not None:
            parts.append(f"HTTP {status}")
        body = _clean(body)
        parts.append(f"接口原文：{body}" if body else "接口原文为空")
        return "，".join(parts)
    return ""


def with_raw_digest(reason: str, exc: BaseException | None) -> str:
    """在人话后面括上原话；没有原话时原样返回。"""
    digest = raw_error_digest(exc)
    if not digest:
        return reason
    return f"{reason}（{digest}）"


def summarize_payload(payload: Any, *, limit: int = BODY_LIMIT) -> str:
    """接口回的 JSON 缩成一行：长字符串（多半是 base64 或模型回的话）只留开头和长度。"""

    def shrink(value: Any, depth: int) -> Any:
        if depth > 8:
            return "…"
        if isinstance(value, dict):
            return {str(key): shrink(item, depth + 1) for key, item in list(value.items())[:12]}
        if isinstance(value, list):
            items = [shrink(item, depth + 1) for item in value[:3]]
            if len(value) > 3:
                items.append(f"…共 {len(value)} 项")
            return items
        if isinstance(value, str) and len(value) > 60:
            return f"{value[:40]}…({len(value)} 字)"
        return value

    if isinstance(payload, (dict, list)):
        try:
            text = json.dumps(shrink(payload, 0), ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            text = str(payload)
    else:
        text = str(payload or "")
    return _clean(text, limit)
