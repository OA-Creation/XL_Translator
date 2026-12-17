from __future__ import annotations

import json
import unittest

from core.formats.pdf.pdf_review import (
    PdfPageReviewResult,
    PdfReviewIssue,
    _extract_json_object,
    _extract_response_text,
    parse_pdf_review_result,
)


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
