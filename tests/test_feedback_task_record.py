"""反馈包里预览没列出的部分（task.json 等）不带用户文件里的字；日志照旧能在预览里逐条看到。"""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

from openpyxl import Workbook

from core.feedback import _task_summary, task_log_text
from core.language_registry import build_custom_target_lang_code
from settings import load_settings, save_settings
from tests.test_review_edit import OVERRIDE, ReviewEditHarness

ADDRESS = "https://relay.falcon-client.invalid/v1"


class FeedbackTaskRecordTests(ReviewEditHarness):
    def test_a_real_task_sends_nothing_the_preview_does_not_show(self) -> None:
        settings = load_settings()
        settings.engine.cloud_provider = "custom_openai"
        settings.engine.cloud_base_url = ADDRESS
        save_settings(settings)
        workbook = Workbook()
        workbook.active.title = "法尔肯投标"
        for row in range(1, 9):
            text = f"法尔肯公司底价{row}万元"
            workbook.active.cell(row, 1).value = text
            OVERRIDE[text] = text  # 模型原样还回来：这些格子会进「需复核」
        path = self.root / "表.xlsx"
        workbook.save(path)
        task_id = self._run("excel", path)["task_id"]

        body = {"category": "problem", "description": "x", "task_ids": [task_id]}
        archive = zipfile.ZipFile(io.BytesIO(self.client.post("/api/feedback/package", json=body).content))
        package = "\n".join(archive.read(name).decode("utf-8") for name in archive.namelist()
                            if not name.endswith("log.txt"))  # 日志全文在预览里
        for hidden in ("法尔肯", "底价", "falcon-client"):
            self.assertNotIn(hidden, package)
        # 排查要用的结构、状态和数量还在。
        record = json.loads(archive.read("tasks/1-excel/task.json"))
        self.assertEqual(record["state"], "done")
        self.assertEqual(record["task_snapshot"]["target_lang"], "en")
        result = record["result"]["file_results"][0]
        self.assertEqual(result["review_count"], 8)
        self.assertEqual(result["sheet_name_changes"], 1)
        self.assertEqual(result["review_items"][0], {
            "worksheet": "[5 字]", "cell": "A1", "category": "unresolved", "action": "marked_fill",
        })


def _record(**result: Any) -> dict[str, Any]:
    return {
        "task_id": "t1", "surface": "word", "state": "completed_with_issues",
        "file_progress": {"files": [{"file_id": "a", "name": "投标书.docx"}]},
        "logs": [{"level": "ERROR", "message": "投标书.docx 读取失败：HTTP 429 Too Many Requests"}],
        "result": result,
    }


def test_source_text_in_any_field_is_left_out() -> None:
    secret = "Falcon 底价"
    record = _record(
        review={"items": [{
            "file": "投标书.docx", "snippet": secret, "before": secret, "column_header": secret, "title": "Falcon",
            "cell": f"图表「{secret}」", "detail": "原文人名 FALCON 只有拼音", "candidates": [secret], "some_new_field": "Falcon",
            "issue": f"译文未通过自动检查，复查也未确认，已保留原文：译文缺少原文中的数字（{secret}）",
            "problem": "日期与原文不符：原文为 Falcon 1987-08-04", "location": "body.paragraph[3]",
        }]},
        # 模型写的复查意见、没补译成的片段：不一定有引号，引号也不止一种。
        issues=[{"reason": "review_draft", "count": 1, "sources": [
            {"reason": "公司名写错；[漏译] 原文「Falcon」，建议：法尔肯公司底价五万元"},
            {"reason": "译文缺少数字（复查：标题（封面）漏了法尔肯公司）"},
            {"error": "译文中未翻译的原文：«法尔肯公司»"}, {"problem": "页眉里的'法尔肯公司'没有翻译"},
        ]}],
        recovery={"Falcon": 1, "法尔肯": {"count": 2}},
    )
    summary = _task_summary(record)
    text = json.dumps(summary, ensure_ascii=False)
    for hidden in ("falcon", "法尔肯", "底价", "1987", "投标书"):
        assert hidden not in text.lower()
    item = summary["result"]["review"]["items"][0]
    assert item["file"] == "文件1.docx"
    assert item["location"] == "body.paragraph[3]"
    assert item["snippet"] == "[9 字]"
    issue = summary["result"]["issues"][0]
    assert (issue["reason"], issue["count"]) == ("review_draft", 1)
    assert issue["sources"][2] == {"error": "[17 字]"}
    assert summary["result"]["recovery"]["[键 2]"] == {"count": 2}


def test_a_single_latin_word_is_not_taken_for_a_code() -> None:
    """一个英文词的原文、译文、形状名、工作表名和代号长得一样。"""
    fields = ("action", "cell", "kind", "location", "reason", "status", "type", "unresolved")
    summary = _task_summary(_record(issues=[{field: "Falcon" for field in fields}]))
    assert summary["result"]["issues"] == [{field: "[6 字]" for field in fields}]


def test_program_states_are_kept_but_a_custom_language_name_is_not() -> None:
    code = build_custom_target_lang_code("Falcon 内部用语")
    record = _record(file_results=[{"status": "completed", "position": {"kind": "slide"}}])
    record["task_snapshot"] = {"target_lang": code, "lang_pair": f"zh-{code}", "source_lang": "zh"}
    summary = _task_summary(record)
    assert summary["result"]["file_results"] == [{"status": "completed", "position": {"kind": "slide"}}]
    assert summary["task_snapshot"] == {"target_lang": "x-custom", "lang_pair": "zh-x-custom", "source_lang": "zh"}


def test_an_error_the_log_already_shows_is_kept_whole() -> None:
    record = _record(error="读取失败：HTTP 429 Too Many Requests", message="读取失败：HTTP 500 Falcon")
    assert "HTTP 429 Too Many Requests" in task_log_text(record)
    result = _task_summary(record)["result"]
    assert result["error"] == "读取失败：HTTP 429 Too Many Requests"
    assert result["message"] == "[20 字]"
