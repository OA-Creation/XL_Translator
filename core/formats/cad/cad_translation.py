"""CAD/DWG translation pipeline primitives.

The module deliberately keeps CAD format handling separate from the existing
Excel/Word/PDF runners.  It operates on an intermediate ASCII DXF file and
uses a small converter protocol for DWG import/export (the production adapter
is supplied by the CAD plugin, normally ODA File Converter).  The parser and
writer preserve every DXF record and only replace text group values.
"""
from __future__ import annotations

import codecs
import hashlib
import json
import fnmatch
import copy
import os
import platform
import functools
import inspect
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from loguru import logger

from core.user_rules.active import kept_by_user_rules
from core.output_metadata import is_translation_output
from core.output_dir_names import is_generated_output_dir_name

from core.formats.cad.cad_cache import CadDxfCache
from core.formats.cad import cad_layout, cad_parse_cache
from core.formats.cad.cad_parse_cache import CachedCadEntity, CadFactsSession, CadParseFacts
from core.formats.cad.cad_types import CadTextRun, CadTextUnit
from core.source_stats import SOURCE_STATS_MEMO
from core.formats.cad.cad_aligned_text import settle_aligned_texts
from core.formats.cad.cad_list_layout import fit_bilingual_lists
from core.formats.cad.cad_loose_mtext import fit_loose_mtext
from core.formats.cad.cad_columns import (
    english_paragraphs,
    OUTSIDE_SIDES,
    ColumnTranslation,
    OutsideLabels,
    column_mtext_count,
    mtext_columns,
    place_column_translations,
    split_columns,
)
from core.formats.cad.cad_layout_units import ExistingTranslation, find_existing_translations, restore_legacy_text
from core.formats.cad.cad_multiline_attribute import (
    ATTRIBUTE_TYPES,
    bilingual_stored,
    set_embedded_style,
    shown_fields,
    stored_index,
    stored_value,
)
from core.formats.cad.cad_pair_check import PAIR_UNKNOWN_REVIEW, RecordedPairs, apply_pair_check_result, checks_for, texts_with, unit_places
from core.formats.cad.cad_text_merge import MergeGroup, find_layout_merges, find_text_merges, write_text_merges
from core.drawing import FitSettings
from core.formats.cad.cad_layout import (
    fit_added_lines,
    fit_cell_mtext,
    fit_table_cells,
    fit_translated_texts,
    short_text_grid,
    short_text_rows,
    sync_start_points,
    text_signatures,
    text_heights,
    unify_column_heights,
)
from core.formats.cad.cad_bilingual_v3 import (
    V3_STEP_CALLOUT_WRITES,
    V3_STEP_CALLOUTS,
    V3_STEP_CELLS,
    V3_STEP_NOTES,
    V3NoteBlockContext,
    apply_v3_bilingual_writeback,
    clause_key,
    detect_v3_note_blocks,
    ensure_appid_registered,
    normalize_notes_layout_mode,
)
from core.formats.cad.cad_layers import (
    LAYERED_MODE,
    default_kind_of,
    layer_names,
    layered_summary,
    merge_layered,
    restore_layered,
)
from core.formats.cad.cad_single_line import (
    escape_single_line,
    for_writing,
    is_literal,
    literal,
    unescape_single_line,
    without_mark,
    writing_key,
)
from core.formats.cad.cad_write_check import Part, SentencesLost, WriteCheck
from core.formats.cad.cad_writeback import (
    APP_NAME,
    MARK_ADDED,
    MARK_COMBINED,
    MARK_MLEADER_ATTRS,
    MARK_RESTORE,
    MARK_SCALED,
    MARK_TABLE,
    TRANSLATION_STYLE,
    HandleAllocator,
    attribute_as_text,
    LinePlacement,
    added_line,
    append_marker,
    compatible_font,
    ensure_app_id,
    inline_font,
    needs_own_font,
    ttf_safe,
    ensure_translation_style,
    needs_big_font,
    marker_records,
    mleader_attribute_payload,
    mleader_attribute_values,
    read_marker,
    replace_cell_values,
    repair_garbled_texts,
    restore_previous_run,
    set_style,
    table_content_index,
    table_content_ranges,
    TABLE_CELL_CODES,
    shx_safe,
)
from core.formats.cad.cad_writeback import _entity_ranges as _record_entity_ranges
from core.document_profile import is_context_sensitive
from core.internal_switches import (
    CAD_ALIGNED_TEXT_FIT,
    CAD_CJK_SPACES,
    CAD_DIMENSION_TEXT,
    CAD_LAYER_CONTEXT,
    CAD_MLEADER_TEXT,
    CAD_LAYOUT_UNITS,
    CAD_LOOSE_MTEXT_FIT,
    CAD_OTHER_LAYOUTS,
    CAD_TEXT_MERGE,
    is_enabled,
)
from core.grid_context import grid_context_block
from core.formats.cad.cad_layer_context import layer_context_block
from core.translation_core.amounts import without_amounts
from core.translation_core.drawing_job import DrawingJob
from core.translation_core.wording import REASON_NUMBER, REASON_RESIDUAL, REASON_WRONG_LANGUAGE
from core.key_info_check import REVIEW_PROBLEM as KEY_INFO_PROBLEM
from core.text_language import (
    NON_LATIN_SCRIPT_RE as _NON_LATIN_SCRIPT_RE,
    TARGET as _LANG_TARGET,
    UNSURE as _LANG_UNSURE,
    base_lang as _base_lang,
    classify_text_language,
    has_latin_words as _has_latin_words,
    is_residual_foreign_text,
)
from core.request_log import TICK_SECONDS, WAIT_LOG_SECONDS, BatchRequestLog
from core.nothing_translated import NothingTranslatedError
from core.request_progress import InFlightRequestTracker
from core.formats.cad.cad_hidden_layers import invisible_attribute
from core.formats.cad.cad_dimension_lines import dimension_plain, shown_lines, write_lines
from core.formats.cad.cad_dimension_formula import is_dimension_formula
from core.formats.cad.cad_control_codes import (
    CAD_PROTECT_HINT,
    REASON_CAD_CONTROL_BROKEN,
    cad_number_detail,
    FrozenCadText,
    _find_stack_separator,
    cad_control_problem,
    draws_nothing,
    freeze_cad_controls,
    has_translatable_cad_content,
    restore_cad_controls,
    scan_field_end,
    should_decode_dxf_unicode,
    stack_has_translatable_text,
    strip_cad_controls,
)
from core.translation_review import has_garbled_chars
from core.language_registry import get_target_lang_display

# 摘要表格给人看；manifest / report 里仍存内部状态码。
_UNIT_STATUS_LABELS = {"translated": "已翻译", "unresolved": "未译出", "kept": "已是目标语言", "review": "需复核"}
_RESIDUAL_PROBLEM = REASON_RESIDUAL  # 与另外几种格式同一句（core.translation_core.wording）
#: 补齐的质量工序标需复核时，报告「问题」一栏写什么。
_QUALITY_PROBLEMS = {
    "pair_unknown": "记录里看不出这一处上次翻没翻",
    "residual": _RESIDUAL_PROBLEM, "key_info": KEY_INFO_PROBLEM,
    "wrong_language": REASON_WRONG_LANGUAGE,
    "deterministic_qa": "单位、括号或条款号与原文对不上",
    "number": REASON_NUMBER,
    "format_code": "译文里的反斜杠可能被当成格式代码，图上可能少字",
}


def _count_kind(found: Mapping[str, tuple[str, str]], kind: str) -> int:
    return sum(1 for item_kind, _detail in found.values() if item_kind == kind)

CAD_SUPPORTED_EXTENSIONS = frozenset({".dwg", ".dxf"})
# Stage weights are part of the UI contract and sum to 100.
# Nearly all of a drawing's time is the model translating it; matching and
# verifying are local and near-instant, and scan / write only take a few seconds
# when a DWG goes through the converter.  The old 15/10/45/20/10 split jumped a
# DXF to 25% at once and from 70% to 100% at the end.
CAD_STAGE_WEIGHTS: dict[str, int] = {
    "scan": 8,
    "match": 2,
    "translate": 80,
    "write": 8,
    "verify": 2,
}
# A DWG goes through the external converter three times: DWG→DXF to read it
# (scan), DXF→DWG to write the translation back (write), and DWG→DXF again to
# read the result back for verification (verify).  Each conversion takes from
# seconds to minutes on a large drawing, so those stages get a real share of
# the bar instead of the near-zero share a DXF needs.
CAD_DWG_STAGE_WEIGHTS: dict[str, int] = {
    "scan": 20,
    "match": 2,
    "translate": 55,
    "write": 15,
    "verify": 8,
}


# 写入段（进度条上 DWG 的 77%→92%）里各步占的份额：排版占前 60%，写 DXF 到 65%，
# 剩下的是转回 DWG（转换工具不报进度，转完才到头）。
_WRITE_SHARE_LAYOUT = 0.6
_WRITE_SHARE_SAVED_DXF = 0.65
# 排版时进度条最多每隔这么久刷新一次；运行日志每隔这么久报一句排到哪儿了，
# 免得大图纸排版时日志长时间没有动静，看着像卡死。
_WRITE_TICK_SECONDS = 0.5
_WRITE_LOG_SECONDS = 20.0
# 双语写回三级在排版那一截里各占的份额（设计说明、表格格子、图上标注）。
_V3_STEP_SHARES = {
    V3_STEP_NOTES: (0.0, 0.1),
    V3_STEP_CELLS: (0.1, 0.3),
    V3_STEP_CALLOUTS: (0.3, 0.75),
    V3_STEP_CALLOUT_WRITES: (0.75, 0.9),
}


def cad_stage_weights(path: str | Path) -> dict[str, int]:
    """Per-stage weights (summing to 100) for one drawing, by its format."""
    return CAD_DWG_STAGE_WEIGHTS if Path(path).suffix.lower() == ".dwg" else CAD_STAGE_WEIGHTS

# AI 翻译阶段：多久没有请求返回就在运行日志里说一声（每隔 _TICK_SECONDS 看一次）。
# 取共用模块的默认值，留在这里是为了测试能临时调小。
_TICK_SECONDS = TICK_SECONDS
_WAIT_LOG_SECONDS = WAIT_LOG_SECONDS

_TEXT_ENTITY_TYPES = frozenset({"TEXT", "MTEXT", "ATTRIB", "ATTDEF", "DIMENSION", "MINSERT"})
# MLEADER text lives in group 304 inside CONTEXT_DATA.  Group 302 and 303 are
# structural markers and must never be sent to the translator.
_MLEADER_TEXT_CODE = 304
# 尺寸标注：替代文字在组码 1，图上显示的那份在组码 2 指向的 *D 匿名图块里（开关 cad_dimension_text）。
_DIMENSION_TYPES = frozenset({"DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION"})
# 公差框（TOLERANCE）不翻：它的文字里 GD&T 符号是 gdt 字体里的普通字母（{\\Fgdt;r}），和正文分不开，
# 只在报告「读不到的文字」里列出来。
_EXTRA_DIMENSION_TYPES = frozenset({"ARC_DIMENSION", "LARGE_RADIAL_DIMENSION"})
# 内容是图块的多重引线，每个图块属性的值是一个文字单位（开关 cad_mleader_text）。
_MLEADER_ATTR = "MLEADER_ATTR"
_MLEADER_TYPES = frozenset({"MLEADER", "MULTILEADER"})
# 不是当前布局的那些布局：块表里的 *Paper_Space0、*Paper_Space1……（开关 cad_other_layouts）。
_OTHER_LAYOUT_RE = re.compile(r"^\*PAPER_SPACE\d+$")
# 不带参数的开关（\L 下划线、\O 上划线、\K 删除线、\N 分栏……）都只有一个字母，
# 后面紧跟的就是正文：写成 [A-Za-z]+ 会把「\LPlan」里的 Plan 一起当格式代码删掉。
_DXF_FORMAT_RE = re.compile(r"\\[A-Za-z](?!\+)")
# DXF's ``\\U+`` escape is a four-hex-digit code unit.  A greedy 4-6 digit
# expression consumes the first letters of an ASCII word after the escape
# (``\\U+4E00Door`` used to become one invalid code point).
_DXF_UNICODE_RE = re.compile(r"\\U\+([0-9A-Fa-f]{4})")
# 老图纸（R2007 之前）里的东亚文字常以「多字节转义」存：\M+ 后一位代码页编号、
# 四位十六进制的双字节编码，例如 \M+5B5A5 是 GBK 的「单」。以前不解码，这些文字
# 看起来是一串 ASCII：语种判定把它当成「已是英文」跳过，整张图的中文一处没翻。
_DXF_MBCS_RE = re.compile(r"\\M\+([1-5])([0-9A-Fa-f]{4})")
_DXF_MBCS_CODECS = {"1": "cp932", "2": "cp950", "3": "cp949", "4": "cp1361", "5": "gbk"}
# 两种转义合在一起：MTEXT 切分时它们都属于正文，不是格式命令。
_DXF_CHAR_ESCAPE_RE = re.compile(r"\\U\+[0-9A-Fa-f]{4}|\\M\+[1-5][0-9A-Fa-f]{4}")
class CadPipelineError(RuntimeError):
    """A recoverable CAD pipeline error with a user-facing message."""


class CadStopRequested(CadPipelineError):
    """Raised when the user stops the task mid-file.

    A subclass so callers that only know ``CadPipelineError`` keep working,
    while the batch runner can record the file as stopped instead of failed.
    """


class CadConverter(Protocol):
    """Adapter used to convert between DWG and an intermediate ASCII DXF."""

    def dwg_to_dxf(self, source: Path, destination: Path) -> Path: ...

    def dxf_to_dwg(self, source: Path, destination: Path) -> Path: ...

    # 实现可以另收 ``version``（ODA 的输出版本名，如 "ACAD2004"）：原图比 2018 格式
    # 老时，流水线按原图版本写回，见 ``dwg_output_version``。


# DWG 文件头前 6 字节 → ODA 输出版本名。比 2000 格式更老的图纸也存成 2000：
# R14 及以前不认后来加的文字和扩展数据，而 2000 格式各版 AutoCAD 都能打开。
_DWG_OUTPUT_VERSIONS = {
    "AC1015": "ACAD2000",
    "AC1018": "ACAD2004",
    "AC1021": "ACAD2007",
    "AC1024": "ACAD2010",
    "AC1027": "ACAD2013",
}
_DWG_OLDEST_OUTPUT = "ACAD2000"
DWG_DEFAULT_OUTPUT = "ACAD2018"


CAD_OUTPUT_VERSIONS = ("source", "2018", "2013", "2010", "2007", "2004", "2000")


def resolve_output_version(source: str | Path, choice: str) -> str | None:
    """「输出图纸版本」设置 → 交给转换工具的版本名；None 表示用默认的 2018 格式。"""
    if choice in CAD_OUTPUT_VERSIONS[1:]:
        return None if f"ACAD{choice}" == DWG_DEFAULT_OUTPUT else f"ACAD{choice}"
    return dwg_output_version(source)


def dwg_output_version(source: str | Path) -> str | None:
    """写回 DWG 用的版本：原图是 2018 以前的格式时返回对应版本名，否则 None（用默认的 2018）。

    以前一律存成 2018 格式，用 AutoCAD 2017 及更早版本的人打不开译好的图纸。
    """
    try:
        with Path(source).open("rb") as stream:
            header = stream.read(6).decode("ascii", errors="replace").upper()
    except OSError:
        return None
    match = re.fullmatch(r"AC(\d{4})", header)
    if not match:
        return None
    if header in _DWG_OUTPUT_VERSIONS:
        return _DWG_OUTPUT_VERSIONS[header]
    return _DWG_OLDEST_OUTPUT if int(match.group(1)) < 1015 else None


# R2007 之前的 DXF 按 $DWGCODEPAGE 声明的 ANSI 代码页存字，国内老图纸基本是
# ANSI_936（GBK）。以前一律按 UTF-8 读，这类图纸整份读不进来。
_DXF_CODEPAGES = {
    "ANSI_874": "cp874",
    "ANSI_932": "cp932",
    "ANSI_936": "gbk",
    "ANSI_949": "cp949",
    "ANSI_950": "cp950",  # 不是 big5：Python 的 big5 缺「墻、裏、恒、銹」这几个字，整张图会读不进来
    "ANSI_1250": "cp1250",
    "ANSI_1251": "cp1251",
    "ANSI_1252": "cp1252",
    "ANSI_1253": "cp1253",
    "ANSI_1254": "cp1254",
    "ANSI_1255": "cp1255",
    "ANSI_1256": "cp1256",
    "ANSI_1257": "cp1257",
    "ANSI_1258": "cp1258",
}
_DXF_EOF_RE = re.compile(rb"(?:^|\n)[ \t]*0[ \t]*\r?\n[ \t]*EOF[ \t]*(?:\r?\n)*\Z")
_DWGCODEPAGE_RE = re.compile(rb"\$DWGCODEPAGE[ \t]*\r?\n[ \t]*3[ \t]*\r?\n[ \t]*([A-Za-z0-9_]+)")


def _dxf_unicode_escape(error: UnicodeEncodeError) -> tuple[str, int]:
    # 代码页里没有的字符（译文里的 é、œ 等）按 DXF 自己的 \U+XXXX 写法存。
    chars = error.object[error.start:error.end]
    return "".join(f"\\U+{ord(char):04X}" for char in chars), error.end


codecs.register_error("dxf_unicode_escape", _dxf_unicode_escape)


def _detect_dxf_encoding(path: Path) -> str:
    """UTF-8 能读就用 UTF-8；否则按头部 $DWGCODEPAGE，没有声明时再试 GBK。"""
    raw = path.read_bytes()
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    match = _DWGCODEPAGE_RE.search(raw)
    candidates = []
    if match:
        declared = _DXF_CODEPAGES.get(match.group(1).decode("ascii").upper())
        if declared:
            candidates.append(declared)
    candidates.append("gbk")
    for encoding in candidates:
        try:
            raw.decode(encoding)
            return encoding
        except UnicodeDecodeError:
            continue
    raise UnicodeError("图纸的文字编码无法识别（不是 UTF-8，也不是图纸里声明的编码或 GBK）。")


def _read_dxf_text(path: Path, encoding: str | None = None) -> str:
    # Disable universal-newline conversion.  DXF group code indentation and
    # CRLF bytes outside edited values are part of the preserved source.
    encoding = encoding or _detect_dxf_encoding(path)
    with path.open("r", encoding=encoding, errors="strict", newline="") as stream:
        return stream.read()


class CadTranslator(Protocol):
    """Translate source strings, optionally using matched terminology."""

    def __call__(self, texts: list[str], glossary: Mapping[str, str]) -> Mapping[str, str]: ...


class CadLanguageTranslator(Protocol):
    """Translate and report each source text's language: ``{原文: (译文, 语种代码)}``."""

    def __call__(self, texts: list[str], glossary: Mapping[str, str]) -> Mapping[str, Any]: ...


# slots：一张大图纸转出来的 DXF 有上千万条记录，不带 slots 时每条多一个 __dict__，
# 156 MB 的 DXF 解析下来要 6 GB 多内存，普通电脑直接卡死在「读取中」。
@dataclass(frozen=True, slots=True)
class DxfRecord:
    code: int
    value: str
    line_ending: str = "\n"
    code_text: str = ""
    code_line_ending: str = ""


@dataclass(frozen=True, slots=True)
class DxfValueRecord:
    """只读用的记录：只有组码和值，没有写回要用的行尾和组码原文。

    写好的译文图纸读回来校验时只数文字、查特性，不再写回；大图纸上千万条，每条少
    三个字段，省下几百 MB。
    """

    code: int
    value: str


@dataclass(frozen=True)
class CadScanSummary:
    """Preflight information used by the CAD page and task manager.

    A DWG is never converted while scanning: the external converter takes
    seconds to minutes per drawing, and the scan is one request with no
    progress.  Its counts are ``None`` with ``counts_pending`` set; the task
    converts and counts it, with log lines and progress.
    """

    path: Path
    filename: str
    format: str
    text_entity_count: int | None
    candidate_count: int | None
    # DWG while no converter is connected: the file cannot be translated yet.
    needs_conversion: bool
    # 候选里程序判断不了语种、翻译时交给模型确认的条数（已计入 candidate_count）。
    uncertain_count: int | None = 0
    counts_pending: bool = False


def _read_scan_records(path: Path) -> list[DxfRecord]:
    """Read a DXF for the preflight counts (DWG is not read here)."""
    if path.suffix.lower() != ".dxf":
        raise CadPipelineError(f"不支持这种图纸格式：{path.suffix}（只支持 DWG 和 DXF）。")
    try:
        return _read_dxf_records(path, read_only=True)
    except UnicodeError as exc:
        raise CadPipelineError("图纸的文字编码无法识别（不是 UTF-8，也不是 GBK 等常见编码）。") from exc


def scan_cad_file(
    path: str | Path,
    *,
    converter_available: bool = False,
    options: CadPipelineOptions | None = None,
    cache: CadDxfCache | None = None,
) -> CadScanSummary:
    """Scan one CAD file without modifying it or creating a translation task.

    DXF is parsed and counted.  DWG is only listed (see ``CadScanSummary``);
    ``converter_available`` says whether a converter is connected, which
    decides ``needs_conversion``.  A DWG already converted into ``cache`` (by
    an earlier per-drawing count) is counted from that conversion.  A DXF (or
    cached conversion) over ``SCAN_PARSE_MAX_BYTES`` is left pending for the
    per-drawing count, unless that count already ran (or cached ``cad.parse_facts``
    is already available).
    """
    options = options or CadPipelineOptions()
    source = Path(path)
    remembered = _remembered_summary(source, options)
    if remembered is not None:
        return remembered
    if source.suffix.lower() == ".dwg":
        cached = cache.lookup(source) if cache else None
        if cached is not None:
            status, summary = cad_parse_cache.scan_dxf_cached(
                cached,
                is_small_enough=_small_enough_to_scan,
                build_facts=lambda p: build_cad_parse_facts_from_dxf(p, read_only=True),
                summarize_facts=lambda facts: _summarize_facts(source, facts, options),
                summarize_direct=lambda p: _summarize_records(source, _read_dxf_records(p, read_only=True), options),
                swallow_os_error=True,
                cache=cache,
            )
            if status == "ok" and summary is not None:
                return _remember_summary(source, options, summary)
            if status == "cache_error":
                cached = None
        return _pending_summary(source, needs_conversion=not converter_available and cached is None)
    if source.suffix.lower() == ".dxf":
        status, summary = cad_parse_cache.scan_dxf_cached(
            source,
            is_small_enough=_small_enough_to_scan,
            build_facts=lambda p: build_cad_parse_facts_from_dxf(p, read_only=True),
            summarize_facts=lambda facts: _summarize_facts(source, facts, options),
            summarize_direct=lambda p: _summarize_records(source, _read_scan_records(p), options),
            cache=cache,
        )
        if status == "ok" and summary is not None:
            return _remember_summary(source, options, summary)
        return _pending_summary(source, needs_conversion=False)
    if not _small_enough_to_scan(source):
        return _pending_summary(source, needs_conversion=False)
    return _remember_summary(source, options, _summarize_records(source, _read_scan_records(source), options))


# 扫描是一次没有进度的请求，界面在它回来之前一直是「读取中」的骨架屏，开始按钮也是灰的。
# 大图纸（转出来上百 MB 的 DXF）不在扫描里解析：留成「待统计」，由逐张统计带着进度去读。
SCAN_PARSE_MAX_BYTES = 16 * 1024 * 1024
# 逐张统计（或之前一次扫描）数过的图纸记在各页面共用的读取记忆里（core/source_stats.py），
# 按 文件 + 大小 + 修改时间 + 影响计数的选项，重扫时直接用，不再解析一遍。
def _small_enough_to_scan(path: Path) -> bool:
    try:
        return path.stat().st_size <= SCAN_PARSE_MAX_BYTES
    except OSError:
        # 读不到大小就照常去读，真读不了由解析给出原因。
        return True


def _pending_summary(source: Path, *, needs_conversion: bool) -> CadScanSummary:
    return CadScanSummary(
        path=source,
        filename=source.name,
        format=source.suffix.lower().lstrip("."),
        text_entity_count=None,
        candidate_count=None,
        needs_conversion=needs_conversion,
        uncertain_count=None,
        counts_pending=True,
    )


def _summary_options_key(options: CadPipelineOptions) -> tuple[object, ...]:
    # 只放影响计数的选项：语言对、图块文字、锁定名单、超长和目标语言判定。
    return (
        options.source_lang,
        options.target_lang,
        options.skip_target_language,
        options.include_block_text,
        options.max_text_length,
        tuple(options.locked_blocks),
        tuple(options.locked_layers),
    )


def _remembered_summary(source: Path, options: CadPipelineOptions) -> CadScanSummary | None:
    summary = SOURCE_STATS_MEMO.get("cad", source, _summary_options_key(options))
    if summary is None:
        return None
    return replace(summary, path=source, filename=source.name)


def _remember_summary(source: Path, options: CadPipelineOptions, summary: CadScanSummary) -> CadScanSummary:
    SOURCE_STATS_MEMO.put("cad", source, summary, _summary_options_key(options))
    return summary


def _summarize_units(source: Path, units: Sequence[CadTextUnit], options: CadPipelineOptions) -> CadScanSummary:
    """文字实体数、待翻译数和拿不准语种的条数（与翻译时的口径一致）。"""
    needs_conversion = False
    candidate_count = 0
    uncertain_count = 0
    for unit in units:
        if (
            len(unit.plain_text) > options.max_text_length
            or not _has_translatable_content(unit.plain_text)
            or unit.derived_from
            or _skip_measurement(unit)
            or not _matches_source_language(strip_cad_controls(unit.plain_text), options.source_lang)
        ):
            continue
        if options.skip_target_language:
            verdict = classify_text_language(strip_cad_controls(unit.plain_text), options.target_lang)
            if verdict == _LANG_TARGET:
                continue
            if verdict == _LANG_UNSURE:
                # 拿不准的照样算待翻译：翻译时由模型确认，已是目标语言的保留原文。
                uncertain_count += 1
        candidate_count += 1
    return CadScanSummary(
        path=source,
        filename=source.name,
        format=source.suffix.lower().lstrip("."),
        text_entity_count=len(units),
        candidate_count=candidate_count,
        needs_conversion=needs_conversion,
        uncertain_count=uncertain_count,
    )


def _summarize_facts(source: Path, facts: CadParseFacts, options: CadPipelineOptions) -> CadScanSummary:
    units = filter_cad_text_units(
        facts,
        include_block_text=options.include_block_text,
        locked_blocks=options.locked_blocks,
        locked_layers=options.locked_layers,
    )
    return _summarize_units(source, units, options)


def _summarize_records(source: Path, records: Sequence[DxfRecord], options: CadPipelineOptions) -> CadScanSummary:
    """文字实体数、待翻译数和拿不准语种的条数（与翻译时的口径一致）。"""
    units = extract_cad_text_units(
        records,
        include_block_text=options.include_block_text,
        locked_blocks=options.locked_blocks,
        locked_layers=options.locked_layers,
    )
    return _summarize_units(source, units, options)


_BLOCK_SAMPLE_COUNT = 3
_BLOCK_SAMPLE_LENGTH = 24


def list_cad_text_containers(records: Sequence[DxfRecord]) -> dict[str, list[dict[str, Any]]]:
    """含文字的图块和图层，供「锁定不翻译」清单勾选。

    图块：有名字的图块（匿名图块 ``*U``/``*D`` 等用户不认识，不列）里直接放了几段
    文字（含属性定义），以及在整张图里被插入了几次；没有文字的图块不列。
    图层：每个图层上有几段文字。

    转换工具会把一些图块改名成 ``$TD_AUDIT_GENERATED_(187B)`` 这样的名字，图框也不例外，
    光看名字认不出是哪个块：每个图块另附 ``sample``，块里的前几段文字，界面列在名字旁边。
    """
    starts = [index for index, record in enumerate(records) if record.code == 0]
    starts.append(len(records))
    block_texts: dict[str, int] = {}
    block_inserts: dict[str, int] = {}
    layer_texts: dict[str, int] = {}
    display_names: dict[str, str] = {}
    block_samples: dict[str, list[str]] = {}
    current_block: str | None = None
    for start, end in zip(starts, starts[1:]):
        if start >= end:
            continue
        typ = records[start].value.strip().upper()
        body = records[start + 1:end]
        if typ == "BLOCK":
            name = next((r.value.strip() for r in body if r.code == 2), "")
            current_block = name.upper() if name and not name.startswith("*") else None
            if current_block:
                display_names.setdefault(current_block, name)
            continue
        if typ == "ENDBLK":
            current_block = None
            continue
        if typ in {"INSERT", "MINSERT"}:
            name = next((r.value.strip() for r in body if r.code == 2), "")
            if name and not name.startswith("*"):
                block_inserts[name.upper()] = block_inserts.get(name.upper(), 0) + 1
                display_names.setdefault(name.upper(), name)
            continue
        if typ not in _TEXT_ENTITY_TYPES and typ not in {"MLEADER", "MULTILEADER"}:
            continue
        if typ == "MINSERT":
            continue
        if current_block:
            block_texts[current_block] = block_texts.get(current_block, 0) + 1
            samples = block_samples.setdefault(current_block, [])
            if len(samples) < _BLOCK_SAMPLE_COUNT:
                raw = "".join(r.value for r in body if r.code == 3 and typ == "MTEXT")
                raw += next((r.value for r in body if r.code == 1), "")
                if typ == "ATTDEF" and not raw.strip():
                    raw = next((r.value for r in body if r.code == 2), "")
                sample = " ".join(_plain_text(raw).split())[:_BLOCK_SAMPLE_LENGTH]
                if sample and sample not in samples:
                    samples.append(sample)
        layer = next((r.value.strip() for r in body if r.code == 8), "0") or "0"
        layer_texts[layer] = layer_texts.get(layer, 0) + 1
    blocks = [
        {
            "name": display_names.get(key, key),
            "texts": count,
            "inserts": block_inserts.get(key, 0),
            "sample": " · ".join(block_samples.get(key, [])),
        }
        for key, count in block_texts.items()
        if block_inserts.get(key, 0)
    ]
    blocks.sort(key=lambda item: (-item["inserts"] * item["texts"], item["name"]))
    layers = [{"name": name, "texts": count} for name, count in layer_texts.items()]
    layers.sort(key=lambda item: (-item["texts"], item["name"]))
    return {"blocks": blocks, "layers": layers}


@dataclass(frozen=True)
class CadInspection:
    summary: CadScanSummary
    blocks: list[dict[str, Any]]
    layers: list[dict[str, Any]]
    # 这次是否真的调用了转换器（False：DXF，或用了缓存）。
    converted: bool = False


def inspect_cad_file(
    path: str | Path,
    *,
    converter: CadConverter | None,
    cache: CadDxfCache | None = None,
    options: CadPipelineOptions | None = None,
) -> CadInspection:
    """Open one drawing (converting a DWG, via ``cache`` when given) and count it.

    这是扫描页「逐张统计」和「扫描图块名」用的：一次只处理一张，界面每处理完一张就
    更新一行，可以随时停下。转换结果存进 ``cache``，开始翻译时直接复用。
    """
    options = options or CadPipelineOptions()
    source = Path(path)

    def _from_facts(facts: CadParseFacts, *, converted: bool) -> CadInspection:
        summary = _remember_summary(source, options, _summarize_facts(source, facts, options))
        return CadInspection(
            summary,
            copy.deepcopy(facts.containers["blocks"]),
            copy.deepcopy(facts.containers["layers"]),
            converted,
        )

    def _from_records(records: Sequence[DxfRecord], *, converted: bool) -> CadInspection:
        summary = _remember_summary(source, options, _summarize_records(source, records, options))
        containers = list_cad_text_containers(records)
        return CadInspection(summary, containers["blocks"], containers["layers"], converted)

    if source.suffix.lower() == ".dwg":
        cached: Path | None = None
        if cache is not None:
            cached = (
                cache.lookup(source, converter=converter)
                if isinstance(cache, CadDxfCache)
                else cache.lookup(source)
            )
        if cached is not None:
            inspection = cad_parse_cache.try_inspect_cached_dxf(
                cached,
                build_facts=lambda p: build_cad_parse_facts_from_dxf(p, read_only=True),
                inspect_facts=lambda facts: _from_facts(facts, converted=False),
                inspect_direct=lambda p: _from_records(_read_dxf_records(p, read_only=True), converted=False),
                cache=cache,
            )
            if inspection is not None:
                return inspection
        if converter is None:
            raise CadPipelineError("翻译 DWG 需要先连接图纸转换工具。")
        with tempfile.TemporaryDirectory(prefix="xl-cad-inspect-") as temporary:
            dxf_path = Path(temporary) / f"{source.stem}.dxf"
            if isinstance(cache, CadDxfCache):
                converted, dxf_sha = cache.get_or_convert(
                    source,
                    dxf_path,
                    converter.dwg_to_dxf,
                    converter=converter,
                    stop_errors=(CadStopRequested,),
                )
                target_dxf = dxf_path
            else:
                converter.dwg_to_dxf(source, dxf_path)
                converted = True
                dxf_sha = ""
                stored = cache.store(source, dxf_path) if cache else None
                target_dxf = stored or dxf_path
            return cad_parse_cache.inspect_dxf_cached(
                target_dxf,
                build_facts=lambda p: build_cad_parse_facts_from_dxf(p, read_only=True),
                inspect_facts=lambda facts: _from_facts(facts, converted=converted),
                inspect_direct=lambda p: _from_records(_read_dxf_records(p, read_only=True), converted=converted),
                dxf_sha256=dxf_sha,
                cache=cache,
            )
    if source.suffix.lower() != ".dxf":
        return _from_records(_read_scan_records(source), converted=False)
    return cad_parse_cache.inspect_dxf_cached(
        source,
        build_facts=lambda p: build_cad_parse_facts_from_dxf(p, read_only=True),
        inspect_facts=lambda facts: _from_facts(facts, converted=False),
        inspect_direct=lambda p: _from_records(_read_scan_records(p), converted=False),
        cache=cache,
    )


def list_cad_files(paths: Iterable[str | Path]) -> list[Path]:
    """Selected DWG/DXF files, with selected directories expanded recursively.

    Nothing is opened or converted; previous translation outputs and CAD work
    folders inside a selected directory are left out.
    """
    files: list[Path] = []
    for raw_path in paths:
        path = Path(raw_path)
        if path.is_dir():
            files.extend(
                candidate
                for candidate in sorted(path.rglob("*"))
                if candidate.is_file()
                and candidate.suffix.lower() in CAD_SUPPORTED_EXTENSIONS
                # 点开头的不是图纸（macOS 在 U 盘、网络盘上的「._文件名」）。
                and not candidate.name.startswith(".")
                and not is_translation_output(candidate)
                and not any(
                    part in {"CAD翻译输出", ".cad-work", ".cad-review"}
                    or part.endswith("_翻译输出")
                    or is_generated_output_dir_name(part)
                    for part in candidate.relative_to(path).parts
                )
            )
        elif (
            path.is_file()
            and path.suffix.lower() in CAD_SUPPORTED_EXTENSIONS
            and not is_translation_output(path)
        ):
            files.append(path)
    return list(dict.fromkeys(files))


def scan_cad_paths(
    paths: Iterable[str | Path],
    *,
    converter_available: bool = False,
    options: CadPipelineOptions | None = None,
    skipped: list[dict[str, str]] | None = None,
    cache: CadDxfCache | None = None,
) -> list[CadScanSummary]:
    """Scan selected CAD files and recursively expand selected directories.

    DWG files are listed without conversion (see ``scan_cad_file``).  When
    ``skipped`` is given, a file that cannot be read is recorded there
    (``{"path", "name", "reason"}``) and the rest of the batch is still
    scanned; without it the first error propagates, as before.
    """
    unique_files = list_cad_files(paths)
    if skipped is None:
        return [
            scan_cad_file(path, converter_available=converter_available, options=options, cache=cache)
            for path in unique_files
        ]
    summaries: list[CadScanSummary] = []
    for path in unique_files:
        try:
            summaries.append(scan_cad_file(path, converter_available=converter_available, options=options, cache=cache))
        except Exception as exc:  # noqa: BLE001 - one unreadable drawing must not hide the others
            skipped.append({"path": str(path), "name": path.name, "reason": str(exc) or exc.__class__.__name__})
    return summaries


@dataclass
class CadTranslationStats:
    scanned_entities: int = 0
    candidate_entities: int = 0
    skipped_target_language: int = 0
    # 程序拿不准、交给模型确认语种的文字条数，以及其中模型确认已是目标语言、保留原文的条数。
    language_checked: int = 0
    kept_target_language: int = 0
    memory_hits: int = 0
    glossary_hits: int = 0
    ai_translated: int = 0
    untranslated: int = 0
    changed: int = 0
    # 待翻译里没改动、原样保留的文字条数：模型确认已是目标语言，或双语时译文与原文相同。
    # 页面上的「待翻译」= changed + kept_units + 没拿到译文的条数，任务记录靠它对上那个数。
    kept_units: int = 0
    replacement_characters: int = 0
    # 超长等确实处理不了的文字；会让文件进入"需复核"。
    unsupported_entities: int = 0
    unknown_entity_count: int = 0
    residual_foreign_text_count: int = 0
    # 纯数字/符号、标注占位符、不属于所选源语言的文字：正常跳过，不需要复核。
    skipped_non_text: int = 0
    skipped_other_language: int = 0
    # 「已是目标语言」里其实没有成词文字的那部分：门窗编号、轴号、型号、尺寸（C1518、1/B、3100X2100mm）。
    skipped_codes: int = 0
    kept_formulas: int = 0  # 整条是尺寸公式、原样保留的
    # 译文比原文长、会压到同一行相邻文字，写回时缩小了字宽或字高的条数。
    layout_fitted: int = 0
    # 其中缩到最小比例仍放不下、需要人看一眼的条数。
    layout_unresolved: int = 0
    # 缩到最小比例一行仍放不下、在原处折成两行的条数（第二行是新增的单行文字）。
    layout_wrapped: int = 0
    # 落在锁定图块 / 锁定图层里、按用户要求原样保留的文字条数（不计入文字实体）。
    locked_texts: int = 0
    # 双语显示时新增的译文文字条数（单行文字的译文另起一行）。
    bilingual_added: int = 0
    # 写完读回来逐段核对，和写进去的对不上（少了字、整段不见）的文字条数。
    content_lost: int = 0
    # 存 2018 以前的 DWG 前，分栏的多行文字按原图的分栏拆成每栏一段：新增的段数。
    column_pieces_added: int = 0
    # 分栏说明的英文原位缩到最小比例仍放不下、放到图框外「设计说明英文译文」里的条数。
    bilingual_outside: int = 0
    # 分栏说明的英文原位放不下、图框外也没有空地，没写进图纸的条数（整段英文列在报告里）。
    bilingual_omitted: int = 0
    # 双语放不下、原文也缩小了的条数（见 core.cad_source_shrink）。
    source_scaled: int = 0
    # 按设置该存的 DWG 版本（如 ACAD2007）存了会丢字、改存成 2018 时，记下原来要存的版本。
    output_version_fallback: str = ""
    # 为什么改存 2018：译文里有原图代码页没有的字母、分栏的多行文字，或空（说不清）。
    output_version_fallback_reason: str = ""
    # 改用兼容字体写回的译文条数。
    restyled: int = 0
    # 译文未采用记忆库「始终采用」词条设定译法（重译后仍不符）、标记需复核的条数。
    term_not_applied: int = 0
    # 拆开写的文字合成整句翻的组数，和写回时删掉的多余实体数（开关 cad_text_merge）。
    text_merged: int = 0
    merged_removed: int = 0
    # CAD 排版第 2 步（开关 cad_layout_units）：原图已有目标语言对照、没再翻的条数（其中只看得出挨得近、
    # 列复核的条数）；GBK 被当西文存的老编码中文、还原后翻译的条数。
    existing_translation: int = 0
    existing_translation_review: int = 0
    legacy_text_restored: int = 0
    # 改写成中文的老编码乱码条数（开关 cad_layout_units）。
    legacy_text_repaired: int = 0


@dataclass
class CadProgress:
    stage: str
    done: int
    total: int
    percent: float
    message: str = ""
    # 运行日志的级别（INFO / OK / WARN / ERROR），只在有 message 时有意义。
    level: str = "INFO"


@dataclass
class _WriteOutcome:
    """``CadPipeline._write_translations`` 写完一遍后，后面核对和报告要用的东西。"""

    written: Mapping[str, str]
    unchanged: set[str]
    layout_unresolved: list[dict[str, str]]
    source_scaled: list[dict[str, Any]]
    bilingual_outside: list[dict[str, Any]]
    bilingual_omitted: list[dict[str, Any]]
    v3_replaced_source_units: int
    # 改过字的多重引线（按 0 记录认）：写盘前删掉它们存着的旧图形缓存。
    changed_leaders: set[int]
    # 改写成中文的老编码乱码：[{"handle", "garbled", "restored"}]。
    legacy_repaired: list[dict[str, str]] = field(default_factory=list)
    # V3 双语的译文图层 → 原图层。
    companion_sources: Mapping[str, str] = field(default_factory=dict)


@dataclass
class CadTranslationResult:
    source: Path
    output: Path
    work_dxf: Path
    manifest: Path
    report: Path
    stats: CadTranslationStats
    unresolved: list[dict[str, str]] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)
    summary: Path | None = None
    # 译文已写入、但未采用记忆库「始终采用」词条设定译法的文字：{source, reason}，需复核。
    term_review: list[dict[str, str]] = field(default_factory=list)
    # 规则没过、模型复查判意思一致而采用的文字：{source, translation, reason}，不需复核。
    review_accepted: list[dict[str, str]] = field(default_factory=list)
    # 复查几轮仍没通过、写入最后一版译文的文字：{source, translation, reason}（reason 是复查意见），需复核。
    review_drafts: list[dict[str, str]] = field(default_factory=list)
    # 译文已写入、但关键信息对不上或补译后仍夹着原文的文字：{source, translation, kind, problem, reason}，需复核。
    # kind 对应 _QUALITY_PROBLEMS 中的报告类别。
    quality_review: list[dict[str, str]] = field(default_factory=list)
    # 写完读回来和写进去对不上的文字：{source, written_chars, found_chars}，需复核。
    content_lost: list[dict[str, Any]] = field(default_factory=list)
    # 分栏说明的英文原位放不下、放到图框外的：{source, translation, entity, side}。
    bilingual_outside: list[dict[str, Any]] = field(default_factory=list)
    # 分栏说明的英文原位、图框外都放不下，没写进图纸的：{source, translation, entity, omitted}，需复核。
    bilingual_omitted: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class CadPipelineOptions:
    source_lang: str = "auto"
    target_lang: str = "zh"
    skip_target_language: bool = True
    keep_work_dxf: bool = True
    include_block_text: bool = True
    max_text_length: int = 12000
    verify_roundtrip: bool = True
    scan_replacement_chars: bool = True
    check_entity_counts: bool = True
    scan_residual: bool = True
    copy_related_files: bool = False
    # 译文会压到同一行相邻文字时缩小字宽/字高（见 core.cad_layout）。
    fit_layout: bool = True
    # 放不下时先缩到默认比例，再按 0.1 一档缩到最小比例（字高 × 字宽的整体比例）。
    fit_default_scale: float = 0.7
    fit_min_scale: float = 0.4
    # 锁定不翻译的图块名 / 图层名（大小写不敏感，可用 * ? 通配），见 parse_lock_patterns。
    locked_blocks: tuple[str, ...] = ()
    locked_layers: tuple[str, ...] = ()
    # translation 纯译文；source_first 原文在上、译文在下；translation_first 译文在上；
    # layered 分图层：原文、仅译文、双语（原文在上）各放一个图层，可切换（见 core.cad_layers）。
    display_mode: str = "translation"
    # 分图层时打开图纸默认显示、复制布局用哪一版：translation 仅译文 / bilingual 双语。
    layered_default: str = "bilingual"
    # 分图层时另外两层冻结并锁住（发给对方前用），否则只关掉。
    layered_lock_others: bool = False
    # compatible：译文改用 AutoCAD 自带字体（见 core.cad_writeback）；original：沿用原样式。
    translation_font: str = "original"
    # DWG 译文图纸存成哪个版本：source 跟随原图（比 2000 老的存 2000），或 2018/2013/…/2000。
    output_version: str = "source"
    # 分栏说明的英文原位放不下、挪到图框外时，挨个试图框四边的顺序（见 core.cad_columns.outside_order）。
    outside_order: tuple[str, ...] = OUTSIDE_SIDES
    # 双语时只缩译文仍放不下（或译文要小于原文 6 成）：这一列原文也按 90/80/70/60% 缩（见 core.cad_source_shrink）。
    shrink_source: bool = True
    # 双语对照模式下设计说明块的排版方式：auto / dual_column / interleaved / sidecar。
    notes_layout_mode: str = "auto"
    # 是否启用 V3 等大双语排版引擎（设计说明四模式 + 封闭格 B3 + 局部标注 C3 + 伴生图层）。
    # 底层默认 False 保持既有底层单元测试向后兼容；所有应用/API/任务运行入口默认传 True。
    bilingual_v3: bool = False


_DXF_READ_CHUNK = 4 * 1024 * 1024


def _read_dxf_records(path: Path, encoding: str | None = None, *, read_only: bool = False) -> list[DxfRecord]:
    """Read and parse a DXF in chunks: ``_parse_dxf`` of the whole file, without holding its text.

    整份读成一个字符串，带中文的大图纸要占文件大小的两到四倍内存，而且解析完也
    还不回系统；分块读、边读边解析，结果完全相同。编码不对时抛 UnicodeError，同
    ``_read_dxf_text``。``read_only`` 时记录是 :class:`DxfValueRecord`（不能写回）。
    """
    encoding = encoding or _detect_dxf_encoding(path)
    with path.open("r", encoding=encoding, errors="strict", newline="") as stream:
        return _parse_dxf_chunks(iter(lambda: stream.read(_DXF_READ_CHUNK), ""), read_only=read_only)


def _parse_dxf(text: str) -> list[DxfRecord]:
    return _parse_dxf_chunks((text,))


def _parse_dxf_chunks(chunks: Iterable[str], *, read_only: bool = False) -> list[DxfRecord]:
    # DXF 只按 \n（或 \r\n）分行。str.splitlines 还会在 \x0b、\x1c、\x85、
    # 和单独的 \r 处断开，文字里带这类字符的正常图纸会被错位成「格式无法识别」。
    #
    # 逐行用 find 往后走，不先把整份文件切成行列表：大图纸有两千万行，行列表本身
    # 就要好几 GB。组码只有几百种，重复的短值（0、0.0、图层名、AcDbEntity…）
    # 也大量重复，都共用同一个字符串对象，内存再省一半。
    # read_only 时装的是 DxfValueRecord，读的地方只用 code 和 value。
    records: list[Any] = []
    codes: dict[str, tuple[int, str]] = {}
    short_values: dict[str, str] = {}
    pending = ""
    for chunk in chunks:
        if not chunk:
            continue
        pending = pending + chunk if pending else chunk
        consumed = _parse_dxf_pairs(pending, records, codes, short_values, final=False, read_only=read_only)
        pending = pending[consumed:]
    _parse_dxf_pairs(pending, records, codes, short_values, final=True, read_only=read_only)
    # 被截断的图纸（拷贝中断、网盘没同步完）照样能逐行配对解析，只是后半截没了：
    # 不拦的话它会以「0 个文字实体」通过扫描，任务里还标成「已生成」，产物是一份
    # 同样残缺的 DXF。开了 SECTION 却没有收尾的 ENDSEC，就是没读完的文件。
    opened = sum(1 for record in records if record.code == 0 and record.value.strip() == "SECTION")
    closed = sum(1 for record in records if record.code == 0 and record.value.strip() == "ENDSEC")
    if opened > closed:
        raise CadPipelineError("图纸文件不完整，可能已损坏或未完整复制，未处理。")
    return records


def _parse_dxf_pairs(
    text: str,
    records: list[Any],
    codes: dict[str, tuple[int, str]],
    short_values: dict[str, str],
    *,
    final: bool,
    read_only: bool = False,
) -> int:
    """Append the complete code/value line pairs of ``text``; return how much was used.

    ``final`` 为假时 ``text`` 后面还有内容：不完整的最后一对留给下一块。
    """
    append = records.append
    find = text.find
    end = len(text)
    position = 0
    while position < end:
        code_end = find("\n", position)
        value_end = find("\n", code_end + 1) if code_end >= 0 else -1
        if not final and value_end < 0:
            break
        if code_end < 0 or code_end + 1 >= end:
            # 组码行后面没有值行：行数是奇数。
            raise CadPipelineError("图纸中有一段内容格式无法识别，可能已损坏，未处理。")
        if value_end < 0:
            # 最后一行没有换行符：原样保留，不带行尾。
            value = text[code_end + 1:]
            ending = ""
            value_end = end
        else:
            value = text[code_end + 1:value_end]
            ending = "\n"
            if value.endswith("\r"):
                value = value[:-1]
                ending = "\r\n"
        code_text = text[position:code_end]
        code_ending = "\n"
        if code_text.endswith("\r"):
            code_text = code_text[:-1]
            code_ending = "\r\n"
        parsed = codes.get(code_text)
        if parsed is None:
            try:
                code = int(code_text)
            except ValueError as exc:
                logger.debug(f"[CAD] DXF 代码行无效：{code_text!r}")
                raise CadPipelineError("图纸中有一段内容格式无法识别，可能已损坏，未处理。") from exc
            parsed = codes[code_text] = (code, code_text)
        if len(value) <= 16:
            value = short_values.setdefault(value, value)
        append(DxfValueRecord(parsed[0], value) if read_only else DxfRecord(parsed[0], value, ending, parsed[1], code_ending))
        position = value_end + 1
    return position


def _record_text(record: DxfRecord) -> str:
    code = record.code_text or str(record.code)
    code_eol = record.code_line_ending or record.line_ending or "\n"
    return f"{code}{code_eol}{record.value}{record.line_ending}"


def _serialize_dxf(records: Iterable[DxfRecord]) -> str:
    return "".join(map(_record_text, records))


def _write_dxf_records(path: Path, records: Sequence[DxfRecord], encoding: str = "utf-8") -> None:
    """Write ``_serialize_dxf(records)`` to ``path`` in slices.

    整份拼成一个字符串再写，大图纸要多占两份文件大小的内存（上千万个小片段加拼好的
    结果）；分段拼、分段写，结果逐字节相同。按源文件的编码写回：老格式 DXF 改存成
    UTF-8，CAD 软件会按头部声明的代码页去读，中文就成了乱码。
    """
    errors = "strict" if encoding == "utf-8" else "dxf_unicode_escape"
    step = 65536
    with path.open("w", encoding=encoding, errors=errors, newline="") as stream:
        for start in range(0, len(records), step):
            stream.write("".join(map(_record_text, records[start:start + step])))


def _decode_mbcs_escape(match: re.Match[str]) -> str:
    try:
        return bytes.fromhex(match.group(2)).decode(_DXF_MBCS_CODECS[match.group(1)])
    except (UnicodeDecodeError, ValueError):
        # 解不出来就原样留着：宁可当成看不懂的文字，也不能凭空变成别的字。
        return match.group(0)


_MTEXT_STACK_RE = re.compile(r"\\[Ss]([^;]*);")
_MTEXT_STYLE_CMD_RE = re.compile(r"\\[fFhHwWcCaAtTqQp][^;]*;")
_PLAIN_SENTINEL_RE = re.compile(r"\x00(\d+)\x00")


def _decode_dxf_unicode_for_plain(match: re.Match[str]) -> str:
    codepoint = int(match.group(1), 16)
    return chr(codepoint) if should_decode_dxf_unicode(codepoint, match.string, match.end()) else match.group(0)


def _plain_text(value: str) -> str:
    """Decode DXF Unicode/multibyte escapes and remove inline formatting for matching.

    Preserves CAD dynamic fields (``%<\\...>%``), MTEXT stacked tolerances/fractions
    (``\\S...;``), escaped literals / non-breaking spaces (``\\\\``, ``\\{``, ``\\}``,
    ``\\~``), and engineering-symbol ``\\U+XXXX`` escapes so downstream freezing and
    QA checks see them verbatim.
    """
    saved: list[str] = []
    out: list[str] = []
    pos = 0
    length = len(value)
    while pos < length:
        char = value[pos]
        if char == "%" and value.startswith("%<\\", pos):
            field_end = scan_field_end(value, pos)
            if field_end is not None:
                out.append(f"\x00{len(saved)}\x00")
                saved.append(value[pos:field_end])
                pos = field_end
                continue
        if char == "\\":
            if pos + 1 < length and value[pos + 1] in "~\\{}":
                out.append(f"\x00{len(saved)}\x00")
                saved.append(value[pos:pos + 2])
                pos += 2
                continue
            stack_match = _MTEXT_STACK_RE.match(value, pos)
            if stack_match:
                decoded_stack = _DXF_UNICODE_RE.sub(_decode_dxf_unicode_for_plain, stack_match.group(0))
                decoded_stack = _DXF_MBCS_RE.sub(_decode_mbcs_escape, decoded_stack)
                out.append(f"\x00{len(saved)}\x00")
                saved.append(decoded_stack)
                pos = stack_match.end()
                continue
        out.append(char)
        pos += 1
    cleaned = "".join(out)
    cleaned = _DXF_UNICODE_RE.sub(_decode_dxf_unicode_for_plain, cleaned)
    cleaned = _DXF_MBCS_RE.sub(_decode_mbcs_escape, cleaned)
    cleaned = cleaned.replace("\\P", "\n")
    # MTEXT style commands carry parameters up to ``;`` (for example
    # ``\fArial|b0;``). Removing only the initial letter leaves font names in
    # the sentence and causes them to be sent to the translator.
    cleaned = _MTEXT_STYLE_CMD_RE.sub("", cleaned)
    cleaned = _DXF_FORMAT_RE.sub("", cleaned)
    cleaned = cleaned.replace("{", "").replace("}", "")
    if saved:
        cleaned = _PLAIN_SENTINEL_RE.sub(
            # 文字里自带的 \x00数字\x00 不是这里放进去的，原样留着。
            lambda m: saved[int(m.group(1))] if int(m.group(1)) < len(saved) else m.group(0), cleaned,
        )
    return cleaned.strip()


def _mtext_runs(value: str) -> tuple[CadTextRun, ...]:
    """Return visible MTEXT runs while retaining every control byte.

    Formatting commands and braces are delimiters.  ``\\P`` is retained as a
    paragraph boundary in the assembled value but does not become a prompt.
    Dynamic fields (``%<\\...>%``), escaped literals / ``\\~``, and pure-numeric
    stacked tolerances/fractions (``\\S+0.05^-0.02;``) stay intact inside the run
    so they are frozen atomically; text-bearing stacks (``\\S上^下;``) emit their
    inner text sides as separate runs while keeping ``\\S``, separator and ``;``.
    The offsets refer to the original assembled group-1/group-3 string.
    """
    runs: list[CadTextRun] = []
    i = 0
    start: int | None = None
    length = len(value)
    while i < length:
        if value[i] == "%" and value.startswith("%<\\", i):
            field_end = scan_field_end(value, i)
            if field_end is not None:
                if start is None:
                    start = i
                i = field_end
                continue
        if value[i] == "\\":
            unicode_escape = _DXF_CHAR_ESCAPE_RE.match(value, i)
            if unicode_escape:
                if start is None:
                    start = i
                i = unicode_escape.end()
                continue
            if i + 1 < length and value[i + 1] in "~\\{}":
                if start is None:
                    start = i
                i += 2
                continue
            stack_match = _MTEXT_STACK_RE.match(value, i)
            if stack_match:
                body = stack_match.group(1)
                if not stack_has_translatable_text(body):
                    if start is None:
                        start = i
                    i = stack_match.end()
                    continue
                if start is not None and start < i:
                    plain = _plain_text(value[start:i])
                    if plain:
                        runs.append(CadTextRun(start, i, plain))
                    start = None
                body_start = i + 2
                body_end = stack_match.end() - 1
                sep_rel = _find_stack_separator(body)
                if sep_rel is not None:
                    sides = ((body_start, body_start + sep_rel), (body_start + sep_rel + 1, body_end))
                else:
                    sides = ((body_start, body_end),)
                for side_start, side_end in sides:
                    if side_start < side_end:
                        side_plain = _plain_text(value[side_start:side_end])
                        if side_plain:
                            runs.append(CadTextRun(side_start, side_end, side_plain))
                i = stack_match.end()
                continue
            if start is not None and start < i:
                plain = _plain_text(value[start:i])
                if plain:
                    runs.append(CadTextRun(start, i, plain))
                start = None
            m = _MTEXT_STYLE_CMD_RE.match(value, i)
            if m:
                i = m.end()
                continue
            if value[i:i + 2] == "\\P":
                i += 2
                continue
            m = re.match(r"\\[A-Za-z]", value[i:])
            if m:
                i += len(m.group(0))
                continue
        if value[i] in "{}":
            if start is not None and start < i:
                plain = _plain_text(value[start:i])
                if plain:
                    runs.append(CadTextRun(start, i, plain))
                start = None
            i += 1
            continue
        if start is None:
            start = i
        i += 1
    if start is not None and start < length:
        plain = _plain_text(value[start:])
        if plain:
            runs.append(CadTextRun(start, length, plain))
    return _join_split_runs(value, runs)


# 两段文字之间只隔着这些（换字体、字高、颜色、下划线、括号）时，看上去就是连在一起的一句话。
# \P 换行与 \S 堆叠不算：各自保持结构边界。
_INLINE_GAP_RE = re.compile(r"(?:\\[fFhHwWcCaAtTqQ][^;]*;|\\[LlOoKk]|[{}])*")


def _join_split_runs(value: str, runs: Sequence[CadTextRun]) -> tuple[CadTextRun, ...]:
    """把被格式代码切开的同一句话合成一个 run。

    「平面图」中间夹一个换字体的代码时，以前拆成「平面」「图」分别翻译，拼回去成了
    「Vue en planDessin」。
    """
    out: list[CadTextRun] = []
    group: list[CadTextRun] = []

    def flush() -> None:
        if not group:
            return
        if len(group) == 1:
            out.append(group[0])
        else:
            raw = "".join(value[run.start:run.end] for run in group)
            out.append(CadTextRun(
                group[0].start, group[-1].end, _plain_text(raw), tuple((run.start, run.end) for run in group),
            ))
        group.clear()

    for run in runs:
        if group and _INLINE_GAP_RE.fullmatch(value[group[-1].end:run.start]):
            group.append(run)
            continue
        flush()
        group.append(run)
    flush()
    return tuple(out)


def _record_copy(record: DxfRecord, *, value: str, code: int | None = None) -> DxfRecord:
    target_code = record.code if code is None else code
    if target_code == record.code:
        code_text = record.code_text or str(record.code)
    elif record.code_text:
        code_text = str(target_code).rjust(len(record.code_text))
    else:
        code_text = str(target_code)
    return DxfRecord(
        target_code,
        value,
        record.line_ending,
        code_text,
        record.code_line_ending or record.line_ending,
    )


def _looks_like_metadata(entity_type: str, text: str, codes: Sequence[int]) -> bool:
    if entity_type == "ATTDEF" and codes and all(code == 3 for code in codes):
        # Group 3 is an attribute prompt/tag in ATTDEF.  Group 1 is rendered
        # default text and remains eligible.
        return True
    if entity_type == "MINSERT":
        return True
    stripped = text.lstrip()
    if stripped.startswith("(setq"):
        return True
    # 「((3)+(4))合计」这样带汉字的（存成了西文乱码的也算）是图上的字，不是程序代码。
    return (
        stripped.startswith("((")
        and not _NON_LATIN_SCRIPT_RE.search(stripped)
        and _legacy_chinese(stripped) is None
    )


# 用户写锁定名单时常用的分隔符。图块名、图层名本身不能含这些字符（AutoCAD 的命名规则
# 不允许 , ; / 等），所以可以放心拆；中文逗号、顿号也照收。
_LOCK_SPLIT_RE = re.compile(r"[,;/\n\r\t，、；]+")


def _in_embedded_text(records: Sequence[DxfRecord], index: int) -> bool:
    """这条记录是不是在块属性里嵌着的多行文字那一份（``101`` 之后）。"""
    while index > 0 and records[index].code != 0:
        if records[index].code == 101:
            return True
        index -= 1
    return False


def parse_lock_patterns(value: str | Iterable[str] | None) -> tuple[str, ...]:
    """把用户写的锁定名单拆成去重后的名字/通配符（统一大写）。"""
    if not value:
        return ()
    parts = _LOCK_SPLIT_RE.split(value) if isinstance(value, str) else [str(item) for item in value]
    return tuple(dict.fromkeys(part.strip().upper() for part in parts if part and part.strip()))


def _matches_any(name: str, patterns: Sequence[str]) -> bool:
    upper = name.strip().upper()
    return any(fnmatch.fnmatchcase(upper, pattern) for pattern in patterns)


@dataclass
class CadLockReport:
    """锁定名单在一张图里的命中情况，用来在报告里提醒「名字写错、一个都没匹配到」。"""

    locked_texts: int = 0
    # 每个锁定名命中了几个图块 / 几段文字（图层）。
    block_matches: dict[str, int] = field(default_factory=dict)
    layer_matches: dict[str, int] = field(default_factory=dict)
    # 图上有、但不当成文字单位的（``((``、``(setq`` 开头的程序代码，只有格式代码的）：各段的纯文字。
    # 写完核对条数时用：译文碰巧长成这样时，读回来也归在这里，不算少了一段。
    hidden_texts: list[str] = field(default_factory=list)


def _table_block_name(records: Sequence[DxfRecord], start: int, end: int) -> str:
    """ACAD_TABLE 显示用的匿名图块名（AcDbBlockReference 里的组码 2），大写。

    AcDbTable 部分里的组码 2 是单元格长文字的分段，不是图块名。
    """
    for record in records[start + 1:end]:
        if record.code == 100 and record.value.strip() == "AcDbTable":
            break
        if record.code == 2:
            return record.value.strip().upper()
    return ""


def extract_cad_raw_entities(records: Sequence[DxfRecord]) -> CadParseFacts:
    """Single-pass, option-independent extraction of raw CAD text entities and structure.

    Both ``extract_cad_text_units`` and ``extract_cad_core_facts`` run through this
    function so cache-on and cache-off share one exact set of extraction rules.
    """
    other_layouts = is_enabled(CAD_OTHER_LAYOUTS)
    dimension_text = is_enabled(CAD_DIMENSION_TEXT)
    mleader_text = is_enabled(CAD_MLEADER_TEXT)
    starts = [i for i, record in enumerate(records) if record.code == 0]
    entity_count = len(starts)
    starts.append(len(records))
    section_by_record: list[str] = [""] * len(records)
    section = ""
    pending_section = False
    tables_start = -1
    tables_end = -1
    tables_entity_count = 0
    section_start_candidate = -1
    is_previously_translated = False
    for index, record in enumerate(records):
        code = record.code
        if code == 1001 and not is_previously_translated:
            if record.value.strip().upper() == APP_NAME:
                is_previously_translated = True
        if code == 0:
            val_upper = record.value.strip().upper()
            if val_upper == "SECTION":
                pending_section = True
                section_start_candidate = index
            elif val_upper == "ENDSEC":
                if section == "TABLES" and tables_end < 0:
                    tables_end = index
                section = ""
                pending_section = False
            elif section == "TABLES" and tables_end < 0:
                tables_entity_count += 1
        elif pending_section and code == 2:
            section = record.value.strip().upper()
            if section == "TABLES" and tables_start < 0:
                tables_start = section_start_candidate
                tables_entity_count = 1
            pending_section = False
        section_by_record[index] = section

    # Resolve layer visibility and block reachability before selecting text.
    # This prevents a BLOCKS section containing unused attribute definitions
    # from inflating the candidate list.
    hidden_layers: set[str] = set()
    table_name: str | None = None
    in_table = False
    for i, record in enumerate(records):
        val = record.value.strip().upper()
        if record.code == 0 and val == "TABLE":
            in_table = True
            table_name = None
        elif in_table and record.code == 2:
            table_name = val
        elif in_table and record.code == 70 and table_name == "LAYER":
            try:
                if int(record.value.strip()) & 1:
                    # The preceding code 2 is the layer name.
                    for prior in reversed(records[:i]):
                        if prior.code == 2:
                            hidden_layers.add(prior.value.strip().upper())
                            break
            except ValueError as exc:
                logger.debug(f"[CAD] 忽略无法解析的图层标志 70：{exc!r}")
        elif record.code == 0 and val == "ENDTAB":
            in_table = False
            table_name = None

    block_ranges: dict[str, tuple[int, int]] = {}
    referenced_blocks: set[str] = set()
    table_blocks: set[str] = set()
    # 图块里又插了哪些图块（嵌套），以及每个图块被插在哪些图层上。
    nested_inserts: dict[str, set[str]] = {}
    insert_layers: dict[str, set[str]] = {}
    # 尺寸标注的 *D 匿名图块 → 这个标注实体的起点（开关 cad_dimension_text）。
    dimension_owner: dict[str, int] = {}
    current_block: str | None = None
    block_start = 0
    for start, end in zip(starts, starts[1:]):
        if start >= end:
            continue
        typ = records[start].value.strip().upper()
        if dimension_text and typ in _DIMENSION_TYPES:
            name = next((r.value.strip().upper() for r in records[start + 1:end] if r.code == 2), "")
            if name.startswith("*"):
                dimension_owner.setdefault(name, start)
            continue
        if typ == "BLOCK":
            name = next((r.value.strip().upper() for r in records[start + 1:end] if r.code == 2), "")
            current_block = name
            block_start = start
        elif typ == "ENDBLK" and current_block:
            block_ranges[current_block] = (block_start, end)
            current_block = None
        elif typ in {"INSERT", "MINSERT", "ACAD_TABLE"}:
            name = (
                _table_block_name(records, start, end) if typ == "ACAD_TABLE"
                else next((r.value.strip().upper() for r in records[start + 1:end] if r.code == 2), "")
            )
            if name:
                referenced_blocks.add(name)
                if typ == "ACAD_TABLE":
                    table_blocks.add(name)
                if current_block:
                    nested_inserts.setdefault(current_block, set()).add(name)
                layer = next((r.value.strip().upper() for r in records[start + 1:end] if r.code == 8), "0")
                insert_layers.setdefault(name, set()).add(layer)

    reachable_ranges = [block_ranges[name] for name in referenced_blocks if name in block_ranges]
    # 表格显示的字在它自己的匿名图块（*T…）里：用户眼里这是图上的表格，不是「图块内文字」，
    # 关掉「翻译图块内文字」也照翻。
    table_ranges = [block_ranges[name] for name in table_blocks if name in block_ranges]
    reachable_ranges.extend(
        block_ranges[name] for name in ("*MODEL_SPACE", "*PAPER_SPACE") if name in block_ranges
    )
    # 别的布局和尺寸标注显示的字：用户眼里都是图上的字，关掉「翻译图块内文字」也照翻（和表格一样）。
    layout_ranges = [
        block_ranges[name] for name in block_ranges if other_layouts and _OTHER_LAYOUT_RE.match(name)
    ]
    dimension_ranges = [
        (block_ranges[name], owner) for name, owner in dimension_owner.items() if name in block_ranges
    ]
    always_ranges = table_ranges + layout_ranges

    # ATTRIB 跟在所属 INSERT 后面，直到 SEQEND：记下每段属性归哪个插入。
    owner_insert: dict[int, tuple[str, str]] = {}
    current_insert: tuple[str, str] | None = None
    for start, end in zip(starts, starts[1:]):
        if start >= end:
            continue
        typ = records[start].value.strip().upper()
        if typ in {"INSERT", "MINSERT"}:
            current_insert = (
                next((r.value.strip().upper() for r in records[start + 1:end] if r.code == 2), ""),
                next((r.value.strip().upper() for r in records[start + 1:end] if r.code == 8), "0"),
            )
        elif typ == "ATTRIB" and current_insert is not None:
            owner_insert[start] = current_insert
        else:
            current_insert = None

    raw_entities: list[CachedCadEntity] = []
    for entity_no, (start, end) in enumerate(zip(starts, starts[1:])):
        if start >= end:
            continue
        entity_type = records[start].value.strip().upper()
        if (
            entity_type not in _TEXT_ENTITY_TYPES
            and entity_type not in _MLEADER_TYPES
            and not (dimension_text and entity_type in _EXTRA_DIMENSION_TYPES)
        ):
            continue
        dimension_of = 0
        requires_block_text = False
        if section_by_record[start] == "BLOCKS":
            dimension_of = next(
                (owner for (lo, hi), owner in dimension_ranges if lo <= start < hi), 0,
            ) if entity_type in {"TEXT", "MTEXT"} else 0
            if dimension_of:
                pass
            elif any(lo <= start < hi for lo, hi in always_ranges):
                pass
            elif not any(lo <= start < hi for lo, hi in reachable_ranges):
                continue
            else:
                requires_block_text = True
        entity_flags = {record.code: record.value for record in records[start + 1:end] if record.code in {60, 70}}
        if str(entity_flags.get(60, "")).strip() == "1":
            continue
        if entity_type == "ATTDEF":
            try:
                if int(str(entity_flags.get(70, "0")).strip()) & 1:
                    continue
            except ValueError as exc:
                logger.debug(f"[CAD] 忽略无法解析的 ATTDEF 标志 70：{exc!r}")
        layer = next((record.value.strip().upper() for record in records[start + 1:end] if record.code == 8), "")
        if layer in hidden_layers:
            continue
        fields: list[int] = []
        if entity_type in _MLEADER_TYPES:
            # MLEADER stores displayed text in CONTEXT_DATA as the first 304
            # before the LEADER_LINE 302/303 structures.  Later 304 values
            # describe leader geometry/metadata and must not be translated.
            # AutoCAD 和转换工具写的是「CONTEXT_DATA{」（带花括号），开关 cad_mleader_text 开着时也认。
            context_started = False
            for index in range(start + 1, end):
                record = records[index]
                if record.code == 300 and (
                    record.value.strip().upper() == "CONTEXT_DATA"
                    or (mleader_text and record.value.strip().upper() == "CONTEXT_DATA{")
                ):
                    context_started = True
                    continue
                if not context_started:
                    continue
                if record.code in {302, 303}:
                    break
                if record.code == _MLEADER_TEXT_CODE:
                    fields.append(index)
                    break
        else:
            allowed_codes = {1} if entity_type in {"ATTRIB", "ATTDEF"} | _DIMENSION_TYPES else {1, 3}
            if entity_type in ATTRIBUTE_TYPES:
                # 多行块属性存了两份字：只取图上显示的那份，另一份写回时跟着改。
                fields = shown_fields(records, start, end, _plain_text)
            if not fields:
                for index in range(start + 1, end):
                    if records[index].code in allowed_codes:
                        fields.append(index)
            if entity_type == "ATTDEF" and section_by_record[start] != "BLOCKS" and not any(
                _plain_text(records[index].value) for index in fields
            ):
                # 直接放在图上（不在图块定义里）、默认值为空的属性定义，图上显示的是它的标记：
                # 「标准段剖面」这类视图标题（反馈 #23）。翻译标记，写回时改成一行普通文字
                # （见 _loose_attdefs_as_text：标记里不能有空格）。
                fields = [index for index in range(start + 1, end) if records[index].code == 2][:1]
        # 图块属性值排在 CONTEXT_DATA 的文字后面：单位按记录先后排（写回时倒着改，下标不乱）。
        attribute_units = (
            _mleader_attribute_units(records, start, end, entity_no)
            if mleader_text and entity_type in _MLEADER_TYPES else []
        )
        entity_units: list[CadTextUnit] = []
        is_dimension = entity_type in _DIMENSION_TYPES
        dimension_template = ""
        if fields:
            assembled = "".join(records[index].value for index in fields)
            if entity_type == "TEXT":
                plain = literal(_plain_text(escape_single_line(assembled)))
            else:
                plain = dimension_plain(assembled, _plain_text) if is_dimension else _plain_text(assembled)
            metadata = _looks_like_metadata(entity_type, plain, [records[index].code for index in fields])
            visible = bool(plain) and not metadata
            if visible or assembled.strip():
                if is_dimension and visible:
                    dimension_template = plain
                entity_units.append(
                    CadTextUnit(
                        unit_id=f"{entity_no}:{entity_type}:{fields[0]}",
                        entity_type=entity_type,
                        record_indices=tuple(fields),
                        original=assembled,
                        plain_text=plain,
                        visible=visible,
                        metadata=not visible,
                        runs=() if not visible else _mtext_runs(assembled)
                        if entity_type in {"MTEXT", "MLEADER", "MULTILEADER"} or _in_embedded_text(records, fields[0])
                        else (CadTextRun(0, len(assembled), plain),),
                        derived_from=str(dimension_of) if dimension_of else "",
                    )
                )
        entity_units.extend(attribute_units)
        raw_entities.append(
            CachedCadEntity(
                start=start,
                entity_no=entity_no,
                entity_type=entity_type,
                layer=layer,
                requires_block_text=requires_block_text,
                dimension_of=dimension_of,
                is_dimension=is_dimension,
                dimension_template=dimension_template,
                owner_insert=owner_insert.get(start) if entity_type == "ATTRIB" else None,
                units=tuple(entity_units),
            )
        )

    all_units_after_tables = tables_end < 0 or all(ent.start > tables_end for ent in raw_entities)
    return CadParseFacts(
        has_core_facts=False,
        record_count=len(records),
        entity_count=entity_count,
        tables_start=tables_start,
        tables_end=tables_end,
        tables_entity_count=tables_entity_count,
        all_units_after_tables=all_units_after_tables,
        is_previously_translated=is_previously_translated,
        block_ranges=block_ranges,
        nested_inserts={k: tuple(sorted(v)) for k, v in nested_inserts.items()},
        insert_layers={k: tuple(sorted(v)) for k, v in insert_layers.items()},
        raw_entities=tuple(raw_entities),
        has_dimension_ranges=bool(dimension_ranges),
    )


def filter_cad_text_units(
    facts: CadParseFacts,
    *,
    include_block_text: bool = True,
    locked_blocks: Sequence[str] = (),
    locked_layers: Sequence[str] = (),
    lock_report: CadLockReport | None = None,
    record_delta: int = 0,
    entity_delta: int = 0,
) -> list[CadTextUnit]:
    """Apply block-text and lock filtering to raw entities extracted by ``extract_cad_raw_entities``."""
    block_patterns = tuple(locked_blocks)
    layer_patterns = tuple(locked_layers)
    # 锁定的图块连同它里面嵌套的子图块整个不翻（图框里的徽标、签名栏常是子图块）。
    locked_block_names: set[str] = set()
    if block_patterns:
        pending: list[str] = []
        for name in facts.block_ranges:
            if name.startswith("*"):
                continue
            hits = [pattern for pattern in block_patterns if fnmatch.fnmatchcase(name, pattern)]
            if hits:
                pending.append(name)
                if lock_report is not None:
                    for pattern in hits:
                        lock_report.block_matches[pattern] = lock_report.block_matches.get(pattern, 0) + 1
        while pending:
            name = pending.pop()
            if name in locked_block_names:
                continue
            locked_block_names.add(name)
            pending.extend(facts.nested_inserts.get(name, ()))
    if lock_report is not None:
        for pattern in block_patterns:
            lock_report.block_matches.setdefault(pattern, 0)
        for pattern in layer_patterns:
            lock_report.layer_matches.setdefault(pattern, 0)
    locked_ranges = [facts.block_ranges[name] for name in locked_block_names if name in facts.block_ranges]
    # 图块里画在 0 层的东西随插入它的图层显示：这个图块只插在锁定图层上时，一并锁定。
    layer_locked_ranges = [
        facts.block_ranges[name]
        for name, layers in facts.insert_layers.items()
        if layer_patterns and name in facts.block_ranges and layers and all(_matches_any(layer, layer_patterns) for layer in layers)
    ]

    def lock_reason(start: int, entity_type: str, layer: str, owner: tuple[str, str] | None) -> str | None:
        """这段文字被哪个锁定名单挡下（返回命中的图层名单项，或 ``"block"``）；不锁返回 None。"""
        if any(lo <= start < hi for lo, hi in locked_ranges):
            return "block"
        if entity_type == "ATTRIB" and owner and owner[0] in locked_block_names:
            return "block"
        if layer_patterns:
            for candidate in (layer, owner[1] if (entity_type == "ATTRIB" and owner) else None):
                if candidate is None:
                    continue
                for pattern in layer_patterns:
                    if fnmatch.fnmatchcase(candidate, pattern):
                        return pattern
            if layer in {"", "0"} and any(lo <= start < hi for lo, hi in layer_locked_ranges):
                return next(iter(layer_patterns))
        return None

    units: list[CadTextUnit] = []
    # 产生了文字单位的尺寸标注（起点）：*D 图块里的字只跟着它们改。
    kept_dimensions: set[int] = set()
    dimension_templates: dict[int, str] = {}
    hidden_dimensions: set[int] = set()
    need_shift = record_delta != 0 or entity_delta != 0
    for ent in facts.raw_entities:
        if ent.requires_block_text and not include_block_text:
            continue
        if block_patterns or layer_patterns:
            reason = lock_reason(ent.start, ent.entity_type, ent.layer, ent.owner_insert)
            if reason is not None:
                if lock_report is not None:
                    lock_report.locked_texts += 1
                    if reason != "block":
                        lock_report.layer_matches[reason] = lock_report.layer_matches.get(reason, 0) + 1
                continue
        if ent.is_dimension and ent.dimension_template:
            kept_dimensions.add(ent.start)
            dimension_templates[ent.start] = ent.dimension_template
        elif ent.is_dimension and ent.units:
            hidden_dimensions.add(ent.start)
        if not need_shift:
            units.extend(ent.units)
        else:
            shifted_entity_no = ent.entity_no + entity_delta
            for unit in ent.units:
                shifted_indices = tuple(idx + record_delta for idx in unit.record_indices)
                units.append(
                    replace(
                        unit,
                        unit_id=f"{shifted_entity_no}:{unit.entity_type}:{shifted_indices[0]}",
                        record_indices=shifted_indices,
                    )
                )
    # 不当成文字单位的（见 CadLockReport.hidden_texts）：只记下来，不交出去。标注的替代文字是这样的，
    # 它 *D 图块里的那份也跟着算。
    hidden = [
        unit for unit in units
        if unit.metadata or (unit.derived_from and int(unit.derived_from) in hidden_dimensions)
    ]
    if hidden:
        hidden_ids = {id(unit) for unit in hidden}
        units = [unit for unit in units if id(unit) not in hidden_ids]
        if lock_report is not None:
            lock_report.hidden_texts.extend(unit.plain_text for unit in hidden)
    if facts.has_dimension_ranges:
        # *D 图块排在标注实体前面（BLOCKS 段在 ENTITIES 段前）：最后再按标注留没留下来筛，并换成替代文字。
        units = [
            unit if not unit.derived_from else replace(unit, derived_from=dimension_templates[int(unit.derived_from)])
            for unit in units
            if not unit.derived_from or int(unit.derived_from) in kept_dimensions
        ]
    return units


def extract_cad_core_facts(
    records: Sequence[DxfRecord],
    *,
    encoding: str,
) -> CadParseFacts:
    """Build full option-independent ``CadParseFacts`` from parsed DXF records."""
    facts = extract_cad_raw_entities(records)
    facts.has_core_facts = True
    facts.encoding = encoding
    facts.header_codepage = _header_value(records, "$DWGCODEPAGE")
    facts.has_columns = bool(column_mtext_count(records))
    facts.containers = list_cad_text_containers(records)
    facts.unread_text = unread_text_summary(records)
    return facts


def build_cad_parse_facts_from_dxf(path: str | Path, *, read_only: bool = True) -> CadParseFacts:
    """Detect encoding, read DXF records, and extract option-independent ``CadParseFacts``."""
    target = Path(path)
    try:
        encoding = _detect_dxf_encoding(target)
        records = _read_dxf_records(target, encoding, read_only=read_only)
    except UnicodeError as exc:
        raise CadPipelineError(
            "图纸的文字编码无法识别（不是 UTF-8，也不是 GBK 等常见编码）。"
        ) from exc
    return extract_cad_core_facts(records, encoding=encoding)


def extract_cad_text_units(
    records: Sequence[DxfRecord],
    *,
    include_block_text: bool = True,
    locked_blocks: Sequence[str] = (),
    locked_layers: Sequence[str] = (),
    lock_report: CadLockReport | None = None,
) -> list[CadTextUnit]:
    """Extract visible text without flattening or rewriting the drawing.

    Entities are grouped using DXF ``0`` records.  For MTEXT, continuation
    group 3 values are joined to group 1; for MLEADER only group 304 text is
    selected.  Structural leader records and attribute tags/prompts are never
    returned as translation units.
    """
    return filter_cad_text_units(
        extract_cad_raw_entities(records),
        include_block_text=include_block_text,
        locked_blocks=locked_blocks,
        locked_layers=locked_layers,
        lock_report=lock_report,
    )


# 程序会读的实体类型（读不到的文字只数别的类型）；没有字的、结构用的也不数。
_READ_TYPES = _TEXT_ENTITY_TYPES | _MLEADER_TYPES | _DIMENSION_TYPES | frozenset({
    "ACAD_TABLE", "INSERT", "BLOCK", "ENDBLK", "SEQEND", "ATTDEF", "SECTION", "ENDSEC", "EOF",
})
# 文字在里面、程序改不了的嵌入对象：OLE 对象、光栅图片、PDF / DWF / DGN 参考底图。
_EMBEDDED_TYPES = {
    "OLE2FRAME": "OLE 嵌入对象", "OLEFRAME": "OLE 嵌入对象", "IMAGE": "光栅图片",
    "PDFUNDERLAY": "PDF 参考底图", "DWFUNDERLAY": "DWF 参考底图", "DGNUNDERLAY": "DGN 参考底图",
}
_TEXT_LIKE_CODES = frozenset({1, 3, 304})


def unread_text_summary(records: Sequence[DxfRecord]) -> dict[str, dict[str, int]]:
    """图上程序没读、没翻的文字：``{"types": {实体类型: 条数}, "cannot_edit": {嵌入对象: 个数}}``。

    只看 ENTITIES 和 BLOCKS 段。``types``：程序不处理的实体类型里，组码 1 / 3 / 304 有成词文字的
    （ARCALIGNEDTEXT 这类扩展工具的文字、公差框、第三方插件的实体……）；弧长、大半径标注在开关
    cad_dimension_text 关着时也算在这里。``cannot_edit``：文字在嵌入对象里，程序改不了。
    """
    dimension_text = is_enabled(CAD_DIMENSION_TEXT)
    types: dict[str, int] = {}
    embedded: dict[str, int] = {}
    section = ""
    starts = [i for i, record in enumerate(records) if record.code == 0] + [len(records)]
    for start, end in zip(starts, starts[1:]):
        typ = records[start].value.strip().upper()
        if typ == "SECTION":
            section = next((r.value.strip().upper() for r in records[start + 1:end] if r.code == 2), "")
            continue
        if typ == "ENDSEC":
            section = ""
            continue
        if section not in {"ENTITIES", "BLOCKS"}:
            continue
        if typ in _EMBEDDED_TYPES:
            label = _EMBEDDED_TYPES[typ]
            embedded[label] = embedded.get(label, 0) + 1
            continue
        handled = typ in _READ_TYPES and (dimension_text or typ not in _EXTRA_DIMENSION_TYPES)
        if handled or typ.startswith("ACAD_PROXY"):
            continue
        if any(
            record.code in _TEXT_LIKE_CODES and _has_real_words(_plain_text(record.value))
            for record in records[start + 1:end]
        ):
            types[typ] = types.get(typ, 0) + 1
    return {"types": types, "cannot_edit": embedded}


def _unread_text_lines(unread: Mapping[str, Mapping[str, int]]) -> list[str]:
    """摘要里「读不到的文字」「改不了的嵌入对象」两行（没有就不写）。"""
    lines: list[str] = []
    if unread.get("types"):
        parts = "、".join(f"{name} {count} 处" for name, count in sorted(unread["types"].items()))
        lines.append(f"- 程序读不到、原样保留的文字（请人工核对）：{parts}")
    if unread.get("cannot_edit"):
        parts = "、".join(f"{name} {count} 个" for name, count in sorted(unread["cannot_edit"].items()))
        lines.append(f"- 文字在嵌入对象里、程序改不了：{parts}")
    return lines


def drop_proxy_graphics(records: list[DxfRecord], heads: set[int]) -> int:
    """删掉这些实体（按 0 记录对象认）存着的代理图形：AcDbEntity 里的字节数（92 / 160）和图形数据（310）。

    AutoCAD 存多重引线时顺带存一份画好的图形，给认不出这种实体的软件显示；里面的字还是原文。
    AutoCAD 自己不看它，打开时按实体重画。返回删了几个实体的缓存。
    """
    dropped = 0
    index = 0
    while index < len(records):
        record = records[index]
        if record.code != 0 or id(record) not in heads:
            index += 1
            continue
        end = _entity_end(records, index)
        body_start = next(
            (i for i in range(index + 1, end) if records[i].code == 100 and records[i].value.strip() == "AcDbEntity"),
            None,
        )
        if body_start is None:
            index = end
            continue
        body_end = next((i for i in range(body_start + 1, end) if records[i].code == 100), end)
        keep = [
            r for r in records[body_start + 1:body_end]
            if r.code not in {92, 160, 310}
        ]
        if len(keep) != body_end - body_start - 1:
            if any(r.code == 310 for r in records[body_start + 1:body_end]):
                records[body_start + 1:body_end] = keep
                dropped += 1
        index = _entity_end(records, index)
    return dropped


def _mleader_attribute_units(records: Sequence[DxfRecord], start: int, end: int, entity_no: int) -> list[CadTextUnit]:
    units: list[CadTextUnit] = []
    for offset in mleader_attribute_values(records[start:end]):
        index = start + offset
        value = records[index].value
        plain = _plain_text(value)
        if not value.strip():
            continue
        visible = bool(plain) and not _looks_like_metadata(_MLEADER_ATTR, plain, [302])
        units.append(CadTextUnit(
            unit_id=f"{entity_no}:{_MLEADER_ATTR}:{index}",
            entity_type=_MLEADER_ATTR,
            record_indices=(index,),
            original=value,
            plain_text=plain,
            visible=visible,
            metadata=not visible,
            runs=(CadTextRun(0, len(value), plain),) if visible else (),
        ))
    return units


def _is_likely_target_language(text: str, target_lang: str) -> bool:
    """Whether the text is confidently already in ``target_lang`` (see core.text_language)."""
    return classify_text_language(text, target_lang) == _LANG_TARGET


_is_residual_foreign_text = is_residual_foreign_text


def _matches_source_language(text: str, source_lang: str) -> bool:
    lang = str(source_lang or "auto").lower()
    if lang.startswith("manual:"):
        lang = lang.split(":", 1)[1]
    if lang in {"", "auto", "detect", "manual"}:
        return True
    if lang.startswith(("zh", "cn")):
        return bool(re.search(r"[\u3400-\u9fff]", text))
    if lang.startswith(("en", "fr", "de", "es", "it", "pt")):
        return bool(re.search(r"[A-Za-zÀ-ÿ]", text))
    return True


def _has_translatable_content(text: str) -> bool:
    # Digits, punctuation, CAD placeholders, pure rebar/dimension/elevation
    # annotations and symbol-only labels are not translation requests.
    return has_translatable_cad_content(text)


def _has_real_words(text: str) -> bool:
    """有成词的文字（汉字等非拉丁文字，或不是代号的拉丁单词）；C1518、1/B、3100X2100mm 没有。"""
    cleaned = strip_cad_controls(text)
    return bool(_NON_LATIN_SCRIPT_RE.search(cleaned)) or _has_latin_words(cleaned)


def _language_result(item: Any) -> tuple[str | None, str]:
    """``(译文, 原文语种)``；没拿到译文时译文为 ``None``。

    语种翻译器交回 ``(译文, 语种)`` 二元组，或带 ``translation`` /
    ``source_lang`` 属性的对象（engine_dispatcher 的 TranslationLanguageResult）。
    """
    if item is None:
        return None, ""
    if isinstance(item, tuple) and len(item) == 2:
        value, source_lang = item
    else:
        value = getattr(item, "translation", None)
        source_lang = getattr(item, "source_lang", "")
    if value is None:
        return None, ""
    return str(value).strip(), _base_lang(str(source_lang or ""))


def _numeric_tokens(text: str) -> list[str]:
    # 只排除紧跟在拉丁字母/数字/下划线后面的数字（Q235、M10 这类代号的一部分）。
    # 以前用 \w 判断，而 \w 也匹配汉字，于是「共12页」「译文12345」里的数字全被漏掉，
    # 中文译文一律判成「数字被改动」，整条译文被丢弃并标为需复核。
    # 「2830X1700mm」里乘号后面的 1700 也是数字，不是代号的一部分：前面是「数字+X/×/*」时照样算。
    return re.findall(r"(?:(?<![A-Za-z0-9_])|(?<=\d[xX×*]))\d+(?:[.,]\d+)?", text)


def cad_rule_problem(source: str, target: str) -> str:
    """CAD 统一规则检查：CAD 控制码/占位符完整性 + 剥离控制码后的公共数字对账。

    用的是 Excel、Word 那套公共数字规则（core.translation_review.number_problem）：
    2.5 与 2,5 是同一个数，数字随语序换了位置也算对（反馈 #23「25厚1:2.5水泥砂浆找平」）。
    对账前先剥离 ``%%132``、``\\U+00B2``、``\\H1.2x;``、``%<\\Ac...>%`` 等 CAD 控制码，
    防止把控制码里的数字或字母算进数字对账。
    """
    return cad_control_problem(source, target)


# 半个字符（落单的代理项）：存不进任何文件，整张图都会写不出来。
_BROKEN_CHAR_RE = re.compile(r"[\ud800-\udfff]")
REASON_TEXT_LOST = "译文里的格式代码写进图里会丢字，已保留原文"


def _font_safe(
    translations: Mapping[str, str], font: tuple[str, str] | None, own_font: bool,
) -> Mapping[str, str]:
    """写进图纸的译文：字体里没有的字符换成同义写法。"""
    written = {key: shx_safe(value) for key, value in translations.items()} if font == compatible_font("en") else translations
    return {key: ttf_safe(value) for key, value in written.items()} if own_font else written


def _written_parts(unit: CadTextUnit, written: Mapping[str, str]) -> list[Part]:
    """这个实体写完后该有的各段字：翻了的是译文，没翻的是原文。"""
    texts = [run.text for run in unit.runs] or [unit.plain_text]
    return [(text, written[text]) if written.get(text) else (None, text) for text in texts]


def _written_value(records: Sequence[DxfRecord], unit: CadTextUnit) -> str:
    """刚写进这个实体的最终值（多行文字写长了会多出几条组码 3，接着往后读）。"""
    first = unit.record_indices[0]
    if unit.entity_type != "MTEXT" and not _in_embedded_text(records, first):
        return "".join(records[index].value for index in unit.record_indices)
    values: list[str] = []
    for index in range(first, len(records)):
        if records[index].code in {0, 101} or records[index].code >= 1000:
            break
        if records[index].code in {1, 3}:
            values.append(records[index].value)
    return "".join(values)


def _valid_translation(source: str, target: str, *, check_rules: bool = True) -> tuple[bool, str]:
    """``check_rules=False``：规则没过、模型复查已判意思一致的译文，只查硬伤（空、乱码）。"""
    value = str(target or "").strip()
    if draws_nothing(_plain_text(value)):
        # 只有格式代码（{}、\\P、%%u）或看不见的字符的，写进图里原文就丢了：当成没译出来。
        return False, "译文为空"
    if has_garbled_chars(value, source) or _BROKEN_CHAR_RE.search(value):
        return False, "译文中有乱码"
    if check_rules:
        problem = cad_rule_problem(source, value)
        if problem:
            return False, problem if "CAD 控制码" in problem else REASON_NUMBER
    return True, ""


def _only_numbers_wrong(masked: str, value: str | None) -> str:
    """被退回的译文（控制码还原之前）真的只有数字对不上时交回它，否则空串：丢了控制码标记的不算。"""
    text = str(value or "").strip()
    problem = cad_rule_problem(masked, text) if text else ""
    return text if problem and "CAD 控制码" not in problem else ""


_SAFE_CONTROL_RE = re.compile(r"\\[fFhHwWcCaAtTqQp][^;]*;|\\[LlOoKk]|\\P|[{}]")


def _safe_translation(original: str, translated: str) -> str:
    result = str(translated or "").strip()
    controls: list[tuple[int, int, str]] = []
    pos = 0
    length = len(original)
    while pos < length:
        if original[pos] == "%" and original.startswith("%<\\", pos):
            field_end = scan_field_end(original, pos)
            if field_end is not None:
                pos = field_end
                continue
        if original[pos] == "\\":
            if pos + 1 < length and original[pos + 1] in "~\\{}":
                pos += 2
                continue
            stack_match = _MTEXT_STACK_RE.match(original, pos)
            if stack_match:
                pos = stack_match.end()
                continue
        match = _SAFE_CONTROL_RE.match(original, pos)
        if match:
            controls.append((pos, match.end(), match.group(0)))
            pos = match.end()
            continue
        pos += 1
    if not controls:
        return result
    # Keep every outer format control in sequence and replace all source prose
    # with one translated run.  Multi-run MTEXT uses _replace_unit_runs below
    # for exact positions; this helper remains safe for a single logical value.
    out: list[str] = []
    cursor = 0
    inserted = False
    for start, end, token in controls:
        if not inserted and start > cursor and original[cursor:start].strip():
            out.append(result)
            inserted = True
        out.append(token)
        cursor = end
    if not inserted:
        out.append(result)
    return "".join(out)


def _encode_dxf_text(value: str, *, multiline: bool, escape: bool = True) -> str:
    """Keep one group value on one physical DXF line.

    ``escape`` writes non-ASCII as DXF ``\\U+XXXX``.  Only old (pre-2007)
    DXF needs that; in a UTF-8 DXF the characters are written as they are,
    because AutoCAD shows the escape literally in single-line text whose
    style is a TrueType font or an SHX font without a big font (verified in
    AutoCAD 2026: 「\\U+00E9」 appeared instead of é).
    """
    value = without_mark(value).replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\n", r"\P" if multiline else " ")
    if not escape:
        return value
    return "".join(char if ord(char) < 128 else f"\\U+{ord(char):04X}" for char in value)


def _writes_real_unicode(records: Sequence[DxfRecord], encoding: str) -> bool:
    """Whether translated text may be written as real characters.

    DXF from AutoCAD 2007 on ($ACADVER AC1021 and later) is UTF-8 throughout.
    Older DXF is read in the drawing's code page, so non-ASCII stays escaped.
    """
    if encoding.replace("_", "-").lower() not in {"utf-8", "utf8"}:
        return False
    for index, record in enumerate(records[:-1]):
        if record.code == 9 and record.value.strip().upper() == "$ACADVER":
            version = records[index + 1].value.strip().upper()
            match = re.fullmatch(r"AC(\d{4})", version)
            return bool(match) and int(match.group(1)) >= 1021
        if record.code == 0 and record.value.strip().upper() == "ENDSEC":
            break
    return False


_ASCII_CHUNK_TOKEN_RE = re.compile(
    r"\\[fFhHwWcCaAtTqQsSp][^;]*;|\\U\+[0-9A-Fa-f]{4}|\\M\+[1-5][0-9A-Fa-f]{4}"
    r"|\\[~\\{}]|\\[A-Za-z]|%%(?:%|\d{3}|[cCdDpPuUoOkK])"
)


def _ascii_chunks(value: str, limit: int = 240) -> list[str]:
    # Never split a DXF field, %% control code, Unicode escape, or formatting
    # command across records.  The limit counts UTF-8 bytes, so a chunk of real
    # CJK/accented characters stays within the group-value length CAD readers accept.
    tokens: list[str] = []
    pos = 0
    length = len(value)
    while pos < length:
        if value[pos] == "%" and value.startswith("%<\\", pos):
            field_end = scan_field_end(value, pos)
            if field_end is not None:
                tokens.append(value[pos:field_end])
                pos = field_end
                continue
        match = _ASCII_CHUNK_TOKEN_RE.match(value, pos)
        if match:
            tokens.append(match.group(0))
            pos = match.end()
        else:
            tokens.append(value[pos])
            pos += 1
    chunks: list[str] = []
    current = ""
    for token in tokens:
        if current and len(current.encode("utf-8")) + len(token.encode("utf-8")) > limit:
            chunks.append(current)
            current = ""
        current += token
    if current or not chunks:
        chunks.append(current)
    return chunks


def _single_value(unit: CadTextUnit, translated: str) -> str:
    """译文写进一个不分段的实体时的值；单行文字没有格式代码要保留，只还原转义。"""
    if is_literal(unit.entity_type):
        return unescape_single_line(translated.strip(), unit.original)
    if unit.entity_type in _DIMENSION_TYPES:
        by_line = write_lines(unit.original, translated, _safe_translation, _plain_text)
        if by_line is not None:
            return by_line[0]
    return _safe_translation(unit.original, translated)


def _replace_unit(records: list[DxfRecord], unit: CadTextUnit, translated: str, *, escape: bool = True) -> None:
    value = _encode_dxf_text(
        _single_value(unit, translated), multiline=unit.entity_type == "MTEXT", escape=escape,
    )
    if unit.entity_type == "MTEXT":
        chunks = _ascii_chunks(value)
        final = next((index for index in reversed(unit.record_indices) if records[index].code == 1), None)
        if final is None:
            raise CadPipelineError("图纸中有一段文字格式无法识别，可能已损坏。")
        continuation_fields = [index for index in unit.record_indices if records[index].code == 3]
        for index in continuation_fields:
            records[index] = _record_copy(records[index], value="", code=3)
        for index, chunk in zip(continuation_fields, chunks[:-1]):
            records[index] = _record_copy(records[index], value=chunk, code=3)
        extra_chunks = chunks[len(continuation_fields):-1]
        for offset, chunk in enumerate(extra_chunks):
            records.insert(final + offset, _record_copy(records[final], value=chunk, code=3))
        records[final + len(extra_chunks)] = _record_copy(records[final + len(extra_chunks)], value=chunks[-1], code=1)
        return
    first = unit.record_indices[0]
    records[first] = _record_copy(records[first], value=value)
    for index in unit.record_indices[1:]:
        records[index] = _record_copy(records[index], value="")


# MTEXT 里切换 SHX 字体的内联代码（\F...;）。译文改用兼容字体时去掉，否则它会盖过新样式；
# TrueType 的 \f...; 照留（TrueType 字体本来就有重音字母，还带着粗体、斜体设置）。
_MTEXT_SHX_FONT_RE = re.compile(r"\\F[^;]*;")


def _assemble_runs(
    records: Sequence[DxfRecord],
    unit: CadTextUnit,
    translations: Mapping[str, str],
    *,
    escape: bool = True,
    run_font: str | None = None,
) -> str:
    """The MTEXT / MLEADER value with every translated run replaced (controls kept)."""
    assembled = "".join(records[index].value for index in unit.record_indices)
    return _replace_runs(assembled, unit.runs, translations, escape=escape, run_font=run_font)


def _replace_runs(
    assembled: str,
    runs: Sequence[CadTextRun],
    translations: Mapping[str, str],
    *,
    escape: bool = True,
    run_font: str | None = None,
) -> str:
    """``run_font``：给每段译文套上的字体代码（``\\fArial|…;``），见 ``core.cad_writeback.inline_font``。"""
    def wrap(text: str, target: str) -> str:
        # 留着汉字、□ 这类只有大字体有的符号的不套：Arial 里没有它们。
        if not run_font or not text.strip() or needs_big_font(target):
            return text
        leading = text[:len(text) - len(text.lstrip())]
        trailing = text[len(text.rstrip()):]
        return f"{leading}{{{run_font}{text.strip()}}}{trailing}"

    for run in reversed(runs):
        target = translations.get(run.text)
        if not target:
            continue
        if run.parts:
            # 译文放进第一段，后面几段只留空白，中间的格式代码不动。
            for part_start, part_end in reversed(run.parts[1:]):
                span = assembled[part_start:part_end]
                assembled = assembled[:part_start] + ("" if span.strip() else span) + assembled[part_end:]
            first_start, first_end = run.parts[0]
            span = assembled[first_start:first_end]
            leading = re.match(r"\s*", span).group(0)
            trailing = re.search(r"\s*$", span).group(0)
            replacement = wrap(_encode_dxf_text(
                leading + _safe_translation(span.strip(), target) + trailing, multiline=False, escape=escape,
            ), target)
            assembled = assembled[:first_start] + replacement + assembled[first_end:]
            continue
        span = assembled[run.start:run.end]
        leading = re.match(r"\s*", span).group(0)
        trailing = re.search(r"\s*$", span).group(0)
        replacement = wrap(_encode_dxf_text(
            leading + _safe_translation(span.strip(), target) + trailing,
            multiline=False,
            escape=escape,
        ), target)
        assembled = assembled[:run.start] + replacement + assembled[run.end:]
    return assembled


def _write_mtext_value(records: list[DxfRecord], unit: CadTextUnit, value: str, *, escape: bool = True) -> None:
    """Write an MTEXT / MLEADER value back over the unit's records, chunking MTEXT."""
    if unit.entity_type in {"MLEADER", "MULTILEADER"}:
        index = unit.record_indices[0]
        records[index] = _record_copy(records[index], value=value, code=304)
        return
    encoded = _encode_dxf_text(value, multiline=True, escape=escape)
    chunks = _ascii_chunks(encoded)
    final = next((index for index in reversed(unit.record_indices) if records[index].code == 1), None)
    if final is None:
        raise CadPipelineError("图纸中有一段文字格式无法识别，可能已损坏。")
    continuation = [index for index in unit.record_indices if records[index].code == 3]
    for index in continuation:
        records[index] = _record_copy(records[index], value="", code=3)
    for index, chunk in zip(continuation, chunks[:-1]):
        records[index] = _record_copy(records[index], value=chunk, code=3)
    extra = chunks[len(continuation):-1]
    for offset, chunk in enumerate(extra):
        records.insert(final + offset, _record_copy(records[final], value=chunk, code=3))
    records[final + len(extra)] = _record_copy(records[final + len(extra)], value=chunks[-1], code=1)


def _write_multiline_attribute(
    records: list[DxfRecord],
    unit: CadTextUnit,
    translated: str,
    *,
    escape: bool,
    strip_shx_fonts: bool = False,
    below: bool | None = None,
) -> tuple[str, str]:
    """多行块属性：显示的和存的两份都写。``below`` 不为 None 时写双语（原文在上为真）。

    返回两份原来的内容 ``(显示的, 存的)``。
    """
    start = _entity_start(records, unit.record_indices[0])
    stored = stored_index(records, start, _entity_end(records, start))
    shown = "".join(records[index].value for index in unit.record_indices)
    old_stored = records[stored].value if stored is not None else ""
    if strip_shx_fonts:
        translated = _MTEXT_SHX_FONT_RE.sub("", translated)
    if stored is not None:
        # 存的那份在前面、只换值，不动后面的下标。
        value = stored_value(
            old_stored, shown, translated, _plain_text,
            lambda text: _encode_dxf_text(text, multiline=False, escape=escape),
        )
        if below is not None:
            value = bilingual_stored(old_stored, value, below=below)
        records[stored] = _record_copy(records[stored], value=value)
    if below is not None:
        part = "{\\H%sx;%s}" % (_BILINGUAL_SCALE, translated)
        translated = f"{shown}\\P{part}" if below else f"{part}\\P{shown}"
    _write_mtext_value(records, unit, translated, escape=escape)
    return shown, old_stored


def _replace_unit_runs(
    records: list[DxfRecord],
    unit: CadTextUnit,
    translations: Mapping[str, str],
    *,
    escape: bool = True,
    strip_shx_fonts: bool = False,
    run_font: str | None = None,
) -> None:
    """Replace MTEXT runs while preserving controls and paragraph topology."""
    if unit.entity_type in ATTRIBUTE_TYPES and _in_embedded_text(records, unit.record_indices[0]):
        _write_multiline_attribute(
            records, unit, _assemble_runs(records, unit, translations, escape=escape, run_font=run_font),
            escape=escape, strip_shx_fonts=strip_shx_fonts,
        )
        return
    if not unit.runs or unit.entity_type not in {"MTEXT", "MLEADER", "MULTILEADER"}:
        value = translations.get(unit.plain_text)
        if value:
            _replace_unit(records, unit, value, escape=escape)
        return
    assembled = _assemble_runs(records, unit, translations, escape=escape, run_font=run_font)
    if strip_shx_fonts:
        assembled = _MTEXT_SHX_FONT_RE.sub("", assembled)
    _write_mtext_value(records, unit, assembled, escape=escape)


def _entity_start(records: Sequence[DxfRecord], index: int) -> int:
    while index > 0 and records[index].code != 0:
        index -= 1
    return index


def _entity_end(records: Sequence[DxfRecord], start: int) -> int:
    for index in range(start + 1, len(records)):
        if records[index].code == 0:
            return index
    return len(records)


_UNESCAPED_MTEXT_BREAK_RE = re.compile(r"(?<!\\)(?:\\\\)*\\P")


def _translated_plain(unit: CadTextUnit, translations: Mapping[str, str]) -> str:
    if not unit.runs:
        return translations.get(unit.plain_text, unit.plain_text)
    if len(unit.runs) == 1:
        return translations.get(unit.runs[0].text, unit.runs[0].text)
    raw = unit.original or ""
    parts: list[str] = [translations.get(unit.runs[0].text, unit.runs[0].text)]
    for prev, cur in zip(unit.runs, unit.runs[1:]):
        gap = raw[prev.end:cur.start] if 0 <= prev.end <= cur.start <= len(raw) else ""
        parts.append("\n" if _UNESCAPED_MTEXT_BREAK_RE.search(gap) else " ")
        parts.append(translations.get(cur.text, cur.text))
    return "".join(parts)


_BILINGUAL_MODES = frozenset({"source_first", "translation_first"})
_SAME_TEXT_SPACES = re.compile(r"\s+")


def _same_as_source(source: str, translation: str) -> bool:
    """译文和原文只差全角半角、大小写、空格或 ×/X：双语时不必再写一遍。"""
    def norm(text: str) -> str:
        text = unicodedata.normalize("NFKC", text).replace("×", "x").casefold()
        return _SAME_TEXT_SPACES.sub("", text)
    return norm(source) == norm(translation)
# 带中文大字体的译文样式（简体、繁体各一套）：译文里留着汉字也能显示。
_CJK_TRANSLATION_FONTS = (compatible_font("zh"), compatible_font("zh_hant"))
# 双语时译文比原文小一号；多行文字里用相对字高写。
_BILINGUAL_SCALE = 0.8


def _scaled_parts(scaled: list[dict[str, Any]]) -> str:
    """「12 处缩到 70%，3 处缩到 60%」。"""
    counts: dict[int, int] = {}
    for item in scaled:
        percent = round(float(item["scale"]) * 100)
        counts[percent] = counts.get(percent, 0) + 1
    return "，".join(f"{count} 处缩到 {percent}%" for percent, count in sorted(counts.items(), reverse=True))


def _source_scaled_message(scaled: list[dict[str, Any]]) -> str:
    """「原文缩小：12 处缩到 70%，3 处缩到 60%」。"""
    return f"只缩译文仍放不下，原文也已缩小（顶边不动，同一列同一比例）：{_scaled_parts(scaled)}"
_ATTRIB_SEPARATOR = " / "
# 图框外「设计说明英文译文」那块的标题、每段开头「对应中文」的译文那半（maple 2026-12-04：
# 也要双语）。英文固定写法；别的语言让同一个模型翻这两句，没翻成只标中文。
_OUTSIDE_TITLE_SOURCE = "设计说明译文"
_OUTSIDE_REFERENCE_SOURCE = "对应中文"
_OUTSIDE_LABELS_EN = ("English Translation of Design Notes", "Chinese ref.")


def _loose_attdef_as_text(records: list[DxfRecord], unit: CadTextUnit, start: int) -> bool:
    """直接放在图上的属性定义（译的是它显示的标记）写回后改成同一位置、同一样式的一行 TEXT。

    AutoCAD 的标记里不能有空格，译文写进标记会被当成坏数据；不在图块里的属性定义本来也
    只起一行文字的作用。改了返回 True。
    """
    if unit.entity_type != "ATTDEF" or records[unit.record_indices[0]].code != 2:
        return False
    end = _entity_end(records, start)
    records[start:end] = attribute_as_text(list(records[start:end]))
    return True


def _bilingual_dimension(
    unit: CadTextUnit, translations: Mapping[str, str], *, below: bool,
) -> tuple[str, list[tuple[bool, str]]] | None:
    """写成几行的尺寸标注替代文字的双语值（见 cad_dimension_lines）；别的都是 None。"""
    translation = translations.get(unit.plain_text)
    if unit.entity_type not in _DIMENSION_TYPES or not translation:
        return None
    return write_lines(unit.original, translation, _safe_translation, _plain_text, below=below)


def _without_measured_lines(unit: CadTextUnit, translations: Mapping[str, str]) -> CadTextUnit:
    """图上显示的多行尺寸标注：另写一段译文时，只有测量值的那几行不再写第二遍。"""
    runs = tuple(run for run in unit.runs if translations.get(run.text))
    return replace(unit, runs=runs) if unit.derived_from and len(unit.runs) > 1 and runs else unit


def _write_bilingual(
    records: list[DxfRecord],
    unit: CadTextUnit,
    translations: Mapping[str, str],
    start: int,
    *,
    below: bool,
    handles: HandleAllocator,
    style: str | None,
    can_mark: bool,
    escape: bool,
    run_font: str | None = None,
) -> DxfRecord | None:
    """Write 原文 + 译文 for one unit; returns the ``0`` record of an added TEXT.

    * TEXT：原文不动，在下方（译文在上时为上方）新增一段译文文字，字高为原文的 0.8；
    * MTEXT / 引线：同一段里换行追加译文（相对字高 0.8），由 CAD 自己排版；
    * 尺寸标注的替代文字：同一段里换行追加；
    * 图块属性：没法另加一行，同一行写「原文 / 译文」。

    改成双语的实体都带一个隐藏标记，同一张图再翻一次时先恢复原样（见 core.cad_writeback）。
    """
    end = _entity_end(records, start)
    entity_type = unit.entity_type
    if entity_type == "TEXT":
        translation = translations.get(unit.plain_text)
        if not translation:
            return None
        value = _encode_dxf_text(_single_value(unit, translation), multiline=False, escape=escape)
        marker = marker_records(records[start], MARK_ADDED) if can_mark else []
        line = added_line(
            records[start:end], value, handles.next(), LinePlacement(below=below, scale=_BILINGUAL_SCALE), style, marker,
        )
        records[end:end] = line
        return line[0]
    original = "".join(records[index].value for index in unit.record_indices)
    by_line = _bilingual_dimension(unit, translations, below=below)
    if entity_type in {"MTEXT", "MLEADER", "MULTILEADER"}:
        words = _without_measured_lines(unit, translations).runs
        if words != unit.runs:
            # 图上显示的多行尺寸标注：只把有译文的那几行接在后面。
            translated = "\\P".join(
                _replace_runs(run.text, (CadTextRun(0, len(run.text), run.text),), translations, escape=escape, run_font=run_font)
                for run in words
            )
        else:
            translated = _assemble_runs(records, unit, translations, escape=escape, run_font=run_font)
        part = "{\\H%sx;%s}" % (_BILINGUAL_SCALE, translated)
        _write_mtext_value(records, unit, f"{original}\\P{part}" if below else f"{part}\\P{original}", escape=escape)
    elif entity_type in ATTRIBUTE_TYPES and _in_embedded_text(records, unit.record_indices[0]):
        translated = _assemble_runs(records, unit, translations, escape=escape, run_font=run_font)
        shown, stored = _write_multiline_attribute(records, unit, translated, escape=escape, below=below)
        if can_mark:
            end = _entity_end(records, start)
            payload = json.dumps({"text": shown, "stored": stored}, ensure_ascii=True, separators=(",", ":"))
            records[start + 1:end] = append_marker(
                list(records[start + 1:end]), marker_records(records[start], MARK_RESTORE, payload),
            )
        return None
    else:
        translation = translations.get(unit.plain_text)
        if not translation:
            return None
        encoded = _encode_dxf_text(_safe_translation(unit.original, translation), multiline=False, escape=escape)
        joiner = _ATTRIB_SEPARATOR if entity_type in {"ATTRIB", "ATTDEF", _MLEADER_ATTR} else "\\P"
        value = f"{original}{joiner}{encoded}" if below else f"{encoded}{joiner}{original}"
        if by_line is not None:
            value = _encode_dxf_text(by_line[0], multiline=False, escape=escape)
        index = unit.record_indices[0]
        records[index] = _record_copy(records[index], value=value)
        for extra in unit.record_indices[1:]:
            records[extra] = _record_copy(records[extra], value="")
        if entity_type == _MLEADER_ATTR:
            # 一条引线可以有好几个属性：标记里按「第几个属性」记各自的原值（见 cad_writeback）。
            if can_mark:
                body = list(records[start + 1:end])
                ordinal = mleader_attribute_values(body).index(index - start - 1)
                records[start + 1:end] = append_marker(body, marker_records(
                    records[start], MARK_MLEADER_ATTRS, mleader_attribute_payload(body, ordinal, original),
                ))
            return None
    if can_mark:
        end = _entity_end(records, start)
        body = list(records[start + 1:end])
        existing = read_marker(body)
        if entity_type in _MLEADER_TYPES and existing is not None and existing[0] == MARK_MLEADER_ATTRS:
            # 同一条引线的图块属性已经改成双语、记了标记：引线文字的原值并进同一个标记。
            marker = marker_records(records[start], MARK_MLEADER_ATTRS, mleader_attribute_payload(body, "text", original))
        else:
            marker = marker_records(records[start], MARK_COMBINED, original)
        records[start + 1:end] = append_marker(body, marker)
    return None


# ACAD_TABLE 里存单元格原值的组码：1 是单元格文字，302 是 CELL_VALUE 里的值（AutoCAD 2008 起）。
# 表格显示的是它的 *T 图块，但 AutoCAD 重新生成表格（改单元格、调列宽）时按这些原值重画，
# 只改 *T 图块的话，译文一编辑就变回原文。
# 单元格文字超过 250 个字符要拆成组码 2 的分段；译文写不进一条记录时这一格不同步。
_TABLE_CELL_LIMIT = 250


def _cell_value(
    value: str, translations: Mapping[str, str], bilingual: str | None, escape: bool, run_font: str | None = None,
    check: WriteCheck | None = None,
) -> str | None:
    runs = _mtext_runs(value)
    if not any(run.text in translations for run in runs):
        return None
    translated = _replace_runs(value, runs, translations, escape=escape, run_font=run_font)
    parts: list[Part] = [(run.text, translations.get(run.text) or run.text) for run in runs]
    if bilingual is not None:
        part = "{\\H%sx;%s}" % (_BILINGUAL_SCALE, translated)
        own: list[Part] = [(None, value)]
        below = bilingual == "source_first"
        translated, parts = (f"{value}\\P{part}", own + parts) if below else (f"{part}\\P{value}", parts + own)
    if check is not None:
        check.intact([translated], [(key if key in translations else None, text) for key, text in parts], multiline=True)
    return translated


def plan_table_cells(
    records: Sequence[DxfRecord],
    units: Sequence[CadTextUnit],
    translations: Mapping[str, str],
    *,
    display_mode: str = "translation",
    escape: bool = True,
    run_font: str | None = None,
    check: WriteCheck | None = None,
) -> list[tuple[DxfRecord, dict[str, str]]]:
    """表格单元格要改成的值：``[(表格的 0 记录, {原值: 新值})]``。

    只同步译好的 *T 图块里出现过的文字（锁定的表格、没译出的格子都不动），
    写法和 *T 图块里的多行文字一致（双语时同一格里换行追加译文）。按值记而不按位置：
    同一份单元格内容还存在表格内容对象里（见 ``table_content_ranges``），要一起改。
    """
    starts = [i for i, record in enumerate(records) if record.code == 0]
    starts.append(len(records))
    block_ranges: dict[str, tuple[int, int]] = {}
    tables: list[tuple[int, int, str]] = []
    block: tuple[str, int] | None = None
    for start, end in zip(starts, starts[1:]):
        typ = records[start].value.strip().upper()
        if typ == "BLOCK":
            name = next((r.value.strip().upper() for r in records[start + 1:end] if r.code == 2), "")
            block = (name, start)
        elif typ == "ENDBLK" and block is not None:
            block_ranges[block[0]] = (block[1], end)
            block = None
        elif typ == "ACAD_TABLE":
            tables.append((start, end, _table_block_name(records, start, end)))
    bilingual = display_mode if display_mode in _BILINGUAL_MODES else None
    plans: list[tuple[DxfRecord, dict[str, str]]] = []
    for start, end, name in tables:
        span = block_ranges.get(name)
        if span is None:
            continue
        local: dict[str, str] = {}
        for unit in units:
            if not span[0] <= unit.record_indices[0] < span[1]:
                continue
            for text in [run.text for run in unit.runs] or [unit.plain_text]:
                if text in translations:
                    local[text] = translations[text]
        if not local:
            continue
        mapping: dict[str, str] = {}
        in_table = False
        for index in range(start + 1, end):
            record = records[index]
            if record.code == 100:
                in_table = record.value.strip() == "AcDbTable"
                continue
            if not in_table or record.code not in TABLE_CELL_CODES or record.value in mapping:
                continue
            if record.code == 1 and records[index - 1].code == 2:
                continue  # 长文字分了段，只看最后一段会改坏
            value = _cell_value(record.value, local, bilingual, escape, run_font, check)
            if value is None or value == record.value or len(value) > _TABLE_CELL_LIMIT:
                continue
            mapping[record.value] = value
        if mapping:
            plans.append((records[start], mapping))
    return plans


def apply_table_cells(
    records: list[DxfRecord], plans: Sequence[tuple[DxfRecord, dict[str, str]]], *, can_mark: bool
) -> int:
    """按 ``plan_table_cells`` 改单元格（表格实体和它的内容对象）。返回改了几个表格。

    表格按 0 记录对象认（前面的实体可能多了记录）。先把所有格子改完再加标记：
    标记让表格实体变长，内容对象的位置就跟着变了。
    """
    positions = {id(record): index for index, record in enumerate(records) if record.code == 0}
    content = table_content_index(records)
    marked: list[tuple[DxfRecord, dict[str, str]]] = []
    for entity, mapping in plans:
        start = positions.get(id(entity))
        if start is None:
            continue
        end = _entity_end(records, start)
        if replace_cell_values(records, [(start, end), *table_content_ranges(records, start, end, content)], mapping):
            marked.append((entity, mapping))
    if can_mark:
        # 从后往前加：加了标记的表格变长，只影响它后面的位置。
        for entity, mapping in sorted(marked, key=lambda item: positions[id(item[0])], reverse=True):
            start = positions[id(entity)]
            end = _entity_end(records, start)
            payload = json.dumps({new: old for old, new in mapping.items()}, ensure_ascii=False)
            records[start + 1:end] = append_marker(list(records[start + 1:end]), marker_records(records[start], MARK_TABLE, payload))
    return len(marked)


def read_column_parts(path: Path) -> dict[str, list[tuple[float, float, str]]]:
    """2007 格式的 DXF 里每段分栏多行文字：主段句柄（大写）→ 各栏 ``(x, y, 内容)``。

    2007 格式里分栏文字第一栏是主段，后面每栏各是一段多行文字，主段的扩展数据
    ``ACAD_MTEXT_COLUMNS_BEGIN`` 后面按顺序列着它们的句柄。只留多行文字，整份图纸不进内存。
    """
    entities: dict[str, tuple[float, float, str, list[str], bool]] = {}
    encoding = _detect_dxf_encoding(path)
    with path.open(encoding=encoding, errors="replace", newline=None) as stream:
        body: list[tuple[int, str]] | None = None

        def flush() -> None:
            if not body:
                return
            fields: dict[int, str] = {}
            texts: list[str] = []
            linked: list[str] = []
            has_columns = in_columns = False
            in_xdata = False
            for code, value in body:
                if code >= 1000:
                    in_xdata = True
                    if code == 1000 and value.strip() == "ACAD_MTEXT_COLUMN_INFO_BEGIN":
                        has_columns = True
                    elif code == 1000 and value.strip() == "ACAD_MTEXT_COLUMNS_BEGIN":
                        in_columns = True
                    elif code == 1000 and value.strip() == "ACAD_MTEXT_COLUMNS_END":
                        in_columns = False
                    elif code == 1005 and in_columns:
                        linked.append(value.strip().upper())
                    continue
                if in_xdata:
                    continue
                if code in {1, 3}:
                    texts.append(value)
                else:
                    fields.setdefault(code, value)
            handle = str(fields.get(5, "")).strip().upper()
            if handle:
                entities[handle] = (
                    _float_value(fields.get(10)), _float_value(fields.get(20)), "".join(texts), linked, has_columns,
                )

        while True:
            code_line = stream.readline()
            if not code_line:
                break
            value = stream.readline().rstrip("\r\n")
            try:
                code = int(code_line.strip())
            except ValueError:
                continue
            if code == 0:
                flush()
                body = [] if value.strip() == "MTEXT" else None
            elif body is not None:
                body.append((code, value))
        flush()
    parts: dict[str, list[tuple[float, float, str]]] = {}
    for handle, (x, y, raw, linked, has_columns) in entities.items():
        if not has_columns:
            continue
        pieces = [(x, y, raw)]
        for other in linked:
            if other not in entities:
                break
            pieces.append(entities[other][:3])
        else:
            parts[handle] = pieces
    return parts


def _float_value(value: str | None) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return 0.0


def _written_hidden(source: Sequence[str], written: Sequence[str]) -> list[str]:
    """这次写进图里的「不当成文字单位」的字（译文以 ``((`` 开头等），原图自带的不算，空的不算。"""
    return [text for text in (Counter(written) - Counter(source)).elements() if text]


def _hidden_still_there(ours: Sequence[str], source: Sequence[str], output: Sequence[str]) -> int:
    """``ours`` 里读回来还在图上的段数：核对条数时要补上，不算少了。"""
    return min(len(ours), max(0, sum(map(bool, output)) - sum(map(bool, source))))


def _read_output_units(
    path: Path, options: CadPipelineOptions, report: CadLockReport,
) -> tuple[list[DxfRecord], list[CadTextUnit]]:
    """读回写好的图纸，按和写之前同一个取法取出各段文字。"""
    records = _read_dxf_records(path, read_only=True)
    units = extract_cad_text_units(
        records,
        lock_report=report,
        include_block_text=options.include_block_text,
        locked_blocks=options.locked_blocks,
        locked_layers=options.locked_layers,
    )
    return records, units


def _summary_excerpt(text: str, limit: int = 60) -> str:
    flat = " ".join(str(text).split()).replace("|", "\\|")
    return flat if len(flat) <= limit else flat[:limit] + "……"


def _content_key(text: str) -> str:
    # 读回来时转换工具可能改动空格、换行（制表、段尾空格）或把 \U+XXXX 解成原字符，只比字。
    decoded = _DXF_UNICODE_RE.sub(lambda match: chr(int(match.group(1), 16)), str(text))
    return "".join(decoded.split())


def _shared_ends(left: str, right: str) -> int:
    prefix = len(os.path.commonprefix([left, right]))
    suffix = len(os.path.commonprefix([left[prefix:][::-1], right[prefix:][::-1]]))
    return prefix + suffix


def _header_value(records: Sequence[DxfRecord], name: str) -> str:
    """HEADER 段里变量 ``name``（如 ``$DWGCODEPAGE``）的值；没有返回空字符串。"""
    for index, record in enumerate(records[:-1]):
        if record.code == 9 and record.value.strip().upper() == name:
            return records[index + 1].value.strip()
        if record.code == 0 and record.value.strip().upper() == "ENDSEC":
            break
    return ""


def fallback_reason(lost: Sequence[Mapping[str, Any]], codepage: str, *, has_columns: bool) -> str:
    """存老格式读回少了字的原因（给日志和摘要）。

    老格式（2007 以前）的 DWG 按原图的代码页存字：译文里有代码页没有的字母（中文代码页的图纸
    译法文，ç、œ、ê 这类）时说出是哪几个字母；否则有分栏的多行文字时说分栏；都不是返回空字符串。
    """
    codec = _DXF_CODEPAGES.get(codepage.upper())
    if codec:
        missing: list[str] = []
        for item in lost:
            for char in str(item.get("source") or ""):
                if ord(char) < 128 or char in missing:
                    continue
                try:
                    char.encode(codec)
                except UnicodeEncodeError:
                    missing.append(char)
        if missing:
            return f"译文里的 {' '.join(missing[:8])} 在原图的代码页（{codepage.upper()}）里没有"
    if has_columns:
        return "分栏的多行文字"
    return ""


def lost_texts(written: Sequence[str], found: Sequence[str]) -> list[dict[str, Any]]:
    """写进图纸的文字里，读回来找不到一模一样的那些（少了字、整段不见）。

    按去掉空白后的内容逐段配对（同样的文字出现几次就要找回几次）。每段找不回的，
    在读回来多出的文字里找开头结尾最像的一段，记下写进去和读回来各有多少字，
    报告里能看出是「2530 个字只剩 1447 个」还是整段不见。
    """
    remaining = Counter(_content_key(text) for text in found)
    missing: list[str] = []
    for text in written:
        key = _content_key(text)
        if remaining[key] > 0:
            remaining[key] -= 1
        else:
            missing.append(text)
    if not missing:
        return []
    extras = [key for key, count in remaining.items() for _ in range(count)]
    lost: list[dict[str, Any]] = []
    for text in missing:
        key = _content_key(text)
        best = max(extras, key=lambda other: _shared_ends(key, other), default="")
        lost.append({
            "source": text,
            "written_chars": len(key),
            "found_chars": len(best) if best and _shared_ends(key, best) else 0,
        })
    return lost


# 汉字（含扩展 A、兼容汉字）之间的半角、全角空格和制表符。
_HAN_SPACE_RE = re.compile(
    r"(?<=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])[ \t\u3000]+(?=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])"
)


def fold_cjk_spaces(text: str) -> str:
    """去掉两边都是汉字的空格：「设 计」「图　　名」→「设计」「图名」。别的空格不动。"""
    return _HAN_SPACE_RE.sub("", text)


def _folds_cjk_spaces(source_lang: str) -> bool:
    """源语言是中文或自动识别：只动汉字之间的空格，别的语言的文字不受影响。"""
    lang = (source_lang or "auto").strip().lower()
    return lang == "auto" or lang.startswith("zh")


# 合成整句的那个单位（代替几个成员送去翻）的编号前缀。
_MERGED_PREFIX = "merge:"
# 原图旁边是一整段目标语言文字、只看得出挨得近的那些「已有译文」，报告里写的原因。
EXISTING_TRANSLATION_REVIEW = "原图旁边已有一整段译文，判断为对应的译文、没再翻译，请核对"


def _merged_candidates(
    units: Sequence[CadTextUnit], candidates: Sequence[CadTextUnit], groups: Sequence[MergeGroup],
) -> list[CadTextUnit]:
    """待翻译里去掉被合并的几个成员，换成每组一个整句单位（挂在第一个成员上）。"""
    by_id = {unit.unit_id: unit for unit in units}
    members = {unit_id for group in groups for unit_id in group.unit_ids}
    merged = [
        replace(
            by_id[group.unit_ids[0]],
            unit_id=f"{_MERGED_PREFIX}{group.unit_ids[0]}",
            original=group.text,
            plain_text=group.text,
            runs=(CadTextRun(0, len(group.text), group.text),),
        )
        for group in groups
    ]
    kept = [unit for unit in candidates if unit.unit_id not in members]
    return sorted([*kept, *merged], key=lambda unit: unit.record_indices[0])


def _skip_measurement(unit: CadTextUnit) -> bool:
    """带 <>（测量值）的尺寸标注替代文字不翻；开关 cad_dimension_text 开着时，有真实词的照翻（<> 冻结保护）。"""
    if unit.entity_type not in _DIMENSION_TYPES or "<>" not in unit.plain_text:
        return False
    return not (is_enabled(CAD_DIMENSION_TEXT) and _has_real_words(unit.plain_text))


def derive_dimension_translations(
    units: Sequence[CadTextUnit], translations: Mapping[str, str],
) -> tuple[list[CadTextUnit], dict[str, str]]:
    """尺寸标注 *D 图块里显示的文字跟着替代文字的译文改。

    替代文字没有 <> 时图块里显示的就是它本身（同一条原文，去重时已经翻了）；有 <> 时图块里
    显示的是把 <> 换成测量值以后的样子（「1504 通长」）：从图块文字里认出测量值，填进译文的 <>。
    返回能改的那些单位和要补进译文表的「图块文字 → 译文」。图块文字有多段格式、认不出测量值的不改。
    """
    derived: list[CadTextUnit] = []
    extra: dict[str, str] = {}
    for unit in units:
        template = unit.derived_from
        if not template:
            continue
        runs = [run for run in unit.runs if _has_translatable_content(run.text)]
        translated = translations.get(template)
        if not translated or not runs:
            continue
        by_line = shown_lines(template, translated, [run.text for run in runs])
        if by_line is not None:
            # 写成几行的：图上每一行各用自己那行的译文；别处已经有译文的词用已有的那句。
            if any(translations.get(key, value) != value and key not in template.split("\n") for key, value in by_line.items()):
                continue
            extra.update({key: translations.get(key, value) for key, value in by_line.items()})
            derived.append(unit)
            continue
        if len(runs) != 1:
            continue
        shown = runs[0].text
        if "<>" not in template:
            if " ".join(shown.split()) != " ".join(template.split()):
                continue
            value = translated
        else:
            pattern = "^" + r"(.+?)".join(re.escape(" ".join(part.split())) for part in template.split("<>")) + "$"
            match = re.match(pattern, " ".join(shown.split()))
            if match is None or translated.count("<>") != template.count("<>"):
                continue
            value = translated
            for measured in match.groups():
                value = value.replace("<>", measured.strip(), 1)
        if shown in translations and translations[shown] != value:
            continue
        extra[shown] = value
        derived.append(unit)
    return derived, extra


def _legacy_chinese(text: str) -> str | None:
    """老编码中文还原（先按原样还原：清理控制符会把乱码里的 ± 这类字节换掉）。"""
    return restore_legacy_text(text) or restore_legacy_text(strip_cad_controls(text))


def _select_candidates(
    units: Sequence[CadTextUnit],
    options: CadPipelineOptions,
    stats: CadTranslationStats,
) -> tuple[list[CadTextUnit], set[str]]:
    """Pick the text units to translate; count the skipped ones in ``stats``.

    Returns the candidates and the ids of those whose language the program
    cannot tell (only when 「已是目标语言的不翻译」 is on).
    """
    candidates: list[CadTextUnit] = []
    uncertain_units: set[str] = set()
    for unit in units:
        if len(unit.plain_text) > options.max_text_length:
            stats.unsupported_entities += 1
            continue
        if not _has_translatable_content(unit.plain_text):
            stats.skipped_non_text += 1
            continue
        if unit.derived_from:
            # 尺寸标注图上显示的那份：跟着替代文字的译文改（derive_dimension_translations），不单独算。
            continue
        if _skip_measurement(unit):
            stats.skipped_non_text += 1
            continue
        cleaned = strip_cad_controls(unit.plain_text)
        if is_enabled(CAD_LAYOUT_UNITS) and _legacy_chinese(unit.plain_text) is not None:
            # 老编码中文（GBK 字节被当西文存的）：按还原出来的中文翻（见 translate_file），原文写回时改写成中文（repair_garbled_texts）。
            stats.legacy_text_restored += 1
            candidates.append(unit)
            continue
        if not _matches_source_language(cleaned, options.source_lang):
            stats.skipped_other_language += 1
            continue
        if options.skip_target_language:
            verdict = classify_text_language(cleaned, options.target_lang)
            if verdict == _LANG_TARGET:
                stats.skipped_target_language += 1
                if not _has_real_words(cleaned):
                    stats.skipped_codes += 1
                continue
            if verdict == _LANG_UNSURE:
                uncertain_units.add(unit.unit_id)
        candidates.append(unit)
    return candidates, uncertain_units


def _standalone_formulas(
    candidates: Sequence[CadTextUnit], records: Sequence[Any], notes: V3NoteBlockContext, decided: Collection[str],
) -> set[str]:
    """整条是尺寸公式、不用翻译的单位。

    合成整句的、属于设计说明块的不算：少了它，那一句、那一块的译文就缺一截。``decided``（术语表、对照表里有的）照那边写。
    """
    in_notes = {
        notes.entity_no_to_head_id.get(entity_no) for block in notes.blocks for entity_no in block.entity_ids
    }
    found: set[str] = set()
    for unit in candidates:
        if unit.unit_id.startswith(_MERGED_PREFIX) or not is_dimension_formula(unit.plain_text):
            continue
        if any(text in decided for text in (unit.plain_text, *(run.text for run in unit.runs))):
            continue
        head = unit.record_indices[0]
        while head > 0 and records[head].code != 0:
            head -= 1
        if id(records[head]) not in in_notes:
            found.add(unit.unit_id)
    return found


def _read_profile_inputs_from_records(
    records: list[DxfRecord],
    options: CadPipelineOptions,
) -> tuple[list[str], list[str]] | None:
    restore_previous_run(records)
    units = extract_cad_text_units(
        records,
        include_block_text=options.include_block_text,
        locked_blocks=options.locked_blocks,
        locked_layers=options.locked_layers,
        lock_report=CadLockReport(),
    )
    candidates, _uncertain = _select_candidates(units, options, CadTranslationStats())
    if not candidates:
        return None
    return [unit.plain_text for unit in units], _profile_rows(records)


def read_profile_inputs(
    dxf: str | Path,
    options: CadPipelineOptions,
    *,
    cache: CadDxfCache | None = None,
) -> tuple[list[str], list[str]] | None:
    """「自动识别场景」：读一张 DXF，取出写图纸说明要用的文字和短词连读。

    和 ``CadTranslationPipeline.translate_file`` 送给 ``profile_requester`` 的是同一份
    （先恢复上次写入的双语译文，同样按锁定图块和图层取文字）。用来在前一张图纸
    翻译时提前请求下一张的说明；这张图没有要翻译的文字时返回 None（不请求说明）。
    """
    path = Path(dxf)
    session = CadFactsSession.open(path, cache=cache)
    return session.read_profile_inputs(
        detect_encoding=_detect_dxf_encoding,
        read_records=lambda p, enc: _read_dxf_records(p, enc),
        build_core_facts=lambda records, enc: extract_cad_core_facts(records, encoding=enc),
        build_profile_rows=lambda records: (
            short_text_rows(records, _plain_text, is_context_sensitive),
            short_text_grid(records, _plain_text, is_context_sensitive),
        ),
        filter_units=lambda facts: filter_cad_text_units(
            facts,
            include_block_text=options.include_block_text,
            locked_blocks=options.locked_blocks,
            locked_layers=options.locked_layers,
            lock_report=CadLockReport(),
        ),
        has_candidates=lambda units: bool(_select_candidates(units, options, CadTranslationStats())[0]),
        fallback_from_records=lambda records: _read_profile_inputs_from_records(records, options),
        fallback_direct=lambda p: _read_profile_inputs_from_records(_read_dxf_records(p), options),
    )


def _profile_rows(records: Sequence[Any]) -> list[str]:
    """给写图纸说明那次请求看的短词连读：同一行紧挨着的（「FM 甲 1021」），再加表格里的行、列邻居
    （core.grid_context）。图纸说明在提示词里说短词以它为准：说明里把断路器列的「合」写成
    「合格」，翻译批里再附表头也压不过来，所以写说明时也要看到表头。"""
    rows = short_text_rows(records, _plain_text, is_context_sensitive)
    # 已经连读成一行的短词（门号「FM 甲 1021」）不再重复列它的行、列邻居
    joined = {word for row in rows for word in row.split()}
    return rows + [
        line for line in short_text_grid(records, _plain_text, is_context_sensitive)
        if line.partition("」")[0].lstrip("「") not in joined
    ]


class CadTranslationPipeline:
    """Translate one DWG/DXF while preserving the surrounding DXF topology."""

    def __init__(
        self,
        *,
        converter: CadConverter | None,
        memory_lookup: Callable[[list[str]], Mapping[str, str | None]] | None = None,
        translator: CadTranslator | None = None,
        progress: Callable[[CadProgress], None] | None = None,
        stop_requested: Callable[[], bool] | None = None,
        pause_gate: Callable[[], None] | None = None,
        language_translator: CadLanguageTranslator | None = None,
        dxf_cache: CadDxfCache | None = None,
        profile_requester: Callable[..., str] | None = None,
        term_memory: Any = None,
        recorded_pairs: RecordedPairs | None = None,
        trust_translations: bool = False,
        reviewed_sources: Collection[str] = (),
        note_edits: Callable[[V3NoteBlockContext], None] | None = None,
        quality_steps: Any = None,
    ) -> None:
        self.converter = converter
        # 补齐的质量工序（core.aligned_quality_steps.ServiceQualitySteps）：残留补译、整句存记忆库。
        # 不传时这两道不做（老调用方、测试替身）。
        self.quality_steps = quality_steps
        # 复查时给模型看的前后文（R3.2），每张图纸算一次。
        self._review_contexts: dict[str, str] = {}
        # 译文对照表重新写回时为 True：译文是用户亲手改的（或第一次已核对过的），
        # 照写，不再按「数字和原文一致」检查，否则「两根立柱 → 2 posts」会被丢掉。
        self.trust_translations = trust_translations
        # 重新写回时：上次认定原图已有译文、不翻的那些（第一次翻译时为 None，照规则和模型判断）。
        self.recorded_pairs = recorded_pairs
        # 对照表里列着的原文（重新写回时）：照对照表写，是尺寸公式也不跳过。
        self.reviewed_sources = frozenset(reviewed_sources)
        # 重新写回时：说明块里改了一行的，和整句的译文对一下（cad_note_edits）。
        self.note_edits = note_edits
        # 扫描时转换过的 DWG 留在这里，翻译时直接复用，不再转第二遍。
        self.dxf_cache = dxf_cache
        self.memory_lookup = memory_lookup
        # 记忆库（core.term_session.DocumentTermMemory）：整段复用、句中采用设定译法、
        # 按场景选用、核对重译、自动保存短词，与 Excel / Word 同一套规则。传了它就
        # 不再用 ``memory_lookup`` 的旧式整段查找。
        self.term_memory = term_memory
        self._term_session: Any = None
        self._term_stage = "match"
        self.translator = translator
        # 程序判断不了语种的文字走这个翻译器：模型同时回报每条原文的语种代码，
        # 回报的就是目标语言时保留原文。不传时这些文字和其余文字一起照常翻译。
        self.language_translator = language_translator
        # 「自动识别场景」：翻译前先让模型读一遍这张图的文字，写一段图纸说明
        # （core.document_profile）。``(全部文字, 写日志, neighbor_rows=短词连读) -> 说明``，
        # 拿不到时返回空串。
        # 说明交给肯接 ``context`` 参数的翻译器，带进每一批的提示词。
        self.profile_requester = profile_requester
        self.document_profile = ""
        # 图纸表格里短文字的行、列邻居（core.grid_context），
        # 交给肯接 ``layout_context`` 参数的翻译器，带进每一批的提示词。
        self._grid_context = ""
        self.progress = progress
        self.stop_requested = stop_requested
        # 暂停闸门：用户点了暂停时阻塞到继续或停止为止。由任务 runner 提供；
        # 不传就是不支持文件内暂停（老调用方、测试替身）。
        self.pause_gate = pause_gate
        self.last_translate_seconds = 0.0
        # Set per drawing by ``translate_file``: a DWG spends real time in the
        # converter at scan / write / verify.
        self._stage_weights: dict[str, int] = CAD_STAGE_WEIGHTS
        # 进度只进不退：写入那一段的说明行以前按「第 0 步」报，会把已经往前走的进度拉回去。
        self._percent_shown = 0.0
        # 写入段里 _write_translations 占的那一截（分图层写两遍，各占一截），见 _write_tick。
        self._write_span: tuple[float, float] = (0.0, _WRITE_SHARE_LAYOUT)
        self._write_tick_at = 0.0
        self._write_log_at = 0.0
        self._active_facts_session: CadFactsSession | None = None


    @staticmethod
    def _short_text_grid(records: Sequence[Any], texts: Sequence[str]) -> str:
        """这张图要翻译的短文字（两个字以内、四个字母以内的缩写）在表格行、列里的邻居，拼成一段。"""
        if not texts:
            return ""
        wanted = {" ".join(str(text).split()) for text in texts if is_context_sensitive(text)}
        if not wanted:
            return ""
        if is_enabled(CAD_CJK_SPACES):
            # 送去翻的是去掉汉字间空格的那句：图上「设 计」也要认成它。
            lines = short_text_grid(records, _plain_text, lambda text: fold_cjk_spaces(text) in wanted)
        else:
            lines = short_text_grid(records, _plain_text, lambda text: text in wanted)
        return grid_context_block(lines)
    @staticmethod
    def _strip_controls(text: str, *, replacement: str = " | ") -> str:
        # 关键信息核对会把空白挤掉再切数字：用非数字标点分隔，避免控制码两侧数字粘连。
        return strip_cad_controls(text, replacement=replacement)

    @staticmethod
    def _apply_typography(own: dict[str, str], target_lang: str) -> list[str]:
        from core import typography_step

        if not typography_step.enabled(target_lang):
            return []
        changed: list[str] = []
        for source, value in list(own.items()):
            frozen = freeze_cad_controls(value)
            if not frozen.has_tokens:
                fixed = typography_step.normalize_one(
                    value, target_lang, source_text=source, plain_spaces=True,
                )
            else:
                src_masked = freeze_cad_controls(source).masked
                norm = typography_step.normalize_one(
                    frozen.masked, target_lang, source_text=src_masked, plain_spaces=True,
                )
                restored = restore_cad_controls(frozen, norm)
                fixed = restored if restored is not None else value
            if fixed != value:
                own[source] = fixed
                changed.append(source)
        return changed

    def _check_translation(self, source: str, value: str, *, check_rules: bool = True) -> tuple[bool, str]:
        if self.trust_translations:
            # 对照表里用户改过的译文不查规则，只挡写不进图里的。
            if draws_nothing(_plain_text(value)):
                return False, "译文为空"
            return (False, "译文中有乱码") if _BROKEN_CHAR_RE.search(value) else (True, "")
        return _valid_translation(source, value, check_rules=check_rules)

    def _term_log(self, level: str, message: str) -> None:
        """记忆库的运行日志：查记忆库时记在「匹配」阶段，翻完后的记在「翻译」阶段。"""
        stage = self._term_stage
        self._emit(stage, 0 if stage == "match" else 1, 1, message, level=level)

    def _wait_if_paused(self) -> None:
        if self.pause_gate is not None:
            self.pause_gate()

    def _check_stop(self) -> None:
        # 每个检查点先过暂停闸门：只有一张图纸时，以前的暂停要等整张图翻完才生效，
        # 等于点了没用。闸门放行后再看是不是在暂停期间点了停止。
        self._wait_if_paused()
        if self.stop_requested and self.stop_requested():
            raise CadStopRequested("已停止；已完成的部分已保留。")

    def _outside_labels(self, options: CadPipelineOptions) -> OutsideLabels:
        """图框外那块的标题、每段开头的「对应中文」：中文后面跟一遍译文语言。

        英文用固定写法；译文是中文时只标中文；别的语言让翻译器翻
        「设计说明译文」「对应中文」两句（真要往图框外放时才问，一张图只问一次），
        没有翻译器、出错或没翻出来就只标中文。
        """
        title = f"设计说明{get_target_lang_display(options.target_lang)}译文"
        target = _base_lang(options.target_lang)
        if target == "en":
            return OutsideLabels(title, _OUTSIDE_REFERENCE_SOURCE, *_OUTSIDE_LABELS_EN)
        if target == "zh" or self.translator is None:
            return OutsideLabels(title, _OUTSIDE_REFERENCE_SOURCE)
        sources = [_OUTSIDE_TITLE_SOURCE, _OUTSIDE_REFERENCE_SOURCE]
        try:
            translated = self.translator(sources, {})
        except Exception as exc:  # noqa: BLE001 — 只是标注，翻不成照样出图
            logger.warning("图框外译文块的标注没翻成，只标中文：{}", exc)
            return OutsideLabels(title, _OUTSIDE_REFERENCE_SOURCE)
        foreign = [" ".join(str((translated or {}).get(source) or "").split()) for source in sources]
        if not all(foreign) or any(
            value == source or not _valid_translation(source, value, check_rules=False)[0] for value, source in zip(foreign, sources, strict=True)
        ):
            logger.warning("图框外译文块的标注没翻出来，只标中文：{}", foreign)
            return OutsideLabels(title, _OUTSIDE_REFERENCE_SOURCE)
        return OutsideLabels(title, _OUTSIDE_REFERENCE_SOURCE, foreign[0], foreign[1])

    def _emit(
        self,
        stage: str,
        done: int,
        total: int,
        message: str = "",
        *,
        fraction: float | None = None,
        level: str = "INFO",
    ) -> None:
        """Report a stage step.  ``fraction`` overrides ``done / total`` for the bar.

        The AI translation step passes the returned share kept monotonic, since
        returns from several request threads can arrive out of order.
        """
        stage_total = max(1, total)
        if fraction is None:
            fraction = done / stage_total
        fraction = min(1.0, max(0.0, fraction))
        weights = self._stage_weights
        stages = list(weights)
        before = sum(weights[name] for name in stages[: stages.index(stage)])
        percent = max(self._percent_shown, before + weights[stage] * fraction)
        self._percent_shown = percent
        if self.progress:
            self.progress(CadProgress(stage, done, total, round(percent, 2), message, level))

    def _write_tick(self, fraction: float, done: int = 0, total: int = 1, message: str = "") -> None:
        """写入段里排版这一截走到 ``fraction``（0~1）：先看停止，再刷新进度条。

        没有说明行时最多每 ``_WRITE_TICK_SECONDS`` 刷一次，免得几千条译文刷几千次。
        """
        self._check_stop()
        now = time.monotonic()
        if not message and now - self._write_tick_at < _WRITE_TICK_SECONDS:
            return
        self._write_tick_at = now
        low, high = self._write_span
        self._emit("write", done, total, message, fraction=low + (high - low) * min(1.0, max(0.0, fraction)))

    def _v3_progress(self, step: str, done: int, total: int) -> None:
        """双语写回每排一条报一次：换算成排版那一截里的位置，隔一阵在运行日志里说一声排到哪儿了。"""
        start, end = _V3_STEP_SHARES.get(step, (0.0, 0.9))
        message = ""
        now = time.monotonic()
        if step == V3_STEP_CALLOUTS and done == 0 and total:
            message = f"正在排图上标注的译文（共 {total} 条）"
            self._write_log_at = now
        elif total and now - self._write_log_at >= _WRITE_LOG_SECONDS:
            message = f"正在排版译文：{step} {done}/{total}"
            self._write_log_at = now
        self._write_tick(start + (end - start) * (done / max(1, total)), done, max(1, total), message)

    def _convert(
        self,
        stage: str,
        convert: Callable[[Path, Path], Path],
        source: Path,
        destination: Path,
        *,
        started: str,
        finished: str,
        done: int = 1,
        total: int = 1,
    ) -> None:
        """Run one external conversion between two progress points.

        The converter reports nothing while it runs, so the bar holds at the
        stage start and moves once the conversion has really finished; the
        run log says when it started and how long it took.
        """
        self._check_stop()
        self._emit(stage, 0, total, started)
        began = time.monotonic()
        convert(source, destination)
        seconds = f"{time.monotonic() - began:.1f}"
        self._emit(stage, done, total, finished.format(seconds))
        self._check_stop()

    def _stoppable(self, method: Callable[..., Path]) -> Callable[..., Path]:
        """转换工具支持 ``should_stop`` 时把「停止」传进去：转换中点了停止，半秒内结束这次转换。"""
        if self.stop_requested is None:
            return method
        try:
            accepts = "should_stop" in inspect.signature(method).parameters
        except (TypeError, ValueError):
            accepts = False
        return functools.partial(method, should_stop=self.stop_requested) if accepts else method

    def _save_dwg(self, translated_dxf: Path, staged: Path, version: str | None) -> None:
        """把写好译文的 DXF 存成 DWG；``version`` 为 None 时存默认的 2018 格式。"""
        converter = self.converter
        if converter is None:
            raise CadPipelineError("翻译 DWG 需要先连接图纸转换工具。")
        self._convert(
            "write",
            self._stoppable(converter.dxf_to_dwg) if version is None
            else lambda src, dst: self._stoppable(converter.dxf_to_dwg)(src, dst, version=version),
            translated_dxf,
            staged,
            started="正在将译文转换回 DWG 图纸",
            finished="已转换回 DWG 图纸，用时 {0} 秒",
        )

    def _split_columns(
        self,
        source: Path,
        records: list[DxfRecord],
        handles: HandleAllocator,
        stats: CadTranslationStats,
        output_version: str,
        temp_root: Path,
    ) -> None:
        """存 2018 以前的 DWG 前，把分栏的多行文字按原图里 AutoCAD 排好的分栏拆成每栏一段。

        每栏各是哪些字只有原图里存着：让转换工具把原图另存一份 2007 格式的 DXF（那里每栏
        是单独一段）读出来。转换工具不支持指定版本、转换失败时不拆，写完读回的核对会改存 2018。
        """
        converter = self.converter
        if converter is None:
            return
        try:
            supports_version = "version" in inspect.signature(converter.dwg_to_dxf).parameters
        except (TypeError, ValueError):
            supports_version = False
        if not supports_version:
            return
        legacy_dxf = temp_root / f"{source.stem}_columns_2007.dxf"
        try:
            def _convert_2007(src: Path, dst: Path) -> None:
                self._convert(
                    "write",
                    # 上面按签名查过支持 version；协议里没写这个参数（旧的转换器没有）。
                    lambda s, d: self._stoppable(converter.dwg_to_dxf)(s, d, version="ACAD2007"),
                    src,
                    dst,
                    started="正在读取原图里分栏说明的分栏",
                    finished="已读取原图的分栏，用时 {0} 秒",
                )

            if isinstance(self.dxf_cache, CadDxfCache):
                converted_here, _ = self.dxf_cache.get_or_convert(
                    source,
                    legacy_dxf,
                    _convert_2007,
                    dxf_version="ACAD2007",
                    converter=converter,
                    should_stop=self.stop_requested,
                    stop_errors=(CadStopRequested,),
                )
                if not converted_here:
                    self._emit("write", 0, 1, "已使用缓存的原图分栏信息，无需再次转换格式")
            else:
                _convert_2007(source, legacy_dxf)
            parts = read_column_parts(legacy_dxf)
        except CadStopRequested:
            raise
        except (CadPipelineError, OSError, UnicodeError) as exc:
            logger.warning(f"[CAD] 读取原图的分栏失败，不拆栏：{exc}")
            return
        finally:
            legacy_dxf.unlink(missing_ok=True)
        split, added = split_columns(records, parts, _plain_text, new_handle=handles.next)
        handles.finish()
        stats.column_pieces_added += added
        if split:
            self._emit(
                "write", 0, 1,
                f"{split} 段分栏说明已按原图的分栏拆成每栏一段（存 AutoCAD {output_version[4:]} 格式时分栏文字会丢字）",
            )

    def _read_back_dwg(self, staged: Path, verification_dxf: Path) -> None:
        """读回刚生成的 DWG 核对文字：转换完成算校验阶段的一半，检查做完才到头。"""
        if self.converter is None:
            raise CadPipelineError("翻译 DWG 需要先连接图纸转换工具。")
        self._convert(
            "verify",
            self._stoppable(self.converter.dwg_to_dxf),
            staged,
            verification_dxf,
            started="正在重新读取译文图纸以进行校验",
            finished="已重新读取译文图纸，用时 {0} 秒",
            total=2,
        )

    def _call_with_some_translated(
        self, translations: Mapping[str, str], texts: list[str], glossary: Mapping[str, str], **kwargs: Any
    ) -> Mapping[str, Any]:
        """调用翻译器；请求全部失败时，只有这张图纸一条译文都没有才算失败。

        翻译服务在每一条都因为请求失败没拿到译文时抛 ``NothingTranslatedError``
        （core/nothing_translated）。记忆库、术语表或前一轮已经给出了译文的，图纸照旧
        写出已有的译文、其余保留原文并标需复核，与以前相同。
        """
        try:
            return self._call_translator(texts, glossary, **kwargs)
        except NothingTranslatedError:
            if translations:
                return {}
            raise

    def _call_translator(
        self,
        remaining: list[str],
        glossary: Mapping[str, str],
        *,
        already: int,
        total: int,
        translator: Callable[..., Mapping[str, Any]] | None = None,
        extra_context: str = "",
        review_contexts_override: Mapping[str, str] | None = None,
    ) -> Mapping[str, Any]:
        """调用翻译器，把逐批返回的进度折算进「AI 翻译」阶段，并把请求情况写进运行日志。

        进度只按真正返回的条数统计，还在路上的请求不算（maple 2026-10-12：路上也加
        是造假）。翻译器肯接 ``request_callback`` 时（api/surfaces/cad.py 接的是
        translate_texts 的逐批事件），运行日志写明分几批、每次同时发几批、每批返回了
        多少条、用了多久，长时间没有返回时说明在等几批。老式翻译器照旧调用。
        """
        tracker = InFlightRequestTracker()
        emit_lock = threading.Lock()
        shown = {"fraction": 0.0}
        stage_total = max(1, total)

        def emit(message: str = "", level: str = "INFO") -> None:
            with emit_lock:
                done = already + tracker.done_items()
                # 只进不退：多个线程的返回可能乱序到达。
                fraction = max(shown["fraction"], min(1.0, done / stage_total))
                shown["fraction"] = fraction
                self._emit("translate", min(done, total), stage_total, message, fraction=fraction, level=level)

        def report(done: int, batch_total: int) -> None:
            fraction = min(1.0, max(0.0, done / max(1, batch_total)))
            tracker.note_reported_done(int(len(remaining) * fraction))
            emit()
            # 批次回调跑在提交批次的那个线程里：在这里等着，就不会再发新的一批请求，
            # 已经发出去的几批照常收回来。这就是「文件内暂停」，不用丢弃任何已付费的结果。
            self._wait_if_paused()

        def on_error(message: str) -> None:
            # 与 Excel 相同：整批放弃记 ERROR，拆小重试、限流降速等记 WARN。
            emit(message, "ERROR" if re.search(r"条内容未能翻译", message) else "WARN")

        translator = translator or self.translator
        try:
            parameters = inspect.signature(translator).parameters
        except (TypeError, ValueError):
            parameters = {}
        kwargs: dict[str, Any] = {}
        if "progress" in parameters:
            kwargs["progress"] = report
        # 停止也要在批次之间生效，不然点了停止还得等整张图的请求全部发完。
        if "should_stop" in parameters and self.stop_requested is not None:
            kwargs["should_stop"] = self.stop_requested
        if "error_callback" in parameters:
            kwargs["error_callback"] = on_error
        if "context" in parameters:
            combined_context = "\n".join(part for part in (self.document_profile, extra_context) if part)
            if combined_context:
                kwargs["context"] = combined_context
        if "layout_context" in parameters and self._grid_context:
            kwargs["layout_context"] = self._grid_context
        # 记忆库词条随批附上、翻完核对：翻译器用会话把引擎包一层（TaskTermSession.wrap）。
        if "term_session" in parameters and self._term_session is not None:
            kwargs["term_session"] = self._term_session
        # 规则没过、交给模型复查时随条目附上前后几条文字（R3.2）。
        contexts_for_review = review_contexts_override if review_contexts_override is not None else self._review_contexts
        if "review_contexts" in parameters and contexts_for_review:
            kwargs["review_contexts"] = contexts_for_review
        # 逐批日志（分几批、每批返回几条和用时、久等提示）由 core.request_log 统一写，
        # Excel 和 Word 用的是同一套。日志行随进度一起发出，进度仍按真实返回计。
        request_log: BatchRequestLog | None = None
        if "request_callback" in parameters:
            request_log = BatchRequestLog(
                lambda level, message: emit(message, level),
                unit="条",
                subject="文字",
                tracker=tracker,
                tick_seconds=_TICK_SECONDS,
                wait_log_seconds=_WAIT_LOG_SECONDS,
                thread_name="cad-translate-wait-log",
            )
            kwargs["request_callback"] = request_log.on_event
        emit()
        started = time.monotonic()
        if request_log is not None:
            request_log.start()
        try:
            return translator(remaining, glossary, **kwargs)
        finally:
            if request_log is not None:
                request_log.stop()
            self.last_translate_seconds = time.monotonic() - started

    def translate_file(
        self,
        source: str | Path,
        output: str | Path,
        *,
        options: CadPipelineOptions | None = None,
        glossary: Mapping[str, str] | None = None,
        stop_requested: Callable[[], bool] | None = None,
        pause_gate: Callable[[], None] | None = None,
    ) -> CadTranslationResult:
        options = options or CadPipelineOptions()
        if stop_requested is not None:
            self.stop_requested = stop_requested
        if pause_gate is not None:
            self.pause_gate = pause_gate
        self._check_stop()
        source = Path(source)
        output = Path(output)
        if source.suffix.lower() not in CAD_SUPPORTED_EXTENSIONS:
            raise CadPipelineError(f"不支持这种图纸格式：{source.suffix}（只支持 DWG 和 DXF）。")
        if source.resolve() == output.resolve():
            raise CadPipelineError("输出文件不能覆盖源文件。")
        companion_paths = (
            output.with_suffix(output.suffix + ".manifest.json"),
            output.with_suffix(output.suffix + ".report.json"),
            output.with_suffix(output.suffix + ".work.dxf"),
            output.with_suffix(output.suffix + ".summary.md"),
        )
        if output.exists() or any(path.exists() for path in companion_paths):
            raise CadPipelineError("输出文件已存在，为避免覆盖请更换输出目录。")
        output.parent.mkdir(parents=True, exist_ok=True)
        evidence_dir = output.parent / f"{output.stem}.cad-work"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        started_at = time.perf_counter()
        timings: dict[str, float] = {}
        self._stage_weights = cad_stage_weights(source)
        self._percent_shown = 0.0
        with tempfile.TemporaryDirectory(prefix="xl-cad-") as temporary:
            temp_root = Path(temporary)
            work_dxf = temp_root / f"{source.stem}.dxf"
            source_sha256 = cad_parse_cache.optional_hash_cad_file(source, cache=self.dxf_cache)
            if source.suffix.lower() == ".dxf":
                self._emit("scan", 0, 1)
                shutil.copy2(source, work_dxf)
                dxf_sha256 = source_sha256
            elif isinstance(self.dxf_cache, CadDxfCache):
                copied_sha = self.dxf_cache.copy_to_with_hash(
                    source,
                    work_dxf,
                    converter=self.converter,
                    source_sha256=source_sha256 or None,
                )
                if copied_sha is not None:
                    dxf_sha256 = copied_sha
                    self._emit("scan", 0, 1, "已使用添加文件时转换好的图纸，无需再次转换格式")
                elif self.converter is not None:
                    active_converter = self.converter

                    def _run_dwg_convert(src: Path, dst: Path) -> None:
                        self._convert(
                            "scan",
                            self._stoppable(active_converter.dwg_to_dxf),
                            src,
                            dst,
                            started="正在转换图纸格式（DWG → DXF）",
                            finished="图纸格式转换完成，用时 {0} 秒",
                        )

                    converted_here, dxf_sha256 = self.dxf_cache.get_or_convert(
                        source,
                        work_dxf,
                        _run_dwg_convert,
                        converter=active_converter,
                        source_sha256=source_sha256 or None,
                        should_stop=self.stop_requested,
                        stop_errors=(CadStopRequested,),
                    )
                    if not converted_here:
                        self._emit("scan", 0, 1, "已使用添加文件时转换好的图纸，无需再次转换格式")
                else:
                    raise CadPipelineError("翻译 DWG 需要先连接图纸转换工具。")
            elif (cached := self.dxf_cache.lookup(source) if self.dxf_cache else None) is not None:
                shutil.copyfile(cached, work_dxf)
                dxf_sha256 = cad_parse_cache.optional_hash_cad_file(work_dxf, cache=self.dxf_cache)
                self._emit("scan", 0, 1, "已使用添加文件时转换好的图纸，无需再次转换格式")
            elif self.converter is not None:
                # DWG 转 DXF 要调用外部转换器，大图纸要几秒到几分钟：开始和结束各记一行
                # 运行日志，进度在转换真正完成时才前进。
                self._convert(
                    "scan",
                    self._stoppable(self.converter.dwg_to_dxf),
                    source,
                    work_dxf,
                    started="正在转换图纸格式（DWG → DXF）",
                    finished="图纸格式转换完成，用时 {0} 秒",
                )
                dxf_sha256 = cad_parse_cache.optional_hash_cad_file(work_dxf, cache=self.dxf_cache)
                if self.dxf_cache is not None:
                    self.dxf_cache.store(source, work_dxf)
            else:
                raise CadPipelineError("翻译 DWG 需要先连接图纸转换工具。")
            # Keep a recoverable input/work copy even if a later provider or
            # converter step fails.  Both evidence copies are removed again once
            # the drawing has passed verification (see _discard_evidence).
            shutil.copy2(work_dxf, evidence_dir / "source.dxf")
            session = CadFactsSession.open(work_dxf, dxf_sha256=dxf_sha256, cache=self.dxf_cache)
            try:
                # 分图层的先还原（原文挪回原图层、删复制的布局），再删上次加的译文：顺序反了会丢掉原图层名。
                dxf_encoding, records, restored = session.load_and_restore_records(
                    detect_encoding=_detect_dxf_encoding,
                    read_records=lambda p, enc: _read_dxf_records(p, enc),
                    build_core_facts=lambda recs, enc: extract_cad_core_facts(recs, encoding=enc),
                    restore_fn=lambda recs: restore_layered(recs) + restore_previous_run(recs),
                    should_stop=self.stop_requested,
                    stop_error=CadStopRequested,
                )
            except UnicodeError as exc:
                raise CadPipelineError("图纸的文字编码无法识别（不是 UTF-8，也不是 GBK 等常见编码）。") from exc
            # 新格式（UTF-8）DXF 的译文直接写字符；老格式按代码页读，仍写 \U+XXXX。
            escape_unicode = not _writes_real_unicode(records, dxf_encoding)
            if restored:
                self._emit("scan", 0, 1, f"图纸中有 {restored} 处此前写入的双语译文，已先恢复为原文，再重新翻译")
            layered = options.display_mode == LAYERED_MODE
            bilingual = options.display_mode in _BILINGUAL_MODES
            # 分图层要写一遍双语：设计说明续行合并、扩展数据标记都按双语准备。
            use_bilingual_v3 = (bilingual or layered) and bool(options.bilingual_v3)
            handles = HandleAllocator(records)
            # 写译文前每段单行文字的样子：写完以后改过的对齐文字要重算起点（见 sync_start_points）。
            signatures_before = text_signatures(records)
            # 俄文这类原样式画不好的文字，选「原字体」也换（needs_own_font）。
            own_font = needs_own_font(options.target_lang)
            font = compatible_font(options.target_lang) if options.translation_font == "compatible" or own_font else None
            # 多行文字原样式不换时（双语、留着汉字的、表格、引线），译文那一段也套上 Arial。
            run_font = inline_font(options.target_lang)
            # 表记录要在取文字之前加：之后再插记录，取出的文字位置就全错开了。
            records_before_tables = len(records)
            style_name = TRANSLATION_STYLE if font and ensure_translation_style(records, handles, font) else None
            if use_bilingual_v3:
                can_mark = ensure_appid_registered(records, handles)
            else:
                can_mark = ensure_app_id(records, handles) if bilingual or layered else False
            record_delta = len(records) - records_before_tables
            lock_report = CadLockReport()
            scanned_entities, units, unread = session.prepare_units(
                records,
                restored=restored,
                record_delta=record_delta,
                filter_from_facts=lambda facts, rec_delta, ent_delta: filter_cad_text_units(
                    facts,
                    include_block_text=options.include_block_text,
                    locked_blocks=options.locked_blocks,
                    locked_layers=options.locked_layers,
                    lock_report=lock_report,
                    record_delta=rec_delta,
                    entity_delta=ent_delta,
                ),
                extract_direct=lambda: extract_cad_text_units(
                    records,
                    include_block_text=options.include_block_text,
                    locked_blocks=options.locked_blocks,
                    locked_layers=options.locked_layers,
                    lock_report=lock_report,
                ),
                unread_direct=lambda: unread_text_summary(records),
            )
            stats = CadTranslationStats(scanned_entities=scanned_entities, candidate_entities=len(units))
            self._emit("scan", 1, 1, "已读取图纸")
            for line in _unread_text_lines(unread):
                self._emit("scan", 1, 1, line.removeprefix("- "), level="WARN")
            stats.locked_texts = lock_report.locked_texts
            if options.locked_blocks or options.locked_layers:
                self._emit("scan", 1, 1, f"「锁定不翻译」的图块和图层中共有 {lock_report.locked_texts} 处文字，已保持原样")
                missing_blocks = [name for name, count in lock_report.block_matches.items() if not count]
                missing_layers = [name for name, count in lock_report.layer_matches.items() if not count]
                if missing_blocks:
                    self._emit(
                        "scan", 1, 1,
                        f"本图纸中未找到以下图块：{', '.join(missing_blocks)}。请检查「锁定不翻译」中的名称是否正确。",
                        level="WARN",
                    )
                if missing_layers:
                    self._emit(
                        "scan", 1, 1,
                        f"本图纸中未找到以下图层：{', '.join(missing_layers)}。请检查「锁定不翻译」中的名称是否正确。",
                        level="WARN",
                    )
            # 整条文字程序拿不准语种的那些（只在「已是目标语言的不翻译」打开时有意义）。
            candidates, uncertain_units = _select_candidates(units, options, stats)
            # 拆成几行、一个字一个实体写的文字先合成整句（开关 cad_text_merge，只在仅译文时）：
            # 合起来的那句代替几个成员送去翻，写回时再分给各个实体（见 core.cad_text_merge）。
            merge_groups: list[MergeGroup] = []
            # CAD 排版第 2 步（开关 cad_layout_units，只在双语时）：原图已经带着目标语言对照的不再翻；
            # 拆开写的文字合成一个翻译单元，译文按整组的位置排（见 core.cad_layout_units、find_layout_merges）。
            layout_groups: list[MergeGroup] = []
            existing_review: list[dict[str, str]] = []
            existing_ids: set[str] = set()
            existing_model_check: dict[str, object] | None = None
            existing_skipped: list[str] = []
            existing_units: list[dict[str, object]] = []
            unknown_ids: set[str] = set()
            shared_geometry: (
                tuple[
                    dict[tuple[str, str], list[tuple[float, float, float, float]]],
                    dict[tuple[str, str], list[tuple[float, float, float, float]]],
                ]
                | None
            ) = None
            from core.translation_core.drawing_flow import DrawingCoreFlow

            flow = DrawingCoreFlow()
            job = DrawingJob(
                shell=self, source=source, options=options, records=records, units=units,
                candidates=candidates, texts=[], uncertain_texts=set(),
                glossary=dict(glossary or {}), stats=stats, timings=timings, started_at=started_at,
            )
            if bilingual and use_bilingual_v3 and is_enabled(CAD_LAYOUT_UNITS):
                unsure_existing: list[ExistingTranslation] = []
                existing = find_existing_translations(
                    records, units, candidates, plain_text=_plain_text,
                    source_lang=options.source_lang, target_lang=options.target_lang, unsure=unsure_existing,
                    check_stop=self._check_stop,
                )
                # 第 2 层：规则拿不准的成对交给统一核心接入点①（R1.16）问模型，执行器不直接调模型。
                job.pair_checks = checks_for(existing, unsure_existing)
                flow.select(job)
                pair_check = job.pair_check_result
                existing = apply_pair_check_result(existing, unsure_existing, pair_check)
                places = unit_places(records, units) if existing or self.recorded_pairs is not None else {}
                if self.recorded_pairs is not None:
                    existing, unknown_ids = self.recorded_pairs.settle(
                        existing, unsure_existing, {unit.unit_id: unit.plain_text for unit in candidates},
                        places,
                    )
                if pair_check is not None:
                    existing_model_check = pair_check.report()
                if existing:
                    existing_ids = set(existing)
                    existing_skipped = [item.source for item in existing.values()]
                    drawn = {unit.unit_id: unit.plain_text for unit in candidates}
                    existing_units = [
                        # text 是图上原样的字（老编码中文是乱码），source 是还原后的。
                        {"place": places[item.unit_id], "text": drawn[item.unit_id], "source": item.source, "translation": item.partner, "confident": item.confident}
                        for item in existing.values()
                    ]
                    candidates = [unit for unit in candidates if unit.unit_id not in existing]
                    stats.existing_translation = len(existing)
                    existing_review = [
                        {"source": item.source, "translation": item.partner, "reason": EXISTING_TRANSLATION_REVIEW}
                        for item in existing.values() if not item.confident
                    ]
                    stats.existing_translation_review = len(existing_review)
                    self._emit(
                        "scan", 1, 1,
                        f"{len(existing)} 处文字原图旁边已有{get_target_lang_display(options.target_lang)}对照，不再翻译"
                        + (f"（其中 {len(existing_review)} 处是整段对照，已列入报告请核对）" if existing_review else ""),
                    )
                shared_geometry = session.geometry(lambda: cad_layout.geometry(records))
                layout_groups = find_layout_merges(
                    records, units, {unit.unit_id for unit in candidates}, _plain_text, _has_translatable_content,
                    joinable=lambda text: not _has_real_words(text) and _has_translatable_content(text),
                    solid_segments=shared_geometry[0],
                    check_stop=self._check_stop,
                )
                if layout_groups:
                    candidates = _merged_candidates(units, candidates, layout_groups)
                    stats.text_merged = len(layout_groups)
                    self._emit("scan", 1, 1, f"{len(layout_groups)} 处拆开写的文字已合成整句翻译，译文按整组的位置排")
            if stats.legacy_text_restored:
                self._emit(
                    "scan", 1, 1,
                    f"发现 {stats.legacy_text_restored} 处老编码中文（原图把中文存成了西文乱码），已还原成中文翻译",
                )
            if is_enabled(CAD_TEXT_MERGE) and not bilingual:
                merge_groups = find_text_merges(
                    records, units, {unit.unit_id for unit in candidates}, _plain_text, _has_translatable_content,
                    check_stop=self._check_stop,
                )
                if merge_groups:
                    candidates = _merged_candidates(units, candidates, merge_groups)
                    stats.text_merged = len(merge_groups)
                    self._emit("scan", 1, 1, f"{len(merge_groups)} 处拆成几行或逐字分开写的文字已合成整句翻译")
            timings["scan"] = round(time.perf_counter() - started_at, 4)
            self._emit("scan", 1, 1, f"找到 {len(candidates)} 处可翻译文字")
            skipped_numbers = stats.skipped_non_text
            skipped_codes = stats.skipped_codes
            skipped_words = stats.skipped_target_language - stats.skipped_codes
            if skipped_numbers or skipped_codes or skipped_words:
                # 文字实体和待翻译差得多时，用户第一反应是「是不是识别错了」：把差在哪说清楚。
                self._emit(
                    "scan", 1, 1,
                    f"共 {len(units)} 处文字，其中无需翻译的有：纯数字和符号 {skipped_numbers} 处，"
                    f"编号、轴号、型号和尺寸 {skipped_codes} 处，已是目标语言 {skipped_words} 处",
                )
            texts = list(dict.fromkeys(
                run.text for unit in candidates for run in unit.runs if _has_translatable_content(run.text)
            ))
            if not texts:
                texts = list(dict.fromkeys(unit.plain_text for unit in candidates))
            # V3 译前单行 TEXT 设计说明聚类与续行合并：合并完整条款进翻译列表，免去半截断行碎片化误翻。
            self._check_stop()
            if use_bilingual_v3 and shared_geometry is None:
                shared_geometry = session.cached_geometry()
            # 多行文字、块属性自己的写法：单行文字写回时的键要和它们分开。
            taken = {
                text for unit in units if unit.entity_type != "TEXT" for text in (unit.plain_text, *(run.text for run in unit.runs))
            }
            v3_note_ctx = (
                detect_v3_note_blocks(records, units, [for_writing(unit, taken) for unit in candidates], _plain_text,
                                      check_stop=self._check_stop, exclude_units=existing_ids, geometry=shared_geometry)
                if use_bilingual_v3
                else V3NoteBlockContext()
            )
            # 写回这一段用的写法 → 图上看到的写法（送翻、记录、报告用）。
            shown_as = {
                key: literal(key)
                for key in (*v3_note_ctx.extra_texts, *v3_note_ctx.merged_fragment_texts, *(
                    for_writing(unit, taken).plain_text for unit in candidates if unit.entity_type == "TEXT"
                )) if key not in taken and literal(key) != key
            }
            note_clauses = [(clause_key(clause), clause.entity_ids) for block in v3_note_ctx.blocks for clause in block.clauses]
            pairs_unknown = {shown_as.get(text, text) for text in texts_with(unknown_ids, units, layout_groups, note_clauses)}
            v3_note_ctx = replace(
                v3_note_ctx, extra_texts=[shown_as.get(text, text) for text in v3_note_ctx.extra_texts],
                merged_fragment_texts={shown_as.get(text, text) for text in v3_note_ctx.merged_fragment_texts},
            )
            if use_bilingual_v3 and shared_geometry is None:
                session.remember_geometry((v3_note_ctx.solid_segments, v3_note_ctx.curve_segments))
            self._check_stop()
            formulas = _standalone_formulas(candidates, records, v3_note_ctx, {*job.glossary, *self.reviewed_sources})
            formula_texts = {unit.plain_text.strip() for unit in candidates if unit.unit_id in formulas}
            if formulas:
                candidates = [unit for unit in candidates if unit.unit_id not in formulas]
                still_needed = {text for unit in candidates for text in (unit.plain_text, *(run.text for run in unit.runs))}
                texts = [text for text in texts if text in still_needed]
                stats.kept_formulas = len(formulas)
                self._emit("scan", 1, 1, f"{len(formulas)} 处尺寸公式（如 260x10=2600、B/2）原样保留，不翻译")
            if use_bilingual_v3 and v3_note_ctx.extra_texts:
                # 分图层的「仅译文」那一版还要逐行写，续行碎片也得有译文，不去掉。
                filtered_texts = (
                    list(texts) if layered else [t for t in texts if t not in v3_note_ctx.merged_fragment_texts]
                )
                for merged_text in v3_note_ctx.extra_texts:
                    if _has_translatable_content(merged_text) and merged_text not in filtered_texts:
                        filtered_texts.append(merged_text)
                texts = filtered_texts
                if self.note_edits is not None:
                    self.note_edits(v3_note_ctx)
            # 拿不准语种的整条文字里，各段格式文字自己也拿不准的，翻译时让模型确认语种。
            uncertain_texts = {
                text
                for unit in candidates
                if unit.unit_id in uncertain_units
                for text in ([run.text for run in unit.runs] or [unit.plain_text])
                if classify_text_language(strip_cad_controls(text), options.target_lang) == _LANG_UNSURE
            }
            folded_from: dict[str, str] = {}
            fold_cjk = is_enabled(CAD_CJK_SPACES) and _folds_cjk_spaces(options.source_lang)
            # 老编码中文：先还原成中文，再和普通中文一起按 cad_cjk_spaces 去掉汉字间空格，
            # 避免普通带空格中文和乱码还原出的带空格中文被分成两条去重失败并相互遮蔽。
            if stats.legacy_text_restored:
                legacy = {
                    text: (fold_cjk_spaces(value) if fold_cjk else value)
                    for text in texts
                    if (value := _legacy_chinese(text)) is not None
                }
                if legacy:
                    folded_from.update(legacy)
                    texts = list(dict.fromkeys(folded_from.get(text, text) for text in texts))
                    uncertain_texts = {folded_from.get(text, text) for text in uncertain_texts} - set(legacy.values())
            # 汉字之间的空格去掉再去重、查记忆库、送模型（开关 cad_cjk_spaces）：原文 → 去掉空格的那句。
            if fold_cjk:
                cjk_folded = {text: fold_cjk_spaces(text) for text in texts if fold_cjk_spaces(text) != text}
                if cjk_folded:
                    folded_from.update(cjk_folded)
                    texts = list(dict.fromkeys(cjk_folded.get(text, text) for text in texts))
                    uncertain_texts = {cjk_folded.get(text, text) for text in uncertain_texts}
            # 翻译这一段（文档说明 → 记忆库 → 术语表 → 送模型 → 收下 → 修复 → 定稿检查 → 进记忆库）：
            # 由统一核心「每张图纸去重」的走法驱动（core.translation_core.drawing_flow），调下面的 _drawing_* 方法。
            job.candidates = candidates
            job.texts = texts
            job.uncertain_texts = uncertain_texts
            job.text_keys = folded_from

            self._active_facts_session = session
            try:
                flow.translate(job)
            finally:
                self._active_facts_session = None
            translations = job.translations
            invalid_reasons = job.invalid_reasons
            # 写回按各自原文找译文：带空格的原文用去掉空格那句的译文。
            for original, folded in folded_from.items():
                if folded in translations:
                    translations.setdefault(original, translations[folded])
                if folded in job.kept_texts:
                    job.kept_texts.add(original)
            def keep_source(reasons: Mapping[str, str]) -> None:
                """这几句的译文不写，图上留原文，列进需复核。"""
                for text, reason in {folded_from.get(key, key): reason for key, reason in reasons.items()}.items():
                    for key in [key for key in translations if folded_from.get(key, key) == text]:
                        del translations[key]
                    invalid_reasons[text] = reason
                    stats.untranslated += 1

            # 真正要写的字（换过全角标点之后）再查一遍：写进去看不见的，保留原文。
            keep_source({
                key: "译文为空" for key, value in _font_safe(translations, font, own_font).items()
                if key not in job.kept_texts and draws_nothing(_plain_text(value))
            })
            kept_texts = job.kept_texts
            review_accepted = job.review_accepted
            review_drafts = job.review_drafts
            quality_review = job.quality_review
            for text in pairs_unknown:
                quality_review.setdefault(folded_from.get(text, text), ("pair_unknown", PAIR_UNKNOWN_REVIEW))
            term_review = job.term_review
            # 写一遍，逐句核对字都在；有哪句会丢字，就去掉它从原图重写（见 cad_write_check）。
            untouched, all_candidates, first_handles = list(records), candidates, copy.copy(handles)
            attempt = 0
            while True:
                stats_before = copy.deepcopy(stats)
                # 尺寸标注图上显示的那份（*D 图块）跟着替代文字的译文改；不送翻译、不计入已翻译条数。
                derived_units, derived_translations = derive_dimension_translations(units, translations)
                derived_only = {key: value for key, value in derived_translations.items() if key not in translations}
                translations.update(derived_only)
                templates = {
                    run.text: unit.derived_from for unit in derived_units for run in unit.runs if run.text in derived_only
                }
                candidates = all_candidates
                if derived_units:
                    candidates = sorted([*candidates, *derived_units], key=lambda unit: unit.record_indices[0])
                # 合成的整句单独写回（write_text_merges），不走下面逐条写的循环；对照表里照列。
                # 双语合成的整组（layout_groups）留在待写回里，由 V3 按整组的位置排；仅译文的整句单独写回。
                merged_units = [
                    unit for unit in candidates if unit.unit_id.startswith(_MERGED_PREFIX) and not layout_groups
                ]
                if merged_units:
                    candidates = [unit for unit in candidates if not unit.unit_id.startswith(_MERGED_PREFIX)]
                self._check_stop()
                escaped_translations = {
                    key: key if translations[text] == text else escape_single_line(translations[text])
                    for key, text in shown_as.items() if text in translations
                }
                write_kwargs: dict[str, Any] = {
                    "translations": {**translations, **escaped_translations},
                    "units": units, "candidates": [for_writing(unit, taken) for unit in candidates],
                    "kept_texts": kept_texts | {key for key, text in shown_as.items() if text in kept_texts},
                    "style_name": style_name, "font": font, "own_font": own_font, "run_font": run_font,
                    "escape_unicode": escape_unicode, "signatures_before": signatures_before,
                    "merge_groups": [replace(group, text=writing_key(group.text, taken)) for group in merge_groups],
                    "layout_groups": layout_groups,
                    # 前几遍认不准是谁吞的只怪一句；还查得出来就把查出的一次去掉，不再一遍遍重写。
                    "check": (check := WriteCheck(_plain_text, _content_key, blame_all=attempt >= 4)),
                }
                layered_report: dict[str, Any] | None = None
                # 进度条从这里起算「生成文件」：以前要等设计说明排完才报第一句，大图纸在 77% 的
                # 「正在翻译图纸文字」上一停就是半小时。
                self._write_span = (0.0, _WRITE_SHARE_LAYOUT)
                self._write_tick_at = self._write_log_at = time.monotonic()
                self._check_stop()
                self._emit("write", 0, 1, "正在把译文写入图纸并排版")
                try:
                    if layered:
                        outcome, layered_report = self._write_layered(
                            records, options=options, can_mark=can_mark, use_bilingual_v3=use_bilingual_v3,
                            v3_note_ctx=v3_note_ctx, stats=stats, texts=texts, **write_kwargs,
                        )
                        handles = HandleAllocator(records)
                    else:
                        outcome = self._write_translations(
                            records, options=options, bilingual=bilingual, use_bilingual_v3=use_bilingual_v3,
                            handles=handles, can_mark=can_mark, v3_note_ctx=v3_note_ctx, stats=stats, **write_kwargs,
                        )
                    break
                except SentencesLost as lost:
                    attempt += 1
                    # 整个退回写之前的样子（排版挪过的原文也还原），这几句留原文，其余重写。
                    records[:] = untouched
                    handles = copy.copy(first_handles)
                    vars(stats).update(vars(stats_before))
                    for key in derived_only:
                        del translations[key]
                    before = len(translations)
                    keep_source({shown_as.get(text, templates.get(text, text)): REASON_TEXT_LOST for text in lost.texts})
                    if len(translations) == before:  # 一句也没去掉，再写还是一样
                        raise CadPipelineError("有译文写进图里会丢字，为安全起见，未生成译文图纸。") from lost
                    self._emit("write", 0, 1, f"{len(lost.texts)} 句译文写进图里会丢字，已保留原文，正在重新写入", level="WARN")
            del untouched
            if not self.trust_translations:
                for text in check.unsure:
                    text = shown_as.get(text, templates.get(text, text))
                    quality_review.setdefault(folded_from.get(text, text), ("format_code", _QUALITY_PROBLEMS["format_code"]))
            flow.share_finals(job)
            written, unchanged = outcome.written, outcome.unchanged
            layout_unresolved, source_scaled = outcome.layout_unresolved, outcome.source_scaled
            for item in (*layout_unresolved, *source_scaled):
                # 几句连起来的整段不在 shown_as 里，也要换回图上的写法；多行文字自己的写法不动。
                if (text := str(item.get("source") or "")) not in taken:
                    item["source"] = literal(text)
                    if "translation" in item:
                        item["translation"] = literal(str(item["translation"]))
            bilingual_outside, bilingual_omitted = outcome.bilingual_outside, outcome.bilingual_omitted
            v3_replaced_source_units = outcome.v3_replaced_source_units
            changed_leaders = outcome.changed_leaders
            legacy_repaired = outcome.legacy_repaired
            is_dwg = output.suffix.lower() == ".dwg"
            output_version = resolve_output_version(source, options.output_version) if is_dwg else None
            if output_version is not None and source.suffix.lower() == ".dwg" and column_mtext_count(records):
                # 存 2018 以前的格式：转换工具会截掉分栏文字，先按原图的分栏拆成每栏一段。
                self._split_columns(source, records, handles, stats, output_version, temp_root)
            if changed_leaders and is_enabled(CAD_MLEADER_TEXT):
                drop_proxy_graphics(records, changed_leaders)
            write_started = time.perf_counter()
            self._check_stop()
            translated_dxf = temp_root / f"{source.stem}_translated.dxf"
            _write_dxf_records(translated_dxf, records, dxf_encoding)
            self._write_span = (0.0, 1.0)
            self._write_tick(_WRITE_SHARE_SAVED_DXF)
            shutil.copy2(translated_dxf, evidence_dir / "translated.dxf")
            persisted_work_dxf = output.with_suffix(output.suffix + ".work.dxf")
            if options.keep_work_dxf:
                shutil.copy2(translated_dxf, persisted_work_dxf)
            staged_output = temp_root / f"{source.stem}_staged{output.suffix.lower()}"
            # 写进去的每段文字（和读回时同一个取法）：写完读回来逐段核对，少了字的列进报告。
            written_report = CadLockReport()
            written_texts = [
                unit.plain_text
                for unit in extract_cad_text_units(
                    records,
                    lock_report=written_report,
                    include_block_text=options.include_block_text,
                    locked_blocks=options.locked_blocks,
                    locked_layers=options.locked_layers,
                )
            ] if options.verify_roundtrip else []
            hidden_written = _written_hidden(lock_report.hidden_texts, written_report.hidden_texts)
            written_texts += hidden_written
            if is_dwg:
                if self.converter is None:
                    raise CadPipelineError("翻译 DWG 需要先连接图纸转换工具。")
                if output_version is not None:
                    self._emit("write", 0, 1, f"译文图纸将保存为 AutoCAD {output_version[4:]} 格式")
                self._save_dwg(translated_dxf, staged_output, output_version)
            else:
                shutil.copy2(translated_dxf, staged_output)
            timings["write"] = round(time.perf_counter() - write_started, 4)
            self._emit("write", 1, 1, "译文已写入图纸")
            verification_dxf = translated_dxf
            self._check_stop()
            if is_dwg and options.verify_roundtrip:
                verification_dxf = temp_root / f"{source.stem}_verify.dxf"
                self._read_back_dwg(staged_output, verification_dxf)
            content_lost: list[dict[str, Any]] = []
            if options.verify_roundtrip:
                self._check_stop()
                # 译文已经写进文件，往下只核对读回来的那一份：先放掉内存里这一份（job 里
                # 也引用着同一个列表，所以清空而不是 del），大图纸不必同时装着两份。
                codepage = _header_value(records, "$DWGCODEPAGE")
                has_columns = bool(column_mtext_count(records))
                records.clear()
                output_report = CadLockReport()
                output_records, output_units = _read_output_units(verification_dxf, options, output_report)
                content_lost = lost_texts(
                    written_texts,
                    [unit.plain_text for unit in output_units] + (output_report.hidden_texts if hidden_written else []),
                )
                if content_lost and is_dwg and output_version is not None:
                    # 转换工具从 DXF 往 2018 以前的格式（2007、2010、2013 都试过）存分栏的多行文字时，
                    # 会截掉一大段；2018 格式一字不少。存老格式丢了字，就改存 2018 再核对一遍。
                    reason = fallback_reason(content_lost, codepage, has_columns=has_columns)
                    self._emit(
                        "verify", 1, 2,
                        f"存成 AutoCAD {output_version[4:]} 格式后读回核对，有 {len(content_lost)} 段文字不完整"
                        f"{f'（{reason}）' if reason else ''}，改存为 AutoCAD 2018 格式",
                        level="WARN",
                    )
                    stats.output_version_fallback = output_version
                    stats.output_version_fallback_reason = reason
                    output_version = None
                    output_records, output_units = [], []
                    staged_output = temp_root / f"{source.stem}_staged_2018{output.suffix.lower()}"
                    self._save_dwg(translated_dxf, staged_output, None)
                    verification_dxf = temp_root / f"{source.stem}_verify_2018.dxf"
                    self._read_back_dwg(staged_output, verification_dxf)
                    output_report = CadLockReport()
                    output_records, output_units = _read_output_units(verification_dxf, options, output_report)
                    content_lost = lost_texts(
                        written_texts,
                        [unit.plain_text for unit in output_units]
                        + (output_report.hidden_texts if hidden_written else []),
                    )
                stats.content_lost = len(content_lost)
                if content_lost:
                    self._emit(
                        "verify", 1, 2,
                        f"写入后读回核对，有 {len(content_lost)} 段文字和写进去的不一致（可能丢字），已列入报告，请复核",
                        level="WARN",
                    )
                expected_units = (
                    len(units) - v3_replaced_source_units + stats.bilingual_added
                    + stats.layout_wrapped + stats.column_pieces_added - stats.merged_removed
                )
                hidden = _hidden_still_there(hidden_written, lock_report.hidden_texts, output_report.hidden_texts)
                if layered:
                    # 分图层：三版里不一样的文字各一份，加的条数随排版走；核对「一处也没少」即可。
                    if options.check_entity_counts and len(output_units) + hidden < len(units) - v3_replaced_source_units:
                        raise CadPipelineError("写入译文后，图纸中的文字数量比原图少，为安全起见，未生成译文图纸。")
                elif options.check_entity_counts and expected_units not in {len(output_units), len(output_units) + hidden}:
                    raise CadPipelineError("写入译文后，图纸中的文字数量与原图不一致，为安全起见，未生成译文图纸。")
            else:
                output_records, output_units = records, extract_cad_text_units(
                    records,
                    include_block_text=options.include_block_text,
                    locked_blocks=options.locked_blocks,
                    locked_layers=options.locked_layers,
                )
            stats.unknown_entity_count = sum(
                1 for record in output_records
                if record.code == 0 and (record.value.upper().startswith("ACAD_PROXY") or record.value.upper().startswith("PROXY"))
            )
            unsupported_features: list[str] = []
            if stats.unknown_entity_count:
                unsupported_features.append("proxy_entities")
            if any("%<\\" in record.value for record in output_records):
                unsupported_features.append("fields")
            if any(record.code == 2 and "$" in record.value for record in output_records):
                unsupported_features.append("xrefs")
            if any(record.code in {3, 7} and (".SHX" in record.value.upper() or ".TTF" in record.value.upper()) for record in output_records):
                unsupported_features.append("fonts")
            # 双语图纸本来就留着原文，残留原文扫描对它没有意义。
            if options.scan_residual and not bilingual and not layered:
                # 补译后仍夹着原文、已逐条列进需复核的，不再另算一遍（同一处报两次，用户会当成两处问题）。
                flagged = {
                    str(written.get(text, translations.get(text, ""))).strip()
                    for text, (kind, _detail) in quality_review.items()
                    if kind == "residual"
                }
                # 没译出来、原样留着的也已逐条列进需复核（「未获得译文」），同理不再算成「译文里夹着原文」。
                flagged.update(
                    text.strip() for text in texts if text not in translations and text not in kept_texts
                )
                flagged |= formula_texts  # 有意保留的尺寸公式
                stats.residual_foreign_text_count = sum(
                    1 for unit in output_units
                    if _has_translatable_content(unit.plain_text)
                    and _is_residual_foreign_text(strip_cad_controls(unit.plain_text), options.target_lang)
                    and unit.plain_text.strip() not in flagged
                    and not kept_by_user_rules(unit.plain_text)
                )
            # 只数原文没有的乱码字符：原文自带的勾选框 □ 照抄进译文不算
            garbled_targets = {
                str(value).strip() for key, value in written.items() if value and has_garbled_chars(value, key)
            }
            replacements = [unit.plain_text for unit in output_units if unit.plain_text in garbled_targets]
            stats.replacement_characters = len(replacements) if options.scan_replacement_chars else 0
            # ODA is allowed to normalize DXF record ordering and auxiliary
            # tables during a DWG round trip. Entity/text counts are the
            # stable structural checks; raw record count is deliberately not
            # treated as a failure signal.
            timings["verify"] = round(time.perf_counter() - started_at - sum(timings.values()), 4)
            timings["total"] = round(time.perf_counter() - started_at, 4)
            self._emit("verify", 1, 1, "已检查译文是否完整、有无乱码")
            unresolved = [
                {"source": text, "reason": invalid_reasons.get(text, "未获得译文")}
                for text in texts
                if text not in translations and text not in kept_texts
            ]
            unit_reports: list[dict[str, str]] = []
            sent_texts = set(texts)
            # 说明块里几行合成的整句单独送翻，不属于哪一个实体：各实体之后补上，对照表里才看得到、改得了，
            # 重新写回才有它的译文。
            in_units = {
                folded_from.get(text, text)
                for unit in [*candidates, *merged_units] for text in ([run.text for run in unit.runs] or [unit.plain_text])
            }
            note_units = [
                replace(units[0], unit_id=f"note:{number}", plain_text=text, runs=())
                for number, text in enumerate((text for text in texts if text not in in_units), 1)
            ]
            for unit in [*candidates, *merged_units, *note_units]:
                for run in unit.runs or (CadTextRun(0, len(unit.plain_text), unit.plain_text),):
                    source_text = folded_from.get(run.text, run.text)
                    # 一段多行文字里的纯数字、符号小段（「3.0」「Φ4@50」）不翻译、原样保留，
                    # 不列进对照表：以前列成「未译出」，用户填了译文也写不回去。
                    if not source_text or source_text not in sent_texts:
                        continue
                    target_text = translations.get(source_text, "")
                    if target_text and source_text in review_drafts:
                        unit_reports.append({"unit_id": unit.unit_id, "source": source_text, "translation": target_text, "status": "review", "reason": f"复查未通过，已写入最后一版译文：{review_drafts[source_text]}"})
                    elif target_text and source_text in term_review:
                        unit_reports.append({"unit_id": unit.unit_id, "source": source_text, "translation": target_text, "status": "review", "reason": term_review[source_text]})
                    elif target_text and source_text in quality_review:
                        unit_reports.append({"unit_id": unit.unit_id, "source": source_text, "translation": target_text, "status": "review", "reason": quality_review[source_text][1]})
                    elif target_text:
                        why = f"未通过自动检查，经复查意思一致：{review_accepted[source_text]}" if source_text in review_accepted else ""
                        unit_reports.append({"unit_id": unit.unit_id, "source": source_text, "translation": target_text, "status": "translated", "reason": why})
                    elif source_text in kept_texts:
                        unit_reports.append({"unit_id": unit.unit_id, "source": source_text, "translation": "", "status": "kept", "reason": ""})
                    else:
                        unit_reports.append({"unit_id": unit.unit_id, "source": source_text, "translation": "", "status": "unresolved", "reason": invalid_reasons.get(source_text, "未获得译文")})
            manifest_path = output.with_suffix(output.suffix + ".manifest.json")
            report_path = output.with_suffix(output.suffix + ".report.json")
            summary_path = output.with_suffix(output.suffix + ".summary.md")
            manifest = {
                "schema_version": 1,
                "source": str(source),
                "source_sha256": source_sha256 or hashlib.sha256(source.read_bytes()).hexdigest(),
                "output": str(output),
                "work_dxf": str(persisted_work_dxf) if options.keep_work_dxf else None,
                "source_extension": source.suffix.lower(),
                "target_lang": options.target_lang,
                # 单行文字照字面取字的版本翻的；没有这一项的旧记录，重新写回时按旧办法（见 cad_review）。
                "single_line_literal": is_literal(),
                "stats": asdict(stats),
                "unresolved_count": len(unresolved),
                "replacement_character_count": len(replacements),
                "timings": timings,
                "units": unit_reports,
                "layout_overflow": layout_unresolved,
                # 原图旁边已有目标语言整段对照、没再翻的（只看得出挨得近，请核对是不是对应的译文）。
                "existing_translation_review": existing_review,
                "existing_translation_model_check": existing_model_check,
                # 认作原图已有译文、没再翻的原文（全部；上面 review 是其中拿不准的）。
                "existing_translation_skipped": existing_skipped,
                # 同上，逐处记：重新写回时照它来，不再判断一遍。
                "existing_translation_units": existing_units,
                # 原图存成西文乱码、已改写成还原出来的中文的：句柄、乱码原样、改成的中文。
                "legacy_text_repaired": legacy_repaired,
                # 原文缩小了的：表格格内优先时整格原文（`` / `` 隔开）同比缩小，或缩字时原文跟着缩；缩到的比例。
                "source_scaled": source_scaled,
                # 实际存成的 DWG 版本（None：DXF，或默认的 2018）；按设置该存的老版本会丢字、改存 2018 时
                # output_version_fallback 是原来要存的版本。
                "output_version": (output_version or DWG_DEFAULT_OUTPUT) if is_dwg else None,
                "output_version_fallback": stats.output_version_fallback,
                "content_lost": content_lost,
                # 分栏说明后面没有空处、英文缩到最小仍放不下没写进图纸的：整段原文和英文。
                "bilingual_outside": bilingual_outside,
                "bilingual_omitted": bilingual_omitted,
                "summary": str(summary_path),
                "unsupported_features": unsupported_features,
                # 分图层：三个图层名、图层状态、复制的布局、原地写所选版本的（表格、多行属性……）。
                "layered": layered_report,
                # 程序没读的文字：不处理的实体类型里像文字的（按类型数）、嵌入对象里改不了的（按种类数）。
                "unread_text": unread,
            }
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            report_path.write_text(json.dumps({**manifest, "unresolved": unresolved}, ensure_ascii=False, indent=2), encoding="utf-8")
            summary_lines = [
                f"# CAD 翻译摘要：{source.name}", "",
                f"- 输出：`{output.name}`", f"- 已翻译文字：{stats.changed} 处",
                f"- 保留原文（已是目标语言或译文与原文相同）：{stats.kept_units} 处",
                f"- 未译出：{len(unresolved)} 处", f"- 未采用记忆库设定译法：{len(term_review)} 处",
                f"- 复查未通过、已写入最后一版译文：{sum(1 for text in review_drafts if text in translations)} 处",
                f"- 译文中仍有原文：{stats.residual_foreign_text_count + _count_kind(quality_review, 'residual')} 处",
                *(
                    [f"- 证件号、日期、人名与原文对不上：{_count_kind(quality_review, 'key_info')} 处"]
                    if _count_kind(quality_review, "key_info")
                    else []
                ),
                *(
                    [f"- {REASON_WRONG_LANGUAGE}：{_count_kind(quality_review, 'wrong_language')} 处"]
                    if _count_kind(quality_review, "wrong_language")
                    else []
                ),
                *(
                    [f"- {REASON_NUMBER}：{_count_kind(quality_review, 'number')} 处"]
                    if _count_kind(quality_review, "number")
                    else []
                ),
                *(
                    [f"- {_QUALITY_PROBLEMS['deterministic_qa']}：{_count_kind(quality_review, 'deterministic_qa')} 处"]
                    if _count_kind(quality_review, "deterministic_qa")
                    else []
                ),
                *([f"- 原文缩小了的：{_scaled_parts(source_scaled)}（每处明细在报告里）"] if source_scaled else []),
                *(f"- {line}" for line in (layered_report or {}).get("summary", [])),
                f"- 缩到最小字号比例仍与相邻文字重叠或超出图框：{stats.layout_unresolved} 处",
                *(
                    [f"- 原图旁边已有译文、没再翻译：{stats.existing_translation} 处"
                     + (f"（其中 {stats.existing_translation_review} 处是整段对照，请核对）"
                        if stats.existing_translation_review else "")]
                    if stats.existing_translation
                    else []
                ),
                *(
                    [f"- 老编码中文（原图存成了西文乱码）还原后翻译：{stats.legacy_text_restored} 处"
                     + (f"，其中 {stats.legacy_text_repaired} 处原文已改写成中文（报告里有对照）"
                        if stats.legacy_text_repaired else "，原文保持不动")]
                    if stats.legacy_text_restored
                    else []
                ),
                f"- 写入后读回核对，和写进去的不一致（可能丢字）：{len(content_lost)} 处",
                *_unread_text_lines(unread),
                *(
                    [(f"- 存成 AutoCAD {stats.output_version_fallback[4:]} 格式会丢字"
                      f"（{stats.output_version_fallback_reason or '读回核对少了字'}），已改存为 AutoCAD 2018 格式，"
                      "AutoCAD 2017 及更早的版本打不开")]
                    if stats.output_version_fallback
                    else []
                ),
                *(
                    f"  - 写入 {item['written_chars']} 字、读回 {item['found_chars']} 字：{_summary_excerpt(item['source'])}"
                    for item in content_lost
                ),
                *(
                    [(f"- 分栏说明的英文在原位放不下，已放到图框外新开的「设计说明{get_target_lang_display(options.target_lang)}译文」里："
                      f"{len(bilingual_outside)} 段（每段前标了对应的中文；只打印图框内时这块打不出来）")]
                    if bilingual_outside
                    else []
                ),
                *(f"  - {_summary_excerpt(item['source'])}" for item in bilingual_outside),
                *(
                    [f"- 分栏说明的英文在原位放不下、图框外也没有空地，未写进图纸：{len(bilingual_omitted)} 处（英文见下表）"]
                    if bilingual_omitted
                    else []
                ),
                *(f"  - {_summary_excerpt(item['source'])}" for item in bilingual_omitted),
                "",
                "| 编号 | 原文 | 译文 | 状态 | 原因 |", "|---|---|---|---|---|",
            ]
            for item in unit_reports:
                label = _UNIT_STATUS_LABELS.get(str(item.get("status") or ""), item.get("status", ""))
                if item.get("status") == "translated" and str(item.get("source") or "") in unchanged:
                    label = "译文与原文相同"
                row = {**item, "status": label}
                summary_lines.append("| {unit_id} | {source} | {translation} | {status} | {reason} |".format(**{key: str(value).replace("|", "\\|") for key, value in row.items()}))
            summary_path.write_text("\n".join(summary_lines) + "\n", encoding="utf-8")
            # Publish only after the output and all review artifacts are ready.
            if output.exists():
                raise CadPipelineError("处理期间输出位置出现同名文件，为避免覆盖，未写入译文图纸。")
            shutil.copy2(staged_output, output)
            _discard_evidence(evidence_dir)
            return CadTranslationResult(
                source, output, persisted_work_dxf if options.keep_work_dxf else translated_dxf,
                manifest_path, report_path, stats, unresolved, timings, summary_path,
                term_review=[{"source": text, "reason": detail} for text, detail in term_review.items()],
                review_accepted=[
                    {"source": text, "translation": translations.get(text, ""), "reason": why}
                    for text, why in review_accepted.items()
                    if text in translations
                ],
                review_drafts=[
                    {"source": text, "translation": translations.get(text, ""), "reason": why}
                    for text, why in review_drafts.items()
                    if text in translations
                ],
                quality_review=[
                    {
                        "source": text,
                        "translation": translations.get(text, ""),
                        "kind": kind,
                        "problem": _QUALITY_PROBLEMS[kind],
                        "reason": detail,
                    }
                    for text, (kind, detail) in quality_review.items()
                    if text in translations
                ],
                content_lost=content_lost,
                bilingual_outside=bilingual_outside,
                bilingual_omitted=bilingual_omitted,
            )

    def _write_layered(
        self,
        records: list[DxfRecord],
        *,
        options: CadPipelineOptions,
        can_mark: bool,
        use_bilingual_v3: bool,
        v3_note_ctx: V3NoteBlockContext,
        stats: CadTranslationStats,
        texts: Sequence[str],
        **write_kwargs: Any,
    ) -> tuple[_WriteOutcome, dict[str, Any]]:
        """「分图层」：按「仅译文」和「双语（原文在上）」各写一遍，再和原图合成三个图层（core.cad_layers）。

        两遍都在原图的浅拷贝上写（记录不可变，写回只换列表里的元素），原图 ``records`` 最后换成合成的。
        计数和报告用默认显示的那一版；另一版的计数写在草稿统计里，不进报告。
        """
        default_kind = default_kind_of(options.layered_default)
        passes: dict[str, tuple[list[DxfRecord], _WriteOutcome]] = {}
        for kind, mode, label, span in (
            ("translation", "translation", "仅译文", (0.0, 0.2)),
            ("bilingual", "source_first", "双语", (0.2, 0.55)),
        ):
            self._write_span = span
            copy_records = list(records)
            pass_stats = stats if kind == default_kind else copy.deepcopy(stats)
            self._emit("write", 0, 1, f"分图层写入：正在排「{label}」那一版")
            outcome = self._write_translations(
                copy_records,
                options=replace(options, display_mode=mode),
                bilingual=kind == "bilingual",
                use_bilingual_v3=use_bilingual_v3 and kind == "bilingual",
                handles=HandleAllocator(copy_records),
                can_mark=can_mark,
                v3_note_ctx=v3_note_ctx if kind == "bilingual" else V3NoteBlockContext(),
                stats=pass_stats,
                **write_kwargs,
            )
            passes[kind] = (copy_records, outcome)
        self._write_span = (0.0, _WRITE_SHARE_LAYOUT)
        self._write_tick(0.55 / _WRITE_SHARE_LAYOUT)
        names = layer_names(options.source_lang, options.target_lang, texts)
        merged, report = merge_layered(
            records,
            passes["translation"][0],
            passes["bilingual"][0],
            names=names,
            default_kind=default_kind,
            lock_others=options.layered_lock_others,
            can_mark=can_mark,
            companion_sources=passes["bilingual"][1].companion_sources,
        )
        records[:] = merged
        self._write_tick(1.0)
        summary = layered_summary(report, names, default_kind)
        if report.unsupported:
            summary = [f"这张图纸没有实体句柄（R12 格式），无法分图层，已按「{'仅译文' if default_kind == 'translation' else '双语'}」写入"]
            self._emit("write", 1, 1, summary[0], level="WARN")
        else:
            for line in summary:
                self._emit("write", 1, 1, line)
        layered_report = {
            "layers": {"source": names.source, "translation": names.translation, "bilingual": names.bilingual},
            "default": default_kind,
            "lock_others": options.layered_lock_others,
            "split": report.split,
            "in_place": report.in_place,
            "attributes_as_text": report.attributes_as_text,
            "dimensions_copied": report.dimensions_copied,
            "layer_states": report.layer_states,
            "layouts_copied": report.layouts_copied,
            "unsupported": report.unsupported,
            "summary": summary,
        }
        # 改过字的多重引线：合成后原图的引线挪进原文层（字没改），两种译文层里的是复制件（字改了），
        # 写盘前删掉复制件存着的旧图形缓存。两遍写回记的是各自副本里的对象，合成后对不上，按图层重找。
        translated_layers = {names.translation.upper(), names.bilingual.upper()}
        leaders = {
            id(records[start])
            for start, end in _record_entity_ranges(records)
            if records[start].value.strip().upper() in _MLEADER_TYPES
            and next((r.value.strip() for r in records[start + 1:end] if r.code == 8), "").upper() in translated_layers
        }
        # 图上看不见的引线原地改字，用的就是所选那一遍的记录。
        leaders |= passes[default_kind][1].changed_leaders
        return replace(passes[default_kind][1], changed_leaders=leaders), layered_report

    def _write_translations(
        self,
        records: list[DxfRecord],
        *,
        translations: Mapping[str, str],
        options: CadPipelineOptions,
        bilingual: bool,
        use_bilingual_v3: bool,
        units: Sequence[CadTextUnit],
        candidates: Sequence[CadTextUnit],
        kept_texts: set[str],
        handles: HandleAllocator,
        style_name: str | None,
        font: tuple[str, str] | None,
        own_font: bool,
        run_font: str | None,
        can_mark: bool,
        escape_unicode: bool,
        v3_note_ctx: V3NoteBlockContext,
        stats: CadTranslationStats,
        signatures_before: Any,
        merge_groups: Sequence[MergeGroup] = (),
        layout_groups: Sequence[MergeGroup] = (),
        check: WriteCheck,
    ) -> _WriteOutcome:
        """把译文按 ``options.display_mode`` 写进 ``records``（原地改），含排版、缩字、表格同步。

        「分图层」时同一份译文要按「仅译文」和「双语」各写一遍（见 core.cad_layers），所以单独成一步。
        """
        # 写进图纸的译文：用兼容的 SHX 字体时，弯引号、长破折号、œ 这类字体里可能没有的
        # 字符换成同义写法（报告里仍是模型给的原样）。
        written = _font_safe(translations, font, own_font)
        # 编号、单字母标签这类译前译后一样的（M1、E、AS、300×300×20）：双语时只差大小写、
        # 全半角也不再重复写一行；仅译文时一字不差的照常写回（换字体时跟着换）。两种都记
        # 「保留原文」，不算「已翻译文字」。
        if bilingual:
            unchanged = {key for key, value in written.items() if _same_as_source(key, value)}
            written = {key: value for key, value in written.items() if key not in unchanged}
        else:
            unchanged = {key for key, value in written.items() if value.strip() == key.strip()}
        table_plans = plan_table_cells(
            records, candidates, written, display_mode=options.display_mode, escape=escape_unicode,
            run_font=run_font, check=check,
        )
        # V3 双语三级路由（Tier 1 设计说明 → Tier 2 封闭格 B3 → Tier 3 局部标注 C3）：
        # 先按对象身份缓存原候选实体的 0 记录，避免 V3 插入伴生图层或伴生实体后影响余下实体的下标。
        candidate_heads: dict[str, tuple[DxfRecord, int]] = {}
        if use_bilingual_v3:
            for unit in candidates:
                orig_start = _entity_start(records, unit.record_indices[0])
                candidate_heads[unit.unit_id] = (records[orig_start], orig_start)
        v3_stats = (
            apply_v3_bilingual_writeback(
                records,
                units=units,
                # 不可见的属性不另写一段看得见的译文：走下面逐条写的循环，译文写在属性值自己里。
                candidates=[
                    _without_measured_lines(unit, written) for unit in candidates
                    if unit.entity_type != "ATTRIB" or not invisible_attribute(
                        records, head := _entity_start(records, unit.record_indices[0]), _entity_end(records, head))
                ],
                written=written,
                unchanged=unchanged,
                kept_texts=kept_texts,
                handles=handles,
                options=options,
                note_ctx=v3_note_ctx,
                style_name=style_name,
                font=font,
                run_font=run_font,
                can_mark=can_mark,
                encode_text=lambda text, multiline: _encode_dxf_text(text, multiline=multiline, escape=escape_unicode),
                plain_text_fn=_plain_text,
                translated_plain_fn=_translated_plain,
                cjk_fonts=_CJK_TRANSLATION_FONTS,
                mtext_columns_fn=mtext_columns,
                check_stop=self._check_stop,
                progress=self._v3_progress,
                layout_groups=layout_groups,
                check=check,
                parts_fn=lambda unit: _written_parts(unit, written),
            )
            if use_bilingual_v3
            else None
        )
        self._write_tick(0.9)
        v3_handled_heads = v3_stats.handled_head_ids if v3_stats is not None else set()
        v3_replaced_source_units = v3_stats.replaced_source_units if v3_stats is not None else 0
        if v3_stats is not None:
            stats.bilingual_added += v3_stats.bilingual_added
            if v3_stats.notes_blocks_placed and v3_stats.notes_banner_zh:
                self._emit(
                    "write",
                    0,
                    1,
                    f"设计说明排版（{normalize_notes_layout_mode(options.notes_layout_mode)}）：{v3_stats.notes_banner_zh}",
                )
        head_positions = (
            {id(rec): idx for idx, rec in enumerate(records) if rec.code == 0}
            if use_bilingual_v3
            else {}
        )
        fit_sources: dict[int, str] = {}
        # 改过的多行文字 → 原文：表格格子里的放不下时整段缩小（见 fit_table_cells）。
        cell_sources: dict[int, str] = {}
        # 双语新增的译文行 → (它的原文实体, 是否在原文下方)，按对象认。
        added_lines: dict[int, int] = {}
        below = options.display_mode == "source_first"
        # 改成双语的分栏说明 → 它的英文，按对象认。
        column_pending: dict[int, ColumnTranslation] = {}
        # 改过字的多重引线（按 0 记录认）：写盘前删掉它们存着的旧图形缓存（开关 cad_mleader_text）。
        changed_leaders: set[int] = set()
        for unit_no, unit in enumerate(reversed(candidates)):
            if unit_no % 200 == 0:
                self._check_stop()
            fully = bool(unit.runs) and all(
                run.text in written or run.text in unchanged
                for run in unit.runs if _has_translatable_content(run.text)
            )
            changed_unit = any(run.text in written for run in unit.runs)
            if not unit.runs and unit.plain_text in written:
                changed_unit = fully = True
            pending = [run.text for run in unit.runs if _has_translatable_content(run.text)] or [unit.plain_text]
            if use_bilingual_v3:
                orig_head, orig_start = candidate_heads[unit.unit_id]
                if id(orig_head) in v3_handled_heads:
                    if all(text in kept_texts or text in unchanged for text in pending):
                        stats.kept_units += 1
                    else:
                        stats.changed += 1
                    continue
                cur_start = head_positions.get(id(orig_head))
                if cur_start is None:
                    continue
                delta = cur_start - orig_start
                if delta:
                    unit = replace(unit, record_indices=tuple(i + delta for i in unit.record_indices))
                start = cur_start
            else:
                start = _entity_start(records, unit.record_indices[0])
            if unit.derived_from:
                pass
            elif all(text in kept_texts or text in unchanged for text in pending):
                stats.kept_units += 1
            elif changed_unit:
                stats.changed += 1
            if not changed_unit:
                continue
            if unit.entity_type in _MLEADER_TYPES or unit.entity_type == _MLEADER_ATTR:
                changed_leaders.add(id(records[start]))
            if (
                bilingual and below and unit.entity_type == "MTEXT"
                and mtext_columns(records[start + 1:_entity_end(records, start)]) is not None
            ):
                # 分栏的说明：中文一个字不动，英文单独成段，排版时排在中文后面的空处
                # （见 core.cad_columns）。以前接在中文最后，流进下一段说明的位置压着别人。
                english = _assemble_runs(records, unit, written, escape=escape_unicode, run_font=run_font)
                # 排版时按段拆开、去掉空段：按拆完的核对。
                paragraphs = [part for part, _factor, _text in english_paragraphs(english, 1.0)]
                check.intact(["\\P".join(paragraphs)], _written_parts(unit, written), multiline=True)
                column_pending[id(records[start])] = ColumnTranslation(
                    english,
                    unit.plain_text,
                    _translated_plain(unit, written),
                )
                continue
            if unit.entity_type == "MTEXT":
                cell_sources[id(records[start])] = unit.plain_text
            # 多行块属性在自己的宽度里换行，不按单行文字缩（单行那份不显示）。
            multiline_attribute = (
                unit.entity_type in ATTRIBUTE_TYPES and _in_embedded_text(records, unit.record_indices[0])
            )
            parts = _written_parts(unit, written)
            multiline = multiline_attribute or unit.entity_type in {"MTEXT", *_MLEADER_TYPES, *_DIMENSION_TYPES}
            if bilingual:
                added = _write_bilingual(
                    records, unit, written, start,
                    below=below,
                    handles=handles,
                    # SHX 西文字体没有汉字：译文里还留着中文（专有名词、没译出的词）或原文的
                    # 勾选框 □ 这类符号时，这一行沿用原文样式，否则显示成一串问号。
                    style=style_name if fully and (
                        font in _CJK_TRANSLATION_FONTS or not needs_big_font(written.get(unit.plain_text, ""))
                    ) else None,
                    can_mark=can_mark,
                    escape=escape_unicode,
                    run_font=run_font,
                )
                if added is not None:
                    line_start = _entity_end(records, start)
                    text_at = next(i for i in range(line_start, len(records)) if records[i].code == 1)
                    if not is_literal(unit.entity_type):
                        check.intact([records[text_at].value], parts)
                else:
                    own: list[Part] = [(None, unit.original)]
                    parts = _written_parts(_without_measured_lines(unit, written), written)
                    both = own + parts if below else parts + own
                    by_line = _bilingual_dimension(unit, written, below=below)
                    if by_line is not None:
                        both = [(unit.plain_text if translated else None, text) for translated, text in by_line[1]]
                    check.intact([_written_value(records, unit)], both, multiline=multiline)
                if added is not None:
                    stats.bilingual_added += 1
                    fit_sources[id(added)] = unit.plain_text
                    added_lines[id(added)] = id(records[start])
                elif unit.entity_type == "ATTRIB" and not multiline_attribute:
                    fit_sources[id(records[start])] = unit.plain_text
                elif _loose_attdef_as_text(records, unit, start):
                    fit_sources[id(records[start])] = unit.plain_text
                continue
            restyle = (
                style_name is not None
                and fully
                and unit.entity_type in {"TEXT", "ATTRIB", "ATTDEF", "MTEXT"}
                and (font in _CJK_TRANSLATION_FONTS or not needs_big_font(_translated_plain(unit, written)))
            )
            _replace_unit_runs(
                records, unit, written, escape=escape_unicode, strip_shx_fonts=restyle, run_font=run_font,
            )
            if not is_literal(unit.entity_type):  # 照字面显示的不会少字
                check.intact([_written_value(records, unit)], parts, multiline=multiline)
            # 换样式可能多插一条记录（样式名），文字的下标就错开了：先改成一行普通文字。
            loose = _loose_attdef_as_text(records, unit, start)
            if restyle:
                end = _entity_end(records, start)
                records[start + 1:end] = set_style(list(records[start + 1:end]), TRANSLATION_STYLE)
                if multiline_attribute:
                    set_embedded_style(records, start, _entity_end(records, start), TRANSLATION_STYLE)
                stats.restyled += 1
            if multiline_attribute:
                continue
            if unit.entity_type in {"TEXT", "ATTRIB"} or loose:
                fit_sources[id(records[start])] = unit.plain_text
        self._write_tick(0.92)
        tables_synced = apply_table_cells(records, table_plans, can_mark=can_mark)
        if merge_groups:
            def restyle_merged(start: int, piece: str) -> None:
                if style_name is None or not (font in _CJK_TRANSLATION_FONTS or not needs_big_font(piece)):
                    return
                end = _entity_end(records, start)
                records[start + 1:end] = set_style(list(records[start + 1:end]), TRANSLATION_STYLE)
                stats.restyled += 1

            merged = write_text_merges(
                records, merge_groups, written, _plain_text,
                encode=lambda text: _encode_dxf_text(text, multiline=False, escape=escape_unicode),
                restyle=restyle_merged,
                kept_texts=kept_texts,
                check=None if is_literal() else check,
            )
            stats.changed += merged.changed
            stats.kept_units += merged.kept
            stats.merged_removed = merged.removed
            fit_sources.update(merged.fit_sources)
        check.settle()
        if tables_synced:
            self._emit("write", 0, 1, f"{tables_synced} 个表格的单元格已同步为译文，在 AutoCAD 中编辑表格时不会恢复为原文")
        handles.finish()
        legacy_repaired: list[dict[str, str]] = []
        if is_enabled(CAD_LAYOUT_UNITS):
            # 原图存成西文乱码的老编码中文：还原得准的直接改写成中文（maple 2026-12-14「碰到这种错误，直接把他也修复了」）。
            legacy_repaired = repair_garbled_texts(
                records, restore_legacy_text, can_mark=can_mark,
                encode=lambda text, multiline: _encode_dxf_text(text, multiline=multiline, escape=escape_unicode),
            )
            stats.legacy_text_repaired = len(legacy_repaired)
            if legacy_repaired:
                self._emit("write", 0, 1, f"{len(legacy_repaired)} 处老编码乱码已改写成中文，位置和字高不变，已列入报告")
        layout_unresolved: list[dict[str, str]] = list(v3_stats.layout_unresolved) if v3_stats is not None else []
        layout_wrapped: list[dict[str, str]] = []
        # 表格格内优先时原文同比缩小的格（CAD 排版第 3 步），后面缩字那几步缩过的接着记。
        source_scaled: list[dict[str, Any]] = list(v3_stats.cells_shrunk) if v3_stats is not None else []
        if source_scaled:
            stats.source_scaled = len(source_scaled)
            self._emit("write", 0, 1, f"{len(source_scaled)} 格表格里译文排进同一格，格里原文同比缩小"
                       f"（{_scaled_parts(source_scaled)}），已列入报告")
        bilingual_omitted: list[dict[str, Any]] = []
        bilingual_outside: list[dict[str, Any]] = []
        self._write_tick(0.93)
        if column_pending:
            numbers = {id(record): number for number, record in enumerate(r for r in records if r.code == 0)}
            pieces, fitted = place_column_translations(
                records,
                {numbers[key]: item for key, item in column_pending.items() if key in numbers},
                _plain_text,
                bilingual_scale=_BILINGUAL_SCALE,
                settings=FitSettings(options.fit_default_scale, options.fit_min_scale) if options.fit_layout else None,
                new_handle=handles.next,
                marker=lambda head: marker_records(head, MARK_ADDED) if can_mark else [],
                unresolved=bilingual_omitted,
                outside=bilingual_outside,
                labels=lambda: self._outside_labels(options),
                encode=lambda text: _encode_dxf_text(text, multiline=False, escape=escape_unicode),
                sides=options.outside_order,
                # 英文缩到中文 6 成仍放不下：中文也缩一点，再不行才挪到图框外（maple 2026-12-04）。
                shrink_source=can_mark and options.shrink_source,
                mark_scaled=(lambda head, payload: marker_records(head, MARK_SCALED, payload)) if can_mark else None,
                scaled=source_scaled,
            )
            handles.finish()
            stats.bilingual_added += pieces
            stats.layout_fitted += fitted
            stats.bilingual_outside = len(bilingual_outside)
            stats.bilingual_omitted = len(bilingual_omitted)
            if fitted:
                self._emit("write", 0, 1, f"{fitted} 段分栏说明的英文排在中文后面的空处放不下，已按缩字设置缩小")
            if bilingual_outside:
                self._emit(
                    "write", 0, 1,
                    f"{len(bilingual_outside)} 段分栏说明的英文在原位缩到最小比例仍放不下，已按顺序放到图框外"
                    f"新开的「设计说明{get_target_lang_display(options.target_lang)}译文」里，"
                    "每段前标了对应的中文；只打印图框内时这块打不出来",
                    level="WARN",
                )
            if bilingual_omitted:
                self._emit(
                    "write", 0, 1,
                    f"{len(bilingual_omitted)} 段分栏说明的英文在原位放不下，图框外也没有空地，"
                    "为不盖住别的文字未写进图纸，整段英文已列入报告",
                    level="WARN",
                )
        if options.fit_layout:
            # 单行文字的译文伸出去会压到同一行紧挨着的另一段文字（「设备基坑：」后面的
            # 「2830X1700mm」），或伸出图框：这些译文按能用的空间缩小字宽/字高。
            # 实体按 0 记录对象认：双语新增的文字会让后面实体的序号整体后移。
            ordinals = {id(record): number for number, record in enumerate(r for r in records if r.code == 0)}
            # 缩字前的字高（按对象认）：最后同一列译文统一字高时，按原字高判断是不是一列。
            heights = text_heights(records, _plain_text)
            heights_before = {key: heights[number] for key, number in ordinals.items() if number in heights}
            # 表格、逐行说明里行距紧：新增的译文行先收进原文和下一行之间。
            # 用 +=：分栏说明那一步缩过的英文已经记在里面。
            stats.layout_fitted += fit_added_lines(
                records,
                {
                    ordinals[line]: (ordinals[source], below)
                    for line, source in added_lines.items()
                    if line in ordinals and source in ordinals
                },
                _plain_text,
                FitSettings(options.fit_default_scale, options.fit_min_scale),
                layout_unresolved,
                # 只缩译文还放不下：这一列原文也缩一点，标上原字高，再翻一次时恢复。
                shrink_source=bilingual and can_mark and options.shrink_source,
                mark_scaled=(lambda head, payload: marker_records(head, MARK_SCALED, payload)) if can_mark else None,
                scaled=source_scaled,
            )
            stats.source_scaled = len(source_scaled)
            self._write_tick(0.94)
            if source_scaled:
                self._emit("write", 0, 1, _source_scaled_message(source_scaled))
            # 一列上下排的说明（每条一段多行文字）：双语的译文接在原文后面，会压到下一条，
            # 整列重新往下排开（见 core.cad_list_layout）。
            if bilingual:
                stats.layout_fitted += fit_bilingual_lists(
                    records,
                    {ordinals[key]: text for key, text in cell_sources.items() if key in ordinals},
                    _plain_text,
                    below=below,
                    bilingual_scale=_BILINGUAL_SCALE,
                    settings=FitSettings(options.fit_default_scale, options.fit_min_scale),
                    unresolved=layout_unresolved,
                )
            self._write_tick(0.95)
            # 「对齐」「布满」的单行文字：CAD 把译文撑满原来两点之间，长了就压得极小极窄。
            # 压得比默认比例还狠的改普通左对齐，下一步照常按旁边的文字和线缩。
            if not bilingual and is_enabled(CAD_ALIGNED_TEXT_FIT):
                realigned = settle_aligned_texts(
                    records,
                    {ordinals[key]: text for key, text in fit_sources.items() if key in ordinals},
                    _plain_text,
                    FitSettings(options.fit_default_scale, options.fit_min_scale),
                )
                if realigned:
                    self._emit(
                        "write", 0, 1,
                        f"{len(realigned)} 处「对齐」「布满」的文字译文长短变化大，已改成普通对齐，字高不变",
                    )
            stats.layout_fitted += fit_translated_texts(
                records,
                {ordinals[key]: text for key, text in fit_sources.items() if key in ordinals},
                _plain_text,
                FitSettings(options.fit_default_scale, options.fit_min_scale),
                layout_unresolved,
                # 一行缩到最小仍放不下的，在格子里折成两行：第二行是新文字，要新句柄。
                new_handle=handles.next,
                wrapped=layout_wrapped,
            )
            stats.layout_wrapped = len(layout_wrapped)
            self._write_tick(0.96)
            # 折成两行会多出文字实体，后面的序号要重新数。
            ordinals = {id(record): number for number, record in enumerate(r for r in records if r.code == 0)}
            handles.finish()
            # 表格格子不会跟着译文变高：双语多出的一行、折成几行的英文按格子高度整段缩小。
            stats.layout_fitted += fit_table_cells(
                records,
                {ordinals[key]: text for key, text in cell_sources.items() if key in ordinals},
                _plain_text,
                FitSettings(options.fit_default_scale, options.fit_min_scale),
                layout_unresolved,
            )
            self._write_tick(0.97)
            # 用线画的明细表里每格一段多行文字：英文按原宽度自动换行会压到下一行格子，
            # 不换行的伸过格线。换行宽度改成格子给的宽度，仍放不下再缩字高。
            stats.layout_fitted += fit_cell_mtext(
                records,
                {ordinals[key]: text for key, text in cell_sources.items() if key in ordinals},
                _plain_text,
                FitSettings(options.fit_default_scale, options.fit_min_scale),
                layout_unresolved,
            )
            self._write_tick(0.98)
            # 格子外的多行文字（说明、图名、引出注释）：没设宽度的一行伸过旁边的文字和线，
            # 设了宽度的多折几行压到下面，按四周能用的空间缩（双语的说明另有排法）。
            if not bilingual and is_enabled(CAD_LOOSE_MTEXT_FIT):
                stats.layout_fitted += fit_loose_mtext(
                    records,
                    {ordinals[key]: text for key, text in cell_sources.items() if key in ordinals},
                    _plain_text,
                    FitSettings(options.fit_default_scale, options.fit_min_scale),
                    layout_unresolved,
                )
            self._write_tick(0.99)
            # 同一列说明有的缩了、有的没缩：整列按最小的那条统一，字高一致。
            unified = unify_column_heights(
                records,
                {
                    ordinals[key]: (text, heights_before[key])
                    for key, text in fit_sources.items() if key in ordinals and key in heights_before
                },
                _plain_text,
            )
            stats.layout_unresolved = len(layout_unresolved)
            if stats.layout_fitted:
                self._emit(
                    "write", 0, 1,
                    f"{stats.layout_fitted} 处译文比原文长，为避免与相邻文字重叠或超出图框，已缩小字宽或字高",
                )
            if layout_wrapped:
                self._emit("write", 0, 1, f"{len(layout_wrapped)} 处译文缩到最小字号比例后一行仍放不下，已在原位置分成两行")
            if unified:
                self._emit("write", 0, 1, f"{unified} 处译文与同一列的其他译文统一为相同字高")
            if layout_unresolved:
                self._emit(
                    "write", 0, 1,
                    f"{len(layout_unresolved)} 处译文已缩到最小字号比例，仍与相邻文字重叠或超出图框，已列入报告，请复核",
                    level="WARN",
                )
        elif layout_unresolved:
            stats.layout_unresolved = len(layout_unresolved)
        sync_start_points(records, signatures_before, _plain_text)
        self._write_tick(1.0)
        return _WriteOutcome(
            written=written, unchanged=unchanged, layout_unresolved=layout_unresolved,
            source_scaled=source_scaled, bilingual_outside=bilingual_outside,
            bilingual_omitted=bilingual_omitted, v3_replaced_source_units=v3_replaced_source_units,
            changed_leaders=changed_leaders, legacy_repaired=legacy_repaired,
            companion_sources=v3_stats.companion_sources if v3_stats is not None else {},
        )


    # ── 翻译这一段（工作包 5.5） ──────────────────────────────────────────────────────
    #
    # 下面每个 ``_drawing_*`` 方法是一道工序。骨架（S 编号）由 core.translation_core.drawing_flow 调用，
    # 登记成规则的那几道由登记表（core.translation_core.registry，「每张图纸去重」那一段）按位置调用。

    def _drawing_profile(self, job: DrawingJob) -> None:
        """S6：「自动识别场景」时先让模型通读这张图的文字，写一段图纸说明。"""
        self._check_stop()
        self.document_profile = ""
        if self.profile_requester is not None and job.texts:
            self._emit("match", 0, 1, "正在通读图纸，概括图纸说明")
            neighbor_rows = (
                self._active_facts_session.profile_rows(
                    lambda: (
                        short_text_rows(job.records, _plain_text, is_context_sensitive),
                        short_text_grid(job.records, _plain_text, is_context_sensitive),
                    )
                )
                if self._active_facts_session is not None
                else _profile_rows(job.records)
            )
            self.document_profile = str(
                self.profile_requester(
                    [unit.plain_text for unit in job.units],
                    lambda level, message: self._emit("match", 0, 1, message, level=level),
                    neighbor_rows=neighbor_rows,
                )
                or ""
            ).strip()
            self._check_stop()
        # 表格里短文字的行、列邻居（core.grid_context）：随每批翻译请求附上。
        self._grid_context = self._short_text_grid(job.records, job.texts)
        # 按图层列出的短标签（core.cad_layer_context，内部开关 cad_layer_context）：一起附上。
        if is_enabled(CAD_LAYER_CONTEXT):
            layers = layer_context_block(job.records, job.candidates, job.texts, job.text_keys, _plain_text)
            self._grid_context = "\n\n".join(part for part in (self._grid_context, layers) if part)

    def _drawing_memory(self, job: DrawingJob) -> None:
        """S7：记忆库整段套用。套用的译文也要过这张图纸的数字检查，没过的不用。"""
        texts = job.texts
        memory_hits: dict[str, str] = {}
        self._term_session = None
        self._term_stage = "match"
        if self.term_memory is not None and texts:
            self._term_session = self.term_memory.open(
                texts,
                profile=self.document_profile,
                file_path=job.source,
                location=job.source.name,
                log=self._term_log,
                should_stop=self.stop_requested,
            )
            memory_hits = {key: value for key, value in self._term_session.hits.items() if value}
        elif self.memory_lookup and texts:
            memory_hits = {key: value for key, value in self.memory_lookup(texts).items() if value}
        job.memory_hits = memory_hits
        job.translations = dict(memory_hits)
        for key, value in list(job.translations.items()):
            valid, reason = _valid_translation(key, value)
            if not valid:
                job.invalid_reasons[key] = reason
                job.translations.pop(key, None)
        job.stats.memory_hits = len(memory_hits)
        self._emit("match", len(memory_hits), max(1, len(texts)), f"{len(memory_hits)} 条文字在记忆库中已有译文")

    def _drawing_glossary(self, job: DrawingJob) -> None:
        """S8：术语表整段套用（只有 CAD 有术语表文件），同样要过数字检查。"""
        texts, translations, glossary = job.texts, job.translations, job.glossary
        remaining = [text for text in texts if text not in translations]
        glossary_hits: dict[str, str] = {}
        for text in remaining:
            if text not in glossary:
                continue
            valid, reason = _valid_translation(text, glossary[text])
            if valid:
                glossary_hits[text] = str(glossary[text]).strip()
            else:
                job.invalid_reasons[text] = reason
        translations.update(glossary_hits)
        job.glossary_hits = glossary_hits
        job.stats.glossary_hits = len(glossary_hits)
        job.timings["match"] = round(time.perf_counter() - job.started_at - job.timings["scan"], 4)
        self._emit(
            "match", len(job.memory_hits) + len(glossary_hits), max(1, len(texts)),
            f"{len(glossary_hits)} 条文字匹配到术语表",
        )
        job.remaining = [text for text in remaining if text not in translations]

    def _drawing_route(self, job: DrawingJob) -> None:
        """S5：程序拿不准语种的，交给会回报语种的翻译器；其余走普通翻译。"""
        job.checked = (
            [text for text in job.remaining if text in job.uncertain_texts] if self.language_translator else []
        )
        checked_set = set(job.checked)
        job.plain = [text for text in job.remaining if text not in checked_set]

    def _freeze_batch(
        self, texts: Sequence[str], job: DrawingJob,
    ) -> tuple[list[str], dict[str, FrozenCadText], str, dict[str, str] | None]:
        """译前冻结 CAD 控制码：去重脱壳文本，并在含冻结标记时生成保护提示与复查前后文映射。

        ``trust_translations=True``（译文对照表重新写回，直接按原文字典查表）不冻结。
        """
        if self.trust_translations:
            frozen_map = {text: FrozenCadText(text, text, ()) for text in texts}
            return list(texts), frozen_map, "", None
        frozen_map: dict[str, FrozenCadText] = {}
        masked_list: list[str] = []
        seen_masked: set[str] = set()
        has_any_tokens = False
        for text in texts:
            frozen = freeze_cad_controls(text)
            frozen_map[text] = frozen
            if frozen.has_tokens:
                has_any_tokens = True
            job.masked_to_originals.setdefault(frozen.masked, []).append(text)
            if frozen.masked not in seen_masked:
                seen_masked.add(frozen.masked)
                masked_list.append(frozen.masked)
        extra_context = CAD_PROTECT_HINT if has_any_tokens else ""
        review_contexts: dict[str, str] | None = None
        if has_any_tokens and self._review_contexts:
            review_contexts = dict(self._review_contexts)
            for text, frozen in frozen_map.items():
                if frozen.has_tokens and text in self._review_contexts:
                    review_contexts.setdefault(frozen.masked, self._review_contexts[text])
        return masked_list, frozen_map, extra_context, review_contexts

    def _drawing_send(self, job: DrawingJob) -> None:
        """S9：译前冻结 CAD 控制码后分批送模型（规则没过的已在翻译服务里交给模型复查）。"""
        masked_plain, frozen_map, extra_context, review_contexts = self._freeze_batch(job.plain, job)
        job.frozen_plain = frozen_map
        job.raw_results = self._call_with_some_translated(
            job.translations,
            masked_plain,
            job.glossary,
            already=len(job.translations),
            total=len(job.texts),
            extra_context=extra_context,
            review_contexts_override=review_contexts,
        )
        job.sent += len(job.plain)
        job.translate_seconds += self.last_translate_seconds

    def _drawing_receive(self, job: DrawingJob) -> None:
        """R5.9：逐条还原控制码并收下。复查没确认的、接口放弃的、控制码损坏的记原因；有乱码的不用；
        数字对不上的照写、标需复核。"""
        raw_results = job.raw_results
        if raw_results is None:
            return
        ai_results = dict(raw_results)
        # 规则没过的已在翻译服务里交给模型复查（core/translation_review）：判意思一致的
        # 不再用这里的规则否决，复查也没确认的带着原因交回。
        accepted = dict(getattr(raw_results, "review_accepted", {}) or {})
        rejected = dict(getattr(raw_results, "rejected", {}) or {})
        drafts = dict(getattr(raw_results, "drafts", {}) or {})
        number_rejects = dict(getattr(raw_results, "number_rejects", {}) or {})
        for text in job.plain:
            frozen: FrozenCadText = job.frozen_plain.get(text) or FrozenCadText(text, text, ())
            masked = frozen.masked
            raw_value = str(ai_results.get(masked, "") or "").strip()
            if not raw_value and masked in rejected:
                raw_value = _only_numbers_wrong(masked, number_rejects.get(masked))
                if not raw_value:
                    job.invalid_reasons[text] = rejected[masked] or "译文未通过自动检查"
                    continue
            elif masked not in ai_results:
                # 接口放弃的批次（重发后仍失败）：服务已把它们摘掉。记「未获得译文」，
                # 不是「译文为空」——模型没交回空译文，是请求没成功。
                job.invalid_reasons[text] = "未获得译文"
                continue
            if frozen.has_tokens:
                restored = restore_cad_controls(frozen, raw_value)
                if restored is None:
                    job.invalid_reasons[text] = REASON_CAD_CONTROL_BROKEN
                    continue
                value = restored
            else:
                value = raw_value
            # 复查看过的（采用的、写最后一版的）只查硬伤，不再拿规则否决
            valid, _reason = self._check_translation(
                text, value, check_rules=masked not in accepted and masked not in drafts
            )
            if _reason == REASON_NUMBER:
                self._write_number_mismatch(job, text, value)
            elif valid:
                job.translations[text] = value
                if masked in accepted:
                    job.review_accepted[text] = accepted[masked]
                elif masked in drafts:
                    job.review_drafts[text] = drafts[masked]
            else:
                job.invalid_reasons[text] = _reason

    @staticmethod
    def _write_number_mismatch(job: DrawingJob, text: str, value: str) -> None:
        """只有数字对不上的译文照样写进图纸，标需复核、列出两边的数（maple 2026-12-24）。"""
        detail = cad_number_detail(text, value)
        job.translations[text] = value
        job.number_review.add(text)
        job.quality_review[text] = ("number", f"{REASON_NUMBER}：{detail}" if detail else REASON_NUMBER)

    def _name_numbers(self, job: DrawingJob) -> None:
        """因别的原因标了需复核、数字也对不上的，原因后面补上两边的数。"""
        if self.trust_translations:
            return

        def named(text: str, reason: str) -> str:
            detail = cad_number_detail(text, job.translations.get(text, ""))
            return "；".join(part for part in (reason, f"{REASON_NUMBER}：{detail}" if detail else "") if part)

        for text in job.review_drafts:
            if text in job.translations:
                job.review_drafts[text] = named(text, job.review_drafts[text])
        for text in job.number_review:
            kind, reason = job.quality_review[text]
            if kind != "number":
                job.quality_review[text] = (kind, named(text, reason))
            if text in job.term_review:
                job.term_review[text] = named(text, job.term_review[text])

    def _drawing_confirm_language(self, job: DrawingJob) -> None:
        """R5.6：拿不准语种的请模型翻译并回报语种；回报的就是目标语言时保留原文，不算翻译、不标复核。"""
        checked = job.checked
        if not checked:
            return
        translations, stats = job.translations, job.stats
        self._check_stop()
        stats.language_checked = len(checked)
        masked_checked, frozen_map, extra_context, _ = self._freeze_batch(checked, job)
        checked_results = dict(
            self._call_with_some_translated(
                translations,
                masked_checked,
                job.glossary,
                already=len(translations),
                total=len(job.texts),
                translator=self.language_translator,
                extra_context=extra_context,
            )
        )
        job.sent += len(checked)
        job.translate_seconds += self.last_translate_seconds
        target_code = _base_lang(job.options.target_lang)
        for text in checked:
            frozen = frozen_map.get(text) or FrozenCadText(text, text, ())
            answer = checked_results.get(frozen.masked)
            raw_value, source_code = _language_result(answer)
            if raw_value is None:
                job.invalid_reasons[text] = "未获得译文"
                continue
            if source_code == target_code:
                # 模型确认原文已是目标语言：保留原文，不算翻译，也不用复核。
                job.kept_texts.add(text)
                continue
            # 「我的规则」的复查结果和普通翻译那一路一样处理（_drawing_receive）。
            rejected = getattr(answer, "rejected", None)
            number_rejected = _only_numbers_wrong(frozen.masked, getattr(answer, "number_reject", None))
            if number_rejected:
                raw_value = number_rejected
            elif rejected is not None:
                job.invalid_reasons[text] = rejected or "译文未通过自动检查"
                continue
            if frozen.has_tokens:
                restored = restore_cad_controls(frozen, raw_value)
                if restored is None:
                    job.invalid_reasons[text] = REASON_CAD_CONTROL_BROKEN
                    continue
                value = restored
            else:
                value = raw_value
            accepted = getattr(answer, "accepted", None)
            draft = getattr(answer, "draft", None)
            # 和 _drawing_receive 不同：这一路的复查只看「我的规则」，判意思一致的也照查数字。
            valid, _reason = self._check_translation(text, value)
            if draft is not None and _reason == REASON_NUMBER:
                valid, _reason = True, ""  # 写最后一版的本来就标需复核，数字在原因里补上（_name_numbers）
            if _reason == REASON_NUMBER:
                self._write_number_mismatch(job, text, value)
            elif valid:
                translations[text] = value
                if accepted is not None:
                    job.review_accepted[text] = accepted
                elif draft is not None:
                    job.review_drafts[text] = draft
            else:
                job.invalid_reasons[text] = _reason
        stats.kept_target_language = len(job.kept_texts)
        self._emit(
            "translate",
            len(translations),
            max(1, len(job.texts)),
            f"已请模型确认 {len(checked)} 条文字的语种，其中 {len(job.kept_texts)} 条已是目标语言，保留原文",
        )

    @staticmethod
    def _other_numbers_right(text: str, value: str) -> bool:
        """除了带「万」「亿」的（模型已核对），其余的数字和控制码都对得上。"""
        return not cad_rule_problem(without_amounts(text), value)

    def _drawing_retranslate(
        self, job: DrawingJob, texts: Sequence[str], *, extra_context: str, amounts_checked_later: bool = False,
    ) -> dict[str, str]:
        """再请模型翻一遍这几条（带一段额外说明），收下过了图纸检查的：``原文 → 新译文``。

        ``amounts_checked_later``：带「万」「亿」的数由调用方再请模型核对，这里只查其余的数字
        （「3.2 亿元 → 320 million」这里的数字检查不认）。"""
        if not texts or self.translator is None:
            return {}
        masked, frozen_map, protect, _ = self._freeze_batch(list(texts), job)
        context = "\n".join(part for part in (protect, extra_context) if part)
        answered = dict(self._call_with_some_translated(
            job.translations, masked, job.glossary, already=len(job.translations), total=len(job.texts),
            extra_context=context,
        ))
        job.sent += len(texts)
        job.translate_seconds += self.last_translate_seconds
        fixed: dict[str, str] = {}
        for text in texts:
            frozen = frozen_map.get(text) or FrozenCadText(text, text, ())
            raw_value = str(answered.get(frozen.masked, "") or "").strip()
            if not raw_value:
                continue
            value = restore_cad_controls(frozen, raw_value) if frozen.has_tokens else raw_value
            if value is None:
                continue
            valid, reason = self._check_translation(text, value)
            if not valid and amounts_checked_later and reason == REASON_NUMBER:
                valid = self._other_numbers_right(text, value)
            if valid:
                fixed[text] = value
        return fixed

    def _drawing_translated(self, job: DrawingJob) -> None:
        """S9 收尾：数一下拿到了几条、写一行运行日志，进度条补满这一段。"""
        texts, translations, kept_texts, stats = job.texts, job.translations, job.kept_texts, job.stats
        stats.ai_translated = sum(1 for text in job.remaining if text in translations)
        if job.sent:
            missing = job.sent - stats.ai_translated - len(kept_texts)
            seconds = f"{job.translate_seconds:.1f}"
            # 翻译这一步已经结束：进度条补满这一段（未获得译文的也已经有了结果），
            # 计数仍是真正拿到译文的条数。
            if missing:
                self._emit(
                    "translate", len(translations), max(1, len(texts)),
                    f"模型翻译结束：{stats.ai_translated} 条获得译文，{missing} 条未获得译文，用时 {seconds} 秒",
                    fraction=1.0,
                    level="WARN",
                )
            else:
                self._emit(
                    "translate", len(translations), max(1, len(texts)),
                    f"模型翻译完成：{stats.ai_translated} 条获得译文，用时 {seconds} 秒",
                    fraction=1.0,
                    level="OK",
                )
        else:
            self._emit("translate", len(translations), max(1, len(texts)), "无需调用模型，翻译完成", fraction=1.0)
        stats.untranslated = sum(1 for text in texts if text not in translations and text not in kept_texts)

    def _drawing_quality_scope(self, job: DrawingJob) -> None:
        """修复和定稿检查的范围在修复之前定下，几道工序用同一份。"""
        translations = job.translations
        job.model_texts = [
            text for text in job.remaining
            if text in translations and text not in job.review_drafts and text not in job.number_review
        ]
        job.checked_texts = [
            text for text in job.texts if text in translations and text not in job.glossary_hits
        ]

    def _drawing_done(self, job: DrawingJob) -> None:
        self._name_numbers(job)
        if job.number_review:
            self._emit(
                "translate", 1, 1,
                f"有 {len(job.number_review)} 处译文中的数字与原文不一致，已写入图纸并在译文对照表中标记需复核",
                fraction=1.0, level="WARN",
            )
        timings = job.timings
        timings["translate"] = round(time.perf_counter() - job.started_at - timings["scan"] - timings["match"], 4)

def _discard_evidence(evidence_dir: Path) -> None:
    """Drop the evidence DXF copies of a drawing that passed verification.

    ``source.dxf`` / ``translated.dxf`` exist for troubleshooting a drawing
    that failed (they stay when any step raises).  After a pass they only
    double the disk use of a large ASCII DXF; nothing reads them later — the
    manifest, report and summary are kept, and so is the optional work DXF
    (``keep_work_dxf``).  An evidence folder left empty is removed.
    """
    for name in ("source.dxf", "translated.dxf"):
        try:
            (evidence_dir / name).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(f"[CAD] 无法删除校验用的图纸副本 {name}：{exc!r}")
    try:
        evidence_dir.rmdir()
    except OSError:
        pass  # not empty (or already gone): leave it


_ON_WINDOWS = os.name == "nt"


def _hidden_window_options() -> dict[str, Any]:
    """Windows：让 ODA 不露窗口、不抢前台。

    ODA 在 Windows 上是图形程序，命令行转换时也会弹出「ODA File Converter」窗口并
    抢到前台（2026-12 在 GitHub Windows 运行器上实测）。STARTF_USESHOWWINDOW +
    SW_HIDE 让它的窗口一直隐藏，CREATE_NO_WINDOW 不给它配控制台；实测照样转换成功。
    其他系统不需要任何参数。
    """
    if not _ON_WINDOWS:
        return {}
    startupinfo = subprocess.STARTUPINFO()  # pyright: ignore[reportAttributeAccessIssue]
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # pyright: ignore[reportAttributeAccessIssue]
    startupinfo.wShowWindow = 0  # SW_HIDE
    return {"startupinfo": startupinfo, "creationflags": subprocess.CREATE_NO_WINDOW}  # pyright: ignore[reportAttributeAccessIssue]


# 转换工具运行时多久看一次「停止」：点了停止，最多等这么久就结束本次转换。
_CONVERT_POLL_SECONDS = 0.5


def _run_converter_process(
    command: list[str],
    *,
    timeout: float,
    should_stop: Callable[[], bool] | None,
    on_abort: Callable[[], None] | None = None,
    **popen_kwargs: Any,
) -> None:
    """跑一次转换命令，和 ``subprocess.run(check=True, timeout=...)`` 一样报错，另外每半秒看一次停止。

    以前一直等到转换结束或超时，大图纸转回 DWG 要几分钟，点了停止也只能干等。点了停止就结束
    这个进程（``on_abort`` 再把经 LaunchServices 起的 ODA 实例一起结束），抛 :class:`CadStopRequested`。
    """
    if should_stop is None:
        try:
            subprocess.run(
                command, check=True, timeout=timeout,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,  # noqa: UP022 — 旧测试按这两个参数名替换 subprocess.run
                text=True, **popen_kwargs,
            )
        except subprocess.TimeoutExpired:
            if on_abort is not None:
                on_abort()
            raise
        return
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **popen_kwargs,
    )
    deadline = time.monotonic() + timeout
    while True:
        try:
            stdout, stderr = process.communicate(timeout=_CONVERT_POLL_SECONDS)
            break
        except subprocess.TimeoutExpired:
            stopping = should_stop is not None and should_stop()
            if not stopping and time.monotonic() < deadline:
                continue
            process.kill()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                # 它起的子进程还拿着输出管道：不再等，管道交给垃圾回收。
                pass
            if on_abort is not None:
                on_abort()
            if stopping:
                raise CadStopRequested("已停止；已完成的部分已保留。") from None
            raise subprocess.TimeoutExpired(command, timeout) from None
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command, stdout, stderr)


class SubprocessCadConverter:
    """Small adapter for an installed ODA File Converter executable.

    The plugin is responsible for locating/validating the executable and can
    inject this adapter into the pipeline.  No converter is downloaded or
    bundled by this module.
    """

    def __init__(self, executable: str | Path, *, timeout: int = 600) -> None:
        self.executable = str(executable)
        self.timeout = timeout

    def _macos_app_bundle(self) -> Path | None:
        """Return the enclosing ``.app`` bundle for a macOS executable."""
        executable = Path(self.executable).expanduser()
        if platform.system().lower() != "darwin":
            return None
        try:
            resolved = executable.resolve()
        except OSError:
            resolved = executable
        return next((parent for parent in resolved.parents if parent.suffix.lower() == ".app"), None)

    @staticmethod
    def _produced_file(output_dir: Path, stem: str, output_type: str) -> Path | None:
        expected = output_dir / f"{stem}.{output_type.lower()}"
        if expected.is_file() and expected.stat().st_size > 0:
            return expected
        candidates = sorted(
            path for path in output_dir.iterdir()
            if path.is_file()
            and path.stat().st_size > 0
            and path.suffix.lower() == f".{output_type.lower()}"
            and path.stem.lower() == stem.lower()
        )
        return candidates[0] if candidates else None

    @staticmethod
    def _output_complete(path: Path, output_type: str) -> bool:
        """DXF 必须以 ``0 / EOF`` 记录收尾；其他格式只靠大小稳定判断。"""
        if output_type.upper() != "DXF":
            return True
        try:
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - 64))
                tail = stream.read()
        except OSError:
            return False
        return _DXF_EOF_RE.search(tail) is not None

    def _run_macos_app(
        self,
        app_bundle: Path,
        args: list[str],
        output_dir: Path,
        stem: str,
        output_type: str,
        timeout: int,
        should_stop: Callable[[], bool] | None = None,
    ) -> Path:
        """Launch ODA through LaunchServices and wait until it has exited.

        ODA's macOS build is a Cocoa application.  Invoking the binary inside
        ``Contents/MacOS`` directly can fail before conversion with a
        PasteBoard ``Connection Invalid`` error, even in an interactive user
        session.  LaunchServices supplies the application session correctly;
        ``-n`` forces a fresh instance so command-line arguments are honored;
        ``-g`` keeps it from taking the foreground (measured on a GitHub macOS
        runner, 2026-12: the frontmost app never changes; ODA's own window is
        still drawn for the length of the conversion, behind the frontmost
        app — ODA converts before running its event loop, so it ignores hide
        requests, and it ships no headless Qt platform plugin); ``-W``
        makes ``open`` return only when that instance quits, i.e. when the
        conversion is finished.
        """
        launcher = shutil.which("open") or "/usr/bin/open"
        command = [launcher, "-n", "-g", "-W", "-a", str(app_bundle), "--args", *args]

        def end_oda_instance() -> None:
            # 卡住或被停止的那个 ODA 实例不会随 open 一起退出；它的参数里带着本次独有的
            # 临时目录，按它结束，不碰用户自己开着的其他实例。
            subprocess.run(["pkill", "-f", args[0]], check=False, capture_output=True)

        try:
            _run_converter_process(command, timeout=timeout, should_stop=should_stop, on_abort=end_oda_instance)
        except subprocess.TimeoutExpired as exc:
            raise CadPipelineError(f"图纸转换超时（{timeout} 秒）。") from exc
        except subprocess.CalledProcessError as exc:
            if exc.returncode < 0:
                # open 被结束了（应用关闭时引擎会结束它起的程序），但 ODA 是经
                # LaunchServices 启动的，不是引擎的子进程，不会跟着停：按本次独有的
                # 临时目录把它也结束，免得它在后台一直转完。
                subprocess.run(["pkill", "-f", args[0]], check=False, capture_output=True)
            detail = (exc.stderr or exc.stdout or "").strip()[-2000:]
            logger.warning(f"[CAD] 图纸转换工具启动失败：{detail}")
            raise CadPipelineError("图纸转换工具未能启动，请在「插件」中重新连接后重试。") from exc

        # 进程已经退出，文件就是最终结果；再核对一次：没有文件是没转出来，DXF
        # 缺结尾的 EOF 记录是 ODA 中途崩了，都不能当成图纸本身损坏去解析。
        produced = self._produced_file(output_dir, stem, output_type)
        if produced is None:
            raise CadPipelineError("图纸转换工具未生成文件。")
        if not self._output_complete(produced, output_type):
            raise CadPipelineError("图纸转换工具中途退出，这张图纸没有转换完整。")
        return produced

    def _timeout_for(self, source: Path) -> int:
        """总超时只用来防卡死：在基础时长上按图纸大小每 MB 再加 30 秒。"""
        try:
            size_mb = source.stat().st_size // (1024 * 1024)
        except OSError:
            size_mb = 0
        return self.timeout + 30 * size_mb

    def _run(
        self,
        source: Path,
        destination: Path,
        output_type: str,
        version: str = DWG_DEFAULT_OUTPUT,
        should_stop: Callable[[], bool] | None = None,
    ) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="xl-cad-convert-") as temp:
            in_dir = Path(temp) / "in"
            out_dir = Path(temp) / "out"
            in_dir.mkdir()
            out_dir.mkdir()
            input_file = in_dir / source.name
            shutil.copy2(source, input_file)
            command = [self.executable, str(in_dir), str(out_dir), version, output_type, "0", "1"]
            env = os.environ.copy()
            # ODA's macOS distribution is a Cocoa GUI application.  Forcing
            # Qt's offscreen plugin makes it fail before it even reaches the
            # conversion step because that plugin is not shipped in the app
            # bundle.  Keep the headless override only for Linux builds where
            # it is needed to run without a display server.
            if platform.system().lower() == "linux":
                env.setdefault("QT_QPA_PLATFORM", "offscreen")
            timeout = self._timeout_for(source)
            app_bundle = self._macos_app_bundle()
            if app_bundle is not None:
                produced = self._run_macos_app(
                    app_bundle, command[1:], out_dir, source.stem, output_type, timeout, should_stop,
                )
            else:
                try:
                    _run_converter_process(
                        command, timeout=timeout, should_stop=should_stop, cwd=str(temp), env=env,
                        **_hidden_window_options(),
                    )
                except subprocess.TimeoutExpired as exc:
                    raise CadPipelineError(f"图纸转换超时（{timeout} 秒）。") from exc
                except subprocess.CalledProcessError as exc:
                    detail = (exc.stderr or exc.stdout or "").strip()[-2000:]
                    logger.warning(f"[CAD] 图纸转换失败：{detail}")
                    raise CadPipelineError("图纸转换工具未能转换此图纸，图纸可能已损坏或版本不受支持。") from exc
                produced = self._produced_file(out_dir, source.stem, output_type)
                if produced is None:
                    raise CadPipelineError("图纸转换工具未生成文件。")
            shutil.copy2(produced, destination)
        return destination

    def dwg_to_dxf(
        self,
        source: Path,
        destination: Path,
        version: str = DWG_DEFAULT_OUTPUT,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> Path:
        return self._run(source, destination, "DXF", version, should_stop)

    def dxf_to_dwg(
        self,
        source: Path,
        destination: Path,
        version: str = DWG_DEFAULT_OUTPUT,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> Path:
        return self._run(source, destination, "DWG", version, should_stop)
