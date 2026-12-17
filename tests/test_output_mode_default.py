"""「译文存放」默认直接放回源文件夹（v43，maple 2026-12-13）。

改前：Excel / Word / PDF / CAD / 扩展各页默认「单独的翻译文件夹」。
改后：各页默认「直接放回源文件夹」，按钮也排在最左。

老设置文件：v42 及以前每次保存都把整份设置写进文件，分不出「没动过默认值」和「特意选了单独的翻译
文件夹」。照 v30 主题、v33 场景那两次改默认的做法，还停在旧默认值上的那一节升级时改成放回源文件夹；
开着「指定位置」（自定义输出目录）的那一节是特意配过单独翻译文件夹的，保留不动。升级后用户再选回
单独的翻译文件夹，以后不会再被改。

放回源文件夹时，译文另起带语言后缀的新文件名；再翻一次、碰巧同名时另起名字，源文件和已有文件都不会
被覆盖。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

import settings as settings_module
from config import DEFAULT_OUTPUT_MODE, SETTINGS_SCHEMA_VERSION
from core.adapter_runner import AdapterTaskRunner, MODE_BILINGUAL, MODE_TRANSLATION_ONLY
from core.file_scanner import FileItem
from core.surface_settings import surface_output_mode
from core.task_runner import TaskRunner
from settings import AppSettings, ExtensionSettings
from settings_migrations import _migrate_output_mode_default
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_excel_resume import (
    _fake_translate,
    _make_xlsx,
    _pipeline_patches,
    _run_and_get_done,
    _settings,
)

_SECTIONS = ("output", "excel_output", "word_output", "pdf_output", "cad_output")


class DefaultIsSourceFolderTests(unittest.TestCase):
    def test_every_page_defaults_to_the_source_folder(self) -> None:
        self.assertEqual(DEFAULT_OUTPUT_MODE, "source_folder")
        fresh = AppSettings()
        for section in _SECTIONS:
            with self.subTest(section=section):
                self.assertEqual(getattr(fresh, section).output_mode, "source_folder")
        self.assertEqual(ExtensionSettings().output_mode, "source_folder")

    def test_surface_output_mode_reads_each_pages_own_section(self) -> None:
        settings = AppSettings()
        settings.word_output.output_mode = "task_folder"
        settings.extensions["srt"] = ExtensionSettings(output_mode="task_folder")
        self.assertEqual(surface_output_mode(settings, "excel"), "source_folder")
        self.assertEqual(surface_output_mode(settings, "word"), "task_folder")
        self.assertEqual(surface_output_mode(settings, "pdf"), "source_folder")
        self.assertEqual(surface_output_mode(settings, "cad"), "source_folder")
        self.assertEqual(surface_output_mode(settings, "ext:srt"), "task_folder")
        # 没存过的扩展类型照默认值。
        self.assertEqual(surface_output_mode(settings, "ext:vtt"), "source_folder")


class OutputModeMigrationTests(unittest.TestCase):
    def test_old_default_moves_custom_folder_and_explicit_choices_stay(self) -> None:
        payload = {
            "settings_version": 42,
            "output": {"output_mode": "task_folder", "use_custom_output_dir": False},
            # 没写 output_mode 的旧节：当时的默认就是单独的翻译文件夹。
            "excel_output": {"use_custom_output_dir": False},
            # 开着「指定位置」：特意配过单独的翻译文件夹，保留。
            "word_output": {"output_mode": "task_folder", "use_custom_output_dir": True, "custom_output_dir": "/x"},
            "pdf_output": {"output_mode": "source_folder"},
            "cad_output": {"output_mode": "task_folder"},
            "extensions": {
                "srt": {"output_mode": "task_folder"},
                "vtt": {"output_mode": "task_folder", "use_custom_output_dir": True},
            },
        }
        migrated = _migrate_output_mode_default(payload, 42)
        self.assertEqual(migrated["output"]["output_mode"], "source_folder")
        self.assertEqual(migrated["excel_output"]["output_mode"], "source_folder")
        self.assertEqual(migrated["word_output"]["output_mode"], "task_folder")
        self.assertEqual(migrated["word_output"]["custom_output_dir"], "/x")
        self.assertEqual(migrated["pdf_output"]["output_mode"], "source_folder")
        self.assertEqual(migrated["cad_output"]["output_mode"], "source_folder")
        self.assertEqual(migrated["extensions"]["srt"]["output_mode"], "source_folder")
        self.assertEqual(migrated["extensions"]["vtt"]["output_mode"], "task_folder")
        # 不改调用方手里的原字典。
        self.assertEqual(payload["output"]["output_mode"], "task_folder")

    def test_custom_folder_saved_before_output_mode_existed_keeps_its_folder(self) -> None:
        # 早于 output_mode 这个字段存的文件：只有「指定位置」，没有 output_mode。
        payload = {
            "settings_version": 40,
            "word_output": {"use_custom_output_dir": True, "custom_output_dir": "/x"},
            "extensions": {"srt": {"use_custom_output_dir": True, "custom_output_dir": "/y"}},
        }
        migrated = _migrate_output_mode_default(payload, 40)
        self.assertEqual(migrated["word_output"]["output_mode"], "task_folder")
        self.assertEqual(migrated["extensions"]["srt"]["output_mode"], "task_folder")
        settings = AppSettings.model_validate(migrated)
        self.assertEqual(settings.word_output.output_mode, "task_folder")
        self.assertEqual(settings.word_output.custom_output_dir, "/x")

    def test_pages_without_output_settings_count_as_task_folder(self) -> None:
        self.assertEqual(surface_output_mode(AppSettings(), "tm_clean"), "task_folder")

    def test_a_choice_made_after_the_upgrade_is_never_migrated_again(self) -> None:
        payload = {"settings_version": 43, "excel_output": {"output_mode": "task_folder"}}
        self.assertIs(_migrate_output_mode_default(payload, 43), payload)


class OutputModeUpgradeFileTests(IsolatedAppDataTestCase):
    def _write(self, payload: dict) -> None:
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        (self.app_data_dir / "settings.json").write_text(json.dumps(payload), encoding="utf-8")

    def _stored(self) -> dict:
        return json.loads((self.app_data_dir / "settings.json").read_text(encoding="utf-8"))

    def test_new_install_puts_translations_back_into_the_source_folder(self) -> None:
        loaded = settings_module.load_settings()
        for section in _SECTIONS:
            self.assertEqual(getattr(loaded, section).output_mode, "source_folder")

    def test_v42_file_upgrades_once_and_keeps_a_later_pick(self) -> None:
        self._write({
            "settings_version": 42,
            "target_lang": "zh",
            "excel_output": {"output_mode": "task_folder", "use_custom_output_dir": False},
            "word_output": {"output_mode": "task_folder", "use_custom_output_dir": True, "custom_output_dir": "/x"},
        })
        loaded = settings_module.load_settings()
        self.assertEqual(loaded.excel_output.output_mode, "source_folder")
        self.assertEqual(loaded.word_output.output_mode, "task_folder")
        settings_module.save_settings(loaded)
        stored = self._stored()
        self.assertEqual(stored["settings_version"], SETTINGS_SCHEMA_VERSION)
        self.assertEqual(stored["excel_output"]["output_mode"], "source_folder")
        self.assertEqual(stored["word_output"]["output_mode"], "task_folder")

        # 升级前的原文件留了一份。
        backups = list(self.app_data_dir.rglob("settings_v42_before_upgrade*"))
        self.assertTrue(backups, "the v42 file should be backed up before the first upgrade write")

        # 升级以后用户又选回单独的翻译文件夹：之后读写都保持这个选择。
        again = settings_module.load_settings()
        again.excel_output.output_mode = "task_folder"
        settings_module.save_settings(again)
        self.assertEqual(settings_module.load_settings().excel_output.output_mode, "task_folder")
        self.assertEqual(self._stored()["excel_output"]["output_mode"], "task_folder")


class SourceFolderNeverOverwritesTests(unittest.TestCase):
    """放回源文件夹时：源文件不变、译文另起名字，再翻一次也不覆盖上次的译文。"""

    def _run_excel(self, root: Path, sources: list[Path], settings: AppSettings):
        with _pipeline_patches(translate_side_effect=_fake_translate([])):
            runner = TaskRunner(
                [FileItem(path=path, name=path.stem, size_kb=1.0) for path in sources],
                settings,
                source_root=root,
            )
            return _run_and_get_done(runner)

    def test_excel_default_writes_beside_the_source_and_a_rerun_gets_a_new_name(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = _make_xlsx(root / "报告.xlsx", {"A1": "甲"})
            original = source.read_bytes()
            settings = _settings()
            # _settings() 给旧套件钉了单独的翻译文件夹；这里回到 v43 的默认值。
            settings.excel_output.output_mode = AppSettings().excel_output.output_mode
            self.assertEqual(settings.excel_output.output_mode, "source_folder")

            first = self._run_excel(root, [source], settings)
            first_path = Path(first.file_results[0]["output_path"])
            self.assertTrue(first.file_results[0]["success"])
            self.assertEqual(first_path.parent, root)
            self.assertNotEqual(first_path, source)
            self.assertEqual(first_path.name, "报告_英文_双语.xlsx")
            self.assertEqual(source.read_bytes(), original)
            first_bytes = first_path.read_bytes()

            second = self._run_excel(root, [source], settings)
            second_path = Path(second.file_results[0]["output_path"])
            self.assertEqual(second_path.name, "报告_2_英文_双语.xlsx")
            self.assertEqual(first_path.read_bytes(), first_bytes)
            self.assertEqual(source.read_bytes(), original)
            book = load_workbook(second_path)
            try:
                self.assertEqual(book.active["A1"].value, "甲\nT:甲")
            finally:
                book.close()

    def test_excel_translated_name_that_matches_the_source_does_not_overwrite_it(self) -> None:
        # 「仅显示译文」+「翻译文件名」：Report_英文.xlsx 的文件名译出来是 Report，按规则拼回
        # Report_英文.xlsx，正好就是源文件本身——必须另起名字。
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = _make_xlsx(root / "Report_英文.xlsx", {"A1": "甲"})
            original = source.read_bytes()
            settings = _settings()
            settings.excel_output.output_mode = "source_folder"
            settings.excel_output.output_translation_only = True
            settings.excel_output.translate_output_filename = True
            with patch(
                "core.task_runner.translate_names",
                side_effect=lambda _engine, names, *_args, **_kwargs: {name: "Report" for name in names},
            ):
                done = self._run_excel(root, [source], settings)
            output = Path(done.file_results[0]["output_path"])
            self.assertTrue(done.file_results[0]["success"])
            self.assertNotEqual(output.resolve(), source.resolve())
            self.assertEqual(source.read_bytes(), original)


def _bare_adapter_runner(root: Path, files: list[Path], *, mode: str = MODE_BILINGUAL) -> AdapterTaskRunner:
    runner = object.__new__(AdapterTaskRunner)
    runner._files = [FileItem(path=path, name=path.stem, size_kb=1.0) for path in files]
    runner._source_root = root
    runner._layout = None
    runner._output_dir = root
    runner._target_lang = "en"
    runner._mode = mode
    runner._reserved_outputs = set()
    return runner


class AdapterSourceFolderNamesTests(unittest.TestCase):
    def test_existing_files_and_earlier_picks_are_never_reused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "a.srt"
            source.write_text("1\n", encoding="utf-8")
            previous = root / "a_英文_双语.srt"
            previous.write_text("old", encoding="utf-8")
            runner = _bare_adapter_runner(root, [source])
            first = runner._output_path(source)
            self.assertEqual(first.name, "a_2_英文_双语.srt")
            # 同一任务里第二次选（文件还没写出来）也要避开。
            self.assertEqual(runner._output_path(source).name, "a_3_英文_双语.srt")
            self.assertEqual(previous.read_text(encoding="utf-8"), "old")

    def test_translation_only_name_differs_from_the_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "a_英文.srt"
            source.write_text("1\n", encoding="utf-8")
            runner = _bare_adapter_runner(root, [source], mode=MODE_TRANSLATION_ONLY)
            output = runner._output_path(source)
            self.assertNotEqual(output, source)
            self.assertEqual(output.name, "a_英文_英文.srt")


if __name__ == "__main__":
    unittest.main()


class CadResumeInTheSourceFolderTests(unittest.TestCase):
    """CAD 续译：放回源文件夹时译文仍放回源文件夹，不另建 *_resume_* 文件夹。"""

    def _runner(self, root: Path, output_dir: Path, resume_dir: Path):
        from types import SimpleNamespace
        from unittest import mock

        from core import process_artifacts
        from core.formats.cad.cad_translation import CadPipelineOptions
        from core.formats.cad.cad_task_runner import CadTaskRunner

        source = root / "plan.dxf"
        source.write_text("0\nEOF\n", encoding="utf-8")
        with mock.patch.object(process_artifacts, "APP_DATA_DIR", root / "app-data"):
            return CadTaskRunner(
                files=[SimpleNamespace(path=source, name=source.name, format="dxf")],
                source_root=root,
                output_dir=output_dir,
                options=CadPipelineOptions(),
                resume_output_dir=resume_dir,
            )

    def test_resume_into_the_source_folder_stays_there(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = self._runner(root, root, root)
            self.assertEqual(runner._output_dir, root)
            self.assertEqual([p.name for p in root.iterdir() if "_resume_" in p.name], [])

    def test_reused_task_folder_still_gets_its_own_resume_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "results"
            old.mkdir()
            runner = self._runner(root, old, old)
            self.assertNotEqual(runner._output_dir, old)
            self.assertIn("results_resume_", runner._output_dir.name)
