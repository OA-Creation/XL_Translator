"""图纸页关键信息核对只标记，不能改变模型请求、译文或既有复核。"""
from unittest.mock import Mock

import pytest

from core.formats.pdf.pdf_vector.classify import classify_and_translate
from core.formats.pdf.review_edit.pdf_ledger import _build_manifest_rows
from core.formats.pdf.review_edit.pdf_rewrite import (
    _apply_edits_to_manifest_rows, _drop_confirmed_key_info,
)
from core.internal_switches import PAGE_KEY_INFO, PAGE_TARGET_LANGUAGE_CHECK, PDF_SHORT_LABELS, env_name
from core.tm_terms import TermEntry
from tests.test_key_info_check import _session
from tests.test_page_core_pdf import FakeModel, _row

ID = "passeport n° XY4070256"
DATE = "Date de naissance 04/08/1987"
NAME = "Monsieur XU WENSHENG reconnaît avoir reçu les clés."
GOOD = "Sortie de secours"
ANSWERS = {ID: "护照编号 XB4070256", DATE: "1987年4月8日出生", NAME: "徐文胜（XU WENSHENG）先生确认已收到钥匙。", GOOD: "安全出口"}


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
    fixed = TermEntry(id=1, source="XU WENSHENG", target="徐文胜（XU WENSHENG）", lang_pair="fr-zh", usage="always", origin="auto")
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
    good = "passeport n° XY4070256"
    bad = "passeport n° XB4070256"
    rows = [_row(1, good, origin="ocr", ocr_score=.98), _row(2, bad, origin="ocr", ocr_score=.96)]
    answers = {good: "护照编号 XY4070256", bad: "护照编号 XY4070256"}
    writer = Mock()
    model = FakeModel(answers)
    from core.formats.pdf.pdf_vector.classify import classify_and_translate

    classify_and_translate(rows, translate=model, source_lang="fr", target_lang="zh", resume_writer=writer, memory_file="page.pdf")
    assert [row["source_text"] for row in rows if row.get("key_info_review")] == [bad]
    # Both boxes share the same model_input, so no unsafe group final is persisted.
    writer.finals.assert_not_called()


def test_ocr_dedup_prefers_trusted_read_over_uncertain_near_duplicate(monkeypatch):
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    good = "passeport n° XB4070256"
    uncertain = ID
    rows = [_row(1, good, origin="ocr", ocr_score=.98),
            _row(2, uncertain, origin="ocr", ocr_score=.89),
            _row(3, uncertain, origin="ocr", ocr_score=.89)]
    writer = Mock()
    # The canonical merge request is answered with the changed ID, as a real model can do.
    model = FakeModel({uncertain: "护照编号 XY4070256"})
    classify_and_translate(rows, translate=model, source_lang="fr", target_lang="zh", resume_writer=writer,
                           memory_file="ocr-dedup.pdf")
    assert any(uncertain in call[0] for call in model.calls)
    assert rows[0]["decision"] == "write" and rows[0]["translation"] == "护照编号 XY4070256"
    assert rows[0].get("key_info_review")
    writer.finals.assert_not_called()
    assert rows[0]["ocr_text_original"] == good


def test_completed_inplace_oversize_marker_keeps_review_in_snapshot_report_and_ui(monkeypatch):
    from core.formats.pdf.pdf_image_translation import pdf_page_snapshot_entry
    from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
    from core.formats.pdf.pdf_task_report import _summary_issues

    page = PdfPageRecord(page_number=1, source_image_path="source.pdf", status="skipped_oversize",
                         skipped_oversize=True, inplace_status="done", inplace_requested=True)
    page.inplace_review_items = [{"kind": "key_info", "text": ID, "reason": "关键信息需核对",
                                  "detail": "证号不一致", "row_id": "R1", "box_px": [1, 2, 3, 4]}]
    record = PdfFileRecord("plan.pdf", "plan.pdf", "out.pdf", pages=[page], page_count=1)
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    assert pdf_page_snapshot_entry(1, page)["inplace_review_items"]
    issue, = [item for item in _summary_issues([record]) if item.get("kind") == "key_info"]
    assert issue["page"] == 1 and issue["row_id"] == "R1" and issue["box_px"] == [1, 2, 3, 4]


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
    _apply_edits_to_manifest_rows(rows, page_number=1, effective_edits={"p1:1": "护照编号 XY4070256"})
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
    assert issue["box_px"] == box and "XB4070256" in issue["detail"]
    assert not page.inplace_review and not page.inplace_term_review


def test_pdfium_fallback_extracts_review_box(tmp_path, monkeypatch):
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    from core.formats.pdf.pdf_page_text_list import text_layer_rows
    from tests.test_pdf_page_text_list import _pdf_with_text

    source = tmp_path / "native.pdf"
    source.write_bytes(_pdf_with_text([ID]))
    rows = text_layer_rows(source, 0)
    assert rows[0]["source_text"] == ID
    assert len(rows[0]["display_box"]) == 4
    assert rows[0]["display_box"][2] > rows[0]["display_box"][0]


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_pdfium_multiline_boxes_follow_rendered_glyphs(tmp_path, monkeypatch, rotation):
    import pymupdf
    from core.formats.pdf.pdf_page_text_list import text_layer_rows
    from tests.test_pdf_page_text_list import _pdf_with_text

    source = tmp_path / "rotated.pdf"
    with pymupdf.open(stream=_pdf_with_text([GOOD] * 5 + [ID]), filetype="pdf") as doc:
        page = doc[0]
        page.set_rotation(rotation)
        doc.save(source)
        expected = (page.search_for("passeport")[0] | page.search_for("XY4070256")[0]) * page.rotation_matrix
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    row, = [r for r in text_layer_rows(source, 0) if r["source_text"] == ID]
    assert row["display_box"] == pytest.approx([v * 200 / 72 for v in expected], abs=13)
    # 错语检查和短格子也要行的位置，都关才不取。
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "0")
    monkeypatch.setenv(env_name(PAGE_TARGET_LANGUAGE_CHECK), "0")
    monkeypatch.setenv(env_name(PDF_SHORT_LABELS), "0")
    assert all("display_box" not in r for r in text_layer_rows(source, 0))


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
        page.inplace_requested = True
        page.inplace_review_items = [{"kind": "key_info", "text": ID, "reason": "关键信息需核对", "detail": "证号错误"}]
    record = PdfFileRecord("plan.pdf", "plan.pdf", "plan.pdf", pages=pages, page_count=len(pages))
    assert not any(item.get("kind") == "key_info" for item in _summary_issues([record]))
    assert "关键信息需核对" not in " ".join(record_review_reasons(record))
    from core.formats.pdf.pdf_image_translation import pdf_page_snapshot_entry
    from core.formats.pdf.pdf_task_report import _inplace_report_lines
    assert ID not in "".join(_inplace_report_lines(record))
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


def test_same_named_files_keep_independent_unresolved_pages_after_confirmation():
    from core.formats.pdf.review_edit.pdf_rewrite import _build_detached_result_patch

    from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
    from core.formats.pdf.pdf_task_report import _summary_issues, _file_record_to_result
    from core.review_edit.ledger import file_key

    records, files = [], []
    for path in ["/A/plan.pdf", "/B/plan.pdf"]:
        pages = [PdfPageRecord(page_number=i, source_image_path=path, status="skipped_oversize",
                               inplace_status="done", inplace_requested=True) for i in (1, 2)]
        for page in pages:
            page.inplace_review_items = [{"kind": "key_info", "reason": "关键信息需核对", "detail": "证号",
                                          "text": ID, "row_id": "R1", "box_px": [1, 2, 3, 4]}]
        records.append(PdfFileRecord("plan.pdf", path, path, pages=pages, page_count=2, status="needs_review"))
        files.append({"key": file_key(path), "name": "plan.pdf", "path": path})
    result = {"issues": _summary_issues(records), "file_results": [_file_record_to_result(r) for r in records]}
    a, b = (f["key"] for f in files)
    patch = _build_detached_result_patch(result, {"files": files}, page_stats_by_file={a: {1: {}}})
    assert [(i["file_key"], i["page"]) for i in patch["issues"]] == [(a, 2), (b, 1), (b, 2)]
    patch = _build_detached_result_patch(patch, {"files": files}, page_stats_by_file={a: {2: {}}})
    assert [(i["file_key"], i["page"]) for i in patch["issues"]] == [(b, 1), (b, 2)]
    assert [entry["status"] for entry in patch["file_results"]] == ["completed", "needs_review"]


def test_screenshot_key_issue_has_stable_identity_for_confirmation():
    from core.review_edit.ledger import file_key
    from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord, SOURCE_TYPE_IMAGE
    from core.formats.pdf.pdf_task_report import _summary_issues
    from core.formats.pdf.review_edit.pdf_rewrite import _drop_confirmed_key_info

    page = PdfPageRecord(page_number=1, source_image_path="/tmp/badge.png", status="success")
    page.inplace_review_items = [{"kind": "key_info", "text": ID, "reason": "关键信息需核对",
                                  "detail": "证号不一致", "row_id": "R1", "box_px": [4, 5, 20, 30]}]
    record = PdfFileRecord("badge.png", "/tmp/badge.png", "out.png", pages=[page], page_count=1,
                           source_type=SOURCE_TYPE_IMAGE)
    issue, = [item for item in _summary_issues([record]) if item.get("kind") == "key_info"]
    assert (issue["file_key"], issue["page"], issue["row_id"], issue["location_label"]) == (
        file_key("/tmp/badge.png"), 1, "R1", "图片文件"
    )
    assert _drop_confirmed_key_info({"issues": [issue]}, {(issue["file_key"], 1, "R1")})["issues"] == []

    from core.formats.pdf.review_edit.pdf_rewrite import _build_detached_result_patch
    from core.formats.pdf.pdf_task_report import _file_record_to_result

    record.status = "needs_review"
    patch = _build_detached_result_patch(
        {"issues": [issue], "file_results": [_file_record_to_result(record)]},
        {"files": [{"key": issue["file_key"], "name": record.name, "path": record.source_path}]},
        page_stats_by_file={issue["file_key"]: {1: {"is_screenshot": True}}},
    )
    assert patch["issues"] == []
    assert patch["file_results"][0]["status"] == "completed"


def test_regeneration_uses_cached_box_and_no_generic_warning(tmp_path, monkeypatch):
    from unittest.mock import patch
    from core.formats.pdf.pdf_vector import InplaceHooks
    from tests.test_pdf_page_text_list import _pdf_with_text, _runner, _RecordingImageClient
    from tests.test_review_edit_pdf_rewrite import _clean_page_png_bytes

    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    source = tmp_path / "drawing.pdf"
    source.write_bytes(_pdf_with_text([ID]))
    model = FakeModel(ANSWERS)
    client = _RecordingImageClient(_clean_page_png_bytes(1224, 1584))
    runner = _runner(tmp_path, source, hooks=InplaceHooks(translate=model), image_client=client)
    runner._page_text_component_ok = False
    with patch("core.model_roles.get_key", return_value="secret"):
        runner._run()
        from tests.test_pdf_resume import _drain, DoneMsg
        before = vars(_drain(runner, DoneMsg)[-1])
        runner._execute_page_rerun(runner._prepared_files[0], 1, None, None)
    after = runner.result_patch()
    assert len(model.calls) == 1 and len(client.kwargs) == 2
    assert client.kwargs[0]["page_translations"] == client.kwargs[1]["page_translations"]
    for result in [before, after]:
        assert result["file_results"][0]["status"] == "needs_review"
        issue, = result["issues"]
        assert issue["kind"] == "key_info" and issue["box_px"]
    assert before["issues"][0]["box_px"] == after["issues"][0]["box_px"]


def test_compound_warning_survives_other_edit_then_confirmation(monkeypatch):
    from core.formats.pdf.review_edit.pdf_rewrite import _collect_vector_page_feedback, _compute_confirmed_only_page_stats
    from core.review_edit.store import CONFIRMED

    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    box = [1, 2, 30, 40]
    trusted = "passeport n° XB4070256"
    rows = [_row(1, trusted, origin="ocr", ocr_score=.98, display_box=box),
            _row(2, ID, origin="ocr", ocr_score=.89), _row(3, ID, origin="ocr", ocr_score=.89)]
    classify_and_translate(rows, translate=FakeModel({ID: "护照编号 XY4070256"}), source_lang="fr", target_lang="zh")
    rows[0]["term_review"] = "未用指定译法"
    rep = {"written": [{"id": 1, "fit": "overflow"}, {"id": 2}, {"id": 3}]}
    ledger = _build_manifest_rows({"rows": rows}, rep, page_number=1, route="inplace", location="1", position={"page": 1})
    _, _, _, updates, _ = _collect_vector_page_feedback(
        rows=rows, rep=rep, harmful=set(), page_number=1, route="inplace", location="1",
        rows_by_key={r["key"]: r for r in ledger}, pending_edits={"p1:2": "已改"}, manual_write_ids={"2"}, dismissed_ids=set(),
    )
    ledger[0].update(updates["p1:1"])
    stats = _compute_confirmed_only_page_stats({"rows": ledger}, 1, {"p1:2": "已改", "p1:3": CONFIRMED})
    items = {item["kind"]: item for item in stats["inplace_review_items"]}
    assert set(items) == {"term", "key_info", "overflow"}
    assert items["key_info"]["text"] == trusted
    assert items["term"]["detail"] == "未用指定译法"
    assert len({i["reason"] for i in items.values()}) == 3
    assert all(i["box_px"] == box for i in items.values())
    assert stats["inplace_term_review"] == stats["inplace_overflow"] == 1
