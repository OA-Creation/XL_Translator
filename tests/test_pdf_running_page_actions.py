"""单页重试、跳过不用先暂停：运行中点了就排队，轮到就跑，不重复付费。"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

import pytest

from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner, PdfPageActionError
from core.task_runner import DoneMsg, StoppedMsg
from tests.test_pdf_image_translation import (
    _drain_all_messages,
    _fake_pdfium_module_by_page_count,
    _page_review_settings,
    _png_bytes,
    _SlowAssemblePdfRunner,
)


class _GatedClient:
    """Each call waits for its gate; the calls named in ``fail`` raise."""

    def __init__(self, fail: set[int], gated: set[int]) -> None:
        self.pages: list[int] = []
        self.fail = fail
        self.gates = {call: threading.Event() for call in gated}
        self.started = {call: threading.Event() for call in range(1, 20)}
        self._lock = threading.Lock()

    def generate_page(self, *, source_image_path, **_kwargs):
        with self._lock:
            self.pages.append(int("".join(filter(str.isdigit, Path(source_image_path).stem))))
            call = len(self.pages)
        self.started[call].set()
        if call in self.gates:
            assert self.gates[call].wait(10)
        if call in self.fail:
            raise RuntimeError("made-up failure")
        return _png_bytes(1200, 1600)


@contextmanager
def _running(tmp_path: Path, client: _GatedClient, pages: int, runner_type=PdfImageTranslationRunner):
    (tmp_path / "source.pdf").write_bytes(b"%PDF-1.4\n")
    settings = _page_review_settings(tmp_path)
    settings.pdf.page_retry_attempts = 0
    settings.pdf.page_generation_concurrency = 1
    runner = runner_type(
        [PdfFileItem(path=tmp_path / "source.pdf", name="source", size_kb=1.0, page_count=pages)],
        settings, source_root=tmp_path, image_client=client, task_logger_enabled=False,
    )
    with patch.dict(sys.modules, {"pypdfium2": _fake_pdfium_module_by_page_count({"source.pdf": pages})}), \
            patch("core.model_roles.get_key", return_value="secret"), \
            patch("core.formats.pdf.pdf_image_translation.PDF_PAGE_RENDER_AHEAD_COUNT", 0):
        thread = threading.Thread(target=runner._run, daemon=True)
        thread.start()
        try:
            yield runner, thread
        finally:
            for gate in client.gates.values():
                gate.set()
            runner.stop()
            thread.join(10)


def _page(runner, number: int) -> dict:
    return runner.pdf_page_snapshot()["files"][0]["pages"][number - 1]


def _until(check) -> None:
    deadline = time.monotonic() + 8
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _finish(client: _GatedClient, thread: threading.Thread) -> None:
    for gate in client.gates.values():
        gate.set()
    thread.join(10)
    assert not thread.is_alive()


KEY = {"relative_path": "source.pdf"}


def test_failed_page_runs_again_before_the_remaining_pages(tmp_path):
    client = _GatedClient(fail={1}, gated={2, 3})
    with _running(tmp_path, client, 4) as (runner, thread):
        assert client.started[2].wait(5)
        assert _page(runner, 1)["placeholder"]
        assert runner.request_page_regenerate(**KEY, page_number=1)["applies_on"] == "now"
        runner.request_page_regenerate(**KEY, page_number=1)  # pressed twice while queued
        assert _page(runner, 1)["pending_action"] == "regenerate"
        client.gates[2].set()
        assert client.started[3].wait(5)
        page = _page(runner, 1)
        assert page["retry_active"] and not page["pending_action"]
        # Pressed again while it runs: nothing more is queued, and it cannot be taken back.
        assert runner.request_page_regenerate(**KEY, page_number=1)["applies_on"] == "running"
        with pytest.raises(PdfPageActionError, match="无法取消"):
            runner.cancel_page_action(**KEY, page_number=1)
        with pytest.raises(PdfPageActionError):
            runner.request_page_skip(**KEY, page_number=1)
        _finish(client, thread)
        assert client.pages == [1, 2, 1, 3, 4]
        assert sorted(p.page_number for p in runner._prepared_files[0].record.pages) == [1, 2, 3, 4]
        assert runner._completed_page_count == 4
        assert not any(p["retry_active"] or p["placeholder"] for p in runner.pdf_page_snapshot()["files"][0]["pages"])
        assert any(isinstance(m, DoneMsg) for m in _drain_all_messages(runner))


def test_retry_during_the_last_page_still_runs(tmp_path):
    client = _GatedClient(fail={1}, gated={2})
    with _running(tmp_path, client, 2) as (runner, thread):
        assert client.started[2].wait(5)
        runner.request_page_regenerate(**KEY, page_number=1)
        _finish(client, thread)
        assert client.pages == [1, 2, 1]
        assert not _page(runner, 1)["placeholder"]


def test_retry_after_the_page_loop_runs_before_the_files_are_written(tmp_path):
    client = _GatedClient(fail={1}, gated=set())
    pressed = []

    class Runner(PdfImageTranslationRunner):
        def _run_inplace_pages_for_translation(self, *args):
            if not pressed:
                pressed.append(self.request_page_regenerate(**KEY, page_number=1))
            return super()._run_inplace_pages_for_translation(*args)

    with _running(tmp_path, client, 2, Runner) as (runner, thread):
        _finish(client, thread)
        assert client.pages == [1, 2, 1]
        assert not _page(runner, 1)["placeholder"]


def test_skip_applies_at_once_and_a_queued_retry_can_be_cancelled(tmp_path):
    client = _GatedClient(fail={1, 2}, gated={3})
    with _running(tmp_path, client, 4) as (runner, thread):
        assert client.started[3].wait(5)
        runner.request_page_skip(**KEY, page_number=1)
        _until(lambda: _page(runner, 1)["user_skipped"])
        runner.request_page_regenerate(**KEY, page_number=2)
        assert runner.cancel_page_action(**KEY, page_number=2)["cancelled"] == "regenerate"
        _finish(client, thread)
        assert client.pages == [1, 2, 3, 4]


def test_a_retry_queued_before_pause_waits_for_resume(tmp_path):
    client = _GatedClient(fail={1}, gated={2})
    with _running(tmp_path, client, 3) as (runner, thread):
        assert client.started[2].wait(5)
        runner.request_page_regenerate(**KEY, page_number=1)
        runner.pause()
        client.gates[2].set()
        _until(lambda: _page(runner, 2)["status"] == "success")
        time.sleep(0.5)
        assert client.pages == [1, 2] and _page(runner, 1)["pending_action"] == "regenerate"
        runner.resume()
        _finish(client, thread)
        assert sorted(client.pages) == [1, 1, 2, 3]


def test_stop_drops_a_queued_retry_without_paying_for_it(tmp_path):
    client = _GatedClient(fail={1}, gated={2})
    with _running(tmp_path, client, 3) as (runner, thread):
        assert client.started[2].wait(5)
        runner.request_page_regenerate(**KEY, page_number=1)
        runner.stop()
        _finish(client, thread)
        assert client.pages == [1, 2]
        page = _page(runner, 1)
        assert page["placeholder"] and not page["pending_action"] and not page["retry_active"]
        assert any(isinstance(m, StoppedMsg) for m in _drain_all_messages(runner))


def test_press_while_files_are_written_is_refused_not_lost(tmp_path):
    client = _GatedClient(fail={1}, gated=set())
    with _running(tmp_path, client, 2, _SlowAssemblePdfRunner) as (runner, thread):
        assert runner.assembly_started.wait(5)
        assert runner.pdf_page_snapshot()["accepts_page_actions"] is False
        with pytest.raises(PdfPageActionError, match="正在生成输出文件"):
            runner.request_page_regenerate(**KEY, page_number=1)
        runner.release_assembly.set()
        _finish(client, thread)
        assert client.pages == [1, 2]
