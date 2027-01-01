"""PPT: sentences with a formula are translated around it, list numbers keep the
author's restarts, and a character XML cannot hold does not cost the whole file."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from lxml import etree

from core.pptx_text import NS_A, REASON_FORMULA_MOVED, Translation, _freeze_numbering, extract_units, write_file

FIXTURES = Path(__file__).parent / "fixtures" / "pptx"
A14 = "http://schemas.microsoft.com/office/drawing/2010/main"
MATH = "http://schemas.openxmlformats.org/officeDocument/2006/math"


def _formula(text: str) -> str:
    return f'<a14:m xmlns:a14="{A14}"><m:oMath xmlns:m="{MATH}"><m:r><m:t>{text}</m:t></m:r></m:oMath></a14:m>'


def _run(text: str, bold: bool = False) -> str:
    return f'<a:r><a:rPr lang="zh-CN"{" b=" + chr(34) + "1" + chr(34) if bold else ""}/><a:t>{text}</a:t></a:r>'


def _deck(path: Path, *paragraphs: str) -> Path:
    """``training.pptx`` with these paragraphs as the body of slide 2."""
    body = "".join(f"<a:p>{paragraph}</a:p>" for paragraph in paragraphs)
    with zipfile.ZipFile(FIXTURES / "training.pptx") as source, zipfile.ZipFile(path, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "ppt/slides/slide2.xml":
                text = data.decode("utf-8")
                start, end = text.rindex("<a:lstStyle/>") + len("<a:lstStyle/>"), text.rindex("</p:txBody>")
                data = (text[:start] + body + text[end:]).encode("utf-8")
            target.writestr(name, data)
    return path


def _body(path: Path) -> list[str]:
    """Slide 2's body, one string a paragraph: formulas as ``[x]``, bold as ``*text*``."""
    with zipfile.ZipFile(path) as package:
        root = etree.fromstring(package.read("ppt/slides/slide2.xml"))
    shown = []
    for paragraph in list(root.iter(f"{{{NS_A}}}txBody", "{http://schemas.openxmlformats.org/presentationml/2006/main}txBody"))[-1]:
        if paragraph.tag != f"{{{NS_A}}}p":
            continue
        parts = []
        for child in paragraph:
            if child.tag == f"{{{A14}}}m":
                parts.append(f"[{''.join(child.itertext())}]")
            elif child.tag == f"{{{NS_A}}}r":
                text = child.findtext(f"{{{NS_A}}}t")
                parts.append(f"*{text}*" if child.find(f"{{{NS_A}}}rPr").get("b") == "1" else text)
        shown.append("".join(parts))
    return shown


def _slide2(source: Path) -> dict:
    return {unit.text: unit for unit in extract_units(source) if unit.id.startswith("ppt/slides/slide2.xml")}


def test_a_sentence_is_translated_around_its_formulas(tmp_path: Path) -> None:
    source = _deck(
        tmp_path / "math.pptx",
        _run("确认作业许可"),
        _run("其中 ") + _formula("x") + _run(" 为长度，") + _formula("F") + _formula("N") + _run("为") + _run("轴力", True) + _run("。"),
        _run("强度按下式计算：") + _formula("σ=N/A"),
        _formula("E=mc"),
    )
    units = _slide2(source)
    middle = units["其中  为长度，为轴力。"]
    assert middle.marked == "其中 <x1/> 为长度，<x2/>为<g1>轴力</g1>。"
    edge = units["强度按下式计算："]
    assert edge.marked == ""
    assert len([unit for unit in units.values() if "#f" in unit.id]) == 2
    translations = {
        units["确认作业许可"].id: Translation("Vérifier le permis"),
        # the settled text has one space where the formula stood between two
        middle.id: Translation(
            "L’effort axial est , où est la longueur.",
            "L’<g1>effort axial</g1> est <x2/>, où <x1/> est la longueur.",
        ),
        edge.id: Translation("La résistance vaut :"),
    }
    result = write_file(source, tmp_path / "out.pptx", translations, target_lang="fr")
    assert _body(tmp_path / "out.pptx") == [
        "Vérifier le permis",
        "L’*effort axial* est [F][N], où [x] est la longueur.",
        "La résistance vaut :[σ=N/A]",
        "[E=mc]",
    ]
    assert [item for item in result.review if item.reason == REASON_FORMULA_MOVED] == []


def test_bilingual_copies_the_formula_into_the_translation(tmp_path: Path) -> None:
    source = _deck(tmp_path / "math.pptx", _run("当 ") + _formula("x") + _run(" 较大时"))
    unit = list(_slide2(source).values())[-1]
    write_file(
        source, tmp_path / "out.pptx", {unit.id: Translation("Si est grand", "Si <x1/> est grand")},
        bilingual=True, target_lang="fr",
    )
    assert _body(tmp_path / "out.pptx") == ["当 [x] 较大时", "Si [x] est grand"]


@pytest.mark.parametrize(
    ("before", "marked", "expected"),
    [
        ("当", "Si<x1/> est grand", "Si [x] est grand"),
        ("当", "当<x1/>较大", "当[x]较大"),
        ("函数 f", "La fonction f<x1/> est grande", "La fonction f[x] est grande"),
    ],
)
def test_a_formula_does_not_stick_to_the_word_before_it(
    tmp_path: Path, before: str, marked: str, expected: str
) -> None:
    source = _deck(tmp_path / "math.pptx", _run(before) + _formula("x") + _run("较大时"))
    unit = list(_slide2(source).values())[-1]
    write_file(source, tmp_path / "out.pptx", {unit.id: Translation(marked.replace("<x1/>", ""), marked)})
    assert _body(tmp_path / "out.pptx") == [expected]


def test_a_formula_without_a_place_goes_last_and_is_listed(tmp_path: Path) -> None:
    source = _deck(tmp_path / "math.pptx", _run("当 ") + _formula("x") + _run(" 较大时"))
    unit = list(_slide2(source).values())[-1]
    result = write_file(source, tmp_path / "out.pptx", {unit.id: Translation("Si max est grand")}, target_lang="fr")
    assert _body(tmp_path / "out.pptx") == ["Si max est grand[x]"]
    assert [(item.unit_id, item.reason) for item in result.review] == [(unit.id, REASON_FORMULA_MOVED)]


@pytest.mark.parametrize(
    ("starts", "expected"),
    [
        ([None, None, None], ["1", "2", "3"]),
        ([3, 3, 3], ["3", "4", "5"]),
        ([1, 2, 3], ["1", "2", "3"]),
        ([None, None, 5, 5], ["1", "2", "5", "6"]),
        ([3, 3, 7], ["3", "4", "7"]),
    ],
)
def test_a_list_restarted_by_the_author_keeps_its_number(starts: list[int | None], expected: list[str]) -> None:
    paragraphs = "".join(
        f'<a:p><a:pPr><a:buAutoNum type="arabicPeriod"{f" startAt={chr(34)}{start}{chr(34)}" if start else ""}/></a:pPr>'
        "<a:r><a:t>项目</a:t></a:r></a:p>"
        for start in starts
    )
    body = etree.fromstring(f'<a:txBody xmlns:a="{NS_A}">{paragraphs}</a:txBody>')
    _freeze_numbering(body)
    assert [item.get("startAt") for item in body.iter(f"{{{NS_A}}}buAutoNum")] == expected


@pytest.mark.parametrize("bilingual", [False, True])
@pytest.mark.parametrize("name", ["training.pptx", "graphics.pptx"])
def test_characters_xml_cannot_hold_are_dropped(tmp_path: Path, name: str, bilingual: bool) -> None:
    units = extract_units(FIXTURES / name)
    translations = {unit.id: Translation(f"FR s\x00e9curit\x0b\ud83d {number}") for number, unit in enumerate(units)}
    out = tmp_path / "out.pptx"
    write_file(FIXTURES / name, out, translations, bilingual=bilingual, target_lang="fr")
    texts = [unit.text for unit in extract_units(out)]
    if not bilingual:
        assert sorted(texts) == sorted(f"FR se9curit {number}" for number in range(len(units)))
    assert any(text.startswith("FR se9curit") for text in texts)


def test_a_translation_of_only_such_characters_keeps_the_source(tmp_path: Path) -> None:
    source = _deck(tmp_path / "one.pptx", _run("设备清单"))
    unit = list(_slide2(source).values())[-1]
    write_file(source, tmp_path / "out.pptx", {unit.id: Translation("\x00\x01")}, target_lang="fr")
    assert _body(tmp_path / "out.pptx") == ["设备清单"]
