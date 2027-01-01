"""「二、入库」译成「二、Entrée en stock」：残留的「二」写盘前报过一条，成品体检不再给同一处另报「未译源文」。"""

from __future__ import annotations

from pathlib import Path

import pytest
from docx import Document

from core.word_quality_report import RESIDUAL_PROBLEM, _append_post_write_coverage_issues

SOURCE = "二、入库"
WRITTEN = "二、Entrée en stock"


def _issues(tmp_path: Path, paragraphs: list[str], cells: list[str], reported: dict[str, str], marks: list[int] | None = None,
            kind: str = "paragraph") -> list[str]:
    path = tmp_path / "a.docx"
    doc = Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    if cells:
        table = doc.add_table(rows=len(cells), cols=1)
        for row, text in enumerate(cells):
            table.cell(row, 0).text = text
    doc.save(str(path))
    earlier = [
        {"file": "a", "kind": kind, "location": "x", "problem": RESIDUAL_PROBLEM, "severity": "needs_review", "snippet": source}
        for source in reported
    ]
    issues = list(earlier)
    _append_post_write_coverage_issues(
        issues=issues, file_name="a", output_path=path, target_lang="fr", source_lang="zh",
        pre_reported_residual_sources=set(reported), pre_reported_translations=reported,
        existing_highlight_policy="skip" if marks is not None else None,
        mark_log_callback=marks.append if marks is not None else None,
    )
    return [issue["snippet"] for issue in issues[len(earlier):]]


@pytest.mark.parametrize(("paragraphs", "cells"), [
    ([SOURCE, WRITTEN, "Fin du document."], []),  # 双语段落
    ([WRITTEN], []),  # 仅译文
    ([], [f"{SOURCE}\n{WRITTEN}"]),  # 双语单元格
])
def test_reported_leftover_gives_no_second_issue(tmp_path: Path, paragraphs: list[str], cells: list[str]) -> None:
    assert _issues(tmp_path, paragraphs, cells, {})  # 对照：没报过时照报
    marks: list[int] = []
    assert _issues(tmp_path, paragraphs, cells, {SOURCE: WRITTEN}, marks) == []
    assert marks and marks[0] > 0  # 文件里的底色照样涂


@pytest.mark.parametrize(("paragraphs", "cells", "expected"), [
    ([SOURCE, "阀门安装"], [], [SOURCE, "阀门安装"]),  # 译文没写进去
    ([SOURCE], [f"{SOURCE}\n{WRITTEN}\n阀门安装"], 2),  # 格里还有别的没翻
])
def test_text_that_is_really_untranslated_is_still_reported(tmp_path: Path, paragraphs, cells, expected) -> None:
    found = _issues(tmp_path, paragraphs, cells, {SOURCE: WRITTEN})
    assert found == expected if isinstance(expected, list) else len(found) == expected


def test_same_leftover_elsewhere_keeps_one_issue_per_place(tmp_path: Path) -> None:
    """写盘前只报了一处，表格里还有同样的一处：那一处仍报一条，不能没有标记。"""
    pair = f"{SOURCE}\n{WRITTEN}"
    assert len(_issues(tmp_path, [SOURCE, WRITTEN], [pair, pair], {SOURCE: WRITTEN})) == 2
    assert _issues(tmp_path, [], [pair], {SOURCE: WRITTEN}, kind="header")  # 报在页眉的不顶表格里的
