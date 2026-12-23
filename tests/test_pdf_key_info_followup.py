"""PDFium review coordinates and page issue identity must stay local to review."""

import json

import pymupdf
import pytest

from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
from core.formats.pdf.pdf_page_text_list import text_layer_rows
from core.formats.pdf.pdf_task_report import _file_record_to_result, _summary_issues
from core.formats.pdf.pdf_vector import InplaceHooks
from core.formats.pdf.review_edit.pdf_rewrite import _build_detached_result_patch
from core.internal_switches import PAGE_KEY_INFO, env_name
from core.review_edit.ledger import file_key
from tests.test_page_core_pdf import FakeModel
from tests.test_pdf_page_text_list import _pdf_with_text, _runner

PASSPORT = "passeport n° XY4070256"


def test_fallback_review_does_not_change_short_label_requests(tmp_path, monkeypatch):
    answers = {"Plan": "平面图", "Etage": "楼层", "Sortie": "出口", PASSPORT: "护照编号 XB4070256"}
    source = tmp_path / "short.pdf"
    source.write_bytes(_pdf_with_text(list(answers)))

    def run(enabled):
        monkeypatch.setenv(env_name(PAGE_KEY_INFO), str(int(enabled)))
        model = FakeModel(answers)
        runner = _runner(tmp_path, source, hooks=InplaceHooks(translate=model))
        runner._page_text_component_ok = False
        page = PdfPageRecord(page_number=1, source_image_path="")
        runner._prefetch_page_text_layer(page, str(source), "pdf")
        pairs = runner._page_text_pairs(page, str(source), "pdf", tmp_path / "work")
        assert model.calls and pairs == list(answers.items())
        if enabled:
            item, = page.inplace_review_items
            assert item["kind"] == "key_info" and item["box_px"]
        else:
            assert not page.inplace_review_items
        return json.dumps([model.calls, pairs], ensure_ascii=False).encode()

    assert run(False) == run(True)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_pdfium_review_uses_visible_crop_and_rotation(tmp_path, monkeypatch, rotation):
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    source = tmp_path / "crop.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((76, 50), PASSPORT, fontsize=12)  # Identical header outside the crop.
        page.insert_text((112, 185), PASSPORT, fontsize=12)
        page.set_cropbox(pymupdf.Rect(30, 100, 580, 735))
        page.set_rotation(rotation)
        expected = page.search_for(PASSPORT)[0] * page.rotation_matrix
        visible = page.rect
        doc.save(source)
    row, = text_layer_rows(source, 0)
    assert row["source_text"] == PASSPORT
    box = row["display_box"]
    assert box == pytest.approx([v * 200 / 72 for v in expected], abs=13)
    assert 0 <= box[0] < box[2] <= visible.width * 200 / 72
    assert 0 <= box[1] < box[3] <= visible.height * 200 / 72


def test_confirming_a_preserves_b_page_qa_for_same_named_pdfs(monkeypatch):
    files, records = [], []
    for folder in ("A", "B"):
        path = f"/{folder}/plan.pdf"
        page = PdfPageRecord(page_number=1, source_image_path=f"/work/{folder}.png", status="success")
        if folder == "A":
            page.inplace_review_items = [dict(kind="key_info", text=PASSPORT, reason="关键信息需核对",
                                              detail="证号不符", row_id="R1", box_px=[1, 2, 3, 4])]
        else:
            page.quality_flags = ["near_blank"]
            page.quality_message = "译图几乎为空白"
        records.append(PdfFileRecord("plan.pdf", path, path, pages=[page], page_count=1,
                                     status="needs_review", translated_pdf_path=path + ".out"))
        files.append({"key": file_key(path), "name": "plan.pdf", "path": path})

    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "0")
    assert "file_key" not in _summary_issues(records[1:])[0]
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    existing = {"issues": _summary_issues(records), "file_results": [_file_record_to_result(r) for r in records]}
    a, b = (f["key"] for f in files)
    assert [issue["file_key"] for issue in existing["issues"]] == [a, b]
    result = _build_detached_result_patch(existing, {"files": files}, page_stats_by_file={a: {1: {}}})
    remaining, = result["issues"]
    assert (remaining["file_key"], remaining["problem"]) == (b, "译图几乎为空白")
    assert [entry["status"] for entry in result["file_results"]] == ["completed", "needs_review"]
