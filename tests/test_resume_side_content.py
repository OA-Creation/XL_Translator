"""接着翻时，源文件只换了图片、页眉或批注：说明一句，从当前源文件开始（Excel、Word，假模型）。"""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.drawing.image import Image as SheetImage
from PIL import Image

import settings as settings_module
from core import process_artifacts
from core.language_preflight import TranslationLanguageResult
from core.output_metadata import read_translation_metadata, write_translation_metadata
from core.resume_detection import baseline_missing_source_texts, pick_source_folder_baseline
from core.source_side_content import RECORD_NAME, side_digest
from tests.test_resume_existing_translations import DRAWING, TRANSLATIONS, WELD, _ResumeCase

NOTICE = "图片、页眉或批注等内容有变化"


def _picture(color: str) -> io.BytesIO:
    data = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(data, "PNG")
    data.seek(0)
    return data


def _word(path: Path, *, picture: str = "red", header: str = "第一版", date: str = "2026-01-01", extra: str = "") -> None:
    document = Document()
    for line in (DRAWING, WELD, *([extra] if extra else [])):
        document.add_paragraph(line)
    document.add_picture(_picture(picture))
    paragraph = document.sections[0].header.paragraphs[0]
    paragraph.text = header
    for xml in (
        '<w:fldChar w:fldCharType="begin"/>', "<w:instrText> DATE </w:instrText>",
        '<w:fldChar w:fldCharType="separate"/>', f"<w:t>{date}</w:t>", '<w:fldChar w:fldCharType="end"/>',
    ):
        paragraph._p.append(parse_xml(f"<w:r {nsdecls('w')}>{xml}</w:r>"))
    document.save(path)


def _excel(path: Path, *, picture: str = "red", header: str = "第一版", note: str = "甲", extra: str = "") -> None:
    book = Workbook()
    sheet = book.active
    for line in (DRAWING, WELD, *([extra] if extra else [])):
        sheet.append([line])
    sheet.add_image(SheetImage(_picture(picture)), "D5")
    sheet.oddHeader.center.text = header
    sheet["A1"].comment = Comment(note, "x")
    book.save(path)


class _Cases:
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("config.APP_DATA_DIR", self.app_data_dir))
        self.file = self.source / f"a{self.suffix}"
        self.make(self.file)

    def _scan_status(self, folder: str) -> str:
        from core.resume_detection import detect_previous_output

        found = detect_previous_output(
            self.surface, [{"path": str(self.file)}], [self.source], None, "en", "zh", preferred_dir=folder
        )
        return found["files"][0]["status"]

    def _missing(self, output: Path) -> list[str] | None:
        return baseline_missing_source_texts(
            self.file, output, surface=self.surface, target_lang="en", source_lang="zh"
        )

    def test_each_kind_of_change_is_noticed_and_the_new_content_is_used(self) -> None:
        first = self._output(self._translate())
        folder = str(first.parent)
        self.assertEqual((self._missing(first), self._scan_status(folder)), ([], "full"))
        for change in self.changes:
            with self.subTest(change=change):
                self.make(self.file, **change)
                self.assertEqual(getattr(self._missing(first), "change", ""), NOTICE)
                self.assertEqual(self._scan_status(folder), "diverged")
        self.make(self.file, picture="blue")
        with patch("core.runner_base.BaseTaskRunner._log", autospec=True) as log:
            second = self._output(self._translate(resume_dir=folder))
        self.assertEqual(sum(NOTICE in str(call) for call in log.call_args_list), 1)
        self.assertIn(_picture("blue").getvalue(), _media(second))
        self.assertNotIn(_picture("red").getvalue(), _media(second))
        # 这份记的是新的源文件：再接着翻不再提示。
        self.assertEqual(self._missing(second), [])

    def test_continued_output_keeps_the_record(self) -> None:
        first = self._output(self._translate())
        second = self._output(self._translate(resume_dir=str(first.parent)))
        self.assertEqual(self._missing(second), [])
        self.make(self.file, picture="blue")
        self.assertEqual(getattr(self._missing(second), "change", ""), NOTICE)

    def test_output_without_a_record_behaves_as_before(self) -> None:
        first = self._output(self._translate())
        for directory, _ in process_artifacts.runs(self.surface):
            (directory / RECORD_NAME).unlink()
        self.make(self.file, picture="blue")
        self.assertEqual(self._missing(first), [])
        # 接着没有记录的那份翻，里面仍是旧图片：不能记成新的。
        second = self._output(self._translate(resume_dir=str(first.parent)))
        self.assertFalse(any((d / RECORD_NAME).exists() for d, _ in process_artifacts.runs(self.surface)))
        self.assertEqual(self._missing(second), [])

    def test_automatic_source_language_uses_the_current_file(self) -> None:
        first = self._output(self._translate())
        saved = settings_module.load_settings()
        setattr(saved, f"{self.surface}_source_lang", "auto")
        settings_module.save_settings(saved)
        self.engine.translate_batch_with_sources = lambda texts, target, prompt, source_lang="auto": [
            TranslationLanguageResult(text, TRANSLATIONS.get(text, "Record"), source_lang="zh", target_lang="en")
            for text in texts
        ]
        self.make(self.file, picture="blue")
        second = self._output(self._translate(resume_dir=str(first.parent), source_lang="auto"))
        self.assertIn(_picture("blue").getvalue(), _media(second))

    def test_source_folder_output_does_not_fall_back_to_an_older_one(self) -> None:
        saved = settings_module.load_settings()
        getattr(saved, f"{self.surface}_output").output_mode = "source_folder"
        settings_module.save_settings(saved)
        self._translate()
        for directory, _ in process_artifacts.runs(self.surface):
            oldest = directory / RECORD_NAME
        # 生成时间只记到秒：把第一份的改早，别和第二份同一秒。
        first = self.source / f"a_英文_双语{self.suffix}"
        stamps = read_translation_metadata(first) or {}
        write_translation_metadata(first, {**stamps, "generated_at": "2026-01-01T00:00:00+00:00"})
        os.utime(first, (1767225600, 1767225600))
        self._translate()
        newest = self.source / f"a_2_英文_双语{self.suffix}"
        self.assertTrue(newest.is_file())
        oldest.unlink()
        self.make(self.file, picture="blue")
        picked = pick_source_folder_baseline(self.file, "en", self.surface, source_lang="zh")
        self.assertEqual(picked, newest)


class WordSideContentTests(_Cases, _ResumeCase):
    __test__ = True
    surface, suffix = "word", ".docx"
    make = staticmethod(_word)
    changes = ({"picture": "blue"}, {"header": "第二版"})

    def test_field_results_do_not_count(self) -> None:
        before = side_digest(self.file)
        self.make(self.file, date="2026-02-02")
        self.assertEqual(side_digest(self.file), before)

    def test_both_ways_to_write_a_field_are_the_same(self) -> None:
        found = set()
        for xml in (
            '<w:fldSimple w:instr=" PAGE "><w:r><w:t>1</w:t></w:r></w:fldSimple>',
            '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>PAGE</w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>2</w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r>',
        ):
            document = Document()
            paragraph = document.sections[0].header.paragraphs[0]
            paragraph.add_run("第 ")
            for node in parse_xml(f"<w:p {nsdecls('w')}>{xml}</w:p>"):
                paragraph._p.append(node)
            paragraph.add_run(" 页")
            document.save(self.file)
            found.add(side_digest(self.file))
        self.assertEqual(len(found), 1)


class ExcelSideContentTests(_Cases, _ResumeCase):
    __test__ = True
    surface, suffix = "excel", ".xlsx"
    make = staticmethod(_excel)
    changes = ({"picture": "blue"}, {"header": "第二版"}, {"note": "乙"})

    def test_saving_again_does_not_count(self) -> None:
        before = side_digest(self.file)
        book = load_workbook(self.file)
        book.properties.creator = "someone else"
        book.save(self.file)
        self.assertEqual(side_digest(self.file), before)
        # Excel 自己存的批注部件叫 xl/comments1.xml。
        with zipfile.ZipFile(self.file) as package:
            parts = {name: package.read(name) for name in package.namelist()}
        self.assertIn("xl/comments/comment1.xml", parts)
        with zipfile.ZipFile(self.file, "w") as package:
            for name, data in parts.items():
                package.writestr(name.replace("xl/comments/comment1", "xl/comments1"), data)
        self.assertEqual(side_digest(self.file), before)

    def test_one_damaged_file_does_not_stop_the_others(self) -> None:
        damaged = self.source / "b.xlsx"
        damaged.write_bytes(_damaged(self.file, "xl/worksheets/sheet1.xml"))
        self.assertEqual(side_digest(damaged), "")
        self.assertEqual(self._output(self._translate()).name, "a_英文_双语.xlsx")


def _damaged(path: Path, part: str) -> bytes:
    """目录完好，``part`` 的压缩数据坏了。"""
    data = bytearray(path.read_bytes())
    with zipfile.ZipFile(path) as package:
        info = package.getinfo(part)
    start = info.header_offset + 30 + len(part)
    data[start:start + 20] = b"\xff" * 20
    return bytes(data)


def _media(path: Path) -> list[bytes]:
    with zipfile.ZipFile(path) as package:
        return [package.read(name) for name in package.namelist() if "/media/" in name]


@pytest.mark.parametrize("content", [b"", b"\xd0\xcf\x11\xe0 old format"])
def test_files_that_are_not_packages_have_no_digest(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "a.xls"
    path.write_bytes(content)
    assert side_digest(path) == ""
    assert side_digest(tmp_path / "missing.docx") == ""
