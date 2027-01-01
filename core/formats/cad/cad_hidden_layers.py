"""图上看不见的文字，译文也不能露出来：看图层的显示状态，给译文挑图层。

双语新排版把译文写成另一个实体、放到 ``<原图层>_TRANS``；分图层把文字挪到三个统一的图层。原图层关着、
冻结、不打印，或者文字跟着块参照一起藏起来的，这两种写法都要照原来的状态来。
"""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.formats.cad.cad_geometry import entity_ranges, parse_int

# 译文直接留在原图层上的记号（图层名里不会有 \x00）。
_KEEP = "\x00"
_SPACES = ("*MODEL_SPACE", "*PAPER_SPACE")
# 显示的内容在块里、块里 0 层的文字跟着它自己图层走的实体。
_BLOCK_USERS = frozenset({
    "INSERT", "MINSERT", "ACAD_TABLE", "DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION",
})


@dataclass(frozen=True)
class LayerState:
    off: bool = False
    frozen: bool = False
    plottable: bool = True
    #: 在哪些视口里单独冻结（视口实体的先后号）。
    viewports: frozenset[int] = frozenset()
    #: 新视口里默认冻结（图层标志 70 的 2）。
    frozen_in_new: bool = False
    handle: str = ""

    @property
    def unseen(self) -> bool:
        return self.off or self.frozen

    @property
    def display(self) -> tuple[Any, ...]:
        """图上怎么显示：一样的文字，译文可以合在一个图层上。"""
        return self.off, self.frozen, self.plottable, self.viewports


_SHOWN = LayerState()


def _fields(records: Sequence[Any], start: int, end: int, codes: Collection[int]) -> dict[int, str]:
    found: dict[int, str] = {}
    for index in range(start + 1, end):
        record = records[index]
        if record.code in codes and record.code not in found:
            found[record.code] = str(record.value).strip()
    return found


class HiddenLayers:
    """一张图的图层显示状态，和哪些文字跟着块参照一起藏着。"""

    def __init__(self, records: Sequence[Any]) -> None:
        raw: dict[str, dict[int, str]] = {}
        viewports: dict[str, set[int]] = {}
        users: dict[str, list[tuple[str, str]]] = {}
        self._insert_layer: dict[int, str] = {}
        block = insert = ""
        viewport = 0
        for start, end in entity_ranges(records):
            kind = str(records[start].value).strip().upper()
            if kind == "LAYER":
                values = _fields(records, start, end, {2, 5, 62, 70, 290})
                raw[values.get(2, "").upper()] = values
            elif kind == "BLOCK":
                block = _fields(records, start, end, {2}).get(2, "").upper()
            elif kind == "ENDBLK":
                block = ""
            elif kind == "VIEWPORT":
                viewport += 1
                for index in range(start + 1, end):
                    if records[index].code == 331:
                        viewports.setdefault(str(records[index].value).strip().upper(), set()).add(viewport)
            elif kind in _BLOCK_USERS:
                insert = _fields(records, start, end, {8}).get(8, "0").upper()
                for index in range(start + 1, end):
                    if records[index].code == 2:
                        users.setdefault(str(records[index].value).strip().upper(), []).append((block, insert))
            elif kind == "ATTRIB":
                self._insert_layer[id(records[start])] = insert
        self._states = {
            name: LayerState(
                off=parse_int(values.get(62), 7) < 0,
                frozen=bool(parse_int(values.get(70)) & 1),
                plottable=parse_int(values.get(290), 1) != 0,
                viewports=frozenset(viewports.get(values.get(5, "").upper(), ())),
                frozen_in_new=bool(parse_int(values.get(70)) & 2),
                handle=values.get(5, "").upper(),
            )
            for name, values in raw.items()
        }
        # 块里 0 层的文字随块参照的图层：有一处插在关着（或不打印）的图层上的块。嵌套的 0 层一层层往里传。
        self._follows: set[str] = set()
        pending = True
        while pending:
            pending = False
            for name, places in users.items():
                if name not in self._follows and any(
                    (outer in self._follows) if layer == "0" and outer and not outer.startswith(_SPACES)
                    else self.state(layer).off or not self.state(layer).plottable
                    for outer, layer in places
                ):
                    self._follows.add(name)
                    pending = True

    def state(self, layer: str) -> LayerState:
        return self._states.get(layer.strip().upper(), _SHOWN)

    def _carrier(self, head: Any, layer: str) -> str:
        """属性值藏不藏还要看所属的块参照：块参照的图层更隐蔽时交回那个图层，否则是空的。"""
        insert = self._insert_layer.get(id(head), "")
        if not insert or self.state(layer).unseen:
            return ""
        outer = self.state(insert)
        if outer.frozen or (outer.viewports - self.state(layer).viewports):
            return insert
        return insert if layer.strip() == "0" and (outer.off or not outer.plottable) else ""

    def companion_source(self, head: Any, block: str, layer: str) -> str:
        """给这个实体（``0`` 记录）的译文挑图层时，当它在哪个图层上；没有特别情况就是它自己的图层。"""
        if layer.strip() == "0" and block.upper() in self._follows:
            return _KEEP + layer
        return self._carrier(head, layer) or layer

    def display(self, head: Any, block: str, layer: str) -> tuple[Any, ...]:
        """这段文字怎么显示；不一样的不能合成一段译文，不然看得见的会跟着藏起来，藏着的会露出来。"""
        source = self.companion_source(head, block, layer)
        return (_KEEP,) if kept_layer(source) else self.state(source).display

    def unseen(self, head: Any, block: str, layer: str) -> bool:
        """图上看不见或不打印：分图层时不能挪到统一的图层上。只在某个视口里冻结的不算。"""
        if layer.strip() == "0" and block.upper() in self._follows:
            return True
        states = [self.state(name) for name in (layer, self._carrier(head, layer)) if name]
        return any(state.unseen or not state.plottable for state in states)


def kept_layer(source: str) -> str:
    """:meth:`HiddenLayers.companion_source` 说译文要留在原图层上时是那个图层名，否则是空的。"""
    return source[len(_KEEP):] if source.startswith(_KEEP) else ""


def invisible_attribute(records: Sequence[Any], start: int, end: int) -> bool:
    """属性标了「不可见」（第一个组码 70 的 1；后面内嵌的多行文字另有自己的 70）。"""
    return str(records[start].value).strip().upper() == "ATTRIB" and bool(
        parse_int(_fields(records, start, end, {70}).get(70)) & 1
    )


def freeze_in_viewports(records: list[Any], sources: Mapping[str, str], copy_record: Any) -> None:
    """布局视口里单独冻结了原图层的（组码 331），译文图层也冻结。``sources``：译文图层 → 原图层。"""
    if not sources:
        return
    layers = HiddenLayers(records)
    targets: dict[str, list[str]] = {}
    for target, source in sources.items():
        if layers.state(source).viewports and layers.state(target).handle:
            targets.setdefault(layers.state(source).handle, []).append(layers.state(target).handle)
    if not targets:
        return
    for start, end in reversed(list(entity_ranges(records))):
        if str(records[start].value).strip().upper() != "VIEWPORT":
            continue
        frozen = [index for index in range(start + 1, end) if records[index].code == 331]
        known = {str(records[index].value).strip().upper() for index in frozen}
        added = [
            copy_record(records[index], value=handle)
            for index in frozen for handle in targets.get(str(records[index].value).strip().upper(), ())
            if handle not in known
        ]
        if added:
            records[frozen[-1] + 1:frozen[-1] + 1] = added
