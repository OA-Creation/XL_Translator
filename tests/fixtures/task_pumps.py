"""Wait for the task center's message threads (``api-task-*``) that a test started.

A fake runner that never finishes leaves its thread polling for the rest of the
session.  Once a later test replaces ``time.sleep`` with a mock, such a thread
spins without pause and the mock records every call: the worker slows down more
than ten times and uses gigabytes of memory.
"""

from __future__ import annotations

import threading


def join_task_pumps(timeout: float = 30.0) -> None:
    """Call after telling the fake runners to finish; fails if one keeps running."""
    pumps = [thread for thread in threading.enumerate() if thread.name.startswith("api-task-")]
    for thread in pumps:
        thread.join(timeout)
    alive = [thread.name for thread in pumps if thread.is_alive()]
    assert not alive, f"任务消息线程没有退出：{alive}"
