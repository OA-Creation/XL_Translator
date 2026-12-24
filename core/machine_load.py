"""电脑现在紧不紧张：内存快用完、或别的程序占满 CPU 时，费 CPU 的本地活少开几个线程。

只有一条规则：变紧张时马上降，松下来之后要连着 ``CALM_SECONDS`` 都松才升一次，免得来回跳。
量不出来时一律当成不紧张，和没有这个模块时一样。

内存看哪个数：

- macOS：剩余内存 = 总内存 −（程序占用 + 系统固定占用 + 压缩后的占用），与「活动监视器」的「已使用内存」
  同一种算法。psutil 的 ``available`` 把暂时没在用的程序内存也算成能用的，压缩、交换已经很多时它仍偏大。
  另外直接问系统内核的内存压力（1 正常、2 警告、4 严重），两个里取更紧的。
- Windows、Linux：系统给的 ``available`` 已经扣掉了能随时收回的缓存，直接用。
"""

from __future__ import annotations

import ctypes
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


def read_memory_room() -> int:
    """现在的内存宽裕程度（ROOM_*），几个信号取最紧的；量不出来的那个当成宽裕。"""
    rooms = [ROOM_FULL]
    signals = ([lambda: _PRESSURE_ROOM.get(_mac_pressure(), ROOM_FULL), _vm_stat_room]
               if sys.platform == "darwin" else [_available_room])
    for signal in signals:
        try:
            rooms.append(signal())
        except Exception as exc:  # noqa: BLE001 - an unknown load must never slow or stop a translation
            logger.debug(f"[负载] 读不到内存情况，按宽裕处理：{exc!r}")
    return min(rooms)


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


class LoadMonitor:
    """按需量、不开后台线程：用到时才看，SAMPLE_SECONDS 内重复问用上次的结果。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 memory_room: Callable[[], int] | None = None,
                 cpu_seconds: Callable[[], tuple[float, float]] | None = None, cores: int | None = None) -> None:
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
        room = self._room.feed(self._read_room(), now)
        before = self._threads.value
        threads = self._threads.feed(min(self._memory_threads(room), self._cpu_threads(now)), now)
        if before is not None and threads != before:
            logger.info(f"[负载] 本地计算线程 {before} → {threads}（最多 {self._cores}，内存宽裕程度 {room}/2，"
                        f"别的程序没占用的 CPU {self._free_share:.0%}）")

    def _memory_threads(self, room: int) -> int:
        cores = self._cores or 1
        return {ROOM_FULL: cores, ROOM_LOW: max(1, cores // 2)}.get(room, max(1, cores // 4))

    def _cpu_threads(self, now: float) -> int:
        """别的程序占着 CPU 时，只用剩下的那些核。"""
        cores = self._cores or 1
        try:
            others, total = self._read_cpu()
        except Exception as exc:  # noqa: BLE001 - unknown load counts as free
            logger.debug(f"[负载] 读不到 CPU 情况，按空闲处理：{exc!r}")
            return cores
        if self._cpu_before is None:
            self._cpu_before = (now, others, total)
        elif now - self._cpu_before[0] >= CPU_WINDOW_SECONDS and total > self._cpu_before[2]:
            used = (others - self._cpu_before[1]) / (total - self._cpu_before[2])
            self._free_share = min(1.0, max(0.0, 1.0 - used))
            self._cpu_before = (now, others, total)
        all_cores = psutil.cpu_count(logical=False) or cores
        return min(cores, max(1, round(self._free_share * all_cores)))

    def threads(self) -> int:
        """本地计算现在用几个线程；0 = 不紧张，由计算库自己定（和以前一样）。"""
        with self._lock:
            self._sample()
            value = self._threads.value or 0
            return 0 if value >= (self._cores or 1) else value


class _CpuMeter:
    """别的程序用掉的 CPU。自己和自己的子进程不算；子进程退出后，它用过的那些也不能变成「别的程序」的。"""

    def __init__(self) -> None:
        self._seen: dict[tuple[int, float], float] = {}
        self._own = 0.0

    def __call__(self) -> tuple[float, float]:
        """(别的程序用掉的, 全部核加起来的) CPU 秒数，只有前后两次的差有意义。"""
        times = psutil.cpu_times()
        busy = float(times.user + times.system + getattr(times, "nice", 0.0))
        idle = float(times.idle + getattr(times, "iowait", 0.0))
        me = psutil.Process()
        seen: dict[tuple[int, float], float] = {}
        for process in [me, *me.children(recursive=True)]:
            try:
                key, used = (process.pid, process.create_time()), process.cpu_times()
            except psutil.Error as exc:
                logger.debug(f"[负载] 子进程已退出：{exc!r}")
                continue
            seen[key] = used.user + used.system
            self._own += seen[key] - self._seen.get(key, 0.0)
        self._seen = seen
        return busy - self._own, busy + idle


_MONITOR = LoadMonitor()


def compute_threads() -> int:
    """见 LoadMonitor.threads（整个翻译引擎共用一份）。"""
    return _MONITOR.threads()
