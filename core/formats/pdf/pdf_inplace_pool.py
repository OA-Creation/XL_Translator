"""Bounded FIFO for the CPU-only part of in-place translation."""

from __future__ import annotations

import multiprocessing as mp
import os
from collections import deque
from collections.abc import Callable
from multiprocessing.connection import Connection
from threading import Event
from time import monotonic

import psutil
from loguru import logger

_GIB = 1024**3
_RESERVE_BYTES = int(1.5 * _GIB)
# Packaged 240-page run peaked at 1292 MiB per writer, including fonts and QA renders.
_WRITER_BUDGET_BYTES = int(1.4 * _GIB)


def worker_count(pages: int) -> int:
    if pages < 12 or mp.current_process().daemon:
        return 0
    try:
        memory = psutil.virtual_memory()
        available = memory.available
        total = getattr(memory, "total", None)
    except Exception as exc:
        logger.debug(f"PDF 无法估算可用内存，串行写回：{exc!r}")
        return 0
    # Keep the original 2 GiB reserve and 2 GiB per writer as a hard ceiling.
    original_limit = (available // _GIB - 2) // 2
    memory_limit = (available - _RESERVE_BYTES) // _WRITER_BUDGET_BYTES
    machine_limit = 2 if total is not None and total <= 8 * _GIB else 4
    count = min(machine_limit, (os.cpu_count() or 1) - 1, original_limit, memory_limit)
    if count < 2:
        count = 0
    logger.info(
        f"PDF 写回子进程数 {count}，可用内存 {available / _GIB:.2f} GiB，"
        f"物理内存对应上限 {machine_limit}，原有上限 {max(0, original_limit)}，"
        f"预留 {_RESERVE_BYTES / _GIB:.1f} GiB，每进程预算 {_WRITER_BUDGET_BYTES / _GIB:.1f} GiB"
    )
    return count


def _worker(pipe: Connection) -> None:
    with pipe:
        pipe.send(True)  # started: the parent no longer holds this end of the pipe
        while True:
            try:
                job = pipe.recv()
            except EOFError:
                logger.debug("PDF 写回管道已关闭")
                return
            try:
                pipe.send(job())
            except Exception as exc:
                logger.debug(f"PDF 子进程写回失败：{exc!r}")
                pipe.send(None)
                return


class PageWriters:
    """One outstanding job per pipe. A crashed worker closes its pipe, even during startup."""

    def __init__(self, pages: int, stop: Event):
        self.stop = stop
        self.workers = []
        self.free: deque[Connection] = deque()
        self.pending: deque[tuple[Connection, Callable, Callable]] = deque()
        self.starting: set[Connection] = set()
        try:
            ctx = mp.get_context("spawn")
            for _ in range(worker_count(pages)):
                parent, child = ctx.Pipe()
                with child:
                    process = ctx.Process(target=_worker, args=(child,), daemon=True)
                    process.start()
                self.workers.append((process, parent))
                self.free.append(parent)
                self.starting.add(parent)
        except Exception as exc:
            self._fallback(exc)

    def _fallback(self, exc: Exception) -> None:
        logger.debug(f"PDF 改用串行写回：{exc!r}")
        self.close()

    def close(self) -> None:
        for process, pipe in self.workers:
            if process.is_alive():
                process.terminate()
            pipe.close()
        for process, _ in self.workers:
            process.join(timeout=1)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()
        self.workers.clear()
        self.free.clear()
        self.starting.clear()

    @property
    def enabled(self) -> bool:
        return bool(self.workers)

    def submit(self, job: Callable, finish: Callable) -> None:
        if self.stop.is_set():
            return
        pipe = self.free.popleft()
        self.pending.append((pipe, job, finish))
        try:
            # Until the writer has started, Windows keeps its end open here too: sending a
            # large job to a writer that died during startup would block forever.
            if pipe in self.starting:
                if not self._wait(pipe):
                    return
                pipe.recv()
                self.starting.remove(pipe)
            pipe.send(job)
        except Exception as exc:
            self._fallback(exc)
        if not self.free:
            self._next()
        if not self.workers:
            self.drain()

    def drain(self) -> None:
        while self.pending and not self.stop.is_set():
            self._next()

    def _wait(self, pipe: Connection) -> bool:
        """Wait for a message; False when stopped, an error when the writer is gone or hung."""
        # A hung native renderer must not hold the remaining pages indefinitely.
        deadline = monotonic() + 300
        process = next(process for process, own in self.workers if own is pipe)
        while not pipe.poll(0.05):
            if monotonic() > deadline:
                raise TimeoutError("PDF 写回进程超时")
            if self.stop.is_set():
                return False
            # Windows may keep the pipe of a killed writer open; look at the process too.
            if not process.is_alive() and not pipe.poll():
                raise EOFError("PDF 写回进程已退出")
        return True

    def _next(self) -> None:
        pipe, job, finish = self.pending.popleft()
        result = None
        if self.workers:
            try:
                if not self._wait(pipe):
                    return
                result = pipe.recv()
                if result is None:
                    raise RuntimeError("PDF 子进程未返回写回结果")
                self.free.append(pipe)
            except Exception as exc:
                self._fallback(exc)
        if self.stop.is_set():
            return
        if result is None:
            # Workers have stopped before overwriting partial files. Never repeat model calls.
            try:
                result = job()
            except Exception as exc:
                logger.debug(f"PDF 串行重试失败：{exc!r}")
                finish(None, exc)
                return
        finish(result, None)
