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


def worker_count(pages: int) -> int:
    if pages < 12 or mp.current_process().daemon:
        return 0
    try:
        # Reserve 2 GiB for the parent and 2 GiB per writer (fonts and QA renders).
        available = psutil.virtual_memory().available // (1024 ** 3)
        count = min(4, (os.cpu_count() or 1) - 1, (available - 2) // 2)
        return count if count >= 2 else 0
    except Exception as exc:
        logger.debug(f"PDF 无法估算可用内存，串行写回：{exc!r}")
        return 0


def _worker(pipe: Connection) -> None:
    with pipe:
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
        try:
            ctx = mp.get_context("spawn")
            for _ in range(worker_count(pages)):
                parent, child = ctx.Pipe()
                with child:
                    process = ctx.Process(target=_worker, args=(child,), daemon=True)
                    process.start()
                self.workers.append((process, parent))
                self.free.append(parent)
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

    @property
    def enabled(self) -> bool:
        return bool(self.workers)

    def submit(self, job: Callable, finish: Callable) -> None:
        if self.stop.is_set():
            return
        pipe = self.free.popleft()
        self.pending.append((pipe, job, finish))
        try:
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

    def _next(self) -> None:
        pipe, job, finish = self.pending.popleft()
        result = None
        if self.workers:
            try:
                # A hung native renderer must not hold the remaining pages indefinitely.
                deadline = monotonic() + 300
                while not pipe.poll(0.05):
                    if monotonic() > deadline:
                        raise TimeoutError("PDF 写回进程超时")
                    if self.stop.is_set():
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
