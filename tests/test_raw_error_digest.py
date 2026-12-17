"""任务日志里接口的原话（反馈 #39、#40）。

* 接口报错（503 等）：运行日志那一行在人话后面括上「HTTP 503，接口原文：…」，正文只取前
  200 个字，密钥一类换成 [redacted]；
* 生图接口回了 200 却没有图：带上回的内容的摘要，并说「多半是填了文字模型」——只有一页的
  文件也说（以前要连续两页这样才说）。

全部用假客户端 / httpx 的假传输，不会打到收费 API。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from core.image_generation import (
    IMAGE_MODEL_ADVICE,
    OpenAICompatibleImageGenerationClient,
    looks_like_wrong_image_model,
)
from core.model_roles import ROLE_IMAGE, SOURCE_INDEPENDENT, resolve_effective_model_config
from core.raw_error_digest import (
    BODY_LIMIT,
    ImageResponseWithoutImage,
    raw_error_digest,
    summarize_payload,
    with_raw_digest,
)
from core.task_logger import CONTENT_WITHHELD_MESSAGE, sanitize_task_log_message
from settings import AppSettings

SECRET = "sk-abcdefghijklmnopqrstuvwxyz0123456789"


def _http_error(status: int, body: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://relay.example/v1/chat/completions")
    response = httpx.Response(status, text=body, request=request)
    return httpx.HTTPStatusError(f"Server error '{status}'", request=request, response=response)


class DigestTests(unittest.TestCase):
    def test_status_and_body_start_are_kept_and_secrets_are_not(self) -> None:
        body = (
            '{"error":{"message":"当前分组 default 下对于模型 gpt-x 无可用渠道","type":"new_api_error",'
            f'"key":"{SECRET}"}}' + "x" * 500
        )
        try:
            raise RuntimeError("接口所在的服务暂时不可用") from _http_error(503, body)
        except RuntimeError as wrapped:
            digest = raw_error_digest(wrapped)
        self.assertTrue(digest.startswith("HTTP 503，接口原文："))
        self.assertIn("无可用渠道", digest)
        self.assertNotIn(SECRET, digest)
        self.assertNotIn("abcdefghijklmnop", digest)
        body_part = digest.split("接口原文：", 1)[1]
        self.assertLessEqual(len(body_part), BODY_LIMIT)

    def test_bearer_and_query_keys_are_redacted(self) -> None:
        digest = raw_error_digest(_http_error(401, "bad header Bearer abc.def.ghi; url ?key=AIzaSyShort&x=1"))
        self.assertNotIn("abc.def.ghi", digest)
        self.assertNotIn("AIzaSyShort", digest)
        self.assertIn("HTTP 401", digest)

    def test_the_line_survives_task_log_sanitizing(self) -> None:
        # 正文里有「content: …」：整行不能被当成引用正文换掉，人话和状态码都要留下。
        line = with_raw_digest("接口所在的服务暂时不可用。", _http_error(503, "upstream error, content: none"))
        sanitized = sanitize_task_log_message(f"一批翻译请求未成功：{line}")
        self.assertNotEqual(sanitized, CONTENT_WITHHELD_MESSAGE)
        self.assertIn("HTTP 503", sanitized)
        self.assertIn("接口所在的服务暂时不可用", sanitized)

    def test_errors_without_http_details_leave_the_reason_alone(self) -> None:
        self.assertEqual(raw_error_digest(TimeoutError("read timed out")), "")
        self.assertEqual(with_raw_digest("超时。", TimeoutError("x")), "超时。")
        self.assertEqual(raw_error_digest(None), "")

    def test_payload_summary_shrinks_base64_and_long_text(self) -> None:
        payload = {
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "Je ne peux pas générer " * 20}]},
            ],
            "data": ["A" * 5000],
        }
        summary = summarize_payload(payload)
        self.assertLessEqual(len(summary), BODY_LIMIT)
        self.assertIn("output_text", summary)
        self.assertNotIn("A" * 100, summary)


def _image_settings() -> AppSettings:
    settings = AppSettings(target_lang="zh")
    role = settings.image_model_role
    role.source_role = SOURCE_INDEPENDENT
    role.cloud_provider = "custom_openai"
    role.cloud_model = "gpt-6-luna"  # 文字模型
    role.cloud_base_url = "https://relay.example/v1"
    return settings


class NoImageResponseTests(unittest.TestCase):
    """填了文字模型：/responses 回 200 和一段话，没有图。"""

    def test_the_error_keeps_its_message_and_carries_a_summary(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "id": "resp_1",
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "Voici la traduction…"}]}],
            })

        transport = httpx.MockTransport(handler)
        with tempfile.TemporaryDirectory() as tmp, \
                patch("core.model_roles.get_key", return_value=SECRET), \
                patch("core.image_generation.system_proxy.http_client",
                      side_effect=lambda **kw: httpx.Client(transport=transport, **kw)):
            from PIL import Image

            source = Path(tmp) / "page.png"
            Image.new("RGB", (32, 32), "white").save(source)
            config = resolve_effective_model_config(_image_settings(), ROLE_IMAGE)
            with self.assertRaises(ImageResponseWithoutImage) as raised:
                OpenAICompatibleImageGenerationClient().generate_page(
                    source_image_path=source, target_language="Chinese", model_config=config,
                )
        exc = raised.exception
        self.assertIn("没有返回可用图片", str(exc))
        self.assertTrue(looks_like_wrong_image_model(exc))
        digest = raw_error_digest(exc)
        self.assertIn("HTTP 200", digest)
        self.assertIn("output_text", digest)
        self.assertNotIn(SECRET, digest)


class OnePageRunTests(unittest.TestCase):
    """反馈 #40：一页的文件，两次都拿不到图。以前日志和最终原因里都没有「填了文字模型」那句。"""

    def test_one_page_file_says_it_is_probably_a_text_model(self) -> None:
        from core.formats.pdf.pdf_image_translation import (
            PdfFileItem,
            PdfImageTranslationRunner,
            max_page_generation_attempts,
        )
        from core.formats.pdf.pdf_task_report import _no_usable_translated_pages_error
        from tests.test_pdf_image_translation import _fake_pdfium_module, _run_single_file

        class NoImageClient:
            calls = 0

            def generate_page(self, **_kwargs):
                NoImageClient.calls += 1
                raise ImageResponseWithoutImage(
                    "图像生成接口已响应，但没有返回可用图片。",
                    summary='{"output":[{"type":"message","content":[{"type":"output_text"}]}]}',
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            source.write_bytes(b"%PDF-1.4\n")
            settings = _image_settings()
            settings.pdf.target_lang = "zh"
            settings.pdf.review_enabled = False
            settings.pdf.translation_route = "image"
            lines: list[tuple[str, str]] = []
            with patch.dict(sys.modules, {"pypdfium2": _fake_pdfium_module({"source.pdf": 1})}), \
                    patch("core.model_roles.get_key", return_value="secret"), \
                    patch("core.formats.pdf.pdf_image_translation.save_role_availability"):
                runner = PdfImageTranslationRunner(
                    [PdfFileItem(path=source, name="source", size_kb=1.0, page_count=1)],
                    settings, source_root=root, image_client=NoImageClient(), task_logger_enabled=False,
                )
                original_log = runner._log
                runner._log = lambda level, message, **kw: (lines.append((level, message)), original_log(level, message, **kw))
                record = _run_single_file(
                    runner,
                    output_dir=root / "out",
                    max_attempts=max_page_generation_attempts(1),
                    model_config=resolve_effective_model_config(settings, ROLE_IMAGE),
                    review_model_config=None,
                    total_pages=1,
                )

        self.assertGreaterEqual(NoImageClient.calls, 2)
        failures = [message for level, message in lines if "次生成失败" in message]
        self.assertEqual(len(failures), NoImageClient.calls)
        self.assertTrue(all("HTTP 200，接口返回：" in message for message in failures))
        hints = [message for _level, message in lines if "多半是填了文字模型" in message]
        self.assertEqual(len(hints), 1)
        self.assertIn(IMAGE_MODEL_ADVICE, record.pages[0].error)
        self.assertIn(IMAGE_MODEL_ADVICE, _no_usable_translated_pages_error(record))


if __name__ == "__main__":
    unittest.main()
