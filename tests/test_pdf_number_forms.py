"""同一个数的不同写法不算错，改了的数照样抓（图像页复核；样本全是自编的）。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from core.formats.pdf.pdf_image_number_guard import (
    check_translation_row,
    compare_numbers,
    extract_unit_number_tokens,
)
from core.formats.pdf.pdf_image_ocr_patch import (
    OcrItem,
    ReviewSpot,
    _build_items_from_ocr_rows,
    _classify_spot_severity,
    check_layout_completeness,
    find_unverified_printed_numbers,
)
from core.formats.pdf.pdf_number_forms import (
    comma_decimals_to_points,
    comma_page_readers,
    drawn_rows_with_points,
    rows_as_printed,
    space_groups,
    uses_decimal_comma,
)
from core.formats.pdf.pdf_page_text_list import _build_check_context

NO_DIFF: tuple[list[str], list[str]] = ([], [])


def _page(source: str, target: str) -> tuple[list[str], list[str]]:
    return compare_numbers(source, target, page_level=True)


class SameValueTests(unittest.TestCase):
    def test_same_value_written_another_way(self) -> None:
        for source, target in (
            ("Longueur 31,64 m", "长度 31.64 米"),
            ("Volume 1 234,5", "体积 1234.5"),
            ("Coût 58 000 000 DH", "造价 5800万迪拉姆"),
            ("Coût 250 000 000 DH", "造价 2.5亿迪拉姆"),
            ("Quantité\n2 326\n361,29", "数量\n2,326\n361.29"),
            ("Coût total, 58 000 000 DH et 31,64 m", "总造价，5800万迪拉姆，31.64米"),
            ("Longueur 31,64, largeur 5 m", "长度，31,64 米，宽 5 米"),
            ("Longueur 1 231,64, largeur 5 m", "长度1231.64米，宽5米"),
            ("Points {1, 2}", "点 {1,2}"),
            ("租金12万元，共3亿元", "租金 12萬元，共 3億元"),
            ("12万人", "12만 명"),
            ("Coût 120 000 000 DH", "造价 1亿2000万迪拉姆"),
            ("50 000 utilisateurs", "5万用户"),
            ("12 roulettes", "12 万向轮"),
            ("cas 1, 2 et 12", "情况 1,2 和 12"),
        ):
            with self.subTest(source=source):
                self.assertEqual(_page(source, target), NO_DIFF)

    def test_changed_value_is_still_reported(self) -> None:
        for source, target, lost, extra in (
            ("Longueur 31,64 m", "长度 31.84 米", "31.64", "31.84"),
            ("Coût 58 000 000 DH", "造价 5300万迪拉姆", "58 000 000", "53000000"),
            ("Quantité 2 326 u", "数量 2 826 个", "2 326", "2 826"),
            ("Débit 36.415", "流量 36415", "36.415", "36415"),
        ):
            with self.subTest(source=source):
                missing, invented = _page(source, target)
                self.assertIn(lost, missing)
                self.assertIn(extra, invented)

    def test_a_decimal_that_lost_its_zero_is_not_ten_times_more(self) -> None:
        self.assertIn("50 000", _page("Coût 50 000 DH", "造价 .5万迪拉姆")[0])
        self.assertIn("500 000 000", _page("Coût 500 000 000 DH", "造价 1 .5亿迪拉姆")[0])

    def test_dot_leaders_do_not_stop_a_magnitude(self) -> None:
        self.assertEqual(_page("Total....50 000 DH", "合计....5万迪拉姆"), NO_DIFF)
        self.assertEqual(_page("Dh.50 000", "Dh.5万"), NO_DIFF)

    def test_list_written_without_spaces_is_not_an_unknown_number(self) -> None:
        def marks(source: str, target: str) -> list[str]:
            rows = [{"source_text": target, "display_box": [100, 300, 500, 330]}]
            return [spot.printed_value for spot in find_unverified_printed_numbers(
                source_texts=[source], redrawn_items=_build_items_from_ocr_rows(rows, (1200, 1600)), img_size=(1200, 1600))]

        for source, target in (("cas 1, 2 et 12", "情况 1,2 和 12"), ("cas 1, 2, 3", "情况 1,2, 3"),
                               ("cases 1, 2, both apply", "情况1，2，均适用")):
            with self.subTest(source=source):
                self.assertEqual(marks(source, target), [])
        self.assertEqual(marks("cas 1, 2, 3", "情况 1.2, 3"), ["1.2"])
        for source, target in (("Articles 1, 2. Cote 1,5 puis cote 1,5", "第1、2条。标高 1.5，然后标高 1,2"),
                               ("cas 1, 2 et cote 3,2", "情况1、2，标高 1,2"), ("cas 1, 2 et 5 m", "情况1、2，长 1,2 米"),
                               ("total 1,\n2 326 u", "合计 1,2 与 2326 个")):
            with self.subTest(source=source):
                self.assertIn("1.2", marks(source, target))
        self.assertEqual(marks("cas 1, 2, 3", "情况 1,7, 3"), ["1.7"])

    def test_space_group_inside_a_longer_number_is_not_found(self) -> None:
        self.assertIn("2 326", _page("Total 2 326 u", "合计 2 326,5 个")[0])

    def test_lost_number_beside_a_longer_one(self) -> None:
        for source in ("Réseau 47 000 ml\nTotal 47 000 000 DH", "Total 47 000 000 DH\nRéseau 47 000 ml", "a 12 326 b\nc 326 000 d"):
            token = "326 000" if "326" in source else "47 000"
            with self.subTest(source=source):
                self.assertIn(token, _page(source, "合计 47 000 000 与 12 326")[0])

    def test_lost_number_whose_parts_stand_elsewhere(self) -> None:
        self.assertIn("47 000", _page("Réseau 47 000 DH\nPose 5 000 DH\nRegards 47", "敷设 5 000\n检查井 47")[0])
        self.assertIn("47 000", _page("Réseau 12 47 000 DH\nPose 5 000 DH\nRegards 47", "管网 12\n敷设 5 000\n检查井 47")[0])
        for source in ("Regards 47\nRéseau 47 000 DH", "Réseau 47 000 DH\nRegards 47"):
            self.assertEqual(_page(source, "管网 47 000"), (["47"], []))
        self.assertEqual(_page("Lot 12 47 000", "标段 12 47,000"), NO_DIFF)
        self.assertEqual(_page("300 000 000\n5 000 000", "3亿\n500万"), NO_DIFF)
        self.assertEqual(_page("DN 200 300\nPose 5 000 DH", "300、200\n敷设 5 000"), NO_DIFF)

    def test_wrong_decimal_is_not_taken_for_a_list(self) -> None:
        source = "Articles 12, 15. Cote 12,45 puis cote 12,45"
        self.assertEqual(_page(source, "第12、15条。标高 12.45，然后标高 12.15")[1], ["12.15"])

    def test_unit_number_keeps_its_decimal_comma(self) -> None:
        self.assertEqual([t[0] for t in extract_unit_number_tokens("Profondeur 2,40 m")],
                         [t[0] for t in extract_unit_number_tokens("深 2.40 m")])

    def test_list_filter_is_unchanged(self) -> None:
        """能不能进清单会改变译文，这次不放宽。"""
        issue = check_translation_row("Le coût est de 58 000 000 DH.", "造价为5800万迪拉姆。")
        self.assertIsNotNone(issue)


class CommaPageTests(unittest.TestCase):
    def test_page_with_decimal_commas(self) -> None:
        self.assertTrue(uses_decimal_comma(["31,64", "0,5", "12.5"]))
        self.assertFalse(uses_decimal_comma(["31.64", "12,500", "{1,2}"]))
        for texts in (["see [1,2] and [3,4]", "Capacity 12,500 units"], ["cases 1,2 and 3,4", "12,500"],
                      ["0,5", "0,7", "12,500.00"], ["31,64"]):
            self.assertFalse(uses_decimal_comma(texts), texts)
        self.assertEqual(comma_decimals_to_points("129,071 et 1 129,071"), "129.071 et 1129.071")

    def test_context_and_drawing_agree_on_three_decimals(self) -> None:
        rows = [
            {"source_text": text, "origin": "model_read", "decision": "keep_source", "display_box": [0, y, 90, y + 9]}
            for y, text in ((0, "129,071"), (20, "31,64"), (40, "0,55"))
        ]
        ctx = _build_check_context(rows)
        self.assertTrue(ctx.decimal_comma)
        self.assertEqual(ctx.source_texts[0], "129.071")
        self.assertEqual(ctx.source_boxes[0]["source_text"], "129.071")
        self.assertEqual(rows[0]["source_text"], "129,071")
        printed: dict[str, str] = {}
        raw = [{"source_text": "129,071", "words": [{"text": "129,071"}]}, {"source_text": "12,500"}]
        drawn = drawn_rows_with_points(raw, ctx, printed)
        self.assertEqual([r["source_text"] for r in drawn], ["129.071", "12,500"])
        self.assertEqual(drawn[0]["words"][0]["text"], "129.071")
        self.assertEqual(rows_as_printed(drawn, printed), raw)
        sentence = [{"source_text": "长 129,071，宽 5"}, {"source_text": "长 129,071."}]
        self.assertEqual([r["source_text"] for r in rows_as_printed(drawn_rows_with_points(sentence, ctx, printed), printed)],
                         [r["source_text"] for r in sentence])

    def test_other_pages_keep_their_reader(self) -> None:
        def reader(_gray: object) -> list[dict]:
            return []

        for ctx in (None, SimpleNamespace(decimal_comma=False)):
            self.assertEqual(comma_page_readers(reader, ctx, {}), (reader, reader))


class PageMarkTests(unittest.TestCase):
    def _issues(self, output: str) -> list[str]:
        return _build_check_context([{
            "source_text": "Le volume est de 10 713 m3 pour 58 000 000 DH.", "origin": "model_read",
            "decision": "review", "decision_reason": "numeric_mismatch", "model_output": output,
        }]).pre_read_issues

    def test_refused_row_counts_only_when_a_value_differs(self) -> None:
        self.assertEqual(self._issues("体积为10,713立方米，造价5800万迪拉姆。"), [])
        self.assertEqual(self._issues("体积为10,718立方米，造价5800万迪拉姆。"), ["有 1 处译文数字与原文不一致"])
        self.assertEqual(self._issues(""), ["有 1 处译文数字与原文不一致"])

    def _severity(self, *source_texts: str) -> str:
        spot = ReviewSpot("38 000", "（缺失）", "", None, "missing_number")
        items: list[OcrItem] = []
        return _classify_spot_severity(spot, source_num_keys={"38", "0"}, recheck_num_keys={"38000000"}, recheck_items=items,
            source_group_keys={g.replace(" ", "") for text in source_texts for g in space_groups(text)})

    def test_changed_number_beside_a_longer_one_stays_an_error(self) -> None:
        """38 000 画成 32,000，页上另有 38 000 000：不能当成「读短了」降成轻提示。"""
        self.assertEqual(self._severity("Réseau 38 000 ml", "Total 38 000 000 DH"), "error")
        self.assertEqual(self._severity("Réseau 38 000 ml"), "cosmetic")


class LetterheadRowTests(unittest.TestCase):
    def _marks(self, drawn: list[tuple[str, list[float]]], more: list[tuple[str, list[float]]] | None = None) -> list[str]:
        def items(rows: list[tuple[str, list[float]]]) -> list[OcrItem]:
            return _build_items_from_ocr_rows(
                [{"source_text": text, "display_box": box, "ocr_score": 0.99} for text, box in rows], (1000, 1400))

        source = [
            ("Schéma directeur communal", [90, 55, 380, 70]), ("Rapport final", [800, 55, 880, 70]),
            ("Tableau : tronçons", [90, 115, 400, 135]), ("Tronçon", [94, 170, 150, 186]),
            *(more or []),
        ]
        issues = check_layout_completeness(items(source), items(drawn), source_size=(1000, 1400), redrawn_size=(1000, 1400))
        return [issue.summary for issue in issues if "抬头少了一行" in issue.summary]

    def test_two_character_translation_is_still_a_line(self) -> None:
        drawn = [
            ("市镇总体规划", [90, 55, 220, 70]), ("最终报告", [800, 55, 860, 70]),
            ("管段特性表", [90, 115, 220, 135]), ("管段", [94, 170, 124, 186]),
        ]
        self.assertEqual(self._marks(drawn), [])
        self.assertEqual(len(self._marks(drawn[1:])), 1)

    def test_phone_line_does_not_stand_in_for_the_lost_company_line(self) -> None:
        phone = [("Tél : 12 34", [90, 85, 300, 100])]
        drawn = [("最终报告", [800, 55, 860, 70]), ("电话：12 34", [90, 85, 260, 100]),
                 ("管段特性表", [90, 115, 220, 135]), ("管段", [94, 170, 124, 186])]
        self.assertEqual(len(self._marks(drawn, phone)), 1)


if __name__ == "__main__":
    unittest.main()
