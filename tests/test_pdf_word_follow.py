"""译完转回 PDF 后，摆在页面固定位置的图跟着旁边的字挪；格子里被切成两段的一行接回一段（反馈 #28 讲义第 28、33、66 页）。"""
from __future__ import annotations

import unittest

from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from docx.text.paragraph import Paragraph

from core.formats.pdf.pdf_word_box_lines import join_cell_pieces
from core.formats.pdf.pdf_word_follow import picture_shift


class PictureShiftTests(unittest.TestCase):
    # 图 28：图在原文页上 (209, 359)–(275, 419)；图上的标签 x、y、z
    _BOX = (209.0, 359.0, 275.0, 419.0)
    _SOURCE = [("x", 235.0, 377.6), ("y", 218.0, 404.0), ("z", 262.0, 405.8),
               ("Thediagramsshowrelations", 300.0, 290.0)]

    def test_labels_moved_up_so_the_picture_follows(self):
        # 中文比英文短，上面少占一行，标签都往上挪了 13.6 磅
        rendered = [("x", 235.5, 364.0), ("y", 218.2, 390.4), ("z", 262.0, 392.2), ("图28展示了", 300.0, 280.0)]
        self.assertAlmostEqual(picture_shift(self._BOX, self._SOURCE, rendered), -13.6, places=1)

    def test_nothing_found_or_labels_disagree_leaves_it_alone(self):
        self.assertIsNone(picture_shift(self._BOX, self._SOURCE, [("图28展示了", 300.0, 280.0)]))
        # 各个标签挪得不一样多（相差超过一行）：认不准，不动
        rendered = [("x", 235.0, 377.6), ("y", 218.0, 434.0), ("z", 262.0, 435.8)]
        self.assertIsNone(picture_shift(self._BOX, self._SOURCE, rendered))

    def test_same_label_elsewhere_on_the_page_is_not_taken(self):
        # 旁边另一张图的 x 横向差得远，不算
        rendered = [("x", 347.0, 377.6), ("x", 235.0, 380.6)]
        self.assertAlmostEqual(picture_shift(self._BOX, [("x", 235.0, 377.6)], rendered), 3.0, places=1)


class CellPiecesTests(unittest.TestCase):
    def _cell(self, *texts: str):
        paragraphs = "".join(f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>' for text in texts)
        return parse_xml(f'<w:tc {nsdecls("w")}>{paragraphs}</w:tc>')

    def test_a_line_cut_in_two_in_one_cell_joins_back(self):
        # 讲义第 28 页证明表：「⇒Elim 1, 2」的「2」被单放一段，排到这一格最后
        cell = self._cell("Premise", "⇒Elim 1, ", "∧Elim 3", "2")
        lines = {"Premise", "⇒Elim1,2", "∧Elim3"}
        self.assertEqual(join_cell_pieces(cell, lines), 1)
        self.assertEqual([Paragraph(p, None).text for p in cell.findall(f"{{{cell.nsmap['w']}}}p")],
                         ["Premise", "⇒Elim 1, 2", "∧Elim 3"])

    def test_whole_lines_are_left_alone(self):
        cell = self._cell("T", "F")
        self.assertEqual(join_cell_pieces(cell, {"T", "F", "TF"}), 0)


if __name__ == "__main__":
    unittest.main()
