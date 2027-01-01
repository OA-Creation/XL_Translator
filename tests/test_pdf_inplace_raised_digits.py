"""原位替换：上标编号、次方、分数不能和前面的数连成另一个数（48¹ → 481，10⁵ → 105，1½ → 11⁄2）。"""
from __future__ import annotations

import pytest

fitz = pytest.importorskip("fitz")

from core.formats.pdf.pdf_vector import extract, find_cjk_font, fonts, translate_page_inplace  # noqa: E402
from core.formats.pdf.pdf_vector.common import norm_text, numbers  # noqa: E402

ZH = {"Contract signed in 2023¹² by both parties": "双方于2023年¹²签订合同", "Load of 10⁵ N on the slab": "楼板荷载10⁵ N",
      "Pipe diameter 1½ inch": "管径1½英寸"}


def _line(page, y: float, *parts: tuple[str, float, float]) -> None:
    x = 72.0
    for text, size, rise in parts:
        page.insert_text((x, y - rise), text, fontsize=size)
        x += fitz.get_text_length(text, fontsize=size)


def _rows(tmp_path, *lines) -> list[str]:
    doc = fitz.open()
    page = doc.new_page()
    for index, parts in enumerate(lines):
        _line(page, 100 + 40 * index, *parts)
    path = tmp_path / "rows.pdf"
    doc.save(path)
    return [row["source_text"] for row in extract.run(path, tmp_path / "rows", 200, "eng", (0,), 1, None)["rows"]]


@pytest.mark.skipif(not find_cjk_font(), reason="no CJK font on this machine")
@pytest.mark.parametrize("rotation", [0, 90])
def test_raised_digits_stay_apart_from_the_number_before(tmp_path, rotation):
    doc = fitz.open()
    page = doc.new_page()
    _line(page, 100, ("Contract signed in 2023", 12, 0), ("12", 7, 5), (" by both parties", 12, 0))
    _line(page, 140, ("Load of 10", 12, 0), ("5", 7, 5), (" N on the slab", 12, 0))
    _line(page, 180, ("Pipe diameter 1½ inch", 12, 0))
    page.set_rotation(rotation)
    source = tmp_path / "page.pdf"
    doc.save(source)
    seen: list[str] = []

    def translate(texts, _prompt, **_extra):
        seen.extend(texts)
        return {text: ZH.get(text, "没认出") for text in texts}

    result = translate_page_inplace(source, 0, tmp_path / "work", translate=translate, source_lang="en",
                                    target_lang="zh", native_only=True)
    assert set(seen) == set(ZH)
    assert (result.written, result.review) == (3, 0)
    with fitz.open(result.output_pdf) as out:
        text = norm_text(out[0].get_text())
    assert "管径1½英寸" in text
    # 再读一遍译文，次方仍和前面的数分开（字体里没有「⁵」时是缩小抬高的「5」）
    again = extract.run(result.output_pdf, tmp_path / "again", 200, "eng", (0,), 1, None)["rows"]
    assert "楼板荷载10⁵ N" in [row["source_text"] for row in again]


def test_only_digits_raised_next_to_a_number_change(tmp_path):
    texts = _rows(tmp_path, [("Revenue was 48", 12, 0), ("1,3", 7, 5), (" million", 12, 0)],
                  [("Shaft 50", 12, 0), ("+0.2", 7, 5), (" mm wide", 12, 0)],
                  [("Floor area 120 m", 12, 0), ("2", 7, 5), (" in total", 12, 0)],
                  [("Water H", 12, 0), ("2", 7, -2), ("O level 3", 12, 0), ("2", 7, -2), (" here", 12, 0)],
                  [("About 10", 12, 0), ("-3", 7, 5), (" bar", 12, 0)],
                  [("Torque 48", 12, 0), ("1)", 7, 5), (" in service", 12, 0)],
                  [("Torque 36", 12, 0), ("1, 2", 7, 5), (" in service", 12, 0)])
    assert texts == ["Revenue was 48¹,³ million", "Shaft 50+0.2 mm wide", "Floor area 120 m2 in total",
                     "Water H2O level 32 here", "About 10⁻³ bar", "Torque 48¹) in service", "Torque 36¹, 2 in service"]


def test_numbers_with_marks_are_two_numbers():
    assert norm_text("Ｗ 48¹  1½ 120 m²") == "W 48¹ 1½ 120 m2"
    assert numbers("48¹") == ["48", "1"]
    assert numbers("48,¹ 3") == ["48", "1", "3"]
    assert numbers("m²") == ["2"] == numbers("m2")


def test_a_font_without_raised_digits_writes_small_digits(monkeypatch):
    class Plain:
        def has_glyph(self, code):
            return 0 if chr(code) in "⁵⁻" else 1

        def text_length(self, text, fontsize=11):
            return len(text) * fontsize

    chosen = fonts.FontSet(forced=__file__)
    monkeypatch.setattr(chosen, "_font", lambda path: chosen._fonts.setdefault(path, Plain()))
    font = chosen.pick("荷载10⁻⁵").font
    assert fonts.text_runs(font, "荷载10⁻⁵ N") == [("荷载10", 1.0, 0.0), ("-5", 0.6, 0.35), (" N", 1.0, 0.0)]
    assert font.text_length("10⁵", fontsize=10) == pytest.approx(26)
