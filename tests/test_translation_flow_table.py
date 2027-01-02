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
from core.internal_switches import (
    CAD_LAYOUT_UNITS,
    CAD_TARGET_LANGUAGE_CHECK,
    FILE_CONTEXT_PACK,
    PAGE_DOCUMENT_TERMS,
    PAGE_KEY_INFO,
    PAGE_REVIEW_CONTEXT,
    env_name,
)
from core.translation_core.hooks import DedupScope
from core.translation_core.registry import REGISTRY, TaskFacts, registered_rule
from core.translation_core.user_flow import (
    COLUMN_KEYS,
    COLUMNS,
    HIDDEN,
    STAGES,
    cell,
    flow_table,
    unlisted_rules,
)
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
            assert set(step.conditions) <= set(COLUMN_KEYS)


def test_full_review_row_is_enabled_for_office_and_files() -> None:
    step = _step("R7.7")
    assert cell(step, _column("excel")) is True
    assert cell(step, _column("word")) is True
    assert cell(step, _column("file")) is True


def test_drawing_qa_has_its_own_switch() -> None:
    step = _step("R5.17")
    for enabled in (False, True):
        with switches(cad_deterministic_qa=enabled):
            for column in COLUMNS:
                assert cell(step, column) is (enabled or column.key != "cad")


def test_switched_row_follows_its_active_switch() -> None:
    file_step = _step("R6.11")
    for enabled in (False, True):
        with switches(task_target_language_check=False, page_target_language_check=False, file_target_language_check=enabled):
            assert [c.key for c in COLUMNS if cell(file_step, c)] == (["file", "pdf_text"] if enabled else [])
    with switches(**{PAGE_KEY_INFO: False}):
        assert cell(_step("R5.12"), _column("pdf_page")) is False
    with switches(**{PAGE_KEY_INFO: True}):
        label = cell(_step("R5.12"), _column("pdf_page"))
        assert (label.zh, label.en, label.fr) == (
            "跳过低置信识别", "Skip uncertain readings", "Ignorer les lectures incertaines"
        )
    step = _step("R6.10")
    with switches(**{CAD_TARGET_LANGUAGE_CHECK: True}):
        assert cell(step, _column("cad")) is True
    with switches(**{CAD_TARGET_LANGUAGE_CHECK: False}):
        assert cell(step, _column("cad")) is False
    pair_step = _step("R1.16")
    with switches(**{CAD_LAYOUT_UNITS: True}):
        assert cell(pair_step, _column("cad")).zh == "原文在上或译文在上"
    with switches(**{CAD_LAYOUT_UNITS: False}):
        assert cell(pair_step, _column("cad")) is False


def test_dedup_cell_for_file_formats_is_whole_batch() -> None:
    step = next(step for stage in STAGES for step in stage.steps if step.name.zh.startswith("复用相同句子"))
    assert cell(step, _column("file")).zh == "整批通过检查的定稿"
    assert cell(step, _column("excel")).zh == "整批文件"


def test_file_context_has_a_separate_conditional_row() -> None:
    step = _step("R3.6")
    assert step is not _step("R3.5")
    for enabled in (False, True):
        with switches(**{FILE_CONTEXT_PACK: enabled}):
            assert [c.key for c in COLUMNS if cell(step, c)] == (["file", "pdf_text"] if enabled else [])
    assert step.conditions["file"].zh == "仅明确分块"
    assert step.conditions["pdf_text"].zh == "仅已定位页"


def test_pdf_text_column_runs_the_file_flow() -> None:
    """PDF 文字页的段落走「按文件」的统一核心：这一列和「PPT、文本、字幕」一样按登记表算。"""
    pdf, files = _column("pdf_text"), _column("file")
    rows = [step for stage in STAGES for step in stage.steps]
    by_name = {step.name.zh: step for step in rows}
    assert cell(_step("R9.1"), pdf) is True  # 整句存记忆库
    assert cell(_step("R2.1"), pdf) is True  # 段内格式（BabelDOC 的 <style>）
    assert cell(by_name["记忆库中已有的整句直接采用"], pdf) is True
    assert cell(by_name["复用相同句子的译文"], pdf).zh == "同一批提取的段落"
    # 登记工序相同。只有明确写了格式差异的格子可以有不同说明。
    for step in rows:
        if step.ids and any(rule.id in step.ids and rule.scope is DedupScope.FILE for rule in REGISTRY):
            if {"pdf_text", "file"} & step.conditions.keys():
                assert bool(cell(step, pdf)) == bool(cell(step, files)), step.name.zh
            else:
                assert cell(step, pdf) == cell(step, files), step.name.zh
    assert flow_table()["note"]["zh"].startswith("PDF 按页选择翻译方式")


def test_format_exceptions_and_labels_stay_in_their_column() -> None:
    # R7.2 只登记给 Word（FORMAT_EXCEPTIONS）；页码统一按页眉页脚标签，Excel 没有这种标签。
    assert cell(_step("R7.2"), _column("word")) is True
    assert cell(_step("R7.2"), _column("excel")) is False
    assert cell(_step("R7.4"), _column("word")) is True
    assert cell(_step("R7.4"), _column("excel")) is False
    # 文件的混语分流还要求模型支持对话。
    only = cell(_step("R1.4"), _column("file"))
    assert not isinstance(only, bool) and only.zh == "仅译文且支持对话"


def test_document_terms_for_files_is_registered_and_drives_the_executor_condition() -> None:
    rule = registered_rule("R7.1", DedupScope.FILE)
    smart = TaskFacts(target_lang="en", source_lang="", mode="", smart=True)
    plain = TaskFacts(target_lang="en", source_lang="", mode="", smart=False)
    assert rule.when.holds(smart)
    assert not rule.when.holds(plain)
    assert cell(_step("R7.1"), _column("file")) is True


def test_page_terms_only_show_for_enabled_smart_pages() -> None:
    rule = registered_rule("R7.1", DedupScope.PAGE)
    with switches(**{PAGE_DOCUMENT_TERMS: False}):
        assert cell(_step("R7.1"), _column("pdf_page")) is False
    with switches(**{PAGE_DOCUMENT_TERMS: True}):
        assert rule.when.holds(TaskFacts("zh", "fr", "", True))
        assert not rule.when.holds(TaskFacts("zh", "fr", "", False))
        value = cell(_step("R7.1"), _column("pdf_page"))
        assert not isinstance(value, bool) and value.zh == "按页，仅可信文字层"
        assert value.en and value.fr
        assert cell(_step("R7.1"), _column("pdf_text")) is True


def test_all_format_cells_in_stage_order() -> None:
    # 每行依次为 Excel、Word、PPT/文本/字幕、CAD、PDF 原位、PDF 重排。
    # + 和 - 对应勾和横线，其他值逐格核对条件。预期独立于登记表和静态配置。
    expected = [
        [
            "+ + 旧版PPT + - -",
            "+ + + + + +",
            "+ + + + + +",
            "+ + + + + +",
            "- - - 原文在上或译文在上 - -",
            "整批文件 整批文件 整批通过检查的定稿 单张图纸内 单页内 同一批提取的段落",
            "+ + + 请模型确认语种前查库 + +",
            "+ + 仅译文且支持对话 - - 仅译文且支持对话",
        ],
        [
            "整批文件 整批文件 按文件 按图纸 按页 按文件或同次提取的段落",
            "+ + + + 按页，仅可信文字层 +",
            "+ + + + 仅词条 +",
            "+ + - - - -",
            "- - - - - -",
            "- - - - + -",
            "- - - - 只在复查时附上 -",
            "- - - - + +",
            "+ + PPT样式、字幕分条 MTEXT格式占位符 - +",
            "- - + 控制码 - 主要是公式",
        ],
        ["+ + + + + +", "- + - - - -"],
        [
            "+ + + + 未解决的原文残留列复核 +",
            "+ + + + + +",
            "+ + + + - +",
            "自动识别原文时 自动识别原文时 - + - -",
            "+ + + + 跳过低置信识别 +",
            "+ + + + + +",
            "+ + + + + +",
            "+ + + + + +",
        ],
        [
            "+ + + + + +",
            "+ + + + - +",
            "- 仅译文时 - - - -",
            "- - - + - -",
            "+ + + - 仅限未经复查的可信文字层译文 +",
            "+ + + + + +",
            "+ + + + + +",
        ],
        ["+ + + - - +", "+ + - - - -", "- + - - - -", "- + - - - -"],
        [
            "+ + + + 仅译文 仅译文",
            "+ + - - - -",
            "+ + + + + +",
            "+ + 检查译文缺失 开启扫描且非双语、非分层 版式页和部分换路页 另查成品页",
            "+ + + + - +",
            "+ + + + + +",
            "+ + + + 复用已保存的译文 +",
        ],
    ]
    with switches(**{FILE_CONTEXT_PACK: False}):
        table = flow_table()
    with switches(**{PAGE_KEY_INFO: False, FILE_CONTEXT_PACK: False}):
        disabled = flow_table()
    changes = [
        (before["name"]["zh"], col["key"])
        for a, b in zip(disabled["stages"], table["stages"], strict=True)
        for before, after in zip(a["steps"], b["steps"], strict=True)
        for col, v, w in zip(table["columns"], before["cells"], after["cells"], strict=True)
        if v != w
    ]
    assert changes == [(_step("R5.12").name.zh, "pdf_page")]
    assert sum(map(len, expected)) == 46
    assert [c["key"] for c in table["columns"]] == ["excel", "word", "file", "cad", "pdf_page", "pdf_text"]
    for stage, rows in zip(table["stages"], expected, strict=True):
        for step, row in zip(stage["steps"], rows, strict=True):
            for value, wanted in zip(step["cells"], row.split(), strict=True):
                if wanted in {"+", "-"}:
                    assert value == {"state": "yes" if wanted == "+" else "no"}, step["name"]
                else:
                    assert value["state"] == "part", step["name"]
                    assert value["text"]["zh"].replace(" ", "") == wanted, step["name"]


def test_all_help_text_is_localized() -> None:
    table = flow_table()
    texts = [table["intro"], table["note"], *(column["label"] for column in table["columns"])]
    for stage in table["stages"]:
        texts.extend([stage["title"], stage["desc"]])
        for step in stage["steps"]:
            texts.append(step["name"])
            texts.extend(value["text"] for value in step["cells"] if value["state"] == "part")
    for localized in texts:
        assert set(localized) == {"zh", "en", "fr"}
        assert all(text.strip() for text in localized.values())
    for lang, phrases in {
        "zh": ("按页", "原位替换", "段落重排", "Word", "重绘", "如有文字清单", "OCR", "保留原页", "仅译文", "双语对照"),
        "en": ("per page", "in-place", "reflow", "Word", "redraws", "any text list", "OCR", "keep the original page", "translation-only", "bilingual"),
        "fr": ("page par page", "sur place", "remise en page", "Word", "redessine", "si elle existe", "OCR", "conserver la page originale", "Traduction seule", "bilingue"),
    }.items():
        assert all(phrase in table["note"][lang] for phrase in phrases)
    review = table["stages"][3]["steps"][1]["name"]
    assert "仍可采用" in review["zh"]
    assert "may still be used" in review["en"]
    assert "peut être retenue" in review["fr"]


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


def test_page_review_context_is_gated_in_flow_table() -> None:
    with switches(**{PAGE_REVIEW_CONTEXT: False}):
        assert cell(_step("R3.2P"), _column("pdf_page")) is False
    with switches(**{PAGE_REVIEW_CONTEXT: True}):
        value = cell(_step("R3.2P"), _column("pdf_page"))
        assert value.zh == "只在复查时附上"


def test_office_language_retry_is_independent_of_file_retry() -> None:
    step = _step("R6.12")
    for office in (False, True):
        for files in (False, True):
            with switches(task_target_language_check=office, file_target_language_check=files, page_target_language_check=False):
                expected = (["excel", "word"] if office else []) + (["file", "pdf_text"] if files else [])
                assert [column.key for column in COLUMNS if cell(step, column)] == expected


def test_page_language_retry_has_its_own_switch() -> None:
    step = _step("R6.13")
    for enabled in (False, True):
        with switches(page_target_language_check=enabled, task_target_language_check=False, file_target_language_check=False):
            assert [c.key for c in COLUMNS if cell(step, c)] == (["pdf_page"] if enabled else [])
            if enabled:
                label = cell(step, _column("pdf_page"))
                assert (label.zh, label.en, label.fr) == (
                    "仅限未经复查的可信文字层译文", "Only unreviewed translations from reliable text layers",
                    "Traductions non vérifiées issues d’une couche de texte fiable uniquement",
                )
