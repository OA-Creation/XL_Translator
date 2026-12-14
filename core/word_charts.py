"""Word 里图表和 SmartArt 的文字。

取字和写回是 PPT 那一份（``core/office_graphics.py`` 说怎么找）。Word 的图表和 PPT 一样，数据在
图表自带的内嵌工作簿里：缓存和内嵌工作簿一起改，用户在 Word 里「编辑数据」不会变回原文。

只找正文部件里的（正文、表格、文本框里的图表都在这个部件里）；页眉页脚里的图表很少见，不翻。

python-docx 不认识图表部件，所以正文写完、``doc.save`` 之后再打开输出文件，只改图表和 SmartArt
自己的部件，其余部件原字节照抄。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from core.office_graphics import (
    KIND_CHART,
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

KIND_CHART_TEXT = "chart"

_REL_OFFICE_DOCUMENT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
#: 写图表时会改的部件类型（写完核对「没改的部件原样」时放过它们）。
CHART_PART_TYPES = (
    "drawingml.chart+xml",
    "drawingml.diagramData+xml",
    "drawingml.diagramDrawing+xml",
    "spreadsheetml.sheet",
    "sheet.macroEnabled.12",
)


class _Package(OpcPackage):
    kind = "Word"


@dataclass
class ChartWriteStats:
    charts: int = 0
    smartarts: int = 0
    texts: int = 0
    new_charts: int = 0
    failed: list[str] = field(default_factory=list)
    review: list[str] = field(default_factory=list)


def _scan(parts: OpcParts, *, coverage: tuple[str, str] | None) -> GraphicScan:
    scan = GraphicScan()
    main = next((rel for rel in parts.rels("") if rel.type == _REL_OFFICE_DOCUMENT and not rel.external), None)
    root = parts.root(main.target) if main is not None else None
    if main is None or root is None:
        return scan
    find_graphics(parts, main.target, root, app="Word", seen=set(), scan=scan)
    if coverage is not None:
        scan.graphics = [
            item
            for item in scan.graphics
            if not looks_translated(item.graphic, source_lang=coverage[0], target_lang=coverage[1])
        ]
    return scan


def collect_chart_segments(
    path: str | Path, *, coverage: tuple[str, str] | None = None
) -> tuple[list, int]:
    """要翻的图表、SmartArt 文字（``WordSegment``，不去重）和不翻的新式图表个数。

    位置直接写成「图表「销售额」 · 类别」，复核表照原样显示。
    """
    from core.word_document import WordSegment

    with _Package(Path(path)) as package:
        scan = _scan(OpcParts(package), coverage=coverage)
        segments = [
            WordSegment(source=unit_source(unit), kind=KIND_CHART_TEXT, location=unit.context, section_path=found.label)
            for found in scan.graphics
            for unit in found.graphic.units()
            if unit_source(unit)
        ]
    return segments, scan.new_charts


def _clean(source: str, value: str) -> str:
    return extract_replace_translation(value).strip()


def apply_chart_translations(
    path: str | Path,
    translations: dict[str, str],
    *,
    target_lang: str,
    translation_only: bool,
    coverage: tuple[str, str] | None = None,
) -> ChartWriteStats:
    """把译文写进 ``path``（已保存的输出文件）里的图表和 SmartArt，就地保存。"""
    stats = ChartWriteStats()
    with _Package(Path(path)) as package:
        scan = _scan(OpcParts(package), coverage=coverage)
        stats.new_charts = scan.new_charts
        if not scan.graphics:
            return stats
        lookup = translations_lookup(translations, _clean)
        context = write_context(target_lang=target_lang, bilingual=not translation_only)
        changed = False
        for outcome in write_graphics(package, scan.graphics, lookup, context):
            if outcome.problem:
                stats.failed.append(outcome.found.label)
                continue
            if not outcome.written:
                continue
            changed = True
            if outcome.found.kind == KIND_CHART:
                stats.charts += 1
            else:
                stats.smartarts += 1
            stats.texts += len(outcome.written)
            stats.review.extend(f"{item.context}：{item.reason}" for item in outcome.review)
        if changed:
            package.save()
    return stats


def write_charts_after_save(
    path: str | Path,
    translations: dict[str, str],
    *,
    target_lang: str,
    source_lang: str,
    translation_only: bool,
    untranslated_only: bool = False,
    log_callback: Callable[[str], None] | None = None,
) -> None:
    """``write_bilingual_docx`` / 补译写完 ``doc.save`` 之后调：出错只告警，不连累正文。"""
    from core.translation_coverage import resolve_coverage_source_lang

    coverage = (resolve_coverage_source_lang(source_lang), target_lang) if untranslated_only else None
    name = Path(path).name
    try:
        stats = apply_chart_translations(
            path, translations, target_lang=target_lang, translation_only=translation_only, coverage=coverage
        )
    except Exception as exc:  # noqa: BLE001 - 图表写不了不该连累正文的译文
        logger.warning(f"写入 Word 图表和 SmartArt 失败：{exc!r}")
        if log_callback is not None:
            log_callback("[WARN] 图表和 SmartArt 写入失败，保持原文")
        return
    if log_callback is None:
        return
    if stats.charts:
        log_callback(f"  → {name}：已翻译图表 {stats.charts} 个")
    if stats.smartarts:
        log_callback(f"  → {name}：已翻译 SmartArt 图形 {stats.smartarts} 个")
    if stats.new_charts:
        log_callback(f"  → {name}：{stats.new_charts} 个新式图表（瀑布图、旭日图等）暂不支持翻译，保持原文")
    if stats.failed:
        log_callback(f"[WARN] {len(stats.failed)} 个图表写入后核对未通过，已保持原文")
    for line in stats.review:
        logger.info(f"[图表] 需复核：{line}")


__all__ = [
    "CHART_PART_TYPES",
    "KIND_CHART_TEXT",
    "ChartWriteStats",
    "apply_chart_translations",
    "collect_chart_segments",
    "write_charts_after_save",
]
