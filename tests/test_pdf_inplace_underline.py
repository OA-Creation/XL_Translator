"""原文带下划线的行，原位替换的中文译文不压线（报价单 12-07，开关 pdf_inplace_underline_clear）。"""
from __future__ import annotations

import pytest

fitz = pytest.importorskip("fitz")

from core.formats.pdf.pdf_vector import find_cjk_font, translate_page_inplace  # noqa: E402

UNDERLINE_Y = 125.55


def _source(path):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((421, 124.65), "Fès le, 06 décembre 2026", fontsize=12.6, fontname="tiit")
    page.draw_line((421.01, UNDERLINE_Y), (454.02, UNDERLINE_Y), width=0.5)
    page.draw_line((454.02, UNDERLINE_Y), (539.84, UNDERLINE_Y), width=0.5)
    page.insert_text((60, 300), "Objet : devis de fourniture.", fontsize=11, fontname="tiro")
    doc.save(path)


def _baselines(pdf, text):
    with fitz.open(pdf) as out:
        return [(char["origin"][1], span["size"]) for block in out[0].get_text("rawdict")["blocks"]
                for line in block.get("lines", []) for span in line["spans"] for char in span["chars"]
                if char["c"] in text]


def _run(tmp_path, name):
    _source(tmp_path / f"{name}.pdf")

    def translate(texts, _prompt, **_extra):
        return {t: "菲斯，2026年12月6日" if t.startswith("Fès") else "事由：供货报价。" for t in texts}

    result = translate_page_inplace(tmp_path / f"{name}.pdf", 0, tmp_path / name, translate=translate,
                                    source_lang="fr", target_lang="zh", native_only=True)
    assert result.ok, result
    return _baselines(result.output_pdf, "菲斯年月日"), _baselines(result.output_pdf, "事由供货报价")


@pytest.mark.skipif(not find_cjk_font(), reason="no CJK font on this machine: in place cannot write Chinese")
def test_chinese_on_an_underlined_line_sits_above_the_line(tmp_path, monkeypatch):
    from core.formats.pdf.pdf_vector import underline

    # 对照：不挪（lift 原样返回），就是没有这一步时的位置
    with monkeypatch.context() as m:
        m.setattr(underline, "lift", lambda _row, lines, *_args: lines)
        off_date, off_other = _run(tmp_path, "off")
    on_date, on_other = _run(tmp_path, "on")
    assert off_date and on_date
    base_off, size = off_date[0]
    base_on, _size = on_date[0]
    # 不挪：中文方块字的下边（基线下约 0.12 个字号）压到线上
    assert base_off + 0.12 * size > UNDERLINE_Y - 0.3
    # 挪：往上挪，字底离线顶留出空
    assert base_on < base_off
    assert base_on + 0.12 * size <= UNDERLINE_Y - 0.3 + 0.05, (base_on, size)
    # 没有下划线的行不动
    assert on_other == off_other
