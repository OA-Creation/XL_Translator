"""PDF 表单里填的内容：原位替换写不回去，所以不送翻，并在页面说明、文件状态和复核表里写明。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

fitz = pytest.importorskip("fitz")

from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord  # noqa: E402
from core.formats.pdf.pdf_task_report import _summary_issues, record_info_lines, record_review_reasons  # noqa: E402
from core.formats.pdf.pdf_vector import find_cjk_font, translate_page_inplace  # noqa: E402
from core.formats.pdf.review_edit import pdf_ledger, pdf_rewrite  # noqa: E402
from core.review_edit import store  # noqa: E402

needs_font = pytest.mark.skipif(not find_cjk_font(), reason="no CJK font on this machine")
ZH = {"Nom du client": "客户姓名", "Surface de la toiture": "屋面面积", "Note du bureau": "事务所备注"}


def _source(path: Path, *, fields: bool = True, rotation: int = 0) -> Path:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((60, 100), "Nom du client", fontsize=11)
    page.insert_text((60, 160), "Surface de la toiture", fontsize=11)
    page.add_freetext_annot(fitz.Rect(60, 300, 300, 330), "Note du bureau", fontsize=11)
    if fields:
        for name, top, value in (("client", 88, "Entreprise de charpente"), ("surface", 148, "125,5")):
            widget = fitz.Widget()
            widget.field_name, widget.field_type = name, fitz.PDF_WIDGET_TYPE_TEXT
            # 紧挨着标签、同一条基线：不能和标签并成一行
            widget.rect, widget.text_fontsize = fitz.Rect(132 if name == "client" else 170, top, 400, top + 17), 11
            widget.field_value = value
            page.add_widget(widget)
    page.set_rotation(rotation)
    doc.save(path)
    return path


def _translate(source: Path, work: Path, **options):
    sent: list[str] = []

    def translate(texts, prompt, **_extra):
        sent.extend([*texts, prompt])
        return {text: ZH[text] for text in texts}

    return translate_page_inplace(source, 0, work, translate=translate, source_lang="fr", target_lang="zh",
                                  **{"native_only": True, **options}), sent


def _rows(work: Path) -> dict[str, dict]:
    return {row["source_text"]: row for row in json.loads((work / "manifest.json").read_text(encoding="utf-8"))["rows"]}


@needs_font
@pytest.mark.parametrize("rotation", [0, 90])
def test_filled_text_is_not_sent_and_is_listed(tmp_path, rotation):
    result, sent = _translate(_source(tmp_path / "form.pdf", rotation=rotation), tmp_path / "work")
    assert result.ok, result
    assert "Nom du client" in sent and "Surface de la toiture" in sent
    assert "Entreprise" not in " ".join(sent)
    listed = [item for item in result.review_items if item.get("kind") == "form_field"]
    # 只有数字的框本来就不用翻译，不提
    assert [(item["text"], item["reason"]) for item in listed] == [("Entreprise de charpente", "表单里填的内容没有翻译")]
    with fitz.open(result.output_pdf) as doc:
        assert [widget.field_value for widget in doc[0].widgets()] == ["Entreprise de charpente", "125,5"]
        text = doc[0].get_text()
    assert "客户姓名" in text and "Nom du client" not in text


@needs_font
def test_the_page_itself_is_read_as_if_it_had_no_form(tmp_path):
    _translate(_source(tmp_path / "form.pdf"), tmp_path / "form")
    _translate(_source(tmp_path / "plain.pdf", fields=False), tmp_path / "plain")
    form, plain = _rows(tmp_path / "form"), _rows(tmp_path / "plain")
    assert set(form) - set(plain) == {"Entreprise de charpente", "125,5"}
    for text, row in plain.items():
        got = form[text]
        assert (got["display_box"], got["decision"], got["translation"]) == (
            row["display_box"], row["decision"], row["translation"])


def test_filled_text_is_not_sent_as_context_either(tmp_path):
    """短标签会带上旁边的字当上下文；场景说明、模型复查也看整页的字：都不能带出表单里填的内容。"""
    doc = fitz.open()
    page = doc.new_page()
    for top, label, value in ((100, "Client 7", "Dupont"), (118, "Adresse 8", "Rue des Lilas")):
        page.insert_text((60, top), label, fontsize=11)
        page.insert_text((60, top + 200), label.split()[0], fontsize=11)
        page.insert_text((130, top + 200), "Voisin visible", fontsize=11)
        widget = fitz.Widget()
        widget.field_name, widget.field_type, widget.field_value = label, fitz.PDF_WIDGET_TYPE_TEXT, value
        widget.rect, widget.text_fontsize = fitz.Rect(115, top - 12, 300, top + 5), 11
        page.add_widget(widget)
    doc.save(tmp_path / "form.pdf")
    sent, scene = [], []

    def translate(texts, prompt, **_extra):
        sent.extend([*texts, prompt])
        return {text: "译文" for text in texts}  # 丢了数字：过不了检查，会去问模型复查

    def profile(texts):
        scene.extend(texts)
        return "表单"

    translate_page_inplace(tmp_path / "form.pdf", 0, tmp_path / "work", translate=translate, profile=profile,
                           source_lang="fr", target_lang="zh", native_only=True)
    everything = " ".join([*sent, *scene])
    assert "Client 7" in scene and "Voisin visible" in " ".join(prompt for prompt in sent if "\n" in prompt)
    assert "Dupont" not in everything and "Lilas" not in everything


def test_filled_text_is_not_read_again_from_the_picture(tmp_path):
    """识别画成线条的字时，看到的页面上没有表单框。"""
    seen = []

    def reader(gray, _progress=None, **_packs):
        box = [round(v * 300 / 72) for v in (140, 90, 390, 103)]
        seen.append(min(gray.crop(box).tobytes()))
        return []

    _translate(_source(tmp_path / "form.pdf"), tmp_path / "work", native_only=False, ocr_reader=reader)
    assert seen == [255]


@needs_font
def test_status_message_and_review_list_say_so(tmp_path):
    source = _source(tmp_path / "form.pdf")
    result, _sent = _translate(source, tmp_path / "work")
    record = PdfFileRecord(source_path=str(source), name="form", relative_path="form.pdf", page_count=1)
    record.pages = [PdfPageRecord(page_number=1, source_image_path="", inplace_requested=True, inplace_status="done",
                                  inplace_review_items=result.review_items)]
    line = "第 1 页 1 处表单里填的内容没有翻译"
    assert record_review_reasons(record) == [] and record_info_lines(record) == [line]  # 只是说明，不算需复核
    assert [(item["severity"], item["problem"]) for item in _summary_issues([record])] == [("info", "1 处表单里填的内容没有翻译")]

    work = tmp_path / "work"
    manifest, report = (json.loads((work / name).read_text(encoding="utf-8")) for name in ("manifest.json", "writeback.json"))
    rows = pdf_ledger._build_manifest_rows(manifest, report, page_number=1, route="inplace", location="第 1 页", position={})
    (row,) = [row for row in rows if row["source"] == "Entreprise de charpente"]
    assert row["review"] and row["kept"] and not row["writable"]
    assert row["issue"]["kind"] == "form_field"

    # 「更新译文」以后、只标「没问题」以后，页面说明都还在
    note = "0 处认不准保留原文；1 处表单里填的内容没有翻译"
    *_rest, stats = pdf_rewrite._collect_vector_page_feedback(
        rows=manifest["rows"], rep=report, harmful=set(), page_number=1, route="inplace", location="第 1 页",
        rows_by_key={r["key"]: r for r in rows}, pending_edits={}, manual_write_ids=set(), dismissed_ids=set())
    assert note in stats["inplace_message"]
    assert [item["kind"] for item in stats["inplace_review_items"]] == ["form_field"]
    assert note in pdf_rewrite._compute_confirmed_only_page_stats({"rows": rows}, 1, {})["inplace_message"]
    assert "表单" not in pdf_rewrite._compute_confirmed_only_page_stats(
        {"rows": rows}, 1, {row["key"]: store.CONFIRMED})["inplace_message"]


def test_a_page_redrawn_as_a_picture_still_lists_filled_text(tmp_path, monkeypatch):
    """整页图像翻译把整页重画：表单里的字照常送翻、进「原文 => 译文」清单，也不和原位替换共用读字结果。"""
    from core.formats.pdf import pdf_page_text_list
    from core.formats.pdf.pdf_vector import extract

    marks = []
    real = extract.run
    monkeypatch.setattr(extract, "run", lambda *args, **kwargs: marks.append(kwargs.get("form_fields_apart", False)) or real(*args, **kwargs))
    source = _source(tmp_path / "form.pdf")
    _translate(source, tmp_path / "inplace")
    page_pdf = pdf_page_text_list.make_page_pdf(tmp_path / "page.pdf", source_pdf=source, page_index=0)
    rows, _lang = pdf_page_text_list.read_rows(page_pdf, tmp_path / "read", source_pdf=source, page_index=0)
    assert marks == [True, False]
    assert not any(row.get("form_field") for row in rows)
    pairs = pdf_page_text_list.translate_rows(
        rows, translate=lambda texts, _prompt, **_extra: {t: {**ZH, "Entreprise de charpente": "木构公司"}[t] for t in texts},
        profile=None, source_lang="fr", target_lang="zh")
    assert ("Entreprise de charpente", "木构公司") in pairs


@pytest.mark.parametrize("unit", [None, "2"])
def test_the_model_reading_a_scan_does_not_see_filled_text(tmp_path, unit):
    path = _source(tmp_path / "form.pdf")
    if unit:
        with fitz.open(path) as doc:
            doc.xref_set_key(doc.page_xref(0), "UserUnit", unit)
            doc.saveIncr()
    seen = []

    def reader(_gray, _progress=None, **_packs):
        return [{"origin": "ocr", "source_text": "Nom du client", "display_box": [250, 370, 520, 420],
                 "display_rotation": 0, "words": None, "ocr_score": 0.99, "source_passes": ["ppocr"]}]

    def reread(_rows, page_pdf, _work):
        with fitz.open(page_pdf) as doc:
            pix = doc[0].get_pixmap(clip=fitz.Rect(140, 90, 390, 103) * (float(unit or 1)), colorspace=fitz.csGRAY)
            seen.append((min(pix.samples), "Entreprise" in doc[0].get_text(), doc[0].rect.width))

    _translate(path, tmp_path / "work", native_only=False, scan_page=True, ocr_reader=reader, reread=reread)
    assert seen == [(255, False, 595 * float(unit or 1))]


@needs_font
def test_asking_for_one_retranslation_does_not_send_filled_text(tmp_path, monkeypatch):
    from api.review_edit_service import ReviewEditService
    from core.review_edit import store

    _translate(_source(tmp_path / "form.pdf"), tmp_path / "work")
    manifest, report = (json.loads((tmp_path / "work" / name).read_text(encoding="utf-8"))
                        for name in ("manifest.json", "writeback.json"))
    rows = pdf_ledger._build_manifest_rows(manifest, report, page_number=1, route="inplace", location="第 1 页", position={})
    by_source = {row["source"]: row for row in rows}
    # 只有数字的框不用复核，但也不能改、不能重译
    number = by_source["125,5"]
    assert (number["form_field"], number["writable"], number["review"]) == (True, False, False)
    assert "form_field" not in by_source["Nom du client"]

    ledger = {"flow": "pdf_pages", "surface": "pdf", "target_lang": "zh", "rewritable": True, "pdf_scope": {"editable_pages": 1},
              "files": [{"key": "f", "name": "form", "rows": rows}]}
    monkeypatch.setattr(store, "load_ledger", lambda _task: ledger)
    monkeypatch.setattr(ReviewEditService, "_status", lambda *_args: {"surface": "pdf"})
    service = ReviewEditService(SimpleNamespace(), None)
    page = service.page("task")
    (file,) = page["files"]
    row = next(item for item in file["rows"] if item["source"] == "Surface de la toiture")
    context = service.asks._context("task", page, file, row)
    neighbours = " ".join(text for pair in [*context["before"], *context["after"]] for text in pair)
    assert "Nom du client" in neighbours and "Note du bureau" in neighbours
    assert "Entreprise" not in neighbours and "125,5" not in neighbours


@needs_font
def test_a_number_filled_over_a_scanned_line_does_not_stop_its_translation(tmp_path):
    """扫描的一行和填了数字的框叠在一起：复检漏读的数字时看的也是没有表单的页。"""
    from core.formats.pdf.pdf_vector.runner import _PACKS

    rechecked = []

    class Reader:
        packs = frozenset({_PACKS["ko"]})

        def __call__(self, gray, _progress=None, packs=(), own=""):
            if packs:
                return [{"origin": "ocr", "source_text": "Hauteur maximale autorisée", "display_box": [675, 615, 1665, 690],
                         "display_rotation": 0, "words": None, "ocr_score": 0.99, "source_passes": ["ppocr"]}]
            rechecked.append(min(gray.crop((45, 45, gray.width - 45, gray.height - 45)).tobytes()))
            return [{"source_text": "125,5"}] if rechecked[-1] < 128 else []

    source = _source(tmp_path / "form.pdf")
    translate_page_inplace(source, 0, tmp_path / "work", source_lang="ko", target_lang="zh", scan_page=True,
                           ocr_reader=Reader(), translate=lambda texts, _prompt, **_extra: dict.fromkeys(texts, "屋面面积"))
    row = _rows(tmp_path / "work")["Hauteur maximale autorisée"]
    assert (rechecked, row["decision"], row["translation"]) == ([255], "write", "屋面面积")
