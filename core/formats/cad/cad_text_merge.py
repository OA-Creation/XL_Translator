"""拆开写的文字先合成整句再翻（开关 ``cad_text_merge``，默认关；只在「仅译文」时用）。

CAD 图上常见两种「一句话拆成几个文字实体」：

- **竖向拆行的短标签**：「设备 / 基坑」上下两个单行文字。分开翻成「Équipement」「Fosse」，
  合起来才是「Fosse d'équipement」。认法照 CAD_translator（MIT，etianwang）的阈值：只认独立的
  单行文字，同一空间、图层、样式、旋转、字高、对齐；上下间距 0.25–3.0 倍字高（两行之间的空不少于
  0.25 倍，基线到基线不超过 3 倍：按宽的算，隔 4 倍字高的两个图名也连成一句了），横向错开不超过
  3.5 倍字高；每行不超过 32 字、最多 3 行、合起来不超过 60 字；纯面积标签不合。再加一条
  （Cworks dxft 的段落判据）：上一行要「写满栏宽」（不短于这几行里最宽一行的 6 成）才算续行，
  以「。」「：」结尾的、下一行以「1、」「(2)」开头的不算。译文按每行原来占的宽度比例拆回各行。
- **逐字拆开的标签**：「设」「计」「说」「明」每个字一个实体，排在同一条基线上（或竖着排成
  一列）。合成一句整句翻，译文写进第一个字（竖排的写进最下面那个字，转 90 度顺着这一列写），
  其余几个字的实体删掉，不留空文字。

双语时设计说明的续行由 ``core.cad_bilingual_v3`` 合并，这里不管。被别的对象引用着句柄的文字
（编组、反应器）不合：删掉会留下悬空引用。
"""

from __future__ import annotations

import bisect
import itertools
import math
import re
import unicodedata
from collections.abc import Callable, Container, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from core.formats.cad.cad_geometry import (
    TextEntity,
    clip_segment,
    collect_entities,
    entity_ranges,
    estimate_text_width,
    extract_geometry,
    local_anchor,
    text_box,
)
from core.formats.cad.cad_spatial_index import SegmentBoxIndex, local_rect_world_aabb

# 竖向拆行（CAD_translator 的阈值）：两行之间的空至少 0.25 倍字高，基线到基线至多 3 倍字高。
_LINE_GAP_MIN = 0.25
_LINE_PITCH_MAX = 3.0
_LINE_OFFSET_MAX = 3.5
_LINE_CHARS_MAX = 32
_LINES_MAX = 3
_MERGED_CHARS_MAX = 60
# 上一行至少有这几行里最宽一行的几成宽，才算写满栏宽、下一行是续行。
_FULL_LINE_RATIO = 0.6
# 逐字拆开：字与字之间的空不超过 1.5 倍字高，错位不超过 0.3 倍字高。
_CHAR_GAP_MAX = 1.5
_CHAR_OVERLAP = 0.3
_BASELINE_TOLERANCE = 0.1
# 字高、宽度因子算「一样」的相对误差。
_SIZE_TOLERANCE = 0.01

_AREA_RE = re.compile(
    r"^\s*(?:[A-Za-z]\s*[=＝:：]\s*)?[\d.,，]+\s*(?:m2|m²|㎡|平方米|平米|m\^2)\s*$", re.IGNORECASE,
)
_LIST_START_RE = re.compile(r"^\s*(?:\d+\s*[、.．)）]|[（(]\s*\d+\s*[)）]|[a-zA-Z]\s*[.)）]\s)")
_SENTENCE_END = tuple("。：:；;！!？?")
# 带三个以上数字的（门窗编号 FM甲1021、型号、尺寸）是编号或数值，不当成拆开的一句话。
_DIGITS_RE = re.compile(r"\d")
_CODE_DIGITS = 3
_REFERENCE_CODES = frozenset({330, 340, 350, 360})


def _is_wide(char: str) -> bool:
    return unicodedata.east_asian_width(char) in {"W", "F"}


def join_lines(lines: Sequence[str]) -> str:
    """几行合成一句：两边都是汉字（全角）的直接接上，否则中间放一个空格。"""
    merged = ""
    for line in lines:
        line = line.strip()
        if not merged:
            merged = line
        elif _is_wide(merged[-1]) and _is_wide(line[0]):
            merged += line
        else:
            merged += " " + line
    return merged


@dataclass(frozen=True)
class MergeGroup:
    """一组合成一句翻的文字实体（按读的顺序）。

    ``kind``：``lines`` 竖向拆行；``chars`` 同一基线逐字；``column`` 竖排逐字。
    ``heads``：各实体的 0 记录对象（写回时按对象找位置，前面的实体可能多了记录）。
    ``offsets``：文字（组码 1）在实体里离 0 记录几条。
    ``widths``：拆行时各行原来的宽度，译文按这个比例拆回。
    """

    kind: str
    unit_ids: tuple[str, ...]
    text: str
    heads: tuple[Any, ...]
    offsets: tuple[int, ...]
    widths: tuple[float, ...] = ()
    height: float = 0.0
    width_factor: float = 1.0
    font_class: str = "shx"
    # 成员里本来就在待翻译里的几个：统计「已翻译」「保留原文」按它算，和扫描页的「待翻译」对得上。
    candidates: int = 0


@dataclass
class _Item:
    unit_id: str
    entity: TextEntity
    layer: str
    style: str
    text: str
    offset: int
    candidate: bool
    left: float = 0.0
    right: float = 0.0
    bottom: float = 0.0
    top: float = 0.0
    x: float = 0.0
    y: float = 0.0

    @property
    def height(self) -> float:
        return self.entity.height

    @property
    def width(self) -> float:
        return self.right - self.left


class _Lines:
    """一个容器、一个文字方向上的实线（表格格线、图框）：两段文字之间隔着线就不是一句话。

    按容器在世界坐标系里建一份空间索引（用到才建、跨方向共享），查的时候只把落进两段字间隙包围盒的
    那几条线转到局部系再裁剪，避免大图纸按几百个旋转角反复重建全图索引。
    """

    def __init__(
        self,
        segments: Sequence[Any],
        rotation: float,
        items: Sequence[_Item],
        *,
        shared_index: Callable[[], Any] | None = None,
    ) -> None:
        self._segments = segments
        self._rotation = rotation % 360.0
        self._has_items = bool(segments and items)
        self._shared_index = shared_index
        self._own_index: Any = None
        rad = math.radians(self._rotation)
        self._cos = math.cos(rad)
        self._sin = math.sin(rad)

    def _index(self) -> Any:
        if self._shared_index is not None:
            return self._shared_index()
        if self._own_index is None:
            self._own_index = SegmentBoxIndex(self._segments, 4.0)
        return self._own_index

    def crossed(self, left: float, bottom: float, right: float, top: float, *, across_x: bool) -> bool:
        """矩形里有没有一条横穿（``across_x``）或竖穿它大半的线。"""
        if not self._has_items or right - left <= 1e-9 or top - bottom <= 1e-9:
            return False
        world_aabb = local_rect_world_aabb(left, right, bottom, top, self._rotation)
        candidates = self._index().query(*world_aabb)
        if not candidates:
            return False
        cos_r, sin_r = self._cos, self._sin
        straight = abs(self._rotation) < 1e-9
        for x1, y1, x2, y2 in candidates:
            seg = (
                (x1, y1, x2, y2)
                if straight
                else (
                    x1 * cos_r + y1 * sin_r,
                    -x1 * sin_r + y1 * cos_r,
                    x2 * cos_r + y2 * sin_r,
                    -x2 * sin_r + y2 * cos_r,
                )
            )
            piece = clip_segment(seg, left, bottom, right, top)
            if piece is None:
                continue
            dx, dy = abs(piece[2] - piece[0]), abs(piece[3] - piece[1])
            if across_x and dx >= dy and dx >= 0.5 * (right - left):
                return True
            if not across_x and dy >= dx and dy >= 0.5 * (top - bottom):
                return True
        return False


def _same(left: float, right: float) -> bool:
    return abs(left - right) <= _SIZE_TOLERANCE * max(abs(left), abs(right), 1e-9)


def _signature(item: _Item) -> tuple[Any, ...]:
    entity = item.entity
    return (entity.container, item.layer, item.style, round(entity.rotation % 360.0, 1))


def _entity_start(records: Sequence[Any], index: int) -> int:
    while index > 0 and records[index].code != 0:
        index -= 1
    return index


def _referenced_handles(records: Sequence[Any]) -> set[str]:
    return {record.value.strip().upper() for record in records if record.code in _REFERENCE_CODES}


def _entity_fields(records: Sequence[Any], start: int, end: int) -> tuple[str, str, str, bool]:
    """图层、样式、句柄、有没有反应器。"""
    layer, style, handle, reactors = "0", "STANDARD", "", False
    for record in records[start + 1:end]:
        if record.code == 1001:
            break
        if record.code == 102 and record.value.strip().upper().startswith("{ACAD_REACTORS"):
            reactors = True
        elif record.code == 8:
            layer = record.value.strip().upper() or "0"
        elif record.code == 7:
            style = record.value.strip().upper() or "STANDARD"
        elif record.code == 5 and not handle:
            handle = record.value.strip().upper()
    return layer, style, handle, reactors


def _items(
    records: Sequence[Any],
    units: Sequence[Any],
    candidate_ids: set[str],
    plain_text: Callable[[str], str],
) -> list[_Item]:
    by_start = {entity.start: entity for entity in collect_entities(records, plain_text)}
    referenced = _referenced_handles(records)
    items: list[_Item] = []
    for unit in units:
        # 只认没有格式代码（%%u 这类）的独立单行文字。
        if unit.entity_type != "TEXT" or len(unit.record_indices) != 1 or unit.original != unit.plain_text:
            continue
        start = _entity_start(records, unit.record_indices[0])
        entity = by_start.get(start)
        if entity is None or entity.halign not in {0, 1, 2} or entity.valign not in {0, 1, 2, 3}:
            continue
        layer, style, handle, reactors = _entity_fields(records, start, entity.end)
        if reactors or (handle and handle in referenced):
            continue
        box = text_box(entity)
        x, y = local_anchor(entity)
        items.append(_Item(
            unit_id=unit.unit_id, entity=entity, layer=layer, style=style, text=unit.plain_text.strip(),
            offset=unit.record_indices[0] - start, candidate=unit.unit_id in candidate_ids,
            left=box.left, right=box.right, bottom=box.bottom, top=box.top, x=x, y=y,
        ))
    return items


def _same_size(left: _Item, right: _Item) -> bool:
    return (
        _same(left.height, right.height)
        and _same(left.entity.width_factor, right.entity.width_factor)
        and left.entity.font_class == right.entity.font_class
    )


def _char_chains(items: Sequence[_Item], lines: _Lines) -> list[tuple[str, float, list[_Item]]]:
    """同一基线上挨着的单字（``chars``）和竖着一列的单字（``column``）。返回（种类, 最大间隙, 字）。"""
    singles = [item for item in items if len(item.text) == 1 and not item.text.isspace()]
    chains: list[tuple[str, float, list[_Item]]] = []
    # 同一基线：按基线高度分行，行里按左边排。
    rows: list[list[_Item]] = []
    for item in sorted(singles, key=lambda item: (-item.y, item.left)):
        for row in rows:
            if _same_size(row[0], item) and row[0].entity.valign == item.entity.valign and (
                abs(row[0].y - item.y) <= _BASELINE_TOLERANCE * item.height
            ):
                row.append(item)
                break
        else:
            rows.append([item])
    for row in rows:
        row.sort(key=lambda item: item.left)
        chains.extend(_split_chain(
            "chars", row, lambda a, b: b.left - a.right,
            lambda a, b: lines.crossed(
                a.right, max(a.bottom, b.bottom), b.left, min(a.top, b.top), across_x=False,
            ),
        ))
    # 竖着一列（不转角的字）：中心对齐，从上往下排。
    columns: list[list[_Item]] = []
    upright = [item for item in singles if item.entity.rotation % 360.0 < 1e-6]
    for item in sorted(upright, key=lambda item: ((item.left + item.right) / 2, -item.top)):
        center = (item.left + item.right) / 2
        for column in columns:
            first = column[0]
            if _same_size(first, item) and abs((first.left + first.right) / 2 - center) <= _CHAR_OVERLAP * item.height:
                column.append(item)
                break
        else:
            columns.append([item])
    for column in columns:
        column.sort(key=lambda item: -item.top)
        chains.extend(_split_chain(
            "column", column, lambda a, b: a.bottom - b.top,
            lambda a, b: lines.crossed(
                max(a.left, b.left), b.top, min(a.right, b.right), a.bottom, across_x=True,
            ),
        ))
    return chains


def _split_chain(
    kind: str,
    ordered: Sequence[_Item],
    gap_of: Callable[[_Item, _Item], float],
    separated: Callable[[_Item, _Item], bool],
) -> list[tuple[str, float, list[_Item]]]:
    chains: list[tuple[str, float, list[_Item]]] = []
    current: list[_Item] = []
    widest = 0.0
    for item in ordered:
        if current:
            gap = gap_of(current[-1], item) / item.height
            if -_CHAR_OVERLAP <= gap <= _CHAR_GAP_MAX and not separated(current[-1], item):
                current.append(item)
                widest = max(widest, gap)
                continue
            if len(current) > 1:
                chains.append((kind, widest, current))
        current, widest = [item], 0.0
    if len(current) > 1:
        chains.append((kind, widest, current))
    return chains


def _aligned_x(item: _Item) -> float:
    if item.entity.halign == 1:
        return (item.left + item.right) / 2
    if item.entity.halign == 2:
        return item.right
    return item.left


def _stacked(previous: _Item, following: _Item, lines: _Lines) -> bool:
    """``following`` 在 ``previous`` 正下方紧挨着：同字高、同对齐，间隙、错位在阈值内，中间没有格线。"""
    if not (_same_size(previous, following) and previous.entity.halign == following.entity.halign
            and previous.entity.valign == following.entity.valign):
        return False
    gap = (previous.bottom - following.top) / previous.height
    pitch = (previous.y - following.y) / previous.height
    if gap < _LINE_GAP_MIN or pitch > _LINE_PITCH_MAX:
        return False
    if abs(_aligned_x(previous) - _aligned_x(following)) > _LINE_OFFSET_MAX * previous.height:
        return False
    # 表格一格一格上下排的字：中间隔着格线，不是一句话拆成两行。
    left, right = max(previous.left, following.left), min(previous.right, following.right)
    if right <= left:
        left, right = min(previous.left, following.left), max(previous.right, following.right)
    return not lines.crossed(left, following.top, right, previous.bottom, across_x=True)


def _mergeable_line(item: _Item, *, codes_ok: bool = False) -> bool:
    return (
        item.candidate and len(item.text) <= _LINE_CHARS_MAX and not _AREA_RE.match(item.text)
        and (codes_ok or len(_DIGITS_RE.findall(item.text)) < _CODE_DIGITS)
    )


def _continues(previous: _Item, following: _Item, widest: float) -> bool:
    """下一行接着上一行写：上一行写满栏宽，不以句号、冒号收尾，下一行不是编号条目。"""
    if previous.text.endswith(_SENTENCE_END) or _LIST_START_RE.match(following.text):
        return False
    return previous.width >= _FULL_LINE_RATIO * max(widest, following.width)


def _stacks(items: Sequence[_Item], lines: _Lines) -> list[list[_Item]]:
    """上下紧挨着、对齐的几行连成一摞（从上往下）。"""
    ordered = sorted(items, key=lambda item: item.top)
    tops = [item.top for item in ordered]
    following: dict[str, _Item] = {}
    has_previous: set[str] = set()
    for item in sorted(items, key=lambda item: -item.top):
        low = bisect.bisect_left(tops, item.top - (_LINE_PITCH_MAX + 1) * item.height - 1e-9)
        high = bisect.bisect_right(tops, item.bottom - _LINE_GAP_MIN * item.height + 1e-9)
        nearest = None
        for other in ordered[low:high]:
            if other is item or other.unit_id in has_previous or not _stacked(item, other, lines):
                continue
            if nearest is None or other.top > nearest.top:
                nearest = other
        if nearest is not None:
            following[item.unit_id] = nearest
            has_previous.add(nearest.unit_id)
    stacks: list[list[_Item]] = []
    for item in sorted(items, key=lambda item: -item.top):
        if item.unit_id in has_previous:
            continue
        stack = [item]
        while stack[-1].unit_id in following:
            stack.append(following[stack[-1].unit_id])
        stacks.append(stack)
    return stacks


def _line_chains(items: Sequence[_Item], lines: _Lines, *, codes_ok: bool = False) -> list[list[_Item]]:
    """竖向拆行的短标签。一摞超过 3 行的是逐条的说明、表格的一列，整摞都不合。"""
    chains: list[list[_Item]] = []
    for stack in _stacks(items, lines):
        if len(stack) < 2 or len(stack) > _LINES_MAX:
            continue
        chain: list[_Item] = []
        widest = 0.0
        for item in stack:
            if chain and _mergeable_line(item, codes_ok=codes_ok) and _continues(chain[-1], item, widest) and len(
                join_lines([line.text for line in [*chain, item]])
            ) <= _MERGED_CHARS_MAX:
                chain.append(item)
                widest = max(widest, item.width)
                continue
            if len(chain) > 1:
                chains.append(chain)
            chain, widest = ([item], item.width) if _mergeable_line(item, codes_ok=codes_ok) else ([], 0.0)
        if len(chain) > 1:
            chains.append(chain)
    return chains


def _container_segment_index_factory(
    segments_by_container: Mapping[tuple[str, str], Sequence[Any]],
    items: Sequence[_Item],
    check_stop: Callable[[], None] | None = None,
) -> Callable[[tuple[str, str]], Callable[[], Any]]:
    """按容器惰性建世界坐标系线段索引（同一容器下所有旋转方向复用同一份索引）。"""
    heights_by_container: dict[tuple[str, str], list[float]] = {}
    for item in items:
        if item.height > 0:
            heights_by_container.setdefault(item.entity.container, []).append(item.height)
    cache: dict[tuple[str, str], Any] = {}

    def getter_for(container: tuple[str, str]) -> Callable[[], Any]:
        def get() -> Any:
            idx = cache.get(container)
            if idx is None:
                heights = sorted(heights_by_container.get(container, ())) or [1.0]
                cell_size = max(heights[len(heights) // 2] * 4.0, 1e-3)
                idx = SegmentBoxIndex(segments_by_container.get(container, ()), cell_size, check_stop=check_stop)
                cache[container] = idx
            return idx

        return get

    return getter_for


def find_text_merges(
    records: Sequence[Any],
    units: Sequence[Any],
    candidate_ids: set[str],
    plain_text: Callable[[str], str],
    translatable: Callable[[str], bool],
    *,
    solid_segments: Mapping[tuple[str, str], Sequence[Any]] | None = None,
    check_stop: Callable[[], None] | None = None,
) -> list[MergeGroup]:
    """找出要合成一句翻的几组文字。逐字的先认，剩下的再认拆行。"""
    if check_stop is not None:
        check_stop()
    items = _items(records, units, candidate_ids, plain_text)
    buckets: dict[tuple[Any, ...], list[_Item]] = {}
    for item in items:
        buckets.setdefault(_signature(item), []).append(item)
    groups: list[MergeGroup] = []
    used: set[str] = set()
    segments = solid_segments if solid_segments is not None else (extract_geometry(records)[0] if items else {})
    seg_index_for = _container_segment_index_factory(segments, items, check_stop=check_stop)
    for bucket in buckets.values():
        if check_stop is not None:
            check_stop()
        if len(bucket) < 2:
            continue
        sample = bucket[0].entity
        lines = _Lines(
            segments.get(sample.container, ()), sample.rotation, bucket,
            shared_index=seg_index_for(sample.container),
        )
        # 字距紧的先认：竖排的一列不会被横着连到旁边那一列。
        for kind, _gap, chain in sorted(_char_chains(bucket, lines), key=lambda found: found[1]):
            if any(item.unit_id in used for item in chain) or not any(item.candidate for item in chain):
                continue
            text = "".join(item.text for item in chain)
            if len(text) > _MERGED_CHARS_MAX or not translatable(text):
                continue
            if kind == "column" and any(item.entity.halign or item.entity.valign for item in chain):
                continue
            used.update(item.unit_id for item in chain)
            groups.append(_group(kind, chain, text, records))
        for chain in _line_chains([item for item in bucket if item.unit_id not in used], lines):
            text = join_lines([item.text for item in chain])
            if not translatable(text):
                continue
            used.update(item.unit_id for item in chain)
            groups.append(_group("lines", chain, text, records))
    return groups


# ── 双语也合（CAD 排版第 2 步，开关 cad_layout_units） ──
#: 同一行左右相邻：中间的空不超过几个字宽（方案参数 join_gap）。
ROW_JOIN_GAP = 1.0
# 同一行：基线差不超过几倍字高、字高差不超过几成；一行最多连几段（再多是表格一行、一排编号）。
_ROW_BASELINE = 0.3
_ROW_HEIGHT_RATIO = 0.2
_ROW_PIECES_MAX = 4


def _row_text(chain: Sequence[_Item]) -> str:
    """同一行的几段连起来：两边都是西文、数字时留一个空格，挨着汉字的不加。"""
    text = chain[0].text
    for previous, item in itertools.pairwise(chain):
        left, right = previous.text[-1:], item.text[:1]
        wide = _is_wide(left) or _is_wide(right)
        gap = (item.left - previous.right) / max(item.height, 1e-9)
        text += ("" if wide and gap < 0.25 else " ") + item.text
    return text


def _row_chains(items: Sequence[_Item], lines: _Lines, join_gap: float) -> list[list[_Item]]:
    """同一行左右挨着的几段（「染整车间」「(130人)」、「手提式干粉灭火器」「MF/ABC4」）。

    基线差不超过 0.3 倍字高、字高差不超过两成、中间的空不超过 ``join_gap`` 个字宽、中间没有竖线。
    连成一串超过 4 段的整串不合：那是表格的一行或一排编号。
    """
    ordered = sorted(items, key=lambda item: item.left)
    lefts = [item.left for item in ordered]
    by_id = {item.unit_id: item for item in ordered}
    # 每段只认右边离它最近的一段；右边那段被几段同时认时，留空最小的那段。
    predecessor: dict[str, tuple[float, _Item]] = {}
    for item in ordered:
        h = item.height
        low = bisect.bisect_left(lefts, item.right - _CHAR_OVERLAP * h - 1e-9)
        high = bisect.bisect_right(lefts, item.right + join_gap * h + 1e-9)
        best: tuple[float, _Item] | None = None
        for other in ordered[low:high]:
            if other is item or other.left <= item.left:
                continue
            if abs(other.height - h) > _ROW_HEIGHT_RATIO * max(other.height, h):
                continue
            if abs(other.bottom - item.bottom) > _ROW_BASELINE * min(other.height, h):
                continue
            gap = other.left - item.right
            if lines.crossed(item.right, max(item.bottom, other.bottom), other.left, min(item.top, other.top),
                             across_x=False):
                continue
            if best is None or gap < best[0]:
                best = (gap, other)
        if best is not None:
            known = predecessor.get(best[1].unit_id)
            if known is None or best[0] < known[0]:
                predecessor[best[1].unit_id] = (best[0], item)
    after = {item.unit_id: by_id[unit_id] for unit_id, (_gap, item) in predecessor.items()}
    has_previous = {other.unit_id for other in after.values()}
    chains: list[list[_Item]] = []
    for item in ordered:
        if item.unit_id in has_previous or item.unit_id not in after:
            continue
        chain = [item]
        while chain[-1].unit_id in after and len(chain) <= _ROW_PIECES_MAX:
            chain.append(after[chain[-1].unit_id])
        if 1 < len(chain) <= _ROW_PIECES_MAX:
            chains.append(chain)
    return chains


def leader_segments(records: Sequence[Any]) -> dict[tuple[str, str], list[tuple[float, float, float, float]]]:
    """各容器里引线（LEADER）的各段：每条引线的肩线托着一条标注，隔着肩线的两段字不是一句话。"""
    found: dict[tuple[str, str], list[tuple[float, float, float, float]]] = {}
    block = ""
    for start, end in entity_ranges(records):
        if start >= end:
            continue
        kind = records[start].value.strip().upper()
        if kind == "BLOCK":
            block = next((str(r.value).strip().upper() for r in records[start + 1:end] if r.code == 2), "")
            continue
        if kind == "ENDBLK":
            block = ""
            continue
        if kind != "LEADER":
            continue
        points: list[tuple[float, float]] = []
        space = "0"
        for record in records[start + 1:end]:
            try:
                if record.code == 10:
                    points.append((float(record.value), 0.0))
                elif record.code == 20 and points:
                    points[-1] = (points[-1][0], float(record.value))
            except ValueError:
                continue
            if record.code == 67:
                space = "1" if str(record.value).strip() == "1" else "0"
        container = ("BLOCK", block) if block else ("SPACE", space)
        found.setdefault(container, []).extend(
            (x1, y1, x2, y2) for (x1, y1), (x2, y2) in itertools.pairwise(points) if (x1, y1) != (x2, y2)
        )
    return found


def find_layout_merges(
    records: Sequence[Any],
    units: Sequence[Any],
    candidate_ids: set[str],
    plain_text: Callable[[str], str],
    translatable: Callable[[str], bool],
    *,
    joinable: Callable[[str], bool],
    join_gap: float = ROW_JOIN_GAP,
    solid_segments: Mapping[tuple[str, str], Sequence[Any]] | None = None,
    check_stop: Callable[[], None] | None = None,
) -> list[MergeGroup]:
    """双语也用的合并（CAD 排版第 2 步）：逐字的、同一行左右相邻的、上下拆行的，合成一个翻译单元。

    和 :func:`find_text_merges` 比：多了同一行左右相邻（``row``）；不再因为带三个以上数字就不合，
    合成的整句里数字、型号原样保留（译后数字检查兜着）；竖排的一列不合（双语不好排）。
    ``joinable(文字)``：不在待翻译里的那段能不能连进来（只有数字、代号的能，已是目标语言的词不能）。
    """
    if check_stop is not None:
        check_stop()
    items = [
        item for item in _items(records, units, candidate_ids, plain_text)
        if item.candidate or joinable(item.text)
    ]
    groups: list[MergeGroup] = []
    used: set[str] = set()
    segments = solid_segments if solid_segments is not None else (extract_geometry(records)[0] if items else {})
    leaders = leader_segments(records) if items else {}
    combined_segments = {
        container: [*segments.get(container, ()), *leaders.get(container, ())]
        for container in {*segments, *leaders}
    }
    seg_index_for = _container_segment_index_factory(combined_segments, items, check_stop=check_stop)
    by_place: dict[tuple[Any, ...], list[_Item]] = {}
    for item in items:
        by_place.setdefault((item.entity.container, round(item.entity.rotation % 360.0, 1)), []).append(item)
    for place_items in by_place.values():
        if check_stop is not None:
            check_stop()
        if len(place_items) < 2:
            continue
        sample = place_items[0].entity
        lines = _Lines(
            combined_segments.get(sample.container, ()), sample.rotation, place_items,
            shared_index=seg_index_for(sample.container),
        )
        buckets: dict[tuple[Any, ...], list[_Item]] = {}
        for item in place_items:
            buckets.setdefault(_signature(item), []).append(item)
        for bucket in buckets.values():
            for kind, _gap, chain in sorted(_char_chains(bucket, lines), key=lambda found: found[1]):
                if kind != "chars" or any(item.unit_id in used for item in chain):
                    continue
                if not any(item.candidate for item in chain):
                    continue
                text = "".join(item.text for item in chain)
                if len(text) > _MERGED_CHARS_MAX or not translatable(text):
                    continue
                used.update(item.unit_id for item in chain)
                groups.append(_group(kind, chain, text, records))
        for chain in _row_chains([item for item in place_items if item.unit_id not in used], lines, join_gap):
            if not any(item.candidate for item in chain):
                continue
            text = _row_text(chain)
            if len(text) > _MERGED_CHARS_MAX or not translatable(text):
                continue
            used.update(item.unit_id for item in chain)
            groups.append(_group("row", chain, text, records))
        for bucket in buckets.values():
            rest = [item for item in bucket if item.unit_id not in used and item.candidate]
            for chain in _line_chains(rest, lines, codes_ok=True):
                text = join_lines([item.text for item in chain])
                if not translatable(text):
                    continue
                used.update(item.unit_id for item in chain)
                groups.append(_group("lines", chain, text, records))
    return groups


def _group(kind: str, chain: Sequence[_Item], text: str, records: Sequence[Any]) -> MergeGroup:
    first = chain[0]
    return MergeGroup(
        kind=kind,
        unit_ids=tuple(item.unit_id for item in chain),
        text=text,
        heads=tuple(records[item.entity.start] for item in chain),
        offsets=tuple(item.offset for item in chain),
        widths=tuple(max(item.width, 1e-9) for item in chain),
        height=first.height,
        width_factor=first.entity.width_factor,
        font_class=first.entity.font_class,
        candidates=sum(1 for item in chain if item.candidate),
    )


def _tokens(text: str) -> list[str]:
    """拆回各行用的最小单位：西文按词（带着后面的空格），汉字一个字一个。"""
    tokens: list[str] = []
    for word in re.findall(r"\S+\s*", text):
        if any(_is_wide(char) for char in word):
            tokens.extend(re.findall(r"[^\s]\s*", word) if all(_is_wide(c) for c in word.strip()) else [word])
        else:
            tokens.append(word)
    return tokens


def split_translation(text: str, widths: Sequence[float], measure: Callable[[str], float]) -> list[str]:
    """把一句译文按各行原来的宽度比例拆回几行（在词或字之间断，尽量贴近各行应占的宽度）。

    词比行少时后面几行是空串。
    """
    tokens = _tokens(text.strip())
    count = len(widths)
    if count <= 1 or len(tokens) <= 1:
        return [text.strip(), *[""] * (count - 1)] if count else []
    cumulative = [0.0]
    for token in tokens:
        cumulative.append(cumulative[-1] + measure(token))
    total = cumulative[-1]
    share = sum(widths)
    breaks: list[int] = []
    previous = 0
    running = 0.0
    for line in range(count - 1):
        running += widths[line]
        target = total * running / share
        remaining = count - 1 - line
        # 每行至少一个词；词不够分时后面几行留空。
        lowest = previous + 1
        highest = len(tokens) - 1 if len(tokens) - previous > remaining else len(tokens)
        if lowest > highest:
            breaks.append(len(tokens))
            previous = len(tokens)
            continue
        best = min(range(lowest, highest + 1), key=lambda index: abs(cumulative[index] - target))
        breaks.append(best)
        previous = best
    pieces: list[str] = []
    start = 0
    for end in [*breaks, len(tokens)]:
        pieces.append("".join(tokens[start:end]).strip())
        start = end
    return pieces


def _join_blank_pieces(pieces: Sequence[str], plain_text: Callable[[str], str]) -> list[str]:
    """拆出来的某一行只剩格式代码（``{}``、``\\H1x;``）时并到前一行（第一行并到后一行），自己留空。

    单独写进图里读回来不算一段字，整张图会因为少一段而失败。
    """
    joined: list[str] = []
    carry = ""
    for piece in pieces:
        if piece and not plain_text(piece):
            shown = next((index for index in reversed(range(len(joined))) if joined[index]), None)
            if shown is None:
                carry = f"{carry} {piece}".strip()
            else:
                joined[shown] = f"{joined[shown]} {piece}"
            joined.append("")
            continue
        joined.append(f"{carry} {piece}" if carry and piece else piece)
        if piece:
            carry = ""
    if carry:
        # 每一行单看都是空的，合起来才有字：整句写进第一行。
        joined[0] = carry
    return joined


@dataclass
class MergeWriteResult:
    """写回结果：``fit_sources`` 0 记录对象 id → 原文（给防溢出用）；删掉了几个实体；
    ``changed`` / ``kept`` 按成员里原本待翻译的条数算。"""

    fit_sources: dict[int, str] = field(default_factory=dict)
    removed: int = 0
    changed: int = 0
    kept: int = 0


def _field_index(records: Sequence[Any], start: int, end: int, code: int) -> int | None:
    for index in range(start + 1, end):
        if records[index].code == 1001:
            return None
        if records[index].code == code:
            return index
    return None


def _set_field(records: list[Any], start: int, end: int, code: int, value: float, after: int) -> int:
    """改实体的一个数值组码；没有就插在组码 ``after`` 后面。返回实体多出的记录数。"""
    text = format(value, ".12g")
    index = _field_index(records, start, end, code)
    if index is not None:
        records[index] = replace(records[index], value=text)
        return 0
    anchor = _field_index(records, start, end, after)
    if anchor is None:
        return 0
    template = records[anchor]
    code_text = str(code).rjust(len(template.code_text)) if template.code_text else str(code)
    records.insert(anchor + 1, replace(template, code=code, value=text, code_text=code_text))
    return 1


def _world(x: float, y: float, rotation: float) -> tuple[float, float]:
    angle = math.radians(rotation)
    cos, sin = math.cos(angle), math.sin(angle)
    return x * cos - y * sin, x * sin + y * cos


def _entity_end(records: Sequence[Any], start: int) -> int:
    for index in range(start + 1, len(records)):
        if records[index].code == 0:
            return index
    return len(records)


def write_text_merges(
    records: list[Any],
    groups: Sequence[MergeGroup],
    translations: Mapping[str, str],
    plain_text: Callable[[str], str],
    *,
    encode: Callable[[str], str],
    restyle: Callable[[int, str], None] | None = None,
    kept_texts: Container[str] = (),
) -> MergeWriteResult:
    """把合起来翻好的译文写回各组：拆行的按比例拆回各行，逐字的写进一个字、删掉其余几个字。

    ``restyle(实体开头, 译文)``：换成译文字体样式（可能多插一条记录，所以每组从后往前写）。
    """
    result = MergeWriteResult()
    removed: set[int] = set()
    entities = {id(records[entity.start]): entity for entity in collect_entities(records, plain_text)}
    writes: list[tuple[Any, int, str, MergeGroup]] = []
    for group in groups:
        translation = str(translations.get(group.text) or "").strip()
        if group.text in kept_texts or translation == group.text.strip():
            result.kept += group.candidates
            continue
        if not translation:
            continue
        if group.kind == "lines":
            pieces = split_translation(
                translation, group.widths,
                lambda token, group=group: estimate_text_width(
                    token, group.height, group.width_factor, group.font_class,
                ),
            )
            pieces = _join_blank_pieces(pieces, plain_text)
        elif group.kind == "column":
            # 竖排写进最下面那个字，转 90 度从下往上顺着这一列写。
            pieces = [""] * (len(group.heads) - 1) + [translation]
        else:
            pieces = [translation] + [""] * (len(group.heads) - 1)
        for head, offset, piece in zip(group.heads, group.offsets, pieces):
            if piece:
                writes.append((head, offset, piece, group))
            else:
                removed.add(id(head))
        result.changed += group.candidates
    # 从后往前写：换样式可能在实体里多插一条记录，只影响它后面的位置。
    positions = {id(record): index for index, record in enumerate(records) if record.code == 0}
    for head, offset, piece, group in sorted(writes, key=lambda item: -positions[id(item[0])]):
        start = positions[id(head)]
        records[start + offset] = replace(records[start + offset], value=encode(piece))
        if group.kind == "chars":
            _align_to_span(records, start, group, entities)
        elif group.kind == "column":
            _turn_along_column(records, start, group, entities)
        if restyle is not None:
            restyle(start, piece)
        result.fit_sources[id(head)] = group.text
    if removed:
        records[:] = _without_entities(records, removed)
        result.removed = len(removed)
    return result


def _without_entities(records: Sequence[Any], removed: set[int]) -> list[Any]:
    kept: list[Any] = []
    skipping = False
    for record in records:
        if record.code == 0:
            skipping = id(record) in removed
        if not skipping:
            kept.append(record)
    return kept


def _align_to_span(records: list[Any], start: int, group: MergeGroup, entities: Mapping[int, TextEntity]) -> None:
    """同一基线逐字：居中、右对齐的字，对齐点挪到整串的中间、右端（左对齐的不用动）。"""
    members = [entities.get(id(head)) for head in group.heads]
    if any(member is None for member in members):
        return
    first = members[0]
    assert first is not None
    if first.halign == 0:
        return
    boxes = [text_box(member) for member in members if member is not None]
    left, right = min(box.left for box in boxes), max(box.right for box in boxes)
    x_local = (left + right) / 2 if first.halign == 1 else right
    _, y_local = local_anchor(first)
    x, y = _world(x_local, y_local, first.rotation)
    end = _entity_end(records, start)
    _set_field(records, start, end, 11, x, 1)
    end = _entity_end(records, start)
    _set_field(records, start, end, 21, y, 11)


def _turn_along_column(
    records: list[Any], start: int, group: MergeGroup, entities: Mapping[int, TextEntity],
) -> None:
    """竖排逐字：译文从最下面那个字的底边起，转 90 度往上写，字身落在这一列的宽度里。"""
    members = [entities.get(id(head)) for head in group.heads]
    if any(member is None for member in members):
        return
    boxes = [text_box(member) for member in members if member is not None]
    left, right = min(box.left for box in boxes), max(box.right for box in boxes)
    bottom = min(box.bottom for box in boxes)
    height = group.height
    # 转 90 度后字身朝 -x：插入点放在这一列中线往右半个字高，字身正好居中。
    x = (left + right) / 2 + height / 2
    end = _entity_end(records, start)
    _set_field(records, start, end, 10, x, 8)
    end = _entity_end(records, start)
    _set_field(records, start, end, 20, bottom, 10)
    end = _entity_end(records, start)
    _set_field(records, start, end, 50, 90.0, 1)
