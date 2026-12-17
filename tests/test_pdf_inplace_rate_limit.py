"""PDF 原位替换被中转站限流（429）时，和 Excel / Word 一样降速、退避、重发。

以前两处不一样：
* 中转站的 429 正文只有一句中文，限流判断只认英文关键词，第一次 429 就整批放弃；
* 原位替换的文字翻译没接任务的并发调度器，每页各开一个，几页同时跑就成倍地发请求。
中译英一整份 26 秒就「全部失败」（质量尺子 54pdf-off-1）。
"""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from core.api_scheduler import WeightedApiScheduler
from core.text_transport import TextTransportHTTPError
from settings import AppSettings, PdfSettings
from tests._pdf_id_norm import strip_pdf_id


def _relay_429() -> TextTransportHTTPError:
    request = httpx.Request("POST", "https://relay.test/v1/chat/completions")
    response = httpx.Response(
        429, text='{"error":{"message":"当前分组上游负载已饱和，请稍后再试","type":"new_api_error"}}',
        request=request,
    )
    return TextTransportHTTPError("HTTP 429", request=request, response=response, kind="transient")


class _CountingScheduler(WeightedApiScheduler):
    def __init__(self, capacity: int) -> None:
        super().__init__(capacity)
        self.slots = 0

    def slot(self, *args, **kwargs):
        self.slots += 1
        return super().slot(*args, **kwargs)


class PdfInplaceRateLimitTests(unittest.TestCase):
    def _hooks(self, engine, scheduler):
        from api.surfaces.pdf import _inplace_hooks
        from core import tm_manager

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = AppSettings(target_lang="en")
        settings.pdf = PdfSettings.model_validate({"target_lang": "en"})
        settings.rate.pdf_text.batch_items = 10
        settings.rate.pdf_text.concurrency = 4
        for patcher in (
            patch("core.engine_dispatcher.build_role_engine", return_value=engine),
            patch("core.engine_dispatcher._backoff_sleep", lambda *args, **kwargs: None),
            patch("core.api_concurrency_control._interruptible_sleep", lambda *args, **kwargs: None),
            patch("core.formats.pdf.ocr_engine.resolve_tesseract", return_value=None),
            patch.object(tm_manager, "DB_PATH", Path(tmp.name) / "tm.db"),
            patch.object(tm_manager, "BACKUPS_DIR", Path(tmp.name) / "backups"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return _inplace_hooks(settings, (), api_scheduler=scheduler)

    def test_a_relay_429_is_retried_on_the_task_scheduler(self) -> None:
        calls: list[list[str]] = []

        class Engine:
            engine_name = "openai/fake"
            failures = 3

            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                calls.append(list(texts))
                if Engine.failures > 0:
                    Engine.failures -= 1
                    raise _relay_429()
                return {text: f"EN:{text}" for text in texts}

        scheduler = _CountingScheduler(4)
        hooks = self._hooks(Engine(), scheduler)

        result = hooks.translate(["防火墙", "配电箱"], "Translate into English.")

        self.assertEqual(dict(result), {"防火墙": "EN:防火墙", "配电箱": "EN:配电箱"})
        self.assertEqual(len(calls), 4)
        # 走的是任务的调度器（降速对所有页一起生效），不是每页自己新开一个。
        self.assertGreaterEqual(scheduler.slots, 4)
        self.assertLess(scheduler.capacity, 4)


class StripPdfIdTests(unittest.TestCase):
    def test_strips_hex_and_escaped_literal_id_forms(self) -> None:
        prefix = b"%PDF-1.7\ntrailer\n<</Size 9"
        suffix = b"/Root 1 0 R>>\n%%EOF\n"
        expected = prefix + b"/ID[]" + suffix
        samples = (
            # Both halves as <HEX>
            b"/ID[<0D3FEA5A4E5A870F3C3538CADCDC593F><AAAA1111BBBB2222CCCC3333DDDD4444>]",
            # Mixed <HEX> and literal (...) with escaped \) and literal ]
            b"/ID[<4F3AC3BCC3B9C3924318C3801C45C2A3>('\\372S6L>\\313\\321\\262?*\\)I]{\\026)]",
            # Mixed literal (...) and <HEX>
            b"/ID[(@%\\000\\303\\263\\303\\264'<qB.e7UZ)<0C9B69DE816F1EED37C945E7DF0EE281>]",
            # Both halves as literal (...) with escaped (, ), trailing \\, \\\), and newline
            b"/ID[ (a\\(b\\)c\\\\) (x\\\\\\)y]z\\\n\\n) ]",
        )
        for id_entry in samples:
            with self.subTest(id_entry=id_entry):
                self.assertEqual(strip_pdf_id(prefix + id_entry + suffix), expected)


if __name__ == "__main__":
    unittest.main()


try:
    from core.formats.pdf.pdf_vector import find_cjk_font as _find_cjk_font
except Exception:  # noqa: BLE001 - PyMuPDF missing: the whole-page test below is skipped
    def _find_cjk_font():
        return None


@unittest.skipUnless(_find_cjk_font(), "no CJK font on this machine")
class PdfInplaceRateLimitOutputTests(unittest.TestCase):
    """限流只改「怎么等、怎么重发」，不碰译文：中途被 429 几次的整页输出，和一次没被
    限流的逐字节相同（假模型；PDF 的 /ID 和生成时间每次保存都不同，比较前去掉）。"""

    def _output(self, failures: int) -> tuple[bytes, int]:
        from api.surfaces.pdf import _inplace_hooks
        from core import tm_manager
        from tests.test_pdf_inplace import A2, LABELS, InplaceTaskTests

        state = {"left": failures, "calls": 0}

        class Engine:
            engine_name = "openai/fake"

            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                state["calls"] += 1
                if state["left"] > 0:
                    state["left"] -= 1
                    raise _relay_429()
                return {text: LABELS.get(text, text) for text in texts}

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate({"target_lang": "zh"})
        settings.rate.pdf_text.batch_items = 10
        settings.rate.pdf_text.concurrency = 2
        patchers = [
            patch("core.engine_dispatcher.build_role_engine", return_value=Engine()),
            patch("core.engine_dispatcher._backoff_sleep", lambda *args, **kwargs: None),
            patch("core.api_concurrency_control._interruptible_sleep", lambda *args, **kwargs: None),
            patch("core.formats.pdf.ocr_engine.resolve_tesseract", return_value=None),
            patch.object(tm_manager, "DB_PATH", Path(tmp.name) / "tm.db"),
            patch.object(tm_manager, "BACKUPS_DIR", Path(tmp.name) / "backups"),
        ]
        for patcher in patchers:
            patcher.start()
        try:
            hooks = _inplace_hooks(settings, (), api_scheduler=WeightedApiScheduler(2))
            hooks.source_lang = "fr"
            _runner, record, _client = InplaceTaskTests._run(self, hooks=hooks, sizes=(A2,), text=(True,))
            data = Path(record.translated_pdf_path).read_bytes()
        finally:
            for patcher in reversed(patchers):
                patcher.stop()
        page = record.pages[0]
        self.assertEqual(page.inplace_status, "done")
        self.assertEqual(page.inplace_untranslated, 0)
        # 文件标识（/ID）和生成时间每次保存都不同，不算内容。
        data = strip_pdf_id(data)
        data = re.sub(rb"/(CreationDate|ModDate)\s*\(D:[^)]*\)", rb"/\1()", data)
        return data, state["calls"]

    def test_a_page_rate_limited_on_the_way_comes_out_byte_identical(self) -> None:
        clean, clean_calls = self._output(0)
        limited, limited_calls = self._output(3)

        self.assertEqual(limited_calls, clean_calls + 3)
        self.assertEqual(clean, limited)
