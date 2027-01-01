"""Word 复核项的「位置」：用户在 Word 里照着能找到的章节写法。

以前复核表写「正文段落 2449」（数的是全文段落、连空行一起算，用户没法数）、「表格 1 /
单元格 7」（单元格是摊平后的序号，不知道哪行哪列）、「文本框 3 / 段落 1」（不知道挂在
哪一章）。这里把任务里已有的内部位置（``body.paragraph[i]``、``table[t].cell[k]``、
``textbox[n].paragraph[j]`` ……）换成结构化的位置：所在章节编号和标题路径、节内第几段
（只数有字的段）、表格第几行第几列、文本框挂在哪一章或封面、页眉页脚、脚注在哪一节。
界面（ui/src/views/tasks.ts）按界面语言把它拼成「3.2 节 · 第 4 段」。

只做显示，不碰译文：标题判定和抽取同一个 ``_detect_heading_level``。旧任务记录没有这个字段，界面照旧
显示原来的位置。复核行的合并键（location_label、section_path）一个字都不改。

不做 Word 页码：docx 里不存真实页码，双语输出后页数也全变了。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from loguru import logger

from core.markup_wrappers import unwrap_wrapper_tags
from core.table_grid import table_row_cells

# 标题开头的章节号：「3.2 Revêtements」「1.1 概述」「3．2」。号后面必须不是数字
# （「2026 年」不算），也不能紧跟单位符号之类——只取纯数字和点。
_SECTION_NUMBER_RE = re.compile(r"^\s*(\d{1,3}(?:[.．]\d{1,3})*)(?:[.．])?(?=[\s　、)）]|$)")
_LOCATION_PARAGRAPH_RE = re.compile(r"^body\.paragraph\[(\d+)\]$")
_LOCATION_CELL_RE = re.compile(r"^table\[(\d+)\]\.cell\[(\d+)\]$")
_LOCATION_CONTROL_RE = re.compile(r"^content_control\[(\d+)\]\.paragraph\[(\d+)\]$")
_LOCATION_REVISION_RE = re.compile(r"^revision\[(\d+)\]$")
_LOCATION_TEXTBOX_RE = re.compile(r"^textbox\[(\d+)\]\.paragraph\[(\d+)\]$")
_LOCATION_NOTE_RE = re.compile(r"^(footnote|endnote)\[(-?\d+)\]\.paragraph\[(\d+)\]$")
_LOCATION_HEADER_FOOTER_RE = re.compile(r"^(header|footer)\[[^\]]*\]\.")
_MAX_PATH_TITLE = 120


def section_number(title: str) -> str:
    """标题开头的数字章节号（「3.2」），没有就空串。全角点换成半角。"""
    match = _SECTION_NUMBER_RE.match(str(title or ""))
    if match is None:
        return ""
    return match.group(1).replace("．", ".")


@dataclass(frozen=True)
class _Section:
    number: str = ""
    title: str = ""
    path: tuple[str, ...] = ()


@dataclass
class _Block:
    """正文里一块（段落或表格）当时所在的章节，以及它在节里的位置。"""

    section: _Section
    before_first_heading: bool
    paragraph: int | None = None
    heading: bool = False
    table: int | None = None
    table_element: object | None = None


@dataclass
class _Layout:
    has_headings: bool = False
    text_paragraphs: int = 0
    blocks: dict = field(default_factory=dict)
    # lxml 的元素包装对象只有在 Python 里还被引用时才保持同一个，存一份防止被回收后
    # 再取到的是另一个对象（字典按对象查就查不到了）。
    keep_alive: list = field(default_factory=list)


def _outline_level(paragraph: Paragraph) -> int | None:
    """段落自己写了大纲级别（w:outlineLvl，0 起）时按它算标题级别；9 是「正文」。"""
    ppr = paragraph._p.pPr
    if ppr is None:
        return None
    node = ppr.find(qn("w:outlineLvl"))
    if node is None:
        return None
    try:
        value = int(node.get(qn("w:val")))
    except (TypeError, ValueError):
        return None
    return value + 1 if 0 <= value <= 8 else None


def _build_layout(doc, *, bilingual_output: bool = False) -> _Layout:
    """``bilingual_output``：成品是双语时每个标题后面紧跟着一段同样式的译文标题，那一段
    不另起一节（否则节名就成了译文，和按原文算的那些行对不上）。"""
    from core.word_document import (
        _HAND_TYPED_TOC_LEADER_RE,
        _collect_numbering_labels,
        _detect_heading_level,
        _heading_text,
        _is_toc_or_field_paragraph,
        _paragraph_source_text,
    )

    body_paragraphs = list(doc.paragraphs)
    numbering_labels = _collect_numbering_labels(doc, body_paragraphs)
    wrapped = {id(paragraph._p): paragraph for paragraph in body_paragraphs}
    layout = _Layout()
    stack: dict[int, str] = {}
    section = _Section()
    in_section = 0
    tables = 0
    # 上一段有字的段落是不是标题、是第几级、号是多少（认双语成品里紧跟的译文标题用）。
    last_heading: tuple[int, str] | None = None

    def heading_level(paragraph: Paragraph, text: str) -> int | None:
        if _is_toc_or_field_paragraph(paragraph) or _HAND_TYPED_TOC_LEADER_RE.search(text):
            return None
        try:
            level = _detect_heading_level(paragraph, numbering_labels)
        except Exception as exc:  # noqa: BLE001 - 认不出就当正文
            logger.debug(f"[复核位置] 认标题失败：{exc!r}")
            level = None
        return level if level is not None else _outline_level(paragraph)

    def visit(element) -> None:
        nonlocal section, in_section, tables, last_heading
        layout.keep_alive.append(element)
        if element.tag == qn("w:p"):
            paragraph = wrapped.get(id(element)) or Paragraph(element, doc._body)
            text = _paragraph_source_text(paragraph)
            level = heading_level(paragraph, text) if text else None
            if level is not None:
                title = " ".join(_heading_text(paragraph, numbering_labels).split())[:_MAX_PATH_TITLE]
                number = section_number(title)
                if (
                    bilingual_output
                    and last_heading is not None
                    and last_heading[0] == level
                    and (not number or number == last_heading[1])
                ):
                    # 双语成品里原文标题后面那一段译文标题：算在本节标题里。
                    layout.blocks[element] = _Block(section, False, paragraph=0, heading=True)
                    return
                last_heading = (level, number)
                for existing in [key for key in stack if key >= level]:
                    stack.pop(existing)
                stack[level] = title
                section = _Section(
                    number=number,
                    title=title,
                    path=tuple(stack[key] for key in sorted(stack)),
                )
                layout.has_headings = True
                in_section = 0
                layout.blocks[element] = _Block(section, False, paragraph=0, heading=True)
                return
            number = None
            if text:
                last_heading = None
                in_section += 1
                layout.text_paragraphs += 1
                number = layout.text_paragraphs if not layout.has_headings else in_section
            layout.blocks[element] = _Block(section, not layout.has_headings, paragraph=number)
            return
        if element.tag == qn("w:tbl"):
            last_heading = None
            tables += 1
            layout.blocks[element] = _Block(
                section, not layout.has_headings, table=tables, table_element=element
            )
            return
        if element.tag == qn("w:sdt"):
            content = element.find(qn("w:sdtContent"))
            if content is None:
                return
            for child in content.iterchildren():
                visit(child)

    for child in doc.element.body.iterchildren():
        visit(child)
    return layout


def _table_cell_positions(table_element) -> list[tuple[int, int]]:
    """``table[t].cell[k]`` 的 k 是 ``_iter_unique_table_cells`` 摊平后的序号（合并单元格
    只算一次，嵌套表格的格子接在外层那格后面）。按同样的顺序把整张表数一遍，第 k 项就是
    第 k 格的（行, 列）；嵌套表格里的格子报外层那一格的行列。

    整张表一次数完、由 :class:`WordPositionFinder` 按表记住：每条复核项各数一遍时，一张
    几千格的长表（工程量清单）配上千条复核项要几十秒，任务一直挂在「全部文件已生成」后面。"""
    from docx.table import Table

    from core.word_document import _iter_unique_table_cells

    table = Table(table_element, None)
    seen: set = set()
    positions: list[tuple[int, int]] = []
    for row_index, cells in enumerate(table_row_cells(table)):
        row_seen: set = set()
        # 每个网格列一项（横向合并的格子重复出现），所以下标就是用户看到的第几列。
        for grid_index, cell in enumerate(cells):
            if cell._tc in row_seen:
                continue
            row_seen.add(cell._tc)
            if cell._tc in seen:
                continue
            seen.add(cell._tc)
            spot = (row_index + 1, grid_index + 1)
            positions.append(spot)
            for nested in cell.tables:
                positions.extend(spot for _ in _iter_unique_table_cells(nested, seen))
    return positions


class WordPositionFinder:
    """一份 docx 的位置查询：只解析一次，按内部位置串逐条查。"""

    def __init__(self, path: str | Path, *, bilingual_output: bool = False):
        self._doc = unwrap_wrapper_tags(Document(str(path)))
        self._layout = _build_layout(self._doc, bilingual_output=bilingual_output)
        # doc.paragraphs / doc.tables 每读一次都重新包一遍全文，几百条复核项时只取一次。
        self._paragraphs = list(self._doc.paragraphs)
        self._tables = list(self._doc.tables)
        self._textboxes: list | None = None
        self._controls: list | None = None
        self._revisions: list | None = None
        self._notes: dict[tuple[str, str], object] | None = None
        self._cell_positions: dict[int, list[tuple[int, int]]] = {}

    # 找元素挂在正文的哪一块上（段落、表格、内容控件里的段落）。
    def _block_of(self, element) -> _Block | None:
        node = element
        while node is not None:
            block = self._layout.blocks.get(node)
            if block is not None:
                return block
            node = node.getparent()
        return None

    def _section_fields(self, block: _Block | None) -> dict:
        fields: dict = {"has_headings": self._layout.has_headings}
        if block is None:
            return fields
        if block.before_first_heading and self._layout.has_headings:
            fields["before_first_heading"] = True
            return fields
        if block.section.title:
            fields["section_number"] = block.section.number
            fields["section_title"] = block.section.title
            fields["section_path"] = list(block.section.path)
        return fields

    def _paragraph_fields(self, block: _Block | None) -> dict:
        fields = self._section_fields(block)
        if block is None:
            return fields
        if block.heading:
            fields["heading"] = True
        elif block.paragraph is not None:
            fields["paragraph"] = block.paragraph
            if not self._layout.has_headings:
                fields["paragraph_total"] = self._layout.text_paragraphs
        return fields

    def _cell_count(self, table_index: int) -> int:
        from core.word_document import _iter_unique_table_cells

        if not hasattr(self, "_cell_counts"):
            self._cell_counts: dict[int, int] = {}
        if table_index not in self._cell_counts:
            self._cell_counts[table_index] = sum(1 for _ in _iter_unique_table_cells(self._tables[table_index]))
        return self._cell_counts[table_index]

    def _textbox_elements(self) -> list:
        if self._textboxes is None:
            from core.word_embedded_text import _inside_fallback

            self._textboxes = [
                box for box in self._doc.element.body.iter(qn("w:txbxContent")) if not _inside_fallback(box)
            ]
        return self._textboxes

    def _note_reference(self, kind: str, note_id: str):
        if self._notes is None:
            self._notes = {}
            for tag, name in (("w:footnoteReference", "footnote"), ("w:endnoteReference", "endnote")):
                for ref in self._doc.element.body.iter(qn(tag)):
                    self._notes.setdefault((name, str(ref.get(qn("w:id")))), ref)
        return self._notes.get((kind, note_id))

    def locate(self, location: str, *, cells_across_tables: bool = False) -> dict | None:
        """内部位置串 → 结构化位置；认不出返回 None（界面照旧显示原来的位置）。

        ``cells_across_tables``：``table[t].cell[k]`` 的 k 是全文连着数的（补译计划、成品体检，
        core/word_coverage.py），不是每张表从 0 起（抽取那一步）。"""
        raw = str(location or "").strip()
        if not raw:
            return None
        try:
            return self._locate(raw, cells_across_tables)
        except Exception as exc:  # noqa: BLE001 - 位置只是显示，查不到不能拖垮任务收尾
            logger.debug(f"[复核位置] {raw} 查询失败：{exc!r}")
            return None

    def _locate(self, raw: str, cells_across_tables: bool) -> dict | None:
        match = _LOCATION_PARAGRAPH_RE.match(raw)
        if match:
            paragraphs = self._paragraphs
            index = int(match.group(1))
            if index >= len(paragraphs):
                return None
            return {"kind": "paragraph", **self._paragraph_fields(self._block_of(paragraphs[index]._p))}

        match = _LOCATION_CELL_RE.match(raw)
        if match:
            tables = self._tables
            index = int(match.group(1))
            if index >= len(tables):
                return None
            block = self._block_of(tables[index]._tbl)
            fields = {"kind": "table_cell", **self._section_fields(block)}
            if block is not None and block.table is not None:
                fields["table"] = block.table
            cell_index = int(match.group(2))
            if cells_across_tables:
                cell_index -= sum(self._cell_count(earlier) for earlier in range(index))
            if index not in self._cell_positions:
                self._cell_positions[index] = _table_cell_positions(tables[index]._tbl)
            positions = self._cell_positions[index]
            if 0 <= cell_index < len(positions):
                fields["row"], fields["column"] = positions[cell_index]
            return fields

        match = _LOCATION_CONTROL_RE.match(raw) or _LOCATION_REVISION_RE.match(raw)
        if match:
            element = self._control_or_revision_paragraph(raw, match)
            if element is None:
                return None
            kind = "content_control" if raw.startswith("content_control") else "revision"
            return {"kind": kind, **self._paragraph_fields(self._block_of(element))}

        match = _LOCATION_TEXTBOX_RE.match(raw)
        if match:
            boxes = self._textbox_elements()
            index = int(match.group(1))
            if index >= len(boxes):
                return None
            fields = self._section_fields(self._block_of(boxes[index]))
            return {"kind": "textbox", **fields}

        match = _LOCATION_NOTE_RE.match(raw)
        if match:
            kind, note_id = match.group(1), match.group(2)
            fields: dict = {"kind": kind, "note": note_id}
            reference = self._note_reference(kind, note_id)
            if reference is not None:
                fields.update(self._section_fields(self._block_of(reference)))
            return fields

        match = _LOCATION_HEADER_FOOTER_RE.match(raw)
        if match:
            return {"kind": match.group(1), "textbox": ".textbox[" in raw}
        return None

    def _control_or_revision_paragraph(self, raw: str, match):
        body = self._doc.element.body
        if raw.startswith("content_control"):
            if self._controls is None:
                from core.word_revisions import content_control_paragraph_entries, toc_controls

                self._controls = content_control_paragraph_entries(body, excluded=toc_controls(body))
            control, paragraph = int(match.group(1)), int(match.group(2))
            for entry, control_index, paragraph_index in self._controls:
                if control_index == control and paragraph_index == paragraph:
                    return entry._p
            return None
        if self._revisions is None:
            from core.word_revisions import revision_layout

            self._revisions = list(revision_layout(self._doc).units)
        index = int(match.group(1))
        if index >= len(self._revisions):
            return None
        return self._revisions[index].paragraph


def attach_word_positions(issues: list[dict], documents: dict[str, Path], outputs: dict[str, Path] | None = None) -> int:
    """给复核项补上 ``position``（就地改）。``documents``：文件标识 → 抽取时读的那份 docx
    （预处理后的工作副本，位置串就是按它数的）；``outputs``：成品文档，成品体检的条目
    （location_label 以「输出」开头）按它查。只打开有复核项的文件，每份只解析一次。

    返回补上了几条。任何一份打不开都跳过，不影响任务结果。"""
    finders: dict[tuple[Path, bool], WordPositionFinder | None] = {}
    attached = 0
    for issue in issues:
        if not isinstance(issue, dict) or issue.get("position"):
            continue
        location = str(issue.get("location") or "")
        if not location or location in {"document", "output.coverage"}:
            continue
        identity = str(issue.get("file") or "")
        on_output = str(issue.get("location_label") or "").startswith("输出")
        path = (outputs or {}).get(identity) if on_output else documents.get(identity)
        if path is None:
            continue
        key = (Path(path), on_output)
        if key not in finders:
            try:
                finders[key] = WordPositionFinder(key[0], bilingual_output=on_output) if key[0].exists() else None
            except Exception as exc:  # noqa: BLE001 - 打不开就不显示新位置
                logger.debug(f"[复核位置] 打不开 {key[0].name}：{exc!r}")
                finders[key] = None
        finder = finders[key]
        if finder is None:
            continue
        position = finder.locate(location, cells_across_tables=issue.get("cell_numbering") == "document")
        if not position:
            continue
        if on_output:
            # 成品是双语时一段原文后面跟着一段译文，节内段数和原文对不上，只给章节和表格行列。
            position.pop("paragraph", None)
            position.pop("paragraph_total", None)
            position["output"] = True
        issue["position"] = position
        attached += 1
    return attached


def describe_position_zh(position: dict | None) -> str:
    """报告（Markdown）里用的一句中文位置。界面那边由 tasks.ts 按界面语言拼。"""
    if not position:
        return ""
    kind = str(position.get("kind") or "")
    if kind in {"header", "footer"}:
        area = "页眉" if kind == "header" else "页脚"
        return f"{area} · 文本框" if position.get("textbox") else area
    if position.get("before_first_heading"):
        section = "封面"
    elif position.get("section_number"):
        section = f"{position['section_number']} 节"
    else:
        section = str(position.get("section_title") or "")
    if kind in {"footnote", "endnote"}:
        label = f"{'脚注' if kind == 'footnote' else '尾注'} {position.get('note') or ''}".strip()
        return f"{label}（在 {section}）" if section else label
    if kind == "textbox":
        return f"{section} · 文本框" if section else "文本框"
    if kind == "table_cell":
        parts = []
        if position.get("table"):
            parts.append(f"表 {position['table']}")
        if position.get("row"):
            parts.append(f"第 {position['row']} 行")
        if position.get("column"):
            parts.append(f"第 {position['column']} 列")
        cell = " ".join(parts)
        return " · ".join(part for part in (section, cell) if part)
    if position.get("heading"):
        return f"{section} · 本节标题" if section else "本节标题"
    paragraph = position.get("paragraph")
    if paragraph and position.get("paragraph_total"):
        return f"第 {paragraph} 段（共 {position['paragraph_total']} 段）"
    if paragraph:
        return f"{section} · 第 {paragraph} 段" if section else f"第 {paragraph} 段"
    return section
