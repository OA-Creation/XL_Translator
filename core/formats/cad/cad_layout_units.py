"""CAD 排版第 2 步：把文字整理成「翻译单元」之前的几道判断（开关 ``cad_layout_units``，默认关）。

方案见 ``/mnt/project-files/cad-layout-rules/方案-2026-12-14.md`` 第 ② ③ 步、第 5、8 节（maple 2026-12-14 确认）。
这里放三样与排版核心无关、只看原图就能判断的东西：

- **原图已有译文**（:func:`find_existing_translations`）：一段源语言文字旁边紧贴着一段目标语言文字、内容对得上，
  就是原图自带的对照，不再翻一遍（截图里橙色法文下面又加一遍蓝色法文；A1 结构图重复 224 处，BAT 6 有 938 处）。
  两个方向都认：中文原文旁边的法文、法文原文旁边的中文。只跳过这一处，不进全图共用的「保留原文」表。
- **老编码中文**（:func:`restore_legacy_text`）：原图把 GBK 字节当西文存了（读出来是 ``»ù¡¢`` 这样的串），
  换回正确编码能无损还原。还原后的中文送去翻译，原文实体一个字不动（原图在带大字体的 CAD 里可能本来就显示正常）。
- **译文不是目标语言**（:func:`wrong_target_language`）：4# 给排水图签有几条译成了英文，目标语言是法文。
  译后检查用，见 ``core.translation_core.rules_drawing.check_target_language``。

合并拆开的文字（同一行左右相邻、上下续行、逐字）在 ``core.cad_text_merge.find_layout_merges``。
"""

from __future__ import annotations

import bisect
import itertools
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.formats.cad.cad_bilingual_v3 import resolve_dxf_text_geometry
from core.formats.cad.cad_geometry import collect_entities, read_style_fonts
from core.formats.cad.cad_single_line import escape_single_line, unescape_single_line
from core.formats.cad.cad_spatial_index import (
    QUERY_MAX_CELLS,
    CoarseBoxIndex,
    bbox_slack,
    grid_cell_range,
    safe_cell_size,
)
from core.text_language import (
    FOREIGN,
    classify_text_language,
)

_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_DIGIT_RUN_RE = re.compile(r"\d+(?:[.,]\d+)?")
_WORD_RE = re.compile(r"[^\W\d_]{2,}")
# cp1252 在 0x80–0x9F 用到的那几个字符：乱码串里也会出现。
_CP1252_HIGH = frozenset("€‚ƒ„…†‡ˆ‰Š‹ŒŽ‘’“”•–—˜™š›œžŸ")

# ── 原图已有译文的几何条件（方案第 5 节） ──
#: 紧贴上下方：两段之间的空不超过几倍源文字高。
STACK_GAP = 2.0
#: 上下对照时左右错开不超过几倍字高（左对齐、居中、右对齐任一对得上就算）。
STACK_SHIFT = 1.0
#: 编号条款下缩进排版的已有译文（如「1.」「(1)」下方略去编号右缩进的外文）允许的最大缩进（字高倍数）。
_INDENT_SHIFT = 5.5
#: 居中表头等上下对照且水平大面积重叠时允许的中线偏移（字高倍数）。
_CENTER_OVERLAP_SHIFT = 2.5
#: 一整段对照（中文一行一条、法文一整段）：两块之间左右的空不超过几倍字高。
BLOCK_GAP = 6.0
#: 已有译文的字高和原文字高之比的范围。
HEIGHT_RATIO = (0.4, 1.2)
#: 两段转角相差不超过几度算同一方向。
ANGLE_TOLERANCE = 10.0


def is_cjk_lang(lang: str) -> bool:
    return str(lang or "").lower().startswith(("zh", "ja", "ko"))


# ── 老编码中文 ────────────────────────────────────────────────────────────────


def restore_legacy_text(text: str) -> str | None:
    """GBK（或 UTF-8）字节被当成西文读出来的串，还原成中文；不是这种串就返回 None。

    法文这类带重音的正常西文，高位字符只占字母的一小部分；乱码里每个汉字是两三个高位字节，
    几乎全是高位字符。还原后还要有汉字、没有控制字符，才算还原对了。
    """
    high = sum(1 for ch in text if 0x80 <= ord(ch) <= 0xFF or ch in _CP1252_HIGH)
    letters = sum(1 for ch in text if ch.isalpha())
    if high < 2 or high < 0.6 * letters:
        return None
    raw = bytearray()
    for ch in text:
        code = ord(ch)
        if code < 0x80:
            raw.append(code)
            continue
        try:
            raw.extend(ch.encode("cp1252"))
        except UnicodeEncodeError:
            if code > 0xFF:
                return None
            # cp1252 没定义的 0x81、0x8D 这几个字节，读的时候按 Latin-1 原样留着。
            raw.append(code)
    for encoding in ("utf-8", "gbk"):
        try:
            restored = bytes(raw).decode(encoding)
        except UnicodeDecodeError:
            continue
        if not _CJK_RE.search(restored) or any(ord(ch) < 0x20 and ch not in "\t\n\r" for ch in restored):
            continue
        # 还原出来的大半是常用汉字才算数（UTF-8 字节按 GBK 读也能读成一串生僻字）。
        cjk = _CJK_RE.findall(restored)
        common = sum(1 for ch in cjk if "一" <= ch <= "龥")
        if common >= 0.8 * len(cjk):
            return restored
    return None


def restore_legacy_plain(text: str) -> str | None:
    """取字以后的老编码中文还原：汉字第二个字节可能正好是反斜杠或花括号（「誠」「調」），先解开取字时加的转义。"""
    restored = restore_legacy_text(unescape_single_line(text, "\\"))
    return None if restored is None else escape_single_line(restored)


# ── 原图已有译文 ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ExistingTranslation:
    """一处原图已有译文：``confident`` 为 False 的是只看得出挨得近（整段对照），列复核。"""

    unit_id: str
    source: str
    partner: str
    confident: bool


@dataclass
class _Box:
    unit_id: str
    text: str
    container: tuple[str, str]
    rotation: float
    height: float
    left: float
    bottom: float
    right: float
    top: float
    line_count: int
    halign: int


def _wordy(text: str, lang: str) -> bool:
    """像一句话的文字（两个以上汉字、带小写字母的词），面积、编号、型号不算「译文」。"""
    if is_cjk_lang(lang):
        return len(_CJK_RE.findall(text)) >= 2
    if _CJK_RE.search(text):
        return False
    words = _WORD_RE.findall(text)
    return any(word != word.upper() and len(word) >= 3 for word in words) and (
        len(words) >= 2 or any(len(word) >= 5 for word in words)
    )


def _numbers(text: str) -> set[str]:
    return {re.sub(r"[.,]", ".", match) for match in _DIGIT_RUN_RE.findall(text)}


def _content_matches(source: str, partner: str, source_lang: str, target_lang: str) -> bool:
    """不问模型能核对的那部分：两边的数字一样，长度对得上（一个汉字约合 1–12 个西文字母）。"""
    if _numbers(source) != _numbers(partner):
        return False
    if is_cjk_lang(source_lang) == is_cjk_lang(target_lang):
        return True
    cjk_text, latin_text = (source, partner) if is_cjk_lang(source_lang) else (partner, source)
    chars = len(_CJK_RE.findall(cjk_text))
    letters = sum(1 for ch in latin_text if ch.isalpha())
    if not chars:
        return False
    return 0.8 <= letters / chars <= 12.0


def _boxes(records: Sequence[Any], units: Sequence[Any], plain_text: Callable[[str], str]) -> list[_Box]:
    fonts = read_style_fonts(records)
    by_start = {entity.start: entity for entity in collect_entities(records, plain_text)}
    boxes: list[_Box] = []
    for unit in units:
        if not unit.record_indices or unit.entity_type not in {"TEXT", "MTEXT", "ATTRIB"}:
            continue
        start = unit.record_indices[0]
        while start > 0 and records[start].code != 0:
            start -= 1
        entity = by_start.get(start)
        if entity is None:
            continue
        try:
            geometry = resolve_dxf_text_geometry(records[entity.start:entity.end], style_fonts=fonts)
        except (ValueError, ZeroDivisionError, IndexError):
            continue
        left, bottom, right, top = geometry.obb.aabb()
        height = geometry.height or entity.height
        if height <= 1e-9 or not all(math.isfinite(v) for v in (left, bottom, right, top)):
            continue
        boxes.append(_Box(
            # 老编码乱码按还原出来的中文认（A1 那列：乱码不像中文，以前连原文都算不上，旁边的法文对不上）。
            unit_id=unit.unit_id, text=restore_legacy_plain(unit.plain_text) or unit.plain_text, container=entity.container,
            rotation=geometry.rotation_deg % 360.0, height=height,
            left=left, bottom=bottom, right=right, top=top,
            line_count=max(1, geometry.line_count), halign=geometry.halign,
        ))
    return boxes


def _same_angle(a: float, b: float) -> bool:
    diff = abs(a - b) % 360.0
    return min(diff, 360.0 - diff) <= ANGLE_TOLERANCE


def _stack_match(source: _Box, partner: _Box) -> float | None:
    """紧贴在上方或下方、左右对齐：返回两段之间的空（几倍字高），不是就 None。"""
    h = source.height
    gap = max(partner.bottom - source.top, source.bottom - partner.top)
    if gap < -0.3 * h or gap > STACK_GAP * h:
        return None
    shift = STACK_SHIFT * h
    aligned = (
        abs(source.left - partner.left) <= shift
        or abs((source.left + source.right) - (partner.left + partner.right)) / 2 <= shift
        or abs(source.right - partner.right) <= shift
        # 一边整个落在另一边的左右范围里（表头「名称」下面一个更宽的「Désignation」）。
        or (partner.left - shift <= source.left and source.right <= partner.right + shift)
        or (source.left - shift <= partner.left and partner.right <= source.right + shift)
    )
    return max(gap, 0.0) / h if aligned else None


def _indented_stack_match(source: _Box, partner: _Box) -> float | None:
    """上下紧贴、水平至少半宽重叠，但因条款编号缩进或表头宽度差异超出 ``STACK_SHIFT`` 的候选对照。

    仅送入 ``unsure`` 交模型核对（:mod:`core.cad_pair_check`），不直接盲跳。
    """
    h = source.height
    gap = max(partner.bottom - source.top, source.bottom - partner.top)
    if gap < -0.3 * h or gap > STACK_GAP * h:
        return None
    overlap = min(source.right, partner.right) - max(source.left, partner.left)
    min_w = min(source.right - source.left, partner.right - partner.left)
    if min_w <= 0.0 or overlap < 0.5 * min_w:
        return None
    ldiff = source.left - partner.left
    indented = (
        (
            0.0 < ldiff <= _INDENT_SHIFT * h
            and partner.bottom >= source.top - 0.3 * h
            and _LIST_NUMBER_RE.match(partner.text) is not None
        )
        or (
            0.0 < -ldiff <= _INDENT_SHIFT * h
            and source.bottom >= partner.top - 0.3 * h
            and _LIST_NUMBER_RE.match(source.text) is not None
        )
    )
    mid_diff = abs((source.left + source.right) - (partner.left + partner.right)) * 0.5
    if indented or mid_diff <= _CENTER_OVERLAP_SHIFT * h:
        return max(gap, 0.0) / h
    return None


def _is_cjk_partner(text: str) -> bool:
    """中文为主、只夹带单位（如 ``mm``）或 ``xx`` 占位符的条目也算中文对照。"""
    if len(_CJK_RE.findall(text)) < 2 or restore_legacy_text(text) is not None:
        return False
    for word in _WORD_RE.findall(text):
        if _CJK_RE.search(word):
            continue
        if len(word) >= 3 and word != word.upper() and not re.fullmatch(r"x+", word, re.IGNORECASE):
            return False
    return True


def _block_match(source: _Box, partner: _Box) -> float | None:
    """一整段对照：目标语言是多行的一块，原文这一行和它上下重叠、左右隔得不远。"""
    if partner.line_count < 2 and (partner.top - partner.bottom) < 2.0 * source.height:
        return None
    middle = (source.bottom + source.top) / 2
    if not partner.bottom - source.height <= middle <= partner.top + source.height:
        return None
    gap = max(partner.left - source.right, source.left - partner.right)
    if gap < 0 or gap > BLOCK_GAP * source.height:
        return None
    return gap / source.height


class _BoxGrid:
    """按外接矩形建的 2D 空间网格，缩小 ``_stack_match`` 的候选范围（不改变判定结果）。"""

    __slots__ = ("_boxes", "_cell", "_grid", "_big")

    def __init__(self, boxes: Sequence[_Box]) -> None:
        self._boxes = list(boxes)
        heights = sorted(b.height for b in self._boxes if math.isfinite(b.height) and b.height > 0) or [1.0]
        self._cell = safe_cell_size(heights[len(heights) // 2] * 4.0)
        self._grid: dict[tuple[int, int], list[int]] = {}
        self._big = CoarseBoxIndex(self._cell)
        inv = 1.0 / self._cell
        for idx, b in enumerate(self._boxes):
            if not (math.isfinite(b.left) and math.isfinite(b.bottom) and math.isfinite(b.right) and math.isfinite(b.top)):
                continue
            cells = grid_cell_range(b.left, b.bottom, b.right, b.top, inv, 256)
            if cells is None:
                self._big.insert(idx, b.left, b.bottom, b.right, b.top)
                continue
            ix0, ix1, iy0, iy1 = cells
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    self._grid.setdefault((ix, iy), []).append(idx)

    def query(self, min_x: float, min_y: float, max_x: float, max_y: float) -> list[_Box]:
        if not self._boxes:
            return []
        s_min_x, s_min_y, s_max_x, s_max_y = bbox_slack((min_x, min_y, max_x, max_y))
        cells = grid_cell_range(s_min_x, s_min_y, s_max_x, s_max_y, 1.0 / self._cell, QUERY_MAX_CELLS)
        if cells is None:
            return list(self._boxes)
        ix0, ix1, iy0, iy1 = cells
        if ix0 > ix1 or iy0 > iy1:
            return []
        found: set[int] = set(self._big.query(s_min_x, s_min_y, s_max_x, s_max_y))
        grid = self._grid
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                bucket = grid.get((ix, iy))
                if bucket:
                    found.update(bucket)
        boxes = self._boxes
        return [boxes[idx] for idx in sorted(found)]


def find_existing_translations(
    records: Sequence[Any],
    units: Sequence[Any],
    candidates: Sequence[Any],
    *,
    plain_text: Callable[[str], str],
    source_lang: str,
    target_lang: str,
    unsure: list[ExistingTranslation] | None = None,
    check_stop: Callable[[], None] | None = None,
) -> dict[str, ExistingTranslation]:
    """待翻译里原图已经带着目标语言对照的那些：``unit_id → ExistingTranslation``。

    上下紧贴、对齐的一对：一段对一段（离得最近的先配，一段已有译文只算一次），数字和长度也对得上才算，
    把握高，直接跳过。一整段目标语言文字旁边的一行行原文（BAT 6 中文一行一条、法文一整段）：
    整块比对，把握中等，跳过并列复核。

    ``unsure`` 给了列表时，另外放进位置像一对（上下紧贴、对齐）、但数字或长度对不上的那些（照样翻译），
    交给模型核对（:mod:`core.cad_pair_check`）。
    """
    if check_stop is not None:
        check_stop()
    candidate_ids = {unit.unit_id for unit in candidates}
    boxes = _boxes(records, units, plain_text)
    sources = [box for box in boxes if box.unit_id in candidate_ids and _wordy(box.text, source_lang)]
    partners = [
        box for box in boxes
        if (
            (
                box.unit_id not in candidate_ids
                and _wordy(box.text, target_lang)
                # 短的目标语言词（「Section」「Élément」）程序判不准语种：只排除明确是别的语言的，
                # 要不要算译文再看位置、数字和长度（_content_matches）。
                and classify_text_language(box.text, target_lang) != FOREIGN
                and restore_legacy_text(box.text) is None
            )
            or (is_cjk_lang(target_lang) and _is_cjk_partner(box.text))
        )
    ]
    if not sources or not partners:
        return {}
    by_container: dict[tuple[str, str], list[_Box]] = {}
    for box in partners:
        by_container.setdefault(box.container, []).append(box)
    partner_grids = {container: _BoxGrid(group) for container, group in by_container.items()}

    pairs: list[tuple[float, int, int]] = []
    near: list[tuple[float, int, int]] = []
    for s_no, source in enumerate(sources):
        if check_stop is not None and s_no % 512 == 0:
            check_stop()
        grid = partner_grids.get(source.container)
        if grid is None:
            continue
        h = source.height
        qx = _INDENT_SHIFT * h
        sy = STACK_GAP * h
        for partner in grid.query(source.left - qx, source.bottom - sy, source.right + qx, source.top + sy):
            if partner.unit_id == source.unit_id or not _comparable(source, partner):
                continue
            if partner.line_count > max(source.line_count, 1) + 1:
                continue
            stacked = _stack_match(source, partner)
            if stacked is not None:
                if _content_matches(source.text, partner.text, source_lang, target_lang):
                    pairs.append((stacked, s_no, id(partner)))
                else:
                    near.append((stacked, s_no, id(partner)))
            else:
                indented = _indented_stack_match(source, partner)
                if indented is not None:
                    near.append((indented, s_no, id(partner)))

    found: dict[str, ExistingTranslation] = {}
    partner_text = {id(box): box.text for box in partners}
    claimed: set[int] = set()
    for _gap, s_no, p_id in sorted(pairs):
        source = sources[s_no]
        if source.unit_id in found or p_id in claimed:
            continue
        claimed.add(p_id)
        found[source.unit_id] = ExistingTranslation(source.unit_id, source.text, partner_text[p_id], True)

    # 编号说明整块对照：中文「说明 1.–7.」下面（或旁边）已有一整块「Notes : 1.–7.」，按编号对上就整块跳过，
    # 连「说明」标题和各条的续行一起（BAT 6 说明页，以前一条条拿去比，上下隔太远、对不上，整块重翻了一遍）。
    # 先于下面的整段对照：旁边法文只译了前几条时（A1），按编号只跳过那几条，不把整列都跳过。
    partner_lists_cache: list[_NumberedList] | None = None
    for source_list in _numbered_lists([box for box in sources if box.unit_id not in found]):
        if check_stop is not None:
            check_stop()
        if partner_lists_cache is None:
            partner_lists_cache = _numbered_lists([b for b in partners if id(b) not in claimed])
        partner_list = _matching_list(source_list, partner_lists_cache)
        if partner_list is None:
            continue
        claimed.update(id(box) for box in partner_list.members)
        partner_lists_cache = None
        partner_joined = "\n".join(box.text for box in partner_list.members)
        whole = set(source_list.numbers) <= set(partner_list.numbers)
        for source in _list_region(source_list, partner_list, [b for b in sources if b.unit_id not in found]):
            # 只对上前几条的列复核（对面那几条是不是逐条对应，程序只看编号）。
            found.setdefault(source.unit_id, ExistingTranslation(source.unit_id, source.text, partner_joined, whole))
    open_sources = [box for box in sources if box.unit_id not in found]
    # 整段对照：一块多行文字旁边一列一行一条的另一种语言，至少两行才算（一行旁边碰巧有段字不算）。
    # 目标语言是那一块（中译法，BAT 6 法文成段）：旁边那列原文都跳过；原文是那一块（法译中）：这块跳过。
    open_by_y: dict[tuple[str, str], tuple[list[float], list[tuple[int, _Box]]]] = {}
    for idx, box in enumerate(open_sources):
        open_by_y.setdefault(box.container, ([], []))[1].append((idx, box))
    for container, (_mids, indexed_group) in list(open_by_y.items()):
        indexed_group.sort(key=lambda pair: ((pair[1].bottom + pair[1].top) * 0.5, pair[0]))
        open_by_y[container] = ([(b.bottom + b.top) * 0.5 for _i, b in indexed_group], indexed_group)

    max_h_ratio = 1.0 / HEIGHT_RATIO[0]
    for p_no, partner in enumerate(partners):
        if check_stop is not None and p_no % 512 == 0:
            check_stop()
        if id(partner) in claimed or not _is_block(partner):
            continue
        indexed = open_by_y.get(partner.container)
        if indexed is None:
            continue
        mids, indexed_group = indexed
        pad_y = max_h_ratio * partner.height + 1e-6
        lo = bisect.bisect_left(mids, partner.bottom - pad_y)
        hi = bisect.bisect_right(mids, partner.top + pad_y)
        # 按原顺序传给 _column_beside，保证同 top 异 height 时排序平局与未索引版本一致。
        band = sorted(indexed_group[lo:hi], key=lambda pair: pair[0])
        column = _column_beside(partner, [box for _i, box in band if _comparable(box, partner)])
        if len(column) < 2:
            continue
        claimed.add(id(partner))
        for source in column:
            found.setdefault(source.unit_id, ExistingTranslation(source.unit_id, source.text, partner.text, False))

    single_partners_by_y: dict[tuple[str, str], tuple[list[float], list[tuple[int, _Box]]]] = {}
    for idx, box in enumerate(partners):
        if id(box) not in claimed and box.line_count == 1:
            single_partners_by_y.setdefault(box.container, ([], []))[1].append((idx, box))
    for container, (_mids, indexed_group) in list(single_partners_by_y.items()):
        indexed_group.sort(key=lambda pair: ((pair[1].bottom + pair[1].top) * 0.5, pair[0]))
        single_partners_by_y[container] = ([(b.bottom + b.top) * 0.5 for _i, b in indexed_group], indexed_group)

    for s_no, source in enumerate(open_sources):
        if check_stop is not None and s_no % 512 == 0:
            check_stop()
        if source.unit_id in found or not _is_block(source):
            continue
        indexed = single_partners_by_y.get(source.container)
        if indexed is None:
            continue
        mids, indexed_group = indexed
        pad_y = max_h_ratio * source.height + 1e-6
        lo = bisect.bisect_left(mids, source.bottom - pad_y)
        hi = bisect.bisect_right(mids, source.top + pad_y)
        band = sorted(indexed_group[lo:hi], key=lambda pair: pair[0])
        column = _column_beside(source, [
            box for _i, box in band if id(box) not in claimed and _comparable(source, box)
        ])
        if len(column) < 2:
            continue
        claimed.update(id(box) for box in column)
        found[source.unit_id] = ExistingTranslation(
            source.unit_id, source.text, "\n".join(box.text for box in column), False,
        )
    if unsure is not None:
        asked: set[str] = set()
        for _gap, s_no, p_id in sorted(near):
            source = sources[s_no]
            if source.unit_id in found or source.unit_id in asked or p_id in claimed:
                continue
            claimed.add(p_id)
            asked.add(source.unit_id)
            unsure.append(ExistingTranslation(source.unit_id, source.text, partner_text[p_id], False))
    return found


_LIST_NUMBER_RE = re.compile(
    r"^\s*(?:[^\d\s][^\d]{0,15}?[:：]\s*)?(?:[(（]\s*(\d{1,2})\s*[)）]|(\d{1,2})\s*[.．、)）](?!\d))"
)


def _list_numbers(box: _Box) -> list[int]:
    """这段字里每行开头的条款编号（「2.」「（3）」，前面可以带「Notes :」「说明：」这类标题）。"""
    found = []
    for line in box.text.splitlines() or [box.text]:
        match = _LIST_NUMBER_RE.match(line)
        if match:
            found.append(int(match.group(1) or match.group(2)))
    return found


@dataclass
class _NumberedList:
    members: list[_Box]
    numbers: list[int]
    height: float

    @property
    def left(self) -> float:
        return min(box.left for box in self.members)

    @property
    def right(self) -> float:
        return max(box.right for box in self.members)

    @property
    def top(self) -> float:
        return max(box.top for box in self.members)

    @property
    def bottom(self) -> float:
        return min(box.bottom for box in self.members)


def _numbered_lists(boxes: Sequence[_Box]) -> list[_NumberedList]:
    """一列编号连着的条款（1. 2. 3. …，至少两条），连同夹在中间的续行；不斜的才认。"""
    by_container: dict[tuple[str, str], list[_Box]] = {}
    for box in boxes:
        if _same_angle(box.rotation, 0.0):
            by_container.setdefault(box.container, []).append(box)
    lists: list[_NumberedList] = []
    for group in by_container.values():
        group.sort(key=lambda box: -box.top)
        open_lists: list[_NumberedList] = []  # 同一高度可能并排几块说明，各自接各自的
        for box in group:
            numbers = _list_numbers(box)
            h = box.height
            home = None
            for current in open_lists:
                near = current.bottom - box.top <= 4.0 * current.height \
                    and current.left - 8.0 * h <= box.left <= current.left + 8.0 * h \
                    and 0.6 <= h / current.height <= 1.6
                if near and (not numbers or numbers[0] == current.numbers[-1] + 1):
                    home = current
                    break
            if home is not None:
                home.members.append(box)
                home.numbers.extend(numbers)
            elif numbers and all(b - a == 1 for a, b in itertools.pairwise(numbers)):
                open_lists.append(_NumberedList([box], list(numbers), h))
            # 底下离得太远的就收掉
            still = []
            for current in open_lists:
                if current.bottom - box.top > 4.0 * current.height:
                    if len(current.numbers) >= 2:
                        lists.append(current)
                else:
                    still.append(current)
            open_lists = still
        lists.extend(current for current in open_lists if len(current.numbers) >= 2)
    return lists


def _matching_list(source: _NumberedList, candidates: Sequence[_NumberedList]) -> _NumberedList | None:
    """编号对得上、紧挨在上下或旁边的另一种语言那块：编号至少八成（至少两条）对得上；或者那块只译了前几条
    （A1：中文 1–12 条，旁边法文只有 1–5 条），它的编号全在原文里、至少三条，也算（只跳过对上的那几条）。"""
    container = source.members[0].container
    h = source.height
    numbers = set(source.numbers)
    need = max(2, math.ceil(0.8 * len(numbers)))
    best: tuple[float, _NumberedList] | None = None
    for other in candidates:
        common = numbers & set(other.numbers)
        partial = len(common) >= 3 and common == set(other.numbers)
        if other.members[0].container != container or (len(common) < need and not partial):
            continue
        v_gap = max(other.bottom - source.top, source.bottom - other.top)
        h_gap = max(other.left - source.right, source.left - other.right)
        if v_gap <= 6.0 * h and h_gap < 0:
            distance = max(v_gap, 0.0)
        elif h_gap <= BLOCK_GAP * h and v_gap < 0:
            distance = max(h_gap, 0.0)
        else:
            continue
        if best is None or distance < best[0]:
            best = (distance, other)
    return best[1] if best is not None else None


def _member_numbers(source: _NumberedList) -> dict[int, int]:
    """每一行属于第几条：带编号的那行起，到下一条之前的续行都算这一条。"""
    owner: dict[int, int] = {}
    current = 0
    for box in sorted(source.members, key=lambda b: -b.top):
        found = _list_numbers(box)
        if found:
            current = found[-1]
        owner[id(box)] = current
    return owner


def _list_region(source: _NumberedList, partner: _NumberedList, boxes: Sequence[_Box]) -> list[_Box]:
    """编号说明这一块里的所有原文：各条和续行，加第一条左边同一行的「说明：」，加最后一条下面紧接的续行。

    对面只译了前几条时（编号少于原文）：只算对上的那几条和它们的续行，加上面的标题。"""
    h = source.height
    covered = set(partner.numbers)
    if not set(source.numbers) <= covered:
        owner = _member_numbers(source)
        picked = {id(box): box for box in source.members if owner.get(id(box)) in covered}
        first = max(source.members, key=lambda box: box.top)
        for box in boxes:
            if box.container != first.container or id(box) in picked:
                continue
            middle = (box.bottom + box.top) / 2
            beside = first.bottom <= middle <= first.top and first.left - 8.0 * h <= box.right <= first.left + 0.5 * h
            above = 0 <= box.bottom - first.top <= 2.5 * h and first.left - 2.0 * h <= box.left <= first.left + 2.0 * h
            if (beside or above) and not _list_numbers(box):
                picked[id(box)] = box  # 「说明：」标题
        return list(picked.values())
    picked = {id(box): box for box in source.members}
    first = max(source.members, key=lambda box: box.top)
    container = first.container
    for box in boxes:
        if box.container != container or id(box) in picked:
            continue
        middle = (box.bottom + box.top) / 2
        if first.bottom <= middle <= first.top and first.left - 8.0 * h <= box.right <= first.left + 0.5 * h:
            picked[id(box)] = box  # 「说明：」
        elif source.bottom - 0.3 * h <= middle <= source.top and source.left - h <= box.left <= source.right:
            picked[id(box)] = box
    bottom = source.bottom
    for box in sorted(boxes, key=lambda b: -b.top):
        if box.container != container or id(box) in picked or box.top > bottom + 0.3 * h:
            continue
        if not source.left - h <= box.left <= source.left + 8.0 * h:
            continue  # 别的列（比如旁边另一份说明）不算
        if bottom - box.top > 2.5 * h:
            break
        if partner.bottom - 0.3 * h <= box.top <= partner.top + 0.3 * h and partner.left - h <= box.left <= partner.right:
            break
        picked[id(box)] = box
        bottom = box.bottom
    return list(picked.values())


def _comparable(a: _Box, b: _Box) -> bool:
    """同一容器、同一方向、字高差不太多（译文常比原文小一号）。"""
    if a.container != b.container or not _same_angle(a.rotation, b.rotation):
        return False
    return HEIGHT_RATIO[0] <= b.height / a.height <= 1.0 / HEIGHT_RATIO[0]


def _is_block(box: _Box) -> bool:
    return box.line_count >= 2 or (box.top - box.bottom) >= 2.0 * box.height


def _column_beside(block: _Box, lines: Sequence[_Box]) -> list[_Box]:
    """一块文字旁边那一列单行（从上到下）：离块不远的几行，加上和它们左对齐、在块上下范围里的短行。"""
    near = [line for line in lines if line.line_count == 1 and _block_match(line, block) is not None]
    if not near:
        return []
    sides = {line.left >= block.right for line in near}
    if len(sides) != 1:
        return []
    right_side = sides.pop()
    column = {id(line): line for line in near}
    for line in lines:
        if id(line) in column or line.line_count != 1:
            continue
        middle = (line.bottom + line.top) / 2
        if not block.bottom - line.height <= middle <= block.top + line.height:
            continue
        if (line.left >= block.right) != right_side or (not right_side and line.right > block.left):
            continue
        if any(abs(line.left - other.left) <= STACK_SHIFT * line.height for other in near):
            column[id(line)] = line
    return sorted(column.values(), key=lambda box: -box.top)


def legacy_restorations(texts: Mapping[str, str] | Sequence[str]) -> dict[str, str]:
    """一批原文里能还原的老编码中文：``乱码串 → 还原的中文``。"""
    restored: dict[str, str] = {}
    for text in texts:
        value = restore_legacy_text(text)
        if value is not None:
            restored[text] = value
    return restored
