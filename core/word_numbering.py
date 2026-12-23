"""Word 成品保留自动编号（maple 2026-12-01 拍板）。

以前所有路线都在翻译前把自动编号转成文字，成品里删一条条款后面的号不会跟着变。
现在改成：

- 仅译文：段落保留原来的自动编号，只把编号格式里的字翻过去（「Article %1」→「第%1条」），
  %n 占位符原样。
- 双语（上下交替）：原文段和译文段在同一个列表里，用「影子级别」——原文实际用到的
  第 k 级（按这个列表实际出现的级别排序，不按 ilvl 序号）放到 ilvl 2k，译文段放
  ilvl 2k+1，译文级别的格式只引用原文级别的计数（原文「%1.%3」、译文也「%1.%3」），
  所以以后只改原文，译文的号也跟着走。Word 一个列表只有 9 级（ilvl 0–8）：
  第 1–4 级原文译文都自动；第 5 级原文放 ilvl 8 仍自动，译文写成文字；
  第 6 级及以下原文和译文都写成文字。用到了第 5 级及以下的文件，结果里提醒一句。

为了不改动受保护区（封面/目录）共用的编号定义，双语为每个原列表另建一份展开后的
定义；碰到受保护段落的列表整份照旧转文字（见 ``lists_to_flatten``）。

保留下来的编号不在段落文字里，所以抽取、记忆库、复查看到的都是不带编号的正文；
编号格式里的字由 ``translate_numbering_templates`` 单独请模型翻一次。
"""

from __future__ import annotations

import hashlib
import re
from copy import deepcopy
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from typing import Any

from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from loguru import logger

from core.call_ledger import with_purpose
from core.line_labels import with_line_labels
from core.word_document import (
    _CHINESE_NUMBER_FORMATS,
    _LABEL_SEPARATORS,
    NumberingLevelDefinition,
    _format_numbering_label,
    _get_paragraph_numbering_info,
    _materialize_numbering_indent,
    _paragraph_source_text,
    _prepend_paragraph_text,
    _read_numbering_level_definition,
    _remove_paragraph_numbering,
    _sort_paragraph_properties,
    _to_int,
)

# 双语展开出来的编号定义带这个名字（w:abstractNum/w:name），续译时据此认出哪些是影子级别。
SHADOW_LIST_NAME = "XL Translator bilingual numbering"
# 原文第 1–4 级（rank 0–3）原文、译文都自动；第 5 级（rank 4）原文放 ilvl 8，译文写文字。
AUTO_RANKS = 4
TEXT_TRANSLATION_RANK = 4
SOURCE_ILVL_FOR_TEXT_RANK = 8

_PLACEHOLDER_RE = re.compile(r"%(\d)")
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
_CONTEXT_ATTR = "_xlt_translation_numbering"

# w:lvl 子元素的顺序（CT_Lvl），新加的子元素按它插入，否则 Word 认为文件损坏。
_LVL_CHILD_ORDER = (
    "w:start",
    "w:numFmt",
    "w:lvlRestart",
    "w:pStyle",
    "w:isLgl",
    "w:suff",
    "w:lvlText",
    "w:lvlPicBulletId",
    "w:legacy",
    "w:lvlJc",
    "w:pPr",
    "w:rPr",
)

@dataclass(frozen=True)
class TranslationNumbering:
    """一段原文的译文段该怎么编号。``num_id`` 有值：译文段用这个列表的 ``ilvl`` 自动编号；
    为 None：译文段不自动编号，段首写 ``label``（已按译文格式算好的号）。"""

    num_id: str | None
    ilvl: int
    label: str = ""
    level: NumberingLevelDefinition | None = None
    # 续译底稿：自动编号的译文级别写成文字是什么号。只用来认单元格里已有的译文，写入时不用。
    existing_label: str = ""
    # 续译底稿第 5 级、格式里带字：各个数字可能的写法。译好的格式没存进成品，要靠它从已有译文开头认出号。
    numbers: tuple[tuple[str, ...], ...] = ()

    def first_label(self, lines: list[str]) -> str:
        """第一次翻译时写在译文前面的号（连同分隔符），``lines`` 是已有译文的各行。"""
        separator = self.text_label("x")[1:]
        for line in lines if self.numbers and separator else ():
            for end in range(1, min(len(line), 60)):
                if line.startswith(separator, end) and any(_has_exactly(line[:end], way) for way in self.numbers):
                    return line[:end] + separator
        return self.text_label(self.label or self.existing_label)

    def text_label(self, label: str) -> str:
        """编号连同后面的分隔符；没有编号就是空串。"""
        return label + _LABEL_SEPARATORS.get(self.level.suffix if self.level else "tab", "\t") if label else ""


@dataclass
class NumberingWriteStats:
    """写回时编号的处理结果，进逐文件结果的 ``numbering``。"""

    kept_paragraphs: int = 0
    # 双语：第 5 级及以下、译文编号写成了文字的段数（>0 时结果里提醒）。
    deep_text_paragraphs: int = 0
    deepest_level: int = 0
    flattened_paragraphs: int = 0
    templates_translated: int = 0

    def as_dict(self) -> dict:
        return {
            "kept_paragraphs": self.kept_paragraphs,
            "deep_text_paragraphs": self.deep_text_paragraphs,
            "deepest_level": self.deepest_level,
            "flattened_paragraphs": self.flattened_paragraphs,
            "templates_translated": self.templates_translated,
        }


DEEP_LEVEL_NOTICE = (
    "本文档有超过 4 级的编号，第 5 级及以下的译文编号已写成文字，"
    "原文增删条款后不会自动更新，需要手动改。"
)


@dataclass
class _Member:
    paragraph: Paragraph
    num_id: str
    ilvl: int
    group: str
    has_text: bool


@dataclass
class _Group:
    abstract_id: str
    members: list[_Member] = field(default_factory=list)
    num_ids: list[str] = field(default_factory=list)
    protected: bool = False
    ranks: dict[int, int] = field(default_factory=dict)

    def rank(self, ilvl: int) -> int | None:
        return self.ranks.get(ilvl)


# ---------------------------------------------------------------------------
# 读结构
# ---------------------------------------------------------------------------


def document_paragraphs(doc) -> list[Paragraph]:
    """正文里所有段落（含表格、文本框），文档顺序。mc:Fallback 里是同一个文本框的
    旧版副本，不算，否则同一段会被数两遍。"""
    body = doc.element.body
    result: list[Paragraph] = []
    for element in body.iter(qn("w:p")):
        if _inside_fallback(element):
            continue
        result.append(Paragraph(element, doc._body))
    return result


def _inside_fallback(element) -> bool:
    parent = element.getparent()
    while parent is not None:
        if parent.tag == _MC_FALLBACK:
            return True
        parent = parent.getparent()
    return False


def _numbering_root(doc):
    try:
        return doc.part.numbering_part.element
    except Exception:
        return None


class _Numbering:
    def __init__(self, doc):
        self.doc = doc
        self.root = _numbering_root(doc)
        self.abstracts: dict[str, Any] = {}
        self.nums: dict[str, Any] = {}
        if self.root is None:
            return
        for abstract in self.root.findall(qn("w:abstractNum")):
            self.abstracts[str(abstract.get(qn("w:abstractNumId")))] = abstract
        for num in self.root.findall(qn("w:num")):
            self.nums[str(num.get(qn("w:numId")))] = num

    def abstract_id(self, num_id: str) -> str | None:
        """numId → 真正带级别定义的 abstractNum。指向编号样式（w:numStyleLink）的
        定义本身没有级别，要顺着样式找到 w:styleLink 那一份。"""
        seen: set[str] = set()
        current = num_id
        while current and current not in seen:
            seen.add(current)
            num = self.nums.get(current)
            if num is None:
                return None
            abstract_ref = num.find(qn("w:abstractNumId"))
            abstract_id = str(abstract_ref.get(qn("w:val"))) if abstract_ref is not None else ""
            abstract = self.abstracts.get(abstract_id)
            if abstract is None:
                return None
            link = abstract.find(qn("w:numStyleLink"))
            if link is None or abstract.find(qn("w:lvl")) is not None:
                return abstract_id
            current = self._style_num_id(str(link.get(qn("w:val")) or ""))
        return None

    def _style_num_id(self, style_id: str) -> str | None:
        if not style_id:
            return None
        styles = self.doc.styles.element
        for style in styles.findall(qn("w:style")):
            if style.get(qn("w:styleId")) != style_id:
                continue
            num_id = style.find(f"{qn('w:pPr')}/{qn('w:numPr')}/{qn('w:numId')}")
            return str(num_id.get(qn("w:val"))) if num_id is not None else None
        return None

    def abstract_levels(self, abstract_id: str) -> dict[int, Any]:
        abstract = self.abstracts.get(abstract_id)
        if abstract is None:
            return {}
        return {_to_int(lvl.get(qn("w:ilvl")), fallback=0): lvl for lvl in abstract.findall(qn("w:lvl"))}

    def effective_levels(self, num_id: str) -> dict[int, Any]:
        abstract_id = self.abstract_id(num_id)
        levels = dict(self.abstract_levels(abstract_id)) if abstract_id else {}
        num = self.nums.get(num_id)
        if num is not None:
            for override in num.findall(qn("w:lvlOverride")):
                lvl = override.find(qn("w:lvl"))
                if lvl is not None:
                    levels[_to_int(override.get(qn("w:ilvl")), fallback=0)] = lvl
        return levels

    def definitions(self, num_id: str) -> dict[int, NumberingLevelDefinition]:
        """和 word_document._load_numbering_level_definitions 同一口径，多认编号样式。"""
        definitions = {
            ilvl: _read_numbering_level_definition(lvl) for ilvl, lvl in self.effective_levels(num_id).items()
        }
        num = self.nums.get(num_id)
        if num is not None:
            for override in num.findall(qn("w:lvlOverride")):
                start = override.find(qn("w:startOverride"))
                if start is None or override.find(qn("w:lvl")) is not None:
                    continue
                ilvl = _to_int(override.get(qn("w:ilvl")), fallback=0)
                existing = definitions.get(ilvl, NumberingLevelDefinition())
                definitions[ilvl] = replace(
                    existing, start=_to_int(start.get(qn("w:val")), fallback=existing.start)
                )
        return definitions

    def is_shadow(self, abstract_id: str | None) -> bool:
        abstract = self.abstracts.get(abstract_id or "")
        if abstract is None:
            return False
        name = abstract.find(qn("w:name"))
        return name is not None and name.get(qn("w:val")) == SHADOW_LIST_NAME


def _analyze(doc, protected_elements: Collection = frozenset()) -> tuple[_Numbering, dict[str, _Group], list[_Member]]:
    numbering = _Numbering(doc)
    groups: dict[str, _Group] = {}
    members: list[_Member] = []
    if numbering.root is None:
        return numbering, groups, members
    for paragraph in document_paragraphs(doc):
        info = _get_paragraph_numbering_info(paragraph)
        if info is None:
            continue
        num_id, ilvl = info
        abstract_id = numbering.abstract_id(num_id)
        if abstract_id is None or numbering.is_shadow(abstract_id):
            continue
        group = groups.setdefault(abstract_id, _Group(abstract_id))
        if num_id not in group.num_ids:
            group.num_ids.append(num_id)
        member = _Member(
            paragraph=paragraph,
            num_id=num_id,
            ilvl=ilvl,
            group=abstract_id,
            has_text=bool(_paragraph_source_text(paragraph)),
        )
        group.members.append(member)
        members.append(member)
        if paragraph._p in protected_elements:
            group.protected = True
    for group in groups.values():
        group.ranks = _level_ranks(numbering, group)
    return numbering, groups, members


def _level_ranks(numbering: _Numbering, group: _Group) -> dict[int, int]:
    """这个列表实际用到的级别排个序：段落用到的，加上这些级别的格式里引用到的
    （「%1.%2.%3」直接跳到第 3 级时，第 2 级也得占一级，Word 显示的「1.0.1」才不变）。"""
    used = {member.ilvl for member in group.members}
    level_elements: dict[int, Any] = {}
    for num_id in group.num_ids:
        for ilvl, lvl in numbering.effective_levels(num_id).items():
            level_elements.setdefault(ilvl, lvl)
    pending = list(used)
    while pending:
        ilvl = pending.pop()
        lvl = level_elements.get(ilvl)
        if lvl is None:
            continue
        for referenced in _referenced_levels(_lvl_text(lvl)):
            if referenced not in used and 0 <= referenced <= 8:
                used.add(referenced)
                pending.append(referenced)
    return {ilvl: rank for rank, ilvl in enumerate(sorted(used))}


def _referenced_levels(level_text: str) -> list[int]:
    return [int(match.group(1)) - 1 for match in _PLACEHOLDER_RE.finditer(level_text or "")]


def _lvl_text(lvl) -> str:
    element = lvl.find(qn("w:lvlText")) if lvl is not None else None
    return str(element.get(qn("w:val")) or "") if element is not None else ""


def _lvl_val(lvl, tag: str) -> str:
    element = lvl.find(qn(tag)) if lvl is not None else None
    return str(element.get(qn("w:val")) or "") if element is not None else ""


# ---------------------------------------------------------------------------
# 预处理：哪些列表仍要转文字
# ---------------------------------------------------------------------------


def lists_to_flatten(doc, paragraphs: list[Paragraph], protected_paragraph_ids) -> set[int]:
    """保留自动编号时，仍要照旧转成文字的段落（按 ``id(paragraph)``，对应 ``paragraphs``
    这一批包装对象）：和受保护的封面/目录段落共用同一个列表的那些。只给正文这边另建
    一份列表的话，正文的号会从头数起，不如整份照旧。"""
    protected_elements = {paragraph._p for paragraph in paragraphs if id(paragraph) in protected_paragraph_ids}
    if not protected_elements:
        return set()
    _numbering, groups, _members = _analyze(doc, protected_elements)
    protected_groups = {abstract_id for abstract_id, group in groups.items() if group.protected}
    if not protected_groups:
        return set()
    flatten_elements = {
        member.paragraph._p
        for abstract_id in protected_groups
        for member in groups[abstract_id].members
        if member.paragraph._p not in protected_elements
    }
    return {id(paragraph) for paragraph in paragraphs if paragraph._p in flatten_elements}


def kept_list_paragraph_count(doc, paragraphs: list[Paragraph], flatten_ids: set[int]) -> int:
    return sum(
        1
        for paragraph in paragraphs
        if id(paragraph) not in flatten_ids
        and _paragraph_source_text(paragraph)
        and _get_paragraph_numbering_info(paragraph) is not None
    )


# ---------------------------------------------------------------------------
# 编号格式里的字：单独请模型翻一次
# ---------------------------------------------------------------------------


def collect_numbering_templates(doc) -> list[str]:
    """正文用到的、格式里带字的编号格式（「Article %1」「第%1条」「Section %1.%2」）。
    纯数字和符号的（「%1.%2」「(%3)」）和项目符号不用翻。续译时底稿里已有的影子级别
    （译文那一级）不再收。"""
    numbering, groups, _members = _analyze(doc)
    seen: dict[str, None] = {}
    for group in groups.values():
        if group.protected:
            continue
        for num_id in group.num_ids:
            for ilvl, lvl in numbering.effective_levels(num_id).items():
                if ilvl not in group.ranks:
                    continue
                if _lvl_val(lvl, "w:numFmt") == "bullet":
                    continue
                text = _lvl_text(lvl)
                if template_needs_translation(text):
                    seen.setdefault(text, None)
    # 续译：底稿里的影子列表，原文那几级（偶数级）的格式也要能算出第 5 级译文的号。
    for abstract_id, abstract in numbering.abstracts.items():
        if not numbering.is_shadow(abstract_id):
            continue
        for lvl in abstract.findall(qn("w:lvl")):
            ilvl = _to_int(lvl.get(qn("w:ilvl")), fallback=0)
            if ilvl == SOURCE_ILVL_FOR_TEXT_RANK and _lvl_val(lvl, "w:numFmt") != "bullet":
                text = _lvl_text(lvl)
                if template_needs_translation(text):
                    seen.setdefault(text, None)
    return list(seen)


def template_needs_translation(level_text: str) -> bool:
    return any(char.isalpha() for char in _PLACEHOLDER_RE.sub("", level_text or ""))


def _template_prompt(source: str, target: str) -> str:
    return (
        f"下面每一项是 Word 自动编号的格式，%1、%2 这类是编号数字的占位符。"
        f"把格式里的文字从{source}翻译成{target}，用目标语言合同、规范里常用的说法"
        "（例如英文「Article %1」译成中文是「第%1条」，「Section %1.%2」是「第%1.%2节」）。"
        "占位符必须原样保留，个数和写法都不能变，不要换成具体数字；"
        "标点照目标语言习惯。只输出译好的格式，不要解释、不要加引号。"
    )


@with_purpose("numbering")
def translate_numbering_templates(engine, templates: list[str], target_lang: str, source_lang: str = "auto") -> dict[str, str]:
    """``{原格式: 译好的格式}``。翻不出来或占位符对不上的不放进结果，写回时沿用原格式。"""
    templates = [item for item in dict.fromkeys(templates) if template_needs_translation(item)]
    if not templates or engine is None:
        return {}
    from core.language_registry import get_source_lang_display, get_target_lang_display

    target = get_target_lang_display(target_lang, include_optional=True)
    source = "原文实际语言" if source_lang == "auto" else get_source_lang_display(source_lang)
    try:
        translated = engine.translate_batch(
            templates,
            target_lang,
            _template_prompt(source, target),
            source_lang=source_lang,
        )
    except Exception as exc:  # noqa: BLE001 - 编号格式翻不出来不影响正文，沿用原格式。
        logger.warning(f"Word 编号格式翻译未完成，沿用原格式：{exc}")
        return {}
    result: dict[str, str] = {}
    for template in templates:
        candidate = str((translated or {}).get(template) or "").strip().strip('"“”‘’「」')
        if valid_template_translation(template, candidate):
            result[template] = candidate
    return result


def valid_template_translation(template: str, candidate: str) -> bool:
    if not candidate or "\n" in candidate or len(candidate) > max(40, 3 * len(template)):
        return False
    return sorted(_PLACEHOLDER_RE.findall(template)) == sorted(_PLACEHOLDER_RE.findall(candidate))


def _needs_decimal(definitions: dict[int, NumberingLevelDefinition], level_text: str, target_lang: str) -> bool:
    """「第%1条」（中文数字）翻成「Article %1」时，引用到的级别是中文数字的话英文里要显示
    阿拉伯数字；译文级别加 w:isLgl，Word 就把它引用的各级都显示成阿拉伯数字。"""
    lang = str(target_lang or "").lower()
    if lang.startswith(("zh", "ja")):
        return False
    for ilvl in _referenced_levels(level_text):
        definition = definitions.get(ilvl)
        if definition is not None and definition.number_format in _CHINESE_NUMBER_FORMATS:
            return True
    return False


# ---------------------------------------------------------------------------
# 写回
# ---------------------------------------------------------------------------


def prepare_translation_only_numbering(
    doc,
    *,
    protected_elements: Collection = frozenset(),
    templates: dict[str, str] | None = None,
    target_lang: str,
) -> NumberingWriteStats:
    """仅译文：编号原样保留，只把各级格式里的字换成译好的格式。"""
    templates = templates or {}
    numbering, groups, _members = _analyze(doc, protected_elements)
    stats = NumberingWriteStats()
    changed: set = set()
    for group in groups.values():
        if group.protected:
            continue
        stats.kept_paragraphs += sum(1 for member in group.members if member.has_text)
        stats.deepest_level = max(stats.deepest_level, len(group.ranks))
        for num_id in group.num_ids:
            definitions = numbering.definitions(num_id)
            for ilvl, lvl in numbering.effective_levels(num_id).items():
                if lvl in changed or ilvl not in group.ranks:
                    continue
                source_text = _lvl_text(lvl)
                translated = templates.get(source_text)
                if not translated or translated == source_text:
                    continue
                _set_lvl_child(lvl, "w:lvlText", translated)
                if _needs_decimal(definitions, source_text, target_lang):
                    _set_lvl_child(lvl, "w:isLgl", None)
                changed.add(lvl)
                stats.templates_translated += 1
    return stats


def prepare_bilingual_numbering(
    doc,
    *,
    protected_elements: Collection = frozenset(),
    templates: dict[str, str] | None = None,
    target_lang: str,
) -> NumberingWriteStats:
    """双语：每个原列表另建一份影子级别的定义，原文段改指向它；第 6 级及以下当场转成
    文字。各段的译文段该怎么编号记在文档上，插译文段时（``translation_numbering_for``）取用。"""
    templates = templates or {}
    numbering, groups, members = _analyze(doc, protected_elements)
    stats = NumberingWriteStats()
    context: dict[object, TranslationNumbering] = {}
    kept_groups = {abstract_id: group for abstract_id, group in groups.items() if not group.protected}
    if not kept_groups:
        _store_context(doc, context)
        return stats

    # 1. 先按原结构把每段的号算出来（原文格式、译文格式各一份），后面要改结构。
    source_defs: dict[str, dict[int, NumberingLevelDefinition]] = {}
    translated_defs: dict[str, dict[int, NumberingLevelDefinition]] = {}
    for group in kept_groups.values():
        for num_id in group.num_ids:
            definitions = numbering.definitions(num_id)
            source_defs[num_id] = definitions
            translated_defs[num_id] = {
                ilvl: _translated_definition(definition, definitions, templates, target_lang)
                for ilvl, definition in definitions.items()
            }
    source_labels, translated_labels = _walk_labels(
        [member for member in members if member.group in kept_groups],
        kept_groups,
        source_defs,
        translated_defs,
    )

    # 2. 每个列表建影子定义，每个 numId 建对应的新 numId。
    new_num_ids: dict[str, str] = {}
    for group in kept_groups.values():
        shadow_abstract_id = _append_shadow_abstract(numbering, group, templates, target_lang)
        for num_id in group.num_ids:
            new_num_ids[num_id] = _append_shadow_num(numbering, group, num_id, shadow_abstract_id, templates, target_lang)
        stats.deepest_level = max(stats.deepest_level, len(group.ranks))

    # 3. 改段落。
    for member in members:
        group = kept_groups.get(member.group)
        if group is None:
            continue
        rank = group.rank(member.ilvl)
        paragraph = member.paragraph
        key = id(paragraph._p)
        level = source_defs.get(member.num_id, {}).get(member.ilvl)
        translated_label = translated_labels.get(key, "")
        if rank is None or rank > TEXT_TRANSLATION_RANK:
            _flatten_paragraph(paragraph, source_labels.get(key, ""), level)
            if member.has_text:
                stats.flattened_paragraphs += 1
                stats.deep_text_paragraphs += 1
                if translated_label:
                    context[paragraph._p] = TranslationNumbering(None, 0, translated_label, level)
            continue
        new_num_id = new_num_ids[member.num_id]
        if rank == TEXT_TRANSLATION_RANK:
            _set_paragraph_numbering(paragraph, new_num_id, SOURCE_ILVL_FOR_TEXT_RANK)
            if member.has_text:
                stats.deep_text_paragraphs += 1
            context[paragraph._p] = TranslationNumbering(None, 0, translated_label, level)
        else:
            _set_paragraph_numbering(paragraph, new_num_id, 2 * rank)
            context[paragraph._p] = TranslationNumbering(new_num_id, 2 * rank + 1, translated_label, level)
        if member.has_text:
            stats.kept_paragraphs += 1
    stats.templates_translated = sum(1 for value in templates.values() if value)
    _store_context(doc, context)
    return stats


def _translated_definition(
    definition: NumberingLevelDefinition,
    definitions: dict[int, NumberingLevelDefinition],
    templates: dict[str, str],
    target_lang: str,
) -> NumberingLevelDefinition:
    translated = templates.get(definition.level_text)
    if not translated:
        return definition
    return replace(
        definition,
        level_text=translated,
        legal_numbering=definition.legal_numbering or _needs_decimal(definitions, definition.level_text, target_lang),
    )


def _walk_labels(members, groups, source_defs, translated_defs) -> tuple[dict[int, str], dict[int, str]]:
    """按文档顺序数号（和 word_document._collect_numbering_labels 同一套计数）。
    第 6 级及以下没字的空段会被去掉编号，Word 不再数它，这里也不数。"""
    source_counters: dict[tuple[str, int], int] = {}
    source_labels: dict[int, str] = {}
    translated_labels: dict[int, str] = {}
    for member in members:
        group = groups[member.group]
        rank = group.rank(member.ilvl)
        if not member.has_text and (rank is None or rank > TEXT_TRANSLATION_RANK):
            continue
        definitions = source_defs.get(member.num_id, {})
        definition = definitions.get(member.ilvl)
        if definition is None:
            continue
        for key in list(source_counters):
            if key[0] == member.num_id and key[1] > member.ilvl:
                source_counters.pop(key, None)
        counter_key = (member.num_id, member.ilvl)
        if counter_key not in source_counters:
            source_counters[counter_key] = definition.start - 1
        source_counters[counter_key] += 1
        defs_for_format = {(member.num_id, ilvl): value for ilvl, value in definitions.items()}
        translated_for_format = {
            (member.num_id, ilvl): value for ilvl, value in translated_defs.get(member.num_id, {}).items()
        }
        key = id(member.paragraph._p)
        source_labels[key] = _format_numbering_label(
            num_id=member.num_id, ilvl=member.ilvl, counters=source_counters, level_definitions=defs_for_format
        )
        translated_labels[key] = _format_numbering_label(
            num_id=member.num_id, ilvl=member.ilvl, counters=source_counters, level_definitions=translated_for_format
        )
    return source_labels, translated_labels


def _flatten_paragraph(paragraph: Paragraph, label: str, level: NumberingLevelDefinition | None) -> None:
    if label and _paragraph_source_text(paragraph):
        separator = _LABEL_SEPARATORS.get(level.suffix if level else "tab", "\t")
        _prepend_paragraph_text(paragraph, label, separator=separator)
        if level is not None:
            _materialize_numbering_indent(paragraph, level)
    _remove_paragraph_numbering(paragraph)


def _set_paragraph_numbering(paragraph: Paragraph, num_id: str, ilvl: int) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    existing = p_pr.find(qn("w:numPr"))
    if existing is not None:
        p_pr.remove(existing)
    num_pr = OxmlElement("w:numPr")
    ilvl_element = OxmlElement("w:ilvl")
    ilvl_element.set(qn("w:val"), str(ilvl))
    num_id_element = OxmlElement("w:numId")
    num_id_element.set(qn("w:val"), str(num_id))
    num_pr.append(ilvl_element)
    num_pr.append(num_id_element)
    p_pr.append(num_pr)
    _sort_paragraph_properties(p_pr)


def _shadow_ilvl(rank: int) -> int:
    return 2 * rank if rank < AUTO_RANKS else SOURCE_ILVL_FOR_TEXT_RANK


def _remap_level_text(text: str, ranks: dict[int, int]) -> str:
    def replace_placeholder(match: re.Match[str]) -> str:
        rank = ranks.get(int(match.group(1)) - 1)
        if rank is None or rank > TEXT_TRANSLATION_RANK:
            return match.group(0)
        return f"%{_shadow_ilvl(rank) + 1}"

    return _PLACEHOLDER_RE.sub(replace_placeholder, text or "")


def _shadow_level(lvl, new_ilvl: int, level_text: str, ranks: dict[int, int], *, legal: bool = False):
    clone = deepcopy(lvl)
    clone.set(qn("w:ilvl"), str(new_ilvl))
    for attr in (qn("w:tplc"), qn("w:tentative")):
        clone.attrib.pop(attr, None)
    style = clone.find(qn("w:pStyle"))
    if style is not None:
        clone.remove(style)
    _set_lvl_child(clone, "w:lvlText", _remap_level_text(level_text, ranks))
    restart = clone.find(qn("w:lvlRestart"))
    if restart is not None:
        value = _to_int(restart.get(qn("w:val")), fallback=0)
        rank = ranks.get(value - 1) if value > 0 else None
        if value > 0 and (rank is None or rank > TEXT_TRANSLATION_RANK):
            clone.remove(restart)
        elif rank is not None:
            restart.set(qn("w:val"), str(_shadow_ilvl(rank) + 1))
    if legal:
        _set_lvl_child(clone, "w:isLgl", None)
    return clone


def _placeholder_level(ilvl: int):
    lvl = OxmlElement("w:lvl")
    lvl.set(qn("w:ilvl"), str(ilvl))
    _set_lvl_child(lvl, "w:start", "1")
    _set_lvl_child(lvl, "w:numFmt", "none")
    _set_lvl_child(lvl, "w:lvlText", "")
    return lvl


def _shadow_levels(
    level_elements: dict[int, Any],
    group: _Group,
    definitions: dict[int, NumberingLevelDefinition],
    templates: dict[str, str],
    target_lang: str,
) -> dict[int, Any]:
    result: dict[int, Any] = {}
    for ilvl, rank in group.ranks.items():
        if rank > TEXT_TRANSLATION_RANK:
            continue
        lvl = level_elements.get(ilvl)
        if lvl is None:
            continue
        source_text = _lvl_text(lvl)
        new_ilvl = _shadow_ilvl(rank)
        result[new_ilvl] = _shadow_level(lvl, new_ilvl, source_text, group.ranks)
        if rank < AUTO_RANKS:
            translated_text = templates.get(source_text) or source_text
            result[new_ilvl + 1] = _shadow_level(
                lvl,
                new_ilvl + 1,
                translated_text,
                group.ranks,
                legal=translated_text != source_text and _needs_decimal(definitions, source_text, target_lang),
            )
    return result


def _append_shadow_abstract(numbering: _Numbering, group: _Group, templates, target_lang) -> str:
    # 原定义一个字不动：受保护区、编号样式可能还在用它。
    new_id = str(max((_to_int(key, fallback=0) for key in numbering.abstracts), default=-1) + 1)
    abstract = OxmlElement("w:abstractNum")
    abstract.set(qn("w:abstractNumId"), new_id)
    nsid = OxmlElement("w:nsid")
    digest = hashlib.sha1(f"{group.abstract_id}:{new_id}:{SHADOW_LIST_NAME}".encode()).hexdigest()[:8]
    nsid.set(qn("w:val"), digest.upper())
    abstract.append(nsid)
    multi = OxmlElement("w:multiLevelType")
    multi.set(qn("w:val"), "multilevel")
    abstract.append(multi)
    name = OxmlElement("w:name")
    name.set(qn("w:val"), SHADOW_LIST_NAME)
    abstract.append(name)
    first_num = group.num_ids[0]
    level_elements = dict(numbering.abstract_levels(group.abstract_id))
    levels = _shadow_levels(level_elements, group, numbering.definitions(first_num), templates, target_lang)
    for ilvl in range(9):
        abstract.append(levels.get(ilvl) if ilvl in levels else _placeholder_level(ilvl))
    assert numbering.root is not None
    last_abstract = numbering.root.findall(qn("w:abstractNum"))[-1]
    last_abstract.addnext(abstract)
    numbering.abstracts[new_id] = abstract
    return new_id


def _append_shadow_num(numbering: _Numbering, group: _Group, num_id: str, abstract_id: str, templates, target_lang) -> str:
    new_id = str(max((_to_int(key, fallback=0) for key in numbering.nums), default=0) + 1)
    num = OxmlElement("w:num")
    num.set(qn("w:numId"), new_id)
    ref = OxmlElement("w:abstractNumId")
    ref.set(qn("w:val"), abstract_id)
    num.append(ref)
    original = numbering.nums.get(num_id)
    definitions = numbering.definitions(num_id)
    for override in original.findall(qn("w:lvlOverride")) if original is not None else ():
        ilvl = _to_int(override.get(qn("w:ilvl")), fallback=0)
        rank = group.rank(ilvl)
        if rank is None or rank > TEXT_TRANSLATION_RANK:
            continue
        new_ilvl = _shadow_ilvl(int(rank))
        targets = [new_ilvl] + ([new_ilvl + 1] if rank < AUTO_RANKS else [])
        for target in targets:
            clone = deepcopy(override)
            clone.set(qn("w:ilvl"), str(target))
            lvl = clone.find(qn("w:lvl"))
            if lvl is not None:
                source_text = _lvl_text(lvl)
                text = source_text if target == new_ilvl else (templates.get(source_text) or source_text)
                legal = target != new_ilvl and text != source_text and _needs_decimal(definitions, source_text, target_lang)
                clone.replace(lvl, _shadow_level(lvl, target, text, group.ranks, legal=legal))
            num.append(clone)
    assert numbering.root is not None
    last_num = numbering.root.findall(qn("w:num"))[-1]
    last_num.addnext(num)
    numbering.nums[new_id] = num
    return new_id


def _set_lvl_child(lvl, tag: str, value: str | None) -> None:
    """设置 w:lvl 的子元素（按 CT_Lvl 顺序插入）。``value`` 为 None 时只放一个开关元素。"""
    element = lvl.find(qn(tag))
    if element is None:
        element = OxmlElement(tag)
        order = _LVL_CHILD_ORDER.index(tag)
        anchor = None
        for child in lvl:
            local = f"w:{etree_localname(child.tag)}"
            if local in _LVL_CHILD_ORDER and _LVL_CHILD_ORDER.index(local) > order:
                anchor = child
                break
        if anchor is not None:
            anchor.addprevious(element)
        else:
            lvl.append(element)
    if value is not None:
        element.set(qn("w:val"), value)


def etree_localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


# ---------------------------------------------------------------------------
# 插译文段时取用
# ---------------------------------------------------------------------------


def _store_context(doc, context: dict) -> None:
    setattr(doc.part, _CONTEXT_ATTR, context)


def translation_numbering_for(source: Paragraph) -> TranslationNumbering | None:
    """这段原文的译文段该怎么编号；不在保留下来的双语列表里就是 None（译文段不编号）。"""
    part = getattr(source, "part", None)
    if part is None:
        return None
    context = getattr(part, _CONTEXT_ATTR, None)
    if context is None:
        context = _context_from_existing_shadow(part)
        setattr(part, _CONTEXT_ATTR, context)
    return context.get(source._p)


def _context_from_existing_shadow(part) -> dict:
    """续译：底稿是上次的双语成品，影子列表已经建好。原文段在偶数级（第 1–4 级）的，
    译文段用下一级；在 ilvl 8（第 5 级）的，按原文格式算出号写成文字。"""
    context: dict = {}
    try:
        doc = part.document
    except Exception:
        return context
    numbering = _Numbering(doc)
    if numbering.root is None or not any(numbering.is_shadow(key) for key in numbering.abstracts):
        return context
    counters: dict[tuple[str, int], int] = {}
    for paragraph in document_paragraphs(doc):
        info = _get_paragraph_numbering_info(paragraph)
        if info is None:
            continue
        num_id, ilvl = info
        if not numbering.is_shadow(numbering.abstract_id(num_id)):
            continue
        definitions = numbering.definitions(num_id)
        definition = definitions.get(ilvl)
        if definition is None:
            continue
        for key in list(counters):
            if key[0] == num_id and key[1] > ilvl:
                counters.pop(key, None)
        counters.setdefault((num_id, ilvl), definition.start - 1)
        counters[(num_id, ilvl)] += 1
        if ilvl % 2 == 1:
            continue
        automatic = ilvl < SOURCE_ILVL_FOR_TEXT_RANK  # 译文用下一级自己的格式，号按原文级别数
        written = definitions.get(ilvl + 1, definition) if automatic else definition

        def render(shown: NumberingLevelDefinition) -> str:
            levels = {(num_id, key): value for key, value in {**definitions, ilvl: shown}.items()}  # noqa: B023
            return _format_numbering_label(num_id=num_id, ilvl=ilvl, counters=counters, level_definitions=levels)  # noqa: B023

        if automatic:
            context[paragraph._p] = TranslationNumbering(num_id, ilvl + 1, "", written, existing_label=render(written))
            continue
        numbers: tuple[tuple[str, ...], ...] = ()
        if template_needs_translation(definition.level_text):
            shown = " ".join(match.group(0) for match in _PLACEHOLDER_RE.finditer(definition.level_text))
            bare = replace(definition, level_text=shown)
            numbers = tuple(tuple(render(way).split()) for way in (bare, replace(bare, legal_numbering=True)))
        context[paragraph._p] = TranslationNumbering(None, 0, render(definition), definition, numbers=numbers)
    return context


def _has_exactly(label: str, numbers: tuple[str, ...]) -> bool:
    """``label`` 里正好有这几个编号数字，没有别的数字（换了语言，顺序可能不同）。"""
    for number in sorted(numbers, key=len, reverse=True):
        if not number or number not in label:
            return False
        label = label.replace(number, " ", 1)
    return bool(numbers) and not any(char.isdigit() for char in label)


def apply_translation_numbering(source: Paragraph, translation: Paragraph, text: str) -> str:
    """给刚插好的译文段编号。自动编号的直接写 numPr；写成文字的补上编号级缩进，返回
    带号的译文。``translation`` 已经被 ``_remove_paragraph_numbering`` 关掉了编号。"""
    spec = translation_numbering_for(source)
    if spec is None:
        return text
    if spec.num_id is not None:
        _set_paragraph_numbering(translation, spec.num_id, spec.ilvl)
        return text
    if not spec.label or not (text or "").strip():
        return text
    if spec.level is not None:
        _materialize_numbering_indent(translation, spec.level)
    return with_line_labels(text, [spec.text_label(spec.label)])


def cell_translation_with_labels(paragraphs: list[Paragraph], text: str) -> str:
    """单元格里几段带编号时，整格译文是一段多行文字，没法逐行自动编号：
    行数对得上就在各行前写上按译文格式算好的号。"""
    specs = [translation_numbering_for(paragraph) for paragraph in paragraphs]
    return with_line_labels(text, [spec.text_label(spec.label) if spec else "" for spec in specs])


def existing_translation_labels(paragraphs: list[Paragraph], existing: str) -> list[list[str]]:
    """续译底稿里这几段原文的译文，写入时可能各带什么写成文字的编号（每种写法一份）；都没有就是空列表。
    ``existing`` 是已有译文。

    单元格里几段带编号时，第一次翻译每行都写号，续译时补写的只有第 5 级写号，两种都要认。"""
    specs = [translation_numbering_for(paragraph) for paragraph in paragraphs]
    ways = [[spec.text_label(spec.label) if spec else "" for spec in specs]]
    if len(specs) > 1 or ways[0][0]:  # 只有一段时，自动编号的译文段不写号
        ways.append([spec.first_label(existing.splitlines()) if spec else "" for spec in specs])
    return [labels for labels in ways if any(labels)]
