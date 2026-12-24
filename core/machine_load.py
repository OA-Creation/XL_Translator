"""电脑现在紧不紧张：内存快用完、或别的程序占满 CPU 时，费 CPU 的本地活少开几个线程；
内存快用完时同时处理的 PDF 页也减少（每一页都占着自己的大图，减线程省不了内存）。

只有一条规则：变紧张时马上降，松下来之后要连着 ``CALM_SECONDS`` 都松才升一次，免得来回跳。
量不出来时一律当成不紧张，和没有这个模块时一样。

内存看哪个数：

- macOS：系统内核自己判断的内存压力（1 正常、2 警告、4 严重）。Mac 平时就会把内存用满再压缩，「已使用内存」
  长期超过 85% 也不算缺；压缩后的内存占到可调配内存的一半左右，内核才报警告。读不到时才退回按比例算：
  剩余内存 = 总内存 −（程序占用 + 系统固定占用 + 压缩后的占用），与「活动监视器」同一种算法。
  不用 psutil 的 ``available``：它把暂时没在用的程序内存也算成能用的。
- Windows、Linux：系统给的 ``available`` 已经扣掉了能随时收回的缓存，直接用。
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable

import psutil
from loguru import logger

# 剩余内存占总内存的比例，低于它就算「偏紧」「很紧」。
MEMORY_LOW = 0.15
MEMORY_VERY_LOW = 0.07
# 内存宽裕程度：2 宽裕、1 偏紧、0 很紧。
ROOM_FULL, ROOM_LOW, ROOM_VERY_LOW = 2, 1, 0
SAMPLE_SECONDS = 2.0
# CPU 至少看这么久的平均值，别的程序忙一两秒不算。
CPU_WINDOW_SECONDS = 10.0
CALM_SECONDS = 30.0

_PRESSURE_ROOM = {1: ROOM_FULL, 2: ROOM_LOW, 4: ROOM_VERY_LOW}


def _vm_stat_free_share(text: str, total: int) -> float:
    """``vm_stat`` 的输出 → 剩余内存占比（「活动监视器」的算法）。"""
    size = re.search(r"page size of (\d+) bytes", text)
    pages = {name.strip(): int(value) for name, value in re.findall(r'^"?([^":\n]+)"?:\s+(\d+)\.', text, re.MULTILINE)}
    used = (pages["Anonymous pages"] - pages["Pages purgeable"] + pages["Pages wired down"]
            + pages["Pages occupied by compressor"])
    if size is None:
        raise ValueError("vm_stat printed no page size")
    return 1.0 - used * int(size.group(1)) / total


def _mac_pressure() -> int:
    """内核的内存压力：1 正常、2 警告、4 严重；读不到是 0。"""
    value, size = ctypes.c_int(0), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
    libc = ctypes.CDLL(None)
    if libc.sysctlbyname(b"kern.memorystatus_vm_pressure_level", ctypes.byref(value), ctypes.byref(size), None, 0):
        return 0
    return value.value


def _share_room(free_share: float) -> int:
    if free_share < MEMORY_VERY_LOW:
        return ROOM_VERY_LOW
    return ROOM_LOW if free_share < MEMORY_LOW else ROOM_FULL


def _vm_stat_room() -> int:
    shown = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=5, check=True).stdout
    return _share_room(_vm_stat_free_share(shown, psutil.virtual_memory().total))


def _available_room() -> int:
    memory = psutil.virtual_memory()
    return _share_room(memory.available / memory.total)


def _mac_room() -> int:
    try:
        room = _PRESSURE_ROOM.get(_mac_pressure())
        if room is not None:
            return room
    except Exception as exc:  # noqa: BLE001 - fall back to the memory share
        logger.debug(f"[负载] 读不到内存压力，改按剩余比例：{exc!r}")
    return _vm_stat_room()


def read_memory_room() -> int:
    """现在的内存宽裕程度（ROOM_*）；量不出来时当成宽裕。"""
    try:
        return _mac_room() if sys.platform == "darwin" else _available_room()
    except Exception as exc:  # noqa: BLE001 - an unknown load must never slow or stop a translation
        logger.debug(f"[负载] 读不到内存情况，按宽裕处理：{exc!r}")
        return ROOM_FULL


def full_threads() -> int:
    """不紧张时一个本地计算进程大约用几个核：苹果芯片只数性能核，其他电脑数物理核。"""
    if sys.platform == "darwin":
        try:
            value, size = ctypes.c_int(0), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
            libc = ctypes.CDLL(None)
            if not libc.sysctlbyname(b"hw.perflevel0.physicalcpu", ctypes.byref(value), ctypes.byref(size), None, 0):
                return max(1, value.value)
        except Exception as exc:  # noqa: BLE001 - fall back to the plain core count
            logger.debug(f"[负载] 读不到性能核数：{exc!r}")
    return max(1, psutil.cpu_count(logical=False) or psutil.cpu_count() or 1)


class _Settled:
    """变小马上生效；变大要连着 CALM_SECONDS 都更大才生效，升到这段时间里最小的那个。"""

    def __init__(self) -> None:
        self.value: int | None = None
        self._since: float | None = None
        self._lowest = 0

    def feed(self, value: int, now: float) -> int:
        if self.value is None or value <= self.value:
            self.value, self._since = value, None
        elif self._since is None:
            self._since, self._lowest = now, value
        else:
            self._lowest = min(self._lowest, value)
            if now - self._since >= CALM_SECONDS:
                self.value, self._since = self._lowest, None
        return self.value


def _share(full: int, room: int) -> int:
    """宽裕用全部，偏紧用一半，很紧用四分之一，至少 1。"""
    return {ROOM_FULL: full, ROOM_LOW: max(1, full // 2)}.get(room, max(1, full // 4))


class LoadMonitor:
    """按需量、不开后台线程：用到时才看，SAMPLE_SECONDS 内重复问用上次的结果。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 memory_room: Callable[[], int] | None = None,
                 cpu_seconds: Callable[[], tuple[float, float] | None] | None = None, cores: int | None = None) -> None:
        self._clock = clock
        self._read_room = memory_room or read_memory_room
        self._read_cpu = cpu_seconds or _CpuMeter()
        self._cores = cores
        self._lock = threading.Lock()
        self._sampled_at: float | None = None
        self._room, self._threads = _Settled(), _Settled()
        self._cpu_before: tuple[float, float, float] | None = None
        self._free_share = 1.0

    def _sample(self) -> None:
        now = self._clock()
        if self._sampled_at is not None and now - self._sampled_at < SAMPLE_SECONDS:
            return
        self._sampled_at = now
        if self._cores is None:
            self._cores = full_threads()
        room = self._read_room()
        room_before = self._room.value
        if self._room.feed(room, now) != room_before and room_before is not None:
            logger.info(f"[负载] 内存宽裕程度 {room_before}/2 → {self._room.value}/2，同时处理的页数跟着调")
        before = self._threads.value
        threads = self._threads.feed(min(self._memory_threads(room), self._cpu_threads(now)), now)
        if before is not None and threads != before:
            logger.info(f"[负载] 本地计算线程 {before} → {threads}（最多 {self._cores}，内存宽裕程度 {room}/2，"
                        f"别的程序没占用的 CPU {self._free_share:.0%}）")

    def _memory_threads(self, room: int) -> int:
        return _share(self._cores or 1, room)

    def _cpu_threads(self, now: float) -> int:
        """别的程序占着 CPU 时，只用剩下的那些核。"""
        cores = self._cores or 1
        try:
            measured = self._read_cpu()
        except Exception as exc:  # noqa: BLE001 - unknown load counts as free
            logger.debug(f"[负载] 读不到 CPU 情况，按空闲处理：{exc!r}")
            return cores
        if measured is None:  # 这一段说不清是谁用的，从下一次重新量
            self._cpu_before = None
            return self._free_cores(cores)
        others, total = measured
        if self._cpu_before is None:
            self._cpu_before = (now, others, total)
        elif now - self._cpu_before[0] >= CPU_WINDOW_SECONDS and total > self._cpu_before[2]:
            used = (others - self._cpu_before[1]) / (total - self._cpu_before[2])
            self._free_share = min(1.0, max(0.0, 1.0 - used))
            self._cpu_before = (now, others, total)
        return self._free_cores(cores)

    def _free_cores(self, cores: int) -> int:
        all_cores = psutil.cpu_count(logical=False) or cores
        return min(cores, max(1, round(self._free_share * all_cores)))

    def threads(self) -> int:
        """本地计算现在用几个线程；0 = 不紧张，由计算库自己定（和以前一样）。"""
        with self._lock:
            self._sample()
            value = self._threads.value or 0
            return 0 if value >= (self._cores or 1) else value

    def parallel_pages(self, limit: int) -> int:
        """现在最多同时处理几页（至少 1）；只看内存。"""
        with self._lock:
            self._sample()
            room = self._room.value
            return max(1, limit if room is None else _share(limit, room))


class _CpuMeter:
    """别的程序用掉的 CPU；自己和自己的子进程不算。"""

    def __init__(self) -> None:
        self._seen: set[tuple[int, float]] = set()

    def __call__(self) -> tuple[float, float] | None:
        """(别的程序用掉的, 全部核加起来的) CPU 秒数，只有前后两次的差有意义。

        上次还在的子进程退出了就返回 None：它最后用了多少，Windows 上再也问不到，不能算到别的程序头上。
        """
        times = psutil.cpu_times()
        busy = float(times.user + times.system + getattr(times, "nice", 0.0))
        idle = float(times.idle + getattr(times, "iowait", 0.0))
        me = psutil.Process()
        ended = os.times()  # 已经退出的子进程一共用了多少（Windows 上总是 0）
        own = ended.children_user + ended.children_system
        seen: set[tuple[int, float]] = set()
        for process in [me, *me.children(recursive=True)]:
            try:
                key, used = (process.pid, process.create_time()), process.cpu_times()
            except psutil.Error as exc:
                logger.debug(f"[负载] 子进程已退出：{exc!r}")
                continue
            seen.add(key)
            own += used.user + used.system
        gone, self._seen = self._seen - seen, seen
        return None if gone else (busy - own, busy + idle)


_MONITOR = LoadMonitor()


def compute_threads() -> int:
    """见 LoadMonitor.threads（整个翻译引擎共用一份）；量的时候出错也不能让翻译停下。"""
    try:
        return _MONITOR.threads()
    except Exception as exc:  # noqa: BLE001 - an unknown load counts as free
        logger.debug(f"[负载] 量不出电脑忙不忙，按空闲处理：{exc!r}")
        return 0


def parallel_pages(limit: int) -> int:
    """见 LoadMonitor.parallel_pages；量的时候出错就照原来的上限。"""
    try:
        return _MONITOR.parallel_pages(limit)
    except Exception as exc:  # noqa: BLE001 - an unknown load counts as free
        logger.debug(f"[负载] 量不出内存紧不紧张，按宽裕处理：{exc!r}")
        return max(1, limit)
