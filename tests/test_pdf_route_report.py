"""任务报告里「每页用的方式」：按页自动选择时每种方式用在了哪几页。"""

from __future__ import annotations

from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
from core.formats.pdf.pdf_task_report import ROUTE_USED_LABELS, _page_ranges, _route_report_lines, page_route_used


def _page(number: int, **fields) -> PdfPageRecord:
    return PdfPageRecord(page_number=number, source_image_path="", **fields)


def test_page_ranges_join_consecutive_pages():
    assert _page_ranges([8, 1, 2, 3, 5, 7]) == "1–3、5、7–8"
    assert _page_ranges([4]) == "4"


def test_each_page_gets_the_route_it_was_finally_put_in_with():
    reflow, word, inplace, image, placeholder, kept, unfinished = ROUTE_USED_LABELS
    cases = [
        (_page(1, babeldoc_status="done", skipped_oversize=True), reflow),
        (_page(2, word_requested=True, word_status="done", skipped_oversize=True), word),
        (_page(3, inplace_requested=True, inplace_status="done", skipped_oversize=True), inplace),
        (_page(4, inplace_requested=True, inplace_status="kept_original", skipped_oversize=True), kept),
        (_page(5, inplace_requested=True, inplace_status="stopped", skipped_oversize=True), unfinished),
        (_page(6, status="success"), image),
        (_page(7, status="placeholder", placeholder=True), placeholder),
        (_page(8, skipped_oversize=True, blank_page=True), kept),
        (_page(9, status="pending"), unfinished),
    ]
    assert [page_route_used(page) for page, _label in cases] == [label for _page_, label in cases]


def test_the_report_lists_the_pages_of_each_route_and_explains_the_others_once():
    record = PdfFileRecord(name="notes.pdf", source_path="notes.pdf", relative_path="notes.pdf", document_kind="text")
    record.word_segments = [{"first_page": 3, "last_page": 3, "status": "failed", "message": "经 Word 重新排版没通过检查（图或框线丢了）"}]
    note = "段落重排没通过检查（列表被并成了一段）；经 Word 重新排版没通过检查（图或框线丢了），改用原位替换"
    record.pages = [
        _page(1, babeldoc_status="done", skipped_oversize=True),
        _page(2, babeldoc_status="done", skipped_oversize=True),
        _page(3, inplace_requested=True, inplace_status="done", skipped_oversize=True, route_note=note),
        _page(4, word_requested=True, word_status="done", skipped_oversize=True,
              route_note="段落重排没通过检查（字缩得太小），改经 Word 重新排版"),
    ]
    lines = _route_report_lines(record)
    assert lines == [
        "- 文件类型判断：文字文档",
        "- 每页用的方式：",
        "  - 重新排版（段落重排组件）：2 页（第 1–2 页）",
        "  - 重新排版（经 Word）：1 页（第 4 页）",
        "  - 原位替换：1 页（第 3 页）",
        f"- 第 3 页：{note}",
        "- 第 4 页：段落重排没通过检查（字缩得太小），改经 Word 重新排版",
    ]


def test_whole_page_image_translation_has_no_route_summary():
    record = PdfFileRecord(name="scan.pdf", source_path="scan.pdf", relative_path="scan.pdf")
    record.pages = [_page(1, status="success")]
    assert _route_report_lines(record) == []


def test_a_page_that_ended_on_the_least_bad_reflow_copy_is_not_counted_as_image_translation():
    from core.formats.pdf.pdf_task_report import _file_record_to_result

    record = PdfFileRecord(name="notes.pdf", source_path="notes.pdf", relative_path="notes.pdf", document_kind="text")
    record.pages = [_page(1, babeldoc_status="done", skipped_oversize=True,
                          route_note="段落重排没通过检查（字缩得太小）；原位替换也没通过检查（上下标被排成了正文大小），"
                                     "用了问题最少的段落重排结果")]
    detail = _file_record_to_result(record)["detail"]
    assert "1 页几种方式都没通过检查，用了问题最少的重新排版结果" in detail and "图像翻译" not in detail
