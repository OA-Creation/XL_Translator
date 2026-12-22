"""PDF 双语对照输出（maple 2026-12-12）：原文页和译文页并排拼成一页。

在最终装配之后做，所以不管每页走的是哪种翻译方式，配对都按原文页序；转 Word 的段
页数和原文不同时，多出来的一边留白。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.formats.pdf.pdf_bilingual import BILINGUAL_VARIANT_LABEL, bilingual_page_pairs, build_side_by_side_pdf
from core.formats.pdf.pdf_image_translation import resolve_translated_pdf_output_paths
from core.formats.pdf.pdf_vector import find_cjk_font
from settings import AppSettings
from tests import test_pdf_inplace as inplace
from tests.app_data_isolation import IsolatedAppDataTestCase

fitz = pytest.importorskip("fitz")
pdfium = pytest.importorskip("pypdfium2")


@pytest.fixture(autouse=True)
def _layout_pages_follow_the_old_route(monkeypatch):
    # 合成的单行页算版式页；这里量文字页的段落重排 / Word 路线，不让它们先走原位替换
    monkeypatch.setattr("core.formats.pdf.pdf_routes.layout_inplace_first", lambda _settings: False)


def _page(number: int, *, segment: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        page_number=number,
        word_status="done" if segment is not None else "",
        word_segment=segment,
    )


def _page_text_halves(path: Path, index: int) -> tuple[str, str, float]:
    """一页左右两半各自的文字，以及页宽。"""
    with fitz.open(path) as doc:
        page = doc[index]
        mid = page.rect.width / 2
        left = page.get_text(clip=fitz.Rect(0, 0, mid, page.rect.height))
        right = page.get_text(clip=fitz.Rect(mid, 0, page.rect.width, page.rect.height))
        return left, right, page.rect.width


class PagePairTests(unittest.TestCase):
    def test_one_page_to_one_page_keeps_source_order(self):
        pages = [_page(2), _page(1), _page(3)]
        self.assertEqual(
            bilingual_page_pairs(pages, {1: 0, 2: 1, 3: 2}),
            [(0, 0), (1, 1), (2, 2)],
        )

    def test_word_segment_shorter_than_its_source_leaves_the_right_side_blank(self):
        # 原文 1、2 页转 Word 回来只剩 1 页，第 3 页一对一。
        pages = [_page(1, segment=1), _page(2, segment=1), _page(3)]
        self.assertEqual(
            bilingual_page_pairs(pages, {3: 1}, {1: (0, 1)}),
            [(0, 0), (1, None), (2, 1)],
        )

    def test_word_segment_longer_than_its_source_leaves_the_left_side_blank(self):
        pages = [_page(1), _page(2, segment=1)]
        self.assertEqual(
            bilingual_page_pairs(pages, {1: 0}, {1: (1, 2)}),
            [(0, 0), (1, 1), (None, 2)],
        )


class SideBySideTests(unittest.TestCase):
    def test_rotated_and_cropped_source_sits_left_and_translation_right(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            doc = fitz.open()
            page = doc.new_page(width=400, height=600)
            page.insert_text((60, 300), "ORIGINAL", fontsize=30)
            page.set_cropbox(fitz.Rect(20, 30, 380, 560))
            page.set_rotation(90)
            doc.save(source)
            translated = root / "translated.pdf"
            doc = fitz.open()
            doc.new_page(width=595, height=842).insert_text((72, 100), "TRADUCTION", fontsize=24)
            doc.save(translated)
            out = root / "bilingual.pdf"

            count = build_side_by_side_pdf(source, translated, [(0, 0)], out)

            self.assertEqual(count, 1)
            left, right, width = _page_text_halves(out, 0)
            self.assertIn("ORIGINAL", left)
            self.assertNotIn("TRADUCTION", left)
            self.assertIn("TRADUCTION", right)
            with fitz.open(out) as result:
                # 原文页显示尺寸 530 x 360（转了 90 度、按裁切框）；译文页等比缩到同高。
                self.assertAlmostEqual(result[0].rect.height, 360, places=0)
                self.assertAlmostEqual(width, 530 + 18 + 595 * 360 / 842, places=0)
            self.assertEqual([p.name for p in root.iterdir() if p.name.startswith(".")], [])

    def test_many_pages_keep_their_order_whatever_the_block_size(self):
        # 拼页按块进行（maple 2026-12-14）：块大小不影响页序、每页左右内容和页数。
        import core.formats.pdf.pdf_bilingual as bilingual

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            for path, word in ((source, "SRC"), (translated, "DST")):
                doc = fitz.open()
                for number in range(5):
                    doc.new_page(width=300, height=400).insert_text((40, 80), f"{word}{number}")
                doc.save(path)
            pairs = [(0, 4), (1, None), (None, 2), (3, 0), (4, 1)]
            texts = []
            for block in (1, 2, 10):
                out = root / f"bilingual_{block}.pdf"
                with patch.object(bilingual, "PAGES_PER_BLOCK", block):
                    self.assertEqual(build_side_by_side_pdf(source, translated, pairs, out), 5)
                texts.append([_page_text_halves(out, index)[:2] for index in range(5)])
            self.assertEqual(texts[0], texts[1])
            self.assertEqual(texts[0], texts[2])
            expected = [("SRC0", "DST4"), ("SRC1", ""), ("", "DST2"), ("SRC3", "DST0"), ("SRC4", "DST1")]
            for (left, right), (want_left, want_right) in zip(texts[0], expected):
                self.assertEqual(left.strip(), want_left)
                self.assertEqual(right.strip(), want_right)
            self.assertEqual([p.name for p in root.iterdir() if p.name.startswith(".")], [])

    def test_failure_keeps_the_previous_bilingual_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            doc = fitz.open()
            doc.new_page()
            doc.save(source)
            out = root / "bilingual.pdf"
            out.write_bytes(b"previous")
            with self.assertRaises(ValueError):
                build_side_by_side_pdf(source, source, [(0, 5)], out)
            self.assertEqual(out.read_bytes(), b"previous")
            self.assertEqual([p.name for p in root.iterdir() if p.name.startswith(".")], [])


class OutputPathTests(unittest.TestCase):
    def test_bilingual_shares_the_revision_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = AppSettings(target_lang="zh")
            high, compressed, bilingual = resolve_translated_pdf_output_paths(
                root, "plan.pdf", "zh", settings, app_managed=False
            )
            self.assertEqual(bilingual.name, high.stem + f"_{BILINGUAL_VARIANT_LABEL}.pdf")
            # 用户自己的文件夹里已有一份双语版：不覆盖，三份一起换修订号。
            bilingual.write_bytes(b"x")
            high2, _compressed2, bilingual2 = resolve_translated_pdf_output_paths(
                root, "plan.pdf", "zh", settings, app_managed=False
            )
            self.assertTrue(high2.stem.endswith("_R1"), high2.name)
            self.assertTrue(bilingual2.stem.endswith(f"_{BILINGUAL_VARIANT_LABEL}_R1"), bilingual2.name)


@unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
class BilingualTaskTests(unittest.TestCase):
    """整条 PDF 任务（转 Word 段 + 原位替换页）跑完，双语版按原文页序配对。"""

    def _run_mixed(self, extra):
        from core.formats.pdf.pdf_word_route import WordRouteResult

        def fake_word(pdf_path, work_dir, final_path, settings, **kwargs):
            final_path.parent.mkdir(parents=True, exist_ok=True)
            final_path.write_bytes(b"docx")
            return WordRouteResult(ok=True, output_path=str(final_path))

        def fake_docx_to_pdf(_docx, pdf_path, **_kwargs):
            doc = fitz.open()
            doc.new_page(width=inplace.A4[0], height=inplace.A4[1]).insert_text(
                (60, 100), "SEGMENT-TRANSLATED", fontsize=12
            )
            doc.save(pdf_path)
            return "word"

        with patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", fake_word), \
                patch("core.formats.pdf.pdf_word_route.docx_to_pdf", fake_docx_to_pdf):
            return inplace.InplaceTaskTests._run(
                self, sizes=(inplace.A4, inplace.A4, inplace.A2), text=(True, True, True),
                office=("word", "test"), extra=extra,
            )

    def test_mixed_file_pairs_every_source_page_with_its_translation(self):
        runner, record, _client = self._run_mixed({"generate_bilingual_pdf": True})

        self.assertTrue(record.bilingual_pdf_path, "双语对照版没有生成")
        bilingual = Path(record.bilingual_pdf_path)
        self.assertTrue(bilingual.is_file())
        self.assertEqual(bilingual.parent, Path(record.translated_pdf_path).parent)
        self.assertIn(f"_{BILINGUAL_VARIANT_LABEL}", bilingual.stem)
        with fitz.open(bilingual) as doc:
            self.assertEqual(len(doc), 3)  # 按原文页数，不按译文页数（2 页正文转回来只剩 1 页）
        # 第 1 页：原文第 1 页 ↔ 转 Word 段的译文
        left, right, _ = _page_text_halves(bilingual, 0)
        self.assertIn("Plan de toiture", left)
        self.assertIn("SEGMENT-TRANSLATED", right)
        # 第 2 页：段里多出来的原文页，右边留白
        left, right, _ = _page_text_halves(bilingual, 1)
        self.assertIn("Plan de toiture", left)
        self.assertEqual(right.strip(), "")
        # 第 3 页：大幅面页原位替换
        left, right, _ = _page_text_halves(bilingual, 2)
        self.assertIn("Plan de toiture", left)
        self.assertIn("屋面平面图", right)
        self.assertNotIn("Plan de toiture", right)
        # 任务结果里带着这份文件，任务中心才列得出来
        from core.formats.pdf.pdf_task_report import _file_record_to_result  # noqa: PLC0415

        self.assertEqual(_file_record_to_result(record)["bilingual_output"], str(bilingual))
        del runner

    def test_off_by_default(self):
        _runner, record, _client = self._run_mixed(None)
        self.assertEqual(record.bilingual_pdf_path, "")
        out_dir = Path(record.translated_pdf_path).parent
        self.assertEqual(list(out_dir.glob(f"*_{BILINGUAL_VARIANT_LABEL}*.pdf")), [])


class ReviewRewriteRefreshTests(IsolatedAppDataTestCase):
    def test_rewrite_rebuilds_the_bilingual_copy_from_the_new_translation(self):
        from core.formats.pdf.review_edit.pdf_rewrite import _refresh_bilingual_outputs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            doc = fitz.open()
            doc.new_page().insert_text((72, 100), "SOURCE", fontsize=20)
            doc.save(source)
            output = root / "out.pdf"
            doc = fitz.open()
            doc.new_page().insert_text((72, 100), "EDITED", fontsize=20)
            doc.save(output)
            bilingual = root / "out_双语.pdf"
            bilingual.write_bytes(b"stale")
            commit = SimpleNamespace(file_key="f1", output_path=output, source_path=source)
            replay_files = {
                "f1": {
                    "bilingual_output_path": str(bilingual),
                    "bilingual_source_path": str(source),
                    "bilingual_page_pairs": [[0, 0]],
                }
            }
            _refresh_bilingual_outputs("t1", [commit], replay_files)  # type: ignore[list-item]
            _left, right, _ = _page_text_halves(bilingual, 0)
            self.assertIn("EDITED", right)

            # 重拼不成（配对指到不存在的页）：旧的双语版删掉，不留一份停在旧译文上的文件。
            replay_files["f1"]["bilingual_page_pairs"] = [[0, 9]]
            _refresh_bilingual_outputs("t1", [commit], replay_files)  # type: ignore[list-item]
            self.assertFalse(bilingual.exists())


if __name__ == "__main__":
    unittest.main()
