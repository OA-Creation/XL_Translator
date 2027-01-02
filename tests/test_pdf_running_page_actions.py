"""单页重试、跳过不用先暂停：运行中点了就排队，轮到就跑，不重复付费。"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

import pymupdf
import pypdfium2
import pytest

from core.api_scheduler import WeightedApiScheduler
from core.formats.pdf.pdf_image_translation import (
    PDF_PAGE_IMAGE_STASH_PREFIX,
    ImageModelUnavailableError,
    PdfFileItem,
    PdfImageTranslationRunner,
    PdfPageActionError,
)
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
def _running(tmp_path: Path, client: _GatedClient, pages: int, runner_type=PdfImageTranslationRunner, ahead: int = 0,
             workers: int = 1, places: int = 1, retries: int = 0, first: PdfFileItem | None = None):
    (tmp_path / "source.pdf").write_bytes(b"%PDF-1.4\n")
    settings = _page_review_settings(tmp_path)
    settings.pdf.page_retry_attempts = retries
    settings.pdf.page_generation_concurrency = workers
    runner = runner_type(
        ([first] if first else [])
        + [PdfFileItem(path=tmp_path / "source.pdf", name="source", size_kb=1.0, page_count=pages)],
        settings, source_root=tmp_path, image_client=client, task_logger_enabled=False,
        **({"api_scheduler": WeightedApiScheduler(places)} if workers > places else {}),
    )
    with patch.dict(sys.modules, {"pypdfium2": _fake_pdfium_module_by_page_count({"source.pdf": pages})}), \
            patch("core.model_roles.get_key", return_value="secret"), \
            patch("core.formats.pdf.pdf_image_translation.PDF_PAGE_RENDER_AHEAD_COUNT", ahead):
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


@pytest.mark.parametrize("ahead", [0, 2])
def test_retries_queued_after_the_page_loop_keep_their_page_until_they_start(tmp_path, ahead):
    client = _GatedClient(fail=set(), gated={4})
    pressed = []

    class Runner(PdfImageTranslationRunner):
        def _run_inplace_pages_for_translation(self, *args):
            if not pressed:
                pressed.extend(self.request_page_regenerate(**KEY, page_number=n) for n in (1, 2, 3))
            return super()._run_inplace_pages_for_translation(*args)

    with _running(tmp_path, client, 3, Runner, ahead) as (runner, thread):
        assert client.started[4].wait(5)
        assert _page(runner, 3)["pending_action"] == "regenerate"
        assert runner.cancel_page_action(**KEY, page_number=3)["cancelled"] == "regenerate"
        runner.stop()
        _finish(client, thread)
        assert client.pages == [1, 2, 3, 1]
        assert [_page(runner, n)["status"] for n in (1, 2, 3)] == ["success"] * 3
        assert Path(runner._prepared_files[0].record.translated_pdf_path).is_file()


def test_retry_forgets_what_was_found_on_the_old_image(tmp_path):
    client = _GatedClient(fail={1}, gated={2, 3})
    with _running(tmp_path, client, 3) as (runner, thread):
        assert client.started[2].wait(5)
        record = runner._prepared_files[0].record
        old = {(str(record.source_path), 1, "old.png"), (str(record.source_path), 2, "kept.png")}
        runner._ocr_repaired_images.update(old)
        runner.__dict__.setdefault("_image_page_reviews", {})[(str(record.source_path), 1)] = {"source_page": 1}
        runner.request_page_regenerate(**KEY, page_number=1)
        client.gates[2].set()
        assert client.started[3].wait(5)
        assert {item[2] for item in runner._ocr_repaired_images} == {"kept.png"}
        assert (str(record.source_path), 1) not in runner._image_page_reviews


def test_ending_a_paused_task_keeps_a_skip_and_drops_a_retry(tmp_path):
    client = _GatedClient(fail={1, 2}, gated={3})
    with _running(tmp_path, client, 4) as (runner, thread):
        assert client.started[3].wait(5)
        runner.pause()
        client.gates[3].set()
        _until(lambda: _page(runner, 3)["status"] == "success")
        time.sleep(0.4)
        runner.request_page_skip(**KEY, page_number=1)
        runner.request_page_regenerate(**KEY, page_number=2)
        runner.end_paused()
        _finish(client, thread)
        assert client.pages == [1, 2, 3]
        assert _page(runner, 1)["user_skipped"] and not _page(runner, 2)["pending_action"]


@pytest.mark.parametrize("fatal", [False, True])
def test_a_retry_that_got_no_answer_gives_the_old_page_back(tmp_path, fatal):
    """Stopped while it still waited for a place at the model, or ended by a model that is gone."""
    client = _GatedClient(fail=set(), gated={2})
    in_worker = threading.Event()

    class Runner(PdfImageTranslationRunner):
        def _generate_page_with_retries(self, page_record, *args, **kwargs):
            if page_record.page_number == 1 and client.pages:
                in_worker.set()
                if fatal:
                    raise ImageModelUnavailableError("made-up: model gone")
                self._stop_event.wait(5)
            return super()._generate_page_with_retries(page_record, *args, **kwargs)

    with _running(tmp_path, client, 2, Runner) as (runner, thread):
        assert client.started[2].wait(5)
        record = runner._prepared_files[0].record
        image = Path(record.pages[0].translated_image_path)
        old = image.read_bytes()
        runner._ocr_repaired_images.add((str(record.source_path), 1, "old.png"))
        runner.request_page_regenerate(**KEY, page_number=1)
        client.gates[2].set()
        assert in_worker.wait(5)
        if not fatal:
            runner.stop()
        _finish(client, thread)
        assert client.pages == [1, 2]
        assert [p.page_number for p in record.pages] == [1, 2]
        assert _page(runner, 1)["status"] == "success" and not _page(runner, 1)["retry_active"]
        assert image.read_bytes() == old
        assert (str(record.source_path), 1, "old.png") in runner._ocr_repaired_images
        assert (runner._submitted_page_count, runner._completed_page_count) == (2, 2)
        assert not [p for p in image.parent.iterdir() if p.name.startswith(PDF_PAGE_IMAGE_STASH_PREFIX)]
        if not fatal:
            assert Path(record.translated_pdf_path).is_file()


def test_with_pages_rendered_ahead_a_waiting_retry_can_still_be_cancelled(tmp_path):
    client = _GatedClient(fail={1}, gated={2, 3, 4})
    with _running(tmp_path, client, 6, ahead=2) as (runner, thread):
        assert client.started[2].wait(5)
        _until(lambda: runner._submitted_page_count == 4)  # page 2 runs, pages 3 and 4 wait
        runner.request_page_regenerate(**KEY, page_number=1)
        client.gates[2].set()
        assert client.started[3].wait(5)
        time.sleep(0.3)
        assert _page(runner, 1)["pending_action"] == "regenerate"
        assert _page(runner, 5)["status"] == "pending"  # nothing new got in before the retry
        assert runner.cancel_page_action(**KEY, page_number=1)["cancelled"] == "regenerate"
        runner.request_page_regenerate(**KEY, page_number=1)
        _finish(client, thread)
        assert client.pages == [1, 2, 3, 4, 1, 5, 6]


def _three_retries_for_one_place(tmp_path, client):
    """Automatic concurrency: more workers than places at the model, so a worker holds a page long before it may start."""
    pressed = []

    class Runner(PdfImageTranslationRunner):
        def _run_inplace_pages_for_translation(self, *args):
            if not pressed:
                pressed.extend(self.request_page_regenerate(**KEY, page_number=n) for n in (1, 2, 3))
            return super()._run_inplace_pages_for_translation(*args)

    return _running(tmp_path, client, 3, Runner, workers=3, places=1)


def test_only_the_retry_at_the_model_has_started_the_others_can_be_cancelled(tmp_path):
    client = _GatedClient(fail=set(), gated={4})
    with _three_retries_for_one_place(tmp_path, client) as (runner, thread):
        assert client.started[4].wait(5)
        _until(lambda: len(runner._requeued_pages) == 3)  # every worker holds one
        first = client.pages[3]
        second, third = [n for n in (1, 2, 3) if n != first]
        assert [n for n in (1, 2, 3) if _page(runner, n)["retry_active"]] == [first]
        assert _page(runner, second)["pending_action"] == "regenerate" and _page(runner, second)["status"] == "success"
        runner.request_page_regenerate(**KEY, page_number=third)  # a second press does not queue it twice
        assert runner.cancel_page_action(**KEY, page_number=second)["cancelled"] == "regenerate"
        assert runner.cancel_page_action(**KEY, page_number=second)["cancelled"] == ""
        assert not _page(runner, second)["pending_action"]
        with pytest.raises(PdfPageActionError, match="无法取消"):
            runner.cancel_page_action(**KEY, page_number=first)
        _until(lambda: len(runner._requeued_pages) == 2)
        image = Path(next(p for p in runner._prepared_files[0].record.pages if p.page_number == second).translated_image_path)
        assert image.is_file()
        _finish(client, thread)
        assert sorted(client.pages[3:]) == sorted([first, third])
        assert (runner._submitted_page_count, runner._completed_page_count) == (3, 3)
        assert Path(runner._prepared_files[0].record.translated_pdf_path).is_file()


def test_a_paid_retry_is_kept_when_its_own_review_ends_the_task(tmp_path):
    """The page is delivered as it is, then the model turns out to be gone: the new page stays, not the old one."""
    client = _GatedClient(fail={1}, gated={2})

    class Runner(PdfImageTranslationRunner):
        def _generate_page_with_retries(self, page_record, *args, **kwargs):
            again = page_record.page_number == 1 and client.pages
            result = super()._generate_page_with_retries(page_record, *args, **kwargs)
            if again:
                assert page_record.status == "success"
                raise ImageModelUnavailableError("made-up: model gone")
            return result

    with _running(tmp_path, client, 2, Runner) as (runner, thread):
        assert client.started[2].wait(5)
        runner.request_page_regenerate(**KEY, page_number=1)
        _finish(client, thread)
        assert client.pages == [1, 2, 1]
        assert _page(runner, 1)["status"] == "success"
        assert Path(runner._prepared_files[0].record.pages[0].translated_image_path).is_file()
        assert (runner._submitted_page_count, runner._completed_page_count) == (2, 2)


class _WrongShapeThenGone(_GatedClient):
    """The third drawing has the wrong shape; after it the model is gone."""

    def generate_page(self, **kwargs):
        image = super().generate_page(**kwargs)
        if len(self.pages) > 3:
            raise ImageModelUnavailableError("made-up: no credit")
        return _png_bytes(1600, 1200) if len(self.pages) == 3 else image


@pytest.mark.parametrize("finished", [False, True])
def test_a_retry_keeps_its_paid_drawing_when_the_next_one_finds_no_model(tmp_path, finished):
    client = _WrongShapeThenGone(fail={1}, gated={2})
    with _running(tmp_path, client, 2) as (runner, thread):
        assert client.started[2].wait(5)
        if finished:
            _finish(client, thread)
            with pymupdf.open() as source:  # the output shows the original of a page with a doubt
                source.new_page(), source.new_page()
                source.save(runner._prepared_files[0].record.source_copy_path)
            with patch.dict(sys.modules, {"pypdfium2": pypdfium2}):
                runner.rerun_page(**KEY, page_number=1)
                _until(lambda: not runner.page_rerun_state()["active"])
            assert not runner.page_rerun_state()["error"]
        else:
            runner.request_page_regenerate(**KEY, page_number=1)
            _finish(client, thread)
        assert client.pages == [1, 2, 1, 1]
        page = next(page for page in runner._prepared_files[0].record.pages if page.page_number == 1)
        assert page.status == "emergency_normalized" and not page.placeholder and page.emergency_ratio_normalized
        assert (page.quality_flags, page.quality_message, page.error) == ([], "", "")  # 只是比例：不标需复核
        assert Path(page.translated_image_path).is_file()


def test_a_page_is_never_missing_while_its_old_result_comes_back(tmp_path):
    client = _GatedClient(fail=set(), gated={4})
    with _three_retries_for_one_place(tmp_path, client) as (runner, thread):
        assert client.started[4].wait(5)
        _until(lambda: len(runner._requeued_pages) == 3)
        record = runner._prepared_files[0].record
        seen = []
        forget = runner._record_page_completed
        restore = runner._restore_page_image_stash
        look = lambda: seen.append([page.page_number for page in record.pages])  # noqa: E731
        with patch.object(runner, "_restore_page_image_stash", lambda *a: (look(), restore(*a))), \
                patch.object(runner, "_record_page_completed", lambda *a: (look(), forget(*a))):
            runner.cancel_page_action(**KEY, page_number=next(n for n in (1, 2, 3) if n != client.pages[3]))
            _until(lambda: len(seen) >= 2)
        assert seen[:2] == [[1, 2, 3], [1, 2, 3]]
        _finish(client, thread)


def test_a_cancelled_retry_can_be_asked_for_again_at_once(tmp_path):
    client = _GatedClient(fail=set(), gated={4})
    with _three_retries_for_one_place(tmp_path, client) as (runner, thread):
        assert client.started[4].wait(5)
        _until(lambda: len(runner._requeued_pages) == 3)
        second = next(n for n in (1, 2, 3) if n != client.pages[3])
        runner.cancel_page_action(**KEY, page_number=second)
        runner.request_page_regenerate(**KEY, page_number=second)
        assert _page(runner, second)["pending_action"] == "regenerate"
        _finish(client, thread)
        assert sorted(client.pages[3:]) == [1, 2, 3]
        assert (runner._submitted_page_count, runner._completed_page_count) == (3, 3)


def test_a_skip_replaces_a_retry_that_waits_for_the_model(tmp_path):
    client = _GatedClient(fail={1, 2, 3}, gated={4})
    with _three_retries_for_one_place(tmp_path, client) as (runner, thread):
        assert client.started[4].wait(5)
        _until(lambda: len(runner._requeued_pages) == 3)
        second = next(n for n in (1, 2, 3) if n != client.pages[3])
        runner.request_page_skip(**KEY, page_number=second)
        assert _page(runner, second)["pending_action"] == "skip"
        _until(lambda: _page(runner, second)["user_skipped"])
        _finish(client, thread)
        assert second not in client.pages[3:] and len(client.pages) == 5
        assert _page(runner, second)["placeholder"]


def test_a_paid_retry_is_kept_when_another_page_ends_the_task(tmp_path):
    client = _GatedClient(fail={1}, gated={2, 3})

    class Runner(PdfImageTranslationRunner):
        def _generate_page_with_retries(self, page_record, *args, **kwargs):
            if page_record.page_number == 2:
                assert client.started[1].wait(5)  # page 1 asks first, so it is the one that fails
            if page_record.page_number == 3:
                assert client.started[3].wait(5)
                raise ImageModelUnavailableError("made-up: model gone")
            return super()._generate_page_with_retries(page_record, *args, **kwargs)

    with _running(tmp_path, client, 4, Runner, workers=2) as (runner, thread):
        assert client.started[2].wait(5)
        _until(lambda: _page(runner, 1)["placeholder"])
        runner.request_page_regenerate(**KEY, page_number=1)
        client.gates[2].set()
        assert client.started[3].wait(5)
        _until(lambda: runner._stop_event.is_set())
        _finish(client, thread)
        assert client.pages == [1, 2, 1]
        assert _page(runner, 1)["status"] == "success"
        assert runner._completed_page_count == 2


def test_the_old_page_comes_back_when_the_task_ends_during_a_bad_retry(tmp_path):
    client = _GatedClient(fail=set(), gated={2})
    calls: list[int] = []

    class Runner(PdfImageTranslationRunner):
        def _generate_page_with_retries(self, page_record, *args, **kwargs):
            calls.append(page_record.page_number)
            if page_record.page_number == 3:
                assert client.started[1].wait(5)
                _until(lambda: calls.count(1) == 2)
                raise ImageModelUnavailableError("made-up: model gone")
            if calls.count(1) == 2 and page_record.page_number == 1:
                assert self._stop_event.wait(5)
                page_record.status, page_record.placeholder, page_record.incomplete = "placeholder_pending", True, True
                return page_record
            return super()._generate_page_with_retries(page_record, *args, **kwargs)

    with _running(tmp_path, client, 4, Runner, workers=2) as (runner, thread):
        assert client.started[2].wait(5)
        _until(lambda: _page(runner, 1)["status"] == "success")
        runner.request_page_regenerate(**KEY, page_number=1)
        _finish(client, thread)
        page = next(item for item in runner._prepared_files[0].record.pages if item.page_number == 1)
        assert page.status == "success" and not page.incomplete and Path(page.translated_image_path).is_file()


def test_an_image_file_that_fails_again_is_counted_once(tmp_path):
    client = _GatedClient(fail={1, 3}, gated={2})
    (tmp_path / "photo.png").write_bytes(_png_bytes(1200, 1600))
    photo = PdfFileItem(path=tmp_path / "photo.png", name="photo", size_kb=1.0, page_count=1, source_type="image")
    with _running(tmp_path, client, 2, first=photo) as (runner, thread):
        assert client.started[2].wait(5)
        assert _page(runner, 1)["status"] == "failed"
        runner.request_page_regenerate(relative_path="photo.png", page_number=1)
        client.gates[2].set()
        _finish(client, thread)
        assert len(client.pages) == 4
        assert (runner._submitted_page_count, runner._completed_page_count) == (3, 3)
        assert _page(runner, 1)["status"] == "failed" and not _page(runner, 1)["retry_active"]


def test_a_corrected_page_translated_without_the_image_model_is_marked():
    from types import SimpleNamespace

    from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord

    fix = {"source": "", "value": "Pont B", "printed": "Pont A", "source_box": None, "box": None}
    runner = object.__new__(PdfImageTranslationRunner)
    runner._page_action_lock, runner._requeued_pages, runner._rerun_page_key = threading.RLock(), {}, None
    runner._corrections_in_use = {("a.pdf", 1): [fix]}
    page = PdfPageRecord(page_number=1, source_image_path="", file_name="a.pdf", status="success", skipped_oversize=True)
    record = PdfFileRecord("a.pdf", "a.pdf", "a.pdf", pages=[page], corrections_waiting={"1": [fix]})
    runner._retry_answered(SimpleNamespace(record=record), page)
    assert (page.corrections, page.quality_flags, record.corrections_waiting) == ([fix], ["correction_missing"], {})


@pytest.mark.parametrize("fails", [False, True])
def test_a_corrected_page_that_runs_again_during_the_task_still_gets_its_corrections(tmp_path, fails):
    client = _GatedClient(fail={3} if fails else set(), gated={2})
    asked: list[str] = []
    draw = client.generate_page
    client.generate_page = lambda **kwargs: (asked.append(kwargs["review_feedback"] or ""), draw(**kwargs))[1]
    fix = {"source": "", "value": "Pont B", "printed": "Pont A", "source_box": None, "box": [0.1, 0.1, 0.4, 0.2]}
    with _running(tmp_path, client, 3) as (runner, thread):
        assert client.started[2].wait(5)
        record = runner._find_prepared_file("source.pdf").record
        record.pages[0].corrections = [fix]  # as in a continued task
        runner.request_page_regenerate(**KEY, page_number=1)
        with patch.object(runner, "_read_redrawn_image_ocr",
                          return_value=([{"source_text": "Pont A", "display_box": [1, 1, 9, 9]}], (100, 100))):
            _finish(client, thread)
    assert client.pages == [1, 2, 1, 3]
    assert ["Pont B" in text for text in asked] == [False, False, True, False]
    page = next(item for item in record.pages if item.page_number == 1)
    assert page.corrections == [fix]
    assert not page.placeholder  # a failed try gives the old page back
    if not fails:  # the new picture does not show it: said so, and the automatic repair leaves it alone
        assert [item["source_value"] for item in page.ocr_patch_review_items] == ["Pont B"]
        assert (record.source_path, 1, page.translated_image_path) in runner._ocr_repaired_images
