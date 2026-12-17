"""句中公式原样搬过去（core.pdf_vector.inline_math，README 样本论文，2026-12-04）。

以前整句用译文字体重写，「Bi = h_eq H/k」成了「Bi = heqH/k」、「λ_n」成了「λn」，下标、斜体、字母上的点全丢；
带「◦C」「∈」「≈」的整段还因为中文字体没有这几个字整段不翻。现在译文里照抄的公式块贴原文那一小块。
"""
from __future__ import annotations

from pathlib import Path

import pytest

fitz = pytest.importorskip("fitz")

PAPER = Path(__file__).parent / "quality_bench" / "readme_samples" / "paper.pdf"


def _atom(text):
    return {"text": text, "clip": [0, 0, 10, 10], "base": 8, "size": 10}


def test_found_in_any_order_and_not_inside_words():
    from core.formats.pdf.pdf_vector.inline_math import locate

    atoms = [_atom("T(z, t)"), _atom("H"), _atom("c")]
    text = "厚度为 H 的板内温度 T(z,t) 满足，单位 cm，c 为比热"
    found = {text[s:e]: n for s, e, n in locate(text, atoms)}
    # 语序变了也找得到；空格不同照样算；「cm」里的 c 不算
    assert found == {"H": 1, "T(z,t)": 0, "c": 2}


def test_a_dot_written_after_the_letter_still_matches():
    from core.formats.pdf.pdf_vector.inline_math import locate

    text = "其中 Q̇ 为生热速率"
    (s, e, n), = locate(text, [_atom("̇Q")])
    assert text[s:e] == "Q̇" and n == 0


def test_same_formula_twice_takes_two_places():
    from core.formats.pdf.pdf_vector.inline_math import with_slots

    text, slots = with_slots("特征值 λn 满足 λn tan λn = Bi", [_atom("λn"), _atom("λn tan λn = Bi")])
    assert text.count("") + text.count("") == 2 and len(slots) == 2
    assert "λ" not in text


def test_atoms_of_a_line_from_the_paper():
    from core.formats.pdf.pdf_vector import extract

    page = fitz.open(PAPER)[0]
    rows = extract.native_rows(page, 72)
    atoms = {r["source_text"]: [a["text"] for a in r.get("math_atoms", [])] for r in rows}
    line = next(t for t in atoms if t.startswith("With the Biot number"))
    assert atoms[line] == ["Bi = heqH/k", "λn"], atoms[line]
    # 整行公式不在这里（原样留着）
    assert not any(r.get("math_atoms") for r in rows if r["formula"])


def test_formulas_keep_their_glyphs_in_the_output(tmp_path):
    from core.formats.pdf.pdf_vector import find_cjk_font, translate_page_inplace

    if not find_cjk_font():
        pytest.skip("no CJK font on this machine: in place cannot write Chinese")

    def translate(texts, prompt, **_extra):
        out = {}
        for t in texts:
            if t.startswith("With the Biot number"):
                out[t] = "设毕渥数 Bi = heqH/k，特征值 λn 满足 λn tan λn = Bi。环境温度恒定时，式 (1)–(3) 的解为"
            elif t.startswith("where ρ is the density"):
                # 中文字体可能没有「̇」：贴原文的不用它写，整段照样翻
                out[t] = "其中 ρ 为密度，c 为比热，k 为导热系数，̇Q 为单位体积的生热速率。"
            else:
                out[t] = t
        return out

    result = translate_page_inplace(PAPER, 0, tmp_path / "work", translate=translate, source_lang="en",
                                    target_lang="zh", native_only=True)
    assert result.ok, result
    with fitz.open(result.output_pdf) as out:
        page = out[0]
        text = page.get_text()
        assert "毕渥数" in text and "生热速率" in text
        # 下标 eq 是原文的数学字体，不是译文字体写的
        fonts = {span["font"] for block in page.get_text("dict")["blocks"] for line in block.get("lines", [])
                 for span in line["spans"] if span["text"].strip() == "eq"}
        assert fonts and all("CMMI" in f for f in fonts), fonts
        # 贴过去的一块里只有公式：看不见的原文不会藏在译文 PDF 里
        assert "Biot number" not in text
        assert "thermal con" not in text


def test_a_rule_carried_with_its_formula_is_not_misplaced():
    # 「∆T」上的横线跟着公式块贴到了新位置：原处没了不算「横线和字错开了」；原处的线上面挨着的是上一行的字
    from core.formats.pdf.pdf_babeldoc_geometry import _carried

    rule = (100.0, 389.7, 115.8, 390.3)
    sides = ({"t", "h", "e"}, {"∆", "T"})
    glyphs = [((218.0, 380.0, 226.0, 390.0), "∆"), ((226.0, 380.0, 233.0, 390.0), "T")]
    assert _carried(rule, sides, (218.4, 379.2, 233.9, 379.8), glyphs)
    # 下面换成了别的字：不是同一条
    other = [((218.0, 380.0, 226.0, 390.0), "x")]
    assert not _carried(rule, sides, (218.4, 379.2, 233.9, 379.8), other)
    # 长短差太多：不是同一条
    assert not _carried(rule, sides, (218.4, 379.2, 260.0, 379.8), glyphs)


def test_a_single_letter_next_to_latin_words_is_left_alone():
    # 「W/(m K)」里的 K 是单位，不是公式里的 K
    from core.formats.pdf.pdf_vector.inline_math import locate

    assert locate("导热系数 2.6 W/(m K)", [_atom("K")]) == []
    assert locate("温度 K 为", [_atom("K")]) == [(3, 4, 0)]


def test_the_rule_still_in_its_old_place_is_not_carried():
    # 分子挪走了、分母还在，分数线还在原处：不能因为「下面还贴着原来的字」就放过
    from core.formats.pdf.pdf_babeldoc_geometry import misplaced_rules

    src = fitz.open()
    page = src.new_page(width=200, height=200)
    page.insert_text((100, 95), "q", fontsize=10)
    page.draw_line((99, 97.5), (107, 97.5), width=0.4)
    page.insert_text((100, 108), "p", fontsize=10)
    out = fitz.open()
    page2 = out.new_page(width=200, height=200)
    page2.insert_text((40, 95), "q", fontsize=10)
    page2.draw_line((99, 97.5), (107, 97.5), width=0.4)
    page2.insert_text((100, 108), "p", fontsize=10)
    assert misplaced_rules(src[0], out[0])
