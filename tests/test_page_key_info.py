"""图纸页关键信息核对只标记，不能改变模型请求、译文或既有复核。"""
from unittest.mock import Mock

import pytest

from core.formats.pdf.pdf_vector.classify import classify_and_translate
from core.formats.pdf.review_edit.pdf_ledger import _build_manifest_rows
from core.formats.pdf.review_edit.pdf_rewrite import _apply_edits_to_manifest_rows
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
    page = PdfPageRecord(page_number=1, source_image_path="")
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
