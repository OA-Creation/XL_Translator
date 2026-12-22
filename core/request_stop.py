"""文本请求的停止信号：由 ``core.text_transport`` 读取，单独成模块，底层代码引用它不会多出循环依赖。"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from functools import wraps

_SHOULD_STOP: ContextVar[Callable[[], bool] | None] = ContextVar("text_request_should_stop", default=None)


def cancellable_text_operation(fn):
    """Let every request made inside ``fn`` honour its ``should_stop``.

    Only the stop signal is shared.  Each request still gets its own time and
    attempt budget: this used to wrap a whole batch, so a resend, a split half
    or a backup connection inherited whatever the first slow attempt had left
    (feedback FB-20261013-UVW95F: a 120 s read timeout left the resend 60 s,
    then nothing, and the batch was kept as source text).
    """
    @wraps(fn)
    def wrapped(*args, **kwargs):
        token = _SHOULD_STOP.set(kwargs.get("should_stop") or _SHOULD_STOP.get())
        try:
            return fn(*args, **kwargs)
        finally:
            _SHOULD_STOP.reset(token)
    return wrapped
