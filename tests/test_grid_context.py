"""图纸短格子认行和列（core.grid_context）：PDF 原位替换、CAD 给「合」「分」附上同一行、同一列（表头）的文字。

2026-12-03 尺子 PDF 样本：断路器一列的「合」「分」左右上下「紧挨着」的范围里一个字都没有，几次翻译在
closed / ensemble / minute 之间乱跳。这里按尺子样本那样的间距（一格宽十几个字高、一行高三四个字高）摆字。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.grid_context import GridIndex, TextBox, describe, grid_context_block, grid_lines


def _cell(key, text, col, row, *, col_width=150.0, row_pitch=34.0, height=10.0, char=10.0) -> TextBox:
    left = 72.0 + col * col_width
    top = 72.0 + row * row_pitch
    return TextBox(key=key, text=text, left=left, top=top, right=left + char * len(text), bottom=top + height)


def _switchgear() -> list[TextBox]:
    """左边一张设备表（序号 / 数量），右边一张两列小表：开关柜状态 | 断路器。"""
    cells = {
        (0, 0): "设备名称", (1, 0): "数量", (3, 0): "开关柜状态", (4, 0): "断路器",
        (0, 1): "离心泵", (1, 1): "2", (3, 1): "1#进线", (4, 1): "合",
        (0, 2): "潜水泵", (1, 2): "3", (3, 2): "2#进线", (4, 2): "分",
    }
    return [_cell((c, r), text, c, r) for (c, r), text in cells.items()]


class GridIndexTests(unittest.TestCase):
    def test_lone_character_gets_its_row_name_and_column_header(self) -> None:
        boxes = _switchgear()
        index = GridIndex(boxes)
        he = next(b for b in boxes if b.text == "合")
        fen = next(b for b in boxes if b.text == "分")
        self.assertEqual(describe(index.place(he)), "同一行左边「1#进线」；同一列往上最上面「断路器」")
        self.assertEqual(
            describe(index.place(fen)),
            "同一行左边「2#进线」；同一列往上最上面「断路器」、紧挨着的上一格「合」",
        )

    def test_numbers_are_skipped_but_the_column_still_reaches_its_header(self) -> None:
        boxes = _switchgear()
        index = GridIndex(boxes)
        two = next(b for b in boxes if b.text == "1#进线")
        # 左边最近的是数量「2」，跳过去找到「离心泵」
        self.assertEqual(index.place(two).left.text, "离心泵")
        boxes = [_cell(("n", r), str(r * 10), 0, r) for r in range(1, 5)] + [_cell("h", "数量", 0, 0), _cell("x", "台", 0, 5)]
        place = GridIndex(boxes).place(boxes[-1])
        self.assertIsNone(place.above if place.above is not place.head else None)
        self.assertEqual(place.head.text, "数量")

    def test_column_stops_where_the_table_ends(self) -> None:
        header = _cell("h", "断路器", 0, 0)
        far_label = _cell("f", "合", 0, 12)  # 中间空了十一行（三百多点），不是同一张表
        place = GridIndex([header, far_label]).place(far_label)
        self.assertIsNone(place.head)
        self.assertEqual(describe(place), "")

    def test_other_rotation_or_block_is_another_group(self) -> None:
        a = _cell("a", "断路器", 0, 0)
        b = TextBox(key="b", text="合", left=a.left, top=a.top + 34, right=a.left + 10, bottom=a.top + 44, group=90)
        self.assertIsNone(GridIndex([a, b]).place(b).head)

    def test_lines_give_shortest_first_and_once_per_text(self) -> None:
        boxes = _switchgear()
        lines = grid_lines(boxes, [b for b in boxes if b.text in {"合", "分", "1#进线"}])
        self.assertTrue(lines[0].startswith("「合」") or lines[0].startswith("「分」"))
        self.assertEqual(len(lines), 3)
        self.assertTrue(grid_context_block(lines).startswith("图纸里的表格"))
        self.assertEqual(grid_context_block([]), "")


def _pdf_rows() -> list[dict]:
    rows = []
    for b in _switchgear():
        rows.append({
            "origin": "native", "source_text": b.text, "display_rotation": 0,
            "display_box": [b.left, b.top, b.right, b.bottom],
        })
    return rows


class PdfNeighbourTests(unittest.TestCase):
    def test_lone_character_in_a_drawing_table_gets_row_and_header(self) -> None:
        from core.formats.pdf.pdf_vector.neighbours import neighbour_block

        rows = _pdf_rows()
        labels = [r for r in rows if r["source_text"] in {"合", "分"}]
        block = neighbour_block(rows, labels)
        self.assertIn("「合」；同一行左边「1#进线」；同一列往上最上面「断路器」", block)
        self.assertIn("「分」；同一行左边「2#进线」；同一列往上最上面「断路器」、紧挨着的上一格「合」", block)
        self.assertIn("按它所在列的表头", block)

    def test_text_already_shown_as_a_close_neighbour_is_not_repeated(self) -> None:
        from core.formats.pdf.pdf_vector.neighbours import neighbour_lines

        # 「Xtra」紧挨在「the Firebeam」下面：照旧连起来，同一列往上不再重复写一遍
        rows = [
            {"source_text": "the Firebeam", "display_rotation": 0, "display_box": [100, 100, 190, 110]},
            {"source_text": "Xtra", "display_rotation": 0, "display_box": [100, 113, 130, 123]},
        ]
        lines = neighbour_lines(rows, [rows[1]])
        self.assertEqual(lines, ["the Firebeam / 「Xtra」"])


class CadGridTests(unittest.TestCase):
    def test_drawing_table_short_texts_get_row_and_header(self) -> None:
        from core.formats.cad import cad_translation as ct
        from tests.quality_bench import formats
        from tests.quality_bench.samples import zh_d

        doc = zh_d.doc_d1()
        doc.fmt = "dxf"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.dxf"
            formats._render_dxf(doc, path)
            records = ct._parse_dxf(ct._read_dxf_text(path, ct._detect_dxf_encoding(path)))
        texts = ["合", "分", "明装", "离心泵"]
        block = ct.CadTranslationPipeline._short_text_grid(records, texts)
        self.assertIn("「合」：同一行左边「1#进线」；同一列往上最上面「断路器」", block)
        self.assertIn("「明装」：同一行左边「应急照明灯」", block)
        self.assertNotIn("「离心泵」", block)  # 不是短词，不带
        # 写图纸说明的那次请求也看得到表头（说明里对短词的解释在翻译提示词里优先）
        rows = ct._profile_rows(records)
        self.assertIn("「合」：同一行左边「1#进线」；同一列往上最上面「断路器」", rows)

    def test_service_puts_the_block_after_the_profile(self) -> None:
        from core.text_translation_service import TextTranslationService

        service = TextTranslationService.__new__(TextTranslationService)
        service._system_prompt = "基础提示词"
        text = service._prompt(None, None, "图纸说明", "图纸里的表格：……")
        self.assertLess(text.index("图纸说明"), text.index("图纸里的表格"))
        self.assertEqual(service._prompt(None, None, ""), "基础提示词")


if __name__ == "__main__":
    unittest.main()
