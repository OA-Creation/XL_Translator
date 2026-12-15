"""Word 里的图表和 SmartArt（core/word_charts.py，内部开关 office_charts）。

样本是合成的（tests/office_chart_samples.py）：一段正文、一个柱形图（数据在内嵌工作簿里）、
PPT 测试样本里那个 SmartArt。
"""

from __future__ import annotations

import io
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from docx import Document
from lxml import etree
from openpyxl import load_workbook

from core.pptx_charts import NS_C
from core.word_charts import collect_chart_segments
from core.word_document import extract_word_segments, write_bilingual_docx
from tests.office_chart_samples import chart_part, word_with_chart

TRANSLATIONS = {
    "销售情况如下图所示。": "Sales are shown below.",
    "产品": "Product",
    "销售额": "Sales",
    "苹果": "Apple",
    "香蕉": "Banana",
    "橙子": "Orange",
    "各产品销售额": "Sales by product",
    "金额（万元）": "Amount (10k CNY)",
    "目标值": "Target",
    "需求调研": "Requirements",
    "方案设计": "Design",
    "施工交付": "Construction",
    "竣工验收": "Acceptance",
}
CHART = "word/charts/chart1.xml"
A_T = "{http://schemas.openxmlformats.org/drawingml/2006/main}t"


def _write(source: Path, out: Path, *, translation_only: bool = False) -> Path:
    return write_bilingual_docx(
        source_path=source,
        output_dir=out,
        translations=dict(TRANSLATIONS),
        target_lang="en",
        output_translation_only=translation_only,
    )


def _texts(data: bytes) -> list[str]:
    return [item.text or "" for item in etree.fromstring(data).iter(A_T)]


def test_extract_includes_chart_and_smartart(tmp_path: Path) -> None:
    path = word_with_chart(tmp_path / "a.docx")
    segments = extract_word_segments(path, target_lang="en")
    charts = [s for s in segments if s.kind == "chart"]
    assert [s.source for s in charts] == [
        "各产品销售额", "产品", "金额（万元）", "销售额", "苹果", "香蕉", "橙子", "目标值",
        "需求调研", "方案设计", "施工交付", "竣工验收",
    ]
    # 复核表直接显示这个位置。
    assert charts[4].location == "图表「各产品销售额」 · 类别"
    assert charts[-1].location == "SmartArt 1 · 第 3 项 · 第 2 段"


def test_bilingual_writes_chart_data_table_and_smartart(tmp_path: Path) -> None:
    source = word_with_chart(tmp_path / "a.docx")
    output = _write(source, tmp_path / "out")
    Document(str(output))
    chart = chart_part(output, CHART)
    values = [item.text for item in etree.fromstring(chart).iter(f"{{{NS_C}}}v")]
    assert values[:4] == ["销售额\nSales", "苹果\nApple", "香蕉\nBanana", "橙子\nOrange"]
    assert _texts(chart) == ["各产品销售额", "Sales by product", "产品", "Product", "金额（万元）", "Amount (10k CNY)"]
    # 内嵌数据表同步：在 Word 里「编辑数据」不会变回原文。
    with zipfile.ZipFile(output) as package:
        workbook = load_workbook(io.BytesIO(package.read("word/embeddings/Microsoft_Excel_Worksheet.xlsx")))
        data = package.read("word/diagrams/data1.xml")
        drawing = package.read("word/diagrams/drawing1.xml")
    assert workbook.active["A2"].value == "苹果\nApple"
    assert "Requirements" in _texts(data) and "需求调研" in _texts(data)
    assert "Requirements" in _texts(drawing)


def test_translation_only(tmp_path: Path) -> None:
    source = word_with_chart(tmp_path / "a.docx")
    output = _write(source, tmp_path / "out", translation_only=True)
    chart = chart_part(output, CHART)
    assert _texts(chart) == ["Sales by product", "Product", "Amount (10k CNY)"]
    with zipfile.ZipFile(output) as package:
        data = package.read("word/diagrams/data1.xml")
    assert "需求调研" not in _texts(data)


def test_coverage_skips_graphics_already_translated(tmp_path: Path) -> None:
    source = word_with_chart(tmp_path / "a.docx")
    output = _write(source, tmp_path / "out")
    segments, _new = collect_chart_segments(output, coverage=("zh", "en"))
    assert segments == []
    segments, _new = collect_chart_segments(source, coverage=("zh", "en"))
    assert len(segments) == 12


@pytest.mark.skipif(shutil.which("soffice") is None, reason="没有 LibreOffice")
def test_libreoffice_opens_the_output(tmp_path: Path) -> None:
    source = word_with_chart(tmp_path / "a.docx")
    output = _write(source, tmp_path / "out")
    out = tmp_path / "pdf"
    subprocess.run(
        ["soffice", "--headless", f"-env:UserInstallation=file://{tmp_path / 'lo'}", "--convert-to", "pdf", "--outdir", str(out), str(output)],
        check=True,
        capture_output=True,
        timeout=180,
    )
    assert (out / f"{output.stem}.pdf").stat().st_size > 1000
