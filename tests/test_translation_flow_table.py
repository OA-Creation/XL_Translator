"""设置「翻译流程」表按登记表生成（整体审查 12-05 第 12 条，core/translation_core/user_flow.py）。

- 登记表里每道工序都要有给用户看的说明（在表的某一行里），或写进 HIDDEN 说明为什么不给看：
  以后在 registry.py 登记新工序，同一个 PR 要在 user_flow.py 加说明，否则这里报红。
- 格子跟着内部开关当前的值走：开关关掉，那一格就变成「没有」。
- 接口 /api/translation-flow 给出三种语言、六列。
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.app import create_app
from core.internal_switches import ALIGN_DOCUMENT_TERMS, DEDUP_ACROSS_FILES, FULL_REVIEW, PDF_REFLOW_CORE, env_name
from core.translation_core.hooks import DedupScope
from core.translation_core.registry import REGISTRY, TaskFacts, registered_rule
from core.translation_core.user_flow import COLUMN_KEYS, COLUMNS, HIDDEN, STAGES, cell, flow_table, unlisted_rules
from tests.app_data_isolation import IsolatedAppDataTestCase


@contextmanager
def switches(**values: bool):
    with patch.dict(os.environ, {env_name(name): "1" if on else "0" for name, on in values.items()}):
        yield


def _step(rule_id: str):
    return next(step for stage in STAGES for step in stage.steps if rule_id in step.ids)


def _column(key: str):
    return next(column for column in COLUMNS if column.key == key)


def test_every_registered_step_has_a_user_facing_line() -> None:
    assert unlisted_rules() == [], "新登记的工序要在 core/translation_core/user_flow.py 写给用户看的说明（或写进 HIDDEN）"
    registered = {rule.id for rule in REGISTRY}
    assert set(HIDDEN) <= registered, "HIDDEN 里不要留已经删掉的编号"
    assert all(reason.strip() for reason in HIDDEN.values())
    for stage in STAGES:
        for step in stage.steps:
            assert set(step.ids) <= registered, f"{step.name.zh}：写了没登记的编号 {set(step.ids) - registered}"
            for text in (step.name.zh, step.name.en, step.name.fr):
                assert text.strip()
            assert set(step.static) <= set(COLUMN_KEYS)
            assert set(step.switched) <= set(COLUMN_KEYS)


def test_full_review_row_follows_its_switch() -> None:
    step = _step("R7.7")
    with switches(**{FULL_REVIEW: True}):
        assert cell(step, _column("excel")) is True
        assert cell(step, _column("word")) is True
    with switches(**{FULL_REVIEW: False}):
        assert cell(step, _column("excel")) is False
        assert cell(step, _column("word")) is False


def test_dedup_cell_for_file_formats_follows_its_switch() -> None:
    step = next(step for stage in STAGES for step in stage.steps if step.name.zh.startswith("相同的句子"))
    with switches(**{DEDUP_ACROSS_FILES: True}):
        assert cell(step, _column("file")).zh == "整批文件"
    with switches(**{DEDUP_ACROSS_FILES: False}):
        assert cell(step, _column("file")).zh == "单个文件内"
    assert cell(step, _column("excel")).zh == "整批文件"


def test_pdf_text_column_follows_the_reflow_core_switch() -> None:
    """PDF 文字页接进「按文件」的统一核心（pdf_reflow_core）后，这一列和「PPT、文本、字幕」一样按登记表算；
    关着时只有段落重排组件自己的几格。"""
    pdf, files = _column("pdf_text"), _column("file")
    rows = [step for stage in STAGES for step in stage.steps]
    by_name = {step.name.zh: step for step in rows}
    with switches(**{PDF_REFLOW_CORE: True}):
        assert cell(_step("R9.1"), pdf) is True  # 整句存记忆库
        assert cell(_step("R2.1"), pdf) is True  # 段内格式（BabelDOC 的 <style>）
        assert cell(by_name["记忆库中已有的整句直接采用"], pdf) is True
        assert cell(by_name["相同的句子只翻译一次，各处译法相同"], pdf).zh == "单个文件内"
        # 走法相同的登记工序，两列一样
        for step in rows:
            if step.ids and any(rule.id in step.ids and rule.scope is DedupScope.FILE for rule in REGISTRY):
                assert cell(step, pdf) == cell(step, files), step.name.zh
        assert flow_table()["note"]["zh"].startswith("PDF 的文字页由「段落重排组件」取出段落")
    with switches(**{PDF_REFLOW_CORE: False}):
        assert cell(_step("R9.1"), pdf) is False
        assert cell(by_name["记忆库中已有的整句直接采用"], pdf) is False
        assert "目前只带补充要求" in flow_table()["note"]["zh"]


def test_format_exceptions_and_labels_stay_in_their_column() -> None:
    # R7.2 只登记给 Word（FORMAT_EXCEPTIONS）；页码统一按页眉页脚标签，Excel 没有这种标签。
    assert cell(_step("R7.2"), _column("word")) is True
    assert cell(_step("R7.2"), _column("excel")) is False
    assert cell(_step("R7.4"), _column("word")) is True
    assert cell(_step("R7.4"), _column("excel")) is False
    # 只在仅译文时做的写成「仅译文时」。
    only = cell(_step("R1.4"), _column("file"))
    assert not isinstance(only, bool) and only.zh == "仅译文时"


def test_document_terms_for_files_is_registered_and_drives_the_executor_condition() -> None:
    rule = registered_rule("R7.1", DedupScope.FILE)
    smart = TaskFacts(target_lang="en", source_lang="", mode="", smart=True)
    plain = TaskFacts(target_lang="en", source_lang="", mode="", smart=False)
    with switches(**{ALIGN_DOCUMENT_TERMS: True}):
        assert rule.when.holds(smart)
        assert not rule.when.holds(plain)
        assert cell(_step("R7.1"), _column("file")) is True
    with switches(**{ALIGN_DOCUMENT_TERMS: False}):
        assert not rule.when.holds(smart)
        assert cell(_step("R7.1"), _column("file")) is False


def test_table_shape() -> None:
    table = flow_table()
    assert [column["key"] for column in table["columns"]] == list(COLUMN_KEYS)
    assert len(table["stages"]) == 7
    for stage in table["stages"]:
        for step in stage["steps"]:
            assert len(step["cells"]) == len(COLUMN_KEYS)
            for value in step["cells"]:
                assert value["state"] in {"yes", "no", "part"}
                if value["state"] == "part":
                    assert set(value["text"]) == {"zh", "en", "fr"}


class TranslationFlowEndpointTests(IsolatedAppDataTestCase):
    def test_endpoint_serves_the_generated_table(self) -> None:
        with TestClient(create_app()) as client:
            response = client.get("/api/translation-flow")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), flow_table())
