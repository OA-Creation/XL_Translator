from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from api.routes._model_helpers import _image_input_state
from core.formats.pdf.pdf_review import (
    PDF_PAGE_REVIEW_PROMPT,
    OpenAICompatiblePdfReviewClient,
    PdfPageReviewResult,
    PdfReviewIssue,
    PdfReviewModelUnavailableError,
    _extract_json_object,
    _extract_response_text,
    check_pdf_review_connectivity,
    parse_pdf_review_result,
)
from core.image_generation import is_model_unavailable_error
from core.image_input_check import IMAGE_INPUT_NO, IMAGE_INPUT_YES, image_input_verdict, looks_like_no_image_input
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_PDF_REVIEW,
    SOURCE_INDEPENDENT,
    EffectiveModelConfig,
    resolve_effective_model_config,
)
from core.text_transport import classify_http_error
from settings import AppSettings
from tests.image_probe_reader import read_probe_png


class ResponseTextExtractionTests(unittest.TestCase):
    def test_openai_responses_payload_yields_the_text_exactly_once(self) -> None:
        review_json = json.dumps(
            {"pass": True, "blocking_issues": [], "minor_suggestions": [], "summary": "ok"},
            ensure_ascii=False,
        )
        # A faithful Responses API shape: metadata strings everywhere, the
        # model text nested in output[].content[].text, and a top-level
        # "text" field that only holds format options.
        payload = {
            "id": "resp_123",
            "object": "response",
            "model": "gpt-5.4",
            "status": "completed",
            "output": [
                {"type": "reasoning", "id": "rs_1", "summary": []},
                {
                    "type": "message",
                    "id": "msg_1",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": review_json, "annotations": []}
                    ],
                },
            ],
            "text": {"format": {"type": "text"}},
            "usage": {"input_tokens": 10, "output_tokens": 20},
        }

        text = _extract_response_text(payload)
        # The old walker yielded the text twice (preferred key + generic
        # recursion) and mixed in id/role/status strings, so the doubled JSON
        # never parsed and every compliant page was judged unparseable.
        self.assertEqual(text.count('"summary"'), 1)
        self.assertEqual(_extract_json_object(text), json.loads(review_json))

    def test_only_the_message_counts_when_there_is_one(self) -> None:
        """中转站回的思考过程带一长串加密内容（2026-11-01 Mac 实测 ai-pixel），不是回答。"""
        payload = {
            "status": "completed",
            "output": [
                {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "gAAAAB" + "x" * 3000},
                {"type": "message", "content": [{"type": "output_text", "text": "H49T"}]},
            ],
        }
        self.assertEqual(_extract_response_text(payload), "H49T")

    def test_replies_without_a_message_item_are_still_read(self) -> None:
        # 只有 output_text、或者输出项没有 type 的写法，照旧能取到字。
        self.assertEqual(_extract_response_text({"status": "completed", "output_text": "ok"}), "ok")
        self.assertEqual(
            _extract_response_text({"output": [{"content": [{"type": "output_text", "text": "ok"}]}]}),
            "ok",
        )


class PdfReviewTests(unittest.TestCase):
    def test_parse_review_json_keeps_minor_suggestions_non_blocking(self) -> None:
        result = parse_pdf_review_result(
            """
            {
              "pass": true,
              "blocking_issues": [],
              "minor_suggestions": ["术语可进一步统一"],
              "summary": "可采用"
            }
            """
        )

        self.assertTrue(result.passed)
        self.assertEqual(result.minor_suggestions, ["术语可进一步统一"])
        self.assertEqual(result.blocking_issues, [])

    def test_parse_invalid_review_response_fails_closed(self) -> None:
        result = parse_pdf_review_result("模型只说了一句看起来还行")

        self.assertFalse(result.passed)
        self.assertEqual(result.blocking_issues[0].type, "invalid_review_response")

    def test_parse_plain_negative_review_judgement_fails_without_blocking_json(self) -> None:
        result = parse_pdf_review_result("N")

        self.assertFalse(result.passed)
        self.assertEqual(result.blocking_issues[0].type, "review_failed")
        self.assertEqual(result.summary, "审核未通过。")

    def test_review_manifest_shape(self) -> None:
        result = PdfPageReviewResult(
            passed=False,
            blocking_issues=[
                PdfReviewIssue(
                    type="wrong_translation",
                    location="表格右上角",
                    problem="编号标签误译",
                    suggestion="保留为报告号",
                )
            ],
            minor_suggestions=["字体略细"],
            summary="需重新生成",
            raw_text="{...}",
        )

        payload = result.to_manifest()

        self.assertFalse(payload["pass"])
        self.assertEqual(payload["blocking_issues"][0]["location"], "表格右上角")
        self.assertEqual(payload["minor_suggestions"], ["字体略细"])


class PdfReviewPromptTests(unittest.TestCase):
    def test_prompt_judges_whole_meaning_and_marks_expected_adaptations_non_blocking(self) -> None:
        prompt = PDF_PAGE_REVIEW_PROMPT
        lower = prompt.lower()

        self.assertIn("whole-page", lower)
        self.assertIn("whole-cell", lower)
        self.assertIn("not blocking", lower)
        self.assertIn("blocking issues", lower)

        non_blocking_section = lower.split("not blocking", 1)[1].split("blocking issues", 1)[0]
        for expected in (
            "localized date formats",
            "page-number word order",
            "natural professional synonyms",
            "line wraps",
            "taller rows",
            "small position shifts",
        ):
            self.assertIn(expected, non_blocking_section)

    def test_prompt_forbids_shortening_or_dropping_translated_text(self) -> None:
        lower = PDF_PAGE_REVIEW_PROMPT.lower()

        self.assertIn("accuracy", lower)
        self.assertIn("never ask to shorten", lower)
        self.assertIn("drop translated text", lower)

    def test_prompt_lists_blocking_defects_and_allowed_source_exemptions(self) -> None:
        lower = PDF_PAGE_REVIEW_PROMPT.lower()
        blocking_section = lower.split("blocking issues", 1)[1]

        for expected in (
            "untranslated source-language sentences",
            "chinese/english",
            "overprint",
            "seals",
            "riding seals",
            "background watermarks",
            "standard numbers",
            "signatures",
            "numbers",
            "dates",
            "units",
            "lost negation",
            "reversed meaning",
            "missing column",
            "duplicated header",
            "misaligned column",
            "missing block",
        ):
            self.assertIn(expected, blocking_section)

    def test_prompt_preserves_strict_json_contract_keys(self) -> None:
        prompt = PDF_PAGE_REVIEW_PROMPT

        self.assertIn("Return strict JSON only", prompt)
        for key in ("pass", "blocking_issues", "minor_suggestions", "summary"):
            self.assertIn(key, prompt)

        parsed = parse_pdf_review_result(
            json.dumps(
                {
                    "pass": True,
                    "blocking_issues": [],
                    "minor_suggestions": ["Minor line wrap"],
                    "summary": "Usable",
                }
            )
        )
        self.assertTrue(parsed.passed)
        self.assertEqual(parsed.blocking_issues, [])
        self.assertEqual(parsed.minor_suggestions, ["Minor line wrap"])
        self.assertEqual(parsed.summary, "Usable")


if __name__ == "__main__":
    unittest.main(verbosity=2)


def test_parse_review_keeps_plain_string_issues():
    # 反馈 #36：审核模型把逐条问题写成字符串列表，过去会被整串丢掉。
    from core.formats.pdf.pdf_review import parse_pdf_review_result

    result = parse_pdf_review_result(
        '{"pass": false, "summary": "不能使用。", '
        '"blocking_issues": ["表格删掉了 Load 一行", "  ", {"problem": "P0 数值被改"}, 3]}'
    )

    assert result.passed is False
    assert [issue.problem for issue in result.blocking_issues] == [
        "表格删掉了 Load 一行",
        "P0 数值被改",
    ]
    assert result.summary == "不能使用。"


class AnthropicPdfReviewVisionTests(unittest.TestCase):
    def _mock_client(self, handler):
        def _factory(*, timeout: float = 30.0, **_kwargs):
            return httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout)

        return patch("core.system_proxy.http_client", side_effect=_factory)

    def _claude_config(self, *, base_url: str = "", model: str = "claude-sonnet-4-5") -> EffectiveModelConfig:
        return EffectiveModelConfig(
            role=ROLE_PDF_REVIEW,
            label="统一与复核模型",
            capability="vision_text",
            mode="cloud",
            provider="claude",
            model=model,
            base_url=base_url,
            api_key="sk-ant-fake",
        )

    def _claude_settings(self, *, base_url: str = "", model: str = "claude-sonnet-4-5") -> AppSettings:
        settings = AppSettings()
        role = settings.cleaner_model_role
        role.source_role = SOURCE_INDEPENDENT
        role.cloud_provider = "claude"
        role.cloud_model = model
        role.cloud_base_url = base_url
        settings.sync_review_with_cleaner()
        return settings

    def test_claude_read_images_sends_anthropic_messages_request_and_extracts_reply(self) -> None:
        seen: list[tuple[str, dict[str, str], dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), dict(request.headers), json.loads(request.content)))
            return httpx.Response(
                200,
                json={
                    "id": "msg_fake",
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "checking image"},
                        {"type": "text", "text": "AC"},
                        {"type": "text", "text": "D3"},
                    ],
                    "stop_reason": "end_turn",
                },
            )

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "sample.png"
            Image.new("RGB", (8, 8), "white").save(img, format="PNG")
            raw_bytes = img.read_bytes()

            with self._mock_client(handler):
                reply = OpenAICompatiblePdfReviewClient(timeout_seconds=10).read_images(
                    model_config=self._claude_config(base_url=""),
                    instructions="read the code",
                    user_text="what is printed?",
                    images=[img],
                )
                reply_custom = OpenAICompatiblePdfReviewClient(timeout_seconds=10).read_images(
                    model_config=self._claude_config(base_url="https://relay.example"),
                    instructions="read the code",
                    user_text="what is printed?",
                    images=[img],
                )

        self.assertEqual(reply, "ACD3")
        self.assertEqual(reply_custom, "ACD3")
        self.assertEqual(seen[0][0], "https://api.anthropic.com/v1/messages")
        self.assertEqual(seen[1][0], "https://relay.example/v1/messages")

        headers = {k.lower(): v for k, v in seen[0][1].items()}
        self.assertEqual(headers["x-api-key"], "sk-ant-fake")
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertNotIn("authorization", headers)

        body = seen[0][2]
        self.assertEqual(body["model"], "claude-sonnet-4-5")
        self.assertEqual(body["max_tokens"], 4096)
        self.assertEqual(body["system"], "read the code")
        self.assertEqual(body["messages"][0]["role"], "user")
        content = body["messages"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "what is printed?"})
        self.assertEqual(content[1]["type"], "image")
        self.assertEqual(content[1]["source"]["type"], "base64")
        self.assertEqual(content[1]["source"]["media_type"], "image/png")
        self.assertEqual(base64.b64decode(content[1]["source"]["data"]), raw_bytes)

    def test_claude_review_page_parses_json_reply(self) -> None:
        seen_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_bodies.append(json.loads(request.content))
            answer = json.dumps({"pass": True, "blocking_issues": [], "minor_suggestions": [], "summary": "ok"})
            return httpx.Response(
                200,
                json={"type": "message", "role": "assistant", "content": [{"type": "text", "text": answer}]},
            )

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.png"
            out = Path(tmp) / "out.png"
            Image.new("RGB", (8, 8), "white").save(src, format="PNG")
            Image.new("RGB", (8, 8), "gray").save(out, format="PNG")
            with self._mock_client(handler):
                result = OpenAICompatiblePdfReviewClient(timeout_seconds=10).review_page(
                    source_image_path=src,
                    translated_image_path=out,
                    target_language="French",
                    model_config=self._claude_config(),
                )

        self.assertTrue(result.passed)
        content = seen_bodies[0]["messages"][0]["content"]
        self.assertEqual([part["type"] for part in content], ["text", "image", "image"])

    def test_claude_image_probe_returns_yes_and_updates_image_input_state(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            img_b64 = body["messages"][0]["content"][1]["source"]["data"]
            code = read_probe_png(base64.b64decode(img_b64))
            return httpx.Response(
                200,
                json={"type": "message", "role": "assistant", "content": [{"type": "text", "text": code}]},
            )

        settings = self._claude_settings()
        with patch("core.model_roles.get_key", return_value="sk-ant-fake"), self._mock_client(handler):
            result = check_pdf_review_connectivity(settings, max_attempts=1)
            config = resolve_effective_model_config(settings, ROLE_CLEANER, check_capability=False)

        self.assertTrue(result.ok, result.message)
        self.assertEqual(image_input_verdict(settings, config), IMAGE_INPUT_YES)
        self.assertEqual(_image_input_state(settings, ROLE_CLEANER, config), IMAGE_INPUT_YES)

    def test_claude_401_auth_error_is_not_classified_as_no_image(self) -> None:
        error_body = {
            "type": "error",
            "error": {"type": "authentication_error", "message": "invalid x-api-key"},
        }

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json=error_body)

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "sample.png"
            Image.new("RGB", (8, 8), "white").save(img, format="PNG")
            with self._mock_client(handler):
                with self.assertRaises(PdfReviewModelUnavailableError) as caught:
                    OpenAICompatiblePdfReviewClient(timeout_seconds=10).read_images(
                        model_config=self._claude_config(),
                        instructions="sys",
                        user_text="hi",
                        images=[img],
                    )

        self.assertIsInstance(caught.exception.__cause__, httpx.HTTPStatusError)
        cause = caught.exception.__cause__
        assert isinstance(cause, httpx.HTTPStatusError)
        self.assertFalse(looks_like_no_image_input(caught.exception))
        self.assertFalse(looks_like_no_image_input(cause))
        self.assertEqual(classify_http_error(cause), ("credential", ""))
        self.assertTrue(is_model_unavailable_error(cause))

        settings = self._claude_settings()
        with patch("core.model_roles.get_key", return_value="sk-ant-fake"), self._mock_client(handler):
            probe_result = check_pdf_review_connectivity(settings, max_attempts=1)
        self.assertFalse(probe_result.ok)
        self.assertEqual(probe_result.status, "failed")
        self.assertEqual(settings.image_input_checks, {})

    def test_claude_400_image_not_supported_is_classified_as_no_image(self) -> None:
        error_body = {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "This model does not support image input.",
            },
        }

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json=error_body)

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "sample.png"
            Image.new("RGB", (8, 8), "white").save(img, format="PNG")
            with self._mock_client(handler):
                with self.assertRaises(PdfReviewModelUnavailableError) as caught:
                    OpenAICompatiblePdfReviewClient(timeout_seconds=10).read_images(
                        model_config=self._claude_config(),
                        instructions="sys",
                        user_text="hi",
                        images=[img],
                    )

        self.assertIsInstance(caught.exception.__cause__, httpx.HTTPStatusError)
        self.assertTrue(looks_like_no_image_input(caught.exception))

        settings = self._claude_settings()
        with patch("core.model_roles.get_key", return_value="sk-ant-fake"), self._mock_client(handler):
            probe_result = check_pdf_review_connectivity(settings, max_attempts=1)
            config = resolve_effective_model_config(settings, ROLE_CLEANER, check_capability=False)
        self.assertFalse(probe_result.ok)
        self.assertEqual(probe_result.status, "no_image_input")
        self.assertEqual(image_input_verdict(settings, config), IMAGE_INPUT_NO)
        self.assertEqual(_image_input_state(settings, ROLE_CLEANER, config), IMAGE_INPUT_NO)

    def test_openai_path_still_sends_bearer_and_responses_payload(self) -> None:
        seen: list[tuple[str, dict[str, str], dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), dict(request.headers), json.loads(request.content)))
            return httpx.Response(200, json={"status": "completed", "output_text": "WXYZ"})

        openai_cfg = EffectiveModelConfig(
            role=ROLE_PDF_REVIEW,
            label="统一与复核模型",
            capability="vision_text",
            mode="cloud",
            provider="openai",
            model="gpt-4o",
            base_url="https://api.openai.com/v1",
            api_key="sk-openai-fake",
        )
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "sample.png"
            Image.new("RGB", (8, 8), "white").save(img, format="PNG")
            with self._mock_client(handler):
                reply = OpenAICompatiblePdfReviewClient(timeout_seconds=10).read_images(
                    model_config=openai_cfg,
                    instructions="sys",
                    user_text="hi",
                    images=[img],
                )

        self.assertEqual(reply, "WXYZ")
        self.assertEqual(seen[0][0], "https://api.openai.com/v1/responses")
        headers = {k.lower(): v for k, v in seen[0][1].items()}
        self.assertEqual(headers["authorization"], "Bearer sk-openai-fake")
        self.assertNotIn("x-api-key", headers)
        self.assertNotIn("anthropic-version", headers)
        self.assertEqual(seen[0][2]["instructions"], "sys")
