from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.formats.pdf import pdf_inplace_pool as pool


@pytest.mark.parametrize("available_gib, expected", [(4, 0), (4.5, 0), (6, 2), (16, 4)])
def test_writer_memory_budget(available_gib, expected):
    memory = SimpleNamespace(available=int(available_gib * 1024**3))
    with patch.object(pool.os, "cpu_count", return_value=16), patch.object(
        pool.psutil, "virtual_memory", return_value=memory
    ) as probe:
        assert pool.worker_count(240) == expected
        probe.assert_called_once_with()


def test_memory_probe_failure_keeps_serial_fallback():
    with patch.object(pool.psutil, "virtual_memory", side_effect=OSError("unavailable")):
        assert pool.worker_count(240) == 0


def test_insufficient_memory_skips_process_creation():
    memory = SimpleNamespace(available=4 * 1024**3)
    with patch.object(pool.os, "cpu_count", return_value=16), patch.object(
        pool.psutil, "virtual_memory", return_value=memory
    ), patch.object(pool.mp, "get_context") as context:
        writers = pool.PageWriters(240, Event())
        assert not writers.enabled
        context.return_value.Pipe.assert_not_called()
        context.return_value.Process.assert_not_called()


@pytest.mark.parametrize(
    "total_gib, available_gib, expected",
    [(8, 7.2, 2), (16, 7.2, 2), (8, 8, 2), (16, 8, 3)],
)
def test_physical_memory_ceiling(total_gib, available_gib, expected):
    memory = SimpleNamespace(total=total_gib * 1024**3, available=int(available_gib * 1024**3))
    with patch.object(pool.os, "cpu_count", return_value=8), patch.object(
        pool.psutil, "virtual_memory", return_value=memory
    ) as probe:
        assert pool.worker_count(240) == expected
        probe.assert_called_once_with()


@pytest.mark.parametrize("cpus", [1, 2, 3, 4, 8])
def test_writer_count_never_exceeds_original_limit(cpus):
    gib = 1024**3
    memory = SimpleNamespace(total=16 * gib)
    with patch.object(pool.os, "cpu_count", return_value=cpus), patch.object(
        pool.psutil, "virtual_memory", return_value=memory
    ):
        for threshold in (6, 8, 10):
            for offset in (-1, 0, 1):
                memory.available = threshold * gib + offset
                original = min(4, cpus - 1, (memory.available // gib - 2) // 2)
                assert pool.worker_count(240) <= (original if original >= 2 else 0)
