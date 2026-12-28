"""刚保存的密钥可以撤回：旧密钥只在内存里留几秒，到时间就丢掉。

旧密钥不写文件、不进日志、不发给界面；界面只拿到一个凭证。软件关了就不能再撤回。
"""
from __future__ import annotations

import threading
import uuid
from collections.abc import Callable

from settings import KeyChanges

# 界面上「撤回」显示 8 秒（ui/src/key-undo.ts）；多留 2 秒给最后一刻才点的请求。
HOLD_SECONDS = 10.0

_lock = threading.Lock()
_held: dict[str, KeyChanges] = {}
_timers: dict[str, threading.Timer] = {}


class KeyUndoError(ValueError):
    """撤不回来了，消息直接给用户看。"""


def offer(changes: KeyChanges, *, extend: str = "") -> dict[str, object] | None:
    """记下一次保存前的密钥，返回给界面的凭证；密钥没有变化时返回 None。

    ``extend``：同一次保存里前一步拿到的凭证，两步并成一次撤回。
    同一条连接几秒内存了两次，就是两次撤回，和平常按两下 ⌘Z 一样一步一步退。
    """
    with _lock:
        merged = {
            scope: change for scope, change in {**_drop(extend), **changes}.items() if change[0] != change[1]
        }
        if not merged:
            return None
        token = uuid.uuid4().hex
        _hold(token, merged)
        return {"token": token, "replaced": any(before[0] for before, _after in merged.values())}


def undo(token: str, apply: Callable[[KeyChanges], KeyChanges]) -> None:
    """放回保存前的密钥。``apply`` 真正去改；写不进文件时凭证重新计时，可以再点一次。"""
    with _lock:
        changes = _drop(token)
        if not changes:
            raise KeyUndoError("已超过可以撤回的时间，密钥没有改动。")
        try:
            restored = apply(changes)
        except Exception:
            _hold(token, changes)
            raise
        if not restored:
            raise KeyUndoError("这条连接的密钥之后又改过，没有撤回。")
        # 另一条连接随后也改了同一服务商的共用密钥：它撤回时不能回到这里刚撤掉的那把。
        for held in _held.values():
            for scope, (before, after) in changes.items():
                if scope not in restored and scope in held and held[scope][0] == after:
                    held[scope] = before, held[scope][1]


def _hold(token: str, changes: KeyChanges) -> None:
    timer = threading.Timer(HOLD_SECONDS, _expire, (token,))
    timer.daemon = True
    _held[token] = changes
    _timers[token] = timer
    timer.start()


def _drop(token: str) -> KeyChanges:
    timer = _timers.pop(token, None)
    if timer is not None:
        timer.cancel()
    return _held.pop(token, {})


def _expire(token: str) -> None:
    with _lock:
        # 已经到点的定时器取消不掉；写失败后重新计时的那次不能被它提前清掉。
        if _timers.get(token) is threading.current_thread():
            _drop(token)
