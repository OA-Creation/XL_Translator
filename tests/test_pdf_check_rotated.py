"""段落重排检查：竖排/旋转的原文行原样留在译文里算漏翻（反馈 #43，开关 pdf_check_rotated_untranslated）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from core.internal_switches import PDF_CHECK_ROTATED_MIXED, PDF_CHECK_ROTATED_UNTRANSLATED, env_name

fitz = pytest.importorskip("fitz")

BODY = "Payment shall be made within thirty days of the invoice date."
BODY_ZH = "应在发票日期起三十天内付款。"
SIDE = "Certified true copy of the commercial invoice"
SIDE_ZH = "商业发票核证副本"
ARXIV = "arXiv:2301.00001v1 [cs.CL] 1 Jan 2023"
# 反馈 #43 那种 mPDF 发票侧边：阿拉伯文呈现形式（FE70–FEFF）为主，几个短词
ARABIC_SIDE = "\ufe8e\ufe97\ufeee\ufeae\ufe93 \ufe97\ufe9f\ufe8e\ufead\ufef3\ufe94 \u0645\u0635\u062f\u0642\u0629 \u0623\u0635\u0644\u064a\u0629"
_ARABIC_FONTS = [Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
                 Path("/Library/Fonts/Arial Unicode.ttf"), Path("C:/Windows/Fonts/arial.ttf")]


def _pdf(path: Path, body: str, side: str) -> Path:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    cjk = any("一" <= ch <= "鿿" for ch in body)
    page.insert_text((72, 100), body, fontsize=10, fontname="china-s" if cjk else "helv")
    side_cjk = any("一" <= ch <= "鿿" for ch in side)
    arabic = any("\u0600" <= ch <= "\u06ff" or "\ufe70" <= ch <= "\ufeff" for ch in side)
    if arabic:
        font = next(path for path in _ARABIC_FONTS if path.exists())
        page.insert_text((40, 700), side, fontsize=10, fontname="arab", fontfile=str(font), rotate=90)
    else:
        page.insert_text((40, 700), side, fontsize=10, fontname="china-s" if side_cjk else "helv", rotate=90)
    doc.save(path)
    return path


def _verdict(tmp_path: Path, source_side: str, output_side: str):
    from core.formats.pdf.pdf_babeldoc_check import check_pages

    src = _pdf(tmp_path / "source.pdf", BODY, source_side)
    out = _pdf(tmp_path / "output.pdf", BODY_ZH, output_side)
    return check_pages(src, out, [1], target_lang="zh")[1]


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setenv(env_name(PDF_CHECK_ROTATED_UNTRANSLATED), "1")


def test_a_rotated_line_kept_as_is_sends_the_page_back(tmp_path, switch_on):
    from core.formats.pdf.pdf_babeldoc_check import REASON_UNTRANSLATED

    verdict = _verdict(tmp_path, SIDE, SIDE)
    assert REASON_UNTRANSLATED in verdict.reasons, verdict
    assert any("rotated" in detail for detail in verdict.details), verdict


def test_a_translated_rotated_line_passes(tmp_path, switch_on):
    from core.formats.pdf.pdf_babeldoc_check import REASON_UNTRANSLATED

    verdict = _verdict(tmp_path, SIDE, SIDE_ZH)
    assert REASON_UNTRANSLATED not in verdict.reasons, verdict


def test_an_arxiv_stamp_in_the_margin_is_not_untranslated(tmp_path, switch_on):
    from core.formats.pdf.pdf_babeldoc_check import REASON_UNTRANSLATED

    verdict = _verdict(tmp_path, ARXIV, ARXIV)
    assert REASON_UNTRANSLATED not in verdict.reasons, verdict


needs_arabic_font = pytest.mark.skipif(not any(path.exists() for path in _ARABIC_FONTS),
                                       reason="这台机器没有带阿拉伯文的字体")


@needs_arabic_font
def test_rotated_arabic_labels_kept_as_is_send_the_page_back(tmp_path, switch_on):
    # 以前「漏翻」只认拉丁/西里尔单词，竖排阿拉伯文原样留着也判通过（反馈 #43）
    from core.formats.pdf.pdf_babeldoc_check import REASON_UNTRANSLATED

    verdict = _verdict(tmp_path, ARABIC_SIDE, ARABIC_SIDE)
    assert REASON_UNTRANSLATED in verdict.reasons, verdict
    assert REASON_UNTRANSLATED not in _verdict(tmp_path, ARABIC_SIDE, SIDE_ZH).reasons


@needs_arabic_font
def test_switch_off_keeps_the_old_verdict(tmp_path, monkeypatch):
    from core.formats.pdf.pdf_babeldoc_check import REASON_UNTRANSLATED

    monkeypatch.setenv(env_name(PDF_CHECK_ROTATED_UNTRANSLATED), "0")
    monkeypatch.setenv(env_name(PDF_CHECK_ROTATED_MIXED), "0")
    verdict = _verdict(tmp_path, ARABIC_SIDE, ARABIC_SIDE)
    assert REASON_UNTRANSLATED not in verdict.reasons, verdict


def test_foreign_letters_follow_the_target_script():
    from core.formats.pdf.pdf_babeldoc_check import _foreign_letters

    assert _foreign_letters("فاتورة تجارية", "zh") == 12
    assert _foreign_letters("商业发票", "zh") == 0
    assert _foreign_letters("فاتورة تجارية", "ar") == 0
    assert _foreign_letters("Счёт invoice", "en") == 4
