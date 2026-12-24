"""译文放回源文件夹时，接着翻以最新那份译文为底稿（Excel、Word，假模型）。"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import settings as settings_module
from core.output_metadata import read_translation_metadata, write_translation_metadata
from core.resume_detection import pick_source_folder_baseline
from tests.test_resume_existing_translations import (
    CURING,
    DRAWING,
    WELD,
    ExcelResumeTests,
    WordResumeTests,
    _done,
    _ResumeCase,
)

ALL = [DRAWING, WELD, CURING]


class _Cases:
    def setUp(self) -> None:
        super().setUp()
        saved = settings_module.load_settings()
        saved.word_target_lang = "en"
        getattr(saved, f"{self.surface}_output").output_mode = "source_folder"
        settings_module.save_settings(saved)
        self.file = self.source / f"a{self.suffix}"
        self.write(self.file, ALL)

    def _output(self, number: int, lines: list[str], *, source: Path | None = None, target: str = "en") -> Path:
        """第 ``number`` 份译文，生成时间和磁盘时间都按先后隔一分钟。"""
        numbered = "" if number == 1 else f"_{number}"
        path = self.source / f"a{numbered}_英文_双语{self.suffix}"
        self.write(path, lines)
        write_translation_metadata(path, {
            "application": "XL_Translator", "surface": self.surface, "source_name": (source or self.file).name,
            "source_path": str(source or self.file), "target_lang": target,
            "generated_at": f"2026-01-01T00:0{number}:00+00:00",
        })
        stamp = 1767225600 + 60 * number
        os.utime(path, (stamp, stamp))
        return path

    def _pick(self) -> Path | None:
        return pick_source_folder_baseline(self.file, "en", self.surface, source_lang="zh")

    def test_second_resume_continues_the_first_one(self) -> None:
        """第一份差两句，接着翻补齐写成第二份；再接着翻时一句都不用再问。"""
        self._output(1, [_done(DRAWING), WELD, CURING])
        self.engine.verdict = "equivalent"
        second = self._translate(resume_dir=str(self.source))
        self.assertCountEqual(self.engine.sent, [WELD, CURING])
        self._translate(resume_dir=str(self.source))
        self.assertEqual(self.engine.sent, [], second)
        self.assertEqual(self._scan()["summary"]["full"], 1)

    def test_automatic_source_language_scan_and_run_use_the_same_file(self) -> None:
        saved = settings_module.load_settings()
        setattr(saved, f"{self.surface}_source_lang", "auto")
        settings_module.save_settings(saved)
        self.engine.verdict = "equivalent"
        self._output(1, [_done(DRAWING), WELD, CURING])
        newest = self._output(2, [_done(DRAWING), _done(WELD), CURING])
        self.assertEqual(self._scan()["files"][0]["matched_output"], str(newest))
        self._translate(resume_dir=str(self.source), source_lang="auto")
        written = self.source / f"a_3_英文_双语{self.suffix}"
        self.assertIn(newest.name, read_translation_metadata(written)["continued_from"])
        self.assertNotIn(WELD, self.engine.sent)

    def _scan(self) -> dict:
        body = {"surface": self.surface, "path": str(self.file)}
        return self.client.post("/api/sources/scan", json=body).json()["previous_output"]

    def test_the_newest_is_known_by_its_marker_not_its_number(self) -> None:
        self._output(1, ALL)
        newest = self._output(3, [_done(DRAWING), WELD, CURING])
        filled_gap = self._output(2, ALL)
        self.assertEqual(self._pick(), newest)
        stamps = read_translation_metadata(filled_gap)
        write_translation_metadata(filled_gap, {**stamps, "generated_at": "2026-01-01T00:09:00+00:00"})
        self.assertEqual(self._pick(), filled_gap)

    def test_newest_stopped_early_is_continued(self) -> None:
        self._output(1, [_done(text) for text in ALL])
        newest = self._output(2, [_done(DRAWING), WELD, CURING])
        self.assertEqual(self._pick(), newest)

    def test_an_older_one_edited_later_is_kept(self) -> None:
        first = self._output(1, [_done(DRAWING), WELD, CURING])
        self._output(2, [_done(text) for text in ALL])
        os.utime(first)
        self.assertEqual(self._pick(), first)

    def test_edits_missing_from_a_fresh_newer_one_are_kept(self) -> None:
        """第一份手改过（改在第二份之前），第二份是从头翻的：接着翻用手改过的那份；接着它翻出来的就用新的。"""
        first = self._output(1, [_done(DRAWING), WELD, CURING])
        os.utime(first, (1767225690, 1767225690))
        fresh = self._output(2, ALL)
        self.assertEqual(self._pick(), first)
        self.engine.verdict = "equivalent"
        self._translate(resume_dir=str(self.source))
        third = self.source / f"a_3_英文_双语{self.suffix}"
        self.assertEqual(self._pick(), third)
        self._translate(resume_dir=str(self.source))
        fourth = self.source / f"a_4_英文_双语{self.suffix}"
        self.assertEqual(set(read_translation_metadata(fourth)["continued_from"]), {first.name, third.name})
        os.utime(first)
        os.utime(first, (first.stat().st_mtime + 60,) * 2)
        self.assertEqual(self._pick(), first)
        self.assertTrue(fresh.is_file())

    def test_first_written_again_after_the_others_is_the_newest(self) -> None:
        newest = self._output(1, [_done(text) for text in ALL])
        self._output(2, [_done(DRAWING), WELD, CURING])
        write_translation_metadata(newest, {
            **read_translation_metadata(newest), "generated_at": "2026-01-01T00:09:00+00:00",
        })
        os.utime(newest, (1767225600 + 540,) * 2)
        self.assertEqual(self._pick(), newest)

    def test_upper_case_extension(self) -> None:
        upper = self.file.with_suffix(self.suffix.upper())
        self.file.rename(upper)
        self.file = upper
        newest = self._output(2, [_done(DRAWING), WELD, CURING])
        self.assertEqual(self._pick(), newest)

    def test_disk_errors_fall_back_to_the_first(self) -> None:
        first = self._output(1, [_done(DRAWING), WELD, CURING])
        self._output(2, [_done(text) for text in ALL])
        with patch("core.resume_detection.os.listdir", side_effect=PermissionError("读不了")):
            self.assertEqual(self._pick(), first)
        with patch("core.resume_detection._edits_left_out", side_effect=PermissionError("读不了")):
            self.assertEqual(self._pick(), first)

    def test_no_marker_on_the_first_keeps_the_first(self) -> None:
        first = self._output(1, [_done(DRAWING), WELD, CURING])
        self._output(2, [_done(text) for text in ALL])
        with patch("core.resume_detection.read_translation_metadata", side_effect=lambda path: (
            None if Path(path) == first else read_translation_metadata(path)
        )):
            self.assertEqual(self._pick(), first)

    def test_unusable_newer_ones_are_passed_over(self) -> None:
        first = self._output(1, [_done(DRAWING), WELD, CURING])
        self._output(2, [_done(text) for text in ALL], source=self.source / f"a_2{self.suffix}")
        self._output(3, [_done(text) for text in ALL], target="fr")
        self._output(4, [_done(DRAWING)])  # 源文件那时少两句
        self._output(5, ["Only a translation."])
        broken = self._output(6, ALL)
        marker = read_translation_metadata(broken)
        broken.write_bytes(b"broken")
        write_translation_metadata(broken, marker)
        self.assertEqual(self._pick(), first)

    def test_first_deleted_uses_the_one_that_is_left(self) -> None:
        left = self._output(2, [_done(DRAWING), WELD, CURING])
        self.assertEqual(self._pick(), left)
        self.assertEqual(self._scan()["files"][0]["matched_output"], str(left))


class ExcelNewestOutput(_Cases, _ResumeCase):
    __test__ = True
    surface, suffix = "excel", ".xlsx"
    write = ExcelResumeTests.write


class WordNewestOutput(_Cases, _ResumeCase):
    __test__ = True
    surface, suffix = "word", ".docx"
    write = WordResumeTests.write


del ExcelResumeTests, WordResumeTests  # 只借写文件的方法，不在这里再跑一遍
