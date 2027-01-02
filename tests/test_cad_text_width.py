"""图纸文字的宽度估算：算窄了，译文会压到旁边的原文上。"""
from __future__ import annotations

import pytest

import core.formats.cad.cad_translation as ct
from core.formats.cad.cad_geometry import estimate_text_width, read_style_fonts
from tests.test_cad_layout_core import _pairs_to_dxf, bench, layout_on  # noqa: F401


def _styles(font: str) -> tuple[tuple[int, object], ...]:
    return (
        (0, "SECTION"), (2, "TABLES"), (0, "TABLE"), (2, "STYLE"), (5, "3"), (70, 1),
        (0, "STYLE"), (5, "11"), (2, "NOTE"), (70, 0), (40, 0.0), (41, 1.0), (3, font),
        (0, "ENDTAB"), (0, "ENDSEC"),
    )


@pytest.mark.parametrize(("font", "kind"), [
    ("txt.shx", "hershey"), ("txt", "hershey"), ("monotxt.shx", "hershey"), ("GOST2.304.shx", "hershey"),
    ("C:\\Fonts\\CS_Gost2304.shx", "hershey"), ("romand.shx", "hershey"), ("simplex.shx", "hershey"),
    ("gbenor.shx", "shx"), ("txtcn.shx", "shx"), ("arial.ttf", "ttf"), ("GOST_A.ttf", "ttf"),
])
def test_font_kind_of_a_style(font, kind):
    assert read_style_fonts(ct._parse_dxf(_pairs_to_dxf(*_styles(font)))) == {"NOTE": kind}


# 期望值是 Arial 字体文件里的字宽之和 ÷ 大写字母高（AutoCAD 的字高）。
@pytest.mark.parametrize(("text", "ems"), [
    ("ROOM FINISH", 9.31), ("Ground floor", 7.76), ("Étage 2", 4.81), ("Общие указания", 10.79),
])
def test_truetype_width_is_close_to_the_real_font(text, ems):
    assert estimate_text_width(text, 2.0, 0.9, "ttf") == pytest.approx(ems * 2.0 * 0.9, rel=0.12)


def test_chinese_and_combining_marks():
    assert estimate_text_width("设备间", 2.0, 1.0, "ttf") == pytest.approx(6.0)
    assert estimate_text_width("E\u0301tage", 2.0, 1.0, "ttf") == pytest.approx(estimate_text_width("Étage", 2.0, 1.0, "ttf"))


def test_translation_beside_a_truetype_note_starts_after_its_real_end(tmp_path, layout_on):  # noqa: F811
    source = "WARM WATER MAIN AND DRAIN ROOM"
    real_end = 24.5 * 3.5  # Arial 字宽之和是 26.5 个字高，窄一些的字体约 24.5

    def line(handle: str, y: float, text: str):
        return (
            (0, "TEXT"), (5, handle), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
            (10, 0.0), (20, y), (30, 0.0), (40, 3.5), (1, text), (7, "NOTE"),
        )

    # 上下都有字，译文只能写在右边。
    rows = [line(f"6{n}", 20.0 + n * 4.5, source if n == 3 else "100-200-300-400-500-600") for n in range(7)]
    src, out = tmp_path / "src.dxf", tmp_path / "out.dxf"
    src.write_text(_pairs_to_dxf(
        (0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1032"), (9, "$HANDSEED"), (5, "FFFF"), (0, "ENDSEC"),
        *_styles("arial.ttf"), (0, "SECTION"), (2, "ENTITIES"), *(pair for row in rows for pair in row),
        (0, "ENDSEC"), (0, "EOF"),
    ), encoding="utf-8")
    bench.translate_with_fake_model(src, out, source_lang="en", target_lang="zh", display_mode="source_first")
    known = {item.handle for item in bench.load_drawing(src).texts}
    added = [t for t in bench.load_drawing(out).texts if t.handle not in known]
    assert added
    beside = [t for t in added if t.box[0] > 0.3 * real_end]
    assert beside and all(t.box[0] >= real_end for t in beside)
