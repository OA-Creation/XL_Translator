"""图纸页关键信息核对只标记，不能改变模型请求、译文或既有复核。"""
from unittest.mock import Mock

import pytest

from core.formats.pdf.pdf_vector.classify import classify_and_translate
from core.formats.pdf.review_edit.pdf_ledger import _build_manifest_rows
from core.formats.pdf.review_edit.pdf_rewrite import (
    _apply_edits_to_manifest_rows, _drop_confirmed_key_info,
)
from core.internal_switches import PAGE_KEY_INFO, env_name
from core.tm_terms import TermEntry
from tests.test_key_info_check import _session
from tests.test_page_core_pdf import FakeModel, _row

ID = "passeport n° ED2914389"
DATE = "Date de naissance 07/09/1992"
NAME = "Monsieur YU YUNCHONG reconnaît avoir reçu les clés."
GOOD = "Sortie de secours"
ANSWERS = {ID: "护照编号 EB2914389", DATE: "1992年7月9日出生", NAME: "于云冲（YU YUNCHONG）先生确认已收到钥匙。", GOOD: "安全出口"}


def run(rows, **kwargs):
    model = FakeModel(ANSWERS)
    classify_and_translate(rows, translate=model, source_lang="fr", target_lang="zh", **kwargs)
    return model.calls


def test_review_does_not_rewrite_or_reask(monkeypatch):
    before = [_row(i, text) for i, text in enumerate(ANSWERS, 1)]
    after = [dict(r) for r in before]
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "0")
    calls = run(before)
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    assert run(after) == calls
    assert [r["source_text"] for r in after if "key_info_review" in r] == [ID, DATE, NAME]
    assert [{k: v for k, v in r.items() if k != "key_info_review"} for r in after] == before
    assert all(r["decision"] == "write" for r in after)


@pytest.mark.parametrize("extra", [{"origin": "ocr", "ocr_score": 0.7}, {"origin": "model_read", "model_read_unsure": True}])
def test_uncertain_reading_is_not_flagged(monkeypatch, extra):
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    rows = [_row(1, ID), _row(2, ID, **extra)]
    writer = Mock()
    run(rows, resume_writer=writer)
    assert rows[0]["key_info_review"]
    assert "key_info_review" not in rows[1]
    writer.finals.assert_not_called()


def test_fixed_name_exempt_and_bad_id_not_learned_or_finalized(monkeypatch):
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    memory, writer = Mock(target_lang="zh"), Mock()
    fixed = TermEntry(id=1, source="YU YUNCHONG", target="于云冲（YU YUNCHONG）", lang_pair="fr-zh", usage="always", origin="auto")
    session = _session(entries=[fixed])
    memory.open.return_value = session
    rows = [_row(i, text) for i, text in enumerate([ID, NAME, GOOD], 1)]
    run(rows, memory=memory, resume_writer=writer)
    assert rows[0]["key_info_review"]
    assert "key_info_review" not in rows[1]
    assert set(memory.close.call_args.args[1]) == {NAME, GOOD}
    assert set(writer.finals.call_args.args[1]) == {NAME, GOOD}


def test_distinct_high_confidence_ocr_ids_sharing_one_request_flag_only_bad_box(monkeypatch):
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    good = "passeport n° ED2914389"
    bad = "passeport n° EB2914389"
    rows = [_row(1, good, origin="ocr", ocr_score=.98), _row(2, bad, origin="ocr", ocr_score=.96)]
    answers = {good: "护照编号 ED2914389", bad: "护照编号 ED2914389"}
    writer = Mock()
    model = FakeModel(answers)
    from core.formats.pdf.pdf_vector.classify import classify_and_translate

    classify_and_translate(rows, translate=model, source_lang="fr", target_lang="zh", resume_writer=writer, memory_file="page.pdf")
    assert [row["source_text"] for row in rows if row.get("key_info_review")] == [bad]
    # Both boxes share the same model_input, so no unsafe group final is persisted.
    writer.finals.assert_not_called()


def test_ocr_dedup_prefers_trusted_read_over_uncertain_near_duplicate(monkeypatch):
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    good = "passeport n° ED2914389"
    uncertain = "passeport n° EE2914389"
    rows = [_row(1, good, origin="ocr", ocr_score=.98),
            _row(2, uncertain, origin="ocr", ocr_score=.89),
            _row(3, uncertain, origin="ocr", ocr_score=.89)]
    run(rows)
    assert rows[0].get("key_info_review") is None
    assert rows[0]["ocr_text_original"] == good


def test_editor_tracks_written_box_until_user_edits(monkeypatch):
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    box = [10, 20, 80, 40]
    rows = [_row(1, ID, display_box=box)]
    run(rows)
    def ledger(written):
        return _build_manifest_rows({"rows": rows}, {"written": written}, page_number=1, route="inplace", location="1", position={"page": 1})[0]
    row = ledger([{"id": 1}])
    assert row["review"] and not row["kept"] and row["issue"]["kind"] == "key_info"
    assert row["issue"]["position"]["box_px"] == box
    assert ledger([])["issue"]["kind"] == "skipped"
    _apply_edits_to_manifest_rows(rows, page_number=1, effective_edits={"p1:1": "护照编号 ED2914389"})
    assert not ledger([{"id": 1}])["review"]


def test_report_and_image_list_keep_the_translation_and_box(monkeypatch, tmp_path):
    from core.formats.pdf import pdf_page_text_list as text_list
    from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord, SOURCE_TYPE_PDF
    from core.formats.pdf.pdf_task_report import _summary_issues, record_review_reasons
    from core.formats.pdf.pdf_vector import InplaceHooks
    from tests.test_pdf_page_text_list import _pdf_with_text, _runner

    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    source = tmp_path / "scan-list.pdf"
    source.write_bytes(_pdf_with_text([ID]))
    page = PdfPageRecord(page_number=1, source_image_path="", status="success")
    box = [20, 10, 200, 40]
    rows = [_row(1, ID, display_box=box)]
    model = FakeModel(ANSWERS)
    runner = _runner(tmp_path, source, hooks=InplaceHooks(translate=model))
    monkeypatch.setattr(text_list, "read_rows", lambda *a, **kw: (rows, "fr"))
    pairs = runner._build_page_text_pairs(page, source, SOURCE_TYPE_PDF, tmp_path / "work")
    assert pairs == [(ID, ANSWERS[ID])]
    assert len(model.calls) == 1
    record = PdfFileRecord(source.name, str(source), source.name, pages=[page])
    assert any("关键信息" in reason for reason in record_review_reasons(record))
    issue, = [i for i in _summary_issues([record]) if i.get("kind") == "key_info"]
    assert issue["box_px"] == box and "EB2914389" in issue["detail"]
    assert not page.inplace_review and not page.inplace_term_review


def test_pdfium_fallback_extracts_review_box(tmp_path):
    from core.formats.pdf.pdf_page_text_list import text_layer_rows
    from tests.test_pdf_page_text_list import _pdf_with_text

    source = tmp_path / "native.pdf"
    source.write_bytes(_pdf_with_text([ID]))
    rows = text_layer_rows(source, 0)
    assert rows[0]["source_text"] == ID
    assert len(rows[0]["display_box"]) == 4
    assert rows[0]["display_box"][2] > rows[0]["display_box"][0]


def test_image_list_truncation_removes_unsubmitted_key_information(monkeypatch):
    import core.formats.pdf.pdf_page_text_list as text_list

    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    monkeypatch.setattr(text_list, "MAX_LIST_CHARS", 30)
    bad = _row(2, ID, display_box=[1, 2, 3, 4])
    good = _row(1, GOOD, display_box=[5, 6, 7, 8])
    rows = [good, bad]
    pairs = text_list.translate_rows(
        rows, translate=FakeModel(ANSWERS), profile=None, source_lang="fr", target_lang="zh"
    )
    assert pairs == [(GOOD, ANSWERS[GOOD])]
    assert not bad.get("key_info_review")
    assert not any(item["text"] == ID for item in rows if item.get("key_info_review"))


def test_detached_rewrite_restores_every_remaining_key_issue_after_confirmation():
    from core.formats.pdf.review_edit.pdf_rewrite import _build_detached_result_patch

    second = {"kind": "key_info", "reason": "关键信息需核对", "detail": "日期不符", "text": DATE,
              "row_id": "R2", "box_px": [5, 6, 7, 8]}
    stats = {"route": "inplace", "inplace_review_items": [second], "inplace_untranslated": 0,
             "inplace_overflow": 0}
    existing = {"issues": [{"file": "plan.pdf", "location_label": "第 1 页", "status": "原位替换",
                             "kind": "key_info", "row_id": "R1", "page": 1, "file_key": "f"}]}
    patch = _build_detached_result_patch(
        existing, {"files": [{"key": "f", "name": "plan.pdf", "path": "plan.pdf"}]},
        page_stats_by_file={"f": {1: stats}},
    )
    assert len(patch["issues"]) == 1
    issue, = patch["issues"]
    assert (issue["row_id"], issue["excerpt"], issue["detail"], issue["box_px"]) == (
        "R2", DATE, "日期不符", [5, 6, 7, 8]
    )
    assert issue["status"] == "原位替换"
    result = {"issues": [issue, {**issue, "row_id": "R3", "page": 2, "detail": "another page"}]}
    filtered = _drop_confirmed_key_info(result, {("f", 1, "R2")})
    assert [(item["page"], item["row_id"]) for item in filtered["issues"]] == [(2, "R3")]


def test_failed_page_does_not_surface_key_info_review_in_snapshot_or_report():
    from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
    from core.formats.pdf.pdf_task_report import _summary_issues, record_review_reasons

    pages = [
        PdfPageRecord(page_number=1, source_image_path="source.png", status="placeholder_pending", placeholder=True),
        PdfPageRecord(page_number=2, source_image_path="source.png", status="pending"),
        PdfPageRecord(page_number=3, source_image_path="source.png", status="success", kept_reason="按设置保留原样"),
        PdfPageRecord(page_number=4, source_image_path="source.png", status="success", inplace_status="kept_original"),
    ]
    for page in pages:
        page.inplace_review_items = [{"kind": "key_info", "text": ID, "reason": "关键信息需核对"}]
    record = PdfFileRecord("plan.pdf", "plan.pdf", "plan.pdf", pages=pages, page_count=len(pages))
    assert not any(item.get("kind") == "key_info" for item in _summary_issues([record]))
    assert "关键信息需核对" not in " ".join(record_review_reasons(record))
    from core.formats.pdf.pdf_image_translation import pdf_page_snapshot_entry
    assert all(not pdf_page_snapshot_entry(page.page_number, page)["inplace_review_items"] for page in pages)


def test_compound_review_keeps_key_info_kind_and_box_after_other_issue_stays_pending():
    from core.formats.pdf.review_edit.pdf_rewrite import _compute_confirmed_only_page_stats

    issue = {"kind": "term", "kinds": ["term", "key_info"], "row_id": "R8",
             "problem": "术语与关键信息均需复核", "key_info_detail": "证号不符",
             "position": {"box_px": [11, 12, 41, 22]}, "detail": "术语不符"}
    stats = _compute_confirmed_only_page_stats(
        {"rows": [{"key": "p1:R8", "page": 1, "route": "inplace", "review": True,
                   "source": ID, "reason": "术语与关键信息均需复核", "issue": issue}]},
        1, {},
    )
    key_item, = [item for item in stats["inplace_review_items"] if item["kind"] == "key_info"]
    assert (key_item["row_id"], key_item["box_px"], key_item["detail"]) == (
        "R8", [11, 12, 41, 22], "证号不符"
    )


def test_confirmed_key_info_is_removed_by_page_and_row_not_matching_excerpt():
    from core.formats.pdf.review_edit.pdf_rewrite import _drop_confirmed_key_info

    first = {"file": "plan.pdf", "file_key": "f", "page": 1, "row_id": "R1",
             "kind": "key_info", "excerpt": ID}
    second = {**first, "page": 2, "row_id": "R2"}
    ordinary = {"file": "plan.pdf", "file_key": "f", "page": 1, "kind": "term", "excerpt": ID}
    result = {
        "issues": [first, second, ordinary],
        "review": {"items": [
            {**first, "severity": "needs_review"},
            {**second, "severity": "needs_review"},
            {**ordinary, "severity": "needs_review"},
        ], "total_count": 3, "counts": {"needs_review": 3}},
        "kpi": {"review_text_count": 3},
    }
    updated = _drop_confirmed_key_info(result, {("f", 1, "R1")}, {ID})
    assert updated["issues"] == [second]
    assert updated["review"]["items"] == [{**second, "severity": "needs_review"}]
    assert updated["review"]["counts"] == {"needs_review": 1}
    assert updated["kpi"]["review_text_count"] == 1
