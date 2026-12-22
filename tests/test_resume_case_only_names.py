"""输出文件夹不分大小写时，plan 续译不能接到 Plan 的上次译文。

两份文字一样、图片或底色不同时，内容核对看不出接错了，译文里会是另一份的图片。
"""
import os
from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.styles import PatternFill

from core.bilingual_writer import bilingual_output_name
from core.language_registry import get_target_lang_display
from core.resume_detection import (
    baseline_missing_source_texts,
    detect_previous_output,
    match_previous_output,
    match_source_folder_output,
)

SURFACES = [("excel", ".xlsx", ".xls"), ("word", ".docx", ".doc")]


@pytest.fixture(autouse=True)
def any_case_opens(monkeypatch, tmp_path):
    """区分大小写的磁盘上，让 ``is_file`` 也按不分大小写的规则回答。"""
    (tmp_path / "Probe").touch()
    if (tmp_path / "probe").exists():
        return
    is_file = Path.is_file

    def folded(path):
        return is_file(path) or any(
            str(item).casefold() == str(path).casefold() and is_file(item) for item in tmp_path.rglob("*"))

    monkeypatch.setattr(Path, "is_file", folded)


def _output(name: str, *, translation_only: bool = False) -> str:
    label = get_target_lang_display("en", include_optional=True)
    return bilingual_output_name(name, label, translation_only=translation_only)


def _write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


@pytest.mark.parametrize("translation_only", [False, True])
@pytest.mark.parametrize("surface, suffix, _old", SURFACES)
@pytest.mark.parametrize("folder, name, found", [
    ("Site/01.Drawings", "Plan.v1", True),
    ("Site/01.Drawings", "plan.v1", False),
    ("Site/01.Drawings", "Plan.V1", False),
    ("Site/01.drawings", "Plan.v1", False),
    ("site/01.Drawings", "Plan.v1", False),
])
def test_folder_and_file_names_must_match_in_case(
        tmp_path, surface, suffix, _old, folder, name, found, translation_only):
    _write(tmp_path / "Site/01.Drawings" / _output("Plan.v1" + suffix, translation_only=translation_only))
    matched = match_previous_output(tmp_path, folder, name + suffix, "en", surface)
    assert (matched is not None) is found


@pytest.mark.parametrize("surface, suffix, _old", SURFACES)
def test_beside_the_source_the_file_name_must_match_in_case(tmp_path, surface, suffix, _old):
    previous = _write(tmp_path / _output("Plan" + suffix))
    assert match_source_folder_output(tmp_path / ("Plan" + suffix), "en", surface) == previous
    assert match_source_folder_output(tmp_path / ("plan" + suffix), "en", surface) is None


@pytest.mark.parametrize("surface, suffix, old", SURFACES)
@pytest.mark.parametrize("left_uppercase", [False, True])
def test_the_extension_may_differ_in_case(tmp_path, surface, suffix, old, left_uppercase):
    """Plan.XLSX、Plan.XLS 的译文现在写成小写 .xlsx；旧版照抄源文件，留下的是 .XLSX。"""
    _write(tmp_path / _output("Plan" + (suffix.upper() if left_uppercase else suffix)))
    for extension in (suffix, suffix.upper(), old, old.upper()):
        for name, found in (("Plan", True), ("plan", False)):
            source = tmp_path / (name + extension)
            matches = [match_previous_output(tmp_path, None, source.name, "en", surface),
                       match_source_folder_output(source, "en", surface)]
            assert [match is not None for match in matches] == [found, found], source.name


def test_each_of_the_two_finds_its_own_when_both_exist(tmp_path):
    names = ["Plan.xlsx", "plan.xlsx"]
    for name in names:
        _write(tmp_path / _output(name))
    if len([path for path in tmp_path.iterdir() if path.suffix == ".xlsx"]) < 2:
        pytest.skip("这个磁盘不分大小写，放不下两份")
    for name in names:
        assert match_previous_output(tmp_path, None, name, "en", "excel").name == _output(name)


def test_another_unicode_form_still_matches(tmp_path, monkeypatch):
    previous = _write(tmp_path / "Été" / _output("Résumé.xlsx"))
    listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda path: [
        name.replace("é", "e\u0301").replace("É", "E\u0301") for name in listdir(path)])
    assert match_previous_output(tmp_path, "Été", "Résumé.xlsx", "en", "excel") == previous


def test_an_unreadable_folder_only_skips_its_own_level(tmp_path, monkeypatch):
    previous = _write(tmp_path / "Dir" / _output("Plan.xlsx"))
    listdir = os.listdir

    def refuse_root(path):
        if Path(path) == tmp_path:
            raise PermissionError
        return listdir(path)

    monkeypatch.setattr(os, "listdir", refuse_root)
    assert match_previous_output(tmp_path, "Dir", "Plan.xlsx", "en", "excel") == previous
    assert match_previous_output(tmp_path, "Dir", "plan.xlsx", "en", "excel") is None


def _book(path: Path, text: str, color: str) -> Path:
    book = Workbook()
    book.active["A1"] = text
    book.active["B1"].fill = PatternFill("solid", fgColor=color)
    book.save(path)
    return path


@pytest.mark.parametrize("name, status", [("Plan.xlsx", "full"), ("plan.xlsx", "none")])
def test_scanning_offers_only_the_files_own_output(tmp_path, name, status):
    """只有底色不同的两份，内容核对认为可以接着用，所以必须先看名字。"""
    previous = _book(tmp_path / _output("Plan.xlsx"), "平面图\nFloor plan", "00FF00")
    source = _book(tmp_path / name, "平面图", "FF0000")
    assert baseline_missing_source_texts(
        source, previous, surface="excel", target_lang="en", source_lang="zh") == []
    result = detect_previous_output(
        "excel", [{"path": str(source)}], [tmp_path], None, "en", "zh", output_mode="source_folder")
    assert (result["files"][0]["status"] if result else "none") == status
