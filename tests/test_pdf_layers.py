"""PDF 里默认关着的图层：不送翻、不露出来、也不删（core/formats/pdf/pdf_layers.py）。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.formats.pdf import pdf_annot_overlay, pdf_component, pdf_layers
from core.formats.pdf.pdf_image_translation import (
    PdfFileItem,
    PdfImageTranslationRunner,
    _append_page_picture,
    max_page_generation_attempts,
)
from core.formats.pdf.pdf_vector import InplaceHooks, find_cjk_font
from settings import AppSettings, PdfSettings

fitz = pytest.importorskip("fitz")
pdfium = pytest.importorskip("pypdfium2")

SECRET = "Prix confidentiel client"
A4, A2 = (595, 842), (1191, 1684)
needs_font = pytest.mark.skipif(not find_cjk_font(), reason="no CJK font on this machine")


def _page(doc, size=A4):
    page = doc.new_page(width=size[0], height=size[1])
    for line in range(6):
        page.insert_text((60, 100 + 30 * line), f"Plan de toiture et mur coupe feu {line}", fontsize=14)
    return page


def _layered(path: Path, *, sizes=(A4,), name="secret", **save) -> Path:
    """每页都有一个关着的图层：一句直接写在页上，一句在整块关掉的表单（Form XObject）里。"""
    doc = fitz.open()
    shut, shown = doc.add_ocg(name, on=False), doc.add_ocg("visible", on=True)
    form = fitz.open()
    form.new_page(width=300, height=40).insert_text((10, 25), "Marge interne secrete", fontsize=14)
    for size in sizes:
        page = _page(doc, size)
        page.insert_text((60, 500), SECRET, fontsize=14, oc=shut)
        page.show_pdf_page(fitz.Rect(60, 550, 360, 590), form, 0, oc=shut)
        page.insert_text((60, 650), "Calque ouvert", fontsize=14, oc=shown)
    doc.save(path, **save)
    return path


def _ink(path: Path, index: int = 0, box=(50, 480, 400, 600)) -> int:
    with fitz.open(path) as doc:
        return sum(1 for value in doc[index].get_pixmap(clip=fitz.Rect(box), alpha=False).samples if value < 200)


def _pdfium_ink(path: Path) -> int:
    doc = pdfium.PdfDocument(str(path))
    try:
        image = doc[0].render().to_pil().convert("L").crop((50, 480, 400, 600))
        return sum(1 for value in image.tobytes() if value < 200)
    finally:
        doc.close()


def _all_text(path: Path) -> str:
    """连关着的图层里的字一起读（去掉目录里的开关）。"""
    with fitz.open(path) as doc:
        doc.xref_set_key(doc.pdf_catalog(), "OCProperties", "null")
        raw = doc.tobytes()
    with fitz.open("pdf", raw) as doc:
        return "".join(page.get_text() for page in doc)


def _translate(source: Path, *, route="auto", missing="no image model", **pdf):
    sent: list[str] = []

    def translate(texts, _profile):
        sent.extend(texts)
        return {text: "译文" + "".join(ch for ch in text if ch.isdigit()) for text in texts}

    settings = AppSettings(target_lang="zh")
    settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": route, **pdf})
    root = source.parent
    with fitz.open(source) as doc:
        count = len(doc)
    logs: list[str] = []
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=source, name=source.stem, size_kb=1.0, page_count=count)], settings, source_root=root,
        image_client=object(), task_logger_enabled=False,
        inplace_hooks=InplaceHooks(translate=translate, profile=None, tesseract=None, tesseract_languages=None,
                                   source_lang="fr", ocr_wanted=False))
    runner._image_model_missing = missing
    runner._log = lambda _level, message: logs.append(message)
    from core.api_scheduler import WeightedApiScheduler

    prepared = runner._prepare_pdf_files(output_dir=root / "out", app_managed=True)[0]
    runner._run_word_segments([prepared])
    runner._total_page_count = count
    runner._process_prepared_pages(
        [prepared], max_attempts=max_page_generation_attempts(0), scheduler=WeightedApiScheduler(1),
        review_scheduler=WeightedApiScheduler(1), model_config=None, review_model_config=None, concurrency=1,
        total_pages=count)
    runner._finalize_file_record(prepared, should_assemble=True)
    return prepared.record, sent, logs


@needs_font
def test_closed_layer_is_neither_sent_nor_shown_nor_deleted(tmp_path):
    source = _layered(tmp_path / "plan.pdf", sizes=(A4, A2))
    before = source.read_bytes()
    with patch("core.formats.pdf.pdf_word_segments.PdfWordSegmentsMixin._word_segments_possible",
               side_effect=AssertionError("a page with a closed layer went to Word")):
        record, sent, logs = _translate(source, generate_bilingual_pdf=True)

    assert source.read_bytes() == before
    assert any("Plan de toiture" in text for text in sent) and "Calque ouvert" in sent
    assert not any("confidentiel" in text or "secrete" in text for text in sent)
    output = Path(record.translated_pdf_path)
    for index in range(2):
        assert _ink(output, index) == 0
    assert _pdfium_ink(output) == 0
    everything = _all_text(output)
    assert everything.count(SECRET) == 2 and everything.count("Marge interne secrete") == 2
    with fitz.open(output) as doc:
        assert "译文" in doc[0].get_text()
        assert {(info["name"], info["on"]) for info in doc.get_ocgs().values()} == {("secret", False), ("visible", True)}
    # 双语版两边都不露
    bilingual = Path(record.bilingual_pdf_path)
    assert _ink(bilingual, 0, (0, 480, 1300, 600)) == 0 and SECRET in _all_text(bilingual)
    assert any("第 1、2 页有默认关着的图层" in message for message in logs)


def test_kept_page_stays_as_it_was(tmp_path):
    # 没翻译、原样放进去的页同样不能把图层露出来
    source = _layered(tmp_path / "plan.pdf", sizes=(A2,))
    record, sent, _logs = _translate(source, route="image")
    assert not sent
    output = Path(record.translated_pdf_path)
    assert _ink(source) == _ink(output) == 0
    assert _ink(output, 0, (50, 60, 500, 300)) > 0 and SECRET in _all_text(output)


def test_kept_page_without_the_component_becomes_a_picture(tmp_path):
    source = _layered(tmp_path / "plan.pdf", sizes=(A2,), use_objstms=1)
    with patch.object(pdf_layers, "require_fitz", side_effect=pdf_component.PdfComponentMissing("none")), \
            patch.object(pdf_component, "is_available", return_value=False):
        record, _sent, _logs = _translate(source, route="image", generate_bilingual_pdf=True)
    for path in (Path(record.translated_pdf_path), Path(record.bilingual_pdf_path)):
        assert _ink(path) == 0 and SECRET not in _all_text(path)
        assert _ink(path, 0, (50, 60, 500, 300)) > 0


def test_files_without_closed_layers_are_left_alone(tmp_path):
    plain, open_layers = tmp_path / "plain.pdf", tmp_path / "open.pdf"
    doc = fitz.open()
    _page(doc)
    doc.save(plain)
    doc = fitz.open()
    _page(doc).insert_text((60, 500), "Calque ouvert", oc=doc.add_ocg("visible", on=True))
    doc.save(open_layers)
    for path in (plain, open_layers):
        before = path.read_bytes()
        assert pdf_layers.prepare_source(path, _append_page_picture) == set()
        assert pdf_layers.picture_closed_pages(path, _append_page_picture) == set()
        pdf_layers.restore_file(path)
        assert path.read_bytes() == before
        with fitz.open(path) as doc:
            ours, theirs = fitz.open(), fitz.open()
            pdf_layers.copy_page(doc, 0, ours)
            theirs.insert_pdf(doc, from_page=0, to_page=0)
            assert ours.tobytes(no_new_id=True) == theirs.tobytes(no_new_id=True)


@pytest.mark.parametrize("save", [{}, {"use_objstms": 1},
                                  {"encryption": fitz.PDF_ENCRYPT_AES_256, "owner_pw": "x", "user_pw": ""}])
def test_only_pages_that_use_the_layer_are_reported(tmp_path, save):
    path = tmp_path / "plan.pdf"
    doc = fitz.open()
    _page(doc)
    _page(doc).insert_text((60, 500), SECRET, oc=doc.add_ocg("secret", on=False))
    doc.save(path, **save)
    assert pdf_layers.prepare_source(path, _append_page_picture) == {2}
    assert pdf_layers.is_marked(path) and _ink(path, 1) == 0


@pytest.mark.parametrize(("catalog", "usage", "hidden"), [
    ("<</OFF[{0}]>>", "", True),
    ("<</BaseState/OFF>>", "", True),
    ("<</BaseState/OFF/ON[{0}]>>", "", False),
    # 图层自己写着「看的时候关」，目录也要求照办
    ("<</AS[<</Event/View/Category[/View]/OCGs[{0}]>>]>>", "<</View<</ViewState/OFF>>>>", True),
    ("<</OFF[{0}]/AS[<</Event/View/Category[/View]/OCGs[{0}]>>]>>", "<</View<</ViewState/ON>>>>", False),
    # 目录没要求照办：以目录里的开关为准
    ("<</OFF[{0}]>>", "<</View<</ViewState/ON>>>>", True),
])
def test_ways_to_close_a_layer(tmp_path, catalog, usage, hidden):
    path = tmp_path / "plan.pdf"
    doc = fitz.open()
    layer = doc.add_ocg("secret", on=True)
    _page(doc).insert_text((60, 500), SECRET, oc=layer)
    if usage:
        doc.xref_set_key(layer, "Usage", usage)
    doc.xref_set_key(doc.pdf_catalog(), "OCProperties",
                     f"<</OCGs[{layer} 0 R]/D{catalog.format(f'{layer} 0 R')}>>")
    doc.save(path)
    assert pdf_layers.prepare_source(path, _append_page_picture) == ({1} if hidden else set())
    with fitz.open(path) as doc, fitz.open() as copy:
        pdf_layers.copy_page(doc, 0, copy)
        assert (SECRET in copy[0].get_text()) is not hidden


def test_content_hidden_while_another_layer_is_open(tmp_path):
    # 组合条件（OCMD）：「visible」开着时反而不显示
    path = tmp_path / "plan.pdf"
    doc = fitz.open()
    layer = doc.add_ocg("visible", on=True)
    _page(doc).insert_text((60, 500), SECRET, oc=doc.set_ocmd(ocgs=[layer], policy="AllOff"))
    doc.save(path)
    assert pdf_layers.prepare_source(path, _append_page_picture) == {1}
    with fitz.open(path) as doc, fitz.open() as copy:
        pdf_layers.copy_page(doc, 0, copy)
        assert SECRET not in copy[0].get_text()


def test_document_description_does_not_read_closed_layers(tmp_path):
    from core.formats.pdf.pdf_image_translation import _pdf_text_lines

    path = _layered(tmp_path / "plan.pdf")
    pdf_layers.prepare_source(path, _append_page_picture)
    lines = _pdf_text_lines(path)
    assert "Calque ouvert" in lines and SECRET not in lines


def test_rewritten_output_keeps_the_layers_closed(tmp_path):
    # 「复核译文」只换一页，其余页从旧成品拷过来
    from core.formats.pdf.review_edit.pdf_rewrite import _assemble_partial_pdf

    existing = _layered(tmp_path / "out.pdf", sizes=(A4, A4))
    pdf_layers.prepare_source(existing, _append_page_picture)
    replacement = tmp_path / "page.pdf"
    with fitz.open(existing) as doc, fitz.open() as one:
        pdf_layers.copy_page(doc, 0, one)
        one.save(replacement)
    staged = tmp_path / "staged.pdf"
    _assemble_partial_pdf(existing, {0: replacement}, expected_page_count=2, staged_pdf=staged)
    assert _ink(staged, 0) == _ink(staged, 1) == 0
    assert _all_text(staged).count(SECRET) == 2


@needs_font
def test_word_segment_does_not_open_the_layer(tmp_path):
    from core.formats.pdf.pdf_word_segments import _extract_pdf_pages

    source = _layered(tmp_path / "plan.pdf")
    pdf_layers.prepare_source(source, _append_page_picture)
    _extract_pdf_pages(source, tmp_path / "part.pdf", 1, 1)
    assert _ink(tmp_path / "part.pdf") == 0


def _set_layer(path: Path, name: str, on: bool) -> None:
    """用户在阅读器里改默认开关再存盘。"""
    with fitz.open(path) as doc:
        layers = doc.get_ocgs()
        shown = [x for x, info in layers.items() if (on if info["name"] == name else doc.xref_get_key(
            x, "XLTLayerState")[1] != "/OFF")]
        doc.set_layer(-1, on=shown, off=[x for x in layers if x not in shown])
        doc.saveIncr()


def _old_version(path: Path, target: Path) -> Path:
    """以前的版本拼出来的文件：图层还在，目录和记号都没有。"""
    source, copy = pdfium.PdfDocument(str(path)), pdfium.PdfDocument.new()
    copy.import_pages(source)
    copy.save(str(target))
    copy.close()
    source.close()
    return target


@pytest.mark.parametrize("layered", [True, False])
def test_failed_layer_check_stops_only_files_that_have_layers(tmp_path, layered):
    source = tmp_path / "plan.pdf"
    if layered:
        _layered(source, sizes=(A2,))
    else:
        doc = fitz.open()
        _page(doc, A2)
        doc.save(source)
    with patch("core.formats.pdf.pdf_image_translation.prepare_source", side_effect=RuntimeError("broken")):
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": "image"})
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source, name="plan", size_kb=1.0, page_count=1)], settings, source_root=tmp_path,
            image_client=object(), task_logger_enabled=False)
        record = runner._prepare_pdf_files(output_dir=tmp_path / "out", app_managed=True)[0].record
    assert (record.status == "failed") is layered and ("图层" in record.error) is layered


@needs_font
def test_damaged_file_is_checked_too(tmp_path):
    # 交叉引用表的位置写错了：不能增量保存，要另存一份再换上去
    source = _layered(tmp_path / "plan.pdf", sizes=(A2,))
    data = source.read_bytes()
    cut = data.rindex(b"startxref")
    source.write_bytes(data[:cut] + b"startxref\n7\n%%EOF\n")
    copy = tmp_path / "copy.pdf"
    copy.write_bytes(source.read_bytes())
    assert pdf_layers.prepare_source(copy, _append_page_picture) == {1}
    assert SECRET not in "".join(pdf_layers.visible_text_lines(copy, 9) or [SECRET])
    assert [path.name for path in tmp_path.glob("*.layers")] == []
    record, sent, _logs = _translate(source)
    assert sent and not any("confidentiel" in text or "secrete" in text for text in sent)
    assert _ink(Path(record.translated_pdf_path)) == 0


def test_resume_compares_the_size_before_marking(tmp_path):
    from core.formats.pdf.pdf_image_translation import pdf_resume_source_matches

    source = _layered(tmp_path / "plan.pdf", sizes=(A2,))
    record, _sent, _logs = _translate(source, route="image")
    copy = Path(record.source_copy_path)
    assert copy.stat().st_size != source.stat().st_size == record.source_pdf_size_bytes
    entry = {"source_pdf_size_bytes": source.stat().st_size, "source_pdf_sha256": record.source_pdf_sha256}
    assert pdf_resume_source_matches(entry, tmp_path, copy, current_digest=record.source_pdf_sha256,
                                     current_size=record.source_pdf_size_bytes)


@pytest.mark.parametrize("on", [True, False])
def test_our_own_output_follows_the_switches_as_they_are_now(tmp_path, on):
    # 译文里留着记号，用户又改了默认开关再翻
    path = _layered(tmp_path / "plan.pdf")
    pdf_layers.prepare_source(path, _append_page_picture)
    _set_layer(path, "secret" if on else "visible", on)
    assert pdf_layers.prepare_source(path, _append_page_picture) == (set() if on else {1})
    with fitz.open(path) as doc, fitz.open() as copy:
        pdf_layers.copy_page(doc, 0, copy)
        text = copy[0].get_text()
    assert (SECRET in text) is on and ("Calque ouvert" in text) is on


def test_our_own_output_without_the_component(tmp_path):
    source = tmp_path / "plan.pdf"
    doc = fitz.open()
    shut, shown = doc.add_ocg("secret", on=False), doc.add_ocg("visible", on=True)
    _page(doc, A2).insert_text((60, 500), SECRET, oc=shut)
    _page(doc, A2).insert_text((60, 500), "Calque ouvert", oc=shown)
    doc.save(source)
    pdf_layers.prepare_source(source, _append_page_picture)
    with patch.object(pdf_layers, "require_fitz", side_effect=pdf_component.PdfComponentMissing("none")), \
            patch.object(pdf_component, "is_available", return_value=False):
        record, _sent, _logs = _translate(source, route="image")
    output = Path(record.translated_pdf_path)
    assert SECRET not in _all_text(output) and _ink(output) == 0 and _ink(output, 1) > 0


def test_updating_a_page_keeps_a_layer_the_user_closed_since(tmp_path):
    from core.formats.pdf.review_edit.pdf_rewrite import _assemble_partial_pdf

    source = _layered(tmp_path / "plan.pdf", sizes=(A4, A4))
    pdf_layers.prepare_source(source, _append_page_picture)
    existing = tmp_path / "out.pdf"
    existing.write_bytes(source.read_bytes())
    _set_layer(existing, "visible", False)
    replacement = tmp_path / "page.pdf"
    with fitz.open(source) as doc, fitz.open() as one:
        pdf_layers.copy_page(doc, 0, one)
        one.save(replacement)
    warnings: list[dict] = []
    staged = tmp_path / "staged.pdf"
    _assemble_partial_pdf(existing, {0: replacement}, expected_page_count=2, staged_pdf=staged, source_pdf=source,
                          warnings=warnings)
    for index in range(2):
        assert _ink(staged, index, (50, 480, 400, 700)) == 0
    with fitz.open(staged) as doc:  # 合并过相同对象，每个图层只列一次
        assert sorted(info["name"] for info in doc.get_ocgs().values()) == ["secret", "visible"]
    assert not warnings


def test_updating_a_page_of_an_old_output_closes_the_other_pages(tmp_path):
    from core.formats.pdf.review_edit.pdf_rewrite import _assemble_partial_pdf

    source = _layered(tmp_path / "plan.pdf", sizes=(A4, A4, A4))
    existing = _old_version(source, tmp_path / "out.pdf")
    assert _ink(existing) > 0
    replacement = tmp_path / "page.pdf"
    with fitz.open(source) as doc, fitz.open() as one:
        pdf_layers.copy_page(doc, 1, one)
        one.save(replacement)
    warnings: list[dict] = []
    staged = tmp_path / "staged.pdf"
    _assemble_partial_pdf(existing, {1: replacement}, expected_page_count=3, staged_pdf=staged, source_pdf=source,
                          warnings=warnings)
    assert [_ink(staged, index) for index in range(3)] == [0, 0, 0]
    assert _all_text(staged).count(SECRET) == 3
    assert [item["kind"] for item in warnings] == ["old_layers"]


def _same_name(path: Path) -> Path:
    """两页，每页两个都叫 CALQUE 的图层：一个关着（SECRET），一个开着（Calque ouvert）。"""
    doc = fitz.open()
    shut, shown = doc.add_ocg("CALQUE", on=False), doc.add_ocg("CALQUE", on=True)
    for _index in range(2):
        page = _page(doc)
        page.insert_text((60, 500), SECRET, fontsize=14, oc=shut)
        page.insert_text((60, 650), "Calque ouvert", fontsize=14, oc=shown)
    doc.save(path)
    return path


def _switch(path: Path, turn) -> None:
    """用户在阅读器里改开关：``turn`` 按现在开不开决定改成什么。"""
    with fitz.open(path) as doc:
        off = {x for x in doc.get_ocgs() if doc.xref_get_key(x, "XLTLayerState")[1] == "/OFF"}
        now = {x: turn(x not in off) for x in doc.get_ocgs()}
        doc.set_layer(-1, on=[x for x in now if now[x]], off=[x for x in now if not now[x]])
        doc.saveIncr()


def _update_page(existing: Path, source: Path, index: int, staged: Path) -> list[dict]:
    from core.formats.pdf.review_edit.pdf_rewrite import _assemble_partial_pdf

    replacement = staged.with_name(f"page-{staged.name}")
    with fitz.open(source) as doc, fitz.open() as one:
        pdf_layers.copy_page(doc, index, one)
        one.save(replacement)
    warnings: list[dict] = []
    _assemble_partial_pdf(existing, {index: replacement}, expected_page_count=2, staged_pdf=staged,
                          source_pdf=source, warnings=warnings)
    return warnings


def _shown(path: Path) -> list[tuple[bool, bool]]:
    """每页上（SECRET 看得见，Calque ouvert 看得见）。"""
    return [(_ink(path, index) > 0, _ink(path, index, (50, 630, 400, 660)) > 0) for index in range(2)]


@pytest.mark.parametrize(("turn", "expected"), [
    (None, (False, True)),
    (lambda on: False, (False, False)),
    (lambda on: True, (True, True)),
    (lambda on: not on, (True, False)),  # 两个对调：只看名字和原文的开关会把刚关上的露出来
])
def test_updating_pages_tells_layers_with_the_same_name_apart(tmp_path, turn, expected):
    source = _same_name(tmp_path / "plan.pdf")
    existing = tmp_path / "out.pdf"
    existing.write_bytes(source.read_bytes())
    pdf_layers.prepare_source(existing, _append_page_picture)
    if turn:
        _switch(existing, turn)
    assert _shown(existing) == [expected] * 2
    for index in range(2):  # 接连更新两次，第二次拿的是第一次的成品
        staged = tmp_path / f"staged{index}.pdf"
        assert _update_page(existing, source, index, staged) == []
        assert _shown(staged) == [expected] * 2
        existing = staged


def test_same_name_layers_that_cannot_be_told_apart_are_closed_with_a_warning(tmp_path):
    # 旧版本的成品没有编号：没更新的页上两个都关上，并且说出来；更新的那页是新拷的，分得清
    source = _same_name(tmp_path / "plan.pdf")
    existing = _old_version(source, tmp_path / "out.pdf")
    warnings = _update_page(existing, source, 0, tmp_path / "staged.pdf")
    assert _shown(tmp_path / "staged.pdf") == [(False, True), (False, False)]
    assert [item["kind"] for item in warnings] == ["old_layers", "same_name_layers"]
    assert "CALQUE" in warnings[1]["message"]


def test_same_name_layers_without_numbers_warn_when_the_new_page_loses_content(tmp_path):
    # 别的软件另存时去掉了编号，开关还在：新换的页对不上，按关着处理也要说
    source = _same_name(tmp_path / "plan.pdf")
    existing = tmp_path / "out.pdf"
    existing.write_bytes(source.read_bytes())
    assert [item["kind"] for item in _update_page(existing, source, 0, tmp_path / "staged.pdf")] == ["same_name_layers"]
    assert _shown(tmp_path / "staged.pdf")[0] == (False, False)


def test_same_name_layer_stays_closed_when_only_the_open_one_is_left(tmp_path):
    # 别的软件去掉了编号，又删掉了关着的图层：只剩同名开着的那个，新换的页上关着的不能跟着打开
    source = _same_name(tmp_path / "plan.pdf")
    existing = tmp_path / "out.pdf"
    doc = fitz.open()
    shown = doc.add_ocg("CALQUE", on=True)
    for _index in range(2):
        _page(doc).insert_text((60, 650), "Calque ouvert", fontsize=14, oc=shown)
    doc.save(existing)
    warnings = _update_page(existing, source, 0, tmp_path / "staged.pdf")
    assert _shown(tmp_path / "staged.pdf") == [(False, True), (False, True)]
    assert [item["kind"] for item in warnings] == ["same_name_layers"]


def test_bilingual_copy_is_rebuilt_from_an_unmarked_original(tmp_path):
    from core.formats.pdf.review_edit.pdf_rewrite import _refresh_bilingual_outputs

    source = _layered(tmp_path / "plan.pdf")
    before = source.read_bytes()
    output, bilingual = tmp_path / "out.pdf", tmp_path / "both.pdf"
    output.write_bytes(before)
    pdf_layers.prepare_source(output, _append_page_picture)
    bilingual.write_bytes(before)
    item = SimpleNamespace(file_key="f", source_path=source, output_path=output)
    _refresh_bilingual_outputs("task", [item], {"f": {  # type: ignore[list-item]
        "bilingual_output_path": str(bilingual), "bilingual_page_pairs": [[0, 0]]}})
    with fitz.open(bilingual) as doc:
        assert doc[0].rect.width > A4[0] * 1.5
    assert _ink(bilingual, 0, (0, 480, 1300, 600)) == 0 and SECRET in _all_text(bilingual)
    assert source.read_bytes() == before


def test_comments_on_a_closed_layer_stay_out_when_the_component_came_after_the_translation(tmp_path):
    from core.formats.pdf.review_edit.pdf_rewrite import _refresh_bilingual_outputs

    source = _layered(tmp_path / "plan.pdf", sizes=(A2, A2))
    with fitz.open(source) as doc:   # 第 2 页只有批注的样子挂在关着的图层上：没装组件时副本里看不出来
        shut = next(xref for xref, info in doc.get_ocgs().items() if not info["on"])
        doc.delete_page(1)
        annot = _page(doc, A2).add_freetext_annot(fitz.Rect(60, 500, 300, 530), SECRET)
        doc.xref_set_key(int(doc.xref_get_key(annot.xref, "AP/N")[1].split()[0]), "OC", f"{shut} 0 R")
        doc.saveIncr()
    with patch.object(pdf_layers, "require_fitz", side_effect=pdf_component.PdfComponentMissing("none")), \
            patch.object(pdf_component, "is_available", return_value=False):
        record, _sent, logs = _translate(source, route="image", generate_bilingual_pdf=True)
    bilingual, both = Path(record.bilingual_pdf_path), (0, 480, 2400, 600)
    assert _ink(bilingual, 1, both) == 0
    assert sum("表单里填的内容和批注" in message for message in logs) == len(record.bilingual_notes) == 1

    item = SimpleNamespace(file_key="f", source_path=source, output_path=Path(record.translated_pdf_path))
    notes = _refresh_bilingual_outputs("task", [item], {"f": {  # type: ignore[list-item]
        "bilingual_output_path": str(bilingual), "bilingual_source_path": record.source_copy_path,
        "bilingual_page_pairs": [[0, 0], [1, 1]], "bilingual_drawn_pages": pdf_annot_overlay.drawn_pages(record)}})
    assert _ink(bilingual, 1, both) == 0 and any("可能缺少" in note for note in notes)


def test_old_task_is_assembled_with_the_layers_closed(tmp_path):
    # 旧版本翻的任务单页重画后重新装配：原文副本没有记号
    source = _layered(tmp_path / "plan.pdf", sizes=(A2,))
    with patch("core.formats.pdf.pdf_image_translation.prepare_source", return_value=set()):
        record, _sent, logs = _translate(source, route="image", generate_bilingual_pdf=True)
    assert not pdf_layers.is_marked(Path(record.source_copy_path))
    output, bilingual = Path(record.translated_pdf_path), Path(record.bilingual_pdf_path)
    assert _ink(output) == 0 and SECRET in _all_text(output)
    assert _ink(bilingual, 0, (0, 480, 2400, 600)) == 0
    assert any("整份文件重新翻译" in message for message in logs)


def test_condition_written_straight_into_the_page(tmp_path):
    path = tmp_path / "plan.pdf"
    doc = fitz.open()
    layer = doc.add_ocg("visible", on=True)
    page = _page(doc)
    page.insert_text((60, 500), SECRET, oc=layer)
    resources = int(doc.xref_get_key(page.xref, "Resources")[1].split()[0])
    doc.xref_set_key(resources, "Properties", f"<</MC0<</Type/OCMD/OCGs {layer} 0 R/P/AllOff>>>>")
    doc.save(path)
    assert pdf_layers.prepare_source(path, _append_page_picture) == {1}
    with fitz.open(path) as doc, fitz.open() as copy:
        pdf_layers.copy_page(doc, 0, copy)
        assert SECRET not in copy[0].get_text()


def test_failed_restore_is_not_delivered(tmp_path):
    source = _layered(tmp_path / "plan.pdf")
    pdf_layers.prepare_source(source, _append_page_picture)
    delivered: list[Path] = []
    with patch.object(pdf_layers, "restore_layers", side_effect=RuntimeError("broken")), pytest.raises(RuntimeError):
        pdf_layers.restore_then(lambda staged, _target: delivered.append(staged))(source, tmp_path / "x.pdf")
    assert not delivered
