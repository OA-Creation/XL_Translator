"""短标签下面单独一行牌号（「钢筋型号」「HRB400」）：接着翻、只补未译时，标签的译文不能丢。"""

from __future__ import annotations

from pathlib import Path

import openpyxl
import pytest
from docx import Document

from core.coverage_arbitration import (
    RETRANSLATE_MODEL,
    RETRANSLATE_UNCERTAIN,
    TRUST_MODEL,
    TRUST_SHORT_TOKEN,
    apply_arbitration,
    review_coverage_pairs,
)
from core.resume_detection import baseline_missing_source_texts
from core.translation_coverage import COVERAGE_COVERED, COVERAGE_SOURCE_ONLY, CoverageUnit

LANGS = {"source_lang": "zh", "target_lang": "en"}


def _review(source: str, target: str, verdict: str | None):
    unit = CoverageUnit(source, COVERAGE_COVERED, "body.paragraph[0]", "", target_text=target)
    answer = None if verdict is None else (lambda pairs: {pair.id: verdict for pair in pairs})
    (review,) = review_coverage_pairs([unit], arbitrate=answer).reviews
    return review.trusted, review.reason


@pytest.mark.parametrize("code", ["HRB400", "Q235B", "DN150", "YJV-3X95", "ABC-014"])
def test_a_code_with_digits_is_not_trusted_unasked(code) -> None:
    assert _review("型号", code, "not_equivalent") == (False, RETRANSLATE_MODEL)
    assert _review("型号", code, None) == (False, RETRANSLATE_UNCERTAIN)  # 问不了模型：宁可多写一条


def test_translations_that_are_codes_or_abbreviations_are_kept() -> None:
    assert _review("二氧化碳", "CO2", "equivalent") == (True, TRUST_MODEL)
    for source, target in (("施工单位", "ONEE"), ("光伏", "PV"), ("序号", "N°"), ("HRB400钢筋", "HRB400")):
        assert _review(source, target, None) == (True, TRUST_SHORT_TOKEN)


def test_the_whole_cell_is_translated_so_the_code_survives() -> None:
    """只输出译文时整格会被译文替换：只译「钢筋型号」的话，「HRB400」就没了。"""
    unit = CoverageUnit("钢筋型号", COVERAGE_COVERED, "A1", "", target_text="HRB400", data={"cell_text": "钢筋型号\nHRB400"})
    apply_arbitration(review_coverage_pairs([unit], arbitrate=None))
    assert (unit.source_text, unit.target_text, unit.status) == ("钢筋型号\nHRB400", "", COVERAGE_SOURCE_ONLY)


def _word(path: Path, lines: list[str], *, cell: bool) -> Path:
    doc = Document()
    holder = doc.add_table(rows=1, cols=1).cell(0, 0) if cell else doc
    for index, line in enumerate(lines):
        (holder.paragraphs[0] if cell and index == 0 else holder.add_paragraph()).add_run(line)
    doc.save(str(path))
    return path


def _excel(path: Path, lines: list[str]) -> Path:
    book = openpyxl.Workbook()
    book.active["A1"] = "\n".join(lines)
    book.active["A2"] = "结尾"
    book.save(path)
    return path



@pytest.mark.parametrize("code", ["HRB400", "PVC"])
@pytest.mark.parametrize("kind", ["body", "cell", "excel"])
def test_output_with_the_label_translated_is_accepted(tmp_path, kind, code) -> None:
    label, last = "Material", "Last paragraph"
    if kind == "body":
        source = _word(tmp_path / "a.docx", ["材料", code, "结尾段落"], cell=False)
        output = _word(tmp_path / "b.docx", ["材料", label, code, "结尾段落", last], cell=False)
        changed = _word(tmp_path / "c.docx", ["材料", label, "结尾段落", last], cell=False)
    elif kind == "cell":
        source = _word(tmp_path / "a.docx", ["材料", code], cell=True)
        output = _word(tmp_path / "b.docx", ["材料", code, f"{label}\n{code}"], cell=True)
        changed = _word(tmp_path / "c.docx", ["材料", f"{label}"], cell=True)
    else:
        source = _excel(tmp_path / "a.xlsx", ["材料", code])
        output = _excel(tmp_path / "b.xlsx", ["材料", code, label, code])
        changed = _excel(tmp_path / "c.xlsx", ["材料", label])
    surface = "excel" if kind == "excel" else "word"
    assert baseline_missing_source_texts(source, output, surface=surface, **LANGS) == []
    # 牌号后来才加进源文件的，不能拿这份当底稿
    assert baseline_missing_source_texts(source, changed, surface=surface, **LANGS) != []
