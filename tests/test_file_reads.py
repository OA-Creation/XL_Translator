"""一次任务里 Excel 的表结构只读一遍：写文档说明时读过的，排翻译先后时接着用，结果和重新读一样。"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import openpyxl

import core.sheet_regions as sheet_regions
from core.context_pack import ContextPack
from core.file_reads import KeptReads
from core.unit_order import build_excel_order


def _book(path: Path, rows: int = 30) -> list[str]:
    book = openpyxl.Workbook()
    book.active.append(["名称", "规格", "数量"])
    for row in range(rows):
        book.active.append([f"材料{row}号", f"规格{row % 4}型", row])
    book.create_sheet("说明")["B2"] = "另一张表的说明"
    book.save(path)
    return ["名称", "规格", "数量", "另一张表的说明", *(f"材料{row}号" for row in range(rows)), *(f"规格{at}型" for at in range(4))]


def _order(path: Path, texts, store=None, **kwargs):
    return build_excel_order([(path, texts, ())], batch_items=8, batch_chars=3200, kept=store, **kwargs)


def _reads():
    return patch.object(sheet_regions, "read_workbook_grids", wraps=sheet_regions.read_workbook_grids)


def test_second_pass_reuses_the_structure_and_gives_the_same_order_and_context(tmp_path: Path) -> None:
    path = tmp_path / "a.xlsx"
    texts = _book(path)
    fewer = texts[1:]  # 认完语言，有的文字不用翻了
    store = KeptReads()
    with _reads() as read:
        _order(path, texts, store, keep=True)
        pack = ContextPack()
        again = _order(path, fewer, store, pack=pack)
        assert read.call_count == 1
        fresh_pack = ContextPack()
        fresh = _order(path, fewer, pack=fresh_pack)
        assert read.call_count == 2
        _order(path, fewer, store)  # 用过第二次就放掉了
        assert read.call_count == 3
    assert again.entries() == fresh.entries()
    assert [pack.facts(text) for text in fewer] == [fresh_pack.facts(text) for text in fewer]
    assert [pack.block([text]) for text in fewer] == [fresh_pack.block([text]) for text in fewer]


def test_changed_file_is_read_again(tmp_path: Path) -> None:
    path = tmp_path / "a.xlsx"
    store = KeptReads()
    _order(path, _book(path), store, keep=True)
    texts = _book(path, rows=40)
    os.utime(path, ns=(1, 1))
    assert "材料39号" in [text for text, _ in _order(path, texts, store).entries()][:60]
    with _reads() as read:
        _order(path, texts, store)
    assert read.call_count == 1


def test_big_files_are_not_kept_in_memory(tmp_path: Path) -> None:
    texts = _book(tmp_path / "a.xlsx")
    _book(tmp_path / "b.xlsx")
    store = KeptReads(max_cells=100)  # 每份 94 格，只留得下一份
    for name in ("a.xlsx", "b.xlsx"):
        _order(tmp_path / name, texts, store, keep=True)
    with _reads() as read:
        for name in ("a.xlsx", "b.xlsx"):
            _order(tmp_path / name, texts, store)
    assert read.call_count == 1


def test_a_failed_read_is_tried_again(tmp_path: Path) -> None:
    path = tmp_path / "a.xlsx"
    texts = _book(path)
    store = KeptReads()
    with patch.object(sheet_regions, "read_workbook_grids", side_effect=OSError("忙")):
        _order(path, texts, store, keep=True)
    assert _order(path, texts, store).entries() == _order(path, texts).entries()


def test_nothing_is_kept_after_the_second_pass(tmp_path: Path) -> None:
    texts = _book(tmp_path / "a.xlsx")
    _book(tmp_path / "b.xlsx")
    files = [(tmp_path / name, texts, ()) for name in ("a.xlsx", "b.xlsx")]
    store = KeptReads()
    build_excel_order(files, batch_items=8, batch_chars=3200, kept=store, keep=True)
    assert len(store._kept) == 2
    os.utime(tmp_path / "a.xlsx", ns=(1, 1))  # 一份后来改过，另一份没有要翻的了
    build_excel_order([files[0], (tmp_path / "b.xlsx", (), ())], batch_items=8, batch_chars=3200, kept=store)
    assert store._kept == {}
