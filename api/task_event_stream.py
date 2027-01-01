"""几个任务共用一条事件流（``GET /api/task-events``）。

界面和侧车之间是 HTTP/1.1，浏览器内核对同一个地址最多同时开 6 条连接。每个订阅各占一条时，
三类任务一起跑就占满了，「停止」之类的请求只能排队。这里把全部订阅合进一条。
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Generator, Sequence
from typing import Any

# 把 WebKit 攒着不交出的小块事件推出去（见 TaskManager._iter_task_sse）。2 KB 在本机回环上可以忽略。
SSE_FLUSH_PADDING = ":" + " " * 2048 + "\n\n"
KEEPALIVE_SECONDS = 15


class EventSignal:
    """任何一个任务有了新事件就响一次。等的人先记下 ``seen``，看完各任务再等，中间响过的不会漏。"""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._count = 0

    def seen(self) -> int:
        with self._condition:
            return self._count

    def notify(self) -> None:
        with self._condition:
            self._count += 1
            self._condition.notify_all()

    def wait(self, seen: int, timeout: float) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: self._count != seen, timeout)


def events_after(task: Any, cursor: int) -> list[dict[str, Any]]:
    """编号大于 ``cursor`` 的事件；调用方持有 ``task.condition``。

    编号连续，按位置取。终态可能已删去前缀，落后的订阅从保留的首条接上。
    """
    events = task.events
    return events[max(0, cursor + 1 - events[0]["id"]):] if events else []


def sse_event(event: dict[str, Any]) -> str:
    payload = json.dumps(event["data"], ensure_ascii=False, separators=(",", ":"))
    return f"id: {event['id']}\nevent: {event['type']}\ndata: {payload}\n\n"


def iter_shared_sse(
    subscriptions: Sequence[tuple[Any, int]],
    *,
    signal: EventSignal,
    shutting_down: Callable[[], bool],
) -> Generator[str, None, None]:
    """每条订阅是（任务或 None, 已经收到的事件编号），在流里用它的序号 ``sub: n`` 认。

    除了任务自己的事件，每条订阅先收到 ``sub_open``（任务不在了是 ``sub_missing``），
    任务结束、事件发完后收到 ``sub_end``。全部结束后流关闭。
    """
    live: dict[int, tuple[Any, int]] = {}
    for index, (task, cursor) in enumerate(subscriptions):
        if task is not None:
            live[index] = (task, cursor)
        yield f"sub: {index}\nevent: {'sub_missing' if task is None else 'sub_open'}\ndata: {{}}\n\n"
    yield SSE_FLUSH_PADDING
    while live:
        seen = signal.seen()
        sent = False
        for index, (task, cursor) in list(live.items()):
            with task.condition:
                pending = events_after(task, cursor)
                terminal = task.terminal
            for event in pending:
                yield f"sub: {index}\n{sse_event(event)}"
            if terminal:
                del live[index]
                yield f"sub: {index}\nevent: sub_end\ndata: {{}}\n\n"
            elif pending:
                live[index] = (task, pending[-1]["id"])
            sent = sent or terminal or bool(pending)
        if sent:
            yield SSE_FLUSH_PADDING
        elif shutting_down():
            return
        elif not signal.wait(seen, KEEPALIVE_SECONDS):
            yield ": keepalive\n\n"
