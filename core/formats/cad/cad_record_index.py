"""写回时查「这个实体现在在记录表的哪一段」，不必每次把整张图从头扫一遍。

双语写回（core.cad_bilingual_v3）每放一条译文都要知道原实体现在的起止位置：前面插进的
译文、伴生图层会把它往后推。以前每次都重扫整张图（几百万条记录）建一张「实体 → 位置」表，
一张 80 MB 的图要扫几千遍，写回排版一停就是半小时。

这里换成：开始时扫一遍记下每个实体的位置，之后记录表每改一次（切片赋值、删除），就记下
「在哪儿、长度变了多少」；查位置时把最初的位置按这些改动依次推过去，再核对推出来的那条
记录确实是这个实体的开头。核对不上（被替换、被删掉，或有记不到的改法）就退回整张重扫，
所以结果和以前逐次重扫完全一样，只是快。
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Sequence
from typing import Any, SupportsIndex

# 攒下的改动超过这么多条就整张重扫一次重新起算：查一次位置要把改动挨个推一遍，
# 改动太多时一次重扫（几百毫秒）比几千次长推划算。
_REBASE_AFTER = 1024


def entity_ranges(records: Sequence[Any]) -> list[tuple[int, int]]:
    """每个实体（以 0 组码开头的一段）在记录表里的 ``[start, end)``。"""
    starts = [index for index, record in enumerate(records) if record.code == 0]
    starts.append(len(records))
    return list(itertools.pairwise(starts))


class TrackedRecords(list):
    """会记下自己每次改动的记录表，配合 :class:`EntitySpans` 查实体位置。

    只认切片赋值和删除（写回只用这两种改法）；追加在末尾不挪动别人，不用记；
    其余会挪动位置的方法一律让已有的位置作废，下次查询时整张重扫。
    """

    def __init__(self, records: Iterable[Any] = ()) -> None:
        super().__init__(records)
        # (起点, 原终点, 新长度)，按发生顺序。
        self.mutations: list[tuple[int, int, int]] = []
        self.base: dict[int, int] | None = None
        self.base_mutations = 0
        # 整张重扫的次数：测试用它确认没有退回逐条重扫。
        self.full_scans = 0

    def rebase(self) -> dict[int, int]:
        self.full_scans += 1
        self.base = {id(self[start]): start for start, _end in entity_ranges(self)}
        self.base_mutations = len(self.mutations)
        return self.base

    def _invalidate(self) -> None:
        self.base = None

    def __setitem__(self, key: Any, value: Any) -> None:
        if isinstance(key, slice):
            start, stop, step = key.indices(len(self))
            if step != 1:
                super().__setitem__(key, value)
                self._invalidate()
                return
            stop = max(start, stop)
            items = list(value)
            heads_touched = len(items) == stop - start and any(
                getattr(item, "code", None) == 0 for item in (*self[start:stop], *items)
            )
            super().__setitem__(slice(start, stop), items)
            # 等长替换不挪动别人，只在换进、换出实体开头时记一笔（查不到时才知道要重扫）。
            if len(items) != stop - start or heads_touched:
                self.mutations.append((start, stop, len(items)))
            return
        super().__setitem__(key, value)

    def __delitem__(self, key: Any) -> None:
        if isinstance(key, slice):
            start, stop, step = key.indices(len(self))
            super().__delitem__(key)
            if step != 1:
                self._invalidate()
            elif stop > start:
                self.mutations.append((start, stop, 0))
            return
        index = key.__index__() if not isinstance(key, int) else key
        if index < 0:
            index += len(self)
        super().__delitem__(key)
        self.mutations.append((index, index + 1, 0))

    def insert(self, index: SupportsIndex, value: Any) -> None:
        super().insert(index, value)
        self._invalidate()

    def pop(self, index: SupportsIndex = -1) -> Any:
        value = super().pop(index)
        self._invalidate()
        return value

    def remove(self, value: Any) -> None:
        super().remove(value)
        self._invalidate()

    def clear(self) -> None:
        super().clear()
        self._invalidate()

    def sort(self, *args: Any, **kwargs: Any) -> None:
        super().sort(*args, **kwargs)
        self._invalidate()

    def reverse(self) -> None:
        super().reverse()
        self._invalidate()


class DescendingInserts:
    """收集从后往前的独立插入。调用方在其它编辑改变下标前先调用 flush。"""

    def __init__(self, records: list[Any]) -> None:
        self.records = records
        self.pending: list[tuple[int, list[Any]]] = []

    def add(self, position: int, items: list[Any]) -> None:
        # 同一位置后插的排在前面，与逐次切片一致。
        assert not self.pending or position <= self.pending[-1][0]
        self.pending.append((position, items))

    def flush(self) -> None:
        # 混合编辑中间的短串直接插入，避免为了几条记录复制整图。
        if len(self.pending) < 64:
            for position, items in self.pending:
                self.records[position:position] = items
        else:
            merged: list[Any] = []
            cursor = 0
            for position, items in reversed(self.pending):
                merged.extend(self.records[cursor:position])
                merged.extend(items)
                cursor = position
            merged.extend(self.records[cursor:])
            self.records[:] = merged
        self.pending.clear()


class EntitySpans:
    """「实体开头记录的 id → 现在的 ``(start, end)``」，按需推算，接口和以前那张 dict 一样能用。"""

    def __init__(self, records: TrackedRecords) -> None:
        self._records = records

    def _locate(self, head_id: int) -> tuple[int, int] | None:
        records = self._records
        if records.base is None or len(records.mutations) - records.base_mutations > _REBASE_AFTER:
            records.rebase()
        span = self._project(head_id)
        if span is None and len(records.mutations) > records.base_mutations:
            # 推算核对不上（被替换、被删，或是起算以后才插进来的实体）：整张重扫，以重扫结果为准。
            records.rebase()
            span = self._project(head_id)
        return span

    def _project(self, head_id: int) -> tuple[int, int] | None:
        records = self._records
        base = records.base or {}
        position = base.get(head_id)
        if position is None:
            return None
        for start, stop, length in records.mutations[records.base_mutations:]:
            if position >= stop:
                position += length - (stop - start)
            elif position >= start:
                return None
        if position >= len(records):
            return None
        head = records[position]
        if id(head) != head_id or head.code != 0:
            return None
        end = position + 1
        size = len(records)
        while end < size and records[end].code != 0:
            end += 1
        return position, end

    def get(self, head_id: int, default: Any = None) -> Any:
        span = self._locate(head_id)
        return default if span is None else span

    def __contains__(self, head_id: object) -> bool:
        return isinstance(head_id, int) and self._locate(head_id) is not None

    def __getitem__(self, head_id: int) -> tuple[int, int]:
        span = self._locate(head_id)
        if span is None:
            raise KeyError(head_id)
        return span


def entity_spans(records: Sequence[Any]) -> EntitySpans | dict[int, tuple[int, int]]:
    """记录表是 :class:`TrackedRecords` 时按改动推算，否则照旧整张扫一遍建表。"""
    if isinstance(records, TrackedRecords):
        return EntitySpans(records)
    return {id(records[start]): (start, end) for start, end in entity_ranges(records)}
