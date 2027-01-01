"""Word 表格逐行取格子（同 python-docx 的 ``row.cells``），整张表只走一遍。

``row.cells`` 遇到竖向合并的格子，每一行都要一路往上找到合并的第一格：合并 1000 行就是几十万次
查找，再多一些超出递归上限，整份文件读不出来。这里记着上一行各列是哪一格，往下直接沿用。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

_MERGE_ABOVE = "continue"


def table_row_cells(table: Any) -> Iterator[tuple[Any, ...]]:
    """每行一项：这一行各列的格子，横向合并的重复出现，竖向合并的给合并的第一格。

    标着「接上一格」、上一行同一列却没有格子的，当成独立的一格。"""
    from docx.table import _Cell

    above: dict[int, tuple[Any, ...]] = {}
    for row in table.rows:
        current: dict[int, tuple[Any, ...]] = {}
        found: list[Any] = []
        column = row.grid_cols_before
        for tc in row._tr.tc_lst:
            span = tc.grid_span
            cells = above.get(column) if tc.vMerge == _MERGE_ABOVE else None
            if cells is None:
                cells = (_Cell(tc, table),) * span
            current.setdefault(column, cells)
            found.extend(cells)
            column += span
        yield tuple(found)
        above = current
