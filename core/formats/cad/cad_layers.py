"""CAD「分图层（可切换）」显示方式：原文、仅译文、双语各放一个图层，打开图纸后开哪层就看哪一版。

做法（maple 2026-12-12 定）：

* 同一份译文按「仅译文」和「双语」各写一遍（各用原有的写回和防溢出排版），再和没动过的原图合成一张：
  三份不一样的文字分别放进 ``XLT_<原文>``、``XLT_<译文>``、``XLT_<原文>-<译文>`` 三个图层，三份都一样的
  （图形、数字、编号）原样不动。每条挪了图层的文字把原图层的颜色写成固定颜色，看起来和原来一样；
  原图层名记在扩展数据（``XL_TRANSLATOR``）里，同一张图再翻一次时先还原（见 :func:`restore_layered`）。
* 存三个命名图层状态（``ACAD_LAYERSTATES``），只管这三个图层的开、关、冻结、锁定；存盘时只开翻译时选的那一版，
  选了「发给对方前锁定」时另外两层冻结并锁住。
* 有布局（图纸空间里有东西）的：每个布局复制一份「布局名 + 译文语言」，里面的图框图签直接写所选那一版，
  视口冻结原文图层和没选的那一层；原布局的视口冻结两个译文图层。只有模型空间的图不新建布局。
* 和图形连在一起、拆不开图层的（表格、块里的属性定义、多行属性、多重插入）原地写所选那一版，报告里写明。
  标注整个复制，各自带一份标注图块；块参照上的属性：原属性挪到原文图层，两版译文改成单行文字放到对应图层。

这一步只动 DXF 记录（和 core.cad_writeback 一样），不调模型、不改译文。
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from core.formats.cad.cad_hidden_layers import HiddenLayers, invisible_attribute
from core.formats.cad.cad_writeback import (
    MARK_ADDED,
    HandleAllocator,
    _copy,
    _entity_ranges,
    _ensure_table_record,
    _strip_owned_extras,
    _table_bounds,
    append_marker,
    attribute_as_text,
    marker_records,
    read_marker,
    strip_marker,
)

logger = logging.getLogger(__name__)

LAYERED_MODE = "layered"
# CAD 的四种显示方式：仅译文、原文在上、译文在上、分图层（设置、接口、界面都按这个校验）。
CAD_DISPLAY_MODES = ("translation", "source_first", "translation_first", LAYERED_MODE)
# 原文挪到原文图层后的标记：后面跟着 {"8": 原图层, "62": 原颜色或 null, "420": 原真彩色或 null}。
MARK_LAYER_SOURCE = "layer_src"
# 复制出的译文版布局（LAYOUT 对象上的标记）：再翻一次时整个布局删掉重建。
MARK_LAYOUT_COPY = "layout_copy"
# 复制标注时跟着复制的标注图块（块表记录上的标记）：再翻一次时删掉。
MARK_DIMENSION_BLOCK = "layer_dim"

KIND_SOURCE = "source"
KIND_TRANSLATION = "translation"
KIND_BILINGUAL = "bilingual"
# 「默认显示」可选的两种：仅译文 / 双语（原文就是原图，不用这个功能）。
DEFAULT_KINDS = (KIND_TRANSLATION, KIND_BILINGUAL)

# 拆不开图层的实体：原地写所选那一版。
_IN_PLACE_TYPES = frozenset({"ACAD_TABLE", "ATTDEF", "MINSERT"})
_DIMENSION_BLOCK = re.compile(r"\*D\d+")
_TABLE_BLOCK = re.compile(r"\*T\d+")
_SCRIPT_LANGS = (
    (re.compile(r"[぀-ヿ]"), "JA"),
    (re.compile(r"[가-힯]"), "KO"),
    (re.compile(r"[一-鿿]"), "ZH"),
    (re.compile(r"[Ѐ-ӿ]"), "RU"),
    (re.compile(r"[؀-ۿ]"), "AR"),
    (re.compile(r"[฀-๿]"), "TH"),
)


@dataclass(frozen=True)
class LayerNames:
    source: str
    translation: str
    bilingual: str

    def of(self, kind: str) -> str:
        return {KIND_SOURCE: self.source, KIND_TRANSLATION: self.translation, KIND_BILINGUAL: self.bilingual}[kind]

    def all(self) -> tuple[str, str, str]:
        return self.source, self.translation, self.bilingual


@dataclass
class LayeredReport:
    """合成以后给日志和报告用的数。"""

    split: int = 0
    # 原地写所选那一版的实体类型 → 条数。
    in_place: dict[str, int] = field(default_factory=dict)
    attributes_as_text: int = 0
    dimensions_copied: int = 0
    layouts_copied: list[str] = field(default_factory=list)
    layer_states: list[str] = field(default_factory=list)
    unsupported: str = ""


def _lang_code(lang: str) -> str:
    parts = re.split(r"[-_]", str(lang or "").strip())
    head = parts[0].upper() if parts and parts[0] else ""
    return head


def guess_source_code(texts: Iterable[str]) -> str:
    """原文语言是「自动」时按文字的书写系统猜个语言代码（汉字最多 → ZH）；拉丁字母分不出语种，用 SRC。"""
    counts: dict[str, int] = {}
    for text in texts:
        for pattern, code in _SCRIPT_LANGS:
            if pattern.search(text):
                counts[code] = counts.get(code, 0) + 1
                break
    if not counts:
        return "SRC"
    return max(counts.items(), key=lambda item: item[1])[0]


def layer_names(source_lang: str, target_lang: str, texts: Iterable[str] = ()) -> LayerNames:
    """``XLT_ZH`` / ``XLT_FR`` / ``XLT_ZH-FR``：语言代码法方也看得懂，老版本 DWG 不会因为中文图层名出问题。"""
    source = _lang_code(source_lang) if str(source_lang or "").lower() not in {"", "auto"} else guess_source_code(texts)
    target = _lang_code(target_lang) or "TRN"
    if source == target:
        # 简体译繁体这类：基本代码一样，带上地区，免得三个图层撞名。
        source = str(source_lang or source).upper().replace("_", "-") if str(source_lang or "").lower() != "auto" else "SRC"
        target = str(target_lang).upper().replace("_", "-")
        if source == target:
            source = "SRC"
    return LayerNames(f"XLT_{source}", f"XLT_{target}", f"XLT_{source}-{target}")


# ── DXF 结构 ──────────────────────────────────────────────────────────────


def _name(record: Any) -> str:
    return str(record.value).strip()


def _upper(record: Any) -> str:
    return str(record.value).strip().upper()


def _sections(records: Sequence[Any]) -> dict[str, tuple[int, int]]:
    """段名 → (``0 SECTION`` 的下标, ``0 ENDSEC`` 的下标)。"""
    out: dict[str, tuple[int, int]] = {}
    index = 0
    while index < len(records) - 1:
        record = records[index]
        if record.code == 0 and _upper(record) == "SECTION" and records[index + 1].code == 2:
            name = _upper(records[index + 1])
            for end in range(index + 2, len(records)):
                if records[end].code == 0 and _upper(records[end]) == "ENDSEC":
                    out[name] = (index, end)
                    index = end
                    break
        index += 1
    return out


def _field(body: Sequence[Any], code: int, default: str = "") -> str:
    for record in body:
        if record.code == code:
            return str(record.value).strip()
    return default


def _subclass_field(body: Sequence[Any], subclass: str, code: int, default: str = "") -> str:
    inside = False
    for record in body:
        if record.code == 100:
            inside = _name(record) == subclass
            continue
        if inside and record.code == code:
            return str(record.value).strip()
    return default


@dataclass
class _Item:
    start: int
    end: int
    kind: str
    handle: str
    container: str  # 实体段里的是 "", 块里的是块名（大写）

    def slice(self, records: Sequence[Any]) -> list[Any]:
        return list(records[self.start:self.end])


def _items(records: Sequence[Any]) -> list[_Item]:
    """实体段和块段里的每个实体（块参照连同属性、SEQEND 算一个）。"""
    sections = _sections(records)
    items: list[_Item] = []
    for section in ("ENTITIES", "BLOCKS"):
        if section not in sections:
            continue
        lo, hi = sections[section]
        ranges = [(s + lo + 2, e + lo + 2) for s, e in _entity_ranges(records[lo + 2:hi])]
        container = ""
        index = 0
        while index < len(ranges):
            start, end = ranges[index]
            kind = _upper(records[start])
            if kind == "BLOCK":
                container = _field(records[start + 1:end], 2).upper()
                index += 1
                continue
            if kind == "ENDBLK":
                container = ""
                index += 1
                continue
            last = end
            body = records[start + 1:end]
            if kind in {"INSERT", "MINSERT", "POLYLINE"} and (kind == "POLYLINE" or _field(body, 66) == "1"):
                probe = index + 1
                while probe < len(ranges) and _upper(records[ranges[probe][0]]) in {"ATTRIB", "VERTEX", "SEQEND"}:
                    last = ranges[probe][1]
                    stop = _upper(records[ranges[probe][0]]) == "SEQEND"
                    probe += 1
                    if stop:
                        break
                index = probe
            else:
                index += 1
            items.append(_Item(start, last, kind, _field(body, 5).upper(), container))
    return items


def _body_key(body: Sequence[Any]) -> tuple[tuple[int, str], ...]:
    return tuple((record.code, str(record.value)) for record in body)


def _layers(records: Sequence[Any]) -> dict[str, dict[int, str]]:
    """图层名（大写）→ {组码: 值}（颜色 62、真彩色 420、线型 6、线宽 370、打印样式 390、句柄 5、名字 2、标志 70）。"""
    bounds = _table_bounds(records, "LAYER")
    out: dict[str, dict[int, str]] = {}
    if bounds is None:
        return out
    start, end = bounds
    for lo, hi in _entity_ranges(records[start:end]):
        lo += start
        hi += start
        if _upper(records[lo]) != "LAYER":
            continue
        values: dict[int, str] = {}
        for record in records[lo + 1:hi]:
            if record.code in {2, 5, 6, 62, 70, 370, 390, 420} and record.code not in values:
                values[record.code] = str(record.value).strip()
        if values.get(2):
            out[values[2].upper()] = values
    return out


def _table_handles(records: Sequence[Any], table: str) -> dict[str, str]:
    bounds = _table_bounds(records, table)
    if bounds is None:
        return {}
    start, end = bounds
    out: dict[str, str] = {}
    for lo, hi in _entity_ranges(records[start:end]):
        lo += start
        hi += start
        if _upper(records[lo]) != table:
            continue
        body = records[lo + 1:hi]
        name = _field(body, 2)
        handle = _field(body, 5) or _field(body, 105)
        if name:
            out[name.upper()] = handle
    return out


# ── 实体改图层、换句柄 ──────────────────────────────────────────────────


def _relayer(
    entity: list[Any],
    layer: str,
    layers: dict[str, dict[int, str]],
    *,
    in_block: bool,
) -> tuple[list[Any], dict[str, Any]]:
    """把实体（从 0 记录起）挪到 ``layer``，随层的颜色写成原图层的颜色。返回 (新记录, 还原用的载荷)。"""
    head, body = entity[0], list(entity[1:])
    layer_index = next((i for i, r in enumerate(body) if r.code == 8), None)
    original = _name(body[layer_index]) if layer_index is not None else "0"
    color_index = next((i for i, r in enumerate(body) if r.code == 62), None)
    true_index = next((i for i, r in enumerate(body) if r.code == 420), None)
    payload: dict[str, Any] = {
        "8": original,
        "62": body[color_index].value if color_index is not None else None,
        "420": body[true_index].value if true_index is not None else None,
    }
    by_layer = color_index is None or str(body[color_index].value).strip() == "256"
    template = body[layer_index] if layer_index is not None else head
    if layer_index is not None:
        body[layer_index] = _copy(body[layer_index], value=layer)
    else:
        anchor = next((i for i, r in enumerate(body) if r.code == 100 and _name(r) == "AcDbEntity"), 0)
        body.insert(anchor + 1, _copy(template, code=8, value=layer))
        layer_index = anchor + 1
    if by_layer:
        props = layers.get(original.upper(), {})
        if original.upper() == "0" and in_block:
            color, true_color = "0", None  # 块里 0 层的文字随块参照的颜色：写成「随块」
        else:
            try:
                color = str(abs(int(props.get(62, "7"))) or 7)
            except ValueError:
                color = "7"
            true_color = props.get(420) if true_index is None else None
        if color_index is not None:
            body[color_index] = _copy(body[color_index], value=color.rjust(len(str(body[color_index].value))))
        else:
            body.insert(layer_index + 1, _copy(template, code=62, value=color))
        if true_color:
            position = next(i for i, r in enumerate(body) if r.code == 62) + 1
            body.insert(position, _copy(template, code=420, value=true_color))
    return [head, *body], payload


def _rehandle(entities: list[list[Any]], handles: HandleAllocator, owner: str | None = None) -> list[list[Any]]:
    """复制出的一组实体换新句柄；后面跟着的属性、SEQEND 的属主换成新的头实体。"""
    out: list[list[Any]] = []
    head_handle: str | None = None
    for position, entity in enumerate(entities):
        new = handles.next()
        rebuilt: list[Any] = [entity[0]]
        owner_seen = False
        for record in _strip_owned_extras(list(entity[1:])):
            if record.code == 5:
                if new is None:
                    continue
                record = _copy(record, value=new)
            elif record.code == 330 and not owner_seen:
                owner_seen = True
                if position and head_handle:
                    record = _copy(record, value=head_handle)
                elif owner is not None:
                    record = _copy(record, value=owner)
            rebuilt.append(record)
        if position == 0:
            head_handle = new
        out.append(rebuilt)
    return out


def _split_entities(records: Sequence[Any], item: _Item) -> list[list[Any]]:
    return [list(records[item.start + s:item.start + e]) for s, e in _entity_ranges(records[item.start:item.end])]


def _flatten(entities: Iterable[list[Any]]) -> list[Any]:
    return [record for entity in entities for record in entity]


def _mark(entity: list[Any], kind: str, payload: str, can_mark: bool) -> list[Any]:
    body = strip_marker(list(entity[1:]))
    if can_mark:
        body = append_marker(body, marker_records(entity[0], kind, payload))
    return [entity[0], *body]


# ── 合成三份 ──────────────────────────────────────────────────────────────


@dataclass
class _Version:
    records: list[Any]
    by_handle: dict[str, _Item]
    added: dict[str, list[_Item]]  # 容器 → 原图没有的新实体
    layers: dict[str, dict[int, str]]
    blocks: dict[str, tuple[int, int]]  # 块名 → (BLOCK 的下标, ENDBLK 之后的下标)


def _blocks(records: Sequence[Any]) -> dict[str, tuple[int, int]]:
    sections = _sections(records)
    out: dict[str, tuple[int, int]] = {}
    if "BLOCKS" not in sections:
        return out
    lo, hi = sections["BLOCKS"]
    name = ""
    begin = -1
    for s, e in _entity_ranges(records[lo + 2:hi]):
        s += lo + 2
        e += lo + 2
        kind = _upper(records[s])
        if kind == "BLOCK":
            name = _field(records[s + 1:e], 2).upper()
            begin = s
        elif kind == "ENDBLK" and name:
            out[name] = (begin, e)
            name = ""
    return out


def _version(records: list[Any], original_handles: set[str]) -> _Version:
    by_handle: dict[str, _Item] = {}
    added: dict[str, list[_Item]] = {}
    for item in _items(records):
        if item.handle and item.handle in original_handles:
            by_handle[item.handle] = item
        else:
            added.setdefault(item.container, []).append(item)
    return _Version(records, by_handle, added, _layers(records), _blocks(records))


def _is_paper_block(name: str) -> bool:
    return name.upper().startswith("*PAPER_SPACE")


def merge_layered(
    source: list[Any],
    translated: list[Any],
    bilingual: list[Any],
    *,
    names: LayerNames,
    default_kind: str,
    lock_others: bool,
    can_mark: bool,
    copy_layouts: bool = True,
    layout_suffix: str = "",
    companion_sources: Mapping[str, str] | None = None,
) -> tuple[list[Any], LayeredReport]:
    """把原图（``source``）、仅译文写回的一份和双语写回的一份合成一张分图层的图纸。

    三份必须由同一份原图复制出来（实体句柄一一对应）。两份写回各自领的新句柄会撞号，所以两份里
    新加的、复制出的实体都在合成时重新领句柄（从三份里最大的句柄往后数）。返回合成后的记录和报告；
    合成后的 ``$HANDSEED`` 已更新。

    原图上看不见或不打印的文字（图层关着、冻结、不打印，或跟着块参照藏着）不挪到三个图层上：
    留在原图层，原地写所选那一版。``companion_sources``：双语那份里译文图层 → 原图层。
    """
    report = LayeredReport()
    items = _items(source)
    if not any(item.handle for item in items):
        report.unsupported = "no_handles"
        return list(translated if default_kind == KIND_TRANSLATION else bilingual), report
    original_handles = {item.handle for item in items if item.handle}
    versions = {
        KIND_TRANSLATION: _version(translated, original_handles),
        KIND_BILINGUAL: _version(bilingual, original_handles),
    }
    selected = versions[default_kind]
    source_layers = _layers(source)
    hidden = HiddenLayers(source)
    added_hidden = HiddenLayers(selected.records)
    own_layers = {name.upper(): layer for name, layer in (companion_sources or {}).items()}
    out = list(source)
    handles = HandleAllocator(out)
    handles._next = max(handles._next, HandleAllocator(translated)._next, HandleAllocator(bilingual)._next)
    # 每个容器末尾要追加的实体、整段换掉的实体：按下标从后往前改，前面的下标不受影响。
    replacements: list[tuple[int, int, list[Any]]] = []
    appended: dict[str, list[Any]] = {}
    new_blocks: list[tuple[str, str, list[Any]]] = []  # (原块名, 新块名, 新块的记录)
    block_numbers = _anonymous_numbers(source)

    def copy_dimension(entity: list[Any], version: _Version) -> list[Any]:
        name_index = next((i for i, r in enumerate(entity) if r.code == 2), None)
        if name_index is None:
            return entity
        block = _name(entity[name_index]).upper()
        if block not in version.blocks:
            return entity
        block_numbers["D"] = block_numbers.get("D", 0) + 1
        new_name = f"*D{block_numbers['D']}"
        begin, end = version.blocks[block]
        new_blocks.append((block, new_name, list(version.records[begin:end])))
        report.dimensions_copied += 1
        return [*entity[:name_index], _copy(entity[name_index], value=new_name), *entity[name_index + 1:]]

    def place_copy(item: _Item, version: _Version, kind: str, container: str, own_layer: str = "") -> None:
        entities = _split_entities(version.records, item)
        layer = own_layer or names.of(kind)
        payload_layer = ""
        moved: list[list[Any]] = []
        for position, entity in enumerate(entities):
            if position == 0:
                entity, payload = _relayer(entity, layer, version.layers, in_block=bool(container) and not _is_paper_block(container))
                # 记原图层：双语写回有时把文字挪到「原图层_TRANS」伴生层，那一层合成后的图里没有，记回原图里的图层。
                payload_layer = str(payload["8"])
                if payload_layer.upper() not in source_layers:
                    original = _find_entity(source, item.handle) if item.handle in original_handles else None
                    payload_layer = _field(original[1:], 8, "0") if original else "0"
                if item.kind == "DIMENSION":
                    entity = copy_dimension(entity, version)
                elif item.kind == "LEADER":
                    # 引线关联的注释文字（340）指着原文那一段：复制的引线不关联，免得两条引线抢一段文字。
                    entity = [entity[0], *(record for record in entity[1:] if record.code != 340)]
            moved.append(entity)
        moved = _rehandle(moved, handles)
        # 留在原图层的照用写回时自己的标记：它可能带着被换掉的原文，再翻时要靠它还原。
        marker = read_marker(entities[0]) if own_layer else None
        moved[0] = _mark(moved[0], *(marker or (MARK_ADDED, payload_layer)), can_mark)
        appended.setdefault(container, []).extend(_flatten(moved))

    def unseen(item: _Item) -> bool:
        return hidden.unseen(source[item.start], item.container, _field(source[item.start + 1:item.end], 8, "0"))

    # 没写图块名的标注不算：空名字就是模型空间，会把看得见的字也当成标注的一部分。
    hidden_dimensions = {
        name for item in items if "DIMENSION" in item.kind and unseen(item)
        if _DIMENSION_BLOCK.fullmatch(name := _field(source[item.start + 1:item.end], 2).upper())
    }
    for item in items:
        if not item.handle:
            continue
        container = item.container
        hidden_drawn = container in hidden_dimensions  # 看不见的标注：图上显示的那份直接改
        if _DIMENSION_BLOCK.fullmatch(container) and not hidden_drawn:
            continue  # 标注图块：跟着标注走（复制标注时一起复制）
        versions_of = {kind: version.by_handle.get(item.handle) for kind, version in versions.items()}
        original_key = _body_key(source[item.start:item.end])
        same = {
            kind: found is not None and _body_key(versions[kind].records[found.start:found.end]) == original_key
            for kind, found in versions_of.items()
        }
        if all(same.values()):
            continue
        chosen = versions_of[default_kind]
        if item.kind in _IN_PLACE_TYPES or _TABLE_BLOCK.fullmatch(container):
            replacement = chosen.slice(selected.records) if chosen is not None else []
            replacements.append((item.start, item.end, replacement))
            report.in_place[item.kind] = report.in_place.get(item.kind, 0) + 1
            continue
        if item.kind == "POLYLINE":
            continue
        in_block = bool(container) and not _is_paper_block(container)
        if hidden_drawn or item.kind != "INSERT" and unseen(item):
            replacement = chosen.slice(selected.records) if chosen is not None else []
            replacements.append((item.start, item.end, replacement))
            continue
        if item.kind == "INSERT" and item.end > _entity_end(source, item.start):
            if not _split_attributes(
                source, item, versions, names, handles, can_mark, source_layers, in_block, appended, replacements, report,
                hidden, default_kind,
            ):
                replacement = chosen.slice(selected.records) if chosen is not None else []
                replacements.append((item.start, item.end, replacement))
                report.in_place["ATTRIB"] = report.in_place.get("ATTRIB", 0) + 1
            continue
        moved, payload = _relayer(list(source[item.start:item.end]), names.source, source_layers, in_block=in_block)
        moved = _mark(moved, MARK_LAYER_SOURCE, json.dumps(payload, ensure_ascii=True, separators=(",", ":")), can_mark)
        replacements.append((item.start, item.end, moved))
        for kind, found in versions_of.items():
            if found is not None:
                place_copy(found, versions[kind], kind, container)
        report.split += 1
    # 两份写回各自新加的实体（双语的译文行、折行、图框外译文…）：放进各自图层。
    for kind, version in versions.items():
        for container, added in version.added.items():
            if _DIMENSION_BLOCK.fullmatch(container) and container not in hidden_dimensions:
                continue
            for item in added:
                if _TABLE_BLOCK.fullmatch(container):
                    if kind == default_kind:
                        entities = _rehandle(_split_entities(version.records, item), handles)
                        appended.setdefault(container, []).extend(_flatten(entities))
                    continue
                layer = _field(version.records[item.start + 1:item.end], 8, "0")
                if container in hidden_dimensions and kind != default_kind:
                    continue
                if kind == default_kind and (
                    container in hidden_dimensions or added_hidden.unseen(version.records[item.start], container, layer)
                ):
                    place_copy(item, version, kind, container, own_layers.get(layer.upper(), layer))
                    continue
                if kind != default_kind and hidden.unseen(
                    version.records[item.start], container, own_layers.get(layer.upper(), layer),
                ):
                    continue
                place_copy(item, version, kind, container)
    for start, end, replacement in sorted(replacements, key=lambda entry: entry[0], reverse=True):
        out[start:end] = replacement
    _append_to_containers(out, appended)
    for original, new_name, block in new_blocks:
        _add_block(out, block, original, new_name, handles, can_mark=can_mark)
    _merge_table_records(out, [translated, bilingual], handles)
    _take_objects(out, selected.records)
    ensure_layers(out, handles, names, default_kind, lock_others)
    if copy_layouts:
        report.layouts_copied = copy_layouts_for(out, handles, names, default_kind, suffix=layout_suffix, can_mark=can_mark)
    report.layer_states = write_layer_states(
        out, handles, names, default_kind=default_kind, both_layouts=bool(report.layouts_copied),
    )
    handles.finish()
    return out, report


def _entity_end(records: Sequence[Any], start: int) -> int:
    for index in range(start + 1, len(records)):
        if records[index].code == 0:
            return index
    return len(records)


def _split_attributes(
    source: list[Any],
    item: _Item,
    versions: dict[str, _Version],
    names: LayerNames,
    handles: HandleAllocator,
    can_mark: bool,
    source_layers: dict[str, dict[int, str]],
    in_block: bool,
    appended: dict[str, list[Any]],
    replacements: list[tuple[int, int, list[Any]]],
    report: LayeredReport,
    hidden: HiddenLayers,
    default_kind: str,
) -> bool:
    """块参照的属性：变了的原属性挪到原文图层，两版译文各改成一行单行文字放到各自图层。多行属性返回 False。

    图上看不见的属性不拆：留在原处，写所选那一版的值。
    """
    entities = _split_entities(source, item)
    head_owner = _field(entities[0][1:], 330) or None
    rebuilt: list[list[Any]] = [entities[0]]
    copies: list[list[Any]] = []
    changed = False
    for entity in entities[1:]:
        if _upper(entity[0]) != "ATTRIB":
            rebuilt.append(entity)
            continue
        handle = _field(entity[1:], 5).upper()
        found: dict[str, list[Any] | None] = {}
        for kind, version in versions.items():
            located = _find_entity(version.records, handle)
            found[kind] = located
        if all(value is not None and _body_key(value) == _body_key(entity) for value in found.values()):
            rebuilt.append(entity)
            continue
        if any(record.code == 101 for record in entity) or any(
            value is not None and any(record.code == 101 for record in value) for value in found.values()
        ):
            return False
        changed = True
        if invisible_attribute(entity, 0, len(entity)) or hidden.unseen(
            entity[0], item.container, _field(entity[1:], 8, "0"),
        ):
            rebuilt.append(found[default_kind] or entity)
            continue
        moved, payload = _relayer(entity, names.source, source_layers, in_block=in_block)
        rebuilt.append(_mark(moved, MARK_LAYER_SOURCE, json.dumps(payload, ensure_ascii=True, separators=(",", ":")), can_mark))
        for kind, value in found.items():
            if value is None:
                continue
            as_text = attribute_as_text(value, owner=head_owner)
            as_text, payload = _relayer(as_text, names.of(kind), versions[kind].layers, in_block=in_block)
            as_text = _rehandle([as_text], handles)[0]
            copies.append(_mark(as_text, MARK_ADDED, str(payload["8"]), can_mark))
            report.attributes_as_text += 1
    if changed:
        replacements.append((item.start, item.end, _flatten(rebuilt)))
        appended.setdefault(item.container, []).extend(_flatten(copies))
        report.split += 1
    return True


def _find_entity(records: Sequence[Any], handle: str) -> list[Any] | None:
    for index in range(len(records) - 1):
        record = records[index]
        if record.code == 5 and str(record.value).strip().upper() == handle and index and records[index - 1].code == 0:
            return list(records[index - 1:_entity_end(records, index - 1)])
    return None


def _anonymous_numbers(records: Sequence[Any]) -> dict[str, int]:
    numbers: dict[str, int] = {}
    for name in _table_handles(records, "BLOCK_RECORD"):
        match = re.fullmatch(r"\*([A-Z])(\d+)", name)
        if match:
            numbers[match.group(1)] = max(numbers.get(match.group(1), 0), int(match.group(2)))
    return numbers


def _append_to_containers(records: list[Any], appended: dict[str, list[Any]]) -> None:
    if not appended:
        return
    sections = _sections(records)
    inserts: list[tuple[int, list[Any]]] = []
    if "" in appended and "ENTITIES" in sections:
        inserts.append((sections["ENTITIES"][1], appended[""]))
    blocks = _blocks(records)
    for name, extra in appended.items():
        if name and name in blocks:
            begin, end = blocks[name]
            endblk = next(i for i in range(end - 1, begin, -1) if records[i].code == 0)
            inserts.append((endblk, extra))
    for position, extra in sorted(inserts, key=lambda entry: entry[0], reverse=True):
        records[position:position] = extra


def _bump_table_count(records: list[Any], table: str, delta: int) -> None:
    """表头的 70 是记录条数（AutoCAD 读图时不靠它，但保持准确）。"""
    bounds = _table_bounds(records, table)
    if bounds is None:
        return
    start = bounds[0]
    for index in range(start + 1, _entity_end(records, start)):
        if records[index].code == 70:
            try:
                count = max(0, int(str(records[index].value).strip()) + delta)
                records[index] = _copy(records[index], value=str(count))
            except ValueError:
                logger.debug("表头记录条数不是数字：%r", records[index].value)
            return


def _insert_table_record(records: list[Any], table: str, entry: list[Any]) -> None:
    bounds = _table_bounds(records, table)
    if bounds is None:
        return
    records[bounds[1]:bounds[1]] = entry
    _bump_table_count(records, table, 1)


def _add_block(
    records: list[Any], block: list[Any], original: str, new_name: str, handles: HandleAllocator, *, can_mark: bool,
) -> None:
    """按 ``block``（BLOCK…ENDBLK 的记录）新加一个匿名块 ``new_name``：块表记录、块定义、里面的实体都换新句柄。"""
    brs = _table_bounds(records, "BLOCK_RECORD")
    if brs is None:
        return
    template: list[Any] | None = None
    start, end = brs
    for lo, hi in _entity_ranges(records[start:end]):
        lo += start
        hi += start
        if _upper(records[lo]) == "BLOCK_RECORD" and _field(records[lo + 1:hi], 2).upper() == original:
            template = list(records[lo:hi])
            break
    if template is None:
        return
    record_handle = handles.next() or ""
    entry = [template[0]]
    for record in _strip_owned_extras(template[1:]):
        if record.code == 5:
            record = _copy(record, value=record_handle)
        elif record.code == 2:
            record = _copy(record, value=new_name)
        elif record.code == 340:
            record = _copy(record, value="0")
        entry.append(record)
    if can_mark:
        entry = [entry[0], *append_marker(entry[1:], marker_records(entry[0], MARK_DIMENSION_BLOCK))]
    _insert_table_record(records, "BLOCK_RECORD", entry)
    entities = [list(block[s:e]) for s, e in _entity_ranges(block)]
    rebuilt: list[list[Any]] = []
    for entity in entities:
        kind = _upper(entity[0])
        if kind in {"BLOCK", "ENDBLK"}:
            new = [entity[0]]
            owner_seen = False
            for record in _strip_owned_extras(entity[1:]):
                if record.code == 5:
                    record = _copy(record, value=handles.next() or "")
                elif record.code == 330 and not owner_seen:
                    owner_seen = True
                    record = _copy(record, value=record_handle)
                elif record.code in {2, 3} and kind == "BLOCK":
                    record = _copy(record, value=new_name)
                new.append(record)
            rebuilt.append(new)
        else:
            rebuilt.extend(_rehandle([entity], handles, owner=record_handle))
    sections = _sections(records)
    if "BLOCKS" in sections:
        position = sections["BLOCKS"][1]
        records[position:position] = _flatten(rebuilt)


def _merge_table_records(records: list[Any], others: Sequence[list[Any]], handles: HandleAllocator) -> None:
    """写回时新加的文字样式、应用名、线型（原图没有的）搬进合成的图纸。图层不搬：文字都挪到三个图层里了。"""
    for table in ("STYLE", "APPID", "LTYPE"):
        existing = set(_table_handles(records, table))
        for other in others:
            bounds = _table_bounds(other, table)
            if bounds is None:
                continue
            start, end = bounds
            for lo, hi in _entity_ranges(other[start:end]):
                lo += start
                hi += start
                if _upper(other[lo]) != table:
                    continue
                name = _field(other[lo + 1:hi], 2).upper()
                if not name or name in existing:
                    continue
                existing.add(name)
                entry = [other[lo]]
                for record in other[lo + 1:hi]:
                    if record.code == 5:
                        record = _copy(record, value=handles.next() or "")
                    entry.append(record)
                _insert_table_record(records, table, entry)


def _take_objects(records: list[Any], selected: Sequence[Any]) -> None:
    """对象段用所选那一版的：表格的单元格内容存在对象里，原地写的表格要跟着它。"""
    mine = _sections(records).get("OBJECTS")
    theirs = _sections(selected).get("OBJECTS")
    if mine is None or theirs is None:
        return
    records[mine[0]:mine[1] + 1] = list(selected[theirs[0]:theirs[1] + 1])


# ── 图层、图层状态 ────────────────────────────────────────────────────────


def ensure_layers(records: list[Any], handles: HandleAllocator, names: LayerNames, default_kind: str, lock_others: bool) -> None:
    """建（或改）三个图层：只开 ``default_kind`` 那一层；``lock_others`` 时另外两层冻结并锁住，否则关掉。"""
    for kind in (KIND_SOURCE, KIND_TRANSLATION, KIND_BILINGUAL):
        visible = kind == default_kind

        def edit(body: list[Any], visible: bool = visible) -> list[Any]:
            out: list[Any] = []
            for record in body:
                if record.code >= 1000 or record.code in {347, 348}:
                    continue
                if record.code == 62:
                    try:
                        color = abs(int(str(record.value).strip())) or 7
                    except ValueError:
                        color = 7
                    record = _copy(record, value=str(color if visible or lock_others else -color))
                elif record.code == 70:
                    flags = 0 if visible or not lock_others else 1 | 4
                    record = _copy(record, value=str(flags))
                elif record.code == 6:
                    record = _copy(record, value="Continuous")
                elif record.code == 290:
                    record = _copy(record, value="1")
                out.append(record)
            return out

        _ensure_table_record(records, handles, "LAYER", names.of(kind), edit)


_STATE_LABELS = {
    KIND_SOURCE: "Source",
    KIND_TRANSLATION: "Translation",
    KIND_BILINGUAL: "Bilingual",
}
# 图层状态只管开关、冻结、锁定（掩码 512 恒定置位），不动颜色、线型这些。
_STATE_MASK = 512 | 1 | 2 | 4


def state_names(names: LayerNames) -> dict[str, str]:
    """三个图层状态的名字：``Source ZH``、``Translation FR``、``Bilingual ZH-FR``（ASCII，老编码的 DXF 也存得下）。"""
    return {kind: f"{_STATE_LABELS[kind]} {names.of(kind)[4:]}" for kind in _STATE_LABELS}


def both_layouts_state_name(names: LayerNames, default_kind: str) -> str:
    """复制了布局时多存的第四个状态：原文和所选那层同开，原布局、复制的布局都能看能打印，如 ``Both layouts ZH FR``。"""
    return f"Both layouts {names.source[4:]} {names.of(default_kind)[4:]}"


def _state_plan(names: LayerNames, default_kind: str, both_layouts: bool) -> list[tuple[str, set[str]]]:
    plan = [(label, {kind}) for kind, label in state_names(names).items()]
    if both_layouts:
        plan.append((both_layouts_state_name(names, default_kind), {KIND_SOURCE, default_kind}))
    return plan


def _objects_template(records: Sequence[Any]) -> Any:
    sections = _sections(records)
    return records[sections["OBJECTS"][0]] if "OBJECTS" in sections else records[0]


def _object_ranges(records: Sequence[Any]) -> dict[str, tuple[int, int]]:
    """对象段里每个对象：句柄 → (起, 止)。"""
    sections = _sections(records)
    out: dict[str, tuple[int, int]] = {}
    if "OBJECTS" not in sections:
        return out
    lo, hi = sections["OBJECTS"]
    for s, e in _entity_ranges(records[lo + 2:hi]):
        s += lo + 2
        e += lo + 2
        handle = _field(records[s + 1:e], 5).upper()
        if handle:
            out[handle] = (s, e)
    return out


def _dictionary_entries(body: Sequence[Any]) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    pending: str | None = None
    for record in body:
        if record.code == 3:
            pending = _name(record)
        elif record.code in {350, 360} and pending is not None:
            entries.append((pending, str(record.value).strip().upper()))
            pending = None
    return entries


def _rec(template: Any, code: int, value: str) -> Any:
    return _copy(template, code=code, value=value)


def _new_dictionary(template: Any, handle: str, owner: str, *, hard: bool = True) -> list[Any]:
    return [
        _rec(template, 0, "DICTIONARY"),
        _rec(template, 5, handle),
        _rec(template, 102, "{ACAD_REACTORS"),
        _rec(template, 330, owner),
        _rec(template, 102, "}"),
        _rec(template, 330, owner),
        _rec(template, 100, "AcDbDictionary"),
        _rec(template, 281, "1"),
    ]


def _add_dictionary_entry(records: list[Any], dictionary: str, name: str, target: str, code: int = 350) -> None:
    ranges = _object_ranges(records)
    if dictionary not in ranges:
        return
    start, end = ranges[dictionary]
    body = records[start + 1:end]
    # 同名的先拿掉（再翻一次时覆盖）。
    cleaned: list[Any] = []
    skip = False
    for record in body:
        if skip:
            skip = False
            if record.code in {350, 360}:
                continue
        if record.code == 3 and _name(record) == name:
            skip = True
            continue
        cleaned.append(record)
    xdata = next((i for i, r in enumerate(cleaned) if r.code >= 1000), len(cleaned))
    cleaned[xdata:xdata] = [_rec(records[start], 3, name), _rec(records[start], code, target)]
    records[start + 1:end] = cleaned


def _layer_table_dictionary(records: list[Any], handles: HandleAllocator) -> str | None:
    """图层表的扩展字典（没有就建一个）的句柄。"""
    bounds = _table_bounds(records, "LAYER")
    sections = _sections(records)
    if bounds is None or "OBJECTS" not in sections:
        return None
    start, _end = bounds
    header_end = _entity_end(records, start)
    header = records[start + 1:header_end]
    table_handle = _field(header, 5)
    if not table_handle:
        return None
    for index, record in enumerate(header):
        if record.code == 102 and _name(record).upper() == "{ACAD_XDICTIONARY":
            target = header[index + 1] if index + 1 < len(header) else None
            if target is not None and target.code == 360:
                return str(target.value).strip().upper()
    handle = handles.next()
    if handle is None:
        return None
    template = records[start]
    position = next((i for i, r in enumerate(header) if r.code == 5), 0) + 1
    records[start + 1 + position:start + 1 + position] = [
        _rec(template, 102, "{ACAD_XDICTIONARY"),
        _rec(template, 360, handle),
        _rec(template, 102, "}"),
    ]
    sections = _sections(records)
    lo, _hi = sections["OBJECTS"]
    # 放在根字典后面（对象段的第一个对象是根字典）。
    root_end = _entity_end(records, lo + 2)
    records[root_end:root_end] = _new_dictionary(_objects_template(records), handle, table_handle)
    return handle.upper()


def write_layer_states(
    records: list[Any],
    handles: HandleAllocator,
    names: LayerNames,
    *,
    default_kind: str = KIND_TRANSLATION,
    both_layouts: bool = False,
) -> list[str]:
    """存命名图层状态：三个各开一层、关另外两层；复制了布局时再加一个原文和所选那层同开的。

    返回存好的状态名（存不了返回空）。
    """
    layer_info = _layers(records)
    if any(name.upper() not in layer_info for name in names.all()):
        return []
    xdict = _layer_table_dictionary(records, handles)
    if xdict is None:
        return []
    ranges = _object_ranges(records)
    if xdict not in ranges:
        return []
    start, end = ranges[xdict]
    entries = dict(_dictionary_entries(records[start + 1:end]))
    states = entries.get("ACAD_LAYERSTATES")
    template = _objects_template(records)
    if states is None or states.upper() not in ranges:
        states = handles.next()
        if states is None:
            return []
        records[end:end] = _new_dictionary(template, states, xdict)
        _add_dictionary_entry(records, xdict, "ACAD_LAYERSTATES", states, code=360)
    states = states.upper()
    plan = _state_plan(names, default_kind, both_layouts)
    # 上次存的全删掉，包括上次所选不同时的「Both layouts …」，免得留下没人用的旧状态。
    old_labels = set(state_names(names).values()) | {
        both_layouts_state_name(names, kind) for kind in (KIND_TRANSLATION, KIND_BILINGUAL)
    }
    _drop_old_states(records, states, old_labels)
    linetypes = _table_handles(records, "LTYPE")
    written: list[str] = []
    new_objects: list[Any] = []
    for label, visible in plan:
        handle = handles.next()
        if handle is None:
            return []
        body = [
            _rec(template, 0, "XRECORD"),
            _rec(template, 5, handle),
            _rec(template, 102, "{ACAD_REACTORS"),
            _rec(template, 330, states),
            _rec(template, 102, "}"),
            _rec(template, 330, states),
            _rec(template, 100, "AcDbXrecord"),
            _rec(template, 280, "1"),
            _rec(template, 91, str(_STATE_MASK)),
            _rec(template, 301, f"XL Translator: {label}"),
            _rec(template, 302, "0"),
        ]
        for other in (KIND_SOURCE, KIND_TRANSLATION, KIND_BILINGUAL):
            info = layer_info[names.of(other).upper()]
            try:
                color = abs(int(info.get(62, "7"))) or 7
            except ValueError:
                color = 7
            flags = 8 | (0 if other in visible else 1)  # 每层的标志：1 关、2 冻结、4 锁定、8 可打印
            body += [
                _rec(template, 330, info.get(5, "0")),
                _rec(template, 90, str(flags)),
                _rec(template, 62, str(color)),
                _rec(template, 370, info.get(370, "-3")),
                _rec(template, 331, linetypes.get(info.get(6, "CONTINUOUS").upper(), "0")),
            ]
            if info.get(390):
                body.append(_rec(template, 390, info[390]))
        new_objects += body
        _add_dictionary_entry(records, states, label, handle)
        written.append(label)
    sections = _sections(records)
    position = sections["OBJECTS"][1]
    records[position:position] = new_objects
    return written


def _drop_old_states(records: list[Any], states: str, labels: set[str]) -> None:
    """再翻一次时，上次存的同名图层状态先删掉（字典条目和它指的记录），免得留下没人指的旧记录。"""
    ranges = _object_ranges(records)
    if states not in ranges:
        return
    start, end = ranges[states]
    old = [target for name, target in _dictionary_entries(records[start + 1:end]) if name in labels]
    for name in labels:
        ranges = _object_ranges(records)
        start, end = ranges[states]
        body = list(records[start + 1:end])
        for index, record in enumerate(body[:-1]):
            if record.code == 3 and _name(record) == name and body[index + 1].code in {350, 360}:
                del body[index:index + 2]
                records[start + 1:end] = body
                break
    for handle in old:
        ranges = _object_ranges(records)
        if handle in ranges:
            lo, hi = ranges[handle]
            del records[lo:hi]


# ── 布局：复制一份所选版本 ────────────────────────────────────────────────


@dataclass
class _Layout:
    handle: str
    name: str
    block_record: str
    tab: int
    start: int
    end: int


def _layouts(records: Sequence[Any]) -> list[_Layout]:
    out: list[_Layout] = []
    for handle, (start, end) in _object_ranges(records).items():
        if _upper(records[start]) != "LAYOUT":
            continue
        body = records[start + 1:end]
        name = _subclass_field(body, "AcDbLayout", 1)
        owner = ""
        tab = 0
        inside = False
        for record in body:
            if record.code == 100:
                inside = _name(record) == "AcDbLayout"
                continue
            if inside and record.code == 330:
                owner = str(record.value).strip().upper()
            if inside and record.code == 71:
                try:
                    tab = int(str(record.value).strip())
                except ValueError:
                    tab = 0
        if name and name.upper() != "MODEL":
            out.append(_Layout(handle, name, owner, tab, start, end))
    return sorted(out, key=lambda layout: layout.tab)


def _block_record_names(records: Sequence[Any]) -> dict[str, str]:
    """块表记录句柄 → 块名（大写）。"""
    return {handle.upper(): name for name, handle in _table_handles(records, "BLOCK_RECORD").items() if handle}


def _paper_items(records: Sequence[Any], layout: _Layout, block_names: dict[str, str]) -> list[_Item]:
    block = block_names.get(layout.block_record, "")
    out: list[_Item] = []
    for item in _items(records):
        if item.container == block and block:
            out.append(item)
        elif not item.container:
            owner = _field(records[item.start + 1:_entity_end(records, item.start)], 330).upper()
            if owner == layout.block_record:
                out.append(item)
    return out


def _viewport_handles(records: Sequence[Any], items: Sequence[_Item]) -> list[tuple[int, int]]:
    """布局里要冻结图层的视口（跳过整张图纸那个总视口：ID 1，或布局里的第一个视口）。"""
    out: list[tuple[int, int]] = []
    first = True
    for item in items:
        if item.kind != "VIEWPORT":
            continue
        viewport_id = _field(records[item.start + 1:item.end], 69)
        if first or viewport_id == "1":
            first = False
            continue
        out.append((item.start, item.end))
    return out


def _freeze_in_viewport(entity: list[Any], layer_handles: Sequence[str], *, unfreeze: Sequence[str] = ()) -> list[Any]:
    """视口里冻结这些图层（组码 331，可多条），已冻结的不重复；``unfreeze`` 里的先解冻。"""
    thawed = {handle.upper() for handle in unfreeze if handle}
    if thawed:
        entity = [r for r in entity if not (r.code == 331 and str(r.value).strip().upper() in thawed)]
    existing = {str(r.value).strip().upper() for r in entity if r.code == 331}
    wanted = [handle for handle in layer_handles if handle and handle.upper() not in existing]
    if not wanted:
        return entity
    anchor = max((i for i, r in enumerate(entity) if r.code == 331), default=None)
    if anchor is None:
        anchor = next((i for i, r in enumerate(entity) if r.code == 72), None)
    if anchor is None:
        anchor = next((i for i, r in enumerate(entity) if r.code >= 1000), len(entity)) - 1
    return [*entity[:anchor + 1], *(_rec(entity[anchor], 331, handle) for handle in wanted), *entity[anchor + 1:]]


def _layout_object_dictionary(records: Sequence[Any]) -> str | None:
    """根字典里 ``ACAD_LAYOUT`` 那一项指向的布局字典。"""
    root = _sections(records).get("OBJECTS")
    if root is None:
        return None
    lo = root[0] + 2
    end = _entity_end(records, lo)
    for name, target in _dictionary_entries(records[lo + 1:end]):
        if name.upper() == "ACAD_LAYOUT":
            return target
    return None


def remove_layout_copies(records: list[Any]) -> int:
    """删掉上次「分图层」复制出的译文版布局（布局对象、块表记录、块定义、字典条目）。返回删了几个。"""
    removed = 0
    while True:
        target: _Layout | None = None
        for layout in _layouts(records):
            marker = read_marker(records[layout.start + 1:layout.end])
            if marker is not None and marker[0] == MARK_LAYOUT_COPY:
                target = layout
                break
        if target is None:
            return removed
        removed += 1
        block_names = _block_record_names(records)
        block = block_names.get(target.block_record, "")
        # 先删对象，再删块，最后删表记录（下标从后往前）。
        del records[target.start:target.end]
        dictionary = _layout_object_dictionary(records)
        ranges = _object_ranges(records)
        if dictionary in ranges:
            start, end = ranges[dictionary]
            body = list(records[start + 1:end])
            cleaned: list[Any] = []
            skip = False
            for record in body:
                if skip:
                    skip = False
                    if record.code == 350:
                        continue
                if record.code == 3 and _name(record) == target.name:
                    skip = True
                    continue
                cleaned.append(record)
            records[start + 1:end] = cleaned
        blocks = _blocks(records)
        if block in blocks:
            begin, end = blocks[block]
            del records[begin:end]
        sections = _sections(records)
        if "ENTITIES" in sections:
            lo, hi = sections["ENTITIES"]
            for s, e in reversed(_entity_ranges(records[lo + 2:hi])):
                s += lo + 2
                e += lo + 2
                if _field(records[s + 1:e], 330).upper() == target.block_record:
                    del records[s:e]
        bounds = _table_bounds(records, "BLOCK_RECORD")
        if bounds is not None:
            start, end = bounds
            for lo, hi in _entity_ranges(records[start:end]):
                lo += start
                hi += start
                if _upper(records[lo]) == "BLOCK_RECORD" and _field(records[lo + 1:hi], 5).upper() == target.block_record:
                    del records[lo:hi]
                    _bump_table_count(records, "BLOCK_RECORD", -1)
                    break


def copy_layouts_for(
    records: list[Any],
    handles: HandleAllocator,
    names: LayerNames,
    default_kind: str,
    *,
    suffix: str = "",
    can_mark: bool = True,
) -> list[str]:
    """每个有内容的布局复制一份所选版本；原布局视口冻结两个译文图层，复制的冻结原文和没选的那层。"""
    layer_info = _layers(records)
    if any(name.upper() not in layer_info for name in names.all()):
        return []
    layer_handle = {kind: layer_info[names.of(kind).upper()].get(5, "") for kind in (KIND_SOURCE, KIND_TRANSLATION, KIND_BILINGUAL)}
    other_kind = KIND_BILINGUAL if default_kind == KIND_TRANSLATION else KIND_TRANSLATION
    suffix = suffix or names.of(default_kind)[4:]
    copied: list[str] = []
    for layout in _layouts(records):
        block_names = _block_record_names(records)
        items = _paper_items(records, layout, block_names)
        viewports = _viewport_handles(records, items)
        content = [item for item in items if item.kind != "VIEWPORT"]
        if not content and not viewports:
            continue
        # 原布局：视口里冻结两个译文图层。
        for start, end in sorted(viewports, reverse=True):
            records[start:end] = _freeze_in_viewport(
                list(records[start:end]), [layer_handle[KIND_TRANSLATION], layer_handle[KIND_BILINGUAL]],
            )
        new_name = f"{layout.name} {suffix}"
        if any(other.name == new_name for other in _layouts(records)):
            continue
        layouts = _layouts(records)
        current = next(other for other in layouts if other.handle == layout.handle)
        block_names = _block_record_names(records)
        items = _paper_items(records, current, block_names)
        _copy_layout(
            records, current, items, new_name, handles,
            keep_layer=names.of(default_kind),
            drop_layers={names.source.upper(), names.of(other_kind).upper()},
            freeze=[layer_handle[KIND_SOURCE], layer_handle[other_kind]],
            thaw=list(layer_handle.values()),
            tab=max((other.tab for other in layouts), default=0) + 1,
            can_mark=can_mark,
        )
        copied.append(new_name)
        _collapse_to_source(records, layout.handle, names)
    return copied


def _collapse_to_source(records: list[Any], layout_handle: str, names: LayerNames) -> None:
    """有了译文版布局以后，原布局图纸空间里的文字（图框、图签）就只留原文、放回原图层：
    图纸空间的文字不受视口冻结管，不收回来的话原布局会跟着全局开着的图层显示译文。"""
    layout = next((item for item in _layouts(records) if item.handle == layout_handle), None)
    if layout is None:
        return
    translated = {names.translation.upper(), names.bilingual.upper()}
    items = _paper_items(records, layout, _block_record_names(records))
    for item in sorted(items, key=lambda entry: entry.start, reverse=True):
        head = records[item.start:_entity_end(records, item.start)]
        layer = _field(head[1:], 8).upper()
        if layer in translated:
            del records[item.start:item.end]
            continue
        if layer != names.source.upper():
            continue
        group = _split_entities(records, item)
        rebuilt: list[Any] = []
        for entity in group:
            marker = read_marker(entity[1:])
            if marker is not None and marker[0] == MARK_LAYER_SOURCE:
                try:
                    payload = json.loads(marker[1] or "{}")
                except ValueError:
                    payload = {}
                entity = [entity[0], *_restore_layer(strip_marker(list(entity[1:])), payload)]
            rebuilt.extend(entity)
        records[item.start:item.end] = rebuilt


def _copy_layout(
    records: list[Any],
    layout: _Layout,
    items: Sequence[_Item],
    new_name: str,
    handles: HandleAllocator,
    *,
    keep_layer: str,
    drop_layers: set[str],
    freeze: Sequence[str],
    thaw: Sequence[str],
    tab: int,
    can_mark: bool,
) -> None:
    block_names = _block_record_names(records)
    paper_numbers = [
        int(match.group(1))
        for name in block_names.values()
        if (match := re.fullmatch(r"\*PAPER_SPACE(\d+)", name))
    ]
    block_name = f"*Paper_Space{max(paper_numbers, default=-1) + 1}"
    record_handle = handles.next() or ""
    layout_handle = handles.next() or ""
    # 1) 图纸空间里的实体：原文和没选的那层不要；所选那层挪回原图层（固定版本，不随图层开关）。
    entities_out: list[list[Any]] = []
    viewport_map: dict[str, str] = {}
    # 整张图纸那个总视口不冻结；复制来的视口带着原布局的冻结设置，先把三个图层解冻再按这一版冻结。
    freezable = {start for start, _end in _viewport_handles(records, items)}
    for item in items:
        group = _split_entities(records, item)
        head_body = group[0][1:]
        layer = _field(head_body, 8).upper()
        if layer in drop_layers:
            continue
        marker = read_marker(head_body)
        if layer == keep_layer.upper() and marker is not None:
            original = marker[1] or "0"
            group[0] = [group[0][0], *[
                _copy(r, value=original) if r.code == 8 else r for r in strip_marker(list(head_body))
            ]]
        if item.kind == "VIEWPORT" and item.start in freezable:
            group[0] = _freeze_in_viewport(group[0], freeze, unfreeze=thaw)
        old = _field(head_body, 5).upper()
        rebuilt = _rehandle(group, handles, owner=record_handle)
        if item.kind == "VIEWPORT":
            viewport_map[old] = _field(rebuilt[0][1:], 5).upper()
        for entity in rebuilt:
            # 图纸空间的实体（组码 67 = 1）；块里的属主已换成新块表记录。
            entities_out.append(entity)
    # 2) 块表记录。
    bounds = _table_bounds(records, "BLOCK_RECORD")
    if bounds is None:
        return
    start, end = bounds
    template: list[Any] | None = None
    for lo, hi in _entity_ranges(records[start:end]):
        lo += start
        hi += start
        if _upper(records[lo]) == "BLOCK_RECORD" and _field(records[lo + 1:hi], 5).upper() == layout.block_record:
            template = list(records[lo:hi])
            break
    if template is None:
        return
    entry = [template[0]]
    for record in _strip_owned_extras(template[1:]):
        if record.code == 5:
            record = _copy(record, value=record_handle)
        elif record.code == 2:
            record = _copy(record, value=block_name)
        elif record.code == 340:
            record = _copy(record, value=layout_handle)
        entry.append(record)
    _insert_table_record(records, "BLOCK_RECORD", entry)
    # 3) 块定义（BLOCK…ENDBLK）：照原布局的块头抄。
    blocks = _blocks(records)
    source_block = blocks.get(block_names.get(layout.block_record, ""))
    if source_block is None:
        return
    begin, block_end = source_block
    block_ranges = [(s + begin, e + begin) for s, e in _entity_ranges(records[begin:block_end])]
    head = list(records[block_ranges[0][0]:block_ranges[0][1]])
    tail = list(records[block_ranges[-1][0]:block_ranges[-1][1]])

    def retag(entity: list[Any], *, is_block: bool) -> list[Any]:
        out = [entity[0]]
        owner_seen = False
        for record in _strip_owned_extras(entity[1:]):
            if record.code == 5:
                record = _copy(record, value=handles.next() or "")
            elif record.code == 330 and not owner_seen:
                owner_seen = True
                record = _copy(record, value=record_handle)
            elif record.code in {2, 3} and is_block:
                record = _copy(record, value=block_name)
            out.append(record)
        return out

    new_block = [*retag(head, is_block=True), *_flatten(entities_out), *retag(tail, is_block=False)]
    sections = _sections(records)
    position = sections["BLOCKS"][1]
    records[position:position] = new_block
    # 4) 布局对象：抄原布局，换名字、标签顺序、块表记录、最后激活的视口。
    ranges = _object_ranges(records)
    lo, hi = ranges[layout.handle]
    original_layout = list(records[lo:hi])
    rebuilt_layout: list[Any] = [original_layout[0]]
    inside = False
    skip_group = False
    for record in original_layout[1:]:
        if record.code == 102:
            value = _name(record)
            if value.upper() == "{ACAD_XDICTIONARY":
                skip_group = True
                continue
            if skip_group and value == "}":
                skip_group = False
                continue
        if skip_group or record.code >= 1000:
            continue
        if record.code == 100:
            inside = _name(record) == "AcDbLayout"
        if record.code == 5:
            record = _copy(record, value=layout_handle)
        elif inside and record.code == 1:
            record = _copy(record, value=new_name)
        elif inside and record.code == 71:
            record = _copy(record, value=str(tab))
        elif inside and record.code == 330:
            record = _copy(record, value=record_handle)
        elif inside and record.code == 331:
            record = _copy(record, value=viewport_map.get(str(record.value).strip().upper(), "0"))
        rebuilt_layout.append(record)
    if can_mark:
        rebuilt_layout = [rebuilt_layout[0], *append_marker(rebuilt_layout[1:], marker_records(rebuilt_layout[0], MARK_LAYOUT_COPY))]
    records[hi:hi] = rebuilt_layout
    dictionary = _layout_object_dictionary(records)
    if dictionary is not None:
        _add_dictionary_entry(records, dictionary, new_name, layout_handle)


# ── 再翻一次：还原 ─────────────────────────────────────────────────────────


def restore_layered(records: list[Any]) -> int:
    """撤掉上次「分图层」：原文挪回原图层、恢复颜色，译文版布局删掉（两版译文的实体由 MARK_ADDED 那一步删）。"""
    touched = remove_layout_copies(records) + _remove_dimension_blocks(records)
    for start, end in reversed(_entity_ranges(records)):
        body = records[start + 1:end]
        marker = read_marker(body)
        if marker is None or marker[0] != MARK_LAYER_SOURCE:
            continue
        try:
            payload = json.loads(marker[1] or "{}")
        except ValueError as exc:
            logger.debug("分图层还原载荷解析失败，只去掉标记：%s", exc)
            payload = {}
        cleaned = _restore_layer(strip_marker(list(body)), payload)
        records[start + 1:end] = cleaned
        touched += 1
    return touched


def _remove_dimension_blocks(records: list[Any]) -> int:
    """删掉上次复制标注时一起复制的标注图块（块表记录和块定义）；复制的标注本身带「新增」标记，随后一步删。"""
    bounds = _table_bounds(records, "BLOCK_RECORD")
    if bounds is None:
        return 0
    start, end = bounds
    doomed: list[tuple[int, int, str]] = []
    for lo, hi in _entity_ranges(records[start:end]):
        lo += start
        hi += start
        body = records[lo + 1:hi]
        marker = read_marker(body)
        if _upper(records[lo]) == "BLOCK_RECORD" and marker is not None and marker[0] == MARK_DIMENSION_BLOCK:
            doomed.append((lo, hi, _field(body, 2).upper()))
    if not doomed:
        return 0
    names = {name for _lo, _hi, name in doomed}
    for name in names:
        blocks = _blocks(records)
        if name in blocks:
            begin, finish = blocks[name]
            del records[begin:finish]
    for lo, hi, _name_ in sorted(doomed, reverse=True):
        del records[lo:hi]
    _bump_table_count(records, "BLOCK_RECORD", -len(doomed))
    return len(doomed)


def _restore_layer(body: list[Any], payload: dict[str, Any]) -> list[Any]:
    if not payload:
        return body
    out: list[Any] = []
    for record in body:
        if record.code == 8 and payload.get("8") is not None:
            record = _copy(record, value=str(payload["8"]))
        elif record.code == 62:
            if payload.get("62") is None:
                continue
            record = _copy(record, value=str(payload["62"]))
        elif record.code == 420:
            if payload.get("420") is None:
                continue
            record = _copy(record, value=str(payload["420"]))
        out.append(record)
    return out


def layered_summary(report: LayeredReport, names: LayerNames, default_kind: str) -> list[str]:
    """给运行日志的几句话。"""
    lines = [
        f"已按图层分开写入：原文在 {names.source}，仅译文在 {names.translation}，双语在 {names.bilingual}；"
        f"共 {report.split} 处文字分成三版，打开图纸默认显示{'仅译文' if default_kind == KIND_TRANSLATION else '双语'}",
    ]
    if report.layer_states:
        lines.append(f"已存图层状态：{'、'.join(report.layer_states)}（AutoCAD 图层状态管理器里一键切换）")
    if report.layouts_copied:
        both = both_layouts_state_name(names, default_kind)
        lines.append(
            f"已复制译文版布局：{'、'.join(report.layouts_copied)}；打开时只显示所选那版，"
            f"要同时看或打印原布局和译文布局，切到图层状态 {both}"
        )
    if report.in_place:
        detail = "、".join(f"{_IN_PLACE_LABELS.get(kind, kind)} {count} 处" for kind, count in report.in_place.items())
        lines.append(f"以下文字和图形连在一起、无法拆到图层上，已按所选版本原地写入：{detail}")
    return lines


_IN_PLACE_LABELS = {
    "ACAD_TABLE": "表格",
    "ATTDEF": "块属性定义",
    "MINSERT": "多重插入块",
    "ATTRIB": "多行块属性",
}


def default_kind_of(value: str) -> str:
    return KIND_BILINGUAL if str(value or "").strip().lower() in {KIND_BILINGUAL, "source_first"} else KIND_TRANSLATION


