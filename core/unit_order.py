"""翻译单元的先后和所在的块（翻译升级工作包 2a，细则第四节）。

以前待译文字收进一个集合再转成列表送去分批。集合不记先后，而且每次启动顺序都不一样：
同一份文件两次任务的分批不同，相邻的几句常常落在不同的批里。

这里在旁边建一份按原文查的表（``UnitOrder``）：每条文字第一次出现的位置是它的「家」，
记下先后、所在的文件、所在的块（一个章节、一张表、一个表格区）和类型。去重照旧，
「相同内容只翻一次」不变；翻译接口仍然是「原文 → 译文」，这一步不动它。

分批（``plan_batches``）按这个先后走：批不跨文件，尽量不跨块；一个块凑不满一批时，可以
和同一上级下的下一个小块合批，跨了上级就另起一批。
"""

from __future__ import annotations

import functools
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from loguru import logger

from core import prompt_v2
from core.file_reads import FileReads, KeptReads
from core.markup_wrappers import unwrap_wrapper_tags
from core.table_grid import table_row_cells
from translator_adapter import labels

if TYPE_CHECKING:
    from core.context_pack import ContextPack

T = TypeVar("T")

# 类型（细则 4.2）用全应用一张的类型词表（translator_adapter.labels，细则 10.7）。
# 这里的名字只是旧名的别名，留着给已有的调用和测试。
KIND_TITLE = labels.TITLE
KIND_HEADING = labels.HEADING
KIND_PARAGRAPH = labels.PARAGRAPH
KIND_LIST_ITEM = labels.LIST_ITEM
KIND_HEADER = labels.TABLE_HEADER  # 表头
KIND_CELL = labels.TABLE_CELL
KIND_LABEL = labels.FORM_LABEL  # 表单里的标签格
KIND_TEXT = labels.PARAGRAPH  # 成段的文字（Excel 里一列长文字）
KIND_TABLE_CELL = labels.TABLE_CELL  # Word 表格里的格子
KIND_TEXTBOX = labels.TEXTBOX
KIND_COMMENT = labels.COMMENT
KIND_OTHER = labels.OTHER

# 没有标题、也没有编号条款的 Word 文档：每多少段算一块（细则 4.2）。
PLAIN_BLOCK_PARAGRAPHS = 30
# Word 按几级标题分章节（细则 4.2：一到三级）。
MAX_BLOCK_HEADING_LEVEL = 3


# 有序组批时随提示词附上的说明。尺子第一遍（2026-12-02）：法译中里「以下简称 MOA」和用到
# MOA 的句子进了同一批，模型就照抄 MOA、PV、OS，不再译出意思；两遍都一样。这一段把
# 「前面定义过的简称要译出意思」说清楚，并提醒相邻词条各自独立翻译（细则 4.4 的新风险）。
ORDER_NOTE = (
    "本批词条按原文的先后排列，相邻的词条在原文里也挨在一起，可以借前后词条理解意思，"
    "但每个词条仍然只译它自己的内容，不要把相邻词条的内容并进来。"
    "原文前面定义过的简称或字母缩写（如「以下简称 MOA」），在后面的词条里要译成它所指的"
    "目标语言说法，不要只照抄字母缩写；型号、单位、标准号这类代号照旧原样保留。"
)


def with_order_note(prompt: str) -> str:
    """有序组批时把上面那段说明接进提示词的固定段。"""
    from core.prompt_cache import append_head_block

    # 第二版已经写在内置规则和返回格式里。
    return prompt if prompt_v2.on() else append_head_block(prompt, ORDER_NOTE)


@dataclass(frozen=True)
class UnitPlace:
    """一条文字的「家」：它第一次出现的位置。"""

    seq: int
    file: int
    block: tuple
    parent: tuple
    kind: str


class UnitOrder:
    """按原文查的先后表。先登记的为准（一条文字的家是它第一次出现的位置）。"""

    def __init__(self) -> None:
        self._places: dict[str, UnitPlace] = {}

    def __len__(self) -> int:
        return len(self._places)

    def __contains__(self, text: object) -> bool:
        return text in self._places

    def add(self, text: str, *, file: int, block: tuple, parent: tuple, kind: str) -> bool:
        if not text or text in self._places:
            return False
        self._places[text] = UnitPlace(len(self._places), file, block, parent, kind)
        return True

    def place(self, text: str) -> UnitPlace | None:
        return self._places.get(text)

    def entries(self) -> list[tuple[str, UnitPlace]]:
        """(文字, 家)，按先后。"""
        return sorted(self._places.items(), key=lambda pair: pair[1].seq)

    def sort(self, texts: Iterable[str]) -> list[str]:
        """按先后排好。没登记过的排在最后，按文字本身排，保证每次都一样。"""
        known: list[tuple[int, str]] = []
        unknown: list[str] = []
        for text in dict.fromkeys(texts):
            place = self._places.get(text)
            if place is None:
                unknown.append(text)
            else:
                known.append((place.seq, text))
        known.sort()
        return [text for _seq, text in known] + sorted(unknown)

    def summary(self) -> dict:
        """过程记录用：多少条、多少块、各类型多少条。不含文字。"""
        return {
            "units": len(self._places),
            "blocks": len({place.block for place in self._places.values()}),
            "files": len({place.file for place in self._places.values()}),
            "kinds": dict(Counter(place.kind for place in self._places.values())),
        }


def log_summary(order: UnitOrder, label: str, elapsed: float) -> None:
    info = order.summary()
    logger.info(
        f"[有序组批] {label}：{info['units']} 条，{info['blocks']} 个块，"
        f"{info['files']} 个文件，用时 {elapsed:.2f} 秒；类型 {info['kinds']}"
    )


# ---------------------------------------------------------------------------
# 分批
# ---------------------------------------------------------------------------


def _related(a: UnitPlace, b: UnitPlace) -> bool:
    """两个块能不能进同一批：同一文件，并且同一上级，或者一个是另一个的上级。"""
    if a.file != b.file:
        return False
    return a.block == b.block or a.parent == b.parent or a.block == b.parent or b.block == a.parent


def plan_batches(
    items: Sequence[T],
    *,
    place_of: Callable[[T], UnitPlace | None],
    size_of: Callable[[T], int],
    max_items: int,
    max_chars: int,
    single_threshold: int,
) -> list[list[T]]:
    """按先后分批。``items`` 已经排好序。

    - 原有的上限照旧：每批条数、每批字数；单条够长（``single_threshold``）的自己一批。
    - 批不跨文件；换到不相干的块（不同上级）另起一批。
    - 换到相干的块（同一上级下的下一个小块）时，这个块剩下的部分整块放得进这一批才合，
      放不进就另起一批，免得一个块被无谓地劈在两批里。
    """
    cursor = BatchCursor(items, place_of=place_of, size_of=size_of)
    batches: list[list[T]] = []
    while not cursor.done:
        batches.append(cursor.take(max_items, max_chars, single_threshold))
    return batches


class BatchCursor(Generic[T]):
    """一批一批地切（``plan_batches`` 的逐批版）。

    每次 ``take`` 按当时给的上限切下一批，所以上限可以中途变（批大小自适应，工作包 3b）。
    上限不变时，切出来的批和 ``plan_batches`` 一模一样。不是线程安全的，调用方自己加锁。
    """

    def __init__(
        self,
        items: Sequence[T],
        *,
        place_of: Callable[[T], UnitPlace | None],
        size_of: Callable[[T], int],
    ) -> None:
        self._items = list(items)
        self._places = [place_of(item) for item in self._items]
        self._sizes = [max(0, int(size_of(item))) for item in self._items]
        count = len(self._items)
        # 每个位置起、同一个块连续还剩几条、多少字（块的这一段）。
        self._run_items = [0] * count
        self._run_chars = [0] * count
        for index in range(count - 1, -1, -1):
            self._run_items[index] = 1
            self._run_chars[index] = self._sizes[index]
            if index + 1 < count:
                here, after = self._places[index], self._places[index + 1]
                same_run = (
                    here is not None
                    and after is not None
                    and here.file == after.file
                    and here.block == after.block
                )
                if same_run:
                    self._run_items[index] += self._run_items[index + 1]
                    self._run_chars[index] += self._run_chars[index + 1]
        self.position = 0

    def __len__(self) -> int:
        return len(self._items)

    @property
    def done(self) -> bool:
        return self.position >= len(self._items)

    def take(self, max_items: int, max_chars: int, single_threshold: int) -> list[T]:
        """切下一批（已经切完时是空列表）。"""
        end = self._next_end(self.position, max_items, max_chars, single_threshold)
        batch = self._items[self.position:end]
        self.position = end
        return batch

    def count_left(self, max_items: int, max_chars: int, single_threshold: int) -> int:
        """按这组上限，剩下的还要切几批（不动当前位置）。"""
        position, count = self.position, 0
        while position < len(self._items):
            position = self._next_end(position, max_items, max_chars, single_threshold)
            count += 1
        return count

    def _next_end(self, start: int, max_items: int, max_chars: int, single_threshold: int) -> int:
        item_limit = max(1, int(max_items or 1))
        char_limit = max(1, int(max_chars or 1))
        single = max(1, int(single_threshold or 1))
        places, sizes = self._places, self._sizes
        count = 0
        current_chars = 0
        current_place: UnitPlace | None = None
        index = start
        while index < len(self._items):
            place = places[index]
            size = sizes[index]
            if size >= single:
                return index if count else index + 1
            if count and place is not None and current_place is not None and place.block != current_place.block:
                if not _related(current_place, place):
                    return index
                room_items = item_limit - count
                room_chars = char_limit - current_chars
                if self._run_items[index] > room_items or self._run_chars[index] > room_chars:
                    return index
            elif count and (place is None) != (current_place is None):
                return index
            if count and (count >= item_limit or current_chars + size > char_limit):
                return index
            count += 1
            current_chars += size
            if place is not None:
                current_place = place
            index += 1
        return index


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------

_EXCEL_ROLE_KIND = {
    "title": KIND_TITLE,
    "header": KIND_HEADER,
    "data": KIND_CELL,
    "value": KIND_CELL,
    "label": KIND_LABEL,
    "text": KIND_TEXT,
    "other": KIND_CELL,
}


def _region_cells_columnwise(layout: Any, region: Any) -> list[tuple[int, int]]:
    """普通表、交叉表按列排：表名、表头（按行），然后同一个表格区里一列一列从上到下。

    「同一列」是这个表格区里的同一列，不是整个工作表的那一列。折成几栏的清单一栏一栏来。
    """
    sheet = layout.sheet
    r1, c1, r2, c2 = region.box
    out: list[tuple[int, int]] = []
    if region.title_cell is not None:
        out.append(region.title_cell)
    header_rows = sorted(region.header_rows)
    data_start = (header_rows[-1] + 1) if header_rows else r1
    for r in range(r1, data_start):
        for c in range(c1, c2 + 1):
            if (r, c) != region.title_cell and sheet.content(r, c) is not None:
                out.append((r, c))
    bands = list(region.bands) or [(c1, c2)]
    covered: set[int] = set()
    for a, b in bands:
        for c in range(a, b + 1):
            covered.add(c)
            for r in range(data_start, r2 + 1):
                if (r, c) != region.title_cell and sheet.content(r, c) is not None:
                    out.append((r, c))
    for c in range(c1, c2 + 1):
        if c in covered:
            continue
        for r in range(data_start, r2 + 1):
            if (r, c) != region.title_cell and sheet.content(r, c) is not None:
                out.append((r, c))
    return out


def _excel_region_order(regions: list) -> list:
    """表格区的先后：从上到下、从左到右；表下的「注」紧跟在它所属的表后面。"""
    notes: dict[int, list] = {}
    main: list = []
    for region in regions:
        if region.attached_to is not None:
            notes.setdefault(region.attached_to, []).append(region)
        else:
            main.append(region)
    main.sort(key=lambda region: (region.min_row, region.min_col))
    out: list = []
    seen: set[int] = set()
    for region in main:
        out.append(region)
        seen.add(region.index)
        for note in sorted(notes.get(region.index, []), key=lambda r: (r.min_row, r.min_col)):
            out.append(note)
            seen.add(note.index)
    for region in sorted(regions, key=lambda r: (r.min_row, r.min_col)):
        if region.index not in seen:
            out.append(region)
    return out


def register_excel_file(
    order: UnitOrder,
    *,
    file_index: int,
    reads: FileReads,
    texts: Iterable[str],
    batch_items: int,
    batch_chars: int,
    sheet_names: Iterable[str] = (),
    embedded: Iterable[tuple[str, str, str]] = (),
    pack: ContextPack | None = None,
) -> None:
    """登记一个 Excel 文件里待译的文字。

    ``texts`` 是这个文件要翻的文字。``embedded`` 是文本框和批注
    （(种类, 工作表, 文字)，按读出的先后）。找不到所在格子的文字排在这个文件最后。
    ``pack``（工作包 3a）：顺带把每处文字的位置、表头登记进上下文包。
    """
    from core.sheet_regions import HIGH, KIND_CROSSTAB, KIND_TABLE, detect_regions, read_workbook_grids

    wanted = [text for text in dict.fromkeys(texts) if text]
    wanted_set = set(wanted)
    pending = set(wanted)
    only_sheets = set(sheet_names)
    item_limit = max(1, int(batch_items or 1))
    char_limit = max(1, int(batch_chars or 1))
    try:
        grids = reads.get("grids", lambda: read_workbook_grids(reads.path))
        reads.cells = sum(len(grid.cells) for _, grid in grids)
    except Exception as exc:  # noqa: BLE001 - 读不出来就按收集的先后，不影响翻译
        logger.info(f"[有序组批] 读不了工作表结构，第 {file_index + 1} 个文件按收集的先后：{exc!r}")
        grids = []

    for sheet_number, (sheet_name, grid) in enumerate(grids):
        if only_sheets and sheet_name not in only_sheets:
            continue
        if not pending and pack is None:
            break
        sheet_key = (file_index, "sheet", sheet_number)
        try:
            layout = reads.get(("regions", sheet_number), functools.partial(detect_regions, grid))
        except Exception as exc:  # noqa: BLE001 - 切不开就整个工作表按从上到下、从左到右
            logger.info(f"[有序组批] 第 {sheet_number + 1} 个工作表切表失败，按行排：{exc!r}")
            layout = None

        def text_at(coord: tuple[int, int]) -> str:
            info = grid.cells.get(coord)
            return info.text if info is not None and info.kind == "text" else ""

        placed: set[tuple[int, int]] = set()
        sheet_place = f"工作表「{sheet_name}」"
        if layout is not None:
            for region in _excel_region_order(list(layout.regions)):
                block = (*sheet_key, "region", region.index)
                coords = layout.ordered_cells(region.index)
                new_texts = [text_at(xy) for xy in coords]
                new_texts = [t for t in dict.fromkeys(new_texts) if t in pending]
                fits = len(new_texts) <= item_limit and sum(len(t) for t in new_texts) <= char_limit
                if (
                    not fits
                    and region.confidence == HIGH
                    and region.kind in (KIND_TABLE, KIND_CROSSTAB)
                ):
                    coords = _region_cells_columnwise(layout, region)
                region_place = _excel_region_place(sheet_place, region, text_at)
                for xy in coords:
                    placed.add(xy)
                    text = text_at(xy)
                    if pack is not None and text in wanted_set:
                        _note_excel_cell(pack, text, layout, xy, region, region_place, text_at)
                    if text not in pending:
                        continue
                    role = layout.context_for(*xy).role
                    order.add(
                        text,
                        file=file_index,
                        block=block,
                        parent=sheet_key,
                        kind=_EXCEL_ROLE_KIND.get(role, KIND_CELL),
                    )
                    pending.discard(text)
        # 没归进任何表格区的格子：这个工作表的「其他」块，从上到下、从左到右。
        for xy in sorted(grid.cells):
            if xy in placed:
                continue
            text = text_at(xy)
            if pack is not None and text in wanted_set:
                pack.note(text, place=(sheet_place,), cross_blocks=False)
            if text in pending:
                order.add(text, file=file_index, block=(*sheet_key, "other"), parent=sheet_key, kind=KIND_CELL)
                pending.discard(text)

    for kind, sheet, text in embedded:
        if pack is not None and text in wanted_set:
            pack.note(text, place=(f"工作表「{sheet}」", "批注" if kind == "comment" else "文本框"), cross_blocks=False)
        if text in pending:
            order.add(
                text,
                file=file_index,
                block=(file_index, "embedded", kind, sheet),
                parent=(file_index, "embedded"),
                kind=KIND_COMMENT if kind == "comment" else KIND_TEXTBOX,
            )
            pending.discard(text)

    # 找不到所在格子的（比如补译底稿里原文和旧译文挤在一格）：按文字本身排，保证每次都一样。
    for text in sorted(text for text in wanted if text in pending):
        order.add(text, file=file_index, block=(file_index, "rest"), parent=(file_index,), kind=KIND_OTHER)


def _excel_region_place(sheet_place: str, region: Any, text_at: Callable[[tuple[int, int]], str]) -> tuple[str, ...]:
    title = text_at(region.title_cell) if region.title_cell is not None else ""
    return (sheet_place, f"表「{title}」") if title else (sheet_place,)


def _note_excel_cell(
    pack: ContextPack,
    text: str,
    layout: Any,
    xy: tuple[int, int],
    region: Any,
    region_place: tuple[str, ...],
    text_at: Callable[[tuple[int, int]], str],
) -> None:
    """一格登记进上下文包（细则 6.3）：把握高明说表头和行，中只说附近的格子，低只带位置。"""
    from core.sheet_regions import (
        HIGH,
        KIND_CROSSTAB,
        KIND_FORM,
        KIND_TABLE,
        KIND_TRANSPOSED,
        MEDIUM,
        ROLE_DATA,
        ROLE_HEADER,
        ROLE_TITLE,
        ROLE_VALUE,
    )

    ctx = layout.context_for(*xy)
    # 前后文不跨表格区：并排的另一张表不是这张表的上下文。
    note = functools.partial(pack.note, cross_blocks=False)
    if ctx.role == ROLE_TITLE:
        note(text, place=region_place[:1], skeleton=True)
        return
    if ctx.role == ROLE_HEADER:
        note(text, place=region_place, skeleton=True, neighbours=False)
        return
    tabular = region.kind in (KIND_TABLE, KIND_CROSSTAB, KIND_TRANSPOSED)
    if ctx.role == ROLE_DATA and tabular and region.confidence == HIGH:
        header = " > ".join(t for t in (text_at(a) for a in ctx.column_header) if t)
        row_anchor = ctx.row_header if ctx.row_header is not None else ctx.row_title
        note(
            text,
            place=region_place,
            header=header or None,
            row=text_at(row_anchor) if row_anchor is not None else None,
            neighbours=False,
        )
        return
    if ctx.role == ROLE_DATA and tabular and region.confidence == MEDIUM:
        note(
            text,
            place=region_place,
            near_top=text_at(ctx.column_top) if ctx.column_top is not None else None,
            near_left=text_at(ctx.row_title) if ctx.row_title is not None else None,
            neighbours=False,
        )
        return
    if ctx.role == ROLE_VALUE and region.kind == KIND_FORM and region.confidence in (HIGH, MEDIUM):
        note(
            text,
            place=region_place,
            label=text_at(ctx.label) if ctx.label is not None else None,
            neighbours=False,
        )
        return
    note(text, place=region_place)


def build_excel_order(
    files: Sequence[tuple[str | Path, Iterable[str], Iterable[str]]],
    *,
    batch_items: int,
    batch_chars: int,
    pack: ContextPack | None = None,
    kept: KeptReads | None = None,
    keep: bool = False,
) -> UnitOrder:
    """整个 Excel 任务的先后表。``files``：(读格子用的路径, 待译文字, 只看哪些工作表)。

    ``pack``（工作包 3a）：同一遍读结构时顺带登记位置和表头，最后按先后表建好前后文。
    ``kept``：同一任务上一遍读好的表结构，用完清空；``keep``：这一遍读的留给下一遍。
    """
    from core.xlsx_embedded_text import collect_embedded_units

    kept = kept or KeptReads()
    started = time.monotonic()
    order = UnitOrder()
    for index, (path, texts, sheet_names) in enumerate(files):
        texts = list(texts)
        if not texts:
            continue
        reads = kept.take(path)
        try:
            units = reads.get("embedded", functools.partial(collect_embedded_units, path, shapes=True, comments=True))
            embedded = [(unit.kind, unit.sheet, unit.text.strip()) for unit in units]
        except Exception as exc:  # noqa: BLE001 - 文本框读不出来就排在文件最后
            logger.debug(f"[有序组批] 读文本框和批注失败：{exc!r}")
            embedded = []
        register_excel_file(
            order,
            file_index=index,
            reads=reads,
            texts=texts,
            batch_items=batch_items,
            batch_chars=batch_chars,
            sheet_names=sheet_names,
            embedded=embedded,
            pack=pack,
        )
        if keep:
            kept.keep(reads)
    if not keep:
        kept.clear()  # 有的文件这一遍没有要翻的了，没人来拿
    if pack is not None:
        pack.attach_order(order)
    log_summary(order, "Excel", time.monotonic() - started)
    return order


# ---------------------------------------------------------------------------
# Word
# ---------------------------------------------------------------------------

# 没有标题样式的文档按编号条款分块：「第三条」「Article 5」「ARTICLE V」「Art. 12」。
_CLAUSE_RE = re.compile(
    r"^(?:第[零〇一二两三四五六七八九十百千0-9０-９]+条"
    r"|(?:article|art\.)\s*(?:\d+|[ivxlc]+)\b"
    r"|§\s*\d+)",
    re.IGNORECASE,
)
_PARAGRAPH_RE = re.compile(r"^body\.paragraph\[(\d+)\]$")
_TABLE_RE = re.compile(r"^table\[(\d+)\](?:\.cell\[(\d+)\])?")


@dataclass
class WordBodyLayout:
    """一份 Word 正文的块：每个顶层段落、每张顶层表格在文档里的先后和所在的块。"""

    paragraph_pos: dict[int, int]
    paragraph_block: dict[int, tuple]
    paragraph_parent: dict[int, tuple]
    paragraph_kind: dict[int, str]
    table_pos: dict[int, int]
    table_block: dict[int, tuple]
    table_parent: dict[int, tuple]
    # 上下文包（工作包 3a）用：标题路径、表格每格的表头、整份文件里每段文字出现几次。
    paragraph_path: dict[int, tuple[str, ...]] = field(default_factory=dict)
    table_path: dict[int, tuple[str, ...]] = field(default_factory=dict)
    cell_facts: dict[tuple[int, int], dict] = field(default_factory=dict)
    text_places: dict[str, list[tuple[str, ...]]] = field(default_factory=dict)


def word_body_layout(path: str | Path, file_index: int, *, with_context: bool = False) -> WordBodyLayout:
    """按一到三级标题分章节；没有标题按编号条款；都没有就每 30 段一块。表是所在章节下的子块。"""
    from docx import Document

    from core.word_document import (
        _collect_numbering_labels,
        _detect_heading_level,
        _heading_text,
        _is_toc_or_field_paragraph,
        _iter_body_block_items,
        _paragraph_source_text,
    )

    doc = unwrap_wrapper_tags(Document(str(path)))
    paragraphs = list(doc.paragraphs)
    numbering_labels = _collect_numbering_labels(doc, paragraphs)
    levels: dict[int, int] = {}
    for index, paragraph in enumerate(paragraphs):
        try:
            if _is_toc_or_field_paragraph(paragraph):
                continue
            level = _detect_heading_level(paragraph, numbering_labels)
        except Exception as exc:  # noqa: BLE001 - 认不出就当正文
            logger.debug(f"[有序组批] 认标题失败：{exc!r}")
            continue
        if level is not None and level <= MAX_BLOCK_HEADING_LEVEL:
            levels[index] = level
    mode = "heading"
    if not levels:
        for index, paragraph in enumerate(paragraphs):
            if _CLAUSE_RE.match(_heading_text(paragraph, numbering_labels).strip()):
                levels[index] = 1
        mode = "clause" if len(levels) >= 2 else "plain"
        if mode == "plain":
            levels = {}

    root = (file_index, "body", ())
    root_parent = (file_index,)
    layout = WordBodyLayout({}, {}, {}, {}, {}, {}, {})
    stack: list[tuple[int, int]] = []  # (级别, 标题段落下标)
    plain_count = 0

    def current_block() -> tuple[tuple, tuple]:
        if mode == "plain":
            chunk = plain_count // PLAIN_BLOCK_PARAGRAPHS
            return (file_index, "body", ("chunk", chunk)), root
        if not stack:
            return root, root_parent
        ids = tuple(index for _level, index in stack)
        parent = (file_index, "body", ids[:-1]) if len(ids) > 1 else root
        return (file_index, "body", ids), parent

    def heading_path(exclude: int | None = None) -> tuple[str, ...]:
        if not with_context or mode == "plain":
            return ()
        out = []
        for _level, heading in stack:
            if heading == exclude:
                continue
            text = _heading_text(paragraphs[heading], numbering_labels).strip()
            if text:
                out.append(text)
        return tuple(out)

    for position, (kind, index) in enumerate(_iter_body_block_items(doc)):
        if kind == "paragraph":
            level = levels.get(index)
            if level is not None:
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, index))
            block, parent = current_block()
            if with_context:
                # 标题自己的位置是它的上级标题路径（细则 6.2「这批是标题」）。
                layout.paragraph_path[index] = heading_path(exclude=index if level is not None else None)
            layout.paragraph_pos[index] = position
            layout.paragraph_block[index] = block
            layout.paragraph_parent[index] = parent
            if level is not None:
                layout.paragraph_kind[index] = KIND_HEADING
            elif id(paragraphs[index]) in numbering_labels:
                layout.paragraph_kind[index] = KIND_LIST_ITEM
            else:
                layout.paragraph_kind[index] = KIND_PARAGRAPH
            if mode == "plain" and index < len(paragraphs) and _paragraph_source_text(paragraphs[index]):
                plain_count += 1
        else:
            chapter, _parent = current_block()
            layout.table_pos[index] = position
            layout.table_block[index] = (file_index, "table", index)
            layout.table_parent[index] = chapter
            if with_context:
                layout.table_path[index] = heading_path()
    if with_context:
        _word_context_facts(doc, paragraphs, layout)
    return layout


# Word 表格的表头（细则 6.3 最后一张表「Word 里的表」）【初始值】
WORD_HEADER_TEXT_MAX = 20  # 表头格的文字上限（折算字数）
WORD_HEADER_MIN_ROWS = 3  # 至少几行（含表头）才认第一行是表头


def _word_context_facts(doc: Any, paragraphs: list, layout: WordBodyLayout) -> None:
    """上下文包用：每段文字出现几次；每张顶层表格每一格的表头和行标题。

    表头：标了「标题行重复」的行把握高；没标的，第一行全是短文字、表至少三行时认第一行，
    第一行整行加粗或有底色算高，否则算中（只说「这一列最上面的文字」）。
    """
    from docx.oxml.ns import qn

    from core.call_ledger import folded_length
    from core.word_document import _cell_source_text, _paragraph_source_text

    for index, paragraph in enumerate(paragraphs):
        text = _paragraph_source_text(paragraph)
        if text:
            layout.text_places.setdefault(text, []).append(layout.paragraph_path.get(index, ()))

    for table_index, table in enumerate(doc.tables):
        try:
            _word_table_facts(table_index, table, layout, qn, folded_length, _cell_source_text)
        except Exception as exc:  # noqa: BLE001 - 读不出表头就不带，不影响翻译
            logger.debug(f"[上下文包] 第 {table_index + 1} 张表读表头失败：{exc!r}")


def _word_table_facts(table_index: int, table: Any, layout: WordBodyLayout, qn, folded_length, cell_text) -> None:
    rows = list(table.rows)
    grid: list[list[tuple[Any, str]]] = []
    texts: dict[Any, str] = {}  # 竖向合并的格子每行都出现，文字只读一次
    for cells in table_row_cells(table):
        for cell in cells:
            if cell._tc not in texts:
                texts[cell._tc] = cell_text(cell)
        grid.append([(cell, texts[cell._tc]) for cell in cells])

    def repeat_header(row) -> bool:
        tr_pr = row._tr.trPr
        return tr_pr is not None and tr_pr.find(qn("w:tblHeader")) is not None

    # 标了「标题行重复」的行：从第一行起连着的几行（最多三行）。
    header_rows: list[int] = []
    for r, row in enumerate(rows[:3]):
        if not repeat_header(row):
            break
        header_rows.append(r)
    confidence = "high" if header_rows else ""
    if not header_rows and len(rows) >= WORD_HEADER_MIN_ROWS and grid and len({c._tc for c, _t in grid[0]}) >= 2:
        first = [text for _cell, text in grid[0]]
        if all(text and folded_length(text) <= WORD_HEADER_TEXT_MAX for text in first):
            header_rows = [0]
            confidence = "high" if _row_emphasised([cell for cell, _text in grid[0]], qn) else "medium"

    def column_header(col: int) -> str:
        parts: list[str] = []
        for r in header_rows:
            if col < len(grid[r]):
                text = grid[r][col][1]
                if text and (not parts or parts[-1] != text):
                    parts.append(text)
        return " > ".join(parts)

    seen: set = set()
    counter = 0
    for r, row in enumerate(rows):
        for c, (cell, text) in enumerate(grid[r]):
            if cell._tc in seen:
                continue
            seen.add(cell._tc)
            key = (table_index, counter)
            counter += 1
            if text:
                layout.text_places.setdefault(text, []).append(layout.table_path.get(table_index, ()))
            facts: dict = {}
            if r in header_rows:
                facts = {"skeleton": True, "neighbours": False}
            elif confidence:
                header = column_header(c)
                row_title = next((t for _cell, t in grid[r][:c] if t and t != text), "")
                if confidence == "high":
                    facts = {"header": header or None, "row": row_title or None, "neighbours": False}
                else:
                    facts = {"near_top": header or None, "near_left": row_title or None, "neighbours": False}
            layout.cell_facts[key] = facts
            for nested in cell.tables:
                counter = _skip_nested(nested, seen, counter, layout, cell_text, table_index)


def _skip_nested(table: Any, seen: set, counter: int, layout: WordBodyLayout, cell_text, table_index: int) -> int:
    """嵌套表格只计数（和 word_document._iter_unique_table_cells 编号一致），不认表头。"""
    for cells in table_row_cells(table):
        for cell in cells:
            if cell._tc in seen:
                continue
            seen.add(cell._tc)
            text = cell_text(cell)
            if text:
                layout.text_places.setdefault(text, []).append(layout.table_path.get(table_index, ()))
            counter += 1
            for nested in cell.tables:
                counter = _skip_nested(nested, seen, counter, layout, cell_text, table_index)
    return counter


def _row_emphasised(cells: list[Any], qn) -> bool:
    """第一行整行加粗，或每格都有底色。"""
    if not cells:
        return False
    shaded = all(
        cell._tc.tcPr is not None
        and (shd := cell._tc.tcPr.find(qn("w:shd"))) is not None
        and (shd.get(qn("w:fill")) or "auto").lower() not in ("auto", "ffffff")
        for cell in cells
    )
    if shaded:
        return True
    runs = [run for cell in cells for paragraph in cell.paragraphs for run in paragraph.runs if run.text.strip()]
    return bool(runs) and all(run.bold for run in runs)


def register_word_file(
    order: UnitOrder,
    *,
    file_index: int,
    path: str | Path,
    texts: Iterable[str],
    locations: dict[str, list[tuple[str, str]]],
    pack: ContextPack | None = None,
) -> None:
    """登记一个 Word 文件里待译的文字。

    ``texts`` 按读出的先后给（页眉页脚、脚注这些没有正文位置的按它排）。
    ``locations``：原文 → 这个文件里出现过的 (位置, 种类)（正文段落是
    ``body.paragraph[i]``，表格是 ``table[t]...``，其余是页眉页脚、脚注、文本框等）。
    正文和表格按文档里的真实先后排；其余排在正文之后，各自成块；找不到位置的最后。
    ``pack``（工作包 3a）：顺带登记标题路径、表头和每段出现几次。
    """
    wanted = [text for text in dict.fromkeys(texts) if text]
    if not wanted:
        return
    try:
        layout: WordBodyLayout | None = word_body_layout(path, file_index, with_context=pack is not None)
    except Exception as exc:  # noqa: BLE001 - 读不出结构就按读出的先后，不影响翻译
        logger.info(f"[有序组批] 读不了第 {file_index + 1} 个 Word 文件的章节，按读出的先后：{exc!r}")
        layout = None

    keyed: list[tuple[tuple, str, tuple, tuple, str]] = []
    for rank, text in enumerate(wanted):
        entries = locations.get(text) or []
        best: tuple[tuple, tuple, tuple, str] | None = None
        for location, kind in entries:
            candidate = _word_place(layout, file_index, location, kind, rank)
            if candidate is not None and (best is None or candidate[0] < best[0]):
                best = candidate
        if best is None:
            best = ((2, rank), (file_index, "rest"), (file_index,), KIND_OTHER)
        key, block, parent, kind = best
        keyed.append((key, text, block, parent, kind))
    keyed.sort(key=lambda row: row[0])
    for _key, text, block, parent, kind in keyed:
        order.add(text, file=file_index, block=block, parent=parent, kind=kind)
    if pack is not None:
        for text in wanted:
            _note_word_text(pack, text, locations.get(text) or [], layout)


_STORY_PLACE = {
    "header": "页眉",
    "footer": "页脚",
    "footnote": "脚注",
    "endnote": "尾注",
    "textbox": "文本框",
    "comment": "批注",
}


def _note_word_text(
    pack: ContextPack,
    text: str,
    entries: Sequence[tuple[str, str]],
    layout: WordBodyLayout | None,
) -> None:
    """一段 Word 文字登记进上下文包。同一份文件里出现几次就登记几次（各处的标题路径），
    只有第一处带表头；表头、行标题对其余各处说不准，按「各处一致才带」自然去掉。"""
    facts: dict = {}
    place: tuple[str, ...] = ()
    found = False
    for location, kind in entries:
        location = str(location or "")
        match = _PARAGRAPH_RE.match(location)
        if match and layout is not None:
            index = int(match.group(1))
            place = layout.paragraph_path.get(index, ())
            facts = {"skeleton": layout.paragraph_kind.get(index) == KIND_HEADING}
            found = True
            break
        match = _TABLE_RE.match(location)
        if match and layout is not None and match.group(2) is not None:
            table, cell = int(match.group(1)), int(match.group(2))
            place = layout.table_path.get(table, ())
            facts = dict(layout.cell_facts.get((table, cell), {}))
            found = True
            break
        story = _STORY_PLACE.get(str(kind or "").split(".")[0].split("_")[0])
        if story:
            place = (story,)
            facts = {}
            found = True
            break
    occurrences = list(layout.text_places.get(text, ())) if layout is not None else []
    if found and place not in occurrences:
        occurrences.insert(0, place)
    elif found:
        occurrences.remove(place)
        occurrences.insert(0, place)
    if not occurrences:
        occurrences = [place]
    pack.note(text, place=occurrences[0], **facts)
    rest = {key: value for key, value in facts.items() if key in ("skeleton", "neighbours")}
    for other in occurrences[1:]:
        pack.note(text, place=other, **rest)


def _word_place(
    layout: WordBodyLayout | None,
    file_index: int,
    location: str,
    kind: str,
    rank: int,
) -> tuple[tuple, tuple, tuple, str] | None:
    location = str(location or "")
    if layout is not None:
        match = _PARAGRAPH_RE.match(location)
        if match:
            index = int(match.group(1))
            if index in layout.paragraph_pos:
                return (
                    (0, layout.paragraph_pos[index], 0, rank),
                    layout.paragraph_block[index],
                    layout.paragraph_parent[index],
                    layout.paragraph_kind.get(index, KIND_PARAGRAPH),
                )
        match = _TABLE_RE.match(location)
        if match:
            index = int(match.group(1))
            cell = int(match.group(2)) if match.group(2) is not None else rank
            if index in layout.table_pos:
                return (
                    (0, layout.table_pos[index], 1, cell, rank),
                    layout.table_block[index],
                    layout.table_parent[index],
                    KIND_TABLE_CELL,
                )
    if not location:
        return None
    story = str(kind or "story")
    return ((1, rank), (file_index, "story", story), (file_index, "story"), _story_label(story))


# Word 正文以外各部分的叫法 → 类型词表。注意 Word 的「header」是页眉，不是表头。
_STORY_LABEL = {
    "header": labels.HEADER_FOOTER,
    "footer": labels.HEADER_FOOTER,
    "footnote": labels.FOOTNOTE,
    "endnote": labels.FOOTNOTE,
    "textbox": labels.TEXTBOX,
    "comment": labels.COMMENT,
}


def _story_label(kind: str) -> str:
    return _STORY_LABEL.get(kind, labels.OTHER)


def build_word_order(
    files: Sequence[tuple[str | Path, Iterable[str], dict[str, list[tuple[str, str]]]]],
    *,
    pack: ContextPack | None = None,
) -> UnitOrder:
    """整个 Word 任务的先后表。``files``：(读结构用的路径, 待译文字, 原文 → [(位置, 种类)])。

    ``pack``（工作包 3a）：同一遍读结构时顺带登记标题路径和表头，最后按先后表建好前后文。
    """
    started = time.monotonic()
    order = UnitOrder()
    for index, (path, texts, locations) in enumerate(files):
        register_word_file(order, file_index=index, path=path, texts=texts, locations=locations, pack=pack)
    if pack is not None:
        pack.attach_order(order)
    log_summary(order, "Word", time.monotonic() - started)
    return order
