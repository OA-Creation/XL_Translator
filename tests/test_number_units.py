"""只有数字和计量单位的文字（「62 MPa」）模型原样还回来是对的：不重翻、不标需复核；短外文词照旧标。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest

from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError
from core.engine_dispatcher import quality_rule_problem
from core.file_scanner import FileItem
from core.number_units import is_kept_measurement, is_measurement
from core.task_runner import TaskRunner
from core.translation_core.rules_text import reject_echoes
from tests.test_excel_resume import _pipeline_patches, _run_and_get_done, _settings


@pytest.mark.parametrize("text", [
    "62 MPa", "1000 kVA", "8 mm", "≤ 20 kV", "12 kg/m³", "0.5 W/(m·K)", "10–20 mm", "380 V / 50 Hz", "3 x 4 m", "Ø 12 mm",
    "25 °C", "25 m2", "120 min", "5 µm",
])
def test_number_with_units(text: str) -> None:
    assert is_measurement(text)


@pytest.mark.parametrize("text", [
    "", "Pump", "kV", "3 pcs", "4 days", "3 rooms", "2 portes", "2 bars", "5 in", "10 CV", "DN 100", "min 5 mm", "62 MPa max",
    "5 mm and 6 mm", "10 t de sable", "12 kg/sac", "5 米", "Q3 2024", "6 h par jour", "1 " * 3000 + "z",
])
def test_words_and_codes_are_not(text: str) -> None:
    assert not is_measurement(text)


@pytest.mark.parametrize(("text", "target", "kept"), [
    ("0.6 MPa", "fr", True), ("0,6 MPa", "fr", True), ("62 MPa", "zh_hant", True), ("62 MPa", "ja", True),
    ("0,6 MPa", "en", False),  # 小数逗号要改成点
    ("0.125 mm", "fr", True), ("10.005 mm", "fr", False),
    ("1.500 kg", "en", False), ("1,000 kVA", "fr", False),  # 千分位还是小数，各国读法相反
    ("62 MPa", "ru", False), ("62 MPa", "", False),  # 俄文写 МПа
])
def test_kept_only_where_the_writing_is_the_same(text: str, target: str, kept: bool) -> None:
    assert is_kept_measurement(text, text, target) is kept
    assert not is_kept_measurement(text, text + "x", target)


@pytest.mark.parametrize(("source_lang", "target"), [("fr", "en"), ("en", "zh"), ("en", "fr")])
def test_shared_checks(source_lang: str, target: str) -> None:
    """公共质量检查，和 PPT、文本、字幕的「原样还回」检查。"""
    def problem(text: str) -> str:
        return quality_rule_problem(text, text, target, source_lang=source_lang)

    assert problem("62 MPa") == ""
    assert problem("Boulon") or problem("Pump")
    job = SimpleNamespace(
        name="a", accepted=set(), echoed=set(), received={"62 MPa": "62 MPa", "3 pcs": "3 pcs"},
        shell=SimpleNamespace(source_lang=source_lang, target_lang=target, languages={}, log=lambda *_args: None),
    )
    reject_echoes(job)
    assert job.echoed == {"3 pcs"}
    assert job.received == {"62 MPa": "62 MPa"}


@pytest.mark.parametrize("failed", [False, True])
def test_excel_marks_the_word_and_the_failed_request_only(tmp_path: Path, failed: bool) -> None:
    book = openpyxl.Workbook()
    for text in ("水泵", "62 MPa", "Pump"):
        book.active.append([text])
    path = tmp_path / "a.xlsx"
    book.save(path)
    runner = TaskRunner([FileItem(path=path, name="a", size_kb=1.0)], _settings(source_lang="zh"), source_root=tmp_path)

    def translate(texts, *_args, stats=None, **_kwargs):
        if failed:
            stats.untranslated_sources.add("62 MPa")
        return {text: "Water pump" if text == "水泵" else text for text in texts}

    with _pipeline_patches(translate_side_effect=translate, preflight_result={}):
        (result,) = _run_and_get_done(runner).file_results
    marked = {item["cell"] for item in result["review_items"] if item.get("severity") != "info"}
    assert marked == ({"A2", "A3"} if failed else {"A3"})


def test_excel_rate_limited_counts_only_what_was_not_answered(tmp_path: Path) -> None:
    book = openpyxl.Workbook()
    for text in ("水泵", "62 MPa", "阀门"):
        book.active.append([text])
    path = tmp_path / "a.xlsx"
    book.save(path)
    runner = TaskRunner([FileItem(path=path, name="a", size_kb=1.0)], _settings(source_lang="zh"), source_root=tmp_path)

    def translate(*_args, **_kwargs):
        error = ApiKeyTemporarilyUnavailableError("接口持续限流")
        error.partial_results = {"水泵": "Water pump", "62 MPa": "62 MPa"}
        raise error

    with _pipeline_patches(translate_side_effect=translate, preflight_result={}):
        done = _run_and_get_done(runner)
    assert [issue["count"] for issue in done.issues if issue.get("type") == "rate_limited_partial"] == [1]
    marked = {item["cell"] for item in done.file_results[0]["review_items"] if item.get("severity") != "info"}
    assert marked == {"A3"}
