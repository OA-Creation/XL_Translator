"""「复核译文」导出的表格：导回来时分清哪些格子是用户在表里改的。

导出时在一张隐藏的表里记下每一行「改成」填了什么、当时的译文是什么。导回时：
- 和导出时填的一样，也没导入过别的值：没改过，不算修改；导入过别的值又改回来的，算修改；
- 同一格以前导入过，之后用户又在软件里改了这一句：以后来改的为准，不再盖回去；
- 导入以后又撤销了的（译文回到导出时的样子），再导入照样算。

没有这张隐藏表的（以前版本导出的，或内容被复制到了新表里）分不清，和现在的译文不同就算修改。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from typing import Any

SHEET = "导出记录"


def write_record(workbook: Any, rows: Iterable[tuple[str, str, str, str]]) -> None:
    """``rows``：``(文件键, 原文键, 改成里填的, 当时的译文)``。"""
    sheet = workbook.create_sheet(SHEET)
    sheet.sheet_state = "hidden"
    sheet.append([uuid.uuid4().hex])
    for row in rows:
        sheet.append([None if value is None else str(value) for value in row])


class Changes:
    """读一张导回来的表。"""

    def __init__(self, workbook: Any, imported: Mapping[str, Mapping[str, str]]) -> None:
        self.export_id = ""
        #: 这次见到的、用户在表里改过的格子（导入完存起来）。
        self.cells: dict[str, str] = {}
        self._exported: dict[tuple[str, str], tuple[str, str]] = {}
        if SHEET in workbook.sheetnames:
            rows = workbook[SHEET].iter_rows(values_only=True)
            self.export_id = str((next(rows, None) or ("",))[0] or "")
            for values in rows:
                file_key, row_key, filled, current = (*(str(value or "") for value in values), "", "", "", "")[:4]
                self._exported[(file_key, row_key)] = (filled.strip(), current.strip())
        self._seen = imported.get(self.export_id) or {}

    def is_change(self, sheet: str, file_key: str, row_key: str, edited: str, current: str) -> bool:
        """``edited`` 是格子里的，``current`` 是软件里现在的译文；都去掉了首尾空白。"""
        exported = self._exported.get((file_key, row_key)) if self.export_id else None
        if exported is None:
            return edited != current
        filled, before = exported
        cell = "\0".join((sheet, file_key, row_key))
        seen = self._seen.get(cell)
        if seen is None and edited == filled:
            return False
        self.cells[cell] = edited
        if edited == current:
            return False
        return not (seen == edited and current != before)
