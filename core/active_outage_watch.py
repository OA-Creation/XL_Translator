"""这个任务的 ``core.outage_stop.OutageWatch``：一个随任务线程走的 ContextVar。

单独放一个不引用别的模块的文件（和 ``core.user_rules.active`` 一样）：``core.call_ledger`` 把它和账本
一起带进工作线程。
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

ACTIVE_WATCH: ContextVar[Any] = ContextVar("outage_watch", default=None)
