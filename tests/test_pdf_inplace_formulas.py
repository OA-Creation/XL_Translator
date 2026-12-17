"""原位替换遇到 LaTeX 论文（README 样本论文第 1 页，2026-12-03）：

- 整行公式在 PDF 里是普通文字，以前整截送去翻译，「cos」成了「余弦」、「exp」成了「指数函数」、
  「T_ad(t) = T_∞」成了「绝热温升Tad(t)=环境温度T∞」。数学字体的字去掉以后没有词的，照原样留着。
- 双栏页的段落译文长了，一路写过栏间空白、写进右栏（右栏的原文已擦掉，看着是空的）。排满一栏的段落
  只长到这一栏的右边。
"""
from __future__ import annotations

import pytest

fitz = pytest.importorskip("fitz")


def _inked(*parts: tuple[str, str]):
    """[(字, 外框, span)]：parts 是 (这几个字, 字体名)。"""
    out = []
    for text, font in parts:
        span = {"font": font, "size": 10.0}
        out.extend((ch, fitz.Rect(0, 0, 1, 1), span) for ch in text if not ch.isspace())
    return out


@pytest.mark.parametrize("parts", [
    # T_ad(t) = T_∞：字母全是 CMMI，括号等号是 CMR
    (("T", "CMMI10"), ("ad", "CMMI7"), ("(", "CMR10"), ("t", "CMMI10"), (")=", "CMR10"), ("T", "CMMI10"),
     ("∞", "CMSY7")),
    # 1 − exp：函数名用正文罗马体
    (("1", "CMR10"), ("−", "CMSY10"), ("exp", "CMR10")),
    # A_n cos(λ_n z / H)，字体带子集前缀
    (("A", "ABCDEF+CMMI10"), ("n", "ABCDEF+CMMI7"), ("cos", "ABCDEF+CMR10")),
    # Word 公式：Cambria Math
    (("x", "Cambria Math"), ("=", "Cambria Math"), ("sin", "Cambria Math")),
    # 单独一截的「exp」「min」（TeX 的罗马体，这一截没有数学字体的字）
    (("exp", "CMR10"),),
    (("min", "ABCDEF+CMR7"),),
])
def test_formula_pieces_are_kept(parts):
    from core.formats.pdf.pdf_vector.extract import _formula_only

    assert _formula_only(_inked(*parts))


@pytest.mark.parametrize("parts", [
    # 夹着行内公式的正文：有词，照常翻译
    (("where ", "NimbusRomNo9L-Regu"), ("ρ", "CMMI10"), (" is the density", "NimbusRomNo9L-Regu")),
    # 没有数学字体的普通文字，哪怕只有 max / min（图纸、表格表头）
    (("max", "Helvetica"),),
    (("Min", "ArialMT"),),
    # Computer Modern 排的正文
    (("Thermal Model", "CMBX12"),),
    (("the series solution", "CMR10"),),
])
def test_text_pieces_are_translated(parts):
    from core.formats.pdf.pdf_vector.extract import _formula_only

    assert not _formula_only(_inked(*parts))


def test_a_formula_row_keeps_its_source():
    from core.formats.pdf.pdf_vector.classify import classify

    row = {"source_text": "Tad(t) = T∞", "origin": "native", "formula": True}
    assert classify(row, 0.45, "en", None, "zh") == ("keep_source", "retained_formula")
    row["formula"] = False
    assert classify(row, 0.45, "en", None, "zh")[0] == "translate"


def test_a_column_paragraph_stays_in_its_column(tmp_path):
    from core.formats.pdf.pdf_vector import find_cjk_font, translate_page_inplace

    if not find_cjk_font():
        pytest.skip("no CJK font on this machine: in place cannot write Chinese")

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    left = ("Mass concrete is defined as any volume of concrete with dimensions large enough to require "
            "measures to cope with the generation of heat and the attendant volume change. In foundations "
            "thicker than about one metre, the core temperature may rise far above the placing temperature.")
    page.insert_textbox(fitz.Rect(50, 100, 280, 200), left, fontsize=9, fontname="helv", align=fitz.TEXT_ALIGN_JUSTIFY)
    # 右栏只有上面一行和下面一段：左栏那段旁边是空的，也不能写过去
    page.insert_textbox(fitz.Rect(310, 60, 545, 75), "Boundary conditions apply at the top surface.",
                        fontsize=9, fontname="helv")
    page.insert_textbox(fitz.Rect(310, 260, 545, 320), "Boundary conditions apply at the top surface. The bottom "
                        "rests on soil and is treated as adiabatic. Heat is lost by convection through the cover.",
                        fontsize=9, fontname="helv")
    doc.save(tmp_path / "source.pdf")

    def translate(texts, prompt, **_extra):
        # 译文比原文长得多，原来会往右长进右栏
        return {t: "大体积混凝土的定义是尺寸足够大、需要采取措施应对水化热和随之而来的体积变化的任何混凝土体积" * 3
                if t.startswith("Mass") else "边界条件" for t in texts}

    result = translate_page_inplace(tmp_path / "source.pdf", 0, tmp_path / "work", translate=translate,
                                    source_lang="en", target_lang="zh", native_only=True)
    assert result.ok, result
    with fitz.open(result.output_pdf) as out:
        chars = [(char["bbox"], char["c"]) for block in out[0].get_text("rawdict")["blocks"]
                 for line in block.get("lines", []) for span in line["spans"] for char in span["chars"]
                 if "一" <= char["c"] <= "鿿" and char["c"] not in "边界条件"]
    assert chars
    # 右栏从 310 起：最多写到栏间空白里，不碰右栏
    assert max(box[2] for box, _c in chars) < 308, max(box[2] for box, _c in chars)


def test_a_formula_line_does_not_join_the_sentence_below():
    # 第 2 页：整行公式「∆σ(z, ti) = Kr E(ti) αT」和下面「where αT is the coefficient …」并成一段，整段跟着
    # 公式原样留下，那段话没翻（行的位置、字体照样本论文第 2 页）
    from core.formats.pdf.pdf_vector.extract import group_paragraphs

    def row(text, box, families, formula):
        return {"origin": "native", "source_text": text, "display_box": box, "display_rotation": 0,
                "font_size_pt": 9.96, "font_families": families, "ocr_score": None, "source_passes": ["native"],
                "formula": formula, "color": [0, 0, 0]}

    rows = [row("∆σ(z, ti) = Kr E(ti) αT", [59.3, 357.0, 161.0, 367.8], ["cmmi10", "cmmi7", "cmr10"], True),
            row("where αT is the coefficient of thermal expansion, ν the Pois-", [54.0, 378.5, 301.0, 389.3],
                ["cmmi10", "cmmi7", "nimbusromno9l"], False),
            row("son's ratio, ∆T the mean temperature change over the section", [54.0, 390.4, 301.0, 400.6],
                ["cmmi10", "cmr10", "nimbusromno9l"], False)]
    grouped = {r["source_text"]: r.get("formula") for r in group_paragraphs(rows, [], [])}
    assert grouped.get("∆σ(z, ti) = Kr E(ti) αT") is True, grouped
    assert any(text.startswith("where") and not formula for text, formula in grouped.items()), grouped



def _word_pieces(words, y, size=10.0, font="NimbusRomNo9L-Regu"):
    """[(字, 外框, span)] 一截一个词，词的位置照 words 里的 (x0, 词)。"""
    span = {"font": font, "size": size, "color": 0}
    pieces = []
    for x0, word in words:
        piece = [(ch, fitz.Rect(x0 + 5 * n, y, x0 + 5 * (n + 1), y + size), span) for n, ch in enumerate(word)]
        pieces.append((piece, 0, 1.0, 0.0))
    return pieces


def test_a_justified_line_stored_word_by_word_is_one_line():
    # 第 2 页「where E_a is the apparent activation energy, R =」：LaTeX 撑开了词距，PDF 里一个词一截，
    # 「is」原样留着、其余一个词一个词分开翻。排满这一栏（两头和别的整行对齐）的才接回一行
    from core.formats.pdf.pdf_vector.extract import _join_spread_lines

    full_lines = [p for y in (100, 112) for p in _word_pieces([(54, "x" * 49)], y)]  # 54–299 的整行
    spread = _word_pieces([(54, "where"), (88, "the"), (111, "apparent"), (159, "activation"),
                           (217, "energy,"), (260, "and"), (284, "the")], 124)
    out = _join_spread_lines(full_lines + spread, drawings=[])
    texts = ["".join(c for c, _b, _s in piece) for piece, *_ in out]
    assert "where the apparent activation energy, and the" in texts, texts
    # 表格一行：两头没和整行对齐，各格照旧分开
    cells = _word_pieces([(54, "Cement"), (120, "content"), (190, "kg")], 140)
    out = _join_spread_lines(full_lines + cells, drawings=[])
    assert len(out) == len(full_lines) + 3
