"""PDF 原位替换：同一列统一字号（maple 2026-12-05，core.pdf_vector.column_uniform）。

放不下时每格各缩各的，同一列里 100%、70%、60% 混在一起；改成同一列统一用这一列最小的比例。
表头（每列最上面那行）不并组，写到最小档还放不下的行（overflow）不拉低整列。没有可统一的列时输出和以前一样。
"""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pytest

from core.formats.pdf.pdf_vector import column_uniform

fitz = pytest.importorskip("fitz")


def _row(rid, x, y, em=10.0, w=60, h=10, rot=0):
    return {"id": rid, "display_box": [x, y, x + w, y + h], "_em": em, "display_rotation": rot}


def _plan(scale, how="shrunk"):
    return {"scale": scale, "how": how if scale < 1 else "fit"}


class GroupingTests(unittest.TestCase):
    def test_one_column_with_three_scales_takes_the_smallest_and_the_header_keeps_its_own(self):
        rows = [_row("head", 100, 50)] + [_row(f"r{i}", 100, 72 + 22 * i) for i in range(4)]
        plans = {"head": _plan(0.8), "r0": _plan(1.0), "r1": _plan(0.7), "r2": _plan(0.6), "r3": _plan(1.0)}
        caps, columns = column_uniform.caps(rows, plans)
        self.assertEqual([caps[f"r{i}"] for i in range(4)], [0.6] * 4)
        self.assertEqual(caps["head"], 0.8)  # 表头只是不超过自己第一遍的大小
        self.assertEqual(len(columns), 1)
        self.assertEqual(columns[0]["scale"], 0.6)
        self.assertEqual(columns[0]["lowered"], 3)

    def test_centred_cells_of_different_lengths_form_one_column(self):
        rows = [_row("head", 120, 50, w=40)] + [_row(f"r{i}", 130 - 10 * i, 72 + 22 * i, w=20 + 20 * i)
                                                 for i in range(3)]
        groups = column_uniform.groups(rows)
        self.assertEqual([[r["id"] for r in g] for g in groups], [["r0", "r1", "r2"]])

    def test_an_overflow_row_does_not_pull_the_column_down(self):
        rows = [_row("head", 100, 50)] + [_row(f"r{i}", 100, 72 + 22 * i) for i in range(3)]
        plans = {"head": _plan(1.0), "r0": _plan(1.0), "r1": _plan(0.7), "r2": _plan(0.5, "overflow")}
        caps, columns = column_uniform.caps(rows, plans)
        self.assertEqual((caps["r0"], caps["r1"]), (0.7, 0.7))
        self.assertEqual(columns[0]["scale"], 0.7)

    def test_rows_of_other_sizes_columns_or_far_away_are_not_grouped(self):
        rows = [_row("head", 100, 50), _row("a", 100, 72), _row("b", 100, 94),
                _row("big", 100, 116, em=14), _row("far", 100, 400), _row("other", 300, 94)]
        groups = column_uniform.groups(rows)
        self.assertEqual([[r["id"] for r in g] for g in groups], [["a", "b"]])

    def test_nothing_to_unify_means_no_second_pass(self):
        rows = [_row("head", 100, 50)] + [_row(f"r{i}", 100, 72 + 22 * i) for i in range(3)]
        self.assertEqual(column_uniform.caps(rows, {r["id"]: _plan(0.7) for r in rows}), ({}, []))

    def test_capped_ladder_only_keeps_scales_up_to_the_cap(self):
        ladder = ([1.0, 0.9, 0.8, 0.7, 0.6, 0.5], [0.9, 0.8, 0.7, 0.6, 0.5])
        self.assertEqual(column_uniform.capped_ladder(ladder, 0.7), ([0.7, 0.6, 0.5], [0.7, 0.6, 0.5]))
        self.assertEqual(column_uniform.capped_ladder(ladder, 0.1), ([0.5], [0.5]))
        self.assertIs(column_uniform.capped_ladder(ladder, None), ladder)


# English equipment list -> French: some cells fit, some shrink
ROWS = [("Tag", "Name", "Location"), ("P-101", "Pump", "Pump house"), ("P-102", "Dosing pump", "Dosing room"),
        ("F-201", "Filter", "East side of filter hall"), ("T-301", "Tank", "Yard"),
        ("B-401", "Blower", "Blower room"), ("V-501", "Valve", "Outlet")]
FR = {"Tag": "Repère", "Name": "Désignation", "Location": "Emplacement", "Pump": "Pompe",
      "Dosing pump": "Pompe doseuse de produits chimiques", "Filter": "Filtre multimédia",
      "Tank": "Bâche d'eau traitée enterrée", "Blower": "Surpresseur", "Valve": "Vanne papillon motorisée",
      "Pump house": "Local des pompes, rez-de-chaussée", "Dosing room": "Local de dosage",
      "East side of filter hall": "Côté est du hall de filtration", "Yard": "Cour",
      "Blower room": "Local des surpresseurs", "Outlet": "Collecteur de sortie"}


def _make(path: Path) -> None:
    doc = fitz.open()
    page = doc.new_page(width=330, height=230)
    xs, y, h = [30, 85, 175, 300], 40, 22
    for row in ROWS:
        for j, text in enumerate(row):
            page.draw_rect(fitz.Rect(xs[j], y, xs[j + 1], y + h), color=(0.4, 0.4, 0.4), width=0.6)
            page.insert_text((xs[j] + 5, y + 15), text, fontsize=10, fontname="helv")
        y += h
    doc.save(path)


def _translate(texts, prompt, **_extra):
    return {t: FR.get(t.strip(), t) for t in texts}


def _no_id(data: bytes) -> bytes:
    # the trailer /ID is random on every save; each half is written as <hex> or, now and then, as a (literal) string
    half = rb"(?:<[0-9a-fA-F]*>|\((?:\\.|[^\\)])*\))"
    return re.sub(rb"/ID\s*\[\s*" + half + rb"\s*" + half + rb"\s*\]", b"", data, flags=re.S)


class EndToEndTests(unittest.TestCase):
    def _run(self, root: Path, uniform: bool):
        """``uniform=False``：对照，不找可统一的列（``groups`` 返回空），每格各缩各的。"""
        from core.formats.pdf.pdf_vector import translate_page_inplace

        src = root / "source.pdf"
        if not src.exists():
            _make(src)
        work = root / f"work{int(uniform)}"
        groups = column_uniform.groups if uniform else (lambda _rows: [])
        with mock.patch.object(column_uniform, "groups", groups):
            translate_page_inplace(src, 0, work, translate=_translate, source_lang="en", target_lang="fr")
        report = json.loads((work / "writeback.json").read_text(encoding="utf-8"))
        return report, (work / "page_inplace.pdf").read_bytes()

    def test_each_column_is_written_at_one_scale_and_headers_keep_theirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            off, _ = self._run(Path(tmp), False)
            on, _ = self._run(Path(tmp), True)
        names = [r[1] for r in ROWS[1:]]
        places = [r[2] for r in ROWS[1:]]

        def scales(rep, keys):
            by = {r["source_text"]: r["scale"] for r in rep["written"]}
            return [by[k] for k in keys]

        # before: one column had several sizes
        self.assertGreater(len(set(scales(off, names))) + len(set(scales(off, places))), 2)
        for keys in (names, places):
            got = scales(on, keys)
            self.assertEqual(len(set(got)), 1, got)
            self.assertEqual(got[0], min(scales(off, keys)))
        self.assertEqual(scales(on, ["Name", "Location"]), scales(off, ["Name", "Location"]))
        self.assertEqual(off["metrics"]["column_uniform"]["columns"], 0)
        self.assertGreaterEqual(on["metrics"]["column_uniform"]["columns"], 1)

    def test_a_page_with_nothing_to_unify_is_written_byte_for_byte_the_same(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = fitz.open()
            page = doc.new_page(width=400, height=200)
            page.insert_text((40, 60), "Pump", fontsize=10, fontname="helv")
            page.insert_text((40, 120), "Outlet", fontsize=10, fontname="helv")
            doc.save(root / "source.pdf")
            _rep_off, pdf_off = self._run(root, False)
            rep_on, pdf_on = self._run(root, True)
        self.assertEqual(_no_id(pdf_off), _no_id(pdf_on))
        self.assertEqual(rep_on["metrics"]["column_uniform"]["columns"], 0)


if __name__ == "__main__":
    unittest.main()
