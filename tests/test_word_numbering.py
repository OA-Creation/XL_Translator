"""成品保留 Word 自动编号（core/word_numbering.py，maple 2026-12-01）。"""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import parse_xml
from docx.oxml.ns import qn

from core.word_document import normalize_docx_automatic_numbering, write_bilingual_docx
from core.word_numbering import (
    DEEP_LEVEL_NOTICE,
    SHADOW_LIST_NAME,
    collect_numbering_templates,
    translate_numbering_templates,
    translation_numbering_for,
    valid_template_translation,
)
from tests.output_mode_pins import pin_task_folder

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
TEXTS = ["Article %1", "%1.%2", "%1.%2.%3", "%1.%2.%3.%4", "%1.%2.%3.%4.%5", "%1.%2.%3.%4.%5.%6", "(%7)", "%8)", "%9."]
ZH = {
    "Objet": "标的",
    "Le prix est ferme.": "价格固定。",
    "Délais": "工期",
    "Livraison sous 90 jours.": "90 天内交货。",
}


def _lvl(ilvl: int, text: str, fmt: str = "decimal") -> str:
    return (
        f'<w:lvl {W} w:ilvl="{ilvl}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/>'
        f'<w:lvlText w:val="{text}"/><w:lvlJc w:val="left"/>'
        f'<w:pPr><w:ind w:left="{720 + 360 * ilvl}" w:hanging="720"/></w:pPr></w:lvl>'
    )


def _numbered_doc(rows, *, texts=TEXTS, fmt0: str = "decimal", style: bool = False) -> Document:
    doc = Document()
    numbering = doc.part.numbering_part.element
    for child in list(numbering):
        numbering.remove(child)
    levels = "".join(_lvl(i, text, fmt0 if i == 0 else "decimal") for i, text in enumerate(texts))
    numbering.append(parse_xml(f'<w:abstractNum {W} w:abstractNumId="0"><w:multiLevelType w:val="multilevel"/>{levels}</w:abstractNum>'))
    numbering.append(parse_xml(f'<w:num {W} w:numId="1"><w:abstractNumId w:val="0"/></w:num>'))
    if style:
        article = doc.styles.add_style("Article", WD_STYLE_TYPE.PARAGRAPH)
        article._element.get_or_add_pPr().append(
            parse_xml(f'<w:numPr {W}><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>')
        )
    for ilvl, text in rows:
        paragraph = doc.add_paragraph(text)
        if style and ilvl == 0:
            paragraph.style = doc.styles["Article"]
        else:
            _set_num(paragraph, "1", ilvl)
    return doc


def _set_num(paragraph, num_id: str, ilvl: int) -> None:
    paragraph._p.get_or_add_pPr().append(
        parse_xml(f'<w:numPr {W}><w:ilvl w:val="{ilvl}"/><w:numId w:val="{num_id}"/></w:numPr>')
    )


def _num(paragraph) -> tuple[str, str] | None:
    num_pr = paragraph._p.find(f"{qn('w:pPr')}/{qn('w:numPr')}")
    if num_pr is None:
        return None
    num_id = num_pr.find(qn("w:numId")).get(qn("w:val"))
    ilvl = num_pr.find(qn("w:ilvl"))
    return num_id, ilvl.get(qn("w:val")) if ilvl is not None else "0"


def _write(tmp_path: Path, doc: Document, translations: dict[str, str], *, only: bool = False, protect=False, templates=None):
    source = tmp_path / "source.docx"
    doc.save(source)
    prepared = normalize_docx_automatic_numbering(
        source, tmp_path / "prepared.docx", keep_numbering=True, protect_front_matter=protect
    )
    stats = []
    out = write_bilingual_docx(
        source_path=prepared.path,
        output_dir=tmp_path / "out",
        translations=translations,
        target_lang="zh",
        source_lang="fr",
        output_translation_only=only,
        keep_numbering=True,
        numbering_templates={"Article %1": "第%1条"} if templates is None else templates,
        numbering_callback=stats.append,
        protect_front_matter=protect,
    )
    return Document(str(out)), stats[0], prepared


def _shadow_abstract(doc):
    root = doc.part.numbering_part.element
    for abstract in root.findall(qn("w:abstractNum")):
        name = abstract.find(qn("w:name"))
        if name is not None and name.get(qn("w:val")) == SHADOW_LIST_NAME:
            return abstract
    return None


def _lvl_text(abstract, ilvl: int) -> str:
    for lvl in abstract.findall(qn("w:lvl")):
        if lvl.get(qn("w:ilvl")) == str(ilvl):
            return lvl.find(qn("w:lvlText")).get(qn("w:val"))
    raise AssertionError(ilvl)


def _deep_rows(depth: int):
    rows = [(0, "Objet"), (1, "Le prix est ferme."), (0, "Délais"), (1, "Livraison sous 90 jours.")]
    rows += [(level, f"Niveau {level + 1}") for level in range(2, depth)]
    return rows


def _translations(rows):
    return {text: ZH.get(text, text.replace("Niveau", "层级")) for _level, text in rows}


def test_preprocessing_keeps_numbering_and_text_without_labels(tmp_path):
    rows = _deep_rows(2)
    source = tmp_path / "s.docx"
    _numbered_doc(rows).save(source)
    prepared = normalize_docx_automatic_numbering(source, tmp_path / "p.docx", keep_numbering=True)
    paragraphs = Document(str(prepared.path)).paragraphs
    assert [p.text for p in paragraphs] == [text for _l, text in rows]
    assert all(_num(p) is not None for p in paragraphs)
    assert prepared.stats.numbering_kept == len(rows)
    assert prepared.stats.labels_prepended == 0


def test_translation_only_keeps_numbering_and_translates_template(tmp_path):
    rows = _deep_rows(2)
    out, stats, _ = _write(tmp_path, _numbered_doc(rows), _translations(rows), only=True)
    assert [p.text for p in out.paragraphs] == ["标的", "价格固定。", "工期", "90 天内交货。"]
    assert [_num(p) for p in out.paragraphs] == [("1", "0"), ("1", "1"), ("1", "0"), ("1", "1")]
    abstract = out.part.numbering_part.element.find(qn("w:abstractNum"))
    assert _lvl_text(abstract, 0) == "第%1条"
    assert _lvl_text(abstract, 1) == "%1.%2"
    assert _shadow_abstract(out) is None
    assert stats.kept_paragraphs == 4 and stats.deep_text_paragraphs == 0


def test_bilingual_shadow_levels_follow_source_numbers(tmp_path):
    rows = _deep_rows(2)
    out, stats, _ = _write(tmp_path, _numbered_doc(rows), _translations(rows))
    paragraphs = out.paragraphs
    assert [p.text for p in paragraphs] == [
        "Objet", "标的", "Le prix est ferme.", "价格固定。", "Délais", "工期", "Livraison sous 90 jours.", "90 天内交货。",
    ]
    numbers = [_num(p) for p in paragraphs]
    shadow_num = numbers[0][0]
    assert shadow_num != "1"
    assert [ilvl for _num_id, ilvl in numbers] == ["0", "1", "2", "3", "0", "1", "2", "3"]
    assert {num_id for num_id, _ilvl in numbers} == {shadow_num}
    shadow = _shadow_abstract(out)
    assert [_lvl_text(shadow, i) for i in range(4)] == ["Article %1", "第%1条", "%1.%3", "%1.%3"]
    # 原定义一个字不动。
    original = out.part.numbering_part.element.find(qn("w:abstractNum"))
    assert _lvl_text(original, 0) == "Article %1"
    assert stats.deep_text_paragraphs == 0 and stats.deepest_level == 2


def test_bilingual_fifth_level_translation_is_text(tmp_path):
    rows = _deep_rows(5)
    out, stats, _ = _write(tmp_path, _numbered_doc(rows), _translations(rows))
    paragraphs = out.paragraphs
    source5 = next(p for p in paragraphs if p.text == "Niveau 5")
    index = paragraphs.index(source5)
    translation5 = paragraphs[index + 1]
    assert _num(source5)[1] == "8"
    assert _num(translation5) == ("0", "0")
    assert translation5.text == "2.1.1.1.1\t层级 5"
    # 第 4 级（rank 3）仍是自动编号。
    source4 = next(p for p in paragraphs if p.text == "Niveau 4")
    assert _num(paragraphs[paragraphs.index(source4) + 1])[1] == "7"
    assert stats.deep_text_paragraphs == 1 and stats.deepest_level == 5


def test_bilingual_sixth_level_both_sides_are_text(tmp_path):
    rows = _deep_rows(6)
    out, stats, _ = _write(tmp_path, _numbered_doc(rows), _translations(rows))
    paragraphs = [p.text for p in out.paragraphs]
    assert "2.1.1.1.1.1\tNiveau 6" in paragraphs
    assert "2.1.1.1.1.1\t层级 6" in paragraphs
    source6 = next(p for p in out.paragraphs if p.text.endswith("Niveau 6"))
    assert _num(source6) == ("0", "0")
    assert stats.deep_text_paragraphs == 2 and stats.flattened_paragraphs == 1


def test_chinese_ordinals_to_latin_target_switch_to_arabic_digits(tmp_path):
    rows = [(0, "第一条内容"), (1, "细则")]
    doc = _numbered_doc(rows, texts=["第%1条", "%1.%2"], fmt0="chineseCounting")
    source = tmp_path / "zh.docx"
    doc.save(source)
    out = write_bilingual_docx(
        source_path=source,
        output_dir=tmp_path / "out",
        translations={"第一条内容": "Content", "细则": "Rules"},
        target_lang="en",
        source_lang="zh",
        keep_numbering=True,
        numbering_templates={"第%1条": "Article %1"},
    )
    shadow = _shadow_abstract(Document(str(out)))
    translation_level = next(lvl for lvl in shadow.findall(qn("w:lvl")) if lvl.get(qn("w:ilvl")) == "1")
    assert translation_level.find(qn("w:lvlText")).get(qn("w:val")) == "Article %1"
    assert translation_level.find(qn("w:isLgl")) is not None


def test_style_numbered_paragraph_gets_shadow_numbering(tmp_path):
    rows = [(0, "Objet"), (1, "Le prix est ferme.")]
    out, _stats, _ = _write(tmp_path, _numbered_doc(rows, style=True), _translations(rows))
    first, translation = out.paragraphs[:2]
    assert _num(first)[1] == "0" and _num(first)[0] != "1"
    assert _num(translation) == (_num(first)[0], "1")


def test_list_shared_with_protected_cover_is_flattened_as_before(tmp_path):
    doc = _numbered_doc([(0, "Couverture")])
    doc.add_paragraph("第一章 工程概况")
    body = doc.add_paragraph("Objet")
    _set_num(body, "1", 0)
    out, stats, prepared = _write(tmp_path, doc, {"Objet": "标的"}, protect=True)
    texts = [p.text for p in out.paragraphs]
    assert texts[0] == "Couverture" and _num(out.paragraphs[0]) == ("1", "0")
    assert "Article 2\tObjet" in texts
    assert prepared.stats.labels_prepended == 1
    assert stats.kept_paragraphs == 0


def test_table_cells_follow_numbering(tmp_path):
    doc = _numbered_doc([(0, "Objet")])
    table = doc.add_table(rows=1, cols=2)
    single = table.cell(0, 0).paragraphs[0]
    single.text = "Délais"
    _set_num(single, "1", 1)
    multi = table.cell(0, 1)
    multi.paragraphs[0].text = "Le prix est ferme."
    _set_num(multi.paragraphs[0], "1", 1)
    second = multi.add_paragraph("Livraison sous 90 jours.")
    _set_num(second, "1", 1)
    translations = {
        "Objet": "标的",
        "Délais": "工期",
        "Le prix est ferme.\nLivraison sous 90 jours.": "价格固定。\n90 天内交货。",
    }
    out, _stats, _ = _write(tmp_path, doc, translations)
    cell_single, cell_multi = out.tables[0].rows[0].cells
    source, translation = cell_single.paragraphs
    assert _num(translation) == (_num(source)[0], "3")
    assert cell_multi.paragraphs[-1].text == "1.2\t价格固定。\n1.3\t90 天内交货。"


def test_resume_context_reads_existing_shadow_lists(tmp_path):
    rows = _deep_rows(5)
    out, _stats, _ = _write(tmp_path, _numbered_doc(rows), _translations(rows))
    out.save(tmp_path / "again.docx")
    reloaded = Document(str(tmp_path / "again.docx"))
    first = reloaded.paragraphs[0]
    spec = translation_numbering_for(first)
    assert spec is not None and spec.num_id == _num(first)[0] and spec.ilvl == 1
    fifth = next(p for p in reloaded.paragraphs if p.text == "Niveau 5")
    spec = translation_numbering_for(fifth)
    assert spec is not None and spec.num_id is None and spec.label == "2.1.1.1.1"


def test_templates_collected_once_and_validated():
    doc = _numbered_doc(_deep_rows(2))
    assert collect_numbering_templates(doc) == ["Article %1"]
    assert valid_template_translation("Article %1", "第%1条")
    assert not valid_template_translation("Article %1", "第1条")
    assert not valid_template_translation("Section %1.%2", "第%1节")

    class Engine:
        def translate_batch(self, texts, target_lang, system_prompt, source_lang="auto"):
            assert "%1" in system_prompt
            return {"Article %1": "第%1条", "Section %1.%2": "第1.2节"}

    result = translate_numbering_templates(Engine(), ["Article %1", "Section %1.%2", "%1.%2"], "zh", "fr")
    assert result == {"Article %1": "第%1条"}


def test_numbering_record_notice_only_for_bilingual_deep_levels():
    from core.word_numbering import NumberingWriteStats
    from core.word_task_runner import _numbering_record

    deep = NumberingWriteStats(kept_paragraphs=3, deep_text_paragraphs=2, deepest_level=5)
    assert _numbering_record(deep, translation_only=False)["notice"] == DEEP_LEVEL_NOTICE
    assert "notice" not in _numbering_record(deep, translation_only=True)
    assert "notice" not in _numbering_record(NumberingWriteStats(kept_paragraphs=3), translation_only=False)
    assert _numbering_record(None, translation_only=False) == {}


def test_word_task_keeps_numbering_end_to_end(tmp_path):
    """整条流程（假模型）：编号不进正文、格式单独翻一次、双语成品带影子级别、结果里有提醒。"""
    from core.task_runner import LogMsg
    from core.word_document import WordFileItem
    from core.word_task_runner import WordTaskRunner
    from settings import AppSettings
    from tests.test_word_resume import WordResumeTests

    rows = _deep_rows(5)
    path = tmp_path / "contrat.docx"
    _numbered_doc(rows).save(path)
    sent: list[list[str]] = []

    class Engine:
        engine_name = "fake/numbering"

        def translate_batch(self, texts, target_lang, system_prompt, source_lang="auto"):
            sent.append(list(texts))
            table = {**_translations(rows), "Article %1": "第%1条"}
            return {text: table.get(text, text) for text in texts}

    settings = pin_task_folder(AppSettings(source_lang="fr", target_lang="zh"))
    settings.rate.word.request_retry = 0
    runner = WordTaskRunner(
        [WordFileItem(path=path, name=path.name, size_kb=1.0)], settings, source_root=tmp_path, source_lang="fr"
    )
    with ExitStack() as stack:
        WordResumeTests._runner_patches(None, stack, root=tmp_path)
        stack.enter_context(patch("core.word_task_runner.build_engine", return_value=Engine()))
        stack.enter_context(patch("core.word_task_runner.tm_manager.lookup_batch", return_value={}))
        runner._run()
    messages = list(runner._queue.queue)
    flat = [text for batch in sent for text in batch]
    assert "Objet" in flat and not any(text.startswith("Article 1") for text in flat)
    assert flat.count("Article %1") == 1
    outputs = list((tmp_path / "out").rglob("*.docx"))
    assert len(outputs) == 1
    out = Document(str(outputs[0]))
    assert _shadow_abstract(out) is not None
    assert [p.text for p in out.paragraphs[:2]] == ["Objet", "标的"]
    assert _num(out.paragraphs[1])[1] == "1"
    logs = [m.message for m in messages if isinstance(m, LogMsg)]
    assert any(DEEP_LEVEL_NOTICE in line for line in logs)


def test_front_matter_boundary_sees_automatic_chapter_numbers():
    """章节号保留为自动编号后不在文字里：「保护封面和目录」仍要按「第一章 工程概况」认出正文起点。"""
    from core.word_document import find_word_front_matter_boundary

    doc = _numbered_doc([], texts=["第%1章", "%1.%2"], fmt0="chineseCounting")
    cover = doc.add_paragraph("项目封面")
    chapter = doc.add_paragraph("工程概况")
    _set_num(chapter, "1", 0)
    doc.add_paragraph("正文内容。")
    boundary = find_word_front_matter_boundary(doc)
    assert boundary.body_start_index == 1
    assert boundary.heading_text == "第一章 工程概况"
    assert cover.text == "项目封面"
