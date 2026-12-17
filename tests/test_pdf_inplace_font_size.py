"""原位替换中文译文的字号（反馈 #36，2026-12-01）。

RFQ 表格用「其他」翻出来一行大一行小：译成中文的行写成原文字号的 0.82 倍，旁边原样保留的
数字行（「25 kV / 0.69 kV」）还是原字号；表格上方 12 磅的标题「1. Rated data」又被拉成和
下面 9.5 磅正文一样大。文字层里读到的字号是准的，中文就按原文字号写；只有全大写的图纸标注
才写小一点，让汉字和原文大写字母一样高。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import pytest

fitz = pytest.importorskip("fitz")

ROWS = [("Rated power", "3,150 kVA"), ("Rated voltages (no-load)", "25 kV / 0.69 kV"),
        ("Vector group", "Dyn11, LV neutral brought out"), ("Rated LV current", "2,636 A")]
ZH = {"1. Rated data": "1. 额定数据", "Rated power": "额定功率", "3,150 kVA": "3,150 千伏安",
      "Rated voltages (no-load)": "额定电压（空载）", "Vector group": "接线组别",
      "Dyn11, LV neutral brought out": "Dyn11，LV 中性点引出", "Rated LV current": "额定低压电流",
      "SECTION A-A": "A-A 剖面"}


class BaseSizeRuleTests(unittest.TestCase):
    """不用中文字体也能跑的部分（CI 上没有中文字体）。"""

    def test_mixed_case_source_keeps_its_size_and_all_caps_is_set_to_cap_height(self):
        from core.formats.pdf.pdf_vector.writeback import row_base_size

        self.assertEqual(row_base_size({"_em": 9.0, "source_text": "Rated power", "translation": "额定功率"}), 9.0)
        self.assertAlmostEqual(row_base_size({"_em": 9.0, "source_text": "SECTION A-A", "translation": "A-A 剖面"}),
                               0.86 * 9.0)
        self.assertEqual(row_base_size({"_em": 9.0, "source_text": "Rated power", "translation": "Puissance"}), 9.0)

    def test_an_exact_text_layer_size_is_not_snapped_to_its_neighbours(self):
        from core.formats.pdf.pdf_vector.writeback import smooth_em

        def row(size, y):
            return {"font_size_pt": size, "display_box": [100, y, 400, y + 3 * size], "origin": "native"}

        rows = [row(12, 120), row(9.5, 170), row(9.5, 194)]
        smooth_em(rows, 216)
        self.assertEqual([r["_em"] for r in rows], [12, 9.5, 9.5])


@unittest.skipUnless(__import__("core.formats.pdf.pdf_vector", fromlist=["find_cjk_font"]).find_cjk_font(),
                     "no CJK font on this machine: in place cannot write Chinese")
class ChineseSizeTests(unittest.TestCase):
    def _written(self) -> dict[str, float]:
        from core.formats.pdf.pdf_vector import translate_page_inplace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = fitz.open()
            page = doc.new_page(width=595, height=842)
            page.insert_text((40, 60), "1. Rated data", fontsize=12, fontname="hebo")
            page.insert_text((40, 85), "Three-phase transformers for industrial heating plants.", fontsize=9.5,
                             fontname="helv")
            page.insert_text((40, 97), "Changes from rev. 0 are listed in section 4 of this request.", fontsize=9.5,
                             fontname="helv")
            y = 115
            for left, right in ROWS:
                for x0, x1, text in ((40, 220, left), (220, 470, right)):
                    page.draw_rect(fitz.Rect(x0, y, x1, y + 17), color=(0.7, 0.7, 0.7), width=0.5)
                    page.insert_text((x0 + 4, y + 12), text, fontsize=9, fontname="helv")
                y += 17
            page.insert_text((40, 400), "SECTION A-A", fontsize=9, fontname="helv")
            doc.save(root / "source.pdf")

            def translate(texts, prompt, **_extra):
                return {t: ZH.get(t, "中文译文" if t[0].isalpha() else t) for t in texts}

            translate_page_inplace(root / "source.pdf", 0, root / "work", translate=translate,
                                   source_lang="en", target_lang="zh")
            data = json.loads((root / "work" / "writeback.json").read_text(encoding="utf-8"))
            return {r["source_text"]: r["target_fontsize"] for r in data["written"]}

    def test_table_cells_keep_the_source_size(self):
        sizes = self._written()
        for text in ("Rated power", "3,150 kVA", "Vector group", "Dyn11, LV neutral brought out", "Rated LV current"):
            self.assertAlmostEqual(sizes[text], 9.0, delta=0.3, msg=text)

    def test_a_heading_keeps_its_own_size_above_body_text(self):
        sizes = self._written()
        self.assertAlmostEqual(sizes["1. Rated data"], 12.0, delta=0.3)

    def test_an_all_caps_drawing_label_is_still_set_to_cap_height(self):
        sizes = self._written()
        self.assertAlmostEqual(sizes["SECTION A-A"], 0.86 * 9.0, delta=0.3)


if __name__ == "__main__":
    unittest.main()
