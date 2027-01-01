"""重新生成一页，图像服务一直报错：原来画好的那一页要留着，不能换成失败页。样例都是编的。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pypdfium2 as pdfium

from core.formats.pdf import pdf_image_translation as _pit
from core.formats.pdf.pdf_incomplete_page import RETRY_KEPT_ERROR
from tests.test_pdf_resume import _write_source_pdf
from tests.test_pdf_review_levels import _Images, _Reviews, _shade
from tests.test_pdf_version_choice import PASSED, _rerun, _task


def _page(runner, number: int):
    return next(page for page in runner._prepared_files[0].record.pages if page.page_number == number)


def _delivered_shade(runner) -> int:
    document = pdfium.PdfDocument(runner._prepared_files[0].record.translated_pdf_path)
    try:
        image = document[0].render(scale=1).to_pil().convert("L")
        return image.getpixel((image.width // 2, image.height // 2))
    finally:
        document.close()


def test_a_finished_page_is_not_replaced_by_a_failed_one(tmp_path: Path) -> None:
    _write_source_pdf(tmp_path / "source.pdf", 2)
    images = _Images(100, 90, error=RuntimeError("HTTP 500"))
    with patch("core.model_roles.get_key", return_value="secret"):
        runner = _task(tmp_path, images, _Reviews(PASSED, PASSED, PASSED), pages=2)
        runner._run()
        assert _rerun(runner).endswith(RETRY_KEPT_ERROR)
        assert _shade(_page(runner, 1)) == 100 and _page(runner, 1).status == "success"
        assert _delivered_shade(runner) == 100 and runner._prepared_files[0].record.status == "completed"
        images.shades = [120]
        assert _rerun(runner) == ""  # the service is back: the new page is used
    assert _delivered_shade(runner) == 120


def test_a_failed_retry_while_running_keeps_the_page(tmp_path: Path) -> None:
    _write_source_pdf(tmp_path / "source.pdf", 2)
    images = _Images(100, 90, error=RuntimeError("HTTP 500"))
    draw = images.generate_page

    def generate_page(**kwargs):
        if len(images.feedback) == 1:
            runner.request_page_regenerate(relative_path="source.pdf", page_number=1)
        return draw(**kwargs)

    images.generate_page = generate_page  # type: ignore[method-assign]
    with patch("core.model_roles.get_key", return_value="secret"), patch.object(_pit, "PDF_PAGE_RENDER_AHEAD_COUNT", 0):
        runner = _task(tmp_path, images, _Reviews(PASSED, PASSED), pages=2)
        runner._run()
    assert len(images.feedback) == 4  # page 1, page 2 and two failed tries
    assert [_shade(_page(runner, number)) for number in (1, 2)] == [100, 90]
    assert _delivered_shade(runner) == 100 and runner._completed_page_count == 2
