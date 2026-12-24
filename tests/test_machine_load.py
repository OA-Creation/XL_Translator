"""内存、CPU 紧张时本地计算少开线程，松下来后慢慢升回去（core/machine_load.py）。"""
from __future__ import annotations

import sys
from types import SimpleNamespace

import psutil
import pytest

from core import machine_load as load

GIB = 1024**3
# 数字是编的：64 GiB 的机器，每页 16384 字节，程序 30 + 固定 6 + 压缩 20 = 用掉 56 GiB。samples-made-up: vm_stat
_VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               65536.
Pages active:                            900000.
Pages inactive:                          900000.
Pages wired down:                        393216.
Pages purgeable:                          65536.
"Translation faults":                 123456789.
Anonymous pages:                        2031616.
Pages stored in compressor:             2500000.
Pages occupied by compressor:           1310720.
"""


class _Machine:
    """假的电脑：时间、内存宽裕程度、别的程序占的核数都由测试定。"""

    def __init__(self, monkeypatch, cores: int = 6, all_cores: int = 18) -> None:
        self.now, self.room, self.others, self.busy, self.total = 0.0, load.ROOM_FULL, 0.0, 0.0, 0.0
        self.all_cores = all_cores
        monkeypatch.setattr(load.psutil, "cpu_count", lambda logical=True: all_cores)
        self.monitor = load.LoadMonitor(clock=lambda: self.now, memory_room=lambda: self.room,
                                        cpu_seconds=lambda: (self.busy, self.total), cores=cores)

    def after(self, seconds: float) -> int:
        """每 2 秒量一次，过 ``seconds`` 秒后的线程数。"""
        value = self.monitor.threads()
        for _ in range(int(seconds / 2)):
            self.now += 2
            self.busy += 2 * self.others
            self.total += 2 * self.all_cores
            value = self.monitor.threads()
        return value


def test_a_free_machine_keeps_the_library_default(monkeypatch):
    machine = _Machine(monkeypatch)
    machine.others = 2.0
    assert machine.after(120) == 0


def test_threads_drop_at_once_when_memory_runs_low(monkeypatch):
    machine = _Machine(monkeypatch)
    machine.after(10)
    machine.room = load.ROOM_LOW
    assert machine.after(2) == 3
    machine.room = load.ROOM_VERY_LOW
    assert machine.after(2) == 1


def test_threads_come_back_only_after_a_calm_while(monkeypatch):
    machine = _Machine(monkeypatch)
    machine.room = load.ROOM_VERY_LOW
    assert machine.after(2) == 1
    machine.room = load.ROOM_FULL
    assert machine.after(load.CALM_SECONDS - 2) == 1
    assert machine.after(4) == 0


def test_a_machine_on_the_edge_does_not_swing(monkeypatch):
    machine = _Machine(monkeypatch)
    seen = set()
    for turn in range(20):
        machine.room = load.ROOM_LOW if turn % 2 == 0 else load.ROOM_FULL
        seen.add(machine.after(10))
    assert seen == {3}


def test_other_programs_using_the_cpu_leave_fewer_threads(monkeypatch):
    machine = _Machine(monkeypatch)
    machine.others = 16.0
    assert machine.after(20) == 2
    machine.others = 0.0
    assert machine.after(60) == 0


def test_a_short_cpu_burst_is_ignored(monkeypatch):
    machine = _Machine(monkeypatch)
    machine.after(20)
    machine.others = 18.0
    machine.after(2)
    machine.others = 0.0
    assert machine.after(20) == 0


def test_fewer_pages_at_once_while_memory_is_tight(monkeypatch):
    machine = _Machine(monkeypatch)
    machine.others = 18.0  # 别的程序占满 CPU 不影响页数：页主要在等模型
    seen = []
    for room, seconds in ((load.ROOM_FULL, 20), (load.ROOM_LOW, 2), (load.ROOM_VERY_LOW, 2),
                          (load.ROOM_FULL, load.CALM_SECONDS - 2), (load.ROOM_FULL, 6)):
        machine.room = room
        machine.after(seconds)
        seen.append(machine.monitor.parallel_pages(12))
    assert seen == [12, 6, 3, 3, 12]
    machine.room = load.ROOM_VERY_LOW
    machine.after(2)
    assert machine.monitor.parallel_pages(1) == 1


def test_repeated_questions_measure_once(monkeypatch):
    machine = _Machine(monkeypatch)
    reads: list[int] = []
    machine.monitor._read_room = lambda: reads.append(1) or load.ROOM_FULL
    for _ in range(50):
        machine.monitor.threads()
    assert len(reads) == 1


def test_one_core_never_goes_below_one_thread(monkeypatch):
    machine = _Machine(monkeypatch, cores=1, all_cores=1)
    machine.room, machine.others = load.ROOM_VERY_LOW, 1.0
    assert machine.after(20) == 0  # 1 个就是全部，照计算库自己的来


def test_vm_stat_gives_what_activity_monitor_shows():
    assert load._vm_stat_free_share(_VM_STAT, 64 * GIB) == pytest.approx(8 / 64)


@pytest.mark.parametrize("pressure, vm_stat, expected", [
    (1, _VM_STAT, load.ROOM_FULL),                     # 用了 87.5%，内核说正常就是正常
    (2, "unexpected", load.ROOM_LOW),
    (4, "unexpected", load.ROOM_VERY_LOW),
    (0, _VM_STAT, load.ROOM_LOW),                      # 读不到内核的判断，按剩余 12.5% 算
    (0, _VM_STAT.replace("1310720", "0"), load.ROOM_FULL),
    (0, "unexpected", load.ROOM_FULL),                 # 都读不懂就当宽裕
])
def test_macos_memory_room(monkeypatch, pressure, vm_stat, expected):
    monkeypatch.setattr(load.sys, "platform", "darwin")
    monkeypatch.setattr(load, "_mac_pressure", lambda: pressure)
    monkeypatch.setattr(load.psutil, "virtual_memory", lambda: SimpleNamespace(total=64 * GIB, available=30 * GIB))
    monkeypatch.setattr(load.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=vm_stat))
    assert load.read_memory_room() == expected


@pytest.mark.parametrize("available, expected", [
    (8, load.ROOM_FULL), (2, load.ROOM_LOW), (1, load.ROOM_VERY_LOW)])
def test_windows_and_linux_memory_room(monkeypatch, available, expected):
    monkeypatch.setattr(load.sys, "platform", "win32")
    monkeypatch.setattr(load.psutil, "virtual_memory",
                        lambda: SimpleNamespace(total=16 * GIB, available=available * GIB))
    assert load.read_memory_room() == expected


def test_an_unreadable_machine_counts_as_free(monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("no access")

    monkeypatch.setattr(load.psutil, "virtual_memory", broken)
    assert load.read_memory_room() == load.ROOM_FULL
    monitor = load.LoadMonitor(clock=lambda: 0.0, cpu_seconds=broken, cores=4)
    assert monitor.threads() == 0


def test_a_finished_helper_is_not_counted_as_another_program(monkeypatch):
    """识别子进程在两次量之间用满 CPU 又退出：那些 CPU 不能算成「别的程序」的。"""
    def process(pid, used):
        return SimpleNamespace(pid=pid, create_time=lambda: 1.0,
                               cpu_times=lambda: SimpleNamespace(user=used, system=0.0))

    clock = SimpleNamespace(user=1000.0, system=0.0, idle=1000.0)
    helpers = [process(2, 500.0)]
    me = process(1, 10.0)
    me.children = lambda recursive: helpers
    monkeypatch.setattr(load.psutil, "cpu_times", lambda: clock)
    monkeypatch.setattr(load.psutil, "Process", lambda: me)
    monkeypatch.setattr(load.psutil, "cpu_count", lambda logical=True: 8)
    now = [0.0]
    monitor = load.LoadMonitor(clock=lambda: now[0], memory_room=lambda: load.ROOM_FULL, cores=8)
    assert monitor.threads() == 0
    helpers.clear()
    clock.user += 160.0
    for _ in range(3):
        now[0] += 20.0
        clock.idle += 160.0
        assert monitor.threads() == 0


def test_a_failing_measurement_never_reaches_the_translation(monkeypatch):
    def broken():
        raise RuntimeError("cannot count")

    monkeypatch.setattr(load, "_MONITOR", SimpleNamespace(threads=broken, parallel_pages=lambda limit: broken()))
    assert load.compute_threads() == 0
    assert load.parallel_pages(12) == 12


@pytest.mark.skipif(sys.platform not in ("linux", "win32", "darwin"), reason="desktop systems only")
def test_the_real_machine_can_be_read():
    assert load.read_memory_room() in (load.ROOM_FULL, load.ROOM_LOW, load.ROOM_VERY_LOW)
    assert 1 <= load.full_threads() <= (psutil.cpu_count() or 1)
    measured = load._CpuMeter()()
    assert measured is not None and 0 < measured[1] and measured[0] <= measured[1]
