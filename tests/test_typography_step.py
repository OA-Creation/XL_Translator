"""Q7 排印规则接进各格式流程（core.typography_step）：定稿前按目标语言归一，
记忆库命中的不碰，段内格式版本跟着改，CAD 用普通空格。

统一核心（PPT、文本、字幕、扩展格式）那一路的端到端测试在 tests/test_translation_core.py。
"""
from __future__ import annotations

import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from docx import Document
from openpyxl import load_workbook

from core import typography_step
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.file_scanner import FileItem
from core.formats.pdf.pdf_vector import classify as ct
from core.task_runner import DoneMsg, TaskRunner
from core.word_document import WordFileItem, WordSegment
from core.word_task_runner import WordTaskRunner
from tests import test_phase5_word_contracts as _contracts
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_excel_resume import _make_xlsx, _pipeline_patches, _run_and_get_done, _settings

NBSP = " "
SOURCE = "价格是多少？"
FRENCH = "Quel est le prix?"
FRENCH_FIXED = f"Quel est le prix{NBSP}?"


# ── 公共的一步 ───────────────────────────────────────────────────────────────


class ApplyTests(unittest.TestCase):
    def test_normalizes_and_skips_memory_hits(self) -> None:
        translations = {SOURCE: FRENCH, "名称是什么？": "Quel est le nom?"}
        changed = typography_step.apply(translations, "fr", skip={"名称是什么？"})
        self.assertEqual(changed, [SOURCE])
        self.assertEqual(translations[SOURCE], FRENCH_FIXED)
        self.assertEqual(translations["名称是什么？"], "Quel est le nom?")

    def test_target_without_a_pack_is_left_alone(self) -> None:
        translations = {SOURCE: FRENCH}
        self.assertFalse(typography_step.enabled("th"))
        self.assertEqual(typography_step.apply(translations, "th"), [])
        self.assertEqual(translations[SOURCE], FRENCH)

    def test_marked_version_follows(self) -> None:
        translations = {SOURCE: FRENCH}
        marked = {SOURCE: ("<g1>价格</g1>是多少？", "Quel est le <g1>prix</g1>?")}
        typography_step.apply(translations, "fr", marked=marked)
        self.assertEqual(marked[SOURCE][1], f"Quel est le <g1>prix</g1>{NBSP}?")

    def test_plain_spaces_only_replace_new_ones(self) -> None:
        self.assertEqual(
            typography_step.normalize_one(FRENCH, "fr", source_text=SOURCE, plain_spaces=True),
            "Quel est le prix ?",
        )
        kept = f"N°{NBSP}1 : prix?"
        self.assertEqual(
            typography_step.normalize_one(kept, "fr", source_text="一号：价格？", plain_spaces=True),
            f"N°{NBSP}1 : prix ?",
        )

    def test_chinese_target(self) -> None:
        translations = {"Price?": "价格是多少?"}
        typography_step.apply(translations, "zh")
        self.assertEqual(translations["Price?"], "价格是多少？")


# ── Excel ─────────────────────────────────────────────────────────────────


class ExcelTests(unittest.TestCase):
    def _cell(self) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            source = _make_xlsx(proj / "a.xlsx", {"A1": SOURCE})
            settings = _settings(source_lang="zh", target_lang="fr")
            settings.excel_output.output_translation_only = True
            with _pipeline_patches(translate_side_effect=lambda texts, *a, **k: {t: FRENCH for t in texts}):
                runner = TaskRunner([FileItem(path=source, name="a", size_kb=1.0)], settings, source_root=proj)
                done = _run_and_get_done(runner)
            result = done.file_results[0]
            self.assertTrue(result.get("success"), result)
            wb = load_workbook(result["output_path"])
            try:
                return str(wb.worksheets[0]["A1"].value)
            finally:
                wb.close()

    def test_cell_is_normalized(self) -> None:
        self.assertEqual(self._cell(), FRENCH_FIXED)


# ── Word ──────────────────────────────────────────────────────────────────


class WordTests(IsolatedAppDataTestCase):
    def _translations(self) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "a.docx"
            Document().save(source)
            prepared = SimpleNamespace(
                path=source, method="编号预处理：Python 兜底", temp_paths=(),
                fallback_messages=(), labels_seen=0, labels_prepended=0,
                conversion_method="not_required", conversion_fidelity="not_required",
                numbering_method="python_conservative", numbering_fallback_messages=(),
            )
            settings = _contracts.WordTaskResultContractTests._settings()
            settings.target_lang = "fr"
            runner = WordTaskRunner(
                [WordFileItem(path=source, name=source.name, size_kb=1.0)],
                settings, source_root=root, source_lang="zh",
            )

            def translate(batch, _engine, target_lang, *_args, **kwargs):
                for text in batch:
                    callback = kwargs.get("candidate_callback")
                    if callback is not None:
                        callback(text, FRENCH)
                return {text: FRENCH for text in batch}

            with ExitStack() as stack:
                writer = _contracts.WordTaskResultContractTests._runner_patches(
                    self, stack, root=root, prepared_by_path={source: prepared}
                )
                stack.enter_context(patch("core.word_task_runner._append_post_write_coverage_issues", return_value=0))
                stack.enter_context(patch(
                    "core.word_task_runner.extract_word_segments",
                    return_value=[WordSegment(source=SOURCE, kind="paragraph", location="第 1 段")],
                ))
                stack.enter_context(patch("core.word_task_runner.tm_manager.lookup_batch", return_value={}))
                stack.enter_context(patch("core.word_task_runner.translate_word_texts", side_effect=translate))
                runner._run()
            _contracts.WordTaskResultContractTests._terminal_message(runner, DoneMsg)
            return dict(writer.call_args.kwargs["translations"])

    def test_paragraph_is_normalized(self) -> None:
        self.assertEqual(self._translations()[SOURCE], FRENCH_FIXED)


# ── PDF 原位替换 ──────────────────────────────────────────────────────────


class PdfInplaceTests(unittest.TestCase):
    def _translation(self) -> str:
        rows = [{"source_text": "设备基坑：位置", "origin": "native"}]
        ct.classify_and_translate(
            rows, translate=lambda texts, _p: {t: "Fosse d'équipement: emplacement" for t in texts},
            source_lang="zh", target_lang="fr",
        )
        self.assertEqual(rows[0]["decision"], "write")
        return rows[0]["translation"]

    def test_row_is_normalized(self) -> None:
        self.assertEqual(self._translation(), f"Fosse d'équipement{NBSP}: emplacement")


# ── CAD ───────────────────────────────────────────────────────────────────


class CadTests(unittest.TestCase):
    def _output(self) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "a.dxf"
            source.write_text(f"0\nTEXT\n1\n{SOURCE}\n", encoding="utf-8")
            out = root / "a_fr.dxf"
            CadTranslationPipeline(
                converter=None, translator=lambda texts, glossary: {t: FRENCH for t in texts}
            ).translate_file(source, out, options=CadPipelineOptions(source_lang="zh", target_lang="fr"))
            return out.read_text(encoding="utf-8")

    def test_drawing_gets_a_plain_space(self) -> None:
        text = self._output()
        self.assertIn("Quel est le prix ?", text)
        self.assertNotIn(NBSP, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
