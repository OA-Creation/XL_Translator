"""Excel 里图表和 SmartArt 的文字。

取字和写回是 PPT 那一份（``core/office_graphics.py`` 说怎么找）。和 PPT 不一样的只有一处：
图表的数据就在这本工作簿里。系列名、类别名的缓存（WPS、预览、没重算前的 Excel 显示的就是它）
链接到哪一格，就照这一格写完以后的文字写，和格子里的译文一字不差（双语、仅译文、补译都跟着
格子走）；格子没改，缓存也不改。没链接到格子的（直接写的系列名、图表标题、坐标轴标题）按原文
查同一张去重表。

写回在单元格那一轮之后（要读格子写完的样子）、改工作表名之前（图表里的引用写的是原来的表名）。
「保留原文表」克隆的绘图部件和原表指向同一个图表部件，所以原文表上的图表也显示译文
（它的数据引用本来就指向译文表）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from core import xlsx_patcher as xp
from core.office_graphics import (
    KIND_CHART,
    FoundGraphic,
    GraphicScan,
    find_graphics,
    looks_translated,
    translations_lookup,
    unit_source,
    write_context,
    write_graphics,
)
from core.opc_package import OpcPackage, OpcParts
from core.translation_protocol import extract_replace_translation

REL_CHARTSHEET = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/chartsheet"


@dataclass
class SheetGraphics:
    sheet: str
    graphics: list[FoundGraphic] = field(default_factory=list)


@dataclass
class WorkbookGraphics:
    sheets: list[SheetGraphics] = field(default_factory=list)
    new_charts: int = 0
    #: 补译时已经翻过、整个跳过的图表和 SmartArt 个数。
    skipped: int = 0


@dataclass(frozen=True)
class ChartTextUnit:
    sheet: str
    #: 「图表「销售额」 · 类别」：复核表的位置。
    location: str
    text: str


@dataclass
class ChartWriteStats:
    charts: int = 0
    smartarts: int = 0
    texts: int = 0
    new_charts: int = 0
    failed: list[str] = field(default_factory=list)
    review: list[str] = field(default_factory=list)


def _workbook_hosts(parts: OpcParts) -> list[tuple[str, str]]:
    """（工作表名, 绘图部件），按工作簿里工作表的顺序；含整页图表的图表工作表。"""
    main = next((rel for rel in parts.rels("") if rel.type == xp.REL_TYPE_OFFICE_DOCUMENT and not rel.external), None)
    if main is None:
        return []
    workbook = parts.root(main.target)
    if workbook is None:
        return []
    by_id = {
        rel.id: rel.target
        for rel in parts.rels(main.target)
        if not rel.external and rel.type in (xp.REL_TYPE_WORKSHEET, REL_CHARTSHEET)
    }
    hosts: list[tuple[str, str]] = []
    for sheet in workbook.iter(xp._m("sheet")):
        part = by_id.get(str(sheet.get(xp._r("id")) or ""))
        if not part:
            continue
        for drawing in parts.related(part, xp.REL_TYPE_DRAWING):
            hosts.append((str(sheet.get("name") or ""), drawing))
    return hosts


def scan_workbook(
    parts: OpcParts, *, coverage: tuple[str, str] | None = None
) -> WorkbookGraphics:
    """工作簿里的图表和 SmartArt。``coverage`` 是补译的（源语言, 目标语言）：已经翻过的整个跳过。"""
    result = WorkbookGraphics()
    seen: set[str] = set()
    for sheet, drawing in _workbook_hosts(parts):
        root = parts.root(drawing)
        if root is None:
            continue
        scan = GraphicScan()
        find_graphics(parts, drawing, root, app="Excel", seen=seen, scan=scan)
        result.new_charts += scan.new_charts
        found = scan.graphics
        if coverage is not None:
            kept = [
                item
                for item in found
                if not looks_translated(item.graphic, source_lang=coverage[0], target_lang=coverage[1])
            ]
            result.skipped += len(found) - len(kept)
            found = kept
        if found:
            result.sheets.append(SheetGraphics(sheet, found))
    return result


def collect_chart_units(
    xlsx_path: str | Path, *, coverage: tuple[str, str] | None = None
) -> tuple[list[ChartTextUnit], int]:
    """要翻的图表、SmartArt 文字（不去重）和不翻的新式图表个数。"""
    units: list[ChartTextUnit] = []
    with OpcPackage(Path(xlsx_path)) as package:
        found = scan_workbook(OpcParts(package), coverage=coverage)
        for sheet in found.sheets:
            for item in sheet.graphics:
                for unit in item.graphic.units():
                    text = unit_source(unit)
                    if text:
                        units.append(ChartTextUnit(sheet.sheet, unit.context, text))
    return units, found.new_charts


def _clean(source: str, value: str) -> str:
    return xp._ILLEGAL_XML_CHAR_RE.sub("", extract_replace_translation(value)).strip()


class _CellReader:
    """写完以后格子里显示的文字：按工作表名找分表（读包里已改写的版本），只读用到的分表。"""

    def __init__(self, package: OpcPackage, parts: OpcParts, shared_strings: list[str]) -> None:
        self.package = package
        self.shared = shared_strings
        self.sheets: dict[str, str] = {}
        main = next((rel for rel in parts.rels("") if rel.type == xp.REL_TYPE_OFFICE_DOCUMENT), None)
        workbook = parts.root(main.target) if main is not None else None
        if main is not None and workbook is not None:
            by_id = {rel.id: rel.target for rel in parts.rels(main.target) if rel.type == xp.REL_TYPE_WORKSHEET}
            for sheet in workbook.iter(xp._m("sheet")):
                part = by_id.get(str(sheet.get(xp._r("id")) or ""))
                if part:
                    self.sheets[str(sheet.get("name") or "").strip().lower()] = part
        self._cells: dict[str, dict[tuple[int, int], object]] = {}

    def __call__(self, cell: tuple[str, int, int]) -> str | None:
        part = self.sheets.get(cell[0].strip().lower())
        if part is None:
            return None
        if part not in self._cells:
            data = self.package.read(part)
            index: dict[tuple[int, int], object] = {}
            if data is not None:
                for row_number, row in xp._iter_rows(xp._parse(data)):
                    for _row, column, element in xp._iter_cells(row, row_number):
                        index[(row_number, column)] = element
            self._cells[part] = index
        element = self._cells[part].get((cell[1], cell[2]))
        return xp._cell_static_text(element, self.shared) if element is not None else None


def apply_chart_translations(
    package: OpcPackage,
    *,
    translations: dict[str, str],
    translation_only: bool,
    target_lang: str,
    shared_strings: list[str],
    coverage: tuple[str, str] | None = None,
    review_marks: dict[str, str] | None = None,
    review_positions: list[dict[str, str]] | None = None,
    log_callback: Callable[[str], None] | None = None,
) -> ChartWriteStats:
    """把译文写进图表和 SmartArt（只登记改写，保存由调用方负责）。必须在单元格那一轮之后调。"""
    from core.xlsx_embedded_text import _note_review

    stats = ChartWriteStats()
    parts = OpcParts(package)
    found = scan_workbook(parts, coverage=coverage)
    stats.new_charts = found.new_charts
    if not found.sheets:
        return stats
    lookup = translations_lookup(translations, _clean)
    context = write_context(target_lang=target_lang, bilingual=not translation_only)
    cells = _CellReader(package, parts, shared_strings)
    marks = review_marks or {}
    for sheet in found.sheets:
        # 写之前记下每个图形的全部单元：没翻成（超时、交回原文）的那几处不算「写进去的」，也要进复核表。
        units = {id(item): item.graphic.units() for item in sheet.graphics}
        for outcome in write_graphics(package, sheet.graphics, lookup, context, cell_text=cells):
            label = outcome.found.label
            if outcome.problem:
                stats.failed.append(f"{sheet.sheet} · {label}")
                continue
            if outcome.written or outcome.review:
                if outcome.found.kind == KIND_CHART:
                    stats.charts += 1
                else:
                    stats.smartarts += 1
            stats.texts += len(outcome.written)
            for unit in units[id(outcome.found)]:
                _note_review(marks, unit_source(unit), sheet.sheet, unit.context, review_positions)
            for item in outcome.review:
                stats.review.append(f"{sheet.sheet} · {item.context}：{item.reason}")
    if log_callback is not None:
        log_chart_summary(log_callback, stats)
    return stats


def log_chart_summary(log_callback: Callable[[str], None], stats: ChartWriteStats) -> None:
    """写入结果的日志，每句是整句（界面按整句模板翻译日志）。"""
    if stats.charts:
        log_callback(f"[INFO] 已翻译图表 {stats.charts} 个")
    if stats.smartarts:
        log_callback(f"[INFO] 已翻译 SmartArt 图形 {stats.smartarts} 个")
    if stats.new_charts:
        log_callback(f"[WARN] {stats.new_charts} 个图表中的文字未翻译")
    for name in stats.failed:
        logger.info(f"[图表] {name} 写回核对未通过，保持原文")
    if stats.failed:
        log_callback(f"[WARN] {len(stats.failed)} 个图表写入后核对未通过，已保持原文")
    for line in stats.review:
        logger.info(f"[图表] 需复核：{line}")


__all__ = [
    "ChartTextUnit",
    "ChartWriteStats",
    "apply_chart_translations",
    "collect_chart_units",
    "log_chart_summary",
    "scan_workbook",
]
