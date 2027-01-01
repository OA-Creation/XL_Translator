"""常驻连接：模型文字请求共用一个事件循环和按地址分的连接池（升级细则 3.6，工作包 1.5）。

以前每个请求都 ``asyncio.run`` 起一个新事件循环、建一个新 HTTP 客户端、用完就关：
光建客户端就要 8 到 14 毫秒本地计算，真实网络上每次还要重新握手（评审文档三、4）。
现在引擎进程里有一条常驻的网络线程跑一个事件循环；每个（服务地址、代理设置）一个
长期存活的客户端，连接用完放回池里给下一个请求。

- 连接池按服务地址分，不按密钥和模型分：密钥在请求头里，换了不用重建。两条连接指向
  同一个地址就共用一个池，各自的并发档位仍由调度器分开算（池本身不限连接数，否则
  并发设置调高后请求会在池里排队、撞上取连接超时）。
- 代理设置变了（用户改了系统代理、切了网络）：下一个请求起用新池；旧池里还在跑的
  请求照常跑完，跑完再关。
- 用户按停止：每个请求单独取消，不影响池里别的请求。
- 引擎退出：``close_all`` 关所有池，最多等 2 秒。

所有模型请求都走这里（以前的内部开关 ``persistent_transport`` 和「每个请求新建客户端」的老做法
2026-12-04 在统一核心 5.6 清开关时删了）。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from typing import Any, Awaitable, Callable, TypeVar
from urllib.parse import urlsplit

import httpx
from loguru import logger

from core import system_proxy

T = TypeVar("T")

# 空闲连接在池里留多久【初始值】。中转站常见的空闲断开是 60 到 75 秒（nginx 默认 75 秒），
# 留 30 秒能接上同一任务里一批接一批的请求，又不太会碰上被对面悄悄断掉的连接；
# 碰上了由 text_transport 换新连接重发一次。
KEEPALIVE_SECONDS = 30.0
# 池里最多留多少条空闲连接。并发设置最高到 90 左右，留够就不会一批请求回来后又全部重建。
MAX_KEEPALIVE = 128
CLOSE_WAIT_SECONDS = 2.0

_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_thread: threading.Thread | None = None
# 以下只在网络线程里读写。
_pools: dict[tuple, httpx.AsyncClient] = {}
_active: dict[httpx.AsyncClient, int] = {}
_retired: set[httpx.AsyncClient] = set()


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _loop, _thread
    with _lock:
        if _loop is not None and _thread is not None and _thread.is_alive():
            return _loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def run() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()

        thread = threading.Thread(target=run, name="xlt-http", daemon=True)
        thread.start()
        ready.wait(5)
        _loop, _thread = loop, thread
        return loop


def _proxy_fingerprint() -> tuple:
    """当前的代理设置（含 NO_PROXY），用来认出「代理变了」。只在内存里，不写日志。"""
    try:
        proxies = system_proxy._environment_proxies()
    except Exception:  # noqa: BLE001 - 读不了代理设置就当没设
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in proxies.items()))


def pool_key(url: str) -> tuple:
    parts = urlsplit(url)
    # 带上客户端类本身：测试会把 httpx.AsyncClient 换成挂假传输的版本，换了就得用新池。
    return (httpx.AsyncClient, parts.scheme.lower(), parts.netloc.lower(), _proxy_fingerprint())


def _new_client(origin: str) -> httpx.AsyncClient:
    limits = httpx.Limits(
        max_connections=None,
        max_keepalive_connections=MAX_KEEPALIVE,
        keepalive_expiry=KEEPALIVE_SECONDS,
    )
    # 按系统/环境代理走，本机的模型服务直连；不跟随重定向，免得把密钥带到别处。
    return system_proxy.async_client(
        follow_redirects=False, trust_env=system_proxy.uses_proxy_settings(origin), limits=limits
    )


def _acquire(key: tuple) -> httpx.AsyncClient:
    client = _pools.get(key)
    if client is None:
        origin = key[1:3]
        for old_key, old in list(_pools.items()):
            if old_key[1:3] == origin:
                # 同一个地址、代理设置变了：旧池不再接新请求，手上的请求跑完再关。
                del _pools[old_key]
                _retire(old)
        client = _new_client(f"{key[1]}://{key[2]}")
        _pools[key] = client
    _active[client] = _active.get(client, 0) + 1
    return client


def _retire(client: httpx.AsyncClient) -> None:
    if _active.get(client, 0) <= 0:
        _active.pop(client, None)
        asyncio.get_running_loop().create_task(_close_quietly(client))
    else:
        _retired.add(client)


def _release(client: httpx.AsyncClient) -> None:
    left = _active.get(client, 0) - 1
    if left > 0:
        _active[client] = left
        return
    _active.pop(client, None)
    if client in _retired:
        _retired.discard(client)
        asyncio.get_running_loop().create_task(_close_quietly(client))


async def _close_quietly(client: httpx.AsyncClient) -> None:
    try:
        await client.aclose()
    except Exception as exc:  # noqa: BLE001 - 关不干净不影响任何请求
        logger.debug(f"[网络] 关闭连接池出错：{type(exc).__name__}")


async def _with_client(key: tuple, fn: Callable[[httpx.AsyncClient], Awaitable[T]]) -> T:
    client = _acquire(key)
    try:
        return await fn(client)
    finally:
        _release(client)


def run(url: str, fn: Callable[[httpx.AsyncClient], Awaitable[T]], *,
        check: Callable[[], float]) -> T:
    """在网络线程里用 ``url`` 那个地址的常驻客户端跑 ``fn(client)``，在调用线程里等结果。

    ``check()`` 每 0.1 秒看一次：抛异常（用户停止、超过总时限、应用关闭）就取消这一个
    请求并把异常原样抛出；返回值是还剩多少秒。
    """
    key = pool_key(url)
    loop = _ensure_loop()
    future = asyncio.run_coroutine_threadsafe(_with_client(key, fn), loop)
    try:
        while True:
            done, _ = concurrent.futures.wait([future], timeout=max(0.0, min(0.1, check())))
            if done:
                return future.result()
    finally:
        if not future.done():
            future.cancel()


def reset() -> None:
    """不再用现有的池（测试和「重新协商」用）：在途请求照常跑完，之后的请求建新池。"""
    loop = _loop
    if loop is None or not loop.is_running():
        return

    def retire_all() -> None:
        for key, client in list(_pools.items()):
            del _pools[key]
            _retire(client)

    try:
        asyncio.run_coroutine_threadsafe(_call(retire_all), loop).result(CLOSE_WAIT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[网络] 停用连接池出错：{type(exc).__name__}")


async def _call(fn: Callable[[], Any]) -> Any:
    return fn()


def close_all(timeout: float = CLOSE_WAIT_SECONDS) -> None:
    """引擎退出：关掉所有池和网络线程，最多等 ``timeout`` 秒。之后再有请求会重新建。"""
    global _loop, _thread
    with _lock:
        loop, thread = _loop, _thread
        _loop = _thread = None
    if loop is None or not loop.is_running():
        return

    async def shutdown() -> None:
        clients = set(_pools.values()) | set(_active) | _retired
        _pools.clear()
        _active.clear()
        _retired.clear()
        for task in [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
            task.cancel()
        await asyncio.gather(*(_close_quietly(c) for c in clients), return_exceptions=True)

    deadline = time.monotonic() + timeout
    try:
        asyncio.run_coroutine_threadsafe(shutdown(), loop).result(timeout)
    except Exception as exc:  # noqa: BLE001 - 超时也照样停线程，不拖住退出
        logger.debug(f"[网络] 关闭连接池没在 {timeout} 秒内做完：{type(exc).__name__}")
    loop.call_soon_threadsafe(loop.stop)
    if thread is not None:
        thread.join(max(0.0, deadline - time.monotonic()))


def pool_count() -> int:
    """现有多少个池（测试用）。"""
    loop = _loop
    if loop is None or not loop.is_running():
        return 0
    return asyncio.run_coroutine_threadsafe(_call(lambda: len(_pools)), loop).result(CLOSE_WAIT_SECONDS)
