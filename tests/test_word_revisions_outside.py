"""「修订一起翻译」：页眉页脚、文本框、脚注里含修订的段落也按修改前、修改后两句整句翻，写回时带修订标记。"""
from __future__ import annotations

from pathlib import Path

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from core.word_coverage import build_word_coverage_plan, write_untranslated_docx
from core.word_document import (
    OutsideRevisions,
    build_word_parse_facts,
    extract_word_header_footer_segments,
    extract_word_segments,
    extract_word_story_segments,
    word_segments_from_facts,
    write_bilingual_docx,
)
from core.word_embedded_text import _paragraph_metrics
from tests.test_word_embedded_text import _notes_part, _textbox_paragraph

LANGS = {"target_lang": "fr", "source_lang": "zh"}
BEFORE, AFTER = "技术规格书第一版", "技术规格书第二版"
NEW = "仅供内部使用"
TRANSLATIONS = {
    BEFORE: "Cahier technique, version un", AFTER: "Cahier technique, version deux", NEW: "Usage interne uniquement",
    "正文第一段内容。": "Premier paragraphe.", "正文原文": "Texte du corps",
}
PLACES = ["header", "footnote", "textbox"]


def _mark(kind: str, text: str) -> str:
    tag = "w:delText" if kind == "del" else "w:t"
    return f'<w:{kind} w:id="7" w:author="A" w:date="2026-01-01T00:00:00Z"><w:r><{tag}>{text}</{tag}></w:r></w:{kind}>'


def _revised(paragraph) -> None:
    """技术规格书第[一 删][二 增]版。"""
    for run in paragraph.findall(qn("w:r")):
        if run.find(qn("w:t")) is not None:
            paragraph.remove(run)
    holder = parse_xml(
        f'<w:p {nsdecls("w")}><w:r><w:t>技术规格书第</w:t></w:r>{_mark("del", "一")}{_mark("ins", "二")}<w:r><w:t>版</w:t></w:r></w:p>'
    )
    for child in list(holder):
        paragraph.append(child)


def _source(tmp_path: Path, place: str) -> Path:
    doc = Document()
    doc.add_paragraph("正文第一段内容。")
    if place == "header":
        _revised(doc.sections[0].header.paragraphs[0]._p)
        doc.sections[0].footer.paragraphs[0]._p.append(
            parse_xml(f'<w:x {nsdecls("w")}>{_mark("ins", NEW)}</w:x>')[0]
        )
    elif place == "textbox":
        doc.paragraphs[0]._p.addnext(parse_xml(_textbox_paragraph(["占位"], cx=1440000, cy=360000)))
        for box in doc.element.body.iter(qn("w:txbxContent")):
            _revised(box.find(qn("w:p")))
    else:
        _notes_part(doc, **NOTE)
        part = next(part for part in doc.part.package.iter_parts() if str(part.partname) == "/word/footnotes.xml")
        root = parse_xml(part.blob)
        _revised([p for p in root.iter(qn("w:p")) if "占位" in "".join(p.itertext())][0])
        from lxml import etree

        part._blob = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    path = tmp_path / f"{place}.docx"
    doc.save(str(path))
    return path


NOTE = {
    "name": "footnotes", "tag": "footnote", "ref_tag": "footnoteRef", "text": "占位",
    "rel_type": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes",
    "content_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
}


def _roots(path: Path, place: str) -> list:
    doc = Document(str(path))
    if place == "header":
        return [doc.sections[0].header._element, doc.sections[0].footer._element]
    if place == "textbox":
        return [next(doc.element.body.iter(qn("w:txbxContent")))]
    part = next(part for part in doc.part.package.iter_parts() if str(part.partname) == "/word/footnotes.xml")
    return [parse_xml(part.blob)]


def _texts(path: Path, place: str) -> tuple[str, str]:
    """(全部拒绝, 全部接受) 修订后的文字。"""
    def read(skip: str) -> str:
        return "|".join(
            "".join(
                node.text or "" for node in p.iter(qn("w:t"), qn("w:delText"))
                if not any(parent.tag == qn(skip) for parent in node.iterancestors())
            )
            for root in _roots(path, place) for p in root.iter(qn("w:p"))
        )
    return read("w:ins"), read("w:del")


def _write(path: Path, *, mode: str = "translate", only: bool = False) -> Path:
    return Path(write_bilingual_docx(
        source_path=str(path), output_dir=str(path.parent), output_name=f"out-{only}.docx", translations=TRANSLATIONS,
        translate_headers_footers=True, output_translation_only=only, revision_mode=mode, **LANGS,
    ))


@pytest.mark.parametrize("place", PLACES)
def test_both_versions_are_sent_whole(tmp_path: Path, place: str) -> None:
    path = _source(tmp_path, place)
    options = {"revision_mode": "translate", **LANGS}
    direct = [s.source for s in extract_word_segments(path, include_headers_footers=True, **options)]
    facts = build_word_parse_facts(path, revision_mode="translate")
    cached = [s.source for s in word_segments_from_facts(facts, include_headers_footers=True, **options)]
    expected = {"正文第一段内容。", BEFORE, AFTER} | {"header": {NEW}, "textbox": {"正文原文"}}.get(place, set())
    assert set(direct) == set(cached) == expected
    if place == "header":  # 页眉页脚不翻时不送
        assert {s.source for s in word_segments_from_facts(facts, **options)} == {"正文第一段内容。"}
        assert [s.source for s in extract_word_segments(path, **options)] == ["正文第一段内容。"]
        assert extract_word_header_footer_segments(path, **options) == []


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("only", [False, True])
def test_translation_keeps_the_revision_marks(tmp_path: Path, place: str, only: bool) -> None:
    rejected, accepted = _texts(_write(_source(tmp_path, place), only=only), place)
    assert TRANSLATIONS[BEFORE] in rejected and TRANSLATIONS[AFTER] not in rejected
    assert TRANSLATIONS[AFTER] in accepted and TRANSLATIONS[BEFORE] not in accepted
    assert (BEFORE in rejected, AFTER in accepted) == (not only, not only)
    if place == "header":
        assert TRANSLATIONS[NEW] in accepted and TRANSLATIONS[NEW] not in rejected


@pytest.mark.parametrize("place", PLACES)
def test_continuing_does_not_write_twice(tmp_path: Path, place: str) -> None:
    first = _write(_source(tmp_path, place))
    left = extract_word_story_segments(first, revision_mode="translate", include_headers_footers=True, **LANGS)
    assert [s.source for s in left] == []
    again = write_untranslated_docx(
        source_path=str(first), output_dir=str(tmp_path), output_name="again.docx", translations=TRANSLATIONS,
        plan=build_word_coverage_plan(first, revision_mode="translate", **LANGS),
        translate_headers_footers=True, revision_mode="translate", **LANGS,
    )
    assert _texts(Path(again), place) == _texts(first, place)


@pytest.mark.parametrize("place", PLACES)
def test_skipping_leaves_the_marks_alone(tmp_path: Path, place: str) -> None:
    path = _source(tmp_path, place)
    before = [sum(1 for _ in root.iter(qn("w:ins"), qn("w:del"))) for root in _roots(path, place)]
    out = _write(path, mode="skip")
    assert [sum(1 for _ in root.iter(qn("w:ins"), qn("w:del"))) for root in _roots(out, place)] == before


def test_note_revisions_are_counted_when_scanning(tmp_path: Path) -> None:
    count = {place: build_word_parse_facts(_source(tmp_path, place))["scan_stats"]["tracked_change_count"] for place in PLACES}
    assert count == {"header": 0, "footnote": 2, "textbox": 2}


def test_small_textbox_shrinks_the_revised_translation(tmp_path: Path) -> None:
    box = _roots(_write(_source(tmp_path, "textbox")), "textbox")[0]
    sizes = {int(size.get(qn("w:val"))) for size in box.iter(qn("w:sz"))}
    assert sizes and max(sizes) < 22


def _header_document(tmp_path: Path, content: str) -> Path:
    doc = Document()
    paragraph = doc.sections[0].header.paragraphs[0]._p
    for child in list(parse_xml(f'<w:p {nsdecls("w")}>{content}</w:p>')):
        paragraph.append(child)
    doc.save(str(tmp_path / "h.docx"))
    return tmp_path / "h.docx"


def test_a_deleted_header_is_not_translated_again(tmp_path: Path) -> None:
    first = _write(_header_document(tmp_path, _mark("del", NEW)))
    assert _texts(first, "header")[0].startswith(f"{NEW} / {TRANSLATIONS[NEW]}")
    assert extract_word_story_segments(first, revision_mode="translate", include_headers_footers=True, **LANGS) == []


def test_a_filled_control_in_a_note_survives(tmp_path: Path) -> None:
    path = _source(tmp_path, "footnote")
    doc = Document(str(path))
    part = next(part for part in doc.part.package.iter_parts() if str(part.partname) == "/word/footnotes.xml")
    control = "<w:p><w:r><w:t>日期</w:t></w:r><w:sdt><w:sdtPr><w:date/></w:sdtPr><w:sdtContent><w:r><w:t>2026</w:t></w:r></w:sdtContent></w:sdt></w:p>"
    part._blob = part.blob.replace(b"</w:footnote></w:footnotes>", control.encode() + b"</w:footnote></w:footnotes>")
    doc.save(str(path))
    assert len(list(_roots(_write(path), "footnote")[0].iter(qn("w:sdt")))) == 1


def test_a_box_with_plain_and_revised_text_shrinks_once(tmp_path: Path) -> None:
    path = _source(tmp_path, "textbox")
    doc = Document(str(path))
    for box in doc.element.body.iter(qn("w:txbxContent")):
        box.append(parse_xml(f'<w:p {nsdecls("w")}><w:r><w:rPr><w:sz w:val="22"/></w:rPr><w:t>{NEW}</w:t></w:r></w:p>'))
    doc.save(str(path))
    sizes = [int(size.get(qn("w:val"))) for size in _roots(_write(path), "textbox")[0].iter(qn("w:sz"))]
    assert min(sizes) >= 13  # 11 磅缩到六成为止


@pytest.mark.parametrize("holder", ["w:x", "w:hyperlink"])
def test_moved_text_counts_when_a_box_is_measured(holder: str) -> None:
    paragraph = Document().add_paragraph("甲\n乙")
    moved = parse_xml(f'<{holder} {nsdecls("w")}>{_mark("moveTo", AFTER)}</{holder}>')
    paragraph._p.append(moved[0] if holder == "w:x" else moved)
    assert _paragraph_metrics(paragraph).text == "甲\n乙" + AFTER


def test_a_revised_paragraph_mark_does_not_change_the_measured_text() -> None:
    paragraph = Document().add_paragraph("甲\n乙\t丙")
    mark = f'<w:pPr {nsdecls("w")}><w:rPr><w:ins w:id="7" w:author="A"/></w:rPr></w:pPr>'
    paragraph._p.insert(0, parse_xml(mark))
    assert _paragraph_metrics(paragraph).text == paragraph.text == "甲\n乙\t丙"


@pytest.mark.parametrize("place", ["header", "footnote"])
def test_moved_text_is_written_once(tmp_path: Path, place: str) -> None:
    if place == "header":
        path = _header_document(tmp_path, _mark("moveTo", NEW))
    else:
        path = _source(tmp_path, place)
        doc = Document(str(path))
        part = next(part for part in doc.part.package.iter_parts() if str(part.partname) == "/word/footnotes.xml")
        moved = f'<w:p>{_mark("moveTo", NEW)}</w:p></w:footnote></w:footnotes>'
        part._blob = part.blob.replace(b"</w:footnote></w:footnotes>", moved.encode())
        doc.save(str(path))
    first = _write(path)
    again = write_untranslated_docx(
        source_path=str(first), output_dir=str(tmp_path), output_name="again.docx", translations=TRANSLATIONS,
        plan=build_word_coverage_plan(first, revision_mode="translate", **LANGS),
        translate_headers_footers=True, revision_mode="translate", **LANGS,
    )
    text = "".join(node.text or "" for root in _roots(Path(again), place) for node in root.iter(qn("w:t")))
    assert text.count(TRANSLATIONS[NEW]) == 1


@pytest.mark.parametrize("only", [True, False])
def test_regular_writing_does_not_shift_the_revised_paragraphs(tmp_path: Path, monkeypatch, only: bool) -> None:
    """补译按序号记着「哪几段修订译过了」：普通译文写进去以后，含修订的段落还是那几段、顺序不变。"""
    from lxml import etree

    def surround(root) -> None:
        for revised in [p for p in root.iter(qn("w:p")) if p.find(qn("w:del")) is not None]:
            for add in (revised.addprevious, revised.addnext):
                add(parse_xml(f'<w:p {nsdecls("w")}><w:r><w:t>正文原文</w:t></w:r></w:p>'))

    path = _source(tmp_path, "footnote")
    doc = Document(str(path))
    _revised(doc.sections[0].header.paragraphs[0]._p)
    doc.paragraphs[0]._p.addnext(parse_xml(_textbox_paragraph(["占位"], cx=2880000, cy=2880000)))
    for box in doc.element.body.iter(qn("w:txbxContent")):
        _revised(box.find(qn("w:p")))
    surround(doc.element.body)
    surround(doc.sections[0].header._element)
    part = next(part for part in doc.part.package.iter_parts() if str(part.partname) == "/word/footnotes.xml")
    root = parse_xml(part.blob)
    surround(root)
    part._blob = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    doc.save(str(path))

    loads = []
    load = OutsideRevisions.load.__func__

    def spy(cls, *args, **kwargs):
        result = load(cls, *args, **kwargs)
        loads.append([(unit.before, unit.after, unit.label) for unit in result.units])
        return result

    plan = build_word_coverage_plan(path, revision_mode="translate", **LANGS)
    monkeypatch.setattr(OutsideRevisions, "load", classmethod(spy))
    out = Path(write_untranslated_docx(
        source_path=str(path), output_dir=str(tmp_path), output_name="again.docx", translations=TRANSLATIONS, plan=plan,
        translate_headers_footers=True, output_translation_only=only, revision_mode="translate", **LANGS,
    ))
    assert len(loads) == 2 and len(loads[0]) == 3
    assert loads[0] == loads[1]
    for place in PLACES:
        rejected, accepted = _texts(out, place)
        assert accepted.count(TRANSLATIONS[AFTER]) == rejected.count(TRANSLATIONS[BEFORE]) == 1, accepted
        assert accepted.count("Texte du corps") == 2, accepted
        assert (AFTER in accepted) is not only, accepted
