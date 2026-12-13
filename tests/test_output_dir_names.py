"""输出文件夹名跟界面语言走，四种语言建的都要认得（maple 2026-12-05）。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from core import output_dir_names
from core.bilingual_writer import build_output_dir
from core.file_scanner import scan_path
from core.output_dir_names import (
    generated_output_dir_timestamp,
    is_generated_output_dir_name,
    output_dir_marker,
)
from core.resume_detection import _glob_output_dirs, _is_valid_preferred_dir


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("zh", "资料_翻译输出_20261205_221500"),
        ("zh-Hant", "资料_翻譯輸出_20261205_221500"),
        ("en", "资料_Translation_20261205_221500"),
        ("fr", "资料_Traduction_20261205_221500"),
        ("xx", "资料_翻译输出_20261205_221500"),
    ],
)
def test_new_folder_name_follows_ui_language(tmp_path: Path, language: str, expected: str) -> None:
    source = tmp_path / "资料"
    source.mkdir()
    with (
        patch.object(output_dir_names, "current_ui_language", return_value=language),
        patch("core.bilingual_writer.datetime", wraps=datetime) as clock,
    ):
        clock.now.return_value = datetime(2026, 12, 5, 22, 15, 0)
        assert build_output_dir(source).name == expected


def test_ui_language_is_read_from_saved_settings(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.json"
    with patch("settings.SETTINGS_PATH", settings_file):
        assert output_dir_names.current_ui_language() == "zh"  # 没有设置文件
        settings_file.write_text(json.dumps({"appearance": {"ui_language": "en"}}), encoding="utf-8")
        assert output_dir_names.current_ui_language() == "en"
        assert output_dir_marker() == "_Translation_"
        settings_file.write_text(json.dumps({"appearance": {"ui_language": "klingon"}}), encoding="utf-8")
        assert output_dir_names.current_ui_language() == "zh"
        settings_file.write_text("{broken", encoding="utf-8")
        assert output_dir_names.current_ui_language() == "zh"


@pytest.mark.parametrize(
    "name",
    [
        "资料_翻译输出_20261205_221500",
        "资料_翻译输出_1",  # 老规则：中文只看有没有这一段
        "资料_翻譯輸出_20261205_221500",
        "Specs_Translation_20261205_221500",
        "Specs_Translation_20261205_221500_2",
        "Plans_Traduction_20261205_221500",
    ],
)
def test_generated_folders_in_any_language_are_recognised(name: str) -> None:
    assert is_generated_output_dir_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "Machine_Translation_notes",  # 用户自己的文件夹，后面没有时间
        "Translation",
        "Traduction_juridique",
        "资料",
    ],
)
def test_user_folders_with_the_same_word_are_not_mistaken(name: str) -> None:
    assert not is_generated_output_dir_name(name)


def test_timestamp_is_read_from_any_language() -> None:
    assert generated_output_dir_timestamp("a_Translation_20261205_221500_3") == "20261205_221500"
    assert generated_output_dir_timestamp("a_翻译输出_20260101_000000") == "20260101_000000"
    assert generated_output_dir_timestamp("a_Translation_notes") is None


def test_resume_finds_old_chinese_and_new_english_folders(tmp_path: Path) -> None:
    old = tmp_path / "报价_翻译输出_20261201_090000"
    new = tmp_path / "报价_Translation_20261205_090000"
    other = tmp_path / "别的_Translation_20261205_090000"
    for folder in (old, new, other):
        folder.mkdir()
    assert sorted(p.name for p in _glob_output_dirs(tmp_path, "报价")) == sorted([old.name, new.name])
    assert _is_valid_preferred_dir(str(new)) == new
    plain = tmp_path / "报价"
    plain.mkdir()
    assert _is_valid_preferred_dir(str(plain)) is None


def test_scanner_skips_english_output_folder(tmp_path: Path) -> None:
    from openpyxl import Workbook

    def save(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        wb = Workbook()
        wb.active["A1"] = "你好"
        wb.save(path)

    save(tmp_path / "src.xlsx")
    save(tmp_path / "src_Translation_20261205_221500" / "src_English.xlsx")
    names = [item.path.name for item in scan_path(tmp_path)]
    assert names == ["src.xlsx"]


def test_english_interface_end_to_end_with_the_echo_engine(tmp_path: Path, monkeypatch, capsys) -> None:
    """真引擎进程 + 假模型：英文界面下翻一个表，输出文件夹叫 …_Translation_…；
    再翻同一个文件夹，上次的英文输出文件夹不会被当成原文再翻一遍。"""
    from openpyxl import Workbook, load_workbook

    from cli.main import main as cli_main
    from tests.fixtures.cli_engine import AppEngine

    app_data = tmp_path / "app-data"
    app_data.mkdir()
    # 看的是单独的翻译文件夹的英文名字：钉住「单独的翻译文件夹」（v43 起默认放回源文件夹）。
    (app_data / "settings.json").write_text(
        json.dumps({
            "settings_version": 43,
            "appearance": {"ui_language": "en"},
            "excel_output": {"output_mode": "task_folder"},
        }),
        encoding="utf-8",
    )
    source_dir = tmp_path / "Bids"
    source_dir.mkdir()
    workbook = Workbook()
    workbook.active["A1"] = "钢筋混凝土"
    workbook.save(source_dir / "清单.xlsx")

    engine = AppEngine(app_data, delay=0.2)
    try:
        monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(app_data))
        for _ in range(2):
            code = cli_main(["translate", str(source_dir), "--to", "fr", "--wait", "--json"])
            body = json.loads(capsys.readouterr().out)
            assert code == 0
            files = body["result"]["files"]
            assert len(files) == 1  # 第二次也只有原来那一个文件
            output = Path(files[0]["output"])
            assert output.parent.name.startswith("Bids_Translation_")
            assert "[fr] 钢筋混凝土" in str(load_workbook(output).active["A1"].value)
    finally:
        engine.close()
