"""内存紧时少开新的 PDF 页：每页仍只做一次，不丢页，也不会互相等住。"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import core.formats.pdf.pdf_image_translation as pdf
from core.formats.pdf.pdf_scan_scene import SCENE_PAGES, ScanSceneGate
from settings import AppSettings

PAGES = 12


def _run(tmp_path: Path, monkeypatch, limits, work, concurrency: int = 6) -> list[int]:
    """12 页假的渲染结果走真的逐页循环；``limits(做过几页)`` 是当时内存允许的页数。"""
    source = tmp_path / "scan.png"
    Image.new("L", (12, 16), 255).save(source)
    item = pdf.PdfFileItem(path=source, name=source.name, size_kb=1, source_type=pdf.SOURCE_TYPE_IMAGE)
    runner = pdf.PdfImageTranslationRunner([item], AppSettings(target_lang="en"), source_root=tmp_path,
                                           task_logger_enabled=False)
    prepared = runner._prepare_pdf_files(output_dir=tmp_path / "out", app_managed=True)[0]
    prepared.record.page_count = runner._total_page_count = PAGES
    done: list[int] = []

    def generate(page, *_args, **_kwargs):
        work(page.page_number)
        page.status = "completed"
        done.append(page.page_number)
        return page

    monkeypatch.setattr(runner, "_iter_rendered_pages", lambda files: (
        (prepared, pdf.PdfPageRecord(number, str(source))) for number in range(1, PAGES + 1)))
    monkeypatch.setattr(runner, "_generate_page_with_retries", generate)
    monkeypatch.setattr(pdf, "parallel_pages", lambda limit: limits(len(done)))
    paused = runner._process_prepared_pages(
        [prepared], max_attempts=1, scheduler=SimpleNamespace(), review_scheduler=SimpleNamespace(),
        model_config=SimpleNamespace(), review_model_config=None, concurrency=concurrency, total_pages=PAGES)
    assert paused is False
    assert [page.page_number for page in prepared.record.pages] == list(range(1, PAGES + 1))
    return done


def test_new_pages_wait_while_memory_is_tight_and_none_is_lost(tmp_path, monkeypatch):
    first_six = threading.Barrier(6)  # 开头内存宽裕：6 页同时在做，才一起放行
    lock, running, most_when_tight = threading.Lock(), set(), []

    def work(number: int) -> None:
        with lock:
            running.add(number)
            if number > 6:
                most_when_tight.append(len(running))
        if number <= 6:
            first_six.wait(20)
        time.sleep(0.02)
        with lock:
            running.discard(number)

    done = _run(tmp_path, monkeypatch, lambda finished: 6 if finished == 0 else 3, work)
    assert sorted(done) == list(range(1, PAGES + 1))
    assert max(most_when_tight) <= 3


@pytest.mark.parametrize("concurrency", [1, 2, 6])
def test_the_first_scanned_pages_never_wait_for_pages_that_are_not_started(tmp_path, monkeypatch, concurrency):
    """整份说明要等前几页都读完字；只放一页进来的话，它会一直等到超时。"""
    gate = ScanSceneGate(min(SCENE_PAGES, concurrency))
    for _ in range(PAGES):
        gate.expect()

    def work(number: int) -> None:
        assert gate.contribute(number, ["Plan"], write=lambda pages: "scene", should_stop=lambda: False,
                               timeout=20) == "scene"

    started = time.monotonic()
    done = _run(tmp_path, monkeypatch, lambda finished: 1, work, concurrency)
    assert sorted(done) == list(range(1, PAGES + 1)) and time.monotonic() - started < 15
