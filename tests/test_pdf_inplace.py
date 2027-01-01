"""「原位替换文字（保留矢量，Beta）」接入 PDF 任务的端到端测试。"""
from __future__ import annotations

import multiprocessing as mp
import tempfile
import unittest

import pytest
from pathlib import Path
from unittest.mock import patch


from core.api_scheduler import WeightedApiScheduler
from core.model_roles import ROLE_IMAGE, SOURCE_INDEPENDENT, resolve_effective_model_config
from core.formats.pdf.pdf_image_translation import (
    PDF_OUTPUT_STATE_FAILED,
    PDF_OUTPUT_STATE_COMPLETED,
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    PdfFileItem,
    _page_has_text_layer,
    PdfImageTranslationRunner,
    max_page_generation_attempts,
)
from core.formats.pdf.pdf_vector import InplaceHooks, find_cjk_font
from settings import AppSettings, PdfSettings
from tests.test_pdf_image_translation import _png_bytes, _RecordingImageClient

# PyMuPDF 属于「PDF 处理组件」，不随安装包分发；没装它的环境跳过这些测试。
fitz = pytest.importorskip("fitz")

A4 = (595.276, 841.89)
A3 = (841.89, 1190.551)
A2 = (1190.551, 1683.78)   # 长边超过 Word 的页面上限，按图纸和大图处理
A1 = (1683.78, 2383.94)

LABELS = {
    "Plan de toiture": "屋面平面图",
    "Mur coupe feu 1 heure": "1小时防火墙",
    "Détection automatique d'incendie": "自动火灾探测",
}



@pytest.fixture(autouse=True)
def _layout_pages_follow_the_old_route(monkeypatch):
    """这些测试量的是文字页的段落重排 / Word 路线本身；版式页先原位替换另有测试（tests/test_pdf_layout_first.py）。
    合成的单行页正文占比不到 12%，算版式页，这里让它们照旧先走段落重排。"""
    monkeypatch.setattr("core.formats.pdf.pdf_routes.layout_inplace_first", lambda _settings: False)


def _write_pdf(path: Path, sizes, *, with_text: list[bool], blank=(), scan=()) -> None:
    doc = fitz.open()
    for index, ((w, h), text) in enumerate(zip(sizes, with_text)):
        page = doc.new_page(width=w, height=h)
        if index in blank:
            continue  # nothing on it at all: a blank page
        if index in scan:
            # a scanned page: one picture over the whole page. 按页自动选择 sends it to the image model.
            pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), 0)
            pix.clear_with(200)
            page.insert_image(page.rect, pixmap=pix)
            continue
        page.draw_line((40, 200), (w - 40, 200), color=(1, 0, 0), width=1)  # a drawing line that must survive
        if text:
            y = 120
            for label in LABELS:
                page.insert_text((60, y), label, fontsize=14)
                y += 30
    doc.save(path)


def _hooks(translate=None) -> InplaceHooks:
    def fake_translate(texts, _prompt):
        return {t: LABELS.get(t, t) for t in texts}

    return InplaceHooks(translate=translate or fake_translate, profile=None, tesseract=None,
                        tesseract_languages=None, source_lang="fr", ocr_wanted=False)


@unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
class InplaceTaskTests(unittest.TestCase):
    def _run(self, *, route="auto", target="zh", hooks=None, sizes=(A4, A2), text=(True, True),
             image_model_missing="", extra=None, office=None, blank=(), scan=(), prefill=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        source_pdf = root / "source.pdf"
        _write_pdf(source_pdf, list(sizes), with_text=list(text), blank=blank, scan=scan)
        settings = AppSettings(target_lang=target)
        settings.pdf = PdfSettings.model_validate({"target_lang": target, "translation_route": route, "review_level": "off",
                                                   **(extra or {})})
        settings.image_model_role.source_role = SOURCE_INDEPENDENT
        settings.image_model_role.cloud_provider = "custom_openai"
        settings.image_model_role.cloud_model = "image-model"
        settings.image_model_role.cloud_base_url = "https://images.example/v1"
        client = _RecordingImageClient(_png_bytes(2481, 3508))
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name="source", size_kb=1.0, page_count=len(sizes))],
            settings, source_root=root, image_client=client, task_logger_enabled=False,
            inplace_hooks=hooks or _hooks(),
        )
        runner._image_model_missing = image_model_missing
        office = office or ("", "no office engine in tests")
        # 转回的页逐页检查（core.pdf_babeldoc_check）另有测试；这里的假 PDF 只有一行字，不查。
        with patch("core.model_roles.get_key", return_value="secret"), \
                patch("core.formats.pdf.pdf_word_route.word_route_available", return_value=True), \
                patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=office), \
                patch("core.formats.pdf.pdf_word_segments._word_page_problems", return_value={}):
            prepared = runner._prepare_pdf_files(output_dir=root / "out", app_managed=True)[0]
            if prefill:
                prefill(prepared)   # what 「继续上次翻译」 adopts from the previous run
            runner._run_word_segments([prepared])
            runner._total_page_count = len(sizes)
            runner._process_prepared_pages(
                [prepared], max_attempts=max_page_generation_attempts(0), scheduler=WeightedApiScheduler(1),
                review_scheduler=WeightedApiScheduler(1), model_config=resolve_effective_model_config(settings, ROLE_IMAGE),
                review_model_config=None, concurrency=1, total_pages=len(sizes),
            )
            runner._finalize_file_record(prepared, should_assemble=True)
        runner._prepared_files = [prepared]
        return runner, prepared.record, client

    def test_parallel_matches_serial_after_assembly(self):
        from core.formats.pdf import pdf_inplace_pool

        def render(workers):
            calls = []

            def translate(texts, _prompt):
                calls.append(list(texts))
                return {t: LABELS.get(t, t) for t in texts}

            with patch.object(pdf_inplace_pool, "worker_count", return_value=workers):
                runner, record, _ = self._run(
                    route="inplace", sizes=[(400 + i * 10, 300) for i in range(5)],
                    text=[True] * 5, hooks=_hooks(translate),
                )
            self.assertEqual([p.inplace_status for p in record.pages], ["done"] * 5)
            self.assertFalse(runner._inplace_page_fraction)
            reviews = [(p.inplace_review, p.inplace_review_items, p.inplace_message) for p in record.pages]
            with fitz.open(record.translated_pdf_path) as doc:
                self.assertEqual(len(doc), 5)
                return calls, reviews, [(p.get_text(), p.get_pixmap().samples) for p in doc]

        self.assertEqual(render(0), render(2))

    def test_worker_failure_retries_write_only_and_reports_one_page(self):
        from core.formats.pdf import pdf_inplace_pool
        from core.formats.pdf.pdf_vector import runner as vector

        calls = []
        retried = []
        original = vector.write_page

        def translate(texts, _prompt):
            calls.append(list(texts))
            return {t: LABELS.get(t, t) for t in texts}

        def prepare(*args, **kwargs):
            job = original_prepare(*args, **kwargs)
            if job.page_index == 1:
                (job.work_dir / "page.pdf").unlink()
            return job

        def retry(job, **kwargs):
            retried.append(job.page_index)
            return original(job, **kwargs)

        original_prepare = vector.prepare_page_write
        with patch.object(pdf_inplace_pool, "worker_count", return_value=2), \
                patch("core.formats.pdf.pdf_inplace_pages.prepare_page_write", side_effect=prepare), \
                patch.object(vector, "write_page", side_effect=retry):
            runner, record, _ = self._run(route="inplace", sizes=[A4] * 4, text=[True] * 4, hooks=_hooks(translate))
        self.assertEqual([p.inplace_status for p in record.pages], ["done", "kept_original", "done", "done"])
        self.assertIn(1, retried)
        self.assertNotIn(0, retried)
        self.assertEqual(len(calls), 4)
        runner._run_inplace_pages(record, runner._prepared_files[0])
        self.assertEqual(len(calls), 4)

    def test_oversized_page_is_translated_in_place_and_keeps_vectors(self):
        runner, record, client = self._run(text=(False, True), scan=(0,))
        self.assertEqual(len(client.calls), 1)  # only the A4 scan went to the image model
        self.assertTrue(record.translated_pdf_path)  # page 1 is a blank fake image, so the file may be flagged
        page = sorted(record.pages, key=lambda p: p.page_number)[1]
        self.assertEqual(page.inplace_status, "done")
        self.assertEqual(page.inplace_written, 3)
        self.assertEqual(record.skipped_oversize_page_count, 0)
        with fitz.open(record.translated_pdf_path) as out:
            text = out[1].get_text()
            self.assertIn("屋面平面图", text)
            self.assertNotIn("Plan de toiture", text)
            self.assertEqual(len(out[1].get_drawings()), 1)  # the red line is untouched
            self.assertAlmostEqual(out[1].rect.width, A2[0], places=1)
        snap = runner.pdf_page_snapshot()["files"][0]["pages"][1]
        self.assertEqual(snap["inplace_status"], "done")
        self.assertEqual(snap["inplace_written"], 3)

    def test_without_the_pdf_component_drawings_take_the_safety_net(self):
        # 没装「PDF 处理组件」：页面类型照常判断（pypdfium2），原位替换的页改用保底方式，
        # 大幅面图纸保留原样，A4 文字页照常走图像翻译。
        with patch("core.formats.pdf.pdf_component.is_available", return_value=False):
            runner, record, client = self._run(text=(False, True), scan=(0,))
        self.assertEqual(len(client.calls), 1)
        page = sorted(record.pages, key=lambda p: p.page_number)[1]
        self.assertFalse(page.inplace_status)
        with fitz.open(record.translated_pdf_path) as out:
            self.assertIn("Plan de toiture", out[1].get_text())  # kept as it is
        logs = "\n".join(str(getattr(msg, "message", "")) for msg in list(runner._queue.queue))
        self.assertIn("未安装「PDF 处理组件」", logs)

    def test_failed_translation_keeps_the_original_page(self):
        def broken(_texts, _prompt):
            raise RuntimeError("service down")

        _runner, record, _client = self._run(hooks=_hooks(broken), text=(False, True), scan=(0,))
        page = sorted(record.pages, key=lambda p: p.page_number)[1]
        self.assertEqual(page.inplace_status, "kept_original")
        # 试过没换成，不是「因幅面过大被跳过」
        self.assertEqual(record.skipped_oversize_page_count, 0)
        self.assertNotIn("幅面", page.inplace_message)
        with fitz.open(record.translated_pdf_path) as out:
            self.assertIn("Plan de toiture", out[1].get_text())

    def test_old_latin_only_ocr_with_auto_source_says_to_update_the_component(self):
        # 从旧版升级、还没点「更新」：原文「自动识别」时线条中文交给旧 Tesseract 读成乱码，
        # 页面和整份文件都要说去更新「文字识别组件」，不能只说「识别结果像乱码」。
        from core.formats.pdf.pdf_vector import InplaceResult

        garbled = InplaceResult(ok=True, written=0, review=2, ocr_used=True, ocr_latin_only=True, review_items=[
            {"text": "fevvpevee", "reason": "识别结果像乱码", "box_px": [0, 0, 1, 1]},
            {"text": "Ans", "reason": "识别结果像乱码", "box_px": [0, 0, 1, 1]},
        ])
        with patch("core.formats.pdf.pdf_vector.translate_page_inplace", return_value=garbled):
            _runner, record, _client = self._run(sizes=(A2,), text=(True,))
        page = record.pages[0]
        self.assertEqual(page.inplace_status, "kept_original")
        self.assertEqual(
            page.inplace_message,
            "识别到 2 处文字，均未替换（识别结果像乱码）；当前的文字识别组件只能识别英文、法文等西方文字，"
            "画成线条的中文、日文需在「扩展 → 组件」中更新「文字识别组件」后才能识别，这一页保留原样",
        )
        self.assertIn("更新「文字识别组件」", record.error)

    def test_old_latin_only_ocr_hint_only_when_strokes_came_out_garbled(self):
        from core.formats.pdf.pdf_vector import InplaceResult

        def message(items):
            result = InplaceResult(ok=True, written=3, kept=1, review=len(items), ocr_used=True,
                                   ocr_latin_only=True, review_items=items)
            with patch("core.formats.pdf.pdf_vector.translate_page_inplace", return_value=result):
                _runner, record, _client = self._run(sizes=(A2,), text=(True,))
            return record.pages[0].inplace_message

        # 西文图纸译好了，只有一处看不清：不提示更新
        self.assertNotIn("更新", message([{"text": "N1VEAU", "reason": "识别把握不大", "box_px": [0, 0, 1, 1]}]))
        # 西文译好了，旁边的线条中文读成乱码：提示更新
        self.assertIn("更新「文字识别组件」后才能识别",
                      message([{"text": "fevvpevee", "reason": "识别结果像乱码", "box_px": [0, 0, 1, 1]}]))

    def test_large_page_where_only_rotated_text_was_found_says_so(self):
        # 只有一页大幅面图纸，识别到的字都是旋转的、没能确认：页面和整份文件都要照实说，
        # 不能说成「全部页面因幅面过大被跳过，请关闭「跳过 A3 及更大的页面」」。
        from core.formats.pdf.pdf_task_report import _file_record_to_result
        from core.formats.pdf.pdf_vector import InplaceResult

        rotated = InplaceResult(ok=True, written=0, review=2, review_items=[
            {"text": "NIVEAU R+1", "reason": "旋转的文字未能确认", "box_px": [0, 0, 1, 1]},
            {"text": "COUPE A-A", "reason": "旋转的文字未能确认", "box_px": [0, 0, 1, 1]},
        ])
        with patch("core.formats.pdf.pdf_vector.translate_page_inplace", return_value=rotated):
            runner, record, client = self._run(sizes=(A2,), text=(True,))
        self.assertEqual(len(client.calls), 0)
        page = record.pages[0]
        self.assertEqual(page.inplace_status, "kept_original")
        self.assertEqual(page.inplace_message, "识别到 2 处文字，均未替换（旋转的文字未能确认），这一页保留原样")
        self.assertEqual(record.skipped_oversize_page_count, 0)
        self.assertEqual(record.status, PDF_OUTPUT_STATE_NEEDS_REVIEW)
        self.assertNotIn("幅面", record.error)
        self.assertEqual(
            record.error,
            "本文件没有翻译任何内容，输出 PDF 与源文件一致。原因：识别到 2 处文字，均未替换（旋转的文字未能确认），这一页保留原样。",
        )
        result = _file_record_to_result(record)
        self.assertFalse(result["success"])
        self.assertTrue(result["untranslated"])
        self.assertFalse(result["all_pages_skipped_oversize"])
        snap = runner.pdf_page_snapshot()["files"][0]["pages"][0]
        self.assertEqual(snap["inplace_status"], "kept_original")
        self.assertIn("旋转的文字未能确认", snap["inplace_message"])

    def test_failed_page_flags_the_file_for_review_and_is_not_retried_on_rerun(self):
        calls = []

        def broken(texts, _prompt):
            calls.append(len(texts))
            raise RuntimeError("service down")

        runner, record, _client = self._run(hooks=_hooks(broken), text=(False, True), scan=(0,))
        self.assertEqual(record.status, PDF_OUTPUT_STATE_NEEDS_REVIEW)
        before = len(calls)
        # a later single-page rerun finalizes the file again: the failed in-place
        # page must not be re-OCRed and re-translated as a side effect
        runner._run_inplace_pages(record, runner._prepared_files[0])
        self.assertEqual(len(calls), before)

    def test_unsupported_target_keeps_the_large_page_original(self):
        # 阿拉伯文要连写、从右往左排，原位替换写不了；大幅面页不会改用图像翻译
        _runner, record, _client = self._run(target="ar")
        page = sorted(record.pages, key=lambda p: p.page_number)[1]
        self.assertFalse(page.inplace_requested)
        self.assertIn("原位替换暂不支持该目标语言（文字需连写排版）", page.kept_reason)

    def test_skip_mode_does_not_touch_oversized_page(self):
        _runner, record, _client = self._run(route="image")
        page = sorted(record.pages, key=lambda p: p.page_number)[1]
        self.assertFalse(page.inplace_requested)
        self.assertTrue(page.skipped_oversize)

    def test_normal_page_with_text_layer_goes_in_place(self):
        _runner, record, client = self._run(route="inplace", sizes=(A4, A4), text=(True, False))
        pages = sorted(record.pages, key=lambda p: p.page_number)
        self.assertEqual(pages[0].inplace_status, "done")    # had a text layer
        self.assertFalse(pages[1].inplace_requested)         # no text: image route
        self.assertEqual(len(client.calls), 1)


    def test_without_an_image_model_image_pages_are_kept_and_listed(self):
        _runner, record, client = self._run(route="inplace", sizes=(A4, A2), text=(False, True),
                                            image_model_missing="还没有填写 API 密钥")
        pages = sorted(record.pages, key=lambda p: p.page_number)
        self.assertEqual(len(client.calls), 0)
        self.assertTrue(pages[0].kept_reason)          # scan-like page: needed the image model
        self.assertEqual(pages[1].inplace_status, "done")
        self.assertEqual(record.status, PDF_OUTPUT_STATE_NEEDS_REVIEW)
        self.assertEqual(record.skipped_oversize_page_count, 0)

    def _fake_word_and_pdf(self, pages_out=1):
        from core.formats.pdf.pdf_word_route import WordRouteResult

        def fake_word(pdf_path, work_dir, final_path, settings, **kwargs):
            final_path.parent.mkdir(parents=True, exist_ok=True)
            final_path.write_bytes(b"docx")
            return WordRouteResult(ok=True, output_path=str(final_path))

        def fake_docx_to_pdf(_docx, pdf_path, **_kwargs):
            doc = fitz.open()
            for _ in range(pages_out):
                doc.new_page(width=A4[0], height=A4[1]).insert_text((60, 100), "SEGMENT-TRANSLATED", fontsize=12)
            doc.save(pdf_path)
            return "word"

        return fake_word, fake_docx_to_pdf

    def test_text_document_comes_back_as_pdf(self):
        fake_word, fake_pdf = self._fake_word_and_pdf()
        with patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", fake_word), \
                patch("core.formats.pdf.pdf_word_route.docx_to_pdf", fake_pdf):
            _runner, record, client = self._run(sizes=(A4, A4), office=("word", "test"))
        self.assertEqual(len(client.calls), 0)
        self.assertTrue(record.translated_pdf_path.endswith(".pdf"))
        self.assertEqual(record.translated_docx_path, "")          # no Word unless asked for
        with fitz.open(record.translated_pdf_path) as out:
            self.assertIn("SEGMENT-TRANSLATED", out[0].get_text())

    def test_the_log_names_the_pages_whose_watermark_is_gone(self):
        write = _write_pdf

        def mark(path, sizes, **kwargs):
            write(path, sizes, **kwargs)
            with fitz.open(path) as doc:
                point = fitz.Point(150, 500)
                doc[1].insert_text(point, "DRAFT", fontsize=60, morph=(point, fitz.Matrix(-45)))
                doc.saveIncr()

        fake_word, fake_pdf = self._fake_word_and_pdf(pages_out=2)
        with patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", fake_word), \
                patch("core.formats.pdf.pdf_word_route.docx_to_pdf", fake_pdf), \
                patch.dict(globals(), _write_pdf=mark):
            runner, _record, _client = self._run(sizes=(A4, A4), office=("word", "test"))
        logs = [str(getattr(item, "message", "")) for item in list(runner._queue.queue)]
        self.assertEqual([line for line in logs if "水印" in line],
                         ["[source.pdf] 第 2 页的斜向水印经 Word 重新排版后没有保留。"])

    def test_also_save_word_for_a_whole_text_document(self):
        fake_word, fake_pdf = self._fake_word_and_pdf()
        with patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", fake_word), \
                patch("core.formats.pdf.pdf_word_route.docx_to_pdf", fake_pdf):
            _runner, record, _client = self._run(sizes=(A4, A4), office=("word", "test"),
                                                 extra={"also_save_word": True})
        self.assertTrue(record.translated_docx_path.endswith(".docx"))
        self.assertEqual(Path(record.translated_docx_path).parent, Path(record.translated_pdf_path).parent)

    def test_no_word_copy_for_a_mixed_file(self):
        fake_word, fake_pdf = self._fake_word_and_pdf()
        with patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", fake_word), \
                patch("core.formats.pdf.pdf_word_route.docx_to_pdf", fake_pdf):
            _runner, record, _client = self._run(sizes=(A4, A2), office=("word", "test"),
                                                 extra={"also_save_word": True})
        self.assertEqual(record.translated_docx_path, "")

    def test_text_pages_of_a_mixed_file_become_a_word_segment(self):
        from core.formats.pdf.pdf_word_route import WordRouteResult

        def fake_word(pdf_path, work_dir, final_path, settings, **kwargs):
            with fitz.open(pdf_path) as part:
                self.assertEqual(len(part), 2)          # both text pages, one segment
            final_path.parent.mkdir(parents=True, exist_ok=True)
            final_path.write_bytes(b"docx")
            return WordRouteResult(ok=True, output_path=str(final_path))

        def fake_docx_to_pdf(_docx, pdf_path, **_kwargs):
            doc = fitz.open()
            doc.new_page(width=A4[0], height=A4[1]).insert_text((60, 100), "SEGMENT-TRANSLATED", fontsize=12)
            doc.save(pdf_path)
            return "word"

        with patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", fake_word), \
                patch("core.formats.pdf.pdf_word_route.docx_to_pdf", fake_docx_to_pdf):
            _runner, record, client = self._run(sizes=(A4, A4, A2), text=(True, True, True),
                                                office=("word", "test"))
        pages = sorted(record.pages, key=lambda p: p.page_number)
        self.assertEqual([p.word_status for p in pages], ["done", "done", ""])
        self.assertEqual(pages[2].inplace_status, "done")
        self.assertEqual(len(client.calls), 0)
        self.assertEqual(len(record.word_segments), 1)
        self.assertTrue(record.word_segments[0]["docx_path"].endswith("_p1-2_translated.docx"))
        out_dir = Path(record.translated_pdf_path).parent
        self.assertEqual(list(out_dir.glob("*.docx")), [])   # the Word stays in the process folder
        with fitz.open(record.translated_pdf_path) as out:
            self.assertEqual(len(out), 2)               # 2 text pages became 1 translated page
            self.assertIn("SEGMENT-TRANSLATED", out[0].get_text())
            self.assertIn("屋面平面图", out[1].get_text())

    def _word_spy(self, seen: list[int]):
        from core.formats.pdf.pdf_word_route import WordRouteResult

        def fake_word(pdf_path, work_dir, final_path, settings, **kwargs):
            with fitz.open(pdf_path) as part:
                seen.append(len(part))
            final_path.parent.mkdir(parents=True, exist_ok=True)
            final_path.write_bytes(b"docx")
            return WordRouteResult(ok=True, output_path=str(final_path))

        return fake_word

    def test_page_reused_by_resume_is_not_translated_again_via_word(self):
        from core.formats.pdf.pdf_models import PdfPageRecord

        def prefill(prepared):
            image = Path(prepared.translated_pages_dir) / "page_002.png"
            image.parent.mkdir(parents=True, exist_ok=True)
            image.write_bytes(_png_bytes(100, 141))
            prepared.record.pages.append(PdfPageRecord(
                page_number=2, source_image_path="", file_name="source", translated_image_path=str(image),
                status="success", attempts=1, page_width_pt=A4[0], page_height_pt=A4[1]))

        seen: list[int] = []
        _fake, fake_pdf = self._fake_word_and_pdf()
        with patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", self._word_spy(seen)), \
                patch("core.formats.pdf.pdf_word_route.docx_to_pdf", fake_pdf):
            _runner, record, client = self._run(sizes=(A4, A4, A4), text=(True, True, True),
                                                office=("word", "test"), prefill=prefill)
        self.assertEqual(seen, [1, 1])                  # pages 1 and 3, each on its own
        self.assertEqual([(s["first_page"], s["last_page"]) for s in record.word_segments], [(1, 1), (3, 3)])
        self.assertEqual(len(client.calls), 0)
        with fitz.open(record.translated_pdf_path) as out:
            self.assertEqual(len(out), 3)               # segment, reused page, segment: nothing twice

    def test_blank_page_inside_a_text_document_stays_in_one_segment(self):
        seen: list[int] = []
        _fake, fake_pdf = self._fake_word_and_pdf(pages_out=3)
        with patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", self._word_spy(seen)), \
                patch("core.formats.pdf.pdf_word_route.docx_to_pdf", fake_pdf):
            _runner, record, client = self._run(sizes=(A4, A4, A4), text=(True, False, True), blank=(1,),
                                                office=("word", "test"), extra={"also_save_word": True})
        self.assertEqual(seen, [3])
        pages = sorted(record.pages, key=lambda p: p.page_number)
        self.assertEqual([p.word_status for p in pages], ["done", "done", "done"])
        self.assertTrue(record.translated_docx_path.endswith(".docx"))
        self.assertEqual(len(client.calls), 0)
        with fitz.open(record.translated_pdf_path) as out:
            self.assertEqual(len(out), 3)

    def test_blank_letter_page_is_called_blank_not_oversized(self):
        # #30 ICAO 9303：空白的第 2 页（Letter）不在转 Word 的段里，原样放进输出，
        # 日志、报告计数和逐页表都不能把它说成「大幅面」。
        from core.formats.pdf.pdf_image_translation import pdf_page_snapshot_entry
        from core.formats.pdf.pdf_task_report import _file_record_to_result

        letter = (612.0, 792.0)
        logs: list[str] = []
        with patch.object(PdfImageTranslationRunner, "_log", lambda _self, _level, text, **_k: logs.append(text)):
            runner, record, client = self._run(sizes=(A4, letter, A4), text=(False, False, True), blank=(1,))
        blank = sorted(record.pages, key=lambda p: p.page_number)[1]
        self.assertTrue(blank.blank_page)
        self.assertTrue(blank.skipped_oversize)          # still copied from the source, not sent anywhere
        self.assertEqual(len(client.calls), 1)           # page 1 only: page 3 cannot go to Word, so in place
        self.assertTrue(next(p for p in record.pages if p.page_number == 3).inplace_requested)
        self.assertIn("[source.pdf] 第 2 页是空白页，原页将直接放入输出 PDF。", logs)
        self.assertFalse(any("大幅面" in line for line in logs), logs)
        self.assertEqual(record.skipped_oversize_page_count, 0)
        self.assertNotIn("大幅面", str(_file_record_to_result(record)))
        self.assertTrue(pdf_page_snapshot_entry(2, blank)["blank_page"])
        with fitz.open(record.translated_pdf_path) as out:
            self.assertEqual(len(out), 3)

    def test_rerouted_and_kept_pages_are_explained_in_the_report(self):
        from core.formats.pdf.pdf_task_report import _file_record_to_result, _route_report_lines

        _runner, record, _client = self._run(target="ar", sizes=(A4, A2), text=(True, True))
        lines = "\n".join(_route_report_lines(record))
        self.assertIn("第 1 页：电脑上没有 Microsoft Word 或 LibreOffice，译好的正文转不回 PDF，改用图像翻译", lines)
        self.assertIn("第 2 页：原位替换暂不支持该目标语言（文字需连写排版），这一页保留原样", lines)
        detail = _file_record_to_result(record)
        text = str(detail)
        self.assertNotIn("没有设置图像翻译模型", text)
        self.assertIn("改用图像翻译", text)

    def test_failed_word_segment_tries_in_place_first(self):
        # maple 2026-11-26：转不成 Word 的文字页先原位替换（数字、编号照原样），不先交给图像翻译。
        from core.formats.pdf.pdf_word_route import WordRouteResult

        def broken_word(*_args, **_kwargs):
            return WordRouteResult(ok=False, error="转成 Word 失败")

        with patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", broken_word):
            _runner, record, client = self._run(sizes=(A4, A2), text=(True, True), office=("word", "test"))
        first = sorted(record.pages, key=lambda p: p.page_number)[0]
        self.assertFalse(first.word_requested)
        self.assertTrue(first.inplace_requested)
        self.assertEqual(first.inplace_status, "done")
        self.assertEqual(first.route_note, "重新排版失败，改用原位替换")
        self.assertEqual(len(client.calls), 0)          # nothing went to the image model
        self.assertEqual(record.word_segments[0]["status"], "failed")
        # 原位替换做成了（写回后自检通过）：换了方式但新方式没问题，只在报告里写原因，不算需复核（maple 12-07）
        self.assertEqual(record.status, PDF_OUTPUT_STATE_COMPLETED)

    def test_no_office_engine_sends_text_pages_to_the_safety_net(self):
        _runner, record, client = self._run(sizes=(A4, A2), text=(True, True))   # office probe says none
        first = sorted(record.pages, key=lambda p: p.page_number)[0]
        self.assertIn("Microsoft Word", first.route_note)
        self.assertIn("改用原位替换", first.route_note)
        self.assertEqual(len(client.calls), 0)

    def test_word_failure_without_in_place_goes_to_image_translation(self):
        # 原位替换写不了这种目标语言：转不成 Word 的页照旧改用整页图像翻译。
        _runner, record, client = self._run(target="ar", sizes=(A4,), text=(True,))
        first = record.pages[0]
        self.assertFalse(first.inplace_requested)
        self.assertIn("改用图像翻译", first.route_note)
        self.assertEqual(len(client.calls), 1)

    def test_without_an_image_model_the_safety_net_keeps_the_page(self):
        # 保底由程序选：没有图像模型时保留原样（以前要在「保底方式」里选）。
        _runner, record, client = self._run(target="ar", sizes=(A4, A2), text=(True, True),
                                            image_model_missing="没有设置图像翻译模型")
        first = sorted(record.pages, key=lambda p: p.page_number)[0]
        self.assertTrue(first.kept_reason)
        self.assertEqual(len(client.calls), 0)

    def test_without_an_image_model_word_failures_still_try_in_place(self):
        # 没有图像模型（保底为保留原样）也先试原位替换：它不送图像模型，也不会画错数字。
        _runner, record, client = self._run(sizes=(A4, A2), text=(True, True),
                                            image_model_missing="没有设置图像翻译模型")
        first = sorted(record.pages, key=lambda p: p.page_number)[0]
        self.assertEqual(first.inplace_status, "done")
        self.assertFalse(first.kept_reason)
        self.assertEqual(len(client.calls), 0)


class TextLayerTests(unittest.TestCase):
    def test_invisible_ocr_text_of_a_searchable_scan_does_not_count(self):
        import pypdfium2 as pdfium

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "scan.pdf"
        doc = fitz.open()
        page = doc.new_page(width=A4[0], height=A4[1])
        page.insert_text((60, 120), "Plan de toiture et détails de la toiture " * 2, fontsize=12, render_mode=3)
        visible = doc.new_page(width=A4[0], height=A4[1])
        visible.insert_text((60, 120), "Plan de toiture et détails de la toiture " * 2, fontsize=12)
        doc.save(path)
        pdf = pdfium.PdfDocument(path)
        try:
            self.assertFalse(_page_has_text_layer(pdf.get_page(0), str(path), 0))
            self.assertTrue(_page_has_text_layer(pdf.get_page(1), str(path), 1))
        finally:
            pdf.close()


class WordPageSizeTests(unittest.TestCase):
    def test_pages_larger_than_word_allows(self):
        from core.formats.pdf.pdf_routes import exceeds_word_page

        self.assertFalse(exceeds_word_page(*A4))
        self.assertFalse(exceeds_word_page(*A3))
        self.assertFalse(exceeds_word_page(A3[1], A3[0]))   # landscape A3
        self.assertTrue(exceeds_word_page(1190.551, 1683.78))  # A2: 594 mm > 558.8 mm
        self.assertTrue(exceeds_word_page(A1[1], A1[0]))


if __name__ == "__main__":
    unittest.main()


def _no_fit(pdf):
    from core.formats.pdf.pdf_word_fit import FitResult

    with fitz.open(pdf) as doc:
        return FitResult(pages=len(doc), located=False)


class WordRouteTaskTests(unittest.TestCase):
    """The whole task (``_run``) with a word-route file: stop and review status."""

    def _run_task(self, fake_word, *, route="auto", sizes=(A4, A4), threshold="A3", text=(True, True), kinds=None,
                  out_pages=1, image_model="image-model", fit=None, hooks=None, inplace=True, word_check=None):
        from core.formats.pdf.pdf_routes import DocumentKind, PageKind
        from core.task_runner import DoneMsg, ErrorMsg, StoppedMsg

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        src = root / "source.pdf"
        _write_pdf(src, list(sizes), with_text=list(text))
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": route, "review_level": "off",
                                                   "oversized_page_threshold": threshold})
        settings.image_model_role.source_role = SOURCE_INDEPENDENT
        settings.image_model_role.cloud_provider = "custom_openai"
        settings.image_model_role.cloud_model = image_model
        settings.image_model_role.cloud_base_url = "https://images.example/v1"
        # 原页为 A4 竖版；用同比例 A4 假图避免误触发 ratio_error → emergency_normalized 复核页
        client = _RecordingImageClient(_png_bytes(2481, 3508))
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=src, name="source", size_kb=1.0, page_count=len(sizes))], settings,
            source_root=root, image_client=client, task_logger_enabled=False,
            inplace_hooks=(hooks or _hooks()) if inplace else None)
        kinds = kinds or DocumentKind("text", [PageKind(i + 1, "text", False) for i in range(len(sizes))])
        def fake_docx_to_pdf(_docx, pdf_path, **_kwargs):
            doc = fitz.open()
            for _ in range(out_pages):
                doc.new_page(width=A4[0], height=A4[1]).insert_text((60, 100), "SEGMENT", fontsize=12)
            doc.save(pdf_path)
            return "word"

        with patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", lambda *a, **k: fake_word(runner, *a, **k)), \
                patch("core.formats.pdf.pdf_word_route.docx_to_pdf", fake_docx_to_pdf), \
                patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=("word", "test")), \
                patch("core.formats.pdf.pdf_word_route.word_route_available", return_value=True), \
                patch("core.formats.pdf.pdf_image_translation.classify_document", return_value=kinds), \
                patch("core.model_roles.get_key", return_value="secret"), \
                patch("core.formats.pdf.pdf_image_translation._save_image_model_availability", lambda *a, **k: None), \
                patch("core.formats.pdf.pdf_word_fit.fit_pages", fit or (lambda _docx, pdf, _n, _export: _no_fit(pdf))), \
                patch("core.formats.pdf.pdf_babeldoc_check.check_pages", word_check or (lambda *_args, **_kwargs: {})):
            runner._run()
        final = None
        while True:
            message = runner.get_message(timeout=0.01)
            if message is None:
                break
            if isinstance(message, (DoneMsg, StoppedMsg, ErrorMsg)):
                final = message
        return runner, final, client

    def test_stop_during_the_word_run_stops_the_task(self):
        from core.formats.pdf.pdf_word_route import WordRouteResult
        from core.task_runner import StoppedMsg

        def fake(runner, *_args, **_kwargs):
            runner.stop()
            return WordRouteResult(ok=False, stopped=True, error="任务已停止")

        runner, final, _client = self._run_task(fake)
        self.assertIsInstance(final, StoppedMsg)
        self.assertEqual(runner._prepared_files[0].record.word_segments[0]["status"], "stopped")

    def test_pause_holds_the_next_word_segment(self):
        import threading

        from core.formats.pdf.pdf_routes import DocumentKind, PageKind
        from core.formats.pdf.pdf_word_route import WordRouteResult
        from core.task_runner import DoneMsg

        events: list[str] = []

        def fake(runner, _pdf, _work, final_path, _settings, **_kwargs):
            if not events:
                runner.pause()
                threading.Timer(0.3, lambda: (events.append("resumed"), runner.resume())).start()
            events.append("segment")
            final_path.parent.mkdir(parents=True, exist_ok=True)
            final_path.write_bytes(b"docx")
            return WordRouteResult(ok=True, output_path=str(final_path))

        kinds = DocumentKind("mixed", [PageKind(1, "text", False), PageKind(2, "scan", False),
                                       PageKind(3, "text", False)])
        _runner, final, _client = self._run_task(fake, sizes=(A4, A4, A4), text=(True, True, True), kinds=kinds)
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual(events, ["segment", "resumed", "segment"])   # the second waited for 继续

    def test_word_issues_make_the_task_need_review(self):
        from core.formats.pdf.pdf_word_route import WordRouteResult
        from core.task_runner import DoneMsg

        def fake(_runner, _pdf, _work, final_path, _settings, **_kwargs):
            final_path.parent.mkdir(parents=True, exist_ok=True)
            final_path.write_bytes(b"docx")
            return WordRouteResult(ok=True, output_path=str(final_path), issues=[{"problem": "kept"}])

        _runner, final, _client = self._run_task(fake)
        self.assertIsInstance(final, DoneMsg)
        self.assertTrue(final.issues)
        self.assertEqual(final.file_results[0]["status"], "needs_review")
        self.assertEqual(final.file_results[0]["output_format"], "pdf")

    def test_word_items_already_handled_do_not_need_review(self):
        # 报价单（12-07）：Word 报告「已自动处理 3、需人工复核 0」，以前也算待复核
        from core.formats.pdf.pdf_word_route import WordRouteResult
        from core.task_runner import DoneMsg

        def fake(_runner, _pdf, _work, final_path, _settings, **_kwargs):
            final_path.parent.mkdir(parents=True, exist_ok=True)
            final_path.write_bytes(b"docx")
            return WordRouteResult(ok=True, output_path=str(final_path),
                                   issues=[{"problem": "amount", "severity": "resolved"},
                                           {"problem": "note", "severity": "info"}])

        runner, final, _client = self._run_task(fake)
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual(runner._prepared_files[0].record.word_issue_count, 0)
        self.assertEqual(final.file_results[0]["status"], "completed")

    def test_a3_text_pages_go_to_word(self):
        # 先看内容再看尺寸：A3 放得进 Word，文字页照常转 Word，不再按大幅面送去原位替换。
        from core.formats.pdf.pdf_routes import DocumentKind, PageKind
        from core.formats.pdf.pdf_word_route import WordRouteResult
        from core.task_runner import DoneMsg

        calls: list[int] = []

        def fake(_runner, _pdf, _work, final_path, _settings, **_kwargs):
            calls.append(1)
            final_path.parent.mkdir(parents=True, exist_ok=True)
            final_path.write_bytes(b"docx")
            return WordRouteResult(ok=True, output_path=str(final_path))

        kinds = DocumentKind("text", [PageKind(1, "text", False), PageKind(2, "text", False)])
        runner, final, client = self._run_task(fake, sizes=(A3, A3), kinds=kinds)
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual(calls, [1])
        self.assertEqual(len(client.calls), 0)
        pages = runner._prepared_files[0].record.pages
        self.assertFalse(any(page.inplace_requested for page in pages))
        self.assertEqual(runner._prepared_files[0].record.skipped_oversize_page_count, 0)

    @staticmethod
    def _ok_word(calls: list[tuple[int, int]], broken_first: list[int] | None = None):
        from core.formats.pdf.pdf_word_route import WordRouteResult

        def fake(_runner, pdf, _work, final_path, _settings, **_kwargs):
            with fitz.open(pdf) as doc:
                calls.append((len(doc), int(final_path.name.split("_p")[-1].split("-")[0])))
            if broken_first and len(calls) == 1:
                return WordRouteResult(ok=False, error="转成 Word 后版面出错", broken_pages=list(broken_first))
            final_path.parent.mkdir(parents=True, exist_ok=True)
            final_path.write_bytes(b"docx")
            return WordRouteResult(ok=True, output_path=str(final_path))

        return fake

    def test_pages_pdf2docx_broke_take_the_safety_net_and_the_rest_is_converted_again(self):
        # 地勘报告（maple 2026-10-31）：pdf2docx 把柱状图那一页转坏了。这一页改走整页图像翻译，
        # 前后的页各自重新转 Word，输出仍是一页对一页。
        from core.formats.pdf.pdf_word_guard import REASON_BROKEN_PAGE
        from core.task_runner import DoneMsg

        calls: list[tuple[int, int]] = []
        runner, final, client = self._run_task(self._ok_word(calls, broken_first=[2]), sizes=(A4, A4, A4),
                                               text=(True, True, True), inplace=False)
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual(calls, [(3, 1), (1, 1), (1, 3)])   # whole segment, then page 1 and page 3 again
        self.assertGreaterEqual(len(client.calls), 1)        # page 2 went to the image model
        record = runner._prepared_files[0].record
        pages = sorted(record.pages, key=lambda page: page.page_number)
        self.assertEqual([page.word_status for page in pages], ["done", "", "done"])
        self.assertIn(REASON_BROKEN_PAGE, pages[1].route_note)
        self.assertEqual([(item["first_page"], item["status"]) for item in record.word_segments],
                         [(1, "done"), (3, "done")])
        with fitz.open(record.translated_pdf_path) as out:
            self.assertEqual(len(out), 3)

    def test_image_grid_pages_never_go_to_word(self):
        from core.formats.pdf.pdf_routes import DocumentKind, PageKind
        from core.formats.pdf.pdf_word_guard import REASON_IMAGE_GRID
        from core.task_runner import DoneMsg

        calls: list[tuple[int, int]] = []
        kinds = DocumentKind("text", [PageKind(1, "text", False), PageKind(2, "text", False, image_grid=True),
                                      PageKind(3, "text", False)])
        runner, final, client = self._run_task(self._ok_word(calls), sizes=(A4, A4, A4), text=(True, True, True),
                                               kinds=kinds)
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual(calls, [(1, 1), (1, 3)])
        self.assertGreaterEqual(len(client.calls), 1)
        page = sorted(runner._prepared_files[0].record.pages, key=lambda item: item.page_number)[1]
        self.assertIn(REASON_IMAGE_GRID, page.route_note)
        self.assertFalse(page.inplace_requested)   # the words are in the picture: in place cannot reach them
        self.assertIn("改用图像翻译", page.route_note)

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine: in place cannot write Chinese")
    def test_segment_that_comes_back_far_longer_is_not_assembled(self):
        from core.formats.pdf.pdf_word_guard import REASON_PAGE_GROWTH
        from core.task_runner import DoneMsg

        calls: list[tuple[int, int]] = []
        runner, final, client = self._run_task(self._ok_word(calls), out_pages=9)
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual(len(client.calls), 0)          # both pages were replaced in place
        record = runner._prepared_files[0].record
        self.assertEqual(record.word_segments[0]["status"], "failed")
        self.assertTrue(all(REASON_PAGE_GROWTH in page.route_note and "改用原位替换" in page.route_note
                            for page in record.pages))
        self.assertEqual([page.inplace_status for page in record.pages], ["done", "done"])
        with fitz.open(record.translated_pdf_path) as out:
            self.assertEqual(len(out), 2)
            self.assertNotIn("Plan de toiture", out[0].get_text())

    def test_pages_in_place_could_not_do_go_to_image_translation(self):
        # 原位替换也没成功（这里是翻译请求出错）：这一页重新排队，按保底方式整页图像翻译。
        from core.formats.pdf.pdf_word_guard import REASON_PAGE_GROWTH
        from core.task_runner import DoneMsg

        def broken(_texts, _prompt):
            raise RuntimeError("service down")

        calls: list[tuple[int, int]] = []
        runner, final, client = self._run_task(self._ok_word(calls), out_pages=9, hooks=_hooks(broken))
        self.assertIsInstance(final, DoneMsg)
        self.assertGreaterEqual(len(client.calls), 2)   # both pages went to the image model
        record = runner._prepared_files[0].record
        pages = sorted(record.pages, key=lambda page: page.page_number)
        self.assertEqual([page.page_number for page in pages], [1, 2])
        for page in pages:
            self.assertFalse(page.inplace_requested)
            self.assertTrue(page.source_image_path)     # rendered for the image model this time
            self.assertEqual(page.route_note, f"{REASON_PAGE_GROWTH}；原位替换也没成功，改用图像翻译")
        with fitz.open(record.translated_pdf_path) as out:
            self.assertEqual(len(out), 2)

    def test_pages_in_place_could_not_do_are_kept_without_an_image_model(self):
        def broken(_texts, _prompt):
            raise RuntimeError("service down")

        calls: list[tuple[int, int]] = []
        runner, final, client = self._run_task(self._ok_word(calls), out_pages=9, hooks=_hooks(broken),
                                               image_model="")
        self.assertIsNotNone(final)
        self.assertEqual(len(client.calls), 0)
        pages = runner._prepared_files[0].record.pages
        self.assertEqual([page.inplace_status for page in pages], ["kept_original", "kept_original"])

    def test_only_the_pages_that_grew_fall_back(self):
        # #30 ICAO 9303：一整段转回的 PDF 页数多了一大截，以前整段退回。现在逐页看：缩到最小字号
        # 仍占了不止一页的页退回，其余照常拼入（2026-11-29 起一页变两页就退，不等整段多出一半）。
        from core.formats.pdf.pdf_word_fit import FitResult
        from core.formats.pdf.pdf_word_guard import REASON_PAGE_SPLIT
        from core.task_runner import DoneMsg

        calls: list[tuple[int, int]] = []
        # 第 1–10 页各一页；第 11 页排成 2 页，第 12 页排成 2 页
        starts = [*range(10), 10, 12]
        runner, final, client = self._run_task(
            self._ok_word(calls), sizes=(A4,) * 12, text=(True,) * 12, out_pages=14,
            fit=lambda *_args: FitResult(pages=14, starts=starts), inplace=False)
        self.assertIsInstance(final, DoneMsg)
        record = runner._prepared_files[0].record
        self.assertEqual(calls, [(12, 1)])                    # translated once, as one segment
        self.assertEqual([(item["first_page"], item["last_page"], item["status"]) for item in record.word_segments],
                         [(1, 10, "done"), (11, 12, "failed")])
        self.assertGreaterEqual(len(client.calls), 2)        # pages 11 and 12 went to the image model
        pages = sorted(record.pages, key=lambda page: page.page_number)
        self.assertEqual([page.word_status for page in pages], ["done"] * 10 + ["", ""])
        self.assertIn(REASON_PAGE_SPLIT, pages[11].route_note)
        with fitz.open(record.translated_pdf_path) as out:
            self.assertEqual(len(out), 12)                   # 10 pages from Word + 2 image pages

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine: in place cannot write Chinese")
    def test_a_word_page_that_fails_the_check_is_replaced_in_place(self):
        # 讲义（#28）整本转 Word：上下标排成了正文大小、例题框丢了，以前照单拼入。现在逐页和原文比，
        # 没通过的页改用原位替换，前后的页照常拼入，不重新翻译。
        from core.formats.pdf.pdf_babeldoc_check import REASON_FIGURES, PageVerdict
        from core.formats.pdf.pdf_word_guard import WORD_CHECK_FAILED
        from core.task_runner import DoneMsg

        seen: list[dict] = []

        def check(_source, _output, pages, *, target_lang, output_pages=None, kept_layout=True, pictured=None):
            seen.append({"pages": list(pages), "map": dict(output_pages or {}), "kept_layout": kept_layout,
                         "target": target_lang})
            verdicts = {number: PageVerdict(number) for number in pages}
            if not kept_layout:          # the Word page fails; the in-place page that replaces it passes
                verdicts[2].add(REASON_FIGURES, "graphics ink cells 5000 -> 10")
            return verdicts

        calls: list[tuple[int, int]] = []
        runner, final, client = self._run_task(self._ok_word(calls), sizes=(A4,) * 3, text=(True,) * 3,
                                               out_pages=3, word_check=check)
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual(calls, [(3, 1)])                     # translated once
        self.assertEqual(seen, [{"pages": [1, 2, 3], "map": {1: 1, 2: 2, 3: 3}, "kept_layout": False,
                                 "target": "zh"},
                                # 原位替换当退路时也查（单页 PDF，按原位排版的方式查）
                                {"pages": [2], "map": {2: 1}, "kept_layout": True, "target": "zh"}])
        self.assertEqual(len(client.calls), 0)
        record = runner._prepared_files[0].record
        self.assertEqual([(item["first_page"], item["last_page"], item["status"]) for item in record.word_segments],
                         [(1, 1, "done"), (2, 2, "failed"), (3, 3, "done")])
        pages = sorted(record.pages, key=lambda page: page.page_number)
        self.assertEqual([page.word_status for page in pages], ["done", "", "done"])
        self.assertEqual(pages[1].inplace_status, "done")
        self.assertIn(f"{WORD_CHECK_FAILED}（{REASON_FIGURES}）", pages[1].route_note)
        self.assertIn("改用原位替换", pages[1].route_note)
        # 换了方式、原位替换过了检查：只在报告里写原因，不算需复核（maple 12-07）
        self.assertFalse(pages[1].route_review)
        self.assertEqual(record.status, PDF_OUTPUT_STATE_COMPLETED)
        self.assertEqual(final.file_results[0]["status"], "completed")
        with fitz.open(record.translated_pdf_path) as out:
            self.assertEqual(len(out), 3)
            self.assertIn("SEGMENT", out[0].get_text())       # page 1 and 3 come from the Word PDF
            self.assertNotIn("SEGMENT", out[1].get_text())
            self.assertIn("SEGMENT", out[2].get_text())
        # 报告里写清每页用的方式；没过检查的那页的原因只写一次（不再另按转 Word 的段列一遍）
        from core.formats.pdf.pdf_task_report import _route_report_lines

        lines = _route_report_lines(record)
        self.assertIn("- 每页用的方式：", lines)
        self.assertIn("  - 重新排版（经 Word）：2 页（第 1、3 页）", lines)
        self.assertIn("  - 原位替换：1 页（第 2 页）", lines)
        self.assertEqual(sum(REASON_FIGURES in line for line in lines), 1, lines)

    def _run_with_word_and_inplace_failing(self, word_reasons, inplace_reasons):
        from core.formats.pdf.pdf_babeldoc_check import PageVerdict

        def check(_source, _output, pages, *, target_lang, output_pages=None, kept_layout=True, pictured=None):
            verdicts = {number: PageVerdict(number) for number in pages}
            if 2 in verdicts:
                for reason in (inplace_reasons if kept_layout else word_reasons):
                    verdicts[2].add(reason, f"detail of {reason}")
            return verdicts

        calls: list[tuple[int, int]] = []
        runner, final, client = self._run_task(self._ok_word(calls), sizes=(A4,) * 3, text=(True,) * 3,
                                               out_pages=3, word_check=check)
        record = runner._prepared_files[0].record
        return final, client, record, sorted(record.pages, key=lambda page: page.page_number)

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine: in place cannot write Chinese")
    def test_in_place_worse_than_word_keeps_the_word_page(self):
        # 讲义第 28 页（Mac 真跑）：转 Word 只是上下标压平，原位替换右栏缩到 6 磅、上下标也压平。
        from core.formats.pdf.pdf_babeldoc_check import REASON_SUBSCRIPTS, REASON_TINY
        from core.task_runner import DoneMsg

        final, client, record, pages = self._run_with_word_and_inplace_failing(
            [REASON_SUBSCRIPTS], [REASON_TINY, REASON_SUBSCRIPTS])
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual(len(client.calls), 0)
        self.assertEqual([page.word_status for page in pages], ["done", "done", "done"])
        self.assertFalse(pages[1].inplace_requested)
        self.assertIn("原位替换也没通过检查（字缩得太小、上下标被排成了正文大小）", pages[1].route_note)
        self.assertTrue(pages[1].route_note.endswith("用了问题最少的经 Word 重新排版结果"), pages[1].route_note)
        with fitz.open(record.translated_pdf_path) as out:
            self.assertEqual(len(out), 3)
            self.assertTrue(all("SEGMENT" in page.get_text() for page in out))   # page 2 from the Word PDF too

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine: in place cannot write Chinese")
    def test_in_place_lighter_than_word_stays(self):
        from core.formats.pdf.pdf_babeldoc_check import REASON_FIGURES, REASON_NUMBERS, REASON_SUBSCRIPTS
        from core.task_runner import DoneMsg

        final, _client, record, pages = self._run_with_word_and_inplace_failing(
            [REASON_NUMBERS, REASON_FIGURES], [REASON_SUBSCRIPTS])
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual([page.word_status for page in pages], ["done", "", "done"])
        self.assertEqual(pages[1].inplace_status, "done")
        self.assertTrue(pages[1].route_note.endswith("用了问题最少的原位替换"), pages[1].route_note)
        # 几种方式都没过：要复核，报告写出原因
        self.assertTrue(pages[1].route_review)
        self.assertEqual(record.status, PDF_OUTPUT_STATE_NEEDS_REVIEW)
        from core.formats.pdf.pdf_task_report import record_review_reasons

        self.assertEqual(record_review_reasons(record), [f"第 2 页：{pages[1].route_note}"])
        with fitz.open(record.translated_pdf_path) as out:
            self.assertNotIn("SEGMENT", out[1].get_text())

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine: in place cannot write Chinese")
    def test_word_issues_of_a_page_not_used_are_not_counted(self):
        # 报价单（12-07）：第 1、2 页一起转 Word，没过检查的那页的待复核条目以前整笔算到别的页上
        from core.formats.pdf.pdf_babeldoc_check import REASON_FIGURES, PageVerdict
        from core.formats.pdf.pdf_word_route import WordRouteResult
        from core.task_runner import DoneMsg

        def word(_runner, _pdf, _work, final_path, _settings, **_kwargs):
            final_path.parent.mkdir(parents=True, exist_ok=True)
            final_path.write_bytes(b"docx")
            return WordRouteResult(ok=True, output_path=str(final_path),
                                   issues=[{"snippet": "on page 2"}, {"snippet": "also page 2"}])

        def check(_source, _output, pages, *, target_lang, output_pages=None, kept_layout=True, pictured=None):
            verdicts = {number: PageVerdict(number) for number in pages}
            if not kept_layout:
                verdicts[2].add(REASON_FIGURES, "graphics ink cells 5000 -> 10")
            return verdicts

        with patch("core.formats.pdf.pdf_word_segments._issue_pages", return_value=[2, 2]):
            runner, final, _client = self._run_task(word, sizes=(A4,) * 3, text=(True,) * 3, out_pages=3,
                                                    word_check=check)
        self.assertIsInstance(final, DoneMsg)
        record = runner._prepared_files[0].record
        self.assertEqual(record.word_issue_count, 0)
        self.assertEqual(record.status, PDF_OUTPUT_STATE_COMPLETED)
        with patch("core.formats.pdf.pdf_word_segments._issue_pages", return_value=[1, None]):
            runner, _final, _client = self._run_task(word, sizes=(A4,) * 3, text=(True,) * 3, out_pages=3,
                                                     word_check=check)
        record = runner._prepared_files[0].record
        self.assertEqual([item["issue_count"] for item in record.word_segments if item["status"] == "done"], [2, 0])
        self.assertEqual(record.status, PDF_OUTPUT_STATE_NEEDS_REVIEW)

    def test_kept_pages_say_why_image_translation_was_not_used(self):
        from core.formats.pdf.pdf_word_guard import REASON_PAGE_GROWTH
        from core.task_runner import DoneMsg

        logs: list[str] = []
        calls: list[tuple[int, int]] = []
        with patch.object(PdfImageTranslationRunner, "_log", lambda _self, _level, text: logs.append(text)):
            runner, final, client = self._run_task(self._ok_word(calls), out_pages=9, image_model="",
                                                   inplace=False)
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual(len(client.calls), 0)
        page = runner._prepared_files[0].record.pages[0]
        self.assertIn(REASON_PAGE_GROWTH, page.kept_reason)
        self.assertIn("图像翻译也用不了（图像翻译模型的名称不能为空）", page.kept_reason)
        self.assertTrue(any("图像翻译也用不了（图像翻译模型的名称不能为空），这几页保留原文" in line
                            for line in logs), logs)

    def test_large_scans_are_scanned_pages(self):
        from core.formats.pdf.pdf_routes import DocumentKind, PageKind
        from core.task_runner import DoneMsg

        def never(*_args, **_kwargs):
            raise AssertionError("not a text page")

        kinds = DocumentKind("scan", [PageKind(1, "scan", True)])
        runner, final, client = self._run_task(never, sizes=(A1,), text=(False,), kinds=kinds)
        self.assertIsInstance(final, DoneMsg)
        self.assertGreaterEqual(len(client.calls), 1)   # 扫描页的首选：整页图像翻译
        self.assertFalse(runner._prepared_files[0].record.pages[0].inplace_requested)

    def test_skipped_large_pages_count_whatever_the_saved_threshold(self):
        from core.task_runner import DoneMsg

        def never(*_args, **_kwargs):
            raise AssertionError("not a text document")

        runner, final, client = self._run_task(never, route="image", sizes=(A3, A3), threshold="A1")
        self.assertEqual(len(client.calls), 0)
        record = runner._prepared_files[0].record
        self.assertEqual(record.skipped_oversize_page_count, 2)
        self.assertIsInstance(final, DoneMsg)
        self.assertFalse(final.file_results[0]["success"])   # nothing was translated


@unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
class InplaceApiGaveUpTests(unittest.TestCase):
    """接口反复失败、放弃的文字：按 CAD 的口径记「未获得译文」并标需复核，
    不能被当成「模型有意保留原文」（数字和编号那一类）而没人复核。"""

    _run = InplaceTaskTests._run

    def _service_hooks(self, fail: set[str]):
        from api.surfaces.pdf import _inplace_hooks
        from core import tm_manager

        calls: list[list[str]] = []

        class Engine:
            engine_name = "openai/fake"

            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                calls.append(list(texts))
                if fail & set(texts):
                    raise ValueError("503 Service Unavailable")
                return {text: LABELS.get(text, text) for text in texts}

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "review_level": "off"})
        settings.rate.pdf_text.batch_items = 10
        settings.rate.pdf_text.concurrency = 1
        for patcher in (
            patch("core.engine_dispatcher.build_role_engine", return_value=Engine()),
            patch("core.engine_dispatcher._backoff_sleep", lambda *args, **kwargs: None),
            patch("core.formats.pdf.ocr_engine.resolve_tesseract", return_value=None),
            patch.object(tm_manager, "DB_PATH", Path(tmp.name) / "tm.db"),
            patch.object(tm_manager, "BACKUPS_DIR", Path(tmp.name) / "backups"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        hooks = _inplace_hooks(settings, ())
        hooks.source_lang = "fr"
        return hooks, calls

    def test_labels_the_api_gave_up_on_are_untranslated_and_need_review(self):
        from core.formats.pdf.pdf_task_report import _inplace_report_lines, _summary_issues

        hooks, calls = self._service_hooks({"Mur coupe feu 1 heure"})
        runner, record, _client = self._run(hooks=hooks, sizes=(A2,), text=(True,))
        page = record.pages[0]

        self.assertEqual(page.inplace_status, "done")
        self.assertEqual(page.inplace_written, 2)
        self.assertEqual(page.inplace_untranslated, 1)
        self.assertEqual(page.inplace_answered, 2)
        # 不算「认不准」，也不算「数字和编号等不需要翻译」
        self.assertEqual(page.inplace_review, 0)
        self.assertEqual(page.inplace_kept, 0)
        self.assertIn("1 处未获得译文，需复核", page.inplace_message)
        self.assertIn({"text": "Mur coupe feu 1 heure", "reason": "未获得译文", "kind": "untranslated"},
                      [{k: item[k] for k in ("text", "reason", "kind") if k in item} for item in page.inplace_review_items])
        # 页面层面再试过一次，仍没有译文才这样记
        self.assertGreaterEqual(sum(texts.count("Mur coupe feu 1 heure") for texts in calls), 2)
        self.assertEqual(record.status, PDF_OUTPUT_STATE_NEEDS_REVIEW)
        snap = runner.pdf_page_snapshot()["files"][0]["pages"][0]
        self.assertEqual(snap["inplace_untranslated"], 1)
        issues = _summary_issues([record])
        self.assertIn(("第 1 页", "1 处未获得译文，已保留原文，需复核"),
                      [(issue["location_label"], issue["problem"]) for issue in issues])
        report = "\n".join(_inplace_report_lines(record))
        self.assertIn("未获得译文 1 处（需复核）", report)
        self.assertIn("未获得译文「Mur coupe feu 1 heure」", report)
        with fitz.open(record.translated_pdf_path) as out:
            text = out[0].get_text()
            self.assertIn("屋面平面图", text)
            self.assertIn("Mur coupe feu 1 heure", text)  # 原文留在图上

    def test_api_giving_up_on_every_label_keeps_the_page_and_says_why(self):
        hooks, _calls = self._service_hooks(set(LABELS))
        _runner, record, _client = self._run(hooks=hooks, sizes=(A2,), text=(True,))
        page = record.pages[0]

        self.assertEqual(page.inplace_status, "kept_original")
        self.assertEqual(page.inplace_untranslated, 3)
        self.assertEqual(page.inplace_message, "识别到 3 处文字，均未替换（未获得译文），这一页保留原样")
        # 送去翻译的每一处都因为请求失败没拿到译文：文件算失败，不拼出一份与原文一样的 PDF
        # （core/nothing_translated，与 CAD、Excel 相同）。
        self.assertEqual(record.status, PDF_OUTPUT_STATE_FAILED)
        self.assertEqual(record.error, (
            "3 条内容的翻译请求全部失败，没有获得任何译文：接口所在的服务暂时不可用，请稍后重试，或在设置里换一条连接。"
            "未生成仅含原文的文件。请稍后重试，或在「设置 → 模型服务」中检查此连接。"
        ))
        self.assertFalse(record.translated_pdf_path)

    def test_memory_hit_on_a_page_whose_requests_all_fail_still_writes_it(self):
        from core.formats.pdf.pdf_task_report import text_requests_all_failed

        hooks, _calls = self._service_hooks(set(LABELS))
        _runner, record, _client = self._run(hooks=hooks, sizes=(A2,), text=(True,))
        page = record.pages[0]
        # 这一页拿到过一条译文（记忆库、术语表或模型），就不是「请求全部失败」：照旧需复核。
        page.inplace_answered = 1
        self.assertEqual(text_requests_all_failed(record), 0)
        page.inplace_answered = 0
        self.assertEqual(text_requests_all_failed(record), 3)


@unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
class InplaceProgressTests(unittest.TestCase):
    """原位替换的页属于「翻译」阶段：进度按识别、翻译返回、写回的真实完成量推进，逐页结果
    写「原位替换中」，运行日志逐批说明。以前它在翻译阶段一开头就记成「已完成」，真正的活
    放在「生成文件」里做：进度条几秒就到 90%，然后几分钟不动、日志一行没有。"""

    _service_hooks = InplaceApiGaveUpTests._service_hooks

    def test_whole_task_whose_requests_all_fail_ends_as_failed(self):
        from core.task_runner_messages import DoneMsg, ErrorMsg

        hooks, _calls = self._service_hooks(set(LABELS))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        source_pdf = root / "drawing.pdf"
        _write_pdf(source_pdf, [A2], with_text=[True])
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": "auto", "review_level": "off"})
        settings.output.use_custom_output_dir = True
        settings.output.custom_output_dir = str(root / "out")
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name="drawing.pdf", size_kb=1.0, page_count=1)],
            settings, source_root=root, image_client=_RecordingImageClient(_png_bytes(2481, 3508)),
            task_logger_enabled=False, inplace_hooks=hooks,
        )
        with patch("core.model_roles.get_key", return_value="secret"), \
                patch("core.formats.pdf.pdf_word_route.word_route_available", return_value=True), \
                patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=("", "no office engine in tests")):
            runner._run()
        messages = []
        while not runner._queue.empty():
            messages.append(runner._queue.get_nowait())
        self.assertFalse([m for m in messages if isinstance(m, DoneMsg)])
        errors = [m for m in messages if isinstance(m, ErrorMsg)]
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].message.startswith("3 条内容的翻译请求全部失败"), errors[0].message)
        self.assertFalse(list((root / "out").rglob("*.pdf")))

    def test_whole_task_whose_word_segment_requests_all_fail_ends_as_failed(self):
        # Mac 实测（#315 之后）：PDF 转 Word 的那一段报了「全部失败」，整个任务却显示
        # 「完成但有问题」、提示为空。转 Word 的段和原位替换页一样计入整份文件的判断。
        from docx import Document

        from core.task_runner_messages import DoneMsg, ErrorMsg

        class Refused:
            engine_name = "fake/refused"

            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                raise ValueError("503 Service Unavailable")

        def fake_convert(_pdf_path, docx, **_kwargs):
            doc = Document()
            for text in ("Plan de toiture", "Mur coupe feu 1 heure", "Escalier de secours"):
                doc.add_paragraph(text)
            doc.save(docx)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        source_pdf = root / "notice.pdf"
        _write_pdf(source_pdf, [A4, A4, A4], with_text=[True, True, True])
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": "auto", "review_level": "off"})
        settings.output.use_custom_output_dir = True
        settings.output.custom_output_dir = str(root / "out")
        settings.rate.pdf_text.request_retry = 0
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name="notice.pdf", size_kb=1.0, page_count=3)],
            settings, source_root=root, image_client=_RecordingImageClient(_png_bytes(2481, 3508)),
            task_logger_enabled=False, inplace_hooks=_hooks(),
        )
        with patch("core.model_roles.get_key", return_value="secret"), \
                patch("core.formats.pdf.pdf_word_route.word_route_available", return_value=True), \
                patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=("word", "test")), \
                patch("core.formats.pdf.pdf_word_route.convert_pdf_to_docx", fake_convert), \
                patch("core.word_task_runner.build_engine", return_value=Refused()), \
                patch("core.word_task_runner.check_translation_api_config") as check, \
                patch("core.word_task_runner.tm_manager.lookup_batch", return_value={}), \
                patch("core.engine_dispatcher._backoff_sleep", lambda *args, **kwargs: None):
            check.return_value.ok = True
            runner._run()
        messages = []
        while not runner._queue.empty():
            messages.append(runner._queue.get_nowait())
        record = runner._prepared_files[0].record
        self.assertEqual(record.word_segments[0]["untranslated"], 3)
        self.assertFalse([m for m in messages if isinstance(m, DoneMsg)])
        errors = [m for m in messages if isinstance(m, ErrorMsg)]
        self.assertEqual(len(errors), 1)
        # 原因与 Word、PPT 同一套判断（拆到单段仍失败的那一次）。
        self.assertEqual(errors[0].message, (
            "3 条内容的翻译请求全部失败，没有获得任何译文：接口所在的服务暂时不可用，请稍后重试，或在设置里换一条连接。"
            "未生成仅含原文的文件。请稍后重试，或在「设置 → 模型服务」中检查此连接。"
        ))
        self.assertEqual(record.error, errors[0].message)
        self.assertFalse(list((root / "out").rglob("*.pdf")))

    def test_whole_task_reports_in_place_work_inside_the_translate_phase(self):
        from core.task_runner_messages import LogMsg, ProgressMsg, StatusMsg

        hooks, _calls = self._service_hooks(set())
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        source_pdf = root / "drawing.pdf"
        _write_pdf(source_pdf, [A4, A1], with_text=[False, True], scan=(0,))
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": "auto", "review_level": "off"})
        settings.output.use_custom_output_dir = True
        settings.output.custom_output_dir = str(root / "out")
        settings.image_model_role.source_role = SOURCE_INDEPENDENT
        settings.image_model_role.cloud_provider = "custom_openai"
        settings.image_model_role.cloud_model = "image-model"
        settings.image_model_role.cloud_base_url = "https://images.example/v1"
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name="drawing.pdf", size_kb=1.0, page_count=2)],
            settings, source_root=root, image_client=_RecordingImageClient(_png_bytes(2481, 3508)),
            task_logger_enabled=False, inplace_hooks=hooks,
        )
        seen: dict[str, object] = {}
        translate = hooks.translate

        def spying_translate(texts, prompt, **extra):
            # 翻译请求发出时：图像页早已返回，原位替换页正在做。
            if "snapshot" not in seen:
                seen["snapshot"] = runner.pdf_page_snapshot()["files"][0]["pages"][1]
            return translate(texts, prompt, **extra)

        hooks.translate = spying_translate
        with patch("core.model_roles.get_key", return_value="secret"), \
                patch("core.formats.pdf.pdf_word_route.word_route_available", return_value=True), \
                patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=("", "no office engine in tests")):
            runner._run()

        messages = []
        while not runner._queue.empty():
            messages.append(runner._queue.get_nowait())
        record = runner._prepared_files[0].record
        self.assertEqual(sorted(record.pages, key=lambda p: p.page_number)[1].inplace_status, "done")

        # 进度：原位替换的页做完以前，「翻译」阶段到不了头，也不会进「生成文件」。
        logs = [m.message for m in messages if isinstance(m, LogMsg)]
        order = [m for m in messages if isinstance(m, (ProgressMsg, LogMsg))]
        writing = next(i for i, m in enumerate(order)
                       if isinstance(m, LogMsg) and "第 2 页：译文已返回" in m.message)
        finished = next(i for i, m in enumerate(order)
                        if isinstance(m, LogMsg) and "第 2 页：已替换" in m.message)
        translate_steps = [m.step_done / m.step_total for m in order[:writing]
                           if isinstance(m, ProgressMsg) and m.phase_index == 2]
        self.assertTrue(translate_steps)
        self.assertLess(max(translate_steps), 1.0)
        self.assertEqual(translate_steps, sorted(translate_steps))  # 只进不退
        # 图像页返回后是一半；原位替换这一页一点一点往上走，不是一下跳满。
        self.assertGreater(len({round(v, 3) for v in translate_steps if 0.5 < v < 1.0}), 1)
        self.assertFalse([m for m in order[:finished] if isinstance(m, ProgressMsg) and m.phase_index >= 3])
        self.assertTrue([m for m in order if isinstance(m, ProgressMsg) and m.phase_index == 2
                         and m.step_done == m.step_total])

        # 进度卡上的计数：原位替换这一页做完以前，既不算「已生成」也不算「原样保留」。
        from core.task_runner_messages import PdfPageRecoveryStatusMsg

        started = next(i for i, m in enumerate(messages)
                       if isinstance(m, LogMsg) and m.message.endswith("第 2 页：原位替换开始。"))
        live = [m for m in messages[:started] if isinstance(m, PdfPageRecoveryStatusMsg)][-1]
        self.assertEqual((live.completed_pages, live.skipped_oversize_page_count), (1, 0))
        final = [m for m in messages if isinstance(m, PdfPageRecoveryStatusMsg)][-1]
        self.assertEqual((final.completed_pages, final.skipped_oversize_page_count), (2, 0))

        # 逐页结果：正在做的这一页是「原位替换中」，不是「按幅面跳过」。
        snap = seen["snapshot"]
        self.assertTrue(snap["inplace_requested"])
        self.assertEqual(snap["inplace_status"], "")
        self.assertTrue(snap["inplace_active"])
        self.assertFalse(runner.pdf_page_snapshot()["files"][0]["pages"][1]["inplace_active"])

        # 日志：每个阶段都有一行，翻译按批说明。
        self.assertIn("[drawing.pdf] 第 2 页：原位替换开始。", logs)
        self.assertTrue([line for line in logs if line.startswith("[drawing.pdf] 第 2 页：读出 ")])
        self.assertTrue([line for line in logs if line.startswith("[drawing.pdf 第 2 页] 开始翻译 3 处内容")])
        self.assertTrue([line for line in logs if line.startswith("[drawing.pdf 第 2 页] 第 1/1 批已返回")])
        self.assertIn("[drawing.pdf] 第 2 页：译文已返回，正在写回原位置并自检。", logs)
        statuses = [m.phase_desc for m in messages if isinstance(m, StatusMsg)]
        self.assertIn("状态：正在原位替换「drawing.pdf」第 2 页的文字…", statuses)

    def test_ocr_tiles_move_the_page_forward(self):
        """识别画成线条的字按块计：块数一出来就有一行日志，进度跟着识别完的块走。"""
        from core.formats.pdf.pdf_image_translation import _InplacePageProgress

        sent: list[float] = []
        lines: list[str] = []

        class Runner:
            _inplace_page_fraction: dict = {}

            def _translation_progress_units(self):
                return 1.0 - 1.0 + self._inplace_page_fraction[("f", 1)]

            def _send_translation_progress(self, units, total_pages):
                sent.append(units / total_pages)

        progress = _InplacePageProgress(Runner(), ("f", 1), total_pages=1,
                                        log=lambda level, message: lines.append(message), batch_label="f 第 1 页")
        progress.report("ocr", 0, 40)
        for done in range(1, 41):
            progress.report("ocr", done, 40)
        progress.report("read", 1, 1, rows=12, seconds=3.2)
        self.assertEqual(lines, ["正在识别画成线条的文字，共 40 块。", "读出 12 处文字，用时 3 秒。"])
        self.assertAlmostEqual(sent[-1], 0.2, places=3)
        self.assertEqual(len(sent), 41)  # 起点，之后每识别完一块一步，没有按时间的估算
        progress.report("write", 0, 2)
        self.assertAlmostEqual(sent[-1], 0.9, places=3)  # 没走模型的页，翻译那一份直接越过
        progress.report("write", 2, 2)
        self.assertAlmostEqual(sent[-1], 1.0, places=3)



@unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
class InplaceStopTests(unittest.TestCase):
    """原位替换做到一半按停止：和图像翻译没轮到的页一样按「已停止」收尾——文件不生成、状态是 stopped，
    没轮到的页算「未开始」，不报成「原位替换没成功」「按幅面跳过」，也不报「完成（需复核）」。"""

    def _run_task(self, on_translate, pages=3):
        from core.file_progress import FileProgressMsg
        from core.task_runner_messages import (
            DoneMsg,
            ErrorMsg,
            LogMsg,
            PdfPageRecoveryStatusMsg,
            StoppedMsg,
        )

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        source_pdf = root / "drawing.pdf"
        _write_pdf(source_pdf, [A2] * pages, with_text=[True] * pages)
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": "auto", "review_level": "off"})
        settings.output.use_custom_output_dir = True
        settings.output.custom_output_dir = str(root / "out")
        runner = None

        def translate(texts, _prompt, **_extra):
            page_number = runner._inplace_active_page[1]
            return on_translate(runner, page_number, texts)

        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name="drawing.pdf", size_kb=1.0, page_count=pages)],
            settings, source_root=root, image_client=_RecordingImageClient(_png_bytes(2481, 3508)),
            task_logger_enabled=False, inplace_hooks=_hooks(translate),
        )
        with patch("core.model_roles.get_key", return_value="secret"), \
                patch("core.formats.pdf.pdf_word_route.word_route_available", return_value=True), \
                patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=("", "no office engine in tests")):
            runner._run()
        messages = []
        while not runner._queue.empty():
            messages.append(runner._queue.get_nowait())
        finals = [m for m in messages if isinstance(m, (DoneMsg, StoppedMsg, ErrorMsg))]
        self.assertEqual(len(finals), 1)
        progress = [m for m in messages if isinstance(m, FileProgressMsg)]
        recovery = [m for m in messages if isinstance(m, PdfPageRecoveryStatusMsg)]
        logs = [m.message for m in messages if isinstance(m, LogMsg)]
        return runner, finals[0], progress[-1], recovery[-1], logs, root

    def _assert_stopped_after(self, done_pages, runner, final, progress, recovery, out, pages=3):
        from core.formats.pdf.pdf_image_translation import PDF_OUTPUT_STATE_STOPPED
        from core.formats.pdf.pdf_task_report import (
            _inplace_report_lines,
            _summary_issues,
            record_review_reasons,
        )
        from core.task_runner_messages import StoppedMsg

        record = runner._prepared_files[0].record
        self.assertIsInstance(final, StoppedMsg)
        self.assertEqual(record.status, PDF_OUTPUT_STATE_STOPPED)
        self.assertFalse(record.translated_pdf_path)
        self.assertFalse(list(out.rglob("*简体中文*.pdf")))  # 和其他路线一样：没翻完的文件不生成
        self.assertEqual(final.files[0]["status"], PDF_OUTPUT_STATE_STOPPED)
        self.assertFalse(final.files[0]["success"])
        self.assertFalse(final.files[0]["untranslated"])  # 不是「没有翻译任何内容」
        self.assertEqual((progress.state, progress.completed, progress.total), ("stopped", done_pages, pages))
        self.assertEqual(final.kpi["generated_page_count"], done_pages)
        self.assertEqual(final.kpi["unstarted_page_count"], pages - done_pages)
        # 没轮到的页：不是「按幅面跳过」「原样保留」，也不是「原位替换没成功」
        self.assertEqual((recovery.completed_pages, recovery.skipped_oversize_page_count), (done_pages, 0))
        self.assertEqual(record.skipped_oversize_page_count, 0)
        statuses = [page.inplace_status for page in sorted(record.pages, key=lambda p: p.page_number)]
        self.assertEqual(statuses, ["done"] * done_pages + [""] * (pages - done_pages))
        self.assertFalse([reason for reason in record_review_reasons(record) if "原位替换没成功" in reason])
        self.assertFalse([issue for issue in _summary_issues([record]) if issue["status"] == "原位替换没成功"])
        self.assertIn(f"  - 第 {pages} 页：未开始", _inplace_report_lines(record))

    def test_cancel_inflight_writers_leaves_uncommitted_pages_for_resume(self):
        previous = {p.pid for p in mp.active_children()}
        workers = set()

        def on_translate(runner, page_number, texts):
            if page_number == 2:
                workers.update(p.pid for p in mp.active_children() if p.pid not in previous)
                runner.stop()
            return {text: LABELS.get(text, text) for text in texts}

        with patch("core.formats.pdf.pdf_inplace_pool.worker_count", return_value=2):
            runner, final, progress, recovery, _logs, out = self._run_task(on_translate)
        self.assertEqual(len(workers), 2)
        self.assertFalse(workers.intersection(p.pid for p in mp.active_children()))
        self._assert_stopped_after(0, runner, final, progress, recovery, out)

    def test_stop_between_pages_ends_as_stopped_and_counts_the_pages_done(self):
        def on_translate(runner, page_number, texts):
            if page_number == 2:
                runner.stop()  # 第 2 页的译文照样回来：第 2 页做完，第 3 页没轮到
            return {text: LABELS.get(text, text) for text in texts}

        runner, final, progress, recovery, _logs, out = self._run_task(on_translate)
        self._assert_stopped_after(2, runner, final, progress, recovery, out)

    def test_page_cut_short_by_the_stop_is_not_adopted(self):
        def on_translate(runner, page_number, texts):
            if page_number == 2:
                runner.stop()
                return {}  # 停止后其余几批不再发：这一页没拿到译文
            return {text: LABELS.get(text, text) for text in texts}

        runner, final, progress, recovery, logs, out = self._run_task(on_translate)
        self._assert_stopped_after(1, runner, final, progress, recovery, out)
        self.assertIn("[drawing.pdf] 第 2 页：任务停止时这一页还没翻完，已按未开始处理，继续上次翻译时重新翻译。", logs)
        self.assertFalse([line for line in logs if "第 2 页：已替换" in line or "第 2 页：识别到" in line])

    def test_stop_after_the_last_page_still_completes(self):
        from core.task_runner_messages import DoneMsg

        def on_translate(runner, page_number, texts):
            if page_number == 3:
                runner.stop()  # 最后一页的译文照样回来：没有内容被截断
            return {text: LABELS.get(text, text) for text in texts}

        runner, final, progress, _recovery, _logs, out = self._run_task(on_translate)
        self.assertIsInstance(final, DoneMsg)
        self.assertEqual(final.stop, {"requested": True, "truncated": False})
        self.assertEqual(progress.state, "generated")
        self.assertTrue(Path(runner._prepared_files[0].record.translated_pdf_path).is_file())
        self.assertTrue(list(out.rglob("*简体中文*.pdf")))


def test_inplace_batch_retries_and_slowdowns_reach_the_report():
    """原位替换这一页的批次重试和降速次数要记进 PDF 报告（以前报告写 0）。"""
    from core.formats.pdf.pdf_image_translation import _InplacePageProgress

    runner = PdfImageTranslationRunner(
        [], AppSettings(), image_client=_RecordingImageClient(_png_bytes(10, 10)), task_logger_enabled=False,
    )

    def translate(texts, prompt, request_callback=None, error_callback=None, stats=None):
        stats.record_transient_retry()
        stats.record_transient_retry()
        stats.record_retry()
        stats.adaptive_concurrency_reductions += 1
        return {text: f"{text}-译" for text in texts}

    progress = _InplacePageProgress(runner, ("f", 1), total_pages=0, log=lambda *_: None, batch_label="f 第 1 页")
    assert progress.wrap_translate(translate)(["Door"], "p") == {"Door": "Door-译"}
    assert runner._text_retry_count == 3
    assert runner._rate_limit_reduction_count == 1

    runner._record_text_batch_counts(2, 1)  # 转 Word 的一段
    assert runner._text_retry_count == 5
    assert runner._rate_limit_reduction_count == 2


def test_inplace_failure_reason_has_no_class_name():
    """「原位替换：…」那句给用户看：只要中文原因，不带 ApiKeyTemporarilyUnavailableError 这种类名。"""
    from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError
    from core.formats.pdf.pdf_vector.classify import needs_another_try, request_error_reason
    from core.translation_core.page_send import translate_with_retry

    def translate(texts, prompt):
        raise ApiKeyTemporarilyUnavailableError("模型服务持续提示繁忙：已降至最低速度，170 秒内仍未恢复。")

    errors: list[str] = []
    assert translate_with_retry(
        ["Door"], "p", translate, errors, needs_another_try=needs_another_try, error_reason=request_error_reason
    ) == ({}, 0)
    assert errors and "Error" not in errors[0] and "模型服务" in errors[0]


def test_word_segment_progress_folds_the_word_phases():
    """转 Word 的正文段：Word 流程每个阶段各自从 0 数起，要按 Word 的阶段权重折成整段的份额。"""
    from core.formats.pdf.pdf_word_route import _word_run_fraction

    assert _word_run_fraction(1, 3, 1, 1) == pytest.approx(0.05)
    assert _word_run_fraction(2, 3, 5, 10) == pytest.approx(0.45)
    assert _word_run_fraction(3, 3, 1, 1) == pytest.approx(1.0)


class SharedDocumentProfileTests(unittest.TestCase):
    """「自动识别场景」：整份文件走同一种方式时沿用开头的说明，混合文件各部分自己写。"""

    def _runner(self, kinds, *, requester=True):
        from core.formats.pdf.pdf_routes import DocumentKind, PageKind

        runner = PdfImageTranslationRunner(
            [], AppSettings(), image_client=_RecordingImageClient(_png_bytes(10, 10)),
            task_logger_enabled=False,
            profile_requester=(lambda lines, log: "电气图纸") if requester else None,
        )
        runner._document_kinds["a.pdf"] = DocumentKind("mixed", [PageKind(i + 1, kind, False)
                                                                 for i, kind in enumerate(kinds)])
        runner._document_contexts["a.pdf"] = "电气图纸"
        return runner

    def test_whole_file_reuses_the_opening_description(self):
        runner = self._runner(["drawing", "drawing", "blank"])
        self.assertEqual(runner._shared_document_profile("a.pdf", [1, 2]), "电气图纸")   # one Word segment
        self.assertIsNone(runner._shared_document_profile("a.pdf", [1]))   # one in-place page of two
        single = self._runner(["drawing", "blank"])
        self.assertEqual(single._shared_document_profile("a.pdf", [1]), "电气图纸")

    def test_mixed_file_asks_again_for_each_part(self):
        runner = self._runner(["text", "scan", "drawing"])
        self.assertIsNone(runner._shared_document_profile("a.pdf", [3]))
        self.assertIsNone(runner._shared_document_profile("a.pdf", [1]))

    def test_switch_off_means_no_description(self):
        runner = self._runner(["drawing"], requester=False)
        self.assertEqual(runner._shared_document_profile("a.pdf", [1]), "")


def test_word_runner_uses_a_given_description_without_asking():
    from core.word_task_runner import WordTaskRunner

    runner = WordTaskRunner([], AppSettings(), document_profile="电气图纸")
    assert runner._preset_profile == "电气图纸"


def test_inplace_writer_budget(monkeypatch):
    from types import SimpleNamespace
    from core.formats.pdf import pdf_inplace_pool as pool

    monkeypatch.setattr(pool.os, "cpu_count", lambda: 16)
    monkeypatch.setattr(pool.psutil, "virtual_memory", lambda: SimpleNamespace(available=16 * 1024**3))
    assert pool.worker_count(5) == 0
    assert pool.worker_count(240) == 4
    monkeypatch.setattr(pool.os, "cpu_count", lambda: 3)
    assert pool.worker_count(240) == 2
    monkeypatch.setattr(pool.psutil, "virtual_memory", lambda: SimpleNamespace(available=2 * 1024**3))
    assert pool.worker_count(240) == 0


def test_crashed_writer_replays_pending_jobs_in_order(monkeypatch):
    from threading import Event
    from core.formats.pdf import pdf_inplace_pool as pool

    monkeypatch.setattr(pool, "worker_count", lambda pages: 2)
    writers = pool.PageWriters(12, Event())
    results = []
    try:
        process, _ = writers.workers[0]
        process.kill()
        process.join(timeout=5)
        writers.submit(str, lambda value, error: results.append((1, value, error)))
        if writers.enabled:
            writers.submit(int, lambda value, error: results.append((2, value, error)))
        writers.drain()
        assert not writers.enabled
        assert results == [(1, "", None)] or results == [(1, "", None), (2, 0, None)]
    finally:
        writers.close()


def test_dead_writer_with_an_open_pipe_is_not_waited_for(monkeypatch):
    """Windows can keep the pipe open after the process is gone; it used to wait 300 seconds."""
    from collections import deque
    from threading import Event
    from types import SimpleNamespace
    from core.formats.pdf import pdf_inplace_pool as pool

    monkeypatch.setattr(pool, "worker_count", lambda pages: 0)
    writers = pool.PageWriters(12, Event())
    parent, child = pool.mp.Pipe()  # nobody reads or closes the other end
    process = SimpleNamespace(is_alive=lambda: False, join=lambda timeout=None: None, close=lambda: None)
    writers.workers, writers.free = [(process, parent)], deque([parent])
    clock = iter(range(1000))
    monkeypatch.setattr(pool, "monotonic", lambda: next(clock))
    results = []
    writers.submit(str, lambda value, error: results.append((value, error)))
    writers.drain()
    child.close()
    assert results == [("", None)] and not writers.enabled
    assert next(clock) < 10


def test_large_job_is_not_sent_to_a_writer_that_died_during_startup(monkeypatch):
    from collections import deque
    from threading import Event
    from types import SimpleNamespace
    from core.formats.pdf import pdf_inplace_pool as pool

    monkeypatch.setattr(pool, "worker_count", lambda pages: 0)
    writers = pool.PageWriters(12, Event())
    parent, child = pool.mp.Pipe()  # nobody reads the other end, so a large send would block
    process = SimpleNamespace(is_alive=lambda: False, join=lambda timeout=None: None, close=lambda: None)
    writers.workers, writers.free, writers.starting = [(process, parent)], deque([parent]), {parent}
    sent, results = [], []
    monkeypatch.setattr(parent, "send", sent.append, raising=False)
    large = "x" * 5_000_000
    writers.submit(large.upper, lambda value, error: results.append((value, error)))
    child.close()
    assert results == [(large.upper(), None)] and not sent and not writers.enabled


def test_result_left_in_the_pipe_by_an_exited_writer_is_used(monkeypatch):
    from collections import deque
    from threading import Event
    from types import SimpleNamespace
    from core.formats.pdf import pdf_inplace_pool as pool

    monkeypatch.setattr(pool, "worker_count", lambda pages: 0)
    writers = pool.PageWriters(12, Event())
    parent, child = pool.mp.Pipe()

    def is_alive() -> bool:
        # The writer sends its result and exits right after the first look at the pipe.
        if not sent:
            sent.append(True)
            child.send("from the writer")
        return False

    sent, redone, results = [], [], []
    process = SimpleNamespace(is_alive=is_alive, join=lambda timeout=None: None, close=lambda: None)
    writers.workers, writers.free = [(process, parent)], deque([parent])
    monkeypatch.setattr(parent, "send", lambda job: None, raising=False)
    writers.submit(lambda: redone.append(True), lambda value, error: results.append((value, error)))
    writers.drain()
    assert (results, redone) == ([("from the writer", None)], [])
    writers.close()
    child.close()


def test_pool_start_failure_uses_serial_path():
    from threading import Event
    from core.formats.pdf import pdf_inplace_pool as pool

    with patch.object(pool.mp, "get_context", side_effect=OSError("spawn failed")):
        writers = pool.PageWriters(12, Event())
    assert not writers.enabled
    writers.close()
