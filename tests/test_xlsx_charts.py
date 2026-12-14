"""Excel 里的图表和 SmartArt（core/xlsx_charts.py，内部开关 office_charts）。

样本是合成的（tests/office_chart_samples.py）：一张表、一个柱形图（标题、两个坐标轴标题、链接到格子的
系列名和类别、一个直接写的系列名），可选一个瀑布图（新式图表，只数不翻）。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from lxml import etree
from openpyxl import load_workbook

from config import REVIEW_MARK_UNRESOLVED
from core.pptx_charts import NS_C
from core.xlsx_charts import collect_chart_units
from core.xlsx_embedded_text import EmbeddedTextOptions
from core.xlsx_patcher import write_bilingual_workbook
from tests.office_chart_samples import chart_part, excel_with_chart, real_waterfall

TRANSLATIONS = {
    "产品": "Product",
    "销售额": "Sales",
    "苹果": "Apple",
    "香蕉": "Banana",
    "橙子": "Orange",
    "各产品销售额": "Sales by product",
    "金额（万元）": "Amount (10k CNY)",
    "目标值": "Target",
}
CHART = "xl/charts/chart1.xml"


def _values(data: bytes, tag: str = "v") -> list[str]:
    root = etree.fromstring(data)
    return [item.text or "" for item in root.iter(f"{{{NS_C}}}{tag}")]


def _texts(data: bytes) -> list[str]:
    root = etree.fromstring(data)
    return [item.text or "" for item in root.iter("{http://schemas.openxmlformats.org/drawingml/2006/main}t")]


def _write(path: Path, *, translation_only: bool, charts: bool = True, translations=None, review_marks=None):
    positions: list[dict[str, str]] = []
    logs: list[str] = []
    write_bilingual_workbook(
        path,
        translations=dict(TRANSLATIONS if translations is None else translations),
        target_lang="en",
        output_translation_only=translation_only,
        review_marks=review_marks,
        review_positions=positions,
        log_callback=logs.append,
        embedded_text=EmbeddedTextOptions(
            shapes=True,
            translations=dict(TRANSLATIONS if translations is None else translations),
            charts=charts,
            target_lang="en",
        ),
    )
    return positions, logs


def test_collects_chart_texts_and_counts_new_charts(tmp_path: Path) -> None:
    path = excel_with_chart(tmp_path / "a.xlsx")
    units, new_charts = collect_chart_units(path)
    assert new_charts == 0
    assert [unit.text for unit in units] == ["各产品销售额", "产品", "金额（万元）", "销售额", "苹果", "香蕉", "橙子", "目标值"]
    assert {unit.sheet for unit in units} == {"销售"}
    # 复核表的位置：图表「标题」 · 哪一处。
    assert units[1].location == "图表「各产品销售额」 · 坐标轴标题"
    assert units[4].location == "图表「各产品销售额」 · 类别"
    # 真 Excel 存的瀑布图：只数不翻；同一页的柱形图照翻。
    units, new_charts = collect_chart_units(real_waterfall(tmp_path / "w.xlsx"))
    assert new_charts == 1
    assert "期初余额" in [unit.text for unit in units]


def test_bilingual_cache_follows_the_cells(tmp_path: Path) -> None:
    path = excel_with_chart(tmp_path / "a.xlsx")
    source_chart = chart_part(path, CHART)
    _positions, logs = _write(path, translation_only=False)
    chart = chart_part(path, CHART)
    # 类别、系列名的缓存和格子写完的文字一字不差（双语：原文换行译文）。
    wb = load_workbook(path)
    ws = wb["销售"]
    cells = [ws["B1"].value, ws["A2"].value, ws["A3"].value, ws["A4"].value]
    assert cells == ["销售额\nSales", "苹果\nApple", "香蕉\nBanana", "橙子\nOrange"]
    assert _values(chart) == [*cells, "10", "20", "15", "目标值\nTarget", "12", "18", "16"]
    # 标题、坐标轴标题：原段后面接一段译文。
    assert _texts(chart) == ["各产品销售额", "Sales by product", "产品", "Product", "金额（万元）", "Amount (10k CNY)"]
    # 数值和引用一个不变。
    for tag in ("numCache", "numLit", "f"):
        before = [etree.tostring(item, method="c14n") for item in etree.fromstring(source_chart).iter(f"{{{NS_C}}}{tag}")]
        after = [etree.tostring(item, method="c14n") for item in etree.fromstring(chart).iter(f"{{{NS_C}}}{tag}")]
        assert before == after, tag
    assert "[INFO] 已翻译图表 1 个" in logs


def test_translation_only(tmp_path: Path) -> None:
    path = excel_with_chart(tmp_path / "a.xlsx")
    _write(path, translation_only=True)
    chart = chart_part(path, CHART)
    assert _values(chart)[:4] == ["Sales", "Apple", "Banana", "Orange"]
    assert _texts(chart) == ["Sales by product", "Product", "Amount (10k CNY)"]
    assert 'lang="en-US"' in chart.decode()


def test_cache_keeps_the_text_of_a_cell_left_alone(tmp_path: Path) -> None:
    """格子没改（这句没有译文），图表缓存也不改；直接写的系列名照查表。"""
    path = excel_with_chart(tmp_path / "a.xlsx")
    translations = {key: value for key, value in TRANSLATIONS.items() if key != "香蕉"}
    _write(path, translation_only=True, translations=translations)
    assert _values(chart_part(path, CHART))[:4] == ["Sales", "Apple", "香蕉", "Orange"]


def test_unlinked_series_name_uses_the_table(tmp_path: Path) -> None:
    path = excel_with_chart(tmp_path / "a.xlsx", series_ref=False)
    _write(path, translation_only=False)
    assert _values(chart_part(path, CHART))[0] == "销售额\nSales"


def test_charts_false_leaves_the_chart_byte_identical(tmp_path: Path) -> None:
    path = excel_with_chart(tmp_path / "a.xlsx")
    before = chart_part(path, CHART)
    _write(path, translation_only=False, charts=False)
    assert chart_part(path, CHART) == before


def test_review_marks_list_the_chart_position(tmp_path: Path) -> None:
    path = excel_with_chart(tmp_path / "a.xlsx")
    positions, _logs = _write(path, translation_only=False, review_marks={"金额（万元）": REVIEW_MARK_UNRESOLVED})
    chart_items = [item for item in positions if item["cell"].startswith("图表")]
    assert chart_items == [
        {
            "worksheet": "销售",
            "cell": "图表「各产品销售额」 · 坐标轴标题",
            "category": REVIEW_MARK_UNRESOLVED,
            "action": "listed_only",
        }
    ]


def test_coverage_skips_a_chart_already_translated(tmp_path: Path) -> None:
    from core.xlsx_charts import scan_workbook
    from core.opc_package import OpcPackage, OpcParts

    path = excel_with_chart(tmp_path / "a.xlsx")
    _write(path, translation_only=False)
    with OpcPackage(path) as package:
        found = scan_workbook(OpcParts(package), coverage=("zh", "en"))
    assert found.sheets == [] and found.skipped == 1


@pytest.mark.skipif(shutil.which("soffice") is None, reason="没有 LibreOffice")
def test_libreoffice_opens_the_output(tmp_path: Path) -> None:
    path = excel_with_chart(tmp_path / "a.xlsx")
    _write(path, translation_only=False)
    out = tmp_path / "pdf"
    subprocess.run(
        ["soffice", "--headless", f"-env:UserInstallation=file://{tmp_path / 'lo'}", "--convert-to", "pdf", "--outdir", str(out), str(path)],
        check=True,
        capture_output=True,
        timeout=180,
    )
    assert (out / "a.pdf").stat().st_size > 1000
    with zipfile.ZipFile(path) as package:
        assert package.testzip() is None
    assert re.search(r"Sales", chart_part(path, CHART).decode())


def test_untranslated_chart_text_is_listed_for_review(tmp_path: Path) -> None:
    """超时没翻成的（译文交回原文、标需复核）：图表里那一处也进复核表，不只是格子。"""
    path = excel_with_chart(tmp_path / "a.xlsx")
    translations = {**TRANSLATIONS, "产品": "产品"}
    positions, _logs = _write(
        path, translation_only=False, translations=translations, review_marks={"产品": REVIEW_MARK_UNRESOLVED}
    )
    assert {item["cell"] for item in positions if item["worksheet"] == "销售"} == {
        "A1",
        "图表「各产品销售额」 · 坐标轴标题",
    }


def test_sheet_rename_with_new_charts(tmp_path: Path) -> None:
    """真 Excel 的瀑布图引用走定义名，改表名照常；直接写在 cx:f 里的引用也跟着改。"""
    from core.excel_sheet_naming import rename_worksheets

    path = real_waterfall(tmp_path / "w.xlsx")
    assert rename_worksheets(path, tmp_path / "named.xlsx", {"销售": "Sales"}).status == "renamed"
    assert "'Sales'!$A$2:$A$8" in chart_part(tmp_path / "named.xlsx", "xl/workbook.xml").decode()

    direct = tmp_path / "direct.xlsx"
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(direct, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "xl/charts/chartEx1.xml":
                data = data.replace(b"_xlchart.v1.0", "'销售'!$A$2:$A$8".encode())
            target.writestr(info, data)
    assert rename_worksheets(direct, tmp_path / "on.xlsx", {"销售": "Sales"}).status == "renamed"
    assert "<cx:f>'Sales'!$A$2:$A$8</cx:f>" in chart_part(tmp_path / "on.xlsx", "xl/charts/chartEx1.xml").decode()


def test_original_sheet_copy_gets_its_own_charts(tmp_path: Path) -> None:
    """保留原文分表时，原文表的绘图要有自己的图表部件：两张绘图共用一个图表，真 Excel 会修复并删掉两张绘图。"""
    path = real_waterfall(tmp_path / "w.xlsx")
    translations = {"期初余额": "Opening balance", "金额": "Amount"}
    write_bilingual_workbook(
        path,
        translations=translations,
        target_lang="en",
        output_translation_only=False,
        keep_original_sheets=True,
        embedded_text=EmbeddedTextOptions(shapes=True, translations=translations, charts=True, target_lang="en"),
    )
    with zipfile.ZipFile(path) as package:
        targets: list[str] = []
        for name in ("xl/drawings/_rels/drawing1.xml.rels", "xl/drawings/_rels/drawing2.xml.rels"):
            root = etree.fromstring(package.read(name))
            targets.extend(rel.get("Target").rsplit("/", 1)[-1] for rel in root)
        names = package.namelist()
        types = package.read("[Content_Types].xml").decode()
        copy = package.read("xl/charts/chart2.xml").decode()
        copy_ex = package.read("xl/charts/chartEx2.xml").decode()
        original_ex = package.read("xl/charts/chartEx1.xml").decode()
        workbook = etree.fromstring(package.read("xl/workbook.xml"))
        translated = package.read("xl/charts/chart1.xml").decode()
    assert sorted(targets) == ["chart1.xml", "chart2.xml", "chartEx1.xml", "chartEx2.xml"]
    assert '/xl/charts/chart2.xml"' in types and '/xl/charts/chartEx2.xml"' in types
    # 图表下面的样式、配色也各一份。
    assert {"xl/charts/style3.xml", "xl/charts/colors3.xml"} <= set(names)
    # 原文表的图表是原文，画的是原文表自己的格子。
    assert "期初余额" in copy and "Opening balance" not in copy
    assert set(re.findall(r"<c:f>'?([^'!<]*)'?!", copy)) == {"销售_原文"}
    assert "Opening balance" in translated
    # 瀑布图走隐藏定义名：原文表那张换成一组新名字，指向原文表；译文表那张不动。
    names = {el.get("name"): el.text for el in workbook.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}definedName")}
    copy_refs = re.findall(r"<cx:f>([^<]*)</cx:f>", copy_ex)
    assert copy_refs and all(ref.startswith("_xlchart.v1.") for ref in copy_refs)
    assert {names[ref].split("!")[0] for ref in copy_refs} == {"'销售_原文'"}
    assert re.findall(r"<cx:f>([^<]*)</cx:f>", original_ex) == ["_xlchart.v1.0", "_xlchart.v1.2", "_xlchart.v1.1"]


def test_fallback_placeholder_text_is_not_translated(tmp_path: Path) -> None:
    """新式图表的 mc:Fallback 占位文字（「This chart isn't available…」）只给旧版 Excel 看，不收、不写。"""
    from core.xlsx_embedded_text import collect_embedded_units

    path = real_waterfall(tmp_path / "w.xlsx")
    assert b"available in your version" in chart_part(path, "xl/drawings/drawing1.xml")
    assert collect_embedded_units(path, shapes=True, comments=False) == []
