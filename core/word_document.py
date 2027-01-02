"""Word document scanning, extraction, and bilingual DOCX writing."""

from __future__ import annotations

import re
import os
import shutil
import stat
import tempfile
import threading
import uuid
import zipfile
from contextlib import contextmanager
from copy import deepcopy

from lxml import etree
from dataclasses import dataclass, field, replace
from functools import wraps
from pathlib import Path
from typing import Any

from docx import Document
from docx.shared import RGBColor
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from loguru import logger

from config import REVIEW_MARK_COLOR_DEFAULTS
from core.safe_filename import clean_filename_fragment
from core.output_dir_names import LEGACY_OUTPUT_DIR_MARKER, is_under_generated_output_dir
from core.source_stats import DEFAULT_TIME_BUDGET_SECONDS, ScanBudget, xml_parts_size
from core.zh_hant import is_chinese_lang
from core.bilingual_writer import bilingual_output_name, build_output_dir
from core.language_registry import get_target_lang_display
from core.mixed_language import (
    MIXED_MARK_FOREIGN_NOISE,
    MIXED_MARK_UNRESOLVED,
)
from core.ooxml_package_check import PackagePartsChanged, changed_untouched_parts
from core.translation_filter import should_translate
from core.tm_terms import is_cjk_target
from core.word_code import code_only_texts
from core.translation_protocol import extract_replace_translation, is_replace_translation
from core.word_converter import SUPPORTED_WORD_SUFFIXES, is_legacy_word_doc  # noqa: F401  调用方仍从这里取
from core.table_grid import table_row_cells
from core.word_style_cache import install_word_style_cache
from core.docx_fast_text import install_docx_fast_text
from core.word_inline_marks import (
    MATH_TAGS,
    build_run_nodes,
    cell_marks,
    iter_new_runs,
    paragraph_marks,
    replace_paragraph_content,
    same_text,
    strip_marks,
)
from core.word_layout_fixes import apply_east_asian_language, loosen_row_height
from core.output_metadata import is_translation_output
from core.markup_wrappers import (
    drop_direction_marks,
    label_position,
    leading_direction_mark,
    save_document,
    unwrap_wrapper_tags,
)
from core.markup_links import is_from_field
from core import office_parse_cache, word_charts, word_embedded_text, word_revisions
from core.word_revisions import (
    EMPTY_REVISION_LAYOUT,
    REVISION_MODE_TRANSLATE,
    RevisionLayout,
    normalize_revision_mode,
    renumber_duplicate_revision_ids,
)

install_word_style_cache()  # 样式查询记下来重复用（细则 3.2）；内部开关见 core/word_style_cache.py
install_docx_fast_text()  # 读写段落文字的快写法，结果逐字相同（core/docx_fast_text.py）

GENERATED_OUTPUT_DIR_MARKER = LEGACY_OUTPUT_DIR_MARKER
EXISTING_HIGHLIGHT_POLICY_SKIP = "skip"
EXISTING_HIGHLIGHT_POLICY_OVERWRITE = "overwrite"
EXISTING_HIGHLIGHT_POLICY_RED_UNDERLINE = "red_underline"

_HEADING_STYLE_RE = re.compile(r"heading\s*(\d+)|标题\s*(\d+)", re.IGNORECASE)
# 目录样式的名字：「TOC 1」「toc1」「MyTOC1」「TOCHeading」「TOC标题1」「目录 2」。toc 夹在一个词里的
# （「Protocole」「STOCK」）不是目录。
_TOC_STYLE_RE = re.compile(
    r"(?<![A-ZÀ-Þ])TOC(?![A-ZÀ-Þ]{2})|(?<![A-Za-zÀ-ÿ])(?i:toc(?:heading|title|entry)?)(?![A-Za-zÀ-ÿ])|目录"
)
_CHINESE_CHAPTER_RE = re.compile(r"^(?:第[一二三四五六七八九十百千万]+[章节篇]|[一二三四五六七八九十]+[、.．])")
_CHINESE_SECTION_RE = re.compile(r"^（[一二三四五六七八九十]+）")
_NUMBERED_SECTION_RE = re.compile(r"^\d+(?:\.\d+)+\s+")
_CHINESE_NUMBER_CHARS = "零〇一二两三四五六七八九十百千万"
_CHINESE_NUMBERING_PREFIX_RE = re.compile(
    rf"^第[{_CHINESE_NUMBER_CHARS}0-9０-９]+[章节篇卷部]"
)
_CHINESE_LIST_PREFIX_RE = re.compile(
    rf"^(?:[{_CHINESE_NUMBER_CHARS}]+[、.．]|[（(][{_CHINESE_NUMBER_CHARS}]+[）)])"
)
_ARABIC_LIST_PREFIX_RE = re.compile(
    r"^(?:\d{1,3}[、．.)）]|[（(]\d{1,3}[）)])"
)
_ALPHA_LIST_PREFIX_RE = re.compile(r"^[A-Za-z][.)）]")
_BULLET_PREFIX_RE = re.compile(r"^[•·▪▫●○◆◇■□]\s+")
_ARABIC_DECIMAL_PREFIX_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,3})+)(.*)$")
_LEADING_INLINE_WHITESPACE_RE = re.compile(r"^[ \t\u3000]+")
# 无小数点的顶层数字标题，例如「1 概述」「1. 概述」「1、概述」。孤立的前导数字本身有
# 歧义——普通编号列表项（如「1. 检查产品合格证」）也是这个形状，所以额外要求分隔符后
# 的标题正文不含句末标点且长度受限，把典型的长句列表项挡在外面。这仍然是启发式规则，
# 挡不住「1 检查工作面清洁情况」这种又短又不带标点的列表项，代价见
# find_word_front_matter_boundary 的注释。
_BARE_NUMERIC_HEADING_RE = re.compile(r"^(\d{1,2})[ \u3000、.．](?!\d)([^。！？；;]{1,20})$")
# 句末标点：只靠文字形状认标题时，以它结尾的是正文里的一句话（「7 pattes à scellement.」），
# 不是标题。只看最后一个字，「3.2」这种号里的点不算。冒号不算句末：「1.2 技术要求：」
# 「5 Dispositions particulières :」这样的标题在法文、中文技术规范里很常见。
_SENTENCE_END_RE = re.compile(r"[.。；;]\s*$")
# 手打目录条目：标题文字 + 点划线（或中圆点）+ 页码，例如「第一章 工程概况 ...... 1」。
# 自动生成的目录段落靠 _is_toc_or_field_paragraph 就能认出来，但工程文档的目录很多是
# 手工敲的，没有任何样式或域标记——扫描正文标题时若不排除它，目录里抄的那行「第一章
# ……」会被当成正文标题本身，结果只保护了封面、整份目录反倒被当正文翻译，与这个选项的
# 初衷正好相反。省略号「…」「⋯」单个字符就已经代表三个点，出现一个即可；两点引导符
# 「‥」信息量弱一些，要求 2 个以上才采信。
_HAND_TYPED_TOC_LEADER_RE = re.compile(
    r"(?:(?:[.．]\s*){3,}|(?:[·]\s*){3,}|(?:[…⋯]\s*){1,}|(?:[‥]\s*){2,})\s*\d+\s*$"
)

# 整段内容都由 Word 自己生成的域：目录、索引、题录、页码。这类段落翻译了也会被域
# 刷新覆盖，整段跳过。SEQ（题注编号）、STYLEREF（章号）、REF 不在此列——含这些域的
# 表题注、图题注属于正文，早期版本「见到任何域就跳过」会让它们一个字不翻还不进报告。
# TIME / DATE 是打开文件就刷新成当天日期的域：译成固定文字的那一段永远停在翻译那天，
# 和原文段的日期对不上（法文合同封面的落款日期），整段同样跳过（maple 2026-12-01）。
# 索引项（XE）和页码引用（PAGEREF）夹在作者写的句子里，不算（maple 2027-01-01）；目录里的一行另认。
_GENERATED_BLOCK_FIELD_RE = re.compile(
    r"\b(?:TOC|TOA|INDEX|TC|BIBLIOGRAPHY|PAGE|NUMPAGES|SECTIONPAGES|TIME|DATE)\b"
)
_INDEX_ENTRY_RE = re.compile(r"\s*XE\b", re.IGNORECASE)
_PAGE_REFERENCE_RE = re.compile(r"\s*PAGEREF\b", re.IGNORECASE)
# 段落以页码引用结尾时，前面有这些字的是一句话（「见第 5」「voir page 5」），没有的是目录里的一行。
_PAGE_WORD_END_RE = re.compile(r"(?:第|页|頁|\b(?:pages?|pp?|pág(?:inas?)?|seiten?|стр)\.?)\s*$", re.IGNORECASE)
# 去掉域结果后，段落自带的文字要有这么多才算「有正文要翻译」——挡住「详见 {REF}」
# 这种去掉域就只剩两个字的引用句。
_FIELD_PARAGRAPH_MIN_CJK_CHARS = 4
_FIELD_PARAGRAPH_MIN_LATIN_LETTERS = 8

_HEADER_FOOTER_PART_RE = re.compile(r"word/(?:header|footer)\d*\.xml$")
# 一节最多挂三个页眉、三个页脚（首页/奇数页/偶数页），attr 名就是 python-docx 的入口。
_HEADER_FOOTER_SLOTS: tuple[tuple[str, str, str], ...] = (
    ("first_page_header", "header", "首页页眉"),
    ("header", "header", "页眉"),
    ("even_page_header", "header", "偶数页页眉"),
    ("first_page_footer", "footer", "首页页脚"),
    ("footer", "footer", "页脚"),
    ("even_page_footer", "footer", "偶数页页脚"),
)
_HEADER_FOOTER_INLINE_SEPARATOR = " / "

# CT_PPr 在 ECMA-376 里是一条 xsd:sequence：子元素必须按这个次序出现。合并样式链与
# 段落自身的 pPr 时是「一个个 append」，顺序天然按来源先后排，与 schema 次序无关；
# Word 读得进去，LibreOffice 转档和严格校验器不一定。生成完统一按这张表排一遍。
_PPR_CHILD_ORDER: tuple[str, ...] = (
    "w:pStyle",
    "w:keepNext",
    "w:keepLines",
    "w:pageBreakBefore",
    "w:framePr",
    "w:widowControl",
    "w:numPr",
    "w:suppressLineNumbers",
    "w:pBdr",
    "w:shd",
    "w:tabs",
    "w:suppressAutoHyphens",
    "w:kinsoku",
    "w:wordWrap",
    "w:overflowPunct",
    "w:topLinePunct",
    "w:autoSpaceDE",
    "w:autoSpaceDN",
    "w:bidi",
    "w:adjustRightInd",
    "w:snapToGrid",
    "w:spacing",
    "w:ind",
    "w:contextualSpacing",
    "w:mirrorIndents",
    "w:suppressOverlap",
    "w:jc",
    "w:textDirection",
    "w:textAlignment",
    "w:textboxTightWrap",
    "w:outlineLvl",
    "w:divId",
    "w:cnfStyle",
    "w:rPr",
    "w:sectPr",
    "w:pPrChange",
)

_WORD_HIGHLIGHT_RGB = {
    "black": (0x00, 0x00, 0x00),
    "blue": (0x00, 0x00, 0xFF),
    "cyan": (0x00, 0xFF, 0xFF),
    "green": (0x00, 0xFF, 0x00),
    "magenta": (0xFF, 0x00, 0xFF),
    "red": (0xFF, 0x00, 0x00),
    "yellow": (0xFF, 0xFF, 0x00),
    "white": (0xFF, 0xFF, 0xFF),
    "darkBlue": (0x00, 0x00, 0x80),
    "darkCyan": (0x00, 0x80, 0x80),
    "darkGreen": (0x00, 0x80, 0x00),
    "darkMagenta": (0x80, 0x00, 0x80),
    "darkRed": (0x80, 0x00, 0x00),
    "darkYellow": (0x80, 0x80, 0x00),
    "darkGray": (0x80, 0x80, 0x80),
    "lightGray": (0xC0, 0xC0, 0xC0),
}
_WORD_HIGHLIGHT_HEX_OVERRIDES = {
    "FFF2CC": "yellow",
    "FCE4D6": "yellow",
    "F4CCCC": "red",
    "DDEBFF": "cyan",
    "D9EAD3": "green",
}
_CHINESE_NUMBER_FORMATS = {
    "chineseCounting",
    "chineseCountingThousand",
    "chineseLegalSimplified",
    "chineseCountingThousand2",
}
_CHINESE_DIGITS = "零一二三四五六七八九"
_WORD_SYMBOL_FONTS = frozenset(
    {
        "wingdings",
        "wingdings 2",
        "wingdings 3",
        "symbol",
        "webdings",
        "marlett",
    }
)


@dataclass
class WordFileItem:
    path: Path
    name: str
    size_kb: float
    # Legacy .doc files cannot be inspected faithfully before conversion.
    # ``None`` is intentional: a zero here would misrepresent an unknown
    # document as an empty one.
    paragraph_count: int | None = None
    table_count: int | None = None
    translatable_count: int = 0
    # 扫描期数到的未接受修订（w:ins + w:del，有可见文字的）。开始翻译前用它弹窗问
    # 用户怎么处理（core/word_revisions.py）。.doc 读不出，保持 0。
    tracked_change_count: int = 0
    original_path: Path | None = None
    relative_path: str = ""
    format: str = "docx"
    needs_conversion: bool = False
    statistics_status: str = "known"
    risk: dict[str, object] = field(default_factory=dict)
    # 读取时没打开它数（见 core/source_stats.py）：计数还不知道，界面显示「统计中」。
    counts_pending: bool = False


@dataclass(frozen=True)
class WordScanSkippedItem:
    """A selectable-looking Word source which failed scan-time inspection."""

    path: Path
    relative_path: str
    reason: str
    format: str = ""


@dataclass
class WordScanResult:
    """Typed Word source scan used by the API/UI task-start contract."""

    root: Path
    items: list[WordFileItem] = field(default_factory=list)
    skipped: list[WordScanSkippedItem] = field(default_factory=list)

    @property
    def summary(self) -> dict[str, int]:
        known_items = [
            item
            for item in self.items
            if item.statistics_status == "known" and not item.counts_pending
        ]
        doc_count = sum(1 for item in self.items if item.format == "doc")
        return {
            "scanned_count": len(self.items),
            "selected_count": len(self.items),
            "paragraph_count": sum(int(item.paragraph_count or 0) for item in known_items),
            "table_count": sum(int(item.table_count or 0) for item in known_items),
            "doc_count": doc_count,
            "doc_unknown_count": sum(
                1 for item in self.items if item.statistics_status != "known"
            ),
            # 有未接受修订的文件数与处数合计：起跑前那一屏要能说「本批有 2 个文件含
            # 未接受的修订」，而不是让界面自己把逐文件数字再加一遍（容易和弹窗文案对不上）。
            "tracked_change_file_count": sum(
                1 for item in self.items if int(item.tracked_change_count or 0) > 0
            ),
            "tracked_change_count": sum(
                int(item.tracked_change_count or 0) for item in self.items
            ),
            "skipped_count": len(self.skipped),
            "counts_pending_count": sum(1 for item in self.items if item.counts_pending),
        }

    @property
    def risk(self) -> dict[str, object]:
        doc_count = self.summary["doc_count"]
        return {
            "has_doc": bool(doc_count),
            "doc_count": doc_count,
            "requires_explicit_compatibility_confirmation": bool(doc_count),
            "message": (
                "检测到 .doc 文件：优先使用本机 Microsoft Word 高保真转换；"
                "只有明确确认兼容转换后才会改用 LibreOffice 或 macOS textutil，"
                "后者可能改变版式、域、图文或宏。"
                if doc_count
                else ""
            ),
        }


@dataclass(frozen=True)
class WordSegment:
    source: str
    kind: str
    location: str
    section_path: str = ""
    # 段内有局部格式时带 <g1>…</g1> 标记的原文（core/word_inline_marks.py），否则为空
    marked_source: str = ""
    # 占位符编号 → 说明（公式的线性文字），补标记时给模型看：((编号, 说明), ...)
    slot_hints: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class ResolvedWordTranslation:
    text: str
    replace_only: bool = False


@dataclass(frozen=True)
class NumberingLevelDefinition:
    start: int = 1
    number_format: str = "decimal"
    level_text: str = "%1."
    legal_numbering: bool = False
    # 编号和正文之间的分隔（w:suff）：tab（默认）/ space / nothing。
    suffix: str = "tab"
    # 这一级自己的缩进（w:pPr/w:ind 的属性，原样），扁平化时写到段落上。
    indent: tuple[tuple[str, str], ...] = ()
    # 编号符号用的字体（w:rPr/w:rFonts 的 ascii/hAnsi），项目符号查表用。
    symbol_font: str = ""


@dataclass(frozen=True)
class _NumberingLabel:
    text: str
    level: NumberingLevelDefinition


@dataclass(frozen=True)
class WordNumberingNormalizationStats:
    labels_seen: int = 0
    labels_prepended: int = 0
    numbering_removed: int = 0
    # 保留为 Word 自动编号、没转成文字的段数（见 core/word_numbering.py）。
    numbering_kept: int = 0


@dataclass(frozen=True)
class WordNumberingNormalizationResult:
    path: Path
    stats: WordNumberingNormalizationStats


@dataclass(frozen=True)
class WordHiddenContentReport:
    """python-docx 看不见、因而会漏译的正文内容统计。

    V10.5 起，两类内容已经纳入翻译，不再算漏译：

    - 内容控件（``w:sdt``，自动目录除外）里的段落由 ``extract_word_content_control_segments``
      当普通正文段落抽出来、随正文一起写回；
    - 未接受的修订由用户在开始前选择 ``skip``（保持原文）或 ``translate``（连修订一起
      翻译），两种都不会静默漏掉。

    行内内容控件（日期、下拉框之类）打开时拆开随正文翻译（core/markup_wrappers.py）。剩下
    没翻的是还显示着提示文字的控件、整段绑定文档属性的控件和带注音的字，它们进 total / found，照旧告警。文本框
    和脚注/尾注自 V10.1 起单独翻译，只留计数。
    """

    content_control_count: int = 0
    tracked_insertion_count: int = 0
    # 没翻的内容控件：还显示着提示文字的，和整段绑定了文档属性的（封面页里的不算）。脚注尾注里的也算。
    inline_control_count: int = 0
    # 文本框（w:txbxContent）挂在 w:r/w:drawing 里，脚注/尾注在单独的 XML 部件里，
    # python-docx 的段落遍历走不到（审计 高-13）。现在由 core/word_embedded_text.py
    # 单独翻译，这两项只计数，不进 total。
    textbox_count: int = 0
    footnote_count: int = 0
    # 自动目录也住在内容控件里，但它不是漏译：目录是域，内容由 Word 按标题自动生成，
    # 译出来的字一按 F9 就被覆盖。所以它单独一格，不进 total、不进 found，只作提示。
    toc_control_count: int = 0
    # 注音（拼音指南，w:ruby）下面的基字：和注音绑在一起，还不能当普通文字翻译。
    ruby_count: int = 0
    # 页眉页脚里的同两类：只有打开「翻译页眉页脚」才算漏译（with_headers）。
    header_control_count: int = 0
    header_ruby_count: int = 0

    @property
    def total(self) -> int:
        # 只有没翻的控件和注音还在漏译；其余几项都已参与翻译或单独提示。
        return self.inline_control_count + self.ruby_count

    @property
    def found(self) -> bool:
        return self.total > 0

    def with_headers(self) -> WordHiddenContentReport:
        """把页眉页脚里没翻的也算进来。"""
        return replace(
            self,
            inline_control_count=self.inline_control_count + self.header_control_count,
            ruby_count=self.ruby_count + self.header_ruby_count,
        )

    @property
    def has_toc(self) -> bool:
        return self.toc_control_count > 0

    def describe(self) -> str:
        parts = []
        if self.inline_control_count:
            parts.append(f"内容控件 {self.inline_control_count} 处")
        if self.ruby_count:
            parts.append(f"带注音的文字 {self.ruby_count} 处")
        return "、".join(parts)

    def advice(self) -> str:
        """按实际检测到的类型给出对应的处理建议，而不是一句笼统的话。"""
        tips = []
        if self.inline_control_count:
            tips.append("将内容控件转换为普通文本")
        if self.ruby_count:
            tips.append("在 Word 的「拼音指南」里清除读音后重新翻译")
        return "；".join(tips)

    def as_dict(self) -> dict[str, int]:
        return {
            "content_control_count": self.content_control_count,
            "tracked_insertion_count": self.tracked_insertion_count,
            "inline_control_count": self.inline_control_count,
            "textbox_count": self.textbox_count,
            "footnote_count": self.footnote_count,
            "toc_control_count": self.toc_control_count,
            "ruby_count": self.ruby_count,
            "header_control_count": self.header_control_count,
            "header_ruby_count": self.header_ruby_count,
            "total": self.total,
        }


def is_supported_word_file(path: str | Path) -> bool:
    """Return whether a path points to a supported Word file."""
    path = Path(path)
    return (
        path.is_file()
        and path.suffix.lower() in SUPPORTED_WORD_SUFFIXES
        and not path.name.startswith("~")
    )


def scan_word_path(path: str | Path, *, budget: ScanBudget | None = None) -> list[WordFileItem]:
    """Compatibility entry point returning only selectable Word files."""
    return scan_word_sources(path, budget=budget).items


# 读取时单个文件最多数这么多：word/ 下 XML 解压后的大小。云端实测约 0.9 秒/MB（要按
# 翻译时的规则抽一遍正文），3 万段的文档有 7.7 MB，读取里数要 7 秒。
WORD_SCAN_MAX_XML_BYTES = int(1.5 * 1024 * 1024)


def word_scan_budget(*, list_only: bool = False) -> ScanBudget:
    """Word 页读取的规则；``list_only`` 时只用记住的结果（点开始时）。"""
    return ScanBudget(
        kind="word",
        max_cost=WORD_SCAN_MAX_XML_BYTES,
        cost=xml_parts_size(("word/",)),
        time_budget=0.0 if list_only else DEFAULT_TIME_BUDGET_SECONDS,
    )


def scan_word_sources(path: str | Path, *, budget: ScanBudget | None = None) -> WordScanResult:
    """Scan Word input while preserving skipped-file and unknown-stat evidence.

    ``budget`` (core/source_stats.py) decides which documents are counted now;
    the others come back with ``counts_pending`` for the per-file count.
    """
    source = Path(path).expanduser()
    root = source if source.is_dir() else source.parent
    result = WordScanResult(root=root)
    if not source.exists():
        reason = f"路径不存在：{source}"
        logger.warning(reason)
        result.skipped.append(WordScanSkippedItem(source, source.name, reason))
        return result

    if source.is_file():
        if is_translation_output(source):
            return result
        _scan_one_word_file(source, source.parent, result, budget)
    elif source.is_dir():
        for candidate in sorted(source.rglob("*")):
            if not candidate.is_file():
                continue
            # Office lock files and Translator's own output folders are not
            # user-visible failed inputs: they are deliberately excluded from
            # the selectable source boundary.
            # 点开头的也不算：macOS 在 U 盘、网络盘上给每个文件配的「._文件名」不是文档，
            # 以前会逐个报成「读取失败」。PDF 和扩展类型的扫描一直是这样跳过的。
            if candidate.name.startswith(("~", ".")):
                continue
            relative = _relative_word_path(candidate, source)
            if _is_generated_output(Path(relative)):
                continue
            if candidate.suffix.lower() not in SUPPORTED_WORD_SUFFIXES:
                continue
            if is_translation_output(candidate):
                continue
            _scan_one_word_file(candidate, source, result, budget)
    else:
        result.skipped.append(
            WordScanSkippedItem(
                source,
                source.name,
                f"路径既不是文件也不是目录：{source}",
            )
        )

    result.items.sort(key=lambda item: str(item.path))
    result.skipped.sort(key=lambda item: str(item.path))
    logger.info(
        f"Word 扫描完成：{source}，可选 {len(result.items)}，跳过 {len(result.skipped)}"
    )
    return result


def _build_word_parse_facts_from_doc(
    doc: Any,
    path: Path,
    *,
    protect_front_matter: bool,
    revision_mode: str,
) -> dict[str, Any]:
    """Extract all language-independent structural facts from one open Document."""
    from core import word_numbering

    norm_revision_mode = normalize_revision_mode(revision_mode)
    body_paragraphs = list(doc.paragraphs)
    tables = list(doc.tables)
    try:
        tracked_changes = count_document_revisions(doc)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"统计 Word 修订数失败：{exc!r}")
        tracked_changes = 0

    hidden = _detect_hidden_word_content(doc)
    front_matter = find_word_front_matter_boundary(doc) if protect_front_matter else None
    protected_paragraphs = front_matter.protected_paragraph_indices if front_matter else frozenset()
    protected_tables = front_matter.protected_table_indices if front_matter else frozenset()
    revisions = _revision_layout(doc, norm_revision_mode, front_matter)
    code_texts = code_only_texts(doc)

    numbering_labels = _collect_numbering_labels(doc, body_paragraphs)
    raw_body_table: list[dict[str, object]] = []
    body_seen: set[str] = set()
    section_stack: dict[int, str] = {}

    for index, paragraph in enumerate(body_paragraphs):
        if index in protected_paragraphs:
            continue
        source = _paragraph_source_text(paragraph)
        heading_level = _detect_heading_level(paragraph, numbering_labels)
        if heading_level is not None and source:
            _update_section_stack(section_stack, heading_level, _heading_text(paragraph, numbering_labels))
        if revisions.skips_paragraph(paragraph._p):
            continue
        if not source or _is_toc_or_field_paragraph(paragraph):
            continue
        if source in body_seen or source in code_texts:
            continue
        body_seen.add(source)
        marks = paragraph_marks(paragraph)
        raw_body_table.append(
            {
                "source": source,
                "kind": "paragraph",
                "location": f"body.paragraph[{index}]",
                "section_path": _format_section_path(section_stack),
                "marked_source": marks.marked_text if marks is not None and marks.is_marked else "",
                "slot_hints": [
                    [int(k), str(v)] for k, v in sorted(marks.slot_hints.items())
                ]
                if marks is not None and marks.is_marked
                else [],
            }
        )

    for table_index, table in enumerate(tables):
        if table_index in protected_tables:
            continue
        for cell_index, cell in enumerate(_iter_unique_table_cells(table)):
            if revisions.skips_cell(cell._tc):
                continue
            source = _cell_source_text(cell)
            if not source or source in body_seen or source in code_texts:
                continue
            body_seen.add(source)
            marks = cell_marks(_cell_text_paragraphs(cell))
            raw_body_table.append(
                {
                    "source": source,
                    "kind": "table_cell",
                    "location": f"table[{table_index}].cell[{cell_index}]",
                    "section_path": f"表格 {table_index + 1}",
                    "marked_source": marks.marked_text if marks is not None else "",
                    "slot_hints": [
                        [int(k), str(v)] for k, v in sorted(marks.slot_hints.items())
                    ]
                    if marks is not None
                    else [],
                }
            )

    raw_header_footer: list[dict[str, object]] = []
    hf_seen: set[str] = set()
    skip_revisions = norm_revision_mode == REVISION_MODE_TRANSLATE
    for kind, location, label, paragraph in _iter_header_footer_paragraphs(doc):
        if skip_revisions and word_revisions.paragraph_has_revisions(paragraph._p):
            continue  # 「修订一起翻译」：见 OutsideRevisions
        source = _paragraph_source_text(paragraph)
        if not source or _is_toc_or_field_paragraph(paragraph) or source in hf_seen:
            continue
        hf_seen.add(source)
        raw_header_footer.append(
            {
                "source": source,
                "kind": kind,
                "location": location,
                "section_path": label,
            }
        )

    raw_content_controls: list[dict[str, object]] = []
    try:
        entries, _control_paragraphs = word_revisions.control_entries(doc, front_matter=front_matter)
        cc_seen: set[str] = set()
        for paragraph, control_index, paragraph_index in entries:
            if revisions.skips_paragraph(paragraph._p):
                continue
            source = _paragraph_source_text(paragraph)
            if not source or _is_toc_or_field_paragraph(paragraph) or source in cc_seen:
                continue
            cc_seen.add(source)
            raw_content_controls.append(
                {
                    "source": source,
                    "kind": "content_control",
                    "location": f"content_control[{control_index}].paragraph[{paragraph_index}]",
                    "section_path": "内容控件",
                }
            )
    except Exception as exc:  # noqa: BLE001 - 内容控件异常不该拖垮正文翻译
        logger.warning(f"读取 Word 内容控件失败：{exc!r}")

    raw_revisions: list[dict[str, object]] = []
    if norm_revision_mode == REVISION_MODE_TRANSLATE:
        try:
            rev_seen: set[tuple[str, bool]] = set()
            outside = OutsideRevisions.load(doc, include_headers_footers=True).units
            for index, unit in enumerate([*revisions.units, *outside]):
                if unit.protected:
                    continue
                for source in word_revisions.unit_sources(unit):
                    if not source or (source, unit.header) in rev_seen:
                        continue
                    rev_seen.add((source, unit.header))
                    raw_revisions.append(
                        {
                            "source": source,
                            "kind": "tracked_change",
                            "location": unit.location or f"revision[{index}]",
                            "section_path": unit.label or "修订",
                            "is_hf": unit.header,
                        }
                    )
        except Exception as exc:  # noqa: BLE001 - 修订读取异常不该拖垮正文翻译
            logger.warning(f"读取 Word 修订失败：{exc!r}")

    raw_stories: list[dict[str, object]] = []
    try:
        stories = word_embedded_text.WordStories.load(doc, include_headers_footers=True)
        for story in stories.stories:
            is_hf = story.location.startswith(("header[", "footer["))
            for p_idx, paragraph in enumerate(story.paragraphs):
                if skip_revisions and word_revisions.paragraph_has_revisions(paragraph._p):
                    continue
                source = _paragraph_source_text(paragraph)
                if (
                    not source
                    or _is_toc_or_field_paragraph(paragraph)
                    or word_embedded_text.in_hint_control(paragraph)
                ):
                    continue
                raw_stories.append(
                    {
                        "source": source,
                        "kind": story.kind,
                        "location": f"{story.location}.paragraph[{p_idx}]",
                        "section_path": story.label,
                        "is_hf": is_hf,
                    }
                )
    except Exception as exc:  # noqa: BLE001 - 文本框和脚注异常不该拖垮正文翻译
        logger.warning(f"读取 Word 文本框和脚注/尾注失败：{exc!r}")

    raw_charts: list[dict[str, object]] = []
    new_charts = 0
    try:
        chart_segments, new_charts = word_charts.collect_chart_segments(path, coverage=None)
        for seg in chart_segments:
            if not seg.source:
                continue
            raw_charts.append(
                {
                    "source": seg.source,
                    "kind": seg.kind,
                    "location": seg.location,
                    "section_path": seg.section_path,
                }
            )
    except Exception as exc:  # noqa: BLE001 - 图表读不出来不该拖垮正文翻译
        logger.warning(f"读取 Word 图表和 SmartArt 失败：{exc!r}")

    numbering_templates: list[str] = []
    try:
        numbering_templates = list(word_numbering.collect_numbering_templates(doc))
    except Exception as exc:  # noqa: BLE001 - 读不出编号格式就照原样写
        logger.debug(f"Word 编号格式读取失败：{exc!r}")

    return {
        "schema": office_parse_cache.WORD_FACTS_SCHEMA,
        "scan_stats": {
            "paragraph_count": len(body_paragraphs),
            "table_count": len(tables),
            "tracked_change_count": int(tracked_changes),
        },
        "hidden_content": {
            "content_control_count": hidden.content_control_count,
            "tracked_insertion_count": hidden.tracked_insertion_count,
            "inline_control_count": hidden.inline_control_count,
            "textbox_count": hidden.textbox_count,
            "footnote_count": hidden.footnote_count,
            "toc_control_count": hidden.toc_control_count,
            "ruby_count": hidden.ruby_count,
            "header_control_count": hidden.header_control_count,
            "header_ruby_count": hidden.header_ruby_count,
        },
        "front_matter": {
            "body_start_index": front_matter.body_start_index if front_matter is not None else None,
            "heading_text": front_matter.heading_text if front_matter is not None else "",
            "protected_paragraph_indices": (
                sorted(front_matter.protected_paragraph_indices) if front_matter is not None else []
            ),
            "protected_table_indices": (
                sorted(front_matter.protected_table_indices) if front_matter is not None else []
            ),
        },
        "raw_body_table_segments": raw_body_table,
        "raw_header_footer_segments": raw_header_footer,
        "raw_content_control_segments": raw_content_controls,
        "raw_revision_segments": raw_revisions,
        "raw_story_segments": raw_stories,
        "raw_chart_segments": raw_charts,
        "new_charts": int(new_charts),
        "numbering_templates": numbering_templates,
    }


def build_word_parse_facts(
    path: str | Path,
    *,
    protect_front_matter: bool = False,
    revision_mode: str = "skip",
) -> dict[str, Any]:
    """Build uncached language-independent ``word.parse_facts`` in a single Document open."""
    file_path = Path(path)
    norm_mode = normalize_revision_mode(revision_mode)
    doc = unwrap_wrapper_tags(Document(str(file_path)))
    return _build_word_parse_facts_from_doc(
        doc,
        file_path,
        protect_front_matter=protect_front_matter,
        revision_mode=norm_mode,
    )


def get_word_parse_facts(
    path: str | Path,
    *,
    protect_front_matter: bool = False,
    revision_mode: str = "skip",
    allow_disk_cache: bool | None = None,
) -> dict[str, Any]:
    """Return cached or freshly extracted language-independent ``word.parse_facts``."""
    file_path = Path(path)
    norm_mode = normalize_revision_mode(revision_mode)
    return office_parse_cache.get_or_build_word_parse_facts(
        file_path,
        protect_front_matter=protect_front_matter,
        revision_mode=norm_mode,
        builder=lambda: build_word_parse_facts(
            file_path,
            protect_front_matter=protect_front_matter,
            revision_mode=norm_mode,
        ),
        allow_disk_cache=allow_disk_cache,
    )


def word_hidden_content_from_facts(facts: dict[str, Any]) -> WordHiddenContentReport:
    raw = facts.get("hidden_content")
    if not isinstance(raw, dict):
        return WordHiddenContentReport()
    return WordHiddenContentReport(
        content_control_count=int(raw.get("content_control_count", 0) or 0),
        tracked_insertion_count=int(raw.get("tracked_insertion_count", 0) or 0),
        inline_control_count=int(raw.get("inline_control_count", 0) or 0),
        textbox_count=int(raw.get("textbox_count", 0) or 0),
        footnote_count=int(raw.get("footnote_count", 0) or 0),
        toc_control_count=int(raw.get("toc_control_count", 0) or 0),
        ruby_count=int(raw.get("ruby_count", 0) or 0),
        header_control_count=int(raw.get("header_control_count", 0) or 0),
        header_ruby_count=int(raw.get("header_ruby_count", 0) or 0),
    )


def word_front_matter_from_facts(facts: dict[str, Any]) -> WordFrontMatterBoundary:
    raw = facts.get("front_matter")
    if not isinstance(raw, dict):
        return WordFrontMatterBoundary(body_start_index=None)
    start = raw.get("body_start_index")
    return WordFrontMatterBoundary(
        body_start_index=int(start) if start is not None else None,
        heading_text=str(raw.get("heading_text") or ""),
        protected_paragraph_indices=frozenset(
            int(i) for i in (raw.get("protected_paragraph_indices") or [])
        ),
        protected_table_indices=frozenset(
            int(i) for i in (raw.get("protected_table_indices") or [])
        ),
    )


def word_numbering_templates_from_facts(facts: dict[str, Any]) -> list[str]:
    raw = facts.get("numbering_templates")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if item]


def word_header_footer_segments_from_facts(
    facts: dict[str, Any],
    *,
    target_lang: str,
    source_lang: str = "zh",
) -> list[WordSegment]:
    raw_list = facts.get("raw_header_footer_segments")
    if not isinstance(raw_list, list):
        return []
    segments: list[WordSegment] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source") or "")
        if source in seen or not _is_translatable_source(
            source, target_lang=target_lang, source_lang=source_lang
        ):
            continue
        seen.add(source)
        segments.append(
            WordSegment(
                source=source,
                kind=str(item.get("kind") or "header"),
                location=str(item.get("location") or ""),
                section_path=str(item.get("section_path") or ""),
            )
        )
    return segments


def word_segments_from_facts(
    facts: dict[str, Any],
    *,
    target_lang: str,
    source_lang: str = "zh",
    include_headers_footers: bool = False,
    revision_mode: str = "skip",
    log_new_charts_name: str = "",
) -> list[WordSegment]:
    """Filter cached raw Word segments for a specific language pair and options."""
    seen: set[str] = set()
    segments: list[WordSegment] = []

    raw_body = facts.get("raw_body_table_segments")
    if isinstance(raw_body, list):
        for item in raw_body:
            if not isinstance(item, dict):
                continue
            source = str(item.get("source") or "")
            if source in seen or not _is_translatable_source(
                source, target_lang=target_lang, source_lang=source_lang
            ):
                continue
            seen.add(source)
            raw_hints = item.get("slot_hints")
            slot_hints: tuple[tuple[int, str], ...] = (
                tuple((int(pair[0]), str(pair[1])) for pair in raw_hints)
                if isinstance(raw_hints, list) and raw_hints
                else ()
            )
            segments.append(
                WordSegment(
                    source=source,
                    kind=str(item.get("kind") or "paragraph"),
                    location=str(item.get("location") or ""),
                    section_path=str(item.get("section_path") or ""),
                    marked_source=str(item.get("marked_source") or ""),
                    slot_hints=slot_hints,
                )
            )

    def _extend_simple(items: object, *, skip_hf: bool = False, use_should_translate: bool = False) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            if skip_hf and bool(item.get("is_hf")):
                continue
            source = str(item.get("source") or "")
            if source in seen:
                continue
            if use_should_translate:
                ok = bool(source and should_translate(source, target_lang=target_lang, source_lang=source_lang))
            else:
                ok = _is_translatable_source(source, target_lang=target_lang, source_lang=source_lang)
            if not ok:
                continue
            seen.add(source)
            segments.append(
                WordSegment(
                    source=source,
                    kind=str(item.get("kind") or ""),
                    location=str(item.get("location") or ""),
                    section_path=str(item.get("section_path") or ""),
                )
            )

    if include_headers_footers:
        _extend_simple(facts.get("raw_header_footer_segments"))
    _extend_simple(facts.get("raw_content_control_segments"))
    if normalize_revision_mode(revision_mode) == REVISION_MODE_TRANSLATE:
        _extend_simple(facts.get("raw_revision_segments"), skip_hf=not include_headers_footers)
    _extend_simple(facts.get("raw_story_segments"), skip_hf=not include_headers_footers)
    new_charts = int(facts.get("new_charts", 0) or 0)
    if new_charts and log_new_charts_name:
        logger.info(f"Word 图表：{log_new_charts_name} 有 {new_charts} 个新式图表不翻")
    _extend_simple(facts.get("raw_chart_segments"), use_should_translate=True)
    return segments


def extract_word_segments(
    path: str | Path,
    *,
    target_lang: str,
    source_lang: str = "zh",
    protect_front_matter: bool = False,
    include_headers_footers: bool = False,
    revision_mode: str = "skip",
    _doc: Any = None,
) -> list[WordSegment]:
    """Extract unique body-paragraph and table-cell texts that need translation.

    页眉页脚默认不在范围内（Word 里它们是独立的 part，正文遍历根本看不到），
    只有 include_headers_footers 打开时才追加进来。

    内容控件（``w:sdt``，自动目录除外）里的段落按普通正文段落一起抽出来；未接受的修订
    按 ``revision_mode`` 走：``skip``（默认）含修订的段落照旧只送修订以外的文字，
    ``translate`` 时这些段落改由修订那一趟接手，修改前、修改后各送一句整句
    （见 core/word_revisions.py）。
    """
    if _doc is None:
        norm_mode = normalize_revision_mode(revision_mode)
        return office_parse_cache.with_word_parse_facts(
            path,
            protect_front_matter=protect_front_matter,
            revision_mode=norm_mode,
            build_facts=lambda: build_word_parse_facts(
                path,
                protect_front_matter=protect_front_matter,
                revision_mode=norm_mode,
            ),
            from_facts=lambda facts: word_segments_from_facts(
                facts,
                target_lang=target_lang,
                source_lang=source_lang,
                include_headers_footers=include_headers_footers,
                revision_mode=revision_mode,
                log_new_charts_name=Path(path).name,
            ),
            uncached=lambda: _extract_word_segments_uncached(
                path,
                target_lang=target_lang,
                source_lang=source_lang,
                protect_front_matter=protect_front_matter,
                include_headers_footers=include_headers_footers,
                revision_mode=revision_mode,
                _doc=None,
            ),
        )
    return _extract_word_segments_uncached(
        path,
        target_lang=target_lang,
        source_lang=source_lang,
        protect_front_matter=protect_front_matter,
        include_headers_footers=include_headers_footers,
        revision_mode=revision_mode,
        _doc=_doc,
    )


def _extract_word_segments_uncached(
    path: str | Path,
    *,
    target_lang: str,
    source_lang: str = "zh",
    protect_front_matter: bool = False,
    include_headers_footers: bool = False,
    revision_mode: str = "skip",
    _doc: Any = None,
) -> list[WordSegment]:
    doc = _doc if _doc is not None else unwrap_wrapper_tags(Document(str(path)))
    front_matter = find_word_front_matter_boundary(doc) if protect_front_matter else None
    protected_paragraphs = front_matter.protected_paragraph_indices if front_matter else frozenset()
    protected_tables = front_matter.protected_table_indices if front_matter else frozenset()
    revisions = _revision_layout(doc, revision_mode, front_matter)
    code_texts = code_only_texts(doc)
    seen: set[str] = set()
    segments: list[WordSegment] = []
    section_stack: dict[int, str] = {}
    body_paragraphs = list(doc.paragraphs)
    numbering_labels = _collect_numbering_labels(doc, body_paragraphs)

    for index, paragraph in enumerate(body_paragraphs):
        if index in protected_paragraphs:
            continue
        source = _paragraph_source_text(paragraph)
        heading_level = _detect_heading_level(paragraph, numbering_labels)
        if heading_level is not None and source:
            _update_section_stack(section_stack, heading_level, _heading_text(paragraph, numbering_labels))
        if revisions.skips_paragraph(paragraph._p):
            continue

        if not _is_translatable_source(
            source,
            target_lang=target_lang,
            source_lang=source_lang,
        ):
            continue
        if _is_toc_or_field_paragraph(paragraph):
            continue
        if source in seen or source in code_texts:
            continue
        seen.add(source)
        marks = paragraph_marks(paragraph)
        segments.append(
            WordSegment(
                source=source,
                kind="paragraph",
                location=f"body.paragraph[{index}]",
                section_path=_format_section_path(section_stack),
                marked_source=marks.marked_text if marks is not None and marks.is_marked else "",
                slot_hints=tuple(sorted(marks.slot_hints.items())) if marks is not None and marks.is_marked else (),
            )
        )

    for table_index, table in enumerate(doc.tables):
        if table_index in protected_tables:
            continue
        for cell_index, cell in enumerate(_iter_unique_table_cells(table)):
            if revisions.skips_cell(cell._tc):
                continue
            source = _cell_source_text(cell)
            if not _is_translatable_source(
                source,
                target_lang=target_lang,
                source_lang=source_lang,
            ):
                continue
            if source in seen or source in code_texts:
                continue
            seen.add(source)
            marks = cell_marks(_cell_text_paragraphs(cell))
            segments.append(
                WordSegment(
                    source=source,
                    kind="table_cell",
                    location=f"table[{table_index}].cell[{cell_index}]",
                    section_path=f"表格 {table_index + 1}",
                    marked_source=marks.marked_text if marks is not None else "",
                    slot_hints=tuple(sorted(marks.slot_hints.items())) if marks is not None else (),
                )
            )

    skip_revisions = normalize_revision_mode(revision_mode) == REVISION_MODE_TRANSLATE
    if include_headers_footers:
        for segment in _collect_header_footer_segments(
            doc,
            target_lang=target_lang,
            source_lang=source_lang,
            skip_revisions=skip_revisions,
        ):
            if segment.source in seen:
                continue
            seen.add(segment.source)
            segments.append(segment)

    for segment in _collect_content_control_segments(
        doc,
        target_lang=target_lang,
        source_lang=source_lang,
        front_matter=front_matter,
        layout=revisions,
    ):
        if segment.source in seen:
            continue
        seen.add(segment.source)
        segments.append(segment)

    if normalize_revision_mode(revision_mode) == REVISION_MODE_TRANSLATE:
        for segment in _collect_revision_segments(
            doc,
            target_lang=target_lang,
            source_lang=source_lang,
            front_matter=front_matter,
            include_headers_footers=include_headers_footers,
        ):
            if segment.source in seen:
                continue
            seen.add(segment.source)
            segments.append(segment)

    for segment in _collect_story_segments(
        doc,
        target_lang=target_lang,
        source_lang=source_lang,
        include_headers_footers=include_headers_footers,
        skip_revisions=skip_revisions,
    ):
        if segment.source in seen:
            continue
        seen.add(segment.source)
        segments.append(segment)

    for segment in _collect_chart_segments(path, target_lang=target_lang, source_lang=source_lang):
        if segment.source in seen:
            continue
        seen.add(segment.source)
        segments.append(segment)

    return segments


def _collect_chart_segments(
    path: str | Path, *, target_lang: str, source_lang: str, untranslated_only: bool = False
) -> list[WordSegment]:
    """图表和 SmartArt 里的字（core/word_charts.py），同样过「值不值得翻」。"""
    from core.translation_coverage import resolve_coverage_source_lang

    coverage = (resolve_coverage_source_lang(source_lang), target_lang) if untranslated_only else None
    try:
        segments, new_charts = word_charts.collect_chart_segments(path, coverage=coverage)
    except Exception as exc:  # noqa: BLE001 - 图表读不出来不该拖垮正文翻译
        logger.warning(f"读取 Word 图表和 SmartArt 失败：{exc!r}")
        return []
    if new_charts:
        logger.info(f"Word 图表：{Path(path).name} 有 {new_charts} 个新式图表不翻")
    return [
        segment
        for segment in segments
        if should_translate(segment.source, target_lang=target_lang, source_lang=source_lang)
    ]


def _collect_content_control_segments(
    doc: Document,
    *,
    target_lang: str,
    source_lang: str,
    untranslated_only: bool = False,
    front_matter: "WordFrontMatterBoundary | None" = None,
    layout: RevisionLayout | None = None,
) -> list[WordSegment]:
    """内容控件里的段落：两类看不见的正文之一，和正文段落同一套抽取规则。"""
    from core.word_revisions import extract_content_control_segments

    try:
        return extract_content_control_segments(
            doc,
            target_lang=target_lang,
            source_lang=source_lang,
            untranslated_only=untranslated_only,
            front_matter=front_matter,
            layout=layout,
        )
    except Exception as exc:  # noqa: BLE001 - 内容控件异常不该拖垮正文翻译
        logger.warning(f"读取 Word 内容控件失败：{exc!r}")
        return []


@dataclass
class OutsideRevisions:
    """「修订一起翻译」时，正文以外含未接受修订的段落：页眉页脚、文本框、脚注和尾注。

    ``paragraph.text`` 读不到修订里的字，照常规那样送翻会缺字，插入的整段还会整段漏掉。和正文一样改由
    core/word_revisions.py 那一趟接手：修改前、修改后各当一句整句送翻，写回时标成删除 / 新增；常规的
    读取和写回跳过它们。写完必须调 ``finish()``，改动才进文件。
    """

    stories: word_embedded_text.WordStories
    units: list[word_revisions.RevisionUnit] = field(default_factory=list)
    _boxes: list[tuple] = field(default_factory=list)

    @classmethod
    def load(cls, doc, *, include_headers_footers: bool, measured: list | None = None) -> "OutsideRevisions":
        """``measured``：普通段落的译文已经写进去、还没缩字的文本框和写之前的版面。"""
        result = cls(word_embedded_text.WordStories.load(doc, include_headers_footers=include_headers_footers))
        result._boxes.extend(measured or ())

        def add(paragraph, location: str, label: str, header: bool) -> bool:
            element = paragraph._p
            if not word_revisions.paragraph_has_revisions(element) or _is_toc_or_field_paragraph(paragraph):
                return False
            if word_embedded_text.in_hint_control(paragraph):
                return False
            before, after = word_revisions.paragraph_versions(element)
            result.units.append(word_revisions.RevisionUnit(
                paragraph=element, has_revisions=True, before=before, after=after, plain="",
                revision_count=len(word_revisions.iter_tracked_revisions(element)),
                location=location, label=label, header=header, inline=header and ".textbox[" not in location,
            ))
            return True

        for _kind, location, label, paragraph in _iter_header_footer_paragraphs(doc) if include_headers_footers else ():
            add(paragraph, location, label, True)
        for story in result.stories.stories:
            header = story.location.startswith(("header[", "footer["))
            added = [
                add(paragraph, f"{story.location}.paragraph[{index}]", story.label, header)
                for index, paragraph in enumerate(story.paragraphs)
            ]
            if story.kind == word_embedded_text.KIND_TEXTBOX and any(added) and not any(
                story.container is box.container for box, _before in result._boxes
            ):
                result._boxes.append((story, word_embedded_text._box_layout(story)))
        return result

    @staticmethod
    def needs_own_line(paragraph: Paragraph, text: str) -> bool:
        return _header_translation_needs_own_line(paragraph, text)

    def finish(self, issue_callback=None) -> None:
        for story, before in self._boxes:
            if before is None:
                continue
            after = word_embedded_text._box_layout(story)
            if after == before:
                continue
            scale, fits = word_embedded_text._fitting_scale(before, after)
            word_embedded_text._fit_textbox(
                story, after, scale, fits, word_embedded_text.StoryWriteStats(), issue_callback
            )
        self.stories.flush([story.container for story, _before in self._boxes])


def count_document_revisions(doc) -> int:
    """会问用户怎么处理的修订处数：正文（含文本框）、脚注和尾注。页眉页脚有自己的开关，不数。"""
    body = doc.element.body
    return word_revisions.count_tracked_changes(body, excluded=word_revisions.toc_controls(body), parent=doc._body) + sum(
        len(word_revisions.iter_tracked_revisions(paragraph._p))
        for story in word_embedded_text.WordStories.load(doc).stories
        if story.kind != word_embedded_text.KIND_TEXTBOX
        for paragraph in story.paragraphs
    )


def _collect_revision_segments(
    doc: Document,
    *,
    target_lang: str,
    source_lang: str,
    untranslated_only: bool = False,
    front_matter: "WordFrontMatterBoundary | None" = None,
    include_headers_footers: bool = False,
) -> list[WordSegment]:
    """含修订的段落：只在用户选了「修订一起翻译」时才进待译清单（修改前、修改后各一句）。"""
    from core.word_revisions import extract_revision_segments

    try:
        return extract_revision_segments(
            doc,
            target_lang=target_lang,
            source_lang=source_lang,
            untranslated_only=untranslated_only,
            front_matter=front_matter,
            outside=OutsideRevisions.load(doc, include_headers_footers=include_headers_footers),
        )
    except Exception as exc:  # noqa: BLE001 - 修订读取异常不该拖垮正文翻译
        logger.warning(f"读取 Word 修订失败：{exc!r}")
        return []


def _revision_layout(
    doc: Document,
    revision_mode: str,
    front_matter: "WordFrontMatterBoundary | None",
) -> RevisionLayout:
    """「修订一起翻译」时由修订那一趟接手的段落；其余模式、或读不出来时为空。

    读不出来就当没有：常规写回照旧处理这些段落（只译修订以外的文字），不至于整段漏掉。
    """
    if normalize_revision_mode(revision_mode) != REVISION_MODE_TRANSLATE:
        return EMPTY_REVISION_LAYOUT
    from core.word_revisions import revision_layout

    try:
        return revision_layout(doc, front_matter=front_matter)
    except Exception as exc:  # noqa: BLE001 - 修订读取异常不该拖垮正文翻译
        logger.warning(f"读取 Word 修订失败：{exc!r}")
        return EMPTY_REVISION_LAYOUT


def extract_word_story_segments(
    path: str | Path,
    *,
    target_lang: str,
    source_lang: str = "zh",
    revision_mode: str = "skip",
    protect_front_matter: bool = False,
    include_headers_footers: bool = False,
    _doc: Any = None,
) -> list[WordSegment]:
    """补译模式：文本框、脚注/尾注和未接受修订里还没译过的段落。

    ``include_headers_footers``：页眉页脚里的文本框也算（跟「翻译页眉页脚」开关走）。

    覆盖率计划只按正文段落和表格的下标定位，这几处不在计划里，要单独取一次。
    未接受的修订只在 ``revision_mode="translate"`` 时有内容——``skip`` 时它们本来
    就该保持原文。
    """
    doc = _doc if _doc is not None else unwrap_wrapper_tags(Document(str(path)))
    segments: list[WordSegment] = []
    seen: set[str] = set()
    candidates = list(
        _collect_story_segments(
            doc,
            target_lang=target_lang,
            source_lang=source_lang,
            untranslated_only=True,
            include_headers_footers=include_headers_footers,
            skip_revisions=normalize_revision_mode(revision_mode) == REVISION_MODE_TRANSLATE,
        )
    )
    candidates.extend(
        _collect_chart_segments(path, target_lang=target_lang, source_lang=source_lang, untranslated_only=True)
    )
    if normalize_revision_mode(revision_mode) == REVISION_MODE_TRANSLATE:
        candidates.extend(
            _collect_revision_segments(
                doc,
                target_lang=target_lang,
                source_lang=source_lang,
                untranslated_only=True,
                include_headers_footers=include_headers_footers,
                front_matter=(
                    find_word_front_matter_boundary(doc) if protect_front_matter else None
                ),
            )
        )
    for segment in candidates:
        if segment.source not in seen:
            seen.add(segment.source)
            segments.append(segment)
    return segments


def _collect_story_segments(
    doc: Document,
    *,
    target_lang: str,
    source_lang: str,
    untranslated_only: bool = False,
    include_headers_footers: bool = False,
    skip_revisions: bool = False,
) -> list[WordSegment]:
    from core.word_embedded_text import extract_story_segments

    try:
        return extract_story_segments(
            doc,
            target_lang=target_lang,
            source_lang=source_lang,
            untranslated_only=untranslated_only,
            include_headers_footers=include_headers_footers,
            skip=word_revisions.paragraph_has_revisions if skip_revisions else None,
        )
    except Exception as exc:  # noqa: BLE001 - 文本框和脚注异常不该拖垮正文翻译
        logger.warning(f"读取 Word 文本框和脚注/尾注失败：{exc!r}")
        return []


def extract_word_header_footer_segments(
    path: str | Path,
    *,
    target_lang: str,
    source_lang: str = "zh",
    revision_mode: str = "skip",
    _doc: Any = None,
) -> list[WordSegment]:
    """Extract only the header/footer texts that need translation.

    补译模式走的是覆盖率计划（只看正文和表格），页眉页脚要单独取一次才能补上。
    """
    def _uncached() -> list[WordSegment]:
        doc = _doc if _doc is not None else unwrap_wrapper_tags(Document(str(path)))
        segments: list[WordSegment] = []
        seen: set[str] = set()
        for segment in _collect_header_footer_segments(
            doc,
            target_lang=target_lang,
            source_lang=source_lang,
            skip_revisions=normalize_revision_mode(revision_mode) == REVISION_MODE_TRANSLATE,
        ):
            if segment.source in seen:
                continue
            seen.add(segment.source)
            segments.append(segment)
        return segments

    if _doc is not None:
        return _uncached()
    return office_parse_cache.with_word_parse_facts(
        path,
        protect_front_matter=False,
        revision_mode=revision_mode,
        build_facts=lambda: build_word_parse_facts(
            path, protect_front_matter=False, revision_mode=revision_mode
        ),
        from_facts=lambda facts: word_header_footer_segments_from_facts(
            facts, target_lang=target_lang, source_lang=source_lang
        ),
        uncached=_uncached,
    )


def _collect_header_footer_segments(
    doc: Document,
    *,
    target_lang: str,
    source_lang: str,
    skip_revisions: bool = False,
) -> list[WordSegment]:
    segments: list[WordSegment] = []
    for kind, location, label, paragraph in _iter_header_footer_paragraphs(doc):
        if skip_revisions and word_revisions.paragraph_has_revisions(paragraph._p):
            continue
        source = _paragraph_source_text(paragraph)
        if not _is_translatable_source(
            source,
            target_lang=target_lang,
            source_lang=source_lang,
        ):
            continue
        # 只有页码域的页脚就是被这一步挡下来的：域刷新会覆盖译文。
        if _is_toc_or_field_paragraph(paragraph):
            continue
        segments.append(
            WordSegment(
                source=source,
                kind=kind,
                location=location,
                section_path=label,
            )
        )
    return segments


def _iter_header_footer_paragraphs(
    doc: Document,
) -> list[tuple[str, str, str, Paragraph]]:
    """List header/footer paragraphs once per underlying part.

    "链接到前一节"的页眉页脚指向同一个 part（partname 相同），不按 part 去重的话，
    同一行会被追加好几遍译文。

    没有定义的槽位一律跳过：python-docx 的 ``section.header`` 只是个代理，一旦读它的
    ``.part``/``.paragraphs`` 就会「顺手」给文档建一个空页眉 part 并挂上 reference。
    压根没有页眉页脚的文档翻译一次，产物里就凭空多出 6 个空 part、6 条 reference——
    文件里多出本来不存在的页眉，还会影响后续工具对该文档的判断。
    ``is_linked_to_previous`` 只读 sectPr 上的 reference，不会触发这个副作用；它为真
    时要么继承前一节（那个 part 在定义它的那一节已经收过了），要么根本没有内容。
    """
    seen_parts: set[str] = set()
    items: list[tuple[str, str, str, Paragraph]] = []
    for section in doc.sections:
        for attr, kind, label in _HEADER_FOOTER_SLOTS:
            try:
                container = getattr(section, attr)
                if container.is_linked_to_previous:
                    continue
                part_name = str(container.part.partname)
            except Exception as exc:  # noqa: BLE001 - 页眉页脚异常不该拖垮正文翻译
                logger.debug(f"读取页眉页脚部件失败，已忽略：{exc!r}")
                continue
            if part_name in seen_parts:
                continue
            seen_parts.add(part_name)
            paragraphs = list(container.paragraphs)
            for table in container.tables:
                for cell in _iter_unique_table_cells(table):
                    paragraphs.extend(cell.paragraphs)
            # 内容控件（整段放在控件里的文档标题、公司名之类）里的段落排在最后，前面的编号不变。
            known = {paragraph._p for paragraph in paragraphs}
            paragraphs.extend(
                paragraph
                for paragraph, _control, _index in word_revisions.content_control_paragraph_entries(
                    container._element, parent=container, include_bound=True
                )
                if paragraph._p not in known
            )
            stem = Path(part_name).stem or kind
            for index, paragraph in enumerate(paragraphs):
                items.append((kind, f"{kind}[{stem}].paragraph[{index}]", label, paragraph))
    return items


def _append_translation_inline(
    paragraph: Paragraph,
    text: str,
    *,
    target_lang: str,
) -> bool:
    """Append the translation to the end of the same paragraph.

    页眉页脚的高度由节边距固定，另起一行会把版心顶下去或让文字被裁掉，所以这里
    只在原文后面接一个 run，不新建段落。
    """
    translation = (text or "").strip()
    if not translation:
        return False
    raw = _paragraph_raw_text(paragraph)
    if not raw.strip():
        return False
    # 重跑（补译模式）时原文后面已经有译文了，不能再接一遍。
    if translation in raw:
        return False
    separator = (
        _HEADER_FOOTER_INLINE_SEPARATOR.lstrip()
        if raw[-1:].isspace()
        else _HEADER_FOOTER_INLINE_SEPARATOR
    )
    # 先加空 run 再取格式：_copy_run_shape 只看有文字的 run，空的不会污染"是否统一"的判定。
    run = paragraph.add_run("")
    _copy_run_shape(paragraph, run, target_lang=target_lang)
    run.text = f"{separator}{translation}"
    return True


def apply_header_footer_translations(
    doc: Document,
    translations: dict[str, str],
    *,
    target_lang: str,
    source_lang: str,
    output_translation_only: bool = False,
    skip_revisions: bool = False,
) -> int:
    """Write header/footer translations into an already-opened document.

    全译（write_bilingual_docx）和补译（write_untranslated_docx）共用这一趟。补译的
    覆盖率计划只按正文和表格的下标定位，页眉页脚不在计划里；两边各写一遍的话，「译文
    接在同一行后面」「页码域跳过」「重跑不重复追加」这些规则迟早会走岔——补译曾经因为
    压根没有这一趟，页眉页脚翻译完了却一个字也没写进文件。

    返回实际写入的段落数。
    """
    insertions = 0
    for _kind, _location, _label, paragraph in _iter_header_footer_paragraphs(doc):
        if skip_revisions and word_revisions.paragraph_has_revisions(paragraph._p):
            continue  # 「修订一起翻译」：由修订那一趟写
        source = _paragraph_source_text(paragraph)
        if not _is_translatable_source(
            source,
            target_lang=target_lang,
            source_lang=source_lang,
        ):
            continue
        if _is_toc_or_field_paragraph(paragraph):
            continue
        resolved = _resolve_translation(source, translations)
        if resolved is None:
            continue
        before = insertions
        if (resolved.replace_only or output_translation_only) and not _paragraph_has_field(paragraph):
            _replace_paragraph_text(paragraph, resolved.text, target_lang=target_lang)
            insertions += 1
        elif (resolved.replace_only or output_translation_only) and _replace_paragraph_text_around_fields(
            paragraph,
            resolved.text,
            target_lang=target_lang,
        ):
            # 含域的页眉：换掉作者写的那部分文字、域原样留在原位。追加会把整行原文
            # 留在译文前面，页眉高度是节边距定死的，多出一行不是跑版就是被裁掉。
            insertions += 1
        elif _header_translation_needs_own_line(paragraph, resolved.text):
            if _add_header_translation_line(paragraph, resolved.text, target_lang=target_lang):
                insertions += 1
        elif _append_translation_inline(
            paragraph,
            resolved.text,
            target_lang=target_lang,
        ):
            insertions += 1
        if insertions > before:
            unbind_content_controls(paragraph)
    return insertions


def unbind_content_controls(paragraph: Paragraph) -> None:
    """译文写进了绑定数据的控件：解除绑定，不然 Word 一打开就用绑定的原文盖掉译文。解除了几个
    记在文件上，由 report_unbound_controls 写进任务报告。"""
    for control in paragraph._p.iterancestors(qn("w:sdt")):
        properties = control.find(qn("w:sdtPr"))
        if properties is None:
            continue
        for binding in [node for node in properties if str(node.tag).endswith("}dataBinding")]:  # 还有 w15 的
            properties.remove(binding)
            package = paragraph.part.package
            setattr(package, "unbound_controls", getattr(package, "unbound_controls", 0) + 1)


def report_unbound_controls(doc, issue_callback) -> None:
    count = getattr(doc.part.package, "unbound_controls", 0)
    if count and issue_callback:
        issue_callback({"kind": "unbound_control", "count": count})


def _header_translation_needs_own_line(paragraph: Paragraph, text: str) -> bool:
    """接在同一行会压到这段里的浮动图片（原文本来排在两个 logo 中间）时，译文另起一行。

    maple 2026-12-01：法文合同第 2 页页眉，原文夹在左右两个 logo 之间，接上「 / 译文」后
    这一行变长压到两个 logo 上；宁可页眉多一行，也不压图。其他页眉照旧接在同一行。
    """
    from core.word_header_layout import addition_hits_paragraph_images

    raw = _paragraph_raw_text(paragraph)
    translation = (text or "").strip()
    if not raw.strip() or not translation:
        return False
    joined = f"{raw.rstrip()}{_HEADER_FOOTER_INLINE_SEPARATOR}{translation}"
    size_pt = _paragraph_effective_half_points(paragraph) / 2
    return addition_hits_paragraph_images(paragraph, raw.strip(), joined, size_pt)


def _add_header_translation_line(paragraph: Paragraph, text: str, *, target_lang: str) -> bool:
    translation = (text or "").strip()
    following = paragraph._p.getnext()
    if following is not None and following.tag == qn("w:p"):
        # 重跑（补译模式）时下一段已经是这条译文了，不再加一遍。
        if "".join(t.text or "" for t in following.iter(qn("w:t"))).strip() == translation:
            return False
    _insert_translation_paragraph_after(paragraph, translation, target_lang=target_lang)
    return True


def count_text_bearing_header_footer_parts(source: str | Path) -> int:
    """Count header/footer parts that carry real words (page numbers don't count).

    报告里要如实写明页眉页脚这次翻没翻，但只在文档确实有页眉页脚文字时才提，
    避免每份报告都挂一句无关提示。直接读 zip 里的 XML，不用 python-docx 再解析
    一遍整份文档。
    """
    try:
        with zipfile.ZipFile(str(source)) as archive:
            part_names = [
                name
                for name in archive.namelist()
                if _HEADER_FOOTER_PART_RE.match(name)
            ]
            count = 0
            for name in part_names:
                xml = archive.read(name).decode("utf-8", errors="ignore")
                texts = re.findall(r"<w:t[^>]*>(.*?)</w:t>", xml, flags=re.DOTALL)
                if any(any(char.isalpha() for char in text) for text in texts):
                    count += 1
            return count
    except Exception:  # noqa: BLE001 - 报告里的说明性信息，读不到就不提。
        return 0


def detect_hidden_word_content(
    source: str | Path,
    *,
    _doc: Any = None,
) -> WordHiddenContentReport:
    """统计文档里 python-docx 扫不到、因而会被静默漏译的内容。

    只看 body：页眉页脚有自己的开关和报告说明，把它们算进"漏译"只会制造重复告警。
    """
    if _doc is not None:
        return _detect_hidden_word_content(_doc)

    def _uncached() -> WordHiddenContentReport:
        try:
            doc = unwrap_wrapper_tags(Document(str(Path(source))))
        except Exception as exc:  # detection must never break a translatable file
            logger.warning(f"检测 Word 隐藏内容失败 {Path(source).name}：{exc}")
            return WordHiddenContentReport()
        return _detect_hidden_word_content(doc)

    return office_parse_cache.with_cached_word_parse_facts(
        source,
        variants=((True, "skip"), (False, "skip")),
        from_facts=word_hidden_content_from_facts,
        uncached=_uncached,
    )


def _detect_hidden_word_content(doc: Document) -> WordHiddenContentReport:
    body = doc.element.body
    controls = [
        element
        for element in _iter_outermost_elements(body, "w:sdt")
        if _element_has_visible_text(element)
    ]
    toc_controls = [element for element in controls if _is_toc_content_control(element)]
    left = [_untranslated_content(body, bound=True), *map(_untranslated_content, _note_roots(doc))]
    header_left = [
        _untranslated_content(part.element)
        for part in doc.part.package.iter_parts()
        if _HEADER_FOOTER_PART_RE.search(str(part.partname)) and hasattr(part, "element")
    ]
    return WordHiddenContentReport(
        content_control_count=len(controls) - len(toc_controls),
        toc_control_count=len(toc_controls),
        # 修订自 V10.5 起由用户选择处理方式，不再是「读不到」，只留计数给过程记录。
        tracked_insertion_count=sum(
            1
            for element in _iter_outermost_elements(body, "w:ins")
            # w:ins 也用来标记"这一段的段落标记是新插入的"（w:pPr/w:rPr/w:ins），
            # 那种节点一个 w:t 都没有，不代表任何漏译的正文。
            if _element_has_visible_text(element)
            and not _has_ancestor_tag(element, "w:sdt", body)
        ),
        inline_control_count=sum(controls_left for controls_left, _ruby in left),
        textbox_count=sum(
            1
            for element in _iter_outermost_elements(body, "w:txbxContent")
            # 同一个文本框常写两遍：DrawingML 正本 + mc:Fallback 里的 VML 备份。
            # 只数正本，否则一个文本框报成两个。
            if _element_has_visible_text(element)
            and not _has_ancestor_clark(element, _MC_FALLBACK, body)
        ),
        footnote_count=_count_note_parts(doc),
        ruby_count=sum(ruby for _controls, ruby in left),
        header_control_count=sum(controls_left for controls_left, _ruby in header_left),
        header_ruby_count=sum(ruby for _controls, ruby in header_left),
    )


def _untranslated_content(root, *, bound: bool = False) -> tuple[int, int]:
    """root 里没翻的（内容控件, 带注音的文字）各几处。``bound``：整段绑定了文档属性的控件也算。"""
    ruby = [
        element
        for element in root.iter(qn("w:rubyBase"))
        if _element_has_visible_text(element) and not _has_ancestor_clark(element, _MC_FALLBACK, root)
    ]
    return word_revisions.untranslated_control_count(root, include_bound=bound), len(ruby)


_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
_NOTE_PARTS = {
    "/word/footnotes.xml": "w:footnote",
    "/word/endnotes.xml": "w:endnote",
}


def _has_ancestor_clark(element, clark_tag: str, root) -> bool:
    parent = element.getparent()
    while parent is not None and parent is not root:
        if parent.tag == clark_tag:
            return True
        parent = parent.getparent()
    return False


def _note_roots(doc) -> list:
    from lxml import etree

    roots = []
    for part in doc.part.package.iter_parts():
        if str(part.partname) in _NOTE_PARTS:
            try:
                roots.append(etree.fromstring(part.blob))
            except etree.XMLSyntaxError:
                continue
    return roots


def _count_note_parts(doc: Document) -> int:
    """数脚注/尾注里真有文字的条目。分隔线条目（separator）没有 w:t，自然不计。"""
    return sum(
        1
        for root in _note_roots(doc)
        for note in root.iter(*(qn(tag) for tag in _NOTE_PARTS.values()))
        if _element_has_visible_text(note)
    )


_TOC_FIELD_INSTRUCTION = re.compile(r"^\s*TOC\b", re.IGNORECASE)
# 目录控件里由人手写的字，只有那一行标题。放行要三个信号同时成立：
#   1. 里面出现「目录」这类词——只按长度放行时，一句「本工程按甲方通知暂停施工。」
#      正好塞得进额度，既不翻译也不报警；
#   2. 整体短——只按关键词放行，「详见目录第 3 条」这种夹带就能混过去；
#   3. 不带句末标点——标题不会以句号结尾，正文常会。
# 三个信号缺一不可，但也不能更严：真实文档里的标题写法五花八门（「图纸目录」
# 「目录（Contents）」「目录 / TABLE OF CONTENTS」），认死一个词会让一份正常文档
# 重新开始报「需复核」，正是这次要消掉的那句误报。
_TOC_TITLE_WORD = re.compile(
    r"目\s*[录錄次]|索\s*引|차\s*례|목\s*차|もくじ"
    r"|contents|table\s+des\s+mati[eè]res|sommaire|inhaltsverzeichnis"
    r"|[ií]ndice|m[uụ]c\s*l[uụ]c|inhoudsopgave|spis\s+tre[sś]ci"
    r"|i[çc]indekiler|содержание|оглавление|فهرس",
    re.IGNORECASE,
)
_TOC_TITLE_BUDGET = 48
_SENTENCE_END = re.compile(r"[。！？；!?;]")
_CJK_CHAR = re.compile(r"[぀-ヿ㐀-鿿豈-﫿]")
_LATIN_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
# 去掉「目录」这类词以后还剩下的实词：标题最多再带一两个限定词（「图纸」目录、
# 目录「页」、目录（「Drawing List」）），一整句话剩下的远不止这个数。
_TOC_TITLE_RESIDUE_CJK = 4
_TOC_TITLE_RESIDUE_WORDS = 3


def _is_toc_content_control(element) -> bool:
    """这个内容控件装的是不是**只是**一份自动目录。

    Word 生成目录时会把整页包进 ``w:sdt``，并在 ``w:docPartGallery`` 上标 "Table of
    Contents"。少数由旧版本或第三方工具写出的文档没有这个标记，但里面一定有一条
    ``TOC`` 域指令，所以两条线索认一条就算。

    判断必须严格限定在这一层：早先的版本用 ``element.iter()`` 扫整棵子树找线索，
    而外层只要套着一份目录就会被整体认成目录——外层真正藏起来的正文于是从「需复核」
    被静默降级成一句提示，用户再没有任何线索知道有内容被吞了。误报只是烦人，漏报是
    丢内容，所以这里的每一条线索都只认自己这一层，拿不准就退回按漏译报警。
    """
    if _has_text_bearing_nested_sdt(element):
        return False
    if not _declares_toc_field(element):
        return False
    authored = _authored_text_outside_fields(element)
    if authored is None:  # 域的括号没配平，读不准，按漏译报警
        return False
    return _looks_like_toc_title(authored)


def _looks_like_toc_title(authored: str) -> bool:
    """控件里由人写的那点字，是不是只是一行目录标题。

    空的也算：LibreOffice 转档会把「目录」这行挪到控件外面，控件里只剩域。

    光看「有没有目录这个词」不够——「目录以下内容为补充协议正文条款……」也有。所以
    把目录词抠掉，看剩下多少实词：标题顶多再带一两个限定词，一句话剩下的远不止。
    """
    if not authored:
        return True
    if len(authored) > _TOC_TITLE_BUDGET:
        return False
    if _SENTENCE_END.search(authored):
        return False
    if not _TOC_TITLE_WORD.search(authored):
        return False
    residue = _TOC_TITLE_WORD.sub(" ", authored)
    cjk = len(_CJK_CHAR.findall(residue))
    words = [word for word in _LATIN_WORD.findall(residue) if not _CJK_CHAR.search(word)]
    return cjk <= _TOC_TITLE_RESIDUE_CJK and len(words) <= _TOC_TITLE_RESIDUE_WORDS


def _has_text_bearing_nested_sdt(element) -> bool:
    """里面还套着别的、装了文字的内容控件——那这一层就不只是目录。"""
    return any(
        nested is not element and _element_has_visible_text(nested)
        for nested in element.iter(qn("w:sdt"))
    )


def _declares_toc_field(element) -> bool:
    """这一层自己声明了目录：要么带 gallery 标记，要么直接挂着一条 TOC 域指令。"""
    properties = element.find(qn("w:sdtPr"))
    if properties is not None and any(
        (gallery.get(qn("w:val")) or "").strip().lower() == "table of contents"
        for gallery in properties.iter(qn("w:docPartGallery"))
    ):
        return True
    if any(
        _TOC_FIELD_INSTRUCTION.match(instruction.text or "")
        and not _has_ancestor_tag(instruction, "w:sdt", element)
        for instruction in element.iter(qn("w:instrText"))
    ):
        return True
    # 域也可以写成一个自闭合的 w:fldSimple，指令挂在属性上。本文件里读段落文字的
    # _paragraph_literal_text 早就认这种写法，这里不认的话同一份目录两套口径。
    return any(
        _TOC_FIELD_INSTRUCTION.match(field.get(qn("w:instr")) or "")
        and not _has_ancestor_tag(field, "w:sdt", element)
        for field in element.iter(qn("w:fldSimple"))
    )


def _authored_text_outside_fields(element) -> str | None:
    """控件里由人手写的文字：域结果（目录条目）和嵌套控件里的内容都不算。

    ``w:fldChar`` 的 begin/end 圈出域的范围，中间那段是 Word 自己生成的；只有落在
    域外面的 ``w:t`` 才是作者敲进去的字。自闭合的 ``w:fldSimple`` 同理，它整棵子树
    都是域结果。

    括号没配平就返回 ``None``：多一个 begin，后面所有正文都会被当成域结果扣掉，一段
    真正的漏译于是无声消失。这种文档不算罕见——LibreOffice 转档出来的 ``.docx`` 就
    可能带着断掉的域。读不准的时候不猜，交回去按漏译报警。
    """
    depth = 0
    parts: list[str] = []
    # 存元素本身、不存 ``id()``：lxml 的元素代理用完就回收，只留 id 的话后面新建的
    # 代理会复用同一个内存地址，一段域外正文就被误当成域结果扣掉（实测必现）。
    field_simple_texts = {
        text_node
        for field in element.iter(qn("w:fldSimple"))
        for text_node in field.iter(qn("w:t"))
    }
    for node in element.iter():
        if _has_ancestor_tag(node, "w:sdt", element):
            continue
        if node in field_simple_texts:
            continue
        if node.tag == qn("w:fldChar"):
            kind = node.get(qn("w:fldCharType"))
            if kind == "begin":
                depth += 1
            elif kind == "end":
                if depth == 0:
                    return None
                depth -= 1
        elif node.tag == qn("w:t") and depth == 0:
            parts.append(node.text or "")
    if depth != 0:
        return None
    return "".join(parts).strip()


def _iter_outermost_elements(root, tag: str):
    """产出 root 下同名嵌套里最外层的那一个，避免嵌套结构被重复计数。"""
    qualified = qn(tag)
    for element in root.iter(qualified):
        if not _has_ancestor_tag(element, tag, root):
            yield element


def _has_ancestor_tag(element, tag: str, root) -> bool:
    qualified = qn(tag)
    parent = element.getparent()
    while parent is not None and parent is not root:
        if parent.tag == qualified:
            return True
        parent = parent.getparent()
    return False


def _element_has_visible_text(element) -> bool:
    return any((node.text or "").strip() for node in element.iter(qn("w:t")))


# 翻译会改的部件：正文、页眉页脚、脚注尾注、批注，以及样式（译文语言）、编号（展开
# 自动编号）、文档设置。其余部件（图片、主题、字体、嵌入对象……）必须原样照抄
_WORD_TEXT_PART_TYPES = (
    "document.main+xml",
    "document.macroEnabled.main+xml",
    "template.main+xml",
    "template.macroEnabledTemplate.main+xml",
    "header+xml",
    "footer+xml",
    "footnotes+xml",
    "endnotes+xml",
    "comments+xml",
    "styles+xml",
    "numbering+xml",
    "settings+xml",
)


def _check_untouched_parts(source_path, staged_path: Path) -> None:
    """保存后核对：没改的部件和原文件一致，不一致就报出部件名（输出不替换）。

    图表、SmartArt 和图表的内嵌数据表也会改（core/word_charts.py）。
    """
    from core import word_charts

    allowed = _WORD_TEXT_PART_TYPES + word_charts.CHART_PART_TYPES
    changed = changed_untouched_parts(
        source_path, staged_path, lambda _name, content_type: content_type.endswith(allowed)
    )
    if changed:
        raise PackagePartsChanged(changed)


def _atomic_docx_writer(write_fn):
    """Keep the previous output intact until a complete DOCX can be opened.

    打开得了还不够：没改的部件（图片、主题、嵌入对象……）也必须和原文件一致，见
    core/ooxml_package_check.py。

    The staging directory lives beside the destination so ``os.replace`` is
    atomic on the same filesystem.  TemporaryDirectory removes the working
    copy on every failure, including a failed final replacement.
    """
    @wraps(write_fn)
    def wrapped(**kwargs):
        output_dir = Path(kwargs["output_dir"])
        output_dir.mkdir(parents=True, exist_ok=True)
        log_callback = kwargs.get("log_callback")
        staged_logs: list[str] = []
        with tempfile.TemporaryDirectory(prefix=".word-staging-", dir=output_dir) as stage_dir:
            staged_kwargs = {**kwargs, "output_dir": stage_dir}
            if log_callback is not None:
                staged_kwargs["log_callback"] = staged_logs.append
            staged_path = write_fn(**staged_kwargs)
            final_path = output_dir / staged_path.name
            Document(str(staged_path))
            _check_untouched_parts(kwargs["source_path"], staged_path)
            os.replace(staged_path, final_path)
        if log_callback is not None:
            for message in staged_logs:
                try:
                    log_callback(message)
                except Exception as exc:  # noqa: BLE001 - 日志故障不应伪装成写入失败
                    logger.warning(f"Word 文件已写入，但输出日志回调失败：{exc!r}")
        return final_path

    return wrapped


@_atomic_docx_writer
def write_bilingual_docx(
    *,
    source_path: str | Path,
    output_dir: str | Path,
    translations: dict[str, str],
    target_lang: str,
    source_lang: str = "zh",
    output_name: str | None = None,
    review_highlight_sources: set[str] | None = None,
    review_highlight_color: str = "FFF2CC",
    review_marks: dict[str, str] | None = None,
    review_mark_colors: dict[str, str] | None = None,
    existing_highlight_policy: str = EXISTING_HIGHLIGHT_POLICY_SKIP,
    log_callback=None,
    issue_callback=None,
    protect_front_matter: bool = False,
    translate_headers_footers: bool = False,
    output_translation_only: bool = False,
    marked_translations: dict[str, tuple[str, str]] | None = None,
    formula_flags: dict[str, list[tuple[int, int, int]]] | None = None,
    layout_only_cells: set[str] | None = None,
    revision_mode: str = "skip",
    revision_callback=None,
    failed_sources: set[str] | frozenset[str] = frozenset(),
    keep_numbering: bool = False,
    numbering_templates: dict[str, str] | None = None,
    numbering_callback=None,
) -> Path:
    """Write a bilingual Word document to the output directory.

    ``keep_numbering``：成品保留 Word 自动编号（core/word_numbering.py）。仅译文时只把
    编号格式里的字换成 ``numbering_templates``（原格式 → 译好的格式）；双语时原文段、
    译文段放进同一个列表的影子级别。``numbering_callback`` 写完后回调一次
    ``NumberingWriteStats``。不开时照旧把自动编号转成文字。

    ``layout_only_cells``：译文行数和单元格段数对不上、但复查判定意思一致的那些单元格原文。
    只输出译文时这几格整格写译文（见 ``_replace_cell_text_whole``），不再保留原文。

    ``formula_flags``：原文 → [(第几行, 开始, 结束)]，补标记时放不回原位、放到句末的公式
    所在那一句（去掉标记后的位置）。按标记写回的译文里这几句标黄并加批注「公式位置待核对」。

    ``marked_translations``：原文 → (发出的带标记原文, 带标记的译文)，见
    core/word_inline_marks.py。对得上的段落和单元格按标记拆成多个 run，保留段内格式。

    ``issue_callback``：替换式译文行数与单元格源文段数对不上、写入器退到"保留原文
    +追加译文"时，对每个这样的单元格回调一次，参数是
    ``{"location": "table[i].cell[j]", "source": 原文, "translation": 译文}``，
    供调用方写进质量报告。不传则只体现在日志汇总里。

    ``revision_mode``：未接受修订的处理方式（``skip`` 默认 / ``translate``，见
    core/word_revisions.py）。``skip`` 时修订里的文字一个字不动。

    ``revision_callback``：写完之后回调一次 ``RevisionWriteStats``，供调用方在逐文件
    记录里写「跳过了 N 处修订（保持原文）」。
    """
    source_path = Path(source_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    review_mark_map = _normalize_review_marks(
        review_marks=review_marks,
        review_highlight_sources=review_highlight_sources,
        review_highlight_color=review_highlight_color,
    )
    review_color_map = _normalize_review_mark_colors(review_mark_colors)
    highlight_policy = _normalize_existing_highlight_policy(existing_highlight_policy)

    lang_display = _sanitize_filename_fragment(
        get_target_lang_display(target_lang, include_optional=True)
    )
    source_output_name = _normalize_word_output_name(output_name or source_path.name)
    out_path = output_dir / bilingual_output_name(
        source_output_name, lang_display, translation_only=output_translation_only
    )
    shutil.copy2(source_path, out_path)
    _ensure_owner_writable(out_path)

    doc = unwrap_wrapper_tags(Document(str(out_path)))
    body_paragraphs = list(doc.paragraphs)
    front_matter = find_word_front_matter_boundary(doc) if protect_front_matter else None
    protected_paragraphs = front_matter.protected_paragraph_indices if front_matter else frozenset()
    # 表格没有"下标即位置"这种便利——_iter_unique_table_cells 会递归展开嵌套表格，
    # 所以按表格下标挑出受保护的表，再记下它产出的单元格。这里必须和下面遍历用的是
    # 同一批 _Cell 对象、并且由 table_cells 一直持有强引用：python-docx 每次访问都新建
    # 一个包装对象（doc.tables[0].cell(0, 0) is doc.tables[0].cell(0, 0) 为 False），
    # 先单独建一份 id 集合、再另建一份列表的话，集合里存的全是随即被回收的对象地址，
    # 命中与否只看内存分配器的运气——漏保护和误保护正文单元格都会发生。
    protected_tables = front_matter.protected_table_indices if front_matter else frozenset()
    table_cells: list = []
    protected_table_cell_ids: set[int] = set()
    # 段落身份同理：cell.paragraphs 每次访问都新建包装对象，必须把这一批留在列表里
    # 一直持有强引用，下面按 id() 判定"是否受保护"才有意义。
    cell_paragraphs: list[Paragraph] = []
    protected_paragraph_ids: set[int] = set()
    # 位置编号与 word_coverage._classify_table_cells 同一套（cell_index 跨表累加），
    # 行数不齐的留痕条目才能和体检报告里的定位对得上。
    cell_locations: dict[int, str] = {}
    cell_index = 0
    for table_index, table in enumerate(doc.tables):
        table_protected = table_index in protected_tables
        for cell in _iter_unique_table_cells(table):
            table_cells.append(cell)
            cell_locations[id(cell)] = f"table[{table_index}].cell[{cell_index}]"
            cell_index += 1
            own_paragraphs = list(cell.paragraphs)
            cell_paragraphs.extend(own_paragraphs)
            if table_protected:
                protected_table_cell_ids.add(id(cell))
                protected_paragraph_ids.update(id(item) for item in own_paragraphs)
    for protected_index in protected_paragraphs:
        if 0 <= protected_index < len(body_paragraphs):
            protected_paragraph_ids.add(id(body_paragraphs[protected_index]))
    all_paragraphs = _order_paragraphs_by_document_position(
        doc,
        [*body_paragraphs, *cell_paragraphs],
    )
    numbering_labels = _collect_numbering_labels(doc, all_paragraphs)
    # 编号标签仍然按整篇文档统计（受保护段落也要参与计数，否则正文的序号会从头开始），
    # 但真正落笔改写只允许发生在保护边界之外——"保护封面和目录"承诺的是不改写，
    # 把封面的自动编号扁平化成正文文字并删掉 numPr 同样是改写。
    _flatten_automatic_numbering(
        all_paragraphs,
        numbering_labels,
        protected_paragraph_ids=protected_paragraph_ids,
        only_ids=_numbering_flatten_ids(doc, all_paragraphs, protected_paragraph_ids) if keep_numbering else None,
    )
    original_paragraph_sources = {
        id(paragraph): _paragraph_source_text(paragraph)
        for paragraph in all_paragraphs
    }
    # 必须在插任何译文段之前取：取晚了，插进去的译文段也会被当成要处理的段落。
    revisions = _revision_layout(doc, revision_mode, front_matter)
    original_paragraph_prefixes = {
        id(paragraph): _paragraph_leading_inline_whitespace(paragraph)
        for paragraph in all_paragraphs
    }
    original_cell_sources = {
        id(cell): _cell_source_text(cell)
        for cell in table_cells
    }
    if keep_numbering:
        # 在记下原文之后再改：双语第 6 级及以下当场把号写进原文段，译文查找仍按不带号的原文。
        numbering_stats = _prepare_kept_numbering(
            doc,
            protected_elements={item._p for item in all_paragraphs if id(item) in protected_paragraph_ids},
            templates=numbering_templates,
            target_lang=target_lang,
            translation_only=output_translation_only,
        )
        if numbering_callback is not None:
            numbering_callback(numbering_stats)

    paragraph_insertions = 0
    table_insertions = 0
    cell_line_mismatch_count = 0
    marked_write_count = 0
    marked_unused: dict[str, int] = {}
    flagged_count = 0

    def flag_formulas(paragraph: Paragraph, marks, source: str, line: int = 0, location: str = "") -> None:
        nonlocal flagged_count
        spans = [(begin, end) for index, begin, end in (formula_flags or {}).get(source, ()) if index == line]
        if not spans:
            return
        count = _flag_formula_sentences(doc, paragraph, spans, _lead_length(marks))
        flagged_count += count
        if count and issue_callback:
            issue_callback({"kind": "formula_position", "location": location, "source": source})
    highlight_count = 0
    highlight_skip_count = 0

    for paragraph_index, paragraph in enumerate(body_paragraphs):
        if paragraph_index in protected_paragraphs:
            continue
        if revisions.skips_paragraph(paragraph._p):
            continue
        paragraph_key = id(paragraph)
        source = original_paragraph_sources.get(
            paragraph_key,
            _paragraph_source_text(paragraph),
        )
        if not _is_translatable_source(
            source,
            target_lang=target_lang,
            source_lang=source_lang,
        ):
            continue
        if _is_toc_or_field_paragraph(paragraph):
            continue

        review_mark = review_mark_map.get(source.strip())
        if review_mark:
            if _apply_paragraph_review_mark(
                paragraph,
                review_mark,
                highlight_policy,
                review_color_map,
            ):
                highlight_count += 1
            else:
                highlight_skip_count += 1

        resolved = _resolve_translation(source, translations)
        if resolved is None:
            continue
        leading_prefix = original_paragraph_prefixes.get(paragraph_key, "")
        translated_text = _apply_leading_prefix(resolved.text, leading_prefix)
        marks = paragraph_marks(paragraph) if marked_translations and source in marked_translations else None
        marked = _usable_marked_pieces(marks, (marked_translations or {}).get(source), resolved.text)
        # 段首的空白和占位内容（制表符、图片）由 pieces_for 按原样接回，不再另加 leading_prefix
        pieces = marks.pieces_for(marked) if marked else None
        if pieces:
            marked_write_count += 1
        elif marks is not None and marks.is_marked:
            # 排查用：带标记的译文有，却没用上（只记原因，不记原文）
            sent = (marked_translations or {}).get(source, ("", ""))[0]
            reason = "原文标记不一致" if marks.marked_text != sent else "译文和定稿不一致" if not marked else "拆分失败"
            marked_unused[reason] = marked_unused.get(reason, 0) + 1
        if (resolved.replace_only or output_translation_only) and not _paragraph_has_field(paragraph):
            if pieces:
                _write_marked_runs(paragraph, pieces, marks.groups, marks.base_rpr, target_lang=target_lang)
                flag_formulas(paragraph, marks, source, location=f"body.paragraph[{paragraph_index}]")
            else:
                _replace_paragraph_text(
                    paragraph,
                    translated_text,
                    target_lang=target_lang,
                )
            if review_mark:
                _apply_paragraph_review_mark(
                    paragraph,
                    review_mark,
                    highlight_policy,
                    review_color_map,
                )
        elif (resolved.replace_only or output_translation_only) and _replace_paragraph_text_around_fields(
            paragraph,
            translated_text,
            target_lang=target_lang,
        ):
            # 含域正文段（题注 SEQ、交叉引用编号最常见）：域周边的作者文字原地换成
            # 译文，域本体保留在原位——与页眉同款的 _replace_paragraph_text_around_fields。
            # 早先这类段落一律退到"下一行插入译文"，理由是原地改写会把非锚点 run
            # 一并清空、域跟着陪葬；那个理由现在不成立了，这个函数按域把段落切成
            # 若干段作者文字分别改写，从不触碰域三件套本身。插行的代价是原文整段还
            # 留在正文里、译文另起一段，读者看到的是"原文+译文"而不是 replace 模式
            # 承诺的"译文顶替原文"；能原地替换时不该为了一个已经解决的顾虑继续付
            # 这个代价。译文里配不出域结果、或域夹在超链接内部读不准边界这些情形，
            # 函数会返回 False，同样退回下面的插行兜底，不冒着搅坏域或打乱词序的
            # 风险硬替换。
            if review_mark:
                _apply_paragraph_review_mark(
                    paragraph,
                    review_mark,
                    highlight_policy,
                    review_color_map,
                )
        else:
            translation_paragraph = _insert_translation_paragraph_after(
                paragraph,
                translated_text,
                target_lang=target_lang,
            )
            if pieces:
                with _rewriting_translation_paragraph(
                    translation_paragraph, pieces, marks, written=translated_text, target_lang=target_lang
                ):
                    flag_formulas(translation_paragraph, marks, source, location=f"body.paragraph[{paragraph_index}]")
            else:
                _copy_math_to_translation([paragraph], translation_paragraph)
            if review_mark:
                _apply_paragraph_review_mark(
                    translation_paragraph,
                    review_mark,
                    highlight_policy,
                    review_color_map,
                )
        paragraph_insertions += 1

    for cell in table_cells:
        if id(cell) in protected_table_cell_ids:
            continue
        if revisions.skips_cell(cell._tc):
            continue
        source = original_cell_sources.get(id(cell), _cell_source_text(cell))
        if not _is_translatable_source(
            source,
            target_lang=target_lang,
            source_lang=source_lang,
        ):
            continue
        review_mark = review_mark_map.get(source.strip())
        resolved = _resolve_translation(source, translations)
        if resolved is None:
            if review_mark:
                if _apply_cell_review_mark(
                    cell,
                    review_mark,
                    highlight_policy,
                    review_color_map,
                ):
                    highlight_count += 1
                else:
                    highlight_skip_count += 1
            continue
        cell_mark = (
            cell_marks(_cell_text_paragraphs(cell)) if marked_translations and source in marked_translations else None
        )
        cell_marked = _usable_marked_pieces(cell_mark, (marked_translations or {}).get(source), resolved.text)
        if cell_marked and (resolved.replace_only or output_translation_only):
            _replace_cell_text_marked(cell, cell_marked, cell_mark, target_lang=target_lang)
            for line, (paragraph, paragraph_mark) in enumerate(zip(_cell_text_paragraphs(cell), cell_mark.paragraphs)):
                flag_formulas(paragraph, paragraph_mark, source, line, location=cell_locations.get(id(cell), ""))
            marked_write_count += 1
        elif cell_marked and len(cell_mark.paragraphs) == 1:
            translation_paragraph = _append_translation_to_cell(cell, resolved.text, target_lang=target_lang)
            only = cell_mark.paragraphs[0]
            with _rewriting_translation_paragraph(
                translation_paragraph, only.pieces_for(cell_marked), only, written=resolved.text, target_lang=target_lang
            ):
                flag_formulas(translation_paragraph, only, source, location=cell_locations.get(id(cell), ""))
            marked_write_count += 1
        elif (resolved.replace_only or output_translation_only) and source in (layout_only_cells or ()):
            if not _replace_cell_text(cell, resolved.text, target_lang=target_lang, keep_source=False):
                logger.info(f"Word 单元格行数不齐，复查意思一致，整格写入译文：{cell_locations.get(id(cell), '')}")
        elif resolved.replace_only or output_translation_only:
            if not _replace_cell_text(cell, resolved.text, target_lang=target_lang):
                cell_line_mismatch_count += 1
                if issue_callback:
                    issue_callback(
                        {
                            "location": cell_locations.get(id(cell), ""),
                            "source": source,
                            "translation": resolved.text,
                        }
                    )
        else:
            sources = _cell_text_paragraphs(cell)
            translation_paragraph = _append_translation_to_cell(
                cell,
                resolved.text,
                target_lang=target_lang,
            )
            _copy_math_to_translation(sources, translation_paragraph)
        loosen_row_height(cell)
        if review_mark:
            if _apply_cell_review_mark(
                cell,
                review_mark,
                highlight_policy,
                review_color_map,
            ):
                highlight_count += 1
            else:
                highlight_skip_count += 1
        table_insertions += 1

    header_footer_insertions = (
        apply_header_footer_translations(
            doc,
            translations,
            target_lang=target_lang,
            source_lang=source_lang,
            output_translation_only=output_translation_only,
            skip_revisions=normalize_revision_mode(revision_mode) == REVISION_MODE_TRANSLATE,
        )
        if translate_headers_footers
        else 0
    )
    story_stats = _apply_story_translations(
        doc,
        translations,
        target_lang=target_lang,
        source_lang=source_lang,
        output_translation_only=output_translation_only,
        include_headers_footers=translate_headers_footers,
        skip_revisions=normalize_revision_mode(revision_mode) == REVISION_MODE_TRANSLATE,
        review_mark_map=review_mark_map,
        highlight_policy=highlight_policy,
        review_color_map=review_color_map,
        issue_callback=issue_callback,
    )
    content_control_insertions = _apply_content_control_translations(
        doc,
        translations,
        target_lang=target_lang,
        source_lang=source_lang,
        output_translation_only=output_translation_only,
        front_matter=front_matter,
        layout=revisions,
    )
    revision_stats = _apply_revision_translations(
        doc,
        translations,
        target_lang=target_lang,
        source_lang=source_lang,
        mode=revision_mode,
        output_translation_only=output_translation_only,
        front_matter=front_matter,
        layout=revisions,
        failed_sources=failed_sources,
        include_headers_footers=translate_headers_footers,
        measured_boxes=story_stats.deferred,
        issue_callback=issue_callback,
    )
    if revision_callback is not None:
        revision_callback(revision_stats)
    report_unbound_controls(doc, issue_callback)
    highlight_count += story_stats.highlight_count
    highlight_skip_count += story_stats.highlight_skip_count

    apply_east_asian_language(doc, target_lang)
    _trim_trailing_empty_body_paragraphs(doc)
    renumber_duplicate_revision_ids(doc)
    save_document(doc, out_path)
    from core.word_charts import write_charts_after_save

    write_charts_after_save(
        out_path,
        translations,
        target_lang=target_lang,
        source_lang=source_lang,
        translation_only=output_translation_only,
        log_callback=log_callback,
    )
    if marked_write_count:
        logger.info(f"Word 写回：{out_path.name} 有 {marked_write_count} 处按标记保留了段内格式")
    if flagged_count:
        logger.warning(
            f"Word 写回：{out_path.name} 有 {flagged_count} 句的公式放不回原位，已放在句末，标黄并加批注「{FORMULA_FLAG_COMMENT}」"
        )
    if marked_unused:
        logger.info(
            f"Word 写回：{out_path.name} 有带标记的译文没用上："
            + "、".join(f"{reason} {count}" for reason, count in marked_unused.items())
        )
    if log_callback:
        highlight_summary = ""
        if review_mark_map:
            highlight_summary = f"，复核标记 {highlight_count}"
            if highlight_skip_count:
                highlight_summary += f"，跳过已有标记 {highlight_skip_count}"
        header_footer_summary = (
            f"，页眉页脚 {header_footer_insertions}" if translate_headers_footers else ""
        )
        mismatch_summary = (
            f"，其中 {cell_line_mismatch_count} 格译文行数与原文段数不齐（已保留原文并追加译文）"
            if cell_line_mismatch_count
            else ""
        )
        log_callback(
            f"[OK] 已输出：{out_path.name}（段落 {paragraph_insertions}，"
            f"表格单元格 {table_insertions}{mismatch_summary}"
            f"{header_footer_summary}{highlight_summary}）"
        )
        log_story_summary(log_callback, out_path.name, story_stats)
        if content_control_insertions:
            log_callback(f"  → {out_path.name}：已翻译内容控件 {content_control_insertions} 段")
        if revision_stats.tracked_change_count:
            # 修订的处理结果要能在事后查到：这份文件当时是跳过还是连修订一起翻的。
            log_callback(f"  → {out_path.name}：{revision_stats.describe()}")
    return out_path


def _apply_content_control_translations(
    doc: Document,
    translations: dict[str, str],
    *,
    target_lang: str,
    source_lang: str,
    output_translation_only: bool = False,
    untranslated_only: bool = False,
    front_matter: "WordFrontMatterBoundary | None" = None,
    layout: RevisionLayout | None = None,
) -> int:
    """内容控件里的段落这一趟。内容控件写坏了不该拖垮整份正文的输出。"""
    from core.word_revisions import apply_content_control_translations

    try:
        return apply_content_control_translations(
            doc,
            translations,
            target_lang=target_lang,
            source_lang=source_lang,
            output_translation_only=output_translation_only,
            untranslated_only=untranslated_only,
            front_matter=front_matter,
            layout=layout,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"写入 Word 内容控件失败：{exc!r}")
        return 0


def translated_revision_units(
    doc, layout: RevisionLayout, *, mode: str, include_headers_footers: bool, target_lang: str, source_lang: str
) -> frozenset[int] | None:
    """补译：写任何译文之前，哪几段修订上次已经译过（序号和 apply_revision_translations 处理的顺序一致）。"""
    if normalize_revision_mode(mode) != REVISION_MODE_TRANSLATE:
        return None
    try:
        outside = OutsideRevisions.load(doc, include_headers_footers=include_headers_footers)
        return word_revisions.already_translated_units(
            [*layout.units, *outside.units], target_lang=target_lang, source_lang=source_lang
        )
    except Exception as exc:  # noqa: BLE001 - 修订读取异常不该拖垮正文翻译
        logger.warning(f"读取 Word 修订失败：{exc!r}")
        return None


def _apply_revision_translations(
    doc: Document, translations: dict[str, str], *, include_headers_footers: bool = False, measured_boxes: list | None = None,
    **kwargs,
):
    """未接受修订这一趟：skip 只数不改，translate 写带修订标记的译文（见 core/word_revisions.py）。"""
    from core.word_revisions import RevisionWriteStats, apply_revision_translations

    try:
        return apply_revision_translations(
            doc,
            translations,
            outside=OutsideRevisions.load(
                doc, include_headers_footers=include_headers_footers, measured=measured_boxes
            ),
            tracked_change_count=count_document_revisions(doc),
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"写入 Word 修订失败：{exc!r}")
        return RevisionWriteStats(mode=str(kwargs.get("mode") or "skip"))


def _apply_story_translations(doc: Document, translations: dict[str, str], *, skip_revisions: bool = False, **kwargs):
    """文本框和脚注/尾注这一趟。全译和补译共用；出错只告警，不拖垮正文的输出。"""
    from core.word_embedded_text import StoryWriteStats, apply_story_translations

    try:
        return apply_story_translations(
            doc, translations, skip=word_revisions.paragraph_has_revisions if skip_revisions else None, **kwargs
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"写入 Word 文本框和脚注/尾注失败：{exc!r}")
        return StoryWriteStats()


def log_story_summary(log_callback, file_name: str, stats) -> None:
    """文本框和脚注/尾注的写入结果，单独几行日志。

    每种组合写成整句：界面按整句模板翻译日志，拼进「[OK] 已输出」那一行的片段对不上模板。
    文本框缩字号 / 加高两句和 Excel 共用词条。
    """
    if log_callback is None:
        return
    boxes, notes = stats.textbox_paragraphs, stats.note_paragraphs
    if boxes and notes:
        log_callback(f"  → {file_name}：已翻译文本框 {boxes} 段、脚注/尾注 {notes} 段")
    elif boxes:
        log_callback(f"  → {file_name}：已翻译文本框 {boxes} 段")
    elif notes:
        log_callback(f"  → {file_name}：已翻译脚注/尾注 {notes} 段")
    if stats.inline_textboxes:
        log_callback(
            f"  → {file_name}：{stats.inline_textboxes} 个文本框另起一段放不下，译文改接在原文同一行的括号里"
        )
    if stats.shrunk_textboxes:
        log_callback(f"  → {file_name}：{stats.shrunk_textboxes} 个文本框的译文放不下，已缩小字号")
    if stats.grown_textboxes:
        log_callback(f"  → {file_name}：{stats.grown_textboxes} 个文本框缩小字号后仍放不下，已往下加高")


def build_word_output_dir(
    source_dir: str | Path,
    custom_output_dir: str | Path | None = None,
) -> Path:
    """Expose the shared output-directory convention for Word callers."""
    return build_output_dir(source_dir, custom_output_dir)


def normalize_docx_automatic_numbering(
    source_path: str | Path,
    output_path: str | Path | None = None,
    *,
    protect_front_matter: bool = False,
    keep_numbering: bool = False,
) -> WordNumberingNormalizationResult:
    """Materialize automatic numbering once, then suppress residual list metadata.

    ``protect_front_matter``：与 ``write_bilingual_docx`` 的「保护封面和目录」同一口径。
    预处理产物就是后面抽取和写回用的源文件，受保护区域必须在预处理这一步就原样保留
    ——把封面/目录的自动编号扁平化成正文文字并删掉 ``numPr`` 同样是改写，哪怕那几段
    根本不送翻。

    ``keep_numbering``：成品保留自动编号（core/word_numbering.py），这里只把和受保护段落
    共用列表的那些照旧转成文字，其余原样留着。
    """
    source_path = Path(source_path)
    target_path = Path(output_path) if output_path is not None else _temp_docx_path(source_path)
    if source_path.resolve() != target_path.resolve():
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, target_path)

    doc = unwrap_wrapper_tags(Document(str(target_path)))
    body_paragraphs = list(doc.paragraphs)
    front_matter = find_word_front_matter_boundary(doc) if protect_front_matter else None
    protected_tables = front_matter.protected_table_indices if front_matter else frozenset()
    # 身份口径与 write_bilingual_docx 一致：受保护段落必须和下面 all_paragraphs 里
    # 是同一批包装对象（python-docx 每次访问都新建，id() 只认这一批），因此表与格子
    # 都留在这两个列表里持有强引用，再按 id() 记保护。
    table_cells: list = []
    cell_paragraphs: list[Paragraph] = []
    protected_paragraph_ids: set[int] = set()
    for table_index, table in enumerate(doc.tables):
        table_protected = table_index in protected_tables
        for cell in _iter_unique_table_cells(table):
            table_cells.append(cell)
            own_paragraphs = list(cell.paragraphs)
            cell_paragraphs.extend(own_paragraphs)
            if table_protected:
                protected_paragraph_ids.update(id(item) for item in own_paragraphs)
    if front_matter is not None:
        for protected_index in front_matter.protected_paragraph_indices:
            if 0 <= protected_index < len(body_paragraphs):
                protected_paragraph_ids.add(id(body_paragraphs[protected_index]))
    all_paragraphs = _order_paragraphs_by_document_position(
        doc,
        [*body_paragraphs, *cell_paragraphs],
    )
    # 编号标签仍按整篇文档统计，受保护段落也要参与计数，否则正文序号会从头开始。
    numbering_labels = _collect_numbering_labels(doc, all_paragraphs)
    only_ids = _numbering_flatten_ids(doc, all_paragraphs, protected_paragraph_ids) if keep_numbering else None
    stats = _flatten_automatic_numbering(
        all_paragraphs,
        numbering_labels,
        protected_paragraph_ids=protected_paragraph_ids,
        only_ids=only_ids,
    )
    if only_ids is not None:
        from core.word_numbering import kept_list_paragraph_count

        stats = replace(stats, numbering_kept=kept_list_paragraph_count(doc, all_paragraphs, only_ids))
    save_document(doc, target_path, working_copy=True)
    return WordNumberingNormalizationResult(path=target_path, stats=stats)


def docx_has_possible_automatic_numbering(source_path: str | Path) -> bool:
    """Return whether a text paragraph may carry an automatic numbering reference.

    This deliberately does not require our label formatter to understand the
    numbering definition. Native Word/LibreOffice can still materialize list
    forms that the conservative Python formatter cannot decode.
    """
    doc = unwrap_wrapper_tags(Document(str(source_path)))
    table_cells = [
        cell
        for table in doc.tables
        for cell in _iter_unique_table_cells(table)
    ]
    all_paragraphs = _order_paragraphs_by_document_position(
        doc,
        [
            *list(doc.paragraphs),
            *(paragraph for cell in table_cells for paragraph in cell.paragraphs),
        ],
    )
    return any(
        _paragraph_source_text(paragraph)
        and _paragraph_has_possible_automatic_numbering_reference(paragraph)
        for paragraph in all_paragraphs
    )


def _scan_one_word_file(
    path: Path, root: Path, result: WordScanResult, budget: ScanBudget | None = None
) -> None:
    if not is_supported_word_file(path):
        result.skipped.append(
            WordScanSkippedItem(
                path=path,
                relative_path=_relative_word_path(path, root),
                reason="不支持的 Word 文件或 Office 临时文件",
                format=path.suffix.lower().lstrip("."),
            )
        )
        return
    try:
        if budget is None or is_legacy_word_doc(path):
            # .doc 本来就不在读取里打开（转换后才数得出），照旧。
            result.items.append(_build_word_file_item(path, root=root))
            return
        remembered = budget.remembered(path)
        if remembered is not None:
            result.items.append(
                replace(remembered, path=path, relative_path=_relative_word_path(path, root))
            )
        elif budget.allows(path):
            result.items.append(budget.count(path, lambda: _build_word_file_item(path, root=root)))
        else:
            result.items.append(
                WordFileItem(
                    path=path,
                    name=path.stem,
                    size_kb=round(path.stat().st_size / 1024, 1),
                    relative_path=_relative_word_path(path, root),
                    format="docx",
                    counts_pending=True,
                )
            )
    except Exception as exc:  # scan errors must remain visible and non-fatal
        # 这句会原样出现在「查看扫描报告」里，和 Excel 扫描一样换成看得懂的一句话
        # （原来是 Package not found at '…' 这类英文库报错）。
        from core.user_facing_errors import humanize_error

        reason = "读取失败：" + humanize_error(
            exc, fallback="无法读取该文件，可能已损坏或格式与扩展名不符。"
        )
        logger.warning(f"扫描 Word 文件失败 {path.name}：{exc!r}")
        result.skipped.append(
            WordScanSkippedItem(
                path=path,
                relative_path=_relative_word_path(path, root),
                reason=reason,
                format=path.suffix.lower().lstrip("."),
            )
        )


def _relative_word_path(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


# 点「开始」时同一份文档会被连读三遍：界面扫描、前置校验、真正启动各扫一次。一份
# 3000 段的文档每遍 4~5 秒，按钮上「正在启动…」就要挂将近 10 秒。统计只取决于文件
# 内容，按（路径、大小、修改时间）记住最近几份的结果，文件一改就自动失效。
_WORD_COUNT_CACHE: dict[tuple[str, int, int], tuple[int, int, int, int]] = {}
_WORD_COUNT_CACHE_LIMIT = 64
_WORD_COUNT_CACHE_LOCK = threading.Lock()


def _word_file_counts_from_facts(facts: dict[str, Any]) -> tuple[int, int, int, int]:
    stats = facts.get("scan_stats")
    stats_dict = stats if isinstance(stats, dict) else {}
    segs = word_segments_from_facts(facts, target_lang="en", source_lang="zh")
    return (
        int(stats_dict.get("paragraph_count", 0) or 0),
        int(stats_dict.get("table_count", 0) or 0),
        len(segs),
        int(stats_dict.get("tracked_change_count", 0) or 0),
    )


def _word_file_counts_uncached(path: Path) -> tuple[int, int, int, int]:
    info = path.stat()
    key = (str(path.resolve()), info.st_size, info.st_mtime_ns)
    with _WORD_COUNT_CACHE_LOCK:
        cached = _WORD_COUNT_CACHE.get(key)
    if cached is not None:
        return cached
    doc = unwrap_wrapper_tags(Document(str(path)))
    segments = extract_word_segments(path, target_lang="en", source_lang="zh")
    tracked_changes = count_document_revisions(doc)
    counts = (len(doc.paragraphs), len(doc.tables), len(segments), tracked_changes)
    with _WORD_COUNT_CACHE_LOCK:
        _WORD_COUNT_CACHE[key] = counts
        while len(_WORD_COUNT_CACHE) > _WORD_COUNT_CACHE_LIMIT:
            _WORD_COUNT_CACHE.pop(next(iter(_WORD_COUNT_CACHE)))
    return counts


def _word_file_counts(path: Path) -> tuple[int, int, int, int]:
    """(正文段落数, 表格数, 待译条目数, 未接受的修订处数)。

    修订处数在扫描期就算出来：开始翻译前要按文件弹窗问用户怎么处理，等任务跑起来
    再数就晚了（那时用户已经点过「开始翻译」）。
    """
    return office_parse_cache.with_word_parse_facts(
        path,
        protect_front_matter=False,
        revision_mode="skip",
        build_facts=lambda: build_word_parse_facts(
            path, protect_front_matter=False, revision_mode="skip"
        ),
        from_facts=_word_file_counts_from_facts,
        uncached=lambda: _word_file_counts_uncached(path),
    )


def _build_word_file_item(path: Path, *, root: Path | None = None) -> WordFileItem:
    if is_legacy_word_doc(path):
        return WordFileItem(
            path=path,
            name=path.stem,
            size_kb=round(path.stat().st_size / 1024, 1),
            original_path=path,
            relative_path=_relative_word_path(path, root or path.parent),
            format="doc",
            needs_conversion=True,
            statistics_status="conversion_required",
            risk={
                "compatibility_required": True,
                "message": (
                    ".doc 的段落和表格数需在转换为临时 .docx 后统计；"
                    "高保真不可用时必须先确认兼容转换风险。"
                ),
            },
        )

    paragraph_count, table_count, translatable_count, tracked_change_count = _word_file_counts(path)
    return WordFileItem(
        path=path,
        name=path.stem,
        size_kb=round(path.stat().st_size / 1024, 1),
        paragraph_count=paragraph_count,
        table_count=table_count,
        translatable_count=translatable_count,
        tracked_change_count=tracked_change_count,
        relative_path=_relative_word_path(path, root or path.parent),
        format="docx",
        needs_conversion=False,
        statistics_status="known",
    )


def _normalize_word_output_name(name: str) -> str:
    cleaned = _sanitize_filename_fragment(Path(str(name or "document")).name)
    if Path(cleaned).suffix.lower() == ".doc":
        return f"{Path(cleaned).stem}.docx"
    if Path(cleaned).suffix.lower() != ".docx":
        return f"{cleaned}.docx"
    return cleaned


def temp_docx_path(original_path: Path) -> Path:
    temp_dir = Path(tempfile.gettempdir()) / "word_translator_temp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    return temp_dir / f"{original_path.stem}_normalized_{uuid.uuid4().hex[:8]}.docx"


_temp_docx_path = temp_docx_path


def _is_generated_output(path: Path) -> bool:
    return is_under_generated_output_dir(path.parts)


def _iter_unique_table_cells(table: Table, seen: set | None = None):
    if seen is None:
        seen = set()
    for cells in table_row_cells(table):
        for cell in cells:
            if cell._tc in seen:
                continue
            seen.add(cell._tc)
            yield cell
            for nested_table in cell.tables:
                yield from _iter_unique_table_cells(nested_table, seen)


def _iter_cell_direct_paragraphs(cell: _Cell):
    for child in cell._tc.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, cell)


def _order_paragraphs_by_document_position(
    doc: Document,
    paragraphs: list[Paragraph],
) -> list[Paragraph]:
    """把正文段落与表格内段落重排成 XML 里的真实先后顺序。

    ``doc.paragraphs`` 与 ``doc.tables`` 是两条互不相干的序列，把它们首尾相接等于
    断言"所有表格都排在全部正文之后"。自动编号的计数器正是按这个顺序推进的，于是
    "正文列表 → 表格里的列表 → 正文列表"（共用同一个 numId）算出来的序号会整体错位。
    body 的文档序才是 Word 自己的计数顺序。

    返回的是传入的同一批包装对象——上层用 ``id(paragraph)`` 关联原文、编号标签与保护
    边界，这里换新对象会让那些映射全部落空。
    """
    wrapper_by_element: dict = {}
    for paragraph in paragraphs:
        wrapper_by_element.setdefault(paragraph._p, paragraph)

    ordered: list[Paragraph] = []
    for element in doc.element.body.iter(qn("w:p")):
        wrapper = wrapper_by_element.pop(element, None)
        if wrapper is not None:
            ordered.append(wrapper)

    if wrapper_by_element:
        # 理论上不会发生（传进来的段落都取自这棵树）。真发生了也绝不能把这些段落丢掉
        # ——丢一个就是漏译一段，宁可让它们保持原有相对次序排在末尾。
        located = {id(item) for item in ordered}
        ordered.extend(item for item in paragraphs if id(item) not in located)
    return ordered


def _paragraph_content_runs(paragraph: Paragraph) -> list:
    """段落里所有承载可见文字的 run，按文档顺序，**包含 w:hyperlink 内部的 run**。

    python-docx 的 ``Paragraph.runs`` 只取 ``w:p`` 的直接 ``w:r`` 子元素，而
    ``Paragraph.text`` 是 ``w:r | w:hyperlink`` 拼出来的——读一套、写另一套。段落
    含超链接时改写译文就会漏掉超链接那截原文：译文写进第一个普通 run，超链接文字
    原封不动留在段落里，用户看到的是中英混排。段落文本的读与写必须共用这一个视图。
    """
    runs: list = []
    for child in paragraph._p.iterchildren():
        if child.tag == qn("w:r"):
            runs.append(Run(child, paragraph))
        elif child.tag == qn("w:hyperlink"):
            runs.extend(
                Run(nested, paragraph)
                for nested in child.iterchildren(qn("w:r"))
            )
    return runs


def _paragraph_text_anchor_run(
    paragraph: Paragraph,
    runs: list,
    *,
    respect_bookmarks: bool = True,
):
    """挑出（必要时新建）承载整段文字的那个 run。

    段落以超链接开头时不能直接写进超链接内部的 run：那样整段译文都会变成可点击的
    链接。改为在该超链接之前插入一个段落级的普通 run。

    书签同理：``w:bookmarkStart`` / ``w:bookmarkEnd`` 是 ``w:p`` 的直接子元素，Word 给
    交叉引用生成的 ``_Ref…`` 书签圈的往往只是段落中间一截文字。锚点若仍留在书签之前，
    整段译文就落在书签外面，书签区间里只剩一个被清空的 run，``REF 该书签`` 刷新后
    取到空串。书签不全段时把锚点挪进区间：取区间里的第一个 run；它若在超链接内部，
    上面那条规则会在超链接之前新建 run，落点仍在书签区间里。

    段落里有多个互不相交的书签时，一个锚点不可能同时落进所有区间，只保证第一处
    书签里有字（这种段落现实里极罕见，保持原样、不额外猜）。
    """
    # 脚注/尾注段落开头是编号标记那个 run（上标样式），译文不能写进去。
    candidates = [
        run for run in runs if next(run._r.iter(*_NOTE_MARK_TAGS), None) is None
    ] or runs[:1]
    first_run = candidates[0]
    if respect_bookmarks and paragraph._p.find(qn("w:bookmarkStart")) is not None:
        first_run = _first_run_inside_bookmark(paragraph, candidates) or first_run
    holder = first_run._r.getparent()
    if holder is paragraph._p:
        return first_run
    new_r = OxmlElement("w:r")
    holder.addprevious(new_r)
    return Run(new_r, paragraph)


def _bookmark_spans(children: list) -> list[tuple[int, int]]:
    """书签起止在段落直接子元素里的下标对；起止不配平的书签跳过。

    按嵌套关系配对，不按 ``w:id``：Word 写出的文件里两者一致，被其它工具改过的文件里
    id 可能重复或缺失，而 ``w:bookmarkStart`` / ``w:bookmarkEnd`` 的嵌套次序始终是
    结构本身。
    """
    opens: list[int] = []
    spans: list[tuple[int, int]] = []
    for index, node in enumerate(children):
        if node.tag == qn("w:bookmarkStart"):
            opens.append(index)
        elif node.tag == qn("w:bookmarkEnd") and opens:
            spans.append((opens.pop(), index))
    return spans


def _first_run_inside_bookmark(paragraph: Paragraph, runs: list):
    """``runs`` 里第一个落在某本书签区间内的 run；没有就返回 ``None``。

    书签圈住整段、或从段首圈到段中时，第一个内容 run 本来就在区间里，返回的就是它
    ——与修复前一致；只有书签圈住的是段落中间一截（用户选中一短语插书签，Word 给
    ``_Ref…`` 生成的也是这种形状）时，锚点才被挪到区间里去。
    """
    children = list(paragraph._p.iterchildren())
    inside: set = set()
    for start, end in _bookmark_spans(children):
        inside.update(children[start + 1 : end])
    if not inside:
        return None
    for run in runs:
        node = run._r
        # 超链接（以及 w:ins 这类容器）里的 run 按它所在的那个直接子元素定位。
        while node is not None and node.getparent() is not paragraph._p:
            node = node.getparent()
        if node is not None and node in inside:
            return run
    return None


def _drop_emptied_hyperlinks(paragraph: Paragraph) -> None:
    """删掉已经不含任何文字的超链接元素。

    改写整段文本后残留的空 ``w:hyperlink`` 是一个零长度的可点击区域：看不见、
    却仍然是链接。既然这一段的文字已经整体被译文取代，链接锚点也就无处附着了。
    """
    for hyperlink in list(paragraph._p.iterchildren(qn("w:hyperlink"))):
        if _element_has_visible_text(hyperlink):
            continue
        if next(hyperlink.iter(*_EMBEDDED_RUN_CONTENT_TAGS), None) is not None:
            continue  # 带链接的图片、脚注编号：没有字，但内容还在里面
        paragraph._p.remove(hyperlink)


def _paragraph_source_text(paragraph: Paragraph) -> str:
    return (paragraph.text or "").strip()


def _paragraph_raw_text(paragraph: Paragraph) -> str:
    return paragraph.text or ""


def _paragraph_leading_inline_whitespace(paragraph: Paragraph) -> str:
    match = _LEADING_INLINE_WHITESPACE_RE.match(_paragraph_raw_text(paragraph))
    return match.group(0) if match else ""


def _apply_leading_prefix(text: str, prefix: str) -> str:
    if not prefix:
        return text
    if str(text or "").startswith(prefix):
        return text
    return f"{prefix}{text}"


def _cell_text_paragraphs(cell: _Cell) -> list[Paragraph]:
    """拼成单元格原文的那几段（见 _cell_source_text）。"""
    return [paragraph for paragraph in _iter_cell_direct_paragraphs(cell) if _paragraph_source_text(paragraph)]


FORMULA_FLAG_COMMENT = "公式位置待核对"
FORMULA_FLAG_AUTHOR = "Translator"


def _lead_length(marks) -> int:
    """段首不发给模型、写回时原样接回的文字有几个字（标出范围的位置要往后挪这么多）。"""
    return sum(len(text) for text, _group in getattr(marks, "lead", ()) if isinstance(text, str))


def _split_text_run(run, offset: int):
    """把只有一段文字的 run 在 offset 处拆成两个，返回后一个。"""
    texts = run.findall(qn("w:t"))
    if len(texts) != 1:
        return None
    text = texts[0].text or ""
    tail = deepcopy(run)
    texts[0].text = text[:offset]
    tail.find(qn("w:t")).text = text[offset:]
    for node in (texts[0], tail.find(qn("w:t"))):
        node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    run.addnext(tail)
    return tail


def _flag_formula_sentences(doc, paragraph: Paragraph, spans: list[tuple[int, int]], lead: int) -> int:
    """按标记写回的译文段里，公式放不回原位的那几句（去掉标记后的位置）标黄，并在每句上
    加一条批注「公式位置待核对」。返回标出的句数。"""
    from docx.enum.text import WD_COLOR_INDEX

    flagged = 0
    for begin, end in spans:
        begin, end = begin + lead, end + lead
        if end <= begin:
            continue
        covered = []
        position = 0
        for run in list(paragraph._p.iter(qn("w:r"))):
            length = sum(len(node.text or "") for node in run.findall(qn("w:t")))
            if not length:
                continue
            start, stop = position, position + length
            position = stop
            if stop <= begin or start >= end:
                continue
            if start < begin:
                tail = _split_text_run(run, begin - start)
                if tail is not None:
                    run, start = tail, begin
            if stop > end:
                _split_text_run(run, end - start)
            covered.append(run)
        if not covered:
            continue
        runs = [Run(run, paragraph) for run in covered]
        for run in runs:
            run.font.highlight_color = WD_COLOR_INDEX.YELLOW
        if hasattr(doc, "add_comment"):
            try:
                doc.add_comment(runs, text=FORMULA_FLAG_COMMENT, author=FORMULA_FLAG_AUTHOR, initials="TR")
            except Exception as exc:  # noqa: BLE001 - 批注加不上时仍保留标黄
                logger.warning(f"Word 写回：公式待核对批注没加上：{exc!r}")
        flagged += 1
    return flagged


def _usable_marked_pieces(marks, entry, text: str):
    """翻译时发出的带标记原文和这一处对得上、译文去掉标记后就是最终译文时（只差空白也算：
    记忆库里的译文常把制表符存成空格），返回带标记的译文；否则 None（按整段写法写回）。
    复查、修数字等后续步骤改过译文的，也会对不上。"""
    if marks is None or entry is None or not marks.is_marked:
        return None
    sent, translation = entry
    if marks.marked_text != sent:
        return None
    if not same_text(strip_marks(translation, marks.placeholder_texts), text):
        return None
    return translation


def _write_marked_runs(
    paragraph: Paragraph, pieces, groups, base_rpr, *, target_lang: str, keep_objects: bool = True
) -> None:
    nodes = build_run_nodes(pieces, groups, base_rpr, keep_objects=keep_objects)
    replace_paragraph_content(paragraph, nodes)
    for run in iter_new_runs(nodes):
        _set_latin_run_font(Run(run, paragraph), target_lang=target_lang)


@contextmanager
def _rewriting_translation_paragraph(paragraph: Paragraph, pieces, marks, *, written: str, target_lang: str):
    """双语版式新插的译文段：主体用原文主体那截的格式（原文主体没有直接格式时沿用刚生成的
    那个 run 的格式），标记那几截用原文格式。刚生成的 run 只继承全段一致的格式，「第一行↵
    第二行重点（红）」这种主体是红字的段，译文主体就不红了。图片、脚注编号留在原文段里，
    译文段只复制制表符、换行。

    ``written`` 是刚写进这一段的译文；段里比它多出来的开头是写成文字的编号（第 5 级及以下），
    换完内容再接回段首。标黄要在接回之前做（位置从译文第一个字算起），放在 with 里面。"""
    if not pieces:
        yield
        return
    label = paragraph.text.removesuffix(written) if paragraph.text.endswith(written) else ""
    label_run = deepcopy(paragraph.runs[0]._r) if label else None
    base = marks.base_rpr
    if base is None and paragraph.runs:
        base = paragraph.runs[0]._r.find(qn("w:rPr"))
    _write_marked_runs(paragraph, pieces, marks.groups, base, target_lang=target_lang, keep_objects=False)
    yield
    if label_run is not None:
        Run(label_run, paragraph).text = label
        p_pr = paragraph._p.pPr
        paragraph._p.insert(0 if p_pr is None else paragraph._p.index(p_pr) + 1, label_run)


def _replace_cell_text_marked(cell: _Cell, translation: str, marks, *, target_lang: str) -> None:
    """单元格逐段写回：译文一行对一段（翻译时已核对过行数和每行的标记）。"""
    for paragraph, paragraph_mark, line in zip(_cell_text_paragraphs(cell), marks.paragraphs, translation.split("\n")):
        pieces = paragraph_mark.pieces_for(line) if paragraph_mark.is_marked else None
        if pieces:
            _write_marked_runs(paragraph, pieces, paragraph_mark.groups, paragraph_mark.base_rpr, target_lang=target_lang)
        else:
            _replace_paragraph_text(
                paragraph, strip_marks(line, paragraph_mark.placeholder_texts), target_lang=target_lang
            )


def _place_paragraphs(place: Paragraph | _Cell) -> list[Paragraph]:
    return [place] if isinstance(place, Paragraph) else _cell_text_paragraphs(place)


def _place_marks(place: Paragraph | _Cell):
    return paragraph_marks(place) if isinstance(place, Paragraph) else cell_marks(_place_paragraphs(place))


def marked_source(place: Paragraph | _Cell, text: str) -> tuple[str, dict[int, str]] | None:
    """一段或一格里有局部格式（上标、加粗、链接、公式）时：(带标记原文, 占位符说明)；没有、
    或读出的文字不是 ``text`` 时返回 None。"""
    marks = _place_marks(place)
    if marks is None or not marks.is_marked or marks.plain_text != text:
        return None
    return marks.marked_text, dict(marks.slot_hints)


class MarkedWriter:
    """补译、续译按标记写回段内格式，写法和 ``write_bilingual_docx`` 相同。"""

    def __init__(self, doc, marked_translations, formula_flags, *, target_lang: str, issue_callback=None) -> None:
        self.doc = doc
        self.marked_translations = marked_translations or {}
        self.formula_flags = formula_flags or {}
        self.target_lang = target_lang
        self.issue_callback = issue_callback

    def prepare(self, place: Paragraph | _Cell, source: str, translation: str, location: str) -> _MarkedWrite | None:
        """要在写入译文之前调用。没有对得上的带标记译文时返回 None，按整段写法写。"""
        entry = self.marked_translations.get(source)
        marks = _place_marks(place) if entry else None
        marked = _usable_marked_pieces(marks, entry, translation)
        if marks is None or not marked:
            return None
        return _MarkedWrite(self, place, marks, marked, translation, source, location)


@dataclass
class _MarkedWrite:
    writer: MarkedWriter
    place: Paragraph | _Cell
    marks: Any
    marked: str
    translation: str
    source: str
    location: str

    def _flag(self, paragraph: Paragraph, marks, line: int = 0) -> None:
        writer = self.writer
        spans = [(begin, end) for index, begin, end in writer.formula_flags.get(self.source, ()) if index == line]
        if spans and _flag_formula_sentences(writer.doc, paragraph, spans, _lead_length(marks)) and writer.issue_callback:
            writer.issue_callback({"kind": "formula_position", "location": self.location, "source": self.source})

    def replace_source(self) -> bool:
        """只输出译文：原地换掉原文。标记拆不开时什么都不动，返回 False。"""
        lang = self.writer.target_lang
        if isinstance(self.place, Paragraph):
            pieces = self.marks.pieces_for(self.marked)
            if not pieces:
                return False
            _write_marked_runs(self.place, pieces, self.marks.groups, self.marks.base_rpr, target_lang=lang)
            self._flag(self.place, self.marks)
            return True
        _replace_cell_text_marked(self.place, self.marked, self.marks, target_lang=lang)
        for line, (paragraph, marks) in enumerate(zip(_place_paragraphs(self.place), self.marks.paragraphs)):
            self._flag(paragraph, marks, line)
        return True

    def write_translation(self, paragraph: Paragraph) -> bool:
        """双语：把刚插入的译文段换成带格式的。一格里有几段的照整段写法，返回 False。"""
        own = self.marks if isinstance(self.place, Paragraph) else self.marks.paragraphs
        if isinstance(own, list):
            if len(own) != 1:
                return False
            own = own[0]
        pieces = own.pieces_for(self.marked)
        if not pieces:
            return False
        with _rewriting_translation_paragraph(
            paragraph, pieces, own, written=self.translation, target_lang=self.writer.target_lang
        ):
            self._flag(paragraph, own)
        return True


def _cell_source_text(cell: _Cell) -> str:
    paragraphs = [
        _paragraph_source_text(paragraph)
        for paragraph in _iter_cell_direct_paragraphs(cell)
    ]
    return "\n".join(text for text in paragraphs if text).strip()


def _is_translatable_source(
    source: str,
    *,
    target_lang: str,
    source_lang: str,
) -> bool:
    return bool(
        source
        and should_translate(
            source,
            target_lang=target_lang,
            source_lang=source_lang,
        )
    )


def _resolve_translation(
    source: str,
    translations: dict[str, str],
) -> ResolvedWordTranslation | None:
    raw = translations.get(source.strip())
    if raw is None:
        return None
    if is_replace_translation(raw):
        replacement = extract_replace_translation(raw).strip()
        return ResolvedWordTranslation(replacement, replace_only=True) if replacement else None

    translated = str(raw).strip()
    if not translated:
        return None
    if source.strip().casefold() == translated.casefold():
        return None
    return ResolvedWordTranslation(translated)


def _normalize_hex_fill(value: str, fallback: str = "FFF2CC") -> str:
    cleaned = str(value or "").strip().lstrip("#").upper()
    if len(cleaned) == 6 and all(char in "0123456789ABCDEF" for char in cleaned):
        return cleaned
    return fallback


def _normalize_review_mark_colors(colors: dict[str, str] | None) -> dict[str, str]:
    raw_colors = dict(colors or {})
    normalized: dict[str, str] = {}
    for mark, default_color in REVIEW_MARK_COLOR_DEFAULTS.items():
        normalized[mark] = _normalize_hex_fill(
            raw_colors.get(mark, ""),
            fallback=default_color,
        )
    return normalized


def _normalize_existing_highlight_policy(policy: str) -> str:
    value = str(policy or "").strip()
    if value in {
        EXISTING_HIGHLIGHT_POLICY_SKIP,
        EXISTING_HIGHLIGHT_POLICY_OVERWRITE,
        EXISTING_HIGHLIGHT_POLICY_RED_UNDERLINE,
    }:
        return value
    return EXISTING_HIGHLIGHT_POLICY_SKIP


def _normalize_review_marks(
    *,
    review_marks: dict[str, str] | None,
    review_highlight_sources: set[str] | None,
    review_highlight_color: str,
) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for source, mark in (review_marks or {}).items():
        cleaned_source = str(source or "").strip()
        if not cleaned_source:
            continue
        normalized[cleaned_source] = _normalize_review_mark(mark)

    if review_marks is None:
        legacy_fill = _normalize_hex_fill(review_highlight_color)
        for source in review_highlight_sources or set():
            cleaned_source = str(source or "").strip()
            if cleaned_source:
                normalized[cleaned_source] = legacy_fill
    return normalized


def _normalize_review_mark(mark: str) -> str:
    value = str(mark or "").strip()
    if value in {
        MIXED_MARK_UNRESOLVED,
        MIXED_MARK_FOREIGN_NOISE,
    }:
        return value
    return _normalize_hex_fill(value)


def _review_mark_fill(mark: str, mark_colors: dict[str, str]) -> str:
    if mark in mark_colors:
        return mark_colors[mark]
    return _normalize_hex_fill(mark)


def _apply_paragraph_review_mark(
    paragraph: Paragraph,
    mark: str,
    existing_policy: str,
    mark_colors: dict[str, str],
) -> bool:
    if _paragraph_has_existing_highlight(paragraph):
        if existing_policy == EXISTING_HIGHLIGHT_POLICY_SKIP:
            return False
        if existing_policy == EXISTING_HIGHLIGHT_POLICY_RED_UNDERLINE:
            return _apply_paragraph_red_underline(paragraph)
    return _apply_paragraph_text_highlight(
        paragraph,
        _review_mark_highlight(mark, mark_colors),
    )


def _apply_cell_review_mark(
    cell: _Cell,
    mark: str,
    existing_policy: str,
    mark_colors: dict[str, str],
) -> bool:
    if _cell_has_existing_highlight(cell):
        if existing_policy == EXISTING_HIGHLIGHT_POLICY_SKIP:
            return False
        if existing_policy == EXISTING_HIGHLIGHT_POLICY_RED_UNDERLINE:
            return _apply_cell_red_underline(cell)
    applied = False
    highlight = _review_mark_highlight(mark, mark_colors)
    for paragraph in cell.paragraphs:
        applied = _apply_paragraph_text_highlight(paragraph, highlight) or applied
    return applied


def _review_mark_highlight(mark: str, mark_colors: dict[str, str]) -> str:
    fill = _review_mark_fill(mark, mark_colors)
    return _highlight_value_for_hex(fill)


def _review_mark_highlight_values(mark_colors: dict[str, str] | None) -> set[str]:
    """本程序自己涂的复核底色（Word 高亮值）集合。

    用来区分"文档原本就有的底色"和"这一趟我们刚涂上去的复核标记"：
    写文档时已经标过的位置，写完体检那一趟不能再按"已有底色"的策略叠一层
    红色下划线——那不是用户的底色，是我们自己的。

    这个集合必须与"我们真的会涂哪几种色"严格一致，多一种都不行：多出来的那一种
    等于宣布"凡是这个颜色的段落都是我们涂的"，于是用户自己在原文里涂成这个颜色的
    段落，即使整段没翻，体检也会直接跳过。9.3.0 里的 semantic 就是这样一个多出来
    的颜色（已经不涂了却还在表里），只是默认色下它和 unresolved 都映射成 yellow，
    集合没变大，要用户自己把它调成别的映射色才够得着——所以当时是个陷阱而不是
    现行故障。删掉它是把陷阱一起拆了。
    """
    colors = _normalize_review_mark_colors(mark_colors)
    return {
        _review_mark_highlight(mark, colors)
        for mark in (
            MIXED_MARK_UNRESOLVED,
            MIXED_MARK_FOREIGN_NOISE,
        )
    }


def _paragraph_has_review_highlight(paragraph: Paragraph, values: set[str]) -> bool:
    if not values:
        return False
    wanted = {str(value).strip().upper() for value in values}
    for run in paragraph.runs:
        r_pr = getattr(run._element, "rPr", None)
        highlight = r_pr.find(qn("w:highlight")) if r_pr is not None else None
        if highlight is None:
            continue
        value = str(highlight.get(qn("w:val")) or "").strip().upper()
        if value in wanted:
            return True
    return False


def _cell_has_review_highlight(cell: _Cell, values: set[str]) -> bool:
    return any(
        _paragraph_has_review_highlight(paragraph, values)
        for paragraph in cell.paragraphs
    )


def _highlight_value_for_hex(value: str) -> str:
    cleaned = _normalize_hex_fill(value)
    if cleaned in _WORD_HIGHLIGHT_HEX_OVERRIDES:
        return _WORD_HIGHLIGHT_HEX_OVERRIDES[cleaned]
    try:
        red, green, blue = tuple(int(cleaned[index : index + 2], 16) for index in (0, 2, 4))
    except Exception:
        return "yellow"
    high = max(red, green, blue)
    low = min(red, green, blue)
    if high <= 48:
        return "black"
    if high - low <= 18:
        return "lightGray" if high > 160 else "darkGray"

    if high == red:
        hue = ((green - blue) / (high - low)) % 6
    elif high == green:
        hue = ((blue - red) / (high - low)) + 2
    else:
        hue = ((red - green) / (high - low)) + 4
    hue *= 60

    if hue < 20 or hue >= 340:
        return "red"
    if hue < 70:
        return "yellow"
    if hue < 165:
        return "green"
    if hue < 205:
        return "cyan"
    if hue < 265:
        return "blue"
    if hue < 330:
        return "magenta"
    return "red"


def _apply_paragraph_text_highlight(paragraph: Paragraph, highlight: str) -> bool:
    applied = False
    for run in paragraph.runs:
        if not run.text:
            continue
        _set_highlight_value(run._element.get_or_add_rPr(), highlight)
        applied = True
    return applied


def _apply_paragraph_red_underline(paragraph: Paragraph) -> bool:
    applied = False
    for run in paragraph.runs:
        if not run.text:
            continue
        try:
            run.font.color.rgb = RGBColor(192, 0, 0)
            run.underline = True
            applied = True
        except Exception as exc:
            logger.debug(f"设置红色下划线失败，已忽略：{exc!r}")
            continue
    return applied


def _apply_cell_red_underline(cell: _Cell) -> bool:
    applied = False
    for paragraph in cell.paragraphs:
        applied = _apply_paragraph_red_underline(paragraph) or applied
    return applied


def _paragraph_has_existing_highlight(paragraph: Paragraph) -> bool:
    p_pr = getattr(paragraph._p, "pPr", None)
    if _element_has_existing_shading(p_pr):
        return True
    try:
        if _element_has_existing_shading(getattr(paragraph.style._element, "pPr", None)):
            return True
    except Exception as exc:
        logger.debug(f"读取段落样式底纹失败，已忽略：{exc!r}")
        pass

    for run in paragraph.runs:
        try:
            if run.font.highlight_color is not None:
                return True
        except Exception as exc:
            logger.debug(f"读取文本高亮颜色失败，已忽略：{exc!r}")
            pass

        r_pr = getattr(run._element, "rPr", None)
        if _element_has_existing_shading(r_pr):
            return True
        highlight = r_pr.find(qn("w:highlight")) if r_pr is not None else None
        if highlight is not None:
            value = str(highlight.get(qn("w:val")) or "").strip().upper()
            if value and value != "NONE":
                return True
    return False


def _cell_has_existing_highlight(cell: _Cell) -> bool:
    tc_pr = getattr(cell._tc, "tcPr", None)
    if _element_has_existing_shading(tc_pr):
        return True
    return any(_paragraph_has_existing_highlight(paragraph) for paragraph in cell.paragraphs)


def _element_has_existing_shading(element) -> bool:
    if element is None:
        return False
    shd = element.find(qn("w:shd"))
    if shd is None:
        return False
    fill = str(shd.get(qn("w:fill")) or "").strip().upper()
    if fill and fill != "AUTO":
        return True
    value = str(shd.get(qn("w:val")) or "").strip().upper()
    return bool(value and value not in {"CLEAR", "NIL"})


def _set_shading_fill(parent_element, fill: str) -> None:
    shd = parent_element.find(qn("w:shd"))
    if shd is None:
        shd = OxmlElement("w:shd")
        parent_element.append(shd)
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), _normalize_hex_fill(fill))


def _set_highlight_value(parent_element, value: str) -> None:
    highlight = parent_element.find(qn("w:highlight"))
    if highlight is None:
        highlight = OxmlElement("w:highlight")
        parent_element.append(highlight)
    cleaned = str(value or "").strip()
    highlight.set(qn("w:val"), cleaned if cleaned in _WORD_HIGHLIGHT_RGB else "yellow")


def has_toc_style(paragraph: Paragraph) -> bool:
    return bool(_TOC_STYLE_RE.search(_paragraph_style_name(paragraph)))


def _is_toc_or_field_paragraph(paragraph: Paragraph) -> bool:
    """判断段落是否属于「不翻译的域段落」。

    只排除结果由 Word 自己生成或指向别处的域（目录、页码、交叉引用、超链接）——
    翻译它们没有意义，域一刷新就被覆盖。表题注、图题注用的是 SEQ 域，正文里也确实
    需要翻译，早期版本「见到任何域就跳过」会让这些题注一个字不翻、还不进报告。
    """
    if has_toc_style(paragraph):
        return True

    instructions = _paragraph_field_instructions(paragraph)
    if not instructions:
        return False
    # 索引项里的词是作者写的（XE "Page layout"），不能当成域的名字。
    others = [code for code in instructions if not _INDEX_ENTRY_RE.match(code)]
    if _GENERATED_BLOCK_FIELD_RE.search(" ".join(others).upper()):
        return True
    if not others:
        return False  # 索引项不显示，整段都是作者写的
    if any(map(_PAGE_REFERENCE_RE.match, others)) and _ends_like_contents_line(paragraph):
        return True
    return not _has_translatable_literal_text(paragraph)


def _ends_like_contents_line(paragraph: Paragraph) -> bool:
    """「标题 …… 页码」：最后是页码引用，后面没有字，前面也没说「第」「page」。目录里的每一行都是这样。"""
    before = code = ""
    last = None
    depth = 0
    for node in paragraph._p.iter(qn("w:fldChar"), qn("w:instrText"), qn("w:fldSimple"), qn("w:t")):
        if node.tag == qn("w:fldChar"):
            depth = max(0, depth + {"begin": 1, "end": -1}.get(node.get(qn("w:fldCharType")), 0))
            code = ""
        elif node.tag in (qn("w:instrText"), qn("w:fldSimple")):
            code = code + (node.text or "") if node.tag == qn("w:instrText") else node.get(qn("w:instr")) or ""
            if _PAGE_REFERENCE_RE.match(code):
                last = before
        elif depth == 0 and next(node.iterancestors(qn("w:fldSimple")), None) is None:
            before += node.text or ""
    return last is not None and not before[len(last):].strip() and not _PAGE_WORD_END_RE.search(last)


def _has_translatable_literal_text(paragraph: Paragraph) -> bool:
    """段落去掉域指令和域结果之后，是否还剩下值得翻译的文字。"""
    literal = _paragraph_literal_text(paragraph)
    cjk = 0
    latin = 0
    for char in literal:
        if not char.isalpha():
            continue
        if "一" <= char <= "鿿":
            cjk += 1
        else:
            latin += 1
    return cjk >= _FIELD_PARAGRAPH_MIN_CJK_CHARS or latin >= _FIELD_PARAGRAPH_MIN_LATIN_LETTERS


def _paragraph_literal_text(paragraph: Paragraph) -> str:
    """段落里作者自己敲的文字：域指令与域结果（含缓存的编号、页码）都不计入。

    这里存的是元素本身而不是 ``id()``：lxml 的元素代理是用完即弃的，只留下 id 的话，
    后面遍历新建的代理很容易落在同一个内存地址上——本来在域外的一段正文于是被当成
    域结果扣掉，整段沦为"只有域、没正文"而被跳过不译。带 ``w:fldSimple`` 的段落实测
    必现。集合持着引用，代理就一直是同一个对象，比对才成立。
    """
    element = paragraph._p
    field_simple_texts = {
        text_node
        for field_simple in element.iter(qn("w:fldSimple"))
        for text_node in field_simple.iter(qn("w:t"))
    }
    parts: list[str] = []
    depth = 0
    for node in element.iter():
        tag = node.tag
        if tag == qn("w:fldChar"):
            char_type = node.get(qn("w:fldCharType"))
            if char_type == "begin":
                depth += 1
            elif char_type == "end":
                depth = max(0, depth - 1)
        elif tag == qn("w:t") and depth == 0 and node not in field_simple_texts:
            parts.append(node.text or "")
    return "".join(parts)


def _paragraph_field_instructions(paragraph: Paragraph) -> list[str]:
    """段落里每个域的指令码（w:instrText 常被拆到多个 run）。域套域时里面的另算一项。"""
    found: list[str] = []
    opened: list[int] = []
    for node in paragraph._p.iter(qn("w:fldChar"), qn("w:fldSimple"), qn("w:instrText")):
        if node.tag == qn("w:fldSimple"):
            found.append(str(node.get(qn("w:instr")) or ""))
        elif node.tag == qn("w:instrText"):
            if not opened:  # 域是从前面的段落开始的
                found.append("")
                opened.append(len(found) - 1)
            found[opened[-1]] += node.text or ""
        elif node.get(qn("w:fldCharType")) == "begin":
            found.append("")
            opened.append(len(found) - 1)
        elif node.get(qn("w:fldCharType")) == "end" and opened:
            opened.pop()
    return [code for code in found if code.strip()]


def _paragraph_has_field(paragraph: Paragraph) -> bool:
    xml = paragraph._p.xml
    return "w:fldSimple" in xml or "w:fldChar" in xml


def _paragraph_style_name(paragraph: Paragraph) -> str:
    try:
        return paragraph.style.name or ""
    except Exception:
        return ""


def _is_heading_style(paragraph: Paragraph) -> bool:
    style_name = _paragraph_style_name(paragraph).casefold()
    return style_name.startswith("heading") or "标题" in style_name


def _detect_heading_level(
    paragraph: Paragraph,
    numbering_labels: dict | None = None,
) -> int | None:
    """``numbering_labels``（``_collect_numbering_labels`` 的结果）：段落保留了自动编号时，
    号不在文字里，按「号 + 文字」认「第一章 概况」「1.1 概述」这类标题。

    不靠标题样式、只靠文字形状认出来的标题，以句末标点结尾的不算（「7 pattes à scellement.」是
    正文里的一句，不是第 7 章）。这个判断也决定有序组批怎么分章节、封面保护到哪。"""
    text = _heading_text(paragraph, numbering_labels)
    if not text:
        return None

    style_name = _paragraph_style_name(paragraph)
    match = _HEADING_STYLE_RE.search(style_name)
    if match:
        raw_level = match.group(1) or match.group(2)
        try:
            return max(1, min(int(raw_level), 6))
        except (TypeError, ValueError):
            return 1

    if _SENTENCE_END_RE.search(text):
        return None

    if _CHINESE_CHAPTER_RE.match(text):
        return 1
    if _CHINESE_SECTION_RE.match(text):
        return 2
    if _NUMBERED_SECTION_RE.match(text):
        return min(text.split(maxsplit=1)[0].count(".") + 1, 6)
    if _BARE_NUMERIC_HEADING_RE.match(text):
        return 1

    return None


def _heading_text(paragraph: Paragraph, numbering_labels: dict | None = None) -> str:
    text = _paragraph_source_text(paragraph)
    label = (numbering_labels or {}).get(id(paragraph))
    if text and label is not None and label.text:
        return f"{label.text} {text}"
    return text


def _iter_body_block_items(doc: Document):
    """按 XML 文档流顺序交替产出顶层段落 / 表格及其各自的下标。

    python-docx 的 doc.paragraphs 和 doc.tables 各自独立编号，互相之间不保留
    "谁在文档里排在前面"的信息。要判断一张表格是否落在正文标题之前（从而应当被
    前置内容一并保护），必须按 body 元素的真实先后顺序重建这个交错序列。
    """
    body = doc.element.body
    paragraph_index = 0
    table_index = 0
    for child in body.iterchildren():
        if child.tag == qn("w:p"):
            yield "paragraph", paragraph_index
            paragraph_index += 1
        elif child.tag == qn("w:tbl"):
            yield "table", table_index
            table_index += 1


@dataclass(frozen=True)
class WordFrontMatterBoundary:
    """"保护封面和目录"选项划定出的正文起点。

    body_start_index 为 None 表示全文找不到任何可识别的正文标题——这种情况下调用方
    必须保持"不保护任何内容"，绝不能因为找不到边界就把整篇文档当成前置内容吞掉。
    """

    body_start_index: int | None
    heading_text: str = ""
    protected_paragraph_indices: frozenset[int] = frozenset()
    protected_table_indices: frozenset[int] = frozenset()

    @property
    def found(self) -> bool:
        return self.body_start_index is not None

    @property
    def protected_paragraph_count(self) -> int:
        return len(self.protected_paragraph_indices)


def find_word_front_matter_boundary(doc: Document) -> WordFrontMatterBoundary:
    """定位正文标题，划定其之前的封面 / 目录 / 前言范围。

    正文标题的判定直接复用 _detect_heading_level 的全部启发式（样式 + 三条正则 +
    无小数点的顶层数字标题），与 extract_word_segments 拆分章节路径时是同一套规则，
    避免出现两处"什么算标题"的定义分叉。扫描时必须先跳过：
    1. 自动生成的目录域段落（_is_toc_or_field_paragraph）；
    2. 手打目录条目（_HAND_TYPED_TOC_LEADER_RE）——否则目录里抄录的
       "第一章 工程概况 ...... 1" 会被误认成正文标题本身，导致只保护了封面、
       整份目录反而被当正文翻译。
    """
    paragraphs = list(doc.paragraphs)
    block_order = list(_iter_body_block_items(doc))
    # 成品保留自动编号以后，章节号不在段落文字里（core/word_numbering.py）。
    numbering_labels = _collect_numbering_labels(doc, paragraphs)

    body_start_block_index: int | None = None
    body_start_paragraph_index: int | None = None
    heading_text = ""
    for block_index, (kind, item_index) in enumerate(block_order):
        if kind != "paragraph":
            continue
        paragraph = paragraphs[item_index]
        text = _paragraph_source_text(paragraph)
        if not text:
            continue
        if _is_toc_or_field_paragraph(paragraph):
            continue
        if _HAND_TYPED_TOC_LEADER_RE.search(text):
            continue
        if _detect_heading_level(paragraph, numbering_labels) is None:
            continue
        body_start_block_index = block_index
        body_start_paragraph_index = item_index
        heading_text = _heading_text(paragraph, numbering_labels)
        break

    if body_start_block_index is None:
        return WordFrontMatterBoundary(body_start_index=None)

    preceding_blocks = block_order[:body_start_block_index]
    protected_paragraph_indices = frozenset(
        item_index
        for kind, item_index in preceding_blocks
        if kind == "paragraph" and _paragraph_source_text(paragraphs[item_index])
    )
    protected_table_indices = frozenset(
        item_index for kind, item_index in preceding_blocks if kind == "table"
    )
    return WordFrontMatterBoundary(
        body_start_index=body_start_paragraph_index,
        heading_text=heading_text,
        protected_paragraph_indices=protected_paragraph_indices,
        protected_table_indices=protected_table_indices,
    )


def find_word_front_matter_boundary_for_path(
    path: str | Path,
    *,
    _doc: Any = None,
) -> WordFrontMatterBoundary:
    """便于只有源文件路径、尚未持有 Document 对象的调用方（如任务编排层）查询边界。"""
    if _doc is not None:
        return find_word_front_matter_boundary(_doc)
    return office_parse_cache.with_cached_word_parse_facts(
        path,
        variants=((True, "skip"), (True, "translate")),
        from_facts=word_front_matter_from_facts,
        uncached=lambda: find_word_front_matter_boundary(unwrap_wrapper_tags(Document(str(path)))),
    )


def _update_section_stack(section_stack: dict[int, str], level: int, text: str) -> None:
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return
    for existing_level in list(section_stack):
        if existing_level >= level:
            section_stack.pop(existing_level, None)
    section_stack[level] = cleaned


def _format_section_path(section_stack: dict[int, str]) -> str:
    if not section_stack:
        return "正文"
    return " / ".join(section_stack[level] for level in sorted(section_stack))


class NumberingCounters:
    """按 Word 的规矩数号：几个 w:num 指向同一份列表定义时接着往下数，带 w:startOverride 的那个
    第一次用到时，那一级才重新起头；w:lvlOverride 里只换了样子（w:lvl）的照样接着数。"""

    def __init__(self) -> None:
        self._counts: dict[str, dict[int, int]] = {}
        self._seen: set[str] = set()

    def advance(self, num, num_id: str, ilvl: int, start: int, *, list_id: str = "") -> dict[tuple[str, int], int]:
        """数到这一段，返回这时各级的号 {(num_id, 级别): 号}。``num`` 是它的 w:num 元素。"""
        counts = self._counts.setdefault(list_id or _child_val(num, "w:abstractNumId") or f"num:{num_id}", {})
        if num_id not in self._seen:
            self._seen.add(num_id)
            for override in num.findall(qn("w:lvlOverride")) if num is not None else ():
                if override.find(qn("w:startOverride")) is not None:
                    counts.pop(_to_int(override.get(qn("w:ilvl")), fallback=0), None)
        for level in [level for level in counts if level > ilvl]:
            del counts[level]
        counts[ilvl] = counts.get(ilvl, start - 1) + 1
        return {(num_id, level): value for level, value in counts.items()}


def _numbering_nums(doc: Document) -> dict[str, Any]:
    try:
        root = doc.part.numbering_part.element
    except Exception as exc:  # noqa: BLE001 - 没有编号部件
        logger.debug(f"[Word] 文档没有编号定义：{exc!r}")
        return {}
    return {num.get(qn("w:numId")): num for num in root.findall(qn("w:num"))}


def _collect_numbering_labels(
    doc: Document,
    paragraphs: list[Paragraph],
) -> dict[int, _NumberingLabel]:
    level_definitions = _load_numbering_level_definitions(doc)
    nums = _numbering_nums(doc)
    counters = NumberingCounters()
    labels: dict[int, _NumberingLabel] = {}

    for paragraph in paragraphs:
        numbering_info = _get_paragraph_numbering_info(paragraph)
        if numbering_info is None:
            continue
        if not _paragraph_source_text(paragraph):
            continue

        num_id, ilvl = numbering_info
        level_definition = level_definitions.get((num_id, ilvl))
        if level_definition is None:
            continue

        label = _format_numbering_label(
            num_id=num_id,
            ilvl=ilvl,
            counters=counters.advance(nums.get(num_id), num_id, ilvl, level_definition.start),
            level_definitions=level_definitions,
        )
        if label:
            labels[id(paragraph)] = _NumberingLabel(label, level_definition)

    return labels


def _load_numbering_level_definitions(doc: Document) -> dict[tuple[str, int], NumberingLevelDefinition]:
    try:
        numbering_root = doc.part.numbering_part.element
    except Exception:
        return {}

    abstract_by_id = {
        abstract_num.get(qn("w:abstractNumId")): abstract_num
        for abstract_num in numbering_root.findall(qn("w:abstractNum"))
    }
    definitions: dict[tuple[str, int], NumberingLevelDefinition] = {}

    for num in numbering_root.findall(qn("w:num")):
        num_id = num.get(qn("w:numId"))
        abstract_id = _child_val(num, "w:abstractNumId")
        abstract_num = abstract_by_id.get(abstract_id)
        if not num_id or abstract_num is None:
            continue

        levels = {
            int(level.get(qn("w:ilvl")) or 0): _read_numbering_level_definition(level)
            for level in abstract_num.findall(qn("w:lvl"))
        }

        for override in num.findall(qn("w:lvlOverride")):
            ilvl = _to_int(override.get(qn("w:ilvl")), fallback=0)
            if override.find(qn("w:lvl")) is not None:
                levels[ilvl] = _read_numbering_level_definition(override.find(qn("w:lvl")))
            elif override.find(qn("w:startOverride")) is not None:
                existing = levels.get(ilvl, NumberingLevelDefinition())
                levels[ilvl] = replace(
                    existing,
                    start=_to_int(
                        _child_val(override, "w:startOverride"),
                        fallback=existing.start,
                    ),
                )

        for ilvl, definition in levels.items():
            definitions[(num_id, ilvl)] = definition

    return definitions


def _read_numbering_level_definition(level) -> NumberingLevelDefinition:
    ind = level.find(f"{qn('w:pPr')}/{qn('w:ind')}")
    fonts = level.find(f"{qn('w:rPr')}/{qn('w:rFonts')}")
    font = ""
    if fonts is not None:
        font = str(fonts.get(qn("w:ascii")) or fonts.get(qn("w:hAnsi")) or "")
    return NumberingLevelDefinition(
        start=_to_int(_child_val(level, "w:start"), fallback=1),
        number_format=_child_val(level, "w:numFmt", default="decimal"),
        level_text=_level_text(level),
        legal_numbering=_on_off_value(level.find(qn("w:isLgl"))) is True,
        suffix=_child_val(level, "w:suff", default="tab") or "tab",
        indent=tuple(sorted(ind.attrib.items())) if ind is not None else (),
        symbol_font=font,
    )


def _level_text(level) -> str:
    """编号格式串。写了 ``w:lvlText`` 但值为空，是「这一级不显示编号」（LibreOffice 导出的
    标题样式就是这样），不能当成没写、退回默认的「%1.」——那样每个标题前都会凭空多出
    「1.」「2.」。"""
    element = level.find(qn("w:lvlText")) if level is not None else None
    if element is None:
        return "%1."
    return str(element.get(qn("w:val")) or "")


def _child_val(element, child_tag: str, default: str = "") -> str:
    if element is None:
        return default
    child = element.find(qn(child_tag))
    if child is None:
        return default
    return str(child.get(qn("w:val")) or default)


def _to_int(value, *, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _get_paragraph_numbering_info(paragraph: Paragraph) -> tuple[str, int] | None:
    """这一段的 (numId, 级别)。numPr 可以写在段落上、段落样式上，或样式所基于的上层样式上；只写了
    级别的，编号从更上一层继承（「条款 2」基于「条款 1」、只改级别）。"""
    ilvl = ""
    for p_pr in _numbering_sources(paragraph):
        num_pr = p_pr.find(qn("w:numPr")) if p_pr is not None else None
        if num_pr is None:
            continue
        ilvl = ilvl or _child_val(num_pr, "w:ilvl")
        num_id = _child_val(num_pr, "w:numId")
        if num_id:
            return None if num_id == "0" else (num_id, _to_int(ilvl, fallback=0))
    return None


def _numbering_sources(paragraph: Paragraph):
    """段落自己的 pPr，再从近到远是各层样式的；段落上写全了的不必去查样式。"""
    yield getattr(paragraph._p, "pPr", None)
    for style in reversed(_paragraph_style_chain(paragraph)):
        yield getattr(style.element, "pPr", None)


def _paragraph_has_possible_automatic_numbering_reference(
    paragraph: Paragraph,
) -> bool:
    """Conservatively detect direct or inherited ``w:numPr`` references."""
    direct_p_pr = getattr(paragraph._p, "pPr", None)
    direct_num_pr = direct_p_pr.find(qn("w:numPr")) if direct_p_pr is not None else None
    if direct_num_pr is not None:
        return _num_pr_may_reference_numbering(direct_num_pr)

    try:
        style = paragraph.style
    except Exception:
        return False

    visited_style_ids: set[str] = set()
    while style is not None:
        style_id = str(getattr(style, "style_id", "") or "")
        if style_id and style_id in visited_style_ids:
            break
        if style_id:
            visited_style_ids.add(style_id)
        style_element = getattr(style, "_element", None)
        style_p_pr = getattr(style_element, "pPr", None)
        style_num_pr = style_p_pr.find(qn("w:numPr")) if style_p_pr is not None else None
        if style_num_pr is not None:
            return _num_pr_may_reference_numbering(style_num_pr)
        try:
            style = style.base_style
        except Exception:
            break
    return False


def _num_pr_may_reference_numbering(num_pr) -> bool:
    """Treat incomplete numPr as possible numbering; only explicit numId 0 opts out."""
    num_id = _child_val(num_pr, "w:numId")
    return num_id != "0"


def _format_numbering_label(
    *,
    num_id: str,
    ilvl: int,
    counters: dict[tuple[str, int], int],
    level_definitions: dict[tuple[str, int], NumberingLevelDefinition],
) -> str:
    definition = level_definitions.get((num_id, ilvl))
    if definition is None:
        return ""

    label = definition.level_text
    if not label.strip() or (definition.number_format == "none" and "%" not in label):
        return label.strip()
    if definition.number_format == "bullet":
        return _normalize_bullet_label(label, definition.symbol_font)

    def replace_placeholder(match: re.Match[str]) -> str:
        level = max(0, _to_int(match.group(1), fallback=1) - 1)
        level_counter = counters.get((num_id, level), 0)
        if definition.legal_numbering:
            # w:isLgl：本层引用到的所有层级一律用阿拉伯数字，忽略被引用层自己的 numFmt。
            return _format_number(level_counter, "decimal")
        level_definition = level_definitions.get((num_id, level), definition)
        number_format = _number_format_for_level_text_placeholder(
            label,
            match,
            level_definition.number_format,
        )
        return _format_number(level_counter, number_format)

    formatted = re.sub(r"%(\d+)", replace_placeholder, label).strip()
    return _normalize_chinese_ordinal_numbering_label(formatted, top_level=ilvl == 0)


def _normalize_chinese_ordinal_numbering_label(label: str, *, top_level: bool = False) -> str:
    def replace_match(match: re.Match[str]) -> str:
        unit = match.group(2)
        if top_level and unit == "节":
            unit = "章"
        return f"第{match.group(1)}{unit}"

    return re.sub(
        rf"^第\s*([{_CHINESE_NUMBER_CHARS}]+)\s*([章节篇卷部])",
        replace_match,
        label,
    )


def _number_format_for_level_text_placeholder(
    level_text: str,
    match: re.Match[str],
    number_format: str,
) -> str:
    if number_format != "decimal":
        return number_format

    before = level_text[: match.start()]
    after = level_text[match.end() :]
    if before.rstrip().endswith("第") and after.lstrip().startswith(("章", "节", "篇", "卷", "部")):
        return "chineseCounting"
    return number_format


def _format_number(number: int, number_format: str) -> str:
    if number_format == "none":
        return ""
    if number <= 0:
        number = 1
    if number_format in _CHINESE_NUMBER_FORMATS:
        return _format_chinese_number(number)
    if number_format == "decimalFullWidth":
        return _format_full_width_number(number)
    if number_format == "lowerLetter":
        return _format_alpha_number(number).lower()
    if number_format == "upperLetter":
        return _format_alpha_number(number).upper()
    if number_format == "lowerRoman":
        return _format_roman_number(number).lower()
    if number_format == "upperRoman":
        return _format_roman_number(number).upper()
    return str(number)


def _format_full_width_number(number: int) -> str:
    return str(number).translate(str.maketrans("0123456789", "０１２３４５６７８９"))


def _format_chinese_number(number: int) -> str:
    if number <= 0:
        return _CHINESE_DIGITS[0]
    if number < 10:
        return _CHINESE_DIGITS[number]
    if number < 100:
        tens, ones = divmod(number, 10)
        prefix = "" if tens == 1 else _CHINESE_DIGITS[tens]
        return f"{prefix}十{_CHINESE_DIGITS[ones] if ones else ''}"
    if number < 1000:
        hundreds, remainder = divmod(number, 100)
        if remainder == 0:
            return f"{_CHINESE_DIGITS[hundreds]}百"
        connector = "" if remainder >= 10 else "零"
        return f"{_CHINESE_DIGITS[hundreds]}百{connector}{_format_chinese_number(remainder)}"
    if number < 10000:
        thousands, remainder = divmod(number, 1000)
        if remainder == 0:
            return f"{_CHINESE_DIGITS[thousands]}千"
        connector = "" if remainder >= 100 else "零"
        return f"{_CHINESE_DIGITS[thousands]}千{connector}{_format_chinese_number(remainder)}"
    if number < 100000000:
        high, remainder = divmod(number, 10000)
        if remainder == 0:
            return f"{_format_chinese_number(high)}万"
        connector = "" if remainder >= 1000 else "零"
        return f"{_format_chinese_number(high)}万{connector}{_format_chinese_number(remainder)}"
    return str(number)


def _format_alpha_number(number: int) -> str:
    chars: list[str] = []
    while number > 0:
        number -= 1
        chars.append(chr(ord("A") + (number % 26)))
        number //= 26
    return "".join(reversed(chars)) or "A"


def _format_roman_number(number: int) -> str:
    values = (
        (1000, "M"),
        (900, "CM"),
        (500, "D"),
        (400, "CD"),
        (100, "C"),
        (90, "XC"),
        (50, "L"),
        (40, "XL"),
        (10, "X"),
        (9, "IX"),
        (5, "V"),
        (4, "IV"),
        (1, "I"),
    )
    result: list[str] = []
    for value, token in values:
        while number >= value:
            result.append(token)
            number -= value
    return "".join(result) or "I"


# Symbol / Wingdings 字体的项目符号存的是私用区码位（U+F0xx），只有套着那个符号字体
# 才画得出来。扁平化成正文文字后它跟着正文字体走，显示成方框或空白（法文合同里
# Wingdings 的勾 U+F0FC 整列不见了），所以换成同样形状的普通 Unicode 字符。
_WINGDINGS_BULLETS = {
    "\uf06c": "●",
    "\uf06e": "■",
    "\uf071": "❑",
    "\uf076": "❖",
    "\uf0a7": "▪",
    "\uf0d8": "➢",
    "\uf0e8": "➔",
    "\uf0fb": "✗",
    "\uf0fc": "✔",
    "\uf0fe": "☑",
}


def _normalize_bullet_label(label: str, font: str = "") -> str:
    cleaned = (label or "").strip()
    if not cleaned or cleaned == "\uf0b7":
        return "•"
    if len(cleaned) == 1 and "\uf000" <= cleaned <= "\uf0ff":
        if font.strip().casefold() == "wingdings":
            return _WINGDINGS_BULLETS.get(cleaned, "•")
        return "•"
    return cleaned


def _flatten_automatic_numbering(
    paragraphs: list[Paragraph],
    numbering_labels: dict[int, _NumberingLabel],
    *,
    protected_paragraph_ids: set[int] | frozenset[int] | None = None,
    only_ids: set[int] | None = None,
) -> WordNumberingNormalizationStats:
    """``only_ids``：只转这些段落（保留自动编号时，见 core/word_numbering.lists_to_flatten）。"""
    protected_ids = protected_paragraph_ids or frozenset()
    labels_seen = 0
    labels_prepended = 0
    numbering_removed = 0
    for paragraph in paragraphs:
        if id(paragraph) in protected_ids:
            continue
        if only_ids is not None and id(paragraph) not in only_ids:
            continue
        label = numbering_labels.get(id(paragraph))
        if label is None:
            if not _paragraph_source_text(paragraph) and _get_paragraph_numbering_info(paragraph):
                if _remove_paragraph_numbering(paragraph):
                    numbering_removed += 1
            continue
        labels_seen += 1
        separator = _LABEL_SEPARATORS.get(label.level.suffix, "\t")
        if _prepend_paragraph_text(paragraph, label.text, separator=separator):
            labels_prepended += 1
        # 去掉自动编号后段落退回样式的缩进，编号原来「符号在 360、正文在 720」的
        # 版式就没了，原文和译文各自对不齐（法文合同 314 段）。把这一级的缩进写到
        # 段落上（段落自己写了的项照旧优先），编号后面照 w:suff 跟 Tab，正文落在
        # 悬挂缩进处，和原来一样。
        _materialize_numbering_indent(paragraph, label.level)
        if _remove_paragraph_numbering(paragraph):
            numbering_removed += 1
    return WordNumberingNormalizationStats(
        labels_seen=labels_seen,
        labels_prepended=labels_prepended,
        numbering_removed=numbering_removed,
    )


_LABEL_SEPARATORS = {"tab": "\t", "space": " ", "nothing": ""}


def _numbering_flatten_ids(doc, paragraphs: list[Paragraph], protected_paragraph_ids) -> set[int]:
    from core.word_numbering import lists_to_flatten

    return lists_to_flatten(doc, paragraphs, protected_paragraph_ids)


def _prepare_kept_numbering(doc, *, protected_elements, templates, target_lang: str, translation_only: bool):
    from core.word_numbering import prepare_bilingual_numbering, prepare_translation_only_numbering

    prepare = prepare_translation_only_numbering if translation_only else prepare_bilingual_numbering
    return prepare(doc, protected_elements=protected_elements, templates=templates, target_lang=target_lang)


def translate_numbering_formats(doc, front_matter: WordFrontMatterBoundary, templates, *, target_lang: str) -> None:
    """只输出译文：编号格式里的字（「第%1条」）换成译好的；受保护的前置内容用到的列表不动。"""
    paragraphs, tables = list(doc.paragraphs), list(doc.tables)
    protected = {paragraphs[index]._p for index in front_matter.protected_paragraph_indices}
    for index in front_matter.protected_table_indices:
        protected.update(tables[index]._tbl.iter(qn("w:p")))
    _prepare_kept_numbering(
        doc, protected_elements=protected, templates=templates, target_lang=target_lang, translation_only=True
    )


def _materialize_numbering_indent(paragraph: Paragraph, level: NumberingLevelDefinition) -> None:
    if not level.indent:
        return
    p_pr = paragraph._p.get_or_add_pPr()
    current = p_pr.find(qn("w:ind"))
    ind = OxmlElement("w:ind")
    for key, value in level.indent:
        ind.set(key, value)
    if current is not None:
        current_attrs = dict(current.attrib)
        # 段落自己写了首行或悬挂，编号那一级的另一种就不能留（两者互斥）。
        if _indent_has_authoritative_first_line(current_attrs):
            _remove_indent_attrs(ind, ("w:hanging", "w:hangingChars"))
        if _indent_has_hanging(current_attrs):
            _remove_indent_attrs(ind, ("w:firstLine", "w:firstLineChars"))
        for key, value in current_attrs.items():
            ind.set(key, value)
        p_pr.remove(current)
    p_pr.append(ind)
    _sort_paragraph_properties(p_pr)


def _prepend_paragraph_text(paragraph: Paragraph, label: str, *, separator: str = " ") -> bool:
    source = _paragraph_source_text(paragraph)
    if not source or _has_visible_numbering_prefix(source) or _text_starts_with_label(source, label):
        return False

    prefix = f"{label}{separator}"
    runs = _paragraph_content_runs(paragraph)
    if not runs:
        paragraph.add_run(prefix + source)
        return True
    first_run = runs[0]
    part = paragraph.part if paragraph._parent is not None else None
    position = label_position(paragraph._p, first_run._r, part)
    # 编号也不属于原文那截书写方向，写在记号前面
    direction = leading_direction_mark(first_run._r if position is None else position)
    position = position if direction is None else direction
    if position is not None:
        # 段落以行内内容控件开头：编号写在控件外面，控件里的字不变，存盘时才套得回去。
        label_run = deepcopy(first_run._r) if first_run._r.getparent() is paragraph._p else OxmlElement("w:r")
        position.addprevious(label_run)
        Run(label_run, paragraph).text = prefix
        return True
    if first_run._r.getparent() is paragraph._p:
        first_run.text = prefix + first_run.text.lstrip()
        return True
    # 段落以超链接开头：编号标签写进 paragraph.runs[0] 会落到超链接之后，序号掉进
    # 段落中间；直接 add_run 又会追加到末尾。必须在超链接之前插入一个新的普通 run。
    # 编号标签不属于任何一段书签，别让书签把标签拽进段落中间。
    label_run = _paragraph_text_anchor_run(paragraph, runs, respect_bookmarks=False)
    label_run.text = prefix
    return True


def _remove_paragraph_numbering(paragraph: Paragraph) -> bool:
    p_pr = paragraph._p.get_or_add_pPr()
    num_pr = p_pr.find(qn("w:numPr"))
    if num_pr is not None:
        p_pr.remove(num_pr)
    suppress_num_pr = OxmlElement("w:numPr")
    suppress_num_id = OxmlElement("w:numId")
    suppress_num_id.set(qn("w:val"), "0")
    suppress_num_pr.append(suppress_num_id)
    p_pr.append(suppress_num_pr)
    _sort_paragraph_properties(p_pr)
    return True


def _text_starts_with_label(text: str, label: str) -> bool:
    cleaned_text = str(text or "").strip()
    cleaned_label = str(label or "").strip()
    if not cleaned_text or not cleaned_label:
        return False
    return _text_starts_with_exact_label(cleaned_text, cleaned_label)


def _has_visible_numbering_prefix(text: str) -> bool:
    cleaned = str(text or "").strip()
    if not cleaned:
        return False
    if _BULLET_PREFIX_RE.match(cleaned):
        return True
    if _CHINESE_NUMBERING_PREFIX_RE.match(cleaned):
        return True
    if _CHINESE_LIST_PREFIX_RE.match(cleaned):
        return True
    if _ARABIC_LIST_PREFIX_RE.match(cleaned):
        return True
    if _ALPHA_LIST_PREFIX_RE.match(cleaned):
        return True

    decimal_match = _ARABIC_DECIMAL_PREFIX_RE.match(cleaned)
    if decimal_match is None:
        return False
    remainder = decimal_match.group(2)
    if not remainder:
        return True
    next_char = remainder[0]
    if next_char.isascii() and (next_char.isalpha() or next_char in {"%", "#"}):
        return False
    return True


def _text_starts_with_exact_label(text: str, label: str) -> bool:
    if not text.startswith(label):
        return False
    remainder = text[len(label) :]
    if not remainder:
        return True
    if label.startswith("第") and re.search(r"[章节篇]$", label):
        return True
    return _is_numbering_boundary(remainder[0])


def _is_numbering_boundary(char: str) -> bool:
    return char.isspace() or char in {
        ".",
        "．",
        "、",
        "，",
        ",",
        ":",
        "：",
        ")",
        "）",
        "-",
        "－",
        "—",
        "·",
    }


def existing_translation_labels(paragraphs: list[Paragraph]) -> list[list[str]]:
    """见 core/word_numbering.py 的同名函数。"""
    from core import word_numbering

    return word_numbering.existing_translation_labels(paragraphs)


def _insert_translation_paragraph_after(
    paragraph: Paragraph,
    text: str,
    *,
    target_lang: str,
) -> Paragraph:
    new_p = OxmlElement("w:p")
    paragraph._p.addnext(new_p)
    new_para = Paragraph(new_p, paragraph._parent)
    _copy_translation_paragraph_shape(paragraph, new_para, target_lang=target_lang)
    _remove_paragraph_numbering(new_para)
    # 原文保留了自动编号（双语影子级别）：译文段跟着编号，第 5 级及以下写上号。
    from core.word_numbering import apply_translation_numbering

    text = apply_translation_numbering(paragraph, new_para, text)
    _align_unlabelled_translation(paragraph, new_para, text)
    run = new_para.add_run(text)
    _copy_run_shape(paragraph, run, target_lang=target_lang)
    return new_para


_LEADING_LABEL_RE = re.compile(r"^\s*([^\s\t]{1,12})\t")


def _align_unlabelled_translation(source: Paragraph, translation: Paragraph, text: str) -> None:
    """原文是「编号<Tab>正文」的悬挂缩进段、译文开头没有这个编号时，译文去掉悬挂，
    整段对齐原文的正文那一列。不去掉的话译文第一行缩回到编号的位置，和原文正文错开。"""
    match = _LEADING_LABEL_RE.match(_paragraph_raw_text(source))
    if match is None or not (text or "").strip():
        return
    if (text or "").lstrip().startswith(match.group(1)):
        return
    p_pr = translation._p.pPr
    ind = p_pr.find(qn("w:ind")) if p_pr is not None else None
    if ind is not None and _indent_has_hanging(dict(ind.attrib)):
        _remove_indent_attrs(ind, ("w:hanging", "w:hangingChars"))


def _append_translation_to_cell(
    cell: _Cell,
    text: str,
    *,
    target_lang: str,
) -> Paragraph:
    source_para = _last_non_empty_paragraph(cell.paragraphs)
    text_paragraphs = _cell_text_paragraphs(cell)
    new_para = cell.add_paragraph()
    if source_para is not None:
        _copy_translation_paragraph_shape(source_para, new_para, target_lang=target_lang)
        _remove_paragraph_numbering(new_para)
        # 原文保留了自动编号：格子里只有一段就让译文段跟着编号；几段的话整格译文是
        # 一段多行文字，行数对得上就在各行前写上号。
        from core.word_numbering import apply_translation_numbering, cell_translation_with_labels

        if len(text_paragraphs) == 1:
            text = apply_translation_numbering(text_paragraphs[0], new_para, text)
        else:
            text = cell_translation_with_labels(text_paragraphs, text)
    run = new_para.add_run(text)
    if source_para is not None:
        _copy_run_shape(source_para, run, target_lang=target_lang)
    else:
        _set_latin_run_font(run, target_lang=target_lang)
    return new_para


def _copy_math_to_translation(sources: list[Paragraph], translation: Paragraph) -> None:
    """双语版式按整段写法新插的译文段：原文段里的公式复制一份过来。

    公式（OMML）和 w:r 平级，``paragraph.text`` 读不到，整段写法的译文里就没有它；不补的话
    译文段里的公式整个不见了（反馈 #18）。能按占位符放回句中原处的走 word_inline_marks，
    这里是放不回时的保底：排在第一段文字之前的放在译文前面，其余接在译文后面。"""
    lead: list = []
    trail: list = []
    for index, source in enumerate(sources):
        seen_text = index > 0
        for child in source._p:
            if child.tag in MATH_TAGS:
                (trail if seen_text else lead).append(deepcopy(child))
            elif not seen_text and any((node.text or "").strip() for node in child.iter(qn("w:t"))):
                seen_text = True
    if not lead and not trail:
        return
    element = translation._p
    first_run = next((child for child in element if child.tag in (qn("w:r"), qn("w:hyperlink"))), None)
    for node in lead:
        if first_run is not None:
            first_run.addprevious(node)
        else:
            element.append(node)
    for node in trail:
        element.append(node)


def _layout_tags_to_keep(text: str) -> frozenset:
    """这段译文里没有的版式节点才需要原样留住。

    run 里除 w:t 之外还承载版式的节点就三个：w:tab（制表位）、w:br / w:cr（软换行）。
    ``paragraph.text`` 会把 w:tab 读成 ``\\t``、w:br 读成 ``\\n``，所以模型看得到它们，
    有时也会照样还回来。还回来了就交给 ``Run.text`` setter 自己生成，原节点再挂一遍
    就成了两个制表位；没还回来才轮到这里兜底。
    """
    tags = []
    if "\t" not in text:
        tags.append(qn("w:tab"))
    if "\n" not in text and "\r" not in text:
        tags.append(qn("w:br"))
        tags.append(qn("w:cr"))
    return frozenset(tags)


# run 里挂着的非文字内容：图片、文本框（新版 DrawingML 与 VML 备份）、嵌入对象、
# 脚注/尾注/批注的引用标记。``paragraph.text`` 读不到它们，模型也就还不回来；
# 「仅显示译文」改写整段时若跟着 w:t 一起扫掉，文本框、图片和脚注编号就从文档里
# 无声消失了。不管译文写成什么样都原样留在原位。
_EMBEDDED_RUN_CONTENT_TAGS = frozenset(
    {
        qn("w:drawing"),
        qn("w:pict"),
        qn("w:object"),
        qn("w:ptab"),
        qn("w:sym"),  # 「插入 → 符号」写的 ☑、≥、Ω：原文文字里没有它，模型还不回来
        qn("w:footnoteReference"),
        qn("w:endnoteReference"),
        qn("w:footnoteRef"),
        qn("w:endnoteRef"),
        qn("w:commentReference"),
        qn("w:ruby"),
        "{http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent",
    }
)


_NOTE_MARK_TAGS = (
    qn("w:footnoteRef"),
    qn("w:endnoteRef"),
    qn("w:footnoteReference"),
    qn("w:endnoteReference"),
)


def _set_run_text_keeping_layout(run, text: str, keep_tags: frozenset) -> None:
    """改写 run 的文字，同时把指定的版式节点留在原位。

    ``Run.text = ...`` 先 ``clear_content()`` 把 run 里的一切扫空，w:tab / w:br 一起
    陪葬。Word 默认的三段式页眉是「左标题 <w:tab/> 右章号」，制表位一没，整行塌成左
    对齐，右侧章号不再靠右——治页眉跑版的路上再带出一种跑版。这里先把要保住的节点摘
    下来，写完文字按原来的前后位置挂回去。``_EMBEDDED_RUN_CONTENT_TAGS`` 里的节点
    无条件保留。
    """
    element = run._r
    leading: list = []
    trailing: list = []
    seen_text = False
    for child in element.iterchildren():
        if child.tag == qn("w:t"):
            seen_text = True
            continue
        if child.tag not in keep_tags and child.tag not in _EMBEDDED_RUN_CONTENT_TAGS:
            continue
        (trailing if seen_text else leading).append(child)

    run.text = text
    if not leading and not trailing:
        return
    # rPr 必须留在 run 的第一位，前置节点从它后面开始插。
    insert_at = 1 if element.find(qn("w:rPr")) is not None else 0
    for offset, node in enumerate(leading):
        element.insert(insert_at + offset, node)
    for node in trailing:
        element.append(node)


def _replace_paragraph_text(
    paragraph: Paragraph,
    text: str,
    *,
    target_lang: str,
) -> None:
    runs = _paragraph_content_runs(paragraph)
    if not runs:
        run = paragraph.add_run(text)
        _set_latin_run_font(run, target_lang=target_lang)
        return

    # 用域写的链接（core/markup_links.py）和域一样要留着：能在译文里找到它的字（网址、邮箱）就原地切开
    links = [link for link in paragraph._p.iterchildren(qn("w:hyperlink")) if is_from_field(link)]
    if links and (len(links) > 1 or _chunks_around_fields(paragraph, text) is not None):
        if _replace_paragraph_text_around_fields(paragraph, text, target_lang=target_lang):
            return

    drop_direction_marks(paragraph._p)
    keep_tags = _layout_tags_to_keep(text)
    if len(links) > 1:
        # 几个链接紧挨着、没有别的字：译文写在前面，链接都留着
        new_r = OxmlElement("w:r")
        links[0].addprevious(new_r)
        _set_run_text_keeping_layout(Run(new_r, paragraph), text, keep_tags)
        _set_latin_run_font(Run(new_r, paragraph), target_lang=target_lang)
        return
    if links:
        # 句子里只有一个链接、又找不到它对应译文的哪几个字：整句写进链接，链接照样能点
        anchor = next(run for run in runs if run._r.getparent() is links[0] and run.text.strip())
    else:
        anchor = _paragraph_text_anchor_run(paragraph, runs)
        _adopt_dominant_run_shape(anchor, runs)
    _set_run_text_keeping_layout(anchor, text, keep_tags)
    _set_latin_run_font(anchor, target_lang=target_lang)
    for run in runs:
        if run._r is anchor._r:
            continue
        _set_run_text_keeping_layout(run, "", keep_tags)
    _drop_emptied_hyperlinks(paragraph)


def _adopt_dominant_run_shape(anchor, runs: list) -> None:
    """整段译文写进第一个 run，就沿用第一个 run 的格式。段首只是一个加粗的小标签
    （「Abstract —」「Note:」）时，整段译文都会变成加粗。第一个 run 的字数不到全段
    一半时，改用覆盖字数最多的那种格式。

    按格式累计字数，不是挑最长的一个 run：PDF 转来的段落一行一个 run，加粗的首行
    往往是最长的一行，正文却分在后面几行里。超链接里的 run 不算，免得整段译文
    套上链接样式（蓝色下划线）而链接本身已经没了。

    换格式只看「锚点占不占多数」，管不到锚点身上的局部字符格式：正文全在超链接里
    时没有可参照的正文 run，按格式分组「最长」的又常常就是锚点自己。所以上标脚注号、
    标红的强调字另外按字数判一遍（见 ``_drop_stray_run_emphasis``），不跟着这条
    门槛一起放行。"""
    lengths = [(len(run.text or ""), run) for run in runs]
    total = sum(length for length, _run in lengths)
    if total == 0:
        return
    anchor_len = next((length for length, run in lengths if run._r is anchor._r), 0)
    if anchor_len * 2 < total:
        _adopt_dominant_run_look(anchor, lengths)
    _drop_stray_run_emphasis(anchor, lengths)


def _run_look(run) -> bytes:
    rpr = run._r.find(qn("w:rPr"))
    return b"" if rpr is None else etree.tostring(rpr)


def _adopt_dominant_run_look(anchor, lengths: list) -> None:
    """换成覆盖字数最多的那种格式（同上，超链接里的 run 不算）。"""
    by_look: dict[bytes, list] = {}
    for length, run in lengths:
        if length and run._r.getparent().tag != qn("w:hyperlink"):
            entry = by_look.setdefault(_run_look(run), [0, run])
            entry[0] += length
    if not by_look:
        return
    _count, dominant = max(by_look.values(), key=lambda item: item[0])
    if dominant._r is anchor._r or _run_look(dominant) == _run_look(anchor):
        return
    source = dominant._r.find(qn("w:rPr"))
    current = anchor._r.find(qn("w:rPr"))
    if current is not None:
        anchor._r.remove(current)
    if source is not None:
        anchor._r.insert(0, deepcopy(source))


# 只属于个别字、铺满整句译文就很扎眼的字符格式：上标/下标（段首的脚注号、角标）
# 和颜色、高亮（标红的强调字）。整段译文写进一个 run 时，这几种跟着锚点走代价最大。
_LOCAL_EMPHASIS_TAGS = (
    qn("w:vertAlign"),
    qn("w:color"),
    qn("w:highlight"),
)


def _drop_stray_run_emphasis(anchor, lengths: list) -> None:
    """别让只属于个别字的局部字符格式，跟着锚点铺满整句译文。

    上标脚注号、标红的强调字常常只是段首一个两三个字的 run，换主体格式治不到它：
    整段文字都在超链接里时压根没有可参照的正文 run，按格式分组「最长」的又常常就是
    锚点自己。这里按字数算每种局部格式盖住了全段多少，不到一半就从锚点上摘掉；整段
    本来就是这个格式（全段标红、全段上标）时照旧留着。
    """
    total = sum(length for length, _run in lengths)
    r_pr = anchor._r.find(qn("w:rPr"))
    if total == 0 or r_pr is None:
        return
    for tag in _LOCAL_EMPHASIS_TAGS:
        node = r_pr.find(tag)
        if node is None:
            continue
        value = node.get(qn("w:val"))
        covered = 0
        for length, run in lengths:
            other = run._r.find(qn("w:rPr"))
            same = None if other is None else other.find(tag)
            if same is not None and same.get(qn("w:val")) == value:
                covered += length
        if covered * 2 < total:
            r_pr.remove(node)


def _replace_paragraph_text_around_fields(
    paragraph: Paragraph,
    text: str,
    *,
    target_lang: str,
) -> bool:
    """段落里带域时，只把作者自己敲的文字换成译文，域整段留在原位。

    ``_replace_paragraph_text`` 会把非锚点 run 一律清空，域的 begin/instrText/end 也
    在其中——章号（STYLEREF）、题注编号（SEQ）就此变成一次性的死文本。含域段落一律
    退回「在原段后面插一整行译文」的话，页眉和正文各有各的代价：页眉高度由节边距
    定死，原文整行留着、后面再接一整行译文，不是把版心顶下去就是被裁掉半行；正文
    则是原文整段照留、译文另起一段，读者看到的是"原文+译文"堆在一起，与 replace
    模式承诺的"译文顶替原文"不符。页眉、正文调这个函数走的是同一份保护：超链接、
    制表位、软换行都不因为段落里有域就被牺牲掉。

    这里按域把段落切成若干段作者文字，再把译文按域当前缓存的结果切成同样多块，一块
    对一段地写回去。译文里找不到域结果时不猜位置：整句译文写进第一处作者文字，其余
    作者文字清空，域仍旧保留——重复一个章号远好过重复一整行。

    返回 True 表示已经改写；False 表示这段没有可替换的作者文字（整段都是域，或域的
    begin/end 不配平，或域被包在超链接内部读不准边界），调用方按原路退回追加。
    """
    replacement = str(text or "")
    groups = _paragraph_author_run_groups(paragraph)
    if groups is None:
        return False
    run_groups = [runs for runs, _field_text in groups]
    if not any(run_groups):
        return False

    chunks = _chunks_around_fields(paragraph, replacement)
    if chunks is None:
        chunks = ["" for _ in run_groups]
        first_index = next(index for index, runs in enumerate(run_groups) if runs)
        chunks[first_index] = replacement

    drop_direction_marks(paragraph._p)
    keep_tags = _layout_tags_to_keep(replacement)
    # 局部字符格式按整段作者文字的合计字数判定：域把段落切成几截，段首那个上标脚注号
    # 仍是全段里的一小截（审计中-23），只拿自己那一截当分母会把它当成「这一截本来就
    # 是这个格式」。域的结果由 Word 自己刷新，不算作者文字，不参与分母。
    paragraph_lengths = [
        (len(run.text or ""), run) for runs in run_groups for run in runs
    ]
    for runs, chunk in zip(run_groups, chunks):
        if not runs:
            continue
        # 这一组的首个 run 可能在超链接里，直接写进去整段译文就成了指向原 URL 的可点击
        # 链接（_paragraph_text_anchor_run 的注释说的就是这件事）。这一组没字要写时也
        # 不必新建锚点，清空了事。
        anchor = _paragraph_text_anchor_run(paragraph, runs) if chunk else None
        if anchor is not None:
            _drop_stray_run_emphasis(anchor, paragraph_lengths)
            _set_run_text_keeping_layout(anchor, chunk, keep_tags)
            _set_latin_run_font(anchor, target_lang=target_lang)
        for run in runs:
            if anchor is not None and run._r is anchor._r:
                continue
            _set_run_text_keeping_layout(run, "", keep_tags)
    _drop_emptied_hyperlinks(paragraph)
    return True


def _chunks_around_fields(paragraph: Paragraph, text: str) -> list[str] | None:
    """译文按域切成的几块，和每段作者文字一一对应；对不上返回 ``None``。"""
    groups = _paragraph_author_run_groups(paragraph)
    if groups is None:
        return None
    chunks = _split_translation_around_fields(text, [field_text for _runs, field_text in groups[:-1]])
    if chunks is not None and any(chunk and not runs for chunk, (runs, _text) in zip(chunks, groups)):
        return None
    return chunks


def _paragraph_author_run_groups(
    paragraph: Paragraph,
) -> list[tuple[list, str]] | None:
    """按域把段落切开：每一项是「这一段作者文字的 run 列表」+「紧随其后那个域的结果」。

    最后一项是末尾那段作者文字，没有跟随的域，结果为空串。域的 begin/end 不配平时
    返回 ``None``——读不准就不改，交回去走追加，宁可版式难看也不能把域搅坏。

    超链接内部自己带着域（返回目录、REF/PAGEREF 交叉引用）也一样交回追加：
    ``_iter_paragraph_content_nodes`` 把链接内的 run 摊平成顶层节点，可
    ``_paragraph_text_anchor_run`` 的插入点是整个 ``w:hyperlink`` **之前**——域之后那
    一组文字会被搬到域前面，「前缀 3 尾巴」写出来成了「Prefixe  queue3」。要真支持得把
    锚点插进链接内部再单独提到段落级，改动大、场景少，不如按同一条纪律退回去。
    """
    for hyperlink in paragraph._p.iterchildren(qn("w:hyperlink")):
        if _element_has_field_machinery(hyperlink):
            return None

    groups: list[tuple[list, str]] = []
    author_runs: list = []
    field_parts: list[str] | None = None
    code = ""
    depth = 0

    for node in _iter_paragraph_content_nodes(paragraph):
        if node.tag in (qn("w:fldSimple"), qn("w:hyperlink")):
            # 自闭合域整棵子树都是域结果，作者一个字也没参与。
            text = _element_visible_text(node)
            if field_parts is not None:
                field_parts.append(text)
            else:
                groups.append((author_runs, text))
                author_runs = []
            continue

        begins = 0
        ends = 0
        for field_char in node.iter(qn("w:fldChar")):
            char_type = field_char.get(qn("w:fldCharType"))
            if char_type == "begin":
                begins += 1
            elif char_type == "end":
                ends += 1
        is_field_machinery = (
            begins > 0 or ends > 0 or node.find(qn("w:instrText")) is not None
        )
        if field_parts is None and not is_field_machinery:
            author_runs.append(Run(node, paragraph))
            continue

        if field_parts is None:
            field_parts, code = [], ""
        field_parts.append(_element_visible_text(node))
        depth = depth + begins - ends
        if depth < 0:
            return None
        code += "".join(part.text or "" for part in node.iter(qn("w:instrText")))
        if depth == 0:
            if not _INDEX_ENTRY_RE.match(code):  # 索引项不显示，不把句子切开
                groups.append((author_runs, "".join(field_parts)))
                author_runs = []
            field_parts = None

    if depth != 0 or field_parts is not None:
        # begin/end 不配平：后面哪些字属于域已经说不清了。
        return None
    groups.append((author_runs, ""))
    return groups


def _iter_paragraph_content_nodes(paragraph: Paragraph):
    """段落里承载可见内容的顶层节点：``w:r`` 与 ``w:fldSimple``，含超链接内部的；由域换来的超链接算一个整体。"""
    for child in paragraph._p.iterchildren():
        if child.tag in (qn("w:r"), qn("w:fldSimple")) or (child.tag == qn("w:hyperlink") and is_from_field(child)):
            yield child
        elif child.tag == qn("w:hyperlink"):
            for nested in child.iterchildren():
                if nested.tag in (qn("w:r"), qn("w:fldSimple")):
                    yield nested


def _element_visible_text(element) -> str:
    return "".join(node.text or "" for node in element.iter(qn("w:t")))


def _element_has_field_machinery(element) -> bool:
    """这棵子树里有没有域：域三件套的 ``w:fldChar`` / ``w:instrText``，或自闭合的域。"""
    for tag in (qn("w:fldChar"), qn("w:instrText"), qn("w:fldSimple")):
        if next(element.iter(tag), None) is not None:
            return True
    return False


def _split_translation_around_fields(
    text: str,
    field_texts: list[str],
) -> list[str] | None:
    """按域结果把译文切成 len(field_texts)+1 块；认不准位置就返回 ``None``。

    域结果（章号、题注号）在原文里怎么显示，模型给的整行译文里通常照抄一遍——顺着
    找到它，译文就能原地切开，域夹在中间继续生效。空结果或找不到都算对不上。

    难在域结果常常只是一两位数字，而工程文档的页眉里几乎一定还有个年份：页眉
    「施工组织设计 2023 第 3 章」的 STYLEREF 结果就是 ``3``，译文
    ``Plan 2023 Chapitre 3`` 里最先出现的 ``3`` 是年份的末位。按第一处出现去切，域就
    被种进了 2023 中间——刚翻完渲染一模一样，用户按 F9 或章号变动触发刷新之后，年份
    被章号改写成 2024，真正的章号反倒成了死文本，而且全程无声。所以这里改成「唯一且
    成边界才切」：纯数字的域结果不许贴着别的数字算命中，过滤完仍有歧义就整段返回
    ``None``，交回上层兜底——兜底会多出一个看得见的重复章号，用户自己就能删掉。
    """
    chunks: list[str] = []
    rest = text
    for field_text in field_texts:
        marker = str(field_text or "").strip()
        if not marker:
            return None
        index = _locate_unique_field_result(rest, marker)
        if index is None:
            return None
        chunks.append(rest[:index])
        rest = rest[index + len(marker) :]
    chunks.append(rest)
    return chunks


def _locate_unique_field_result(text: str, marker: str) -> int | None:
    """``marker`` 在 ``text`` 里唯一且成边界的出现位置；有歧义就返回 ``None``。"""
    positions: list[int] = []
    index = text.find(marker)
    while index >= 0:
        positions.append(index)
        index = text.find(marker, index + 1)

    if marker.isdigit():
        end = len(marker)
        positions = [
            pos
            for pos in positions
            if not (pos > 0 and text[pos - 1].isdigit())
            and not (
                pos + end < len(text) and text[pos + end].isdigit()
            )
        ]

    if len(positions) != 1:
        return None
    return positions[0]


def cell_line_groups(lines: list[str], sources: list[str]) -> list[str] | None:
    """把译文各行分给单元格里的各段原文：一段一行；段内有软换行（原文一段占几行）的，
    按原文每段的行数分，分到同一段的几行仍用换行连着（写回时是段内换行）。

    模型多给的空行不算一行。行数怎么分都对不上时返回 None。
    """
    candidates = [lines]
    kept = [line for line in lines if line.strip()]
    if len(kept) != len(lines):
        candidates.append(kept)
    sizes = [source.count("\n") + 1 for source in sources]
    for candidate in candidates:
        if len(candidate) == len(sources):
            return list(candidate)
        if sum(sizes) == len(candidate):
            groups: list[str] = []
            start = 0
            for size in sizes:
                groups.append("\n".join(candidate[start:start + size]))
                start += size
            return groups
    return None


def _replace_cell_text(cell: _Cell, text: str, *, target_lang: str, keep_source: bool = True) -> bool:
    """逐段改写单元格文本，保留嵌套表格、多段落与段落内的局部格式。

    ``cell.text = ...`` 会把整个 ``w:tc`` 清空、只留下一个纯文本段落：单元格里的
    嵌套表格、其余段落、局部加粗全部被压平，而这只是"把原文换成译文"而已。单元格
    原文本身就是各直接子段落的文本用换行拼起来的（见 ``_cell_source_text``），所以
    译文也按换行拆回去、一段对一段地写。

    返回 True 表示逐段替换完成；False 表示译文行数与源文段数对不上、走了保底
    路径：源文段全部原样保留，译文整体追加到单元格末尾，调用方据此在报告里留痕。
    """
    paragraphs = [
        paragraph
        for paragraph in _iter_cell_direct_paragraphs(cell)
        if _paragraph_source_text(paragraph)
    ]
    if not paragraphs:
        target = next(iter(_iter_cell_direct_paragraphs(cell)), None) or cell.add_paragraph()
        _replace_paragraph_text(target, text, target_lang=target_lang)
        return True

    groups = cell_line_groups(
        str(text or "").split("\n"),
        [_paragraph_source_text(paragraph) for paragraph in paragraphs],
    )
    if groups is not None:
        for paragraph, group in zip(paragraphs, groups):
            _replace_cell_paragraph_text(paragraph, group, target_lang=target_lang)
        return True

    # 行数对不上（模型合并、拆分或干脆丢了行）时不再猜哪一行对应哪一段，也不能清空
    # 源文段：行数不齐正说明译文未必覆盖了每一段，把没对上的原文抹掉，漏译的内容就
    # 从文档里无声消失了。改为整格保留原文、译文按双语版式追加在末尾，交人工核对。
    # 只有复查确认译文意思完整（keep_source=False）时才整格换成译文。
    if keep_source:
        _append_translation_to_cell(cell, text, target_lang=target_lang)
    else:
        _replace_cell_text_whole(paragraphs, [line for line in str(text or "").split("\n") if line.strip()],
                                 target_lang=target_lang)
    return False


def _replace_cell_paragraph_text(paragraph: Paragraph, text: str, *, target_lang: str) -> None:
    """单元格里的一段换成译文。带域的（=SUM 公式、复选框、交叉引用）和正文同一写法：只换域外面的
    字，域留在原位；边界读不准时译文另起一段。"""
    if not _paragraph_has_field(paragraph):
        _replace_paragraph_text(paragraph, text, target_lang=target_lang)
    elif not _replace_paragraph_text_around_fields(paragraph, text, target_lang=target_lang) and text:
        _insert_translation_paragraph_after(paragraph, text, target_lang=target_lang)


def _replace_cell_text_whole(paragraphs: list[Paragraph], lines: list[str], *, target_lang: str) -> None:
    """行数对不上、但意思一致的译文整格写回：前面几段一段一行，多出来的行都放进最后一段
    （段内换行）；行比段少时，多出来的段只清掉文字，清空后什么都不剩的段删掉。"""
    if not lines:
        return
    count = min(len(paragraphs), len(lines))
    for index, paragraph in enumerate(paragraphs[:count]):
        line = "\n".join(lines[index:]) if index == count - 1 else lines[index]
        _replace_cell_paragraph_text(paragraph, line, target_lang=target_lang)
    for paragraph in paragraphs[count:]:
        _replace_cell_paragraph_text(paragraph, "", target_lang=target_lang)
        element = paragraph._p
        if _is_removable_empty_paragraph_element(element) and element.getparent() is not None:
            element.getparent().remove(element)


def _trim_trailing_empty_body_paragraphs(doc) -> None:
    body = doc._body._element
    children = list(body)
    last_content_index = len(children) - 1
    if last_content_index >= 0 and children[last_content_index].tag == qn("w:sectPr"):
        last_content_index -= 1

    while last_content_index >= 0:
        element = children[last_content_index]
        if element.tag != qn("w:p") or not _is_removable_empty_paragraph_element(element):
            break
        body.remove(element)
        children.pop(last_content_index)
        last_content_index -= 1


def _is_removable_empty_paragraph_element(paragraph_element) -> bool:
    """这个段落除了段落标记以外，是不是真的一无所有。

    修订（订正）里被删掉的文字存在 ``w:delText`` 里、包在 ``w:del`` 中，不是 ``w:t``：
    只按 ``w:t`` 判空的话，文末一段「整段被删除」的修订看上去就是个空段，一删了之，
    修订记录跟着没了——用户在 Word 里点「拒绝所有修订」也拿不回那段原文。移动修订
    （``w:moveFrom``/``w:moveTo``）同理，被删掉的域指令码走的是 ``w:delInstrText``。
    """
    for tag in (
        "t",
        "noBreakHyphen",
        "sym",
        "tab",
        "br",
        "drawing",
        "pict",
        "object",
        "fldChar",
        "instrText",
        "sectPr",
        "bookmarkStart",
        "bookmarkEnd",
        "commentRangeStart",
        "commentRangeEnd",
        "del",
        "delText",
        "delInstrText",
        "moveFrom",
        "moveTo",
    ):
        if paragraph_element.findall(f".//{qn(f'w:{tag}')}"):
            return False
    # 公式（OMML）里的文字是 m:t 不是 w:t，文末单独一行的公式不能当空段删掉
    return next(paragraph_element.iter(*MATH_TAGS), None) is None


def _last_non_empty_paragraph(paragraphs: list[Paragraph]) -> Paragraph | None:
    for paragraph in reversed(paragraphs):
        if paragraph.text.strip():
            return paragraph
    return paragraphs[-1] if paragraphs else None


def _copy_translation_paragraph_shape(
    source: Paragraph,
    target: Paragraph,
    *,
    target_lang: str,
) -> None:
    target_p_pr = getattr(target._p, "pPr", None)
    if target_p_pr is not None:
        target._p.remove(target_p_pr)

    copied_p_pr = _build_translation_paragraph_properties(source)
    if _is_heading_style(source):
        p_style = copied_p_pr.find(qn("w:pStyle"))
        if p_style is not None:
            copied_p_pr.remove(p_style)
    _strip_translation_flow_controls(source, copied_p_pr)
    # A list bullet can be represented by a paragraph-level run property using a
    # symbol font (usually Wingdings).  That property is correct for the source
    # bullet, but the new bilingual paragraph has no bullet and would otherwise
    # render its numbers and Latin text as glyphs from that symbol font.
    _strip_symbol_fonts_from_paragraph_properties(copied_p_pr)
    if not is_chinese_lang(target_lang):
        _materialize_character_first_line_indent(source, copied_p_pr)
    _sort_paragraph_properties(copied_p_pr)
    target._p.insert(0, copied_p_pr)


def _build_translation_paragraph_properties(source: Paragraph):
    p_pr = OxmlElement("w:pPr")
    for style in _paragraph_style_chain(source):
        style_p_pr = getattr(style.element, "pPr", None)
        if style_p_pr is not None:
            _merge_paragraph_properties(p_pr, style_p_pr)

    source_p_pr = getattr(source._p, "pPr", None)
    if source_p_pr is not None:
        _merge_paragraph_properties(p_pr, source_p_pr)
    return p_pr


def _paragraph_style_chain(paragraph: Paragraph) -> list:
    try:
        style = paragraph.style
    except Exception:
        return []
    chain = []
    seen: set[str] = set()
    while style is not None:
        style_id = str(getattr(style, "style_id", id(style)))
        if style_id in seen:
            break
        seen.add(style_id)
        chain.append(style)
        style = getattr(style, "base_style", None)
    chain.reverse()
    return chain


def _merge_paragraph_properties(target_p_pr, source_p_pr) -> None:
    for child in list(source_p_pr):
        if child.tag == qn("w:ind"):
            _merge_indentation(target_p_pr, child)
            continue
        existing = target_p_pr.find(child.tag)
        if existing is not None:
            target_p_pr.remove(existing)
        target_p_pr.append(deepcopy(child))


def _merge_indentation(target_p_pr, source_ind) -> None:
    target_ind = target_p_pr.find(qn("w:ind"))
    if target_ind is None:
        target_ind = OxmlElement("w:ind")
        target_p_pr.append(target_ind)

    source_attrs = dict(source_ind.attrib)
    if source_attrs.get(qn("w:firstLineChars")) == "0":
        _remove_indent_attrs(
            target_ind,
            ("w:firstLine", "w:firstLineChars", "w:hanging", "w:hangingChars"),
        )
    elif _indent_has_hanging(source_attrs):
        _remove_indent_attrs(target_ind, ("w:firstLine", "w:firstLineChars"))
    elif _indent_has_authoritative_first_line(source_attrs):
        _remove_indent_attrs(target_ind, ("w:hanging", "w:hangingChars"))
        if source_attrs.get(qn("w:firstLine")) not in {None, "0"}:
            _remove_indent_attrs(target_ind, ("w:firstLineChars",))

    for key, value in source_attrs.items():
        target_ind.set(key, value)


def _indent_has_hanging(attrs: dict) -> bool:
    return any(attrs.get(qn(attr)) is not None for attr in ("w:hanging", "w:hangingChars"))


def _indent_has_authoritative_first_line(attrs: dict) -> bool:
    return any(attrs.get(qn(attr)) is not None for attr in ("w:firstLine", "w:firstLineChars"))


def _remove_indent_attrs(ind, attrs: tuple[str, ...]) -> None:
    for attr in attrs:
        key = qn(attr)
        if key in ind.attrib:
            del ind.attrib[key]


def _strip_translation_flow_controls(source: Paragraph, p_pr) -> None:
    _remove_ppr_children(p_pr, "sectPr")
    _remove_ppr_children(p_pr, "pageBreakBefore")

    if _style_page_break_before(source) and p_pr.find(qn("w:pStyle")) is not None:
        page_break_before = OxmlElement("w:pageBreakBefore")
        page_break_before.set(qn("w:val"), "0")
        p_pr.append(page_break_before)


def _sort_paragraph_properties(p_pr) -> None:
    """把 ``w:pPr`` 的子元素按 CT_PPr 的 schema 次序重排。

    合并样式链和段落自身的 pPr 是一路 ``append``，出来的次序只反映来源先后：样式里
    的 ``w:ind`` 会排在段落自己的 ``w:pStyle`` 前面，补的 ``w:numPr``（抑制自动编号）
    则一定落在末尾。Word 读得下去，但这已经不符合 schema——严格校验器和 LibreOffice
    转档不保证同样宽容。

    出现表外的元素（第三方扩展、mc:AlternateContent）就整段不动：这时按表排会把它
    们一律甩到末尾，得失不清楚，宁可保持原样。
    """
    children = list(p_pr)
    if len(children) < 2:
        return
    order: dict[str, int] = {}
    for index, name in enumerate(_PPR_CHILD_ORDER):
        order[qn(name)] = index
    if any(child.tag not in order for child in children):
        return
    if all(
        order[left.tag] <= order[right.tag]
        for left, right in zip(children, children[1:])
    ):
        return
    for child in sorted(children, key=lambda child: order[child.tag]):
        p_pr.append(child)


def _remove_ppr_children(p_pr, tag: str) -> None:
    for child in list(p_pr.findall(qn(f"w:{tag}"))):
        p_pr.remove(child)


def _strip_symbol_fonts_from_paragraph_properties(p_pr) -> None:
    """Remove Wingdings-like fonts from a newly copied translation paragraph.

    Word may store the font used by a list marker in ``w:pPr/w:rPr``.  The
    marker is intentionally removed from a bilingual translation paragraph, so
    carrying that run property forward would make ordinary text use symbol
    glyphs.  Keep any non-symbol script font declarations intact.
    """
    r_pr = p_pr.find(qn("w:rPr"))
    if r_pr is not None:
        _strip_symbol_fonts_from_run_properties(r_pr)


def _strip_symbol_fonts_from_run_properties(r_pr) -> None:
    r_fonts = r_pr.find(qn("w:rFonts"))
    if r_fonts is None:
        return
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        value = str(r_fonts.get(qn(attr)) or "").strip().casefold()
        if value in _WORD_SYMBOL_FONTS:
            r_fonts.attrib.pop(qn(attr), None)
    if not r_fonts.attrib:
        r_pr.remove(r_fonts)


def _copy_run_shape(source_paragraph: Paragraph, target_run, *, target_lang: str) -> None:
    """新写的译文 run 沿用原文的字符格式。

    和「仅输出译文」原地改写同一口径（``_adopt_dominant_run_shape``）：整份照搬原文里
    覆盖字数最多的那种 run 格式（高亮、颜色、字体、字号一起带上），只属于个别字的
    上标、颜色、高亮不到一半就摘掉。以前这里只挑加粗/斜体/下划线/字号/颜色五项重建，
    整段黄色高亮、指定字体的原文配出来的译文就没了高亮和字体；几个 run 颜色不一样时
    又退到段落标记的格式上——段落标记的格式只管那个看不见的段尾符，文本框封面标题
    的段落标记常是白色，译文于是成了白字。

    原文 run 没写的加粗/斜体/下划线/字号/颜色仍按样式补上：标题译文段去掉了标题样式
    （免得进目录），不补就丢了样式给的格式。
    """
    lengths = [(len(run.text or ""), run) for run in _paragraph_content_runs(source_paragraph)]
    if any(length and (run.text or "").strip() for length, run in lengths):
        try:
            _adopt_dominant_run_look(target_run, lengths)
            r_pr = target_run._r.find(qn("w:rPr"))
            if r_pr is not None:
                # 格式修订记录属于原文那几个字，抄到译文上就成了一条凭空多出的修订。
                for change in r_pr.findall(qn("w:rPrChange")):
                    r_pr.remove(change)
                _strip_symbol_fonts_from_run_properties(r_pr)
            _drop_stray_run_emphasis(target_run, lengths)
            if target_run.bold is None:
                target_run.bold = _style_font_value(source_paragraph, "bold")
            if target_run.italic is None:
                target_run.italic = _style_font_value(source_paragraph, "italic")
            if target_run.underline is None:
                target_run.underline = _style_font_value(source_paragraph, "underline")
            if target_run.font.size is None:
                target_run.font.size = _style_font_value(source_paragraph, "size")
            if target_run._r.find(f"{qn('w:rPr')}/{qn('w:color')}") is None:
                target_run.font.color.rgb = _style_font_color(source_paragraph)
        except Exception as exc:
            logger.debug(f"复制文本字体格式失败，已忽略：{exc!r}")
    _set_latin_run_font(target_run, target_lang=target_lang)


def _materialize_character_first_line_indent(source: Paragraph, p_pr) -> None:
    raw_chars = _direct_first_line_chars(p_pr)
    if raw_chars is None and _direct_ind_keeps_style_first_line(p_pr):
        raw_chars = _style_first_line_chars(source)
    if raw_chars is None:
        return
    try:
        first_line_chars = int(raw_chars or "0")
    except ValueError:
        _clear_character_indent_attrs(p_pr)
        return
    if first_line_chars <= 0:
        _clear_character_indent_attrs(p_pr)
        return

    half_points = _paragraph_effective_half_points(source)
    twips = max(0, round((first_line_chars / 100) * (half_points / 2) * 20))
    if twips <= 0:
        _clear_character_indent_attrs(p_pr)
        return

    ind = p_pr.find(qn("w:ind"))
    if ind is None:
        ind = OxmlElement("w:ind")
        p_pr.append(ind)
    try:
        current = int(ind.get(qn("w:firstLine")) or "0")
    except ValueError:
        current = 0
    if current < twips:
        ind.set(qn("w:firstLine"), str(twips))
    _clear_character_indent_attrs(p_pr)


def _clear_character_indent_attrs(p_pr) -> None:
    ind = p_pr.find(qn("w:ind"))
    if ind is None:
        return
    for attr in ("w:firstLineChars", "w:hangingChars"):
        key = qn(attr)
        if key in ind.attrib:
            del ind.attrib[key]


def _direct_first_line_chars(p_pr) -> str | None:
    ind = p_pr.find(qn("w:ind"))
    if ind is None:
        return None
    return ind.get(qn("w:firstLineChars"))


def _direct_ind_keeps_style_first_line(p_pr) -> bool:
    ind = p_pr.find(qn("w:ind"))
    if ind is None:
        return True
    for attr in ("w:firstLine", "w:firstLineChars", "w:hanging", "w:hangingChars"):
        if ind.get(qn(attr)) is not None:
            return False
    return True


def _style_first_line_chars(paragraph: Paragraph) -> str | None:
    try:
        style = paragraph.style
    except Exception:
        return None
    while style is not None:
        p_pr = style.element.pPr
        if p_pr is not None:
            value = _direct_first_line_chars(p_pr)
            if value is not None:
                return value
        style = getattr(style, "base_style", None)
    return None


def _style_page_break_before(paragraph: Paragraph) -> bool:
    try:
        style = paragraph.style
    except Exception:
        return False
    while style is not None:
        p_pr = style.element.pPr
        if p_pr is not None:
            value = _on_off_value(p_pr.find(qn("w:pageBreakBefore")))
            if value is not None:
                return value
        style = getattr(style, "base_style", None)
    return False


def _paragraph_effective_half_points(paragraph: Paragraph) -> int:
    for run in paragraph.runs:
        if not run.text.strip():
            continue
        value = _run_half_points(run)
        if value is not None:
            return value
    value = _paragraph_default_half_points(paragraph)
    if value is not None:
        return value
    value = _style_half_points(paragraph)
    if value is not None:
        return value
    return 24


def _run_half_points(run) -> int | None:
    try:
        size = run.font.size
        if size is not None:
            return round(size.pt * 2)
    except Exception as exc:
        logger.debug(f"读取文本字号失败，已忽略：{exc!r}")
        pass
    return _rpr_half_points(getattr(run._element, "rPr", None))


def _paragraph_default_half_points(paragraph: Paragraph) -> int | None:
    return _rpr_half_points(_paragraph_rpr(paragraph))


def _style_half_points(paragraph: Paragraph) -> int | None:
    try:
        style = paragraph.style
    except Exception:
        return None
    while style is not None:
        value = _rpr_half_points(style.element.rPr)
        if value is not None:
            return value
        style = getattr(style, "base_style", None)
    return None


def _rpr_half_points(r_pr) -> int | None:
    if r_pr is None:
        return None
    sz = r_pr.find(qn("w:sz"))
    if sz is None:
        return None
    try:
        return int(sz.get(qn("w:val")) or "0")
    except ValueError:
        return None








def _paragraph_rpr(paragraph: Paragraph):
    p_pr = getattr(paragraph._p, "pPr", None)
    if p_pr is None:
        return None
    return p_pr.find(qn("w:rPr"))










def _on_off_value(element) -> bool | None:
    if element is None:
        return None
    value = str(element.get(qn("w:val")) or "1").lower()
    return value not in {"0", "false", "off", "none"}




def _style_font_value(paragraph: Paragraph, attr: str):
    try:
        return getattr(paragraph.style.font, attr)
    except Exception:
        return None


def _style_font_color(paragraph: Paragraph):
    try:
        return paragraph.style.font.color.rgb
    except Exception:
        return None


# 艺术字的 3D 倒角/立体（w14:props3d、w14:scene3d）和描边（w14:textOutline）：Word 套到小字号
# 的中日韩字上会画坏。法文合同页眉「摩洛哥王国」的「国」字上压出一个黑三角；Mac 真 Word
# 对照：去掉 3D 三角就没了，但只留描边的中文糊成一团粗黑；3D 和描边一起去掉，中文清楚，
# 颜色按原文写的颜色显示。译文只是沿用原文格式，不必连这几层艺术字效果一起抄。
_W14_NS = "{http://schemas.microsoft.com/office/word/2010/wordml}"
_CJK_UNSAFE_TEXT_EFFECTS = (f"{_W14_NS}props3d", f"{_W14_NS}scene3d", f"{_W14_NS}textOutline")


def _drop_cjk_unsafe_text_effects(run, *, target_lang: str) -> None:
    if not is_cjk_target(target_lang):
        return
    r_pr = run._r.find(qn("w:rPr"))
    if r_pr is None:
        return
    for tag in _CJK_UNSAFE_TEXT_EFFECTS:
        for node in r_pr.findall(tag):
            r_pr.remove(node)


def _set_latin_run_font(run, *, target_lang: str) -> None:
    """译文 run 写好后按目标语言收尾：西文目标设 Times New Roman；中日韩目标去掉会画坏的艺术字效果。"""
    _drop_cjk_unsafe_text_effects(run, target_lang=target_lang)
    if is_chinese_lang(target_lang):
        return
    try:
        run.font.name = "Times New Roman"
        r_pr = run._element.get_or_add_rPr()
        r_fonts = r_pr.rFonts
        if r_fonts is None:
            r_fonts = OxmlElement("w:rFonts")
            r_pr.append(r_fonts)
        for attr in ("w:ascii", "w:hAnsi", "w:cs"):
            r_fonts.set(qn(attr), "Times New Roman")
    except Exception as exc:
        logger.debug(f"设置西文字体失败，已忽略：{exc!r}")
        pass


def _ensure_owner_writable(path: Path) -> None:
    current_mode = path.stat().st_mode
    if current_mode & stat.S_IWUSR:
        return
    path.chmod(current_mode | stat.S_IWUSR)


def _sanitize_filename_fragment(value: str) -> str:
    return clean_filename_fragment(value, "目标语言")
