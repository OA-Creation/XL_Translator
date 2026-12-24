"""What the corrections of one page mean: which place, what the image model is told, what counts as done."""
import pytest

from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_page_checks import page_version
from core.formats.pdf.pdf_page_corrections import corrected_context, corrected_pairs, missing_corrections, resolve_corrections
from tests import test_pdf_page_checks as checks
from tests.test_pdf_page_checks import SPOT

completed, finished = checks.completed, checks.finished


def test_corrections_of_other_places_are_not_overwritten(finished):
    _, _, _, record, _ = finished
    page = record.pages[1]
    hint = {**SPOT, "printed_value": "请对照原文核对", "kind": "pre_read_issue", "box_px": None, "src_box_px": None}
    page.ocr_patch_review_items = [{**hint, "source_value": "一处看不清"}, {**hint, "source_value": "另一处看不清"}]
    both = resolve_corrections(page, page_version(page), [{"doubt": 1, "value": "4.7"}, {"doubt": 2, "value": "5.7"}])
    assert [(item["source"], item["printed"], item["value"]) for item in both] == [("一处看不清", "", "4.7"), ("另一处看不清", "", "5.7")]

    page.ocr_patch_review_items = [dict(SPOT)]
    page.corrections = resolve_corrections(page, page_version(page), [{"doubt": 1, "value": "4.75"}])
    page.ocr_patch_review_items = []
    first, second = resolve_corrections(page, page_version(page), [{"find": "4.15", "value": "5.15"}])
    assert first == page.corrections[0] and second["value"] == "5.15" and second["box"] is None


@pytest.mark.parametrize("before, wish, stands, find, value, result", [
    ("5 kN", "5 kN/m²", "5 kN", "5 kN", "5 kN/m", ("5 kN", "5 kN/m")),  # not drawn: exactly what was written
    ("阀门", "主阀门", "阀门", "阀门", "闸阀", ("阀门", "闸阀")),
    ("阀门 DN50", "闸阀 DN50", "阀门 DN50", "阀门", "球阀", ("阀门 DN50", "球阀 DN50")),
    ("5 kN", "6 kN", "荷载 5 kN", "荷载 5 kN", "荷载 7 kN", ("荷载 5 kN", "荷载 7 kN")),
    ("阀门", "主阀门", "进水阀门", "进水阀门", "进水闸阀", ("进水阀门", "进水闸阀")),
    ("5 kN", "5 kN/m²", "5 kN/m²", "5 kN", "6 kN", ("5 kN", "6 kN/m²")),  # drawn: only this part changes
    ("阀门", "主阀门", "主阀门", "阀门", "闸阀", ("阀门", "主闸阀")),
    ("阀门", "主阀门", "进水主阀门", "进水主阀门", "进水闸阀", ("进水阀门", "进水闸阀")),
])
def test_a_place_corrected_again(finished, before, wish, stands, find, value, result):
    page = finished[3].pages[1]
    drawn = wish in stands
    box = [0.1, 0.1, 0.3, 0.12]
    page.corrections = [{"source": "", "printed": before, "value": wish, "source_box": None, "box": box}]
    page.ocr_patch_review_items = [] if drawn else [{**SPOT, "kind": "correction", "source_value": wish, "printed_value": ""}]
    only, = resolve_corrections(page, page_version(page), [{"find": find, "value": value}], lambda: [(stands, box)])
    assert (only["printed"], only["value"]) == result
    if stands == find == before:  # without text recognition the doubt says that the last wish was not drawn
        page.corrections[0]["box"] = None
        only, = resolve_corrections(page, page_version(page), [{"find": find, "value": value}])
        assert (only["printed"], only["value"]) == result


def test_lists_and_check_follow_only_where_the_place_is_certain():
    def fix(source, printed, value):
        return {"source": source, "printed": printed, "value": value, "source_box": None, "box": None}

    pairs = [("Depth 2 cm", "深 2 cm"), ("Depth 12 cm", "深 12 cm"), ("Valve", "阀"), ("Valve A", "阀 A")]
    assert corrected_pairs(pairs, [fix("", "2 cm", "20 cm")])[:2] == [("Depth 2 cm", "深 20 cm"), ("Depth 12 cm", "深 12 cm")]
    assert corrected_pairs(pairs, [fix("", "阀", "闸阀")]) == pairs
    context = PageTextCheckContext(source_texts=["Depth 2 cm", "Depth 12 cm"], pre_read_issues=["2 cm 看不清", "12 cm 看不清"])
    seen = corrected_context(context, [fix("2 cm", "", "20 cm")], pairs)
    assert seen.source_texts == ["Depth 2 cm", "Depth 12 cm", "20 cm"]
    assert seen.pre_read_issues == ["12 cm 看不清"] and "20 cm" in seen.approved_targets


@pytest.mark.parametrize("line, printed, value, found", [
    ("厚度 20cm", "2 cm", "20 cm", True), ("厚度 12 cm", "20 cm", "2 cm", False), ("长 2.55 m", "", "2.5", False),
    ("20 cm thick", "", "20 cm", True), ("末见地下水。", "地下水丰富。", "未见地下水。", True),
    ("本次试验已见地下水。", "已见地下水", "未见地下水", False), ("地面有积水", "", "未见地下水。", False), ("阀门", "阀门", "闸阀门", False),
    ("设备不可用。", "不可用", "可用", False), ("设备可用。", "不可用", "可用", True), ("标高 −5", "-5", "5", False),
    ("压力 5 mPa", "5 mPa", "5 MPa", False), ("压力 5 MPa", "5 mPa", "5 MPa", True),
])
def test_what_counts_as_found_on_the_new_picture(line, printed, value, found):
    item = {"source": "", "printed": printed, "value": value, "source_box": None, "box": None}
    assert missing_corrections([item], [{"source_text": line}]) == ([] if found else [item])
