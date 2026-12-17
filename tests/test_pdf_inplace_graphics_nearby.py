"""原位替换：擦线条字时连带擦掉了旁边的图形，只让那一处保留原文，不让整页退回（ICAO 封面）。

封面徽标上一圈弯着的字被识别成「ICAO OACI-NAO」，擦它时把徽标的两小块图形也擦了，
自检「删掉了文字以外的线条」没过，整页（连同上面的标题）都保留了英文。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pytest

fitz = pytest.importorskip("fitz")


def _row(row_id, box, origin="ocr", text="ICAO OACI-NAO"):
    return {"id": row_id, "origin": origin, "source_text": text, "display_box": box, "display_rotation": 0,
            "decision": "write"}


class RowsThatRemovedGraphicsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.page_pdf = Path(tmp.name) / "page.pdf"
        doc = fitz.open()
        doc.new_page(width=630, height=810)
        doc.save(str(self.page_pdf))
        doc.close()
        # 200 dpi 显示像素：徽标上那行字在 (150,227)–(277,287)，即约 54–100pt × 82–103pt
        self.rows = [_row("R1", [150, 227, 277, 287]),
                     _row("R2", [322, 600, 629, 704], origin="native", text="Doc 9303"),
                     _row("R3", [322, 1950, 1155, 1983], text="far away outline text")]
        self.rep = {"written": [{"id": "R1"}, {"id": "R2"}, {"id": "R3"}]}

    def _check(self, examples, **other):
        check = {"status": "review", "page": {"same": True}, "images": {"identical": True}, "numbers": {"failures": []},
                 "unexpected_written_collisions": [],
                 "vector_paths": {"removed_outside_written_rects": len(examples), "examples": examples}}
        check.update(other)
        return check

    def _find(self, check):
        from core.formats.pdf.pdf_vector.runner import _rows_that_removed_graphics

        return _rows_that_removed_graphics(self.page_pdf, self.rows, self.rep, check, 200.0)

    def test_the_outline_row_next_to_the_damage_is_found(self):
        damaged = [{"rect": [83.0, 109.9, 83.5, 110.3], "count": 1, "type": "f"}]
        self.assertEqual(self._find(self._check(damaged)), {"R1"})

    def test_damage_far_from_every_row_keeps_the_whole_page_back(self):
        damaged = [{"rect": [500.0, 400.0, 501.0, 401.0], "count": 1, "type": "f"}]
        self.assertEqual(self._find(self._check(damaged)), set())

    def test_text_layer_rows_never_touch_graphics(self):
        damaged = [{"rect": [120.0, 230.0, 121.0, 231.0], "count": 1, "type": "f"}]  # next to 「Doc 9303」
        self.assertEqual(self._find(self._check(damaged)), set())

    def test_other_failures_still_keep_the_page_back(self):
        damaged = [{"rect": [83.0, 109.9, 83.5, 110.3], "count": 1, "type": "f"}]
        self.assertEqual(self._find(self._check(damaged, numbers={"failures": ["R2"]})), set())
        self.assertEqual(self._find(self._check(damaged, images={"identical": False})), set())

    def test_a_passing_page_needs_nothing(self):
        self.assertEqual(self._find({"status": "pass"}), set())


class LiteralValuesPromptTests(unittest.TestCase):
    def test_in_place_uses_the_same_literal_rules_as_paragraph_reflow(self):
        # ICAO 第 87 页退到原位替换：示例人名被加了中文「玛丽安娜·路易丝(MARIANNE LOUISE)」
        from core.formats.pdf.babeldoc_component import LITERAL_RULES
        from core.formats.pdf.pdf_vector.classify import classify_and_translate

        prompts: list[str] = []

        def translate(texts, prompt, **_kwargs):
            prompts.append(prompt)
            return {text: "签发地点" for text in texts}

        rows = [{"id": "R1", "origin": "native", "source_text": "Place of issuance", "display_box": [0, 0, 100, 20],
                 "display_rotation": 0}]
        classify_and_translate(rows, translate=translate, source_lang="en", target_lang="zh")
        self.assertTrue(prompts and LITERAL_RULES in prompts[0])
        for phrase in ("sample person's name or place name", "no translation added beside it", "yyyymmdd"):
            self.assertIn(phrase, LITERAL_RULES)


class GlossedSourceTests(unittest.TestCase):
    """模型把整条原文留着、旁边加个译名：按原文保留（ICAO 第 87 页 Mac 复查：示例人名还有 2 格加了中文）。"""

    def test_a_name_with_a_gloss_keeps_the_source(self):
        from core.formats.pdf.pdf_vector.classify import translation_problem

        for translation in ("玛丽安娜·路易丝(MARIANNE LOUISE)", "玛丽安娜·路易丝 （MARIANNE LOUISE）",
                            "MARIANNE LOUISE（玛丽安娜·路易丝）"):
            self.assertEqual(translation_problem("MARIANNE LOUISE", translation, "zh"), "retained_by_model",
                             translation)

    def test_ordinary_translations_are_untouched(self):
        from core.formats.pdf.pdf_vector.classify import translation_problem

        self.assertEqual(translation_problem("Name of holder (full name)", "持有人姓名（全名）", "zh"), "")
        self.assertEqual(translation_problem("Logical Data Structure (LDS)", "逻辑数据结构（LDS）", "zh"), "")
        self.assertEqual(translation_problem("Place of issuance", "签发地点", "zh"), "")

    def test_the_row_is_written_as_its_source(self):
        from core.formats.pdf.pdf_vector.classify import classify_and_translate

        rows = [{"id": "R1", "origin": "native", "source_text": "MARIANNE LOUISE", "display_box": [0, 0, 100, 20],
                 "display_rotation": 0}]
        classify_and_translate(rows, translate=lambda texts, _p, **_k: {t: f"玛丽安娜·路易丝({t})" for t in texts},
                               source_lang="en", target_lang="zh")
        self.assertEqual(rows[0]["decision"], "keep_source")
        self.assertEqual(rows[0]["translation"], "MARIANNE LOUISE")


if __name__ == "__main__":
    unittest.main()
