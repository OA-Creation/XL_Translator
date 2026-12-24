"""PDF 原位替换与截图原位「复核译文」无模型写回引擎测试（PR 2）。

纯 L1 自动化测试：不调用真实模型、不联网、隔离 ``APP_DATA_DIR``，覆盖：
1. 混合 PDF 无模型写回端到端（第 1 页矢量原位替换 + 第 2 页图像翻译 100% 像素无损保留、
   零模型/OCR 调用、KEEP_SOURCE 与撤回恢复初始模型译文）；
2. 手动修改数字/日期豁免（不被 qa.py num_fail 误杀）+ 真实页面结构损坏硬拦截（绝不覆盖输出）；
3. overflow / no_fit / unsupported_script 警告与不静默标成功 + writable=False 拦截；
4. 高清 + 压缩双文件写回，压缩版 os.replace 失败时从 previous/ 原子回滚高清版；
5. 重启后 + 删除 logs/process/ 无内存 runner 写回，以及 task_history.json 终态刷新与离线 manifest 同步；
6. 仅标 CONFIRMED 跳过 writeback.run 与 PDF 重装，仅刷新台账/复核状态/终态；
7. 截图原位（route="screenshot"）无模型重绘 PNG 并备份旧版；
8. task.rerun_active 并发互斥（与 rerun_pdf_page / restore_pdf_page_previous 双向互斥）+
   内存 Runner 的 PdfPageRecord、inplace_pdf_path、manifest/report 实时同步；
9. 前置校验（source_sha256 变更 / _locked 占用）与 _PAGE_RENDERERS 可扩展路由分派（为 PR 4 预留）。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw

from api.task_contracts import TaskConflictError
from api.task_manager import ApiTask, TranslationTaskManager
from core.api_scheduler import WeightedApiScheduler
from core.model_roles import (
    ROLE_IMAGE,
    SOURCE_INDEPENDENT,
    resolve_effective_model_config,
)
from core.formats.pdf.pdf_annot_overlay import drawn_pages
from core.formats.pdf.pdf_image_translation import (
    PDF_OUTPUT_STATE_COMPLETED,
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    SOURCE_TYPE_IMAGE,
    PdfFileItem,
    PdfFileRecord,
    PdfImageTranslationRunner,
    PdfPageRecord,
    _PreparedPdfFile,
    max_page_generation_attempts,
)
from core.formats.pdf.pdf_vector import InplaceHooks, find_cjk_font
from core.review_edit import history as review_history
from core.formats.pdf.review_edit import pdf_ledger, pdf_rewrite
from core.output_guard import Content, DeliveredOutputs
from core.output_metadata import is_translation_output, read_translation_metadata
from core.review_edit import number_redraw, store
from core.review_edit.number_choices import recover_interrupted
from core.review_edit.rewrite import RewriteError, WrittenThenFailedError
from core.review_edit.surfaces import review_edit_supported, uses_generic_review_recorder
from core.task_history import TaskHistoryStore
from settings import AppSettings, PdfSettings
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_pdf_image_translation import _RecordingImageClient
from tests.test_review_edit_pdf_ledger import (
    A2,
    A4,
    LABELS,
    _fake_ocr_reader,
    _make_screenshot_image,
    _write_pdf,
)

fitz = pytest.importorskip("fitz")


def _make_settings(*, route: str = "auto", target: str = "zh", extra: dict | None = None) -> AppSettings:
    settings = AppSettings(target_lang=target)
    settings.pdf = PdfSettings.model_validate({"target_lang": target, "translation_route": route, "review_level": "off", **(extra or {})})
    settings.image_model_role.source_role = SOURCE_INDEPENDENT
    settings.image_model_role.cloud_provider = "custom_openai"
    settings.image_model_role.cloud_model = "image-model"
    settings.image_model_role.cloud_base_url = "https://images.example/v1"
    return settings


def _make_hooks(translate=None, *, ocr_reader=None, ocr_wanted: bool = False) -> InplaceHooks:
    def fake_translate(texts, _prompt):
        return {t: LABELS.get(t, t) for t in texts}

    return InplaceHooks(
        translate=translate or fake_translate,
        profile=None,
        tesseract=None,
        tesseract_languages=None,
        ocr_reader=ocr_reader,
        source_lang="fr",
        ocr_wanted=ocr_wanted,
    )


def _page_image_digests(pdf_path: Path, page_index: int) -> list[tuple[str, tuple[float, ...]]]:
    with fitz.open(pdf_path) as doc:
        page = doc[page_index]
        return sorted(
            (info["digest"].hex(), tuple(round(v, 1) for v in info["bbox"]))
            for info in page.get_image_info(hashes=True)
        )


def _page_rendered_sha256(pdf_path: Path, page_index: int) -> str:
    with fitz.open(pdf_path) as doc:
        pix = doc[page_index].get_pixmap(dpi=100, alpha=False)
        return hashlib.sha256(pix.samples).hexdigest()


def _page_text(pdf_path: Path, page_index: int) -> str:
    with fitz.open(pdf_path) as doc:
        return doc[page_index].get_text("text")


def _clean_page_png_bytes(width: int = 1200, height: int = 1696) -> bytes:
    """生成非空白且分辨率合规的测试译图，避免触发图像页质检误标。"""
    import io

    im = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    for y in range(120, height - 120, 120):
        draw.rectangle([120, y, width - 120, y + 40], fill=(40, 40, 40))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _history_record(history_store: TaskHistoryStore, task_id: str) -> dict | None:
    return next((item for item in history_store.records() if item.get("task_id") == task_id), None)


def _find_row(ledger: dict, source_text: str) -> tuple[str, dict]:
    for entry in ledger["files"]:
        for row in entry["rows"]:
            if row["source"] == source_text:
                return str(entry["key"]), row
    raise AssertionError(f"row not found: {source_text!r}")


class PdfReviewRewriteTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_adopted_page_snapshot_and_detached_confirmation_with_both_switch_values(self):
        from core.internal_switches import PAGE_KEY_INFO, env_name
        from tests.test_page_key_info import ANSWERS, ID, DATE

        for enabled in (False, True):
            task_id = f"key-check-{int(enabled)}"
            answers = ANSWERS if enabled else {**ANSWERS, ID: "", DATE: ""}

            def translate(texts, _prompt):
                return {text: answers[text] for text in texts}

            with (patch.dict("os.environ", {env_name(PAGE_KEY_INFO): str(int(enabled))}),
                  patch("tests.test_review_edit_pdf_ledger.LABELS", answers)):
                runner, prepared, _, _ = self._run_mixed_pdf_task(
                    task_id=task_id, name=f"{task_id}.pdf", translate=translate, compressed=False,
                )
                page = next(p for p in prepared.record.pages if p.page_number == 1)
                assert page.status == "skipped_oversize" and page.inplace_status == "done"
                snapshot = runner.pdf_page_snapshot()["files"][0]["pages"][0]
                items = snapshot["inplace_review_items"]
                assert len(items) == (3 if enabled else 2)
                assert all(i["box_px"] for i in items)
                result = runner.result_patch()
                assert result["file_results"][0]["status"] == "needs_review"
                assert len(result["issues"]) == (3 if enabled else 1)
                history = TaskHistoryStore(self.app_data_dir / f"{task_id}.json")
                history.upsert({"task_id": task_id, "surface": "pdf", "state": "completed_with_issues",
                                "terminal": True, "result": result, "logs": [], "updated_at": 1.0})
                key, row = _find_row(store.load_ledger(task_id), ID)
                store.save_edits(task_id, {key: {row["key"]: store.CONFIRMED}})
                pdf_rewrite.rewrite(task_id, task_manager=TranslationTaskManager(history_store=history))
                saved = _history_record(history, task_id)["result"]
                assert saved["file_results"][0]["status"] == "needs_review"
                if enabled:
                    assert len(saved["issues"]) == 2
                    assert all(i["kind"] == "key_info" and i["box_px"] and i["detail"]
                               and i["excerpt"] != ID for i in saved["issues"])
                else:
                    issue, = saved["issues"]
                    assert issue["problem"].startswith("1 处未获得译文") and "kind" not in issue

    def _run_mixed_pdf_task(
        self,
        *,
        task_id: str,
        name: str = "mixed_drawing.pdf",
        compressed: bool = True,
        overflow_policy: str = "write_translation",
        translate=None,
        bilingual: bool = False,
        write_source=None,
    ) -> tuple[PdfImageTranslationRunner, _PreparedPdfFile, Path, Path]:
        """构造双页混合 PDF：第 1 页矢量文字走原位替换（A2），第 2 页扫描图走图像翻译（A4）。"""
        source_pdf = self.root / name
        if write_source:
            write_source(source_pdf)
        else:
            _write_pdf(source_pdf, [A2, A4], with_text=[True, False], scan=(1,))
        with fitz.open(source_pdf) as doc:
            page_count = len(doc)

        out_dir = self.root / f"out_{task_id}"
        process_dir = self.root / f"proc_{task_id}"
        process_dir.mkdir(parents=True, exist_ok=True)
        settings = _make_settings(
            route="auto",
            target="zh",
            extra={
                "generate_compressed_pdf": compressed,
                "generate_bilingual_pdf": bilingual,
                "inplace_overflow_policy": overflow_policy,
            },
        )
        client = _RecordingImageClient(_clean_page_png_bytes(1200, 1696))
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name=source_pdf.stem, size_kb=1.0, page_count=page_count)],
            settings,
            source_root=source_pdf.parent,
            image_client=client,
            task_logger_enabled=False,
            inplace_hooks=_make_hooks(translate=translate),
        )
        runner._process_work_dir = process_dir
        with (
            patch("core.model_roles.get_key", return_value="secret"),
            patch("core.formats.pdf.pdf_word_route.word_route_available", return_value=True),
            patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=("", "no office engine in tests")),
            patch("core.formats.pdf.pdf_word_segments._word_page_problems", return_value={}),
            patch("core.formats.pdf.pdf_routes.layout_inplace_first", return_value=False),  # 合成单行页算版式页，这里量文字页路线
        ):
            prepared = runner._prepare_pdf_files(output_dir=out_dir, app_managed=True)[0]
            runner._run_word_segments([prepared])
            runner._total_page_count = page_count
            runner._process_prepared_pages(
                [prepared],
                max_attempts=max_page_generation_attempts(0),
                scheduler=WeightedApiScheduler(1),
                review_scheduler=WeightedApiScheduler(1),
                model_config=resolve_effective_model_config(settings, ROLE_IMAGE),
                review_model_config=None,
                concurrency=1,
                total_pages=page_count,
            )
            runner._finalize_file_record(prepared, should_assemble=True)

        runner._prepared_files = [prepared]
        runner._finished_output_dir = out_dir
        runner._rewrite_finished_report(extra_elapsed_sec=0.5)
        result_patch = runner.result_patch()

        saved = pdf_ledger.save(
            runner,
            task_id=task_id,
            state="completed_with_issues" if result_patch.get("issues") else "completed",
            result=result_patch,
        )
        self.assertIsNotNone(saved)
        return runner, prepared, source_pdf, out_dir

    # ── 1. 混合 PDF 无模型写回端到端测试 ──────────────────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_mixed_pdf_model_free_rewrite_preserves_image_page_and_supports_keep_source_and_revert(self) -> None:
        task_id = "mixed-e2e"
        _runner, prepared, _source_pdf, _out_dir = self._run_mixed_pdf_task(task_id=task_id, compressed=True)
        out_pdf = Path(prepared.record.translated_pdf_path)
        comp_pdf = Path(prepared.record.compressed_pdf_path)
        self.assertTrue(out_pdf.is_file())
        self.assertTrue(comp_pdf.is_file())

        # 记录写回前第 2 页（图像页）的像素与图像对象签名
        before_p2_images = _page_image_digests(out_pdf, 1)
        before_p2_pixels = _page_rendered_sha256(out_pdf, 1)
        before_comp_p2_pixels = _page_rendered_sha256(comp_pdf, 1)
        self.assertTrue(before_p2_images)
        self.assertIn("屋面平面图", _page_text(out_pdf, 0))

        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey, row = _find_row(ledger, "Plan de toiture")
        store.save_edits(task_id, {fkey: {row["key"]: "屋顶总平图"}})

        # 断言写回过程不触发任何提取/OCR/模型调用
        with (
            patch("core.formats.pdf.pdf_vector.extract.run", side_effect=AssertionError("写回禁止跑提取/OCR")),
            patch("core.formats.pdf.pdf_vector.classify.classify_and_translate", side_effect=AssertionError("写回禁止调模型")),
        ):
            outcome = pdf_rewrite.rewrite(task_id)

        self.assertEqual(outcome.written, [out_pdf.name])
        self.assertEqual(outcome.updated_pages, {fkey: [1]})
        self.assertEqual(outcome.overflow_count, 0)
        self.assertEqual(outcome.skipped_count, 0)
        self.assertEqual(outcome.warnings, [])
        self.assertEqual(outcome.manual_count, 1)

        # 第 1 页高清版与压缩版文本均已更新为新译文
        p1_text = _page_text(out_pdf, 0)
        self.assertIn("屋顶总平图", p1_text)
        self.assertNotIn("屋面平面图", p1_text)
        self.assertIn("屋顶总平图", _page_text(comp_pdf, 0))

        # 第 2 页图像翻译页像素与图像对象 100% 原样保留
        self.assertEqual(_page_image_digests(out_pdf, 1), before_p2_images)
        self.assertEqual(_page_rendered_sha256(out_pdf, 1), before_p2_pixels)
        self.assertEqual(_page_rendered_sha256(comp_pdf, 1), before_comp_p2_pixels)

        # 台账、备份、记忆库、历史均正确落盘
        self.assertEqual(store.load_edits(task_id), {})
        self.assertIsNotNone(store.previous_copy(task_id, fkey, out_pdf))
        self.assertIsNotNone(store.previous_copy(task_id, f"{fkey}:compressed", comp_pdf))
        reloaded = store.load_ledger(task_id)
        assert reloaded is not None
        self.assertEqual(_find_row(reloaded, "Plan de toiture")[1]["applied"], "屋顶总平图")
        self.assertEqual(len(reloaded["rewrites"]), 1)

        with sqlite3.connect(self.app_data_dir / "tm.db") as conn:
            tm_rows = conn.execute(
                "SELECT source_text, target_text FROM tm_entries WHERE source_text = ?",
                ("Plan de toiture",),
            ).fetchall()
        self.assertEqual(tm_rows, [("Plan de toiture", "屋顶总平图")])
        hist = review_history.read_all()
        self.assertTrue(any(item["source"] == "Plan de toiture" and item["edited"] == "屋顶总平图" for item in hist))

        # 改为 KEEP_SOURCE：恢复原文
        store.save_edits(task_id, {fkey: {row["key"]: store.KEEP_SOURCE}})
        keep_outcome = pdf_rewrite.rewrite(task_id)
        self.assertEqual(keep_outcome.updated_pages, {fkey: [1]})
        p1_kept = _page_text(out_pdf, 0)
        self.assertIn("Plan de toiture", p1_kept)
        self.assertNotIn("屋顶总平图", p1_kept)

        # 撤回为初始模型译文：恢复持久化原始 manifest 译文
        store.save_edits(task_id, {fkey: {row["key"]: "屋面平面图"}})
        revert_outcome = pdf_rewrite.rewrite(task_id)
        self.assertEqual(revert_outcome.updated_pages, {fkey: [1]})
        self.assertEqual(revert_outcome.manual_count, 0)
        self.assertIn("屋面平面图", _page_text(out_pdf, 0))
        self.assertNotIn("applied", _find_row(store.load_ledger(task_id) or {}, "Plan de toiture")[1])

        # PR 3a 已放开 surfaces.py 的 "pdf"，但 PDF 不挂通用 ReviewRecorder
        self.assertTrue(review_edit_supported("pdf"))
        self.assertFalse(uses_generic_review_recorder("pdf"))

    # ── 2. 手动修改数字/日期豁免 + 结构损坏硬拦截测试 ──────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_manual_edit_number_exempt_and_structural_qa_failure_hard_blocks(self) -> None:
        task_id = "qa-number-exempt"
        _runner, prepared, _source_pdf, _out_dir = self._run_mixed_pdf_task(task_id=task_id, compressed=False)
        out_pdf = Path(prepared.record.translated_pdf_path)
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey, row = _find_row(ledger, "Mur coupe feu 1 heure")

        # 改成完全不同的数字与日期（原文含 1，改后不含 1 而含 2026 / 2）
        store.save_edits(task_id, {fkey: {row["key"]: "2026年2小时耐火墙"}})
        outcome = pdf_rewrite.rewrite(task_id)
        self.assertEqual(outcome.written, [out_pdf.name])
        self.assertIn("2026年2小时耐火墙", _page_text(out_pdf, 0))

        # 真实结构损坏（如图片破坏 / 矢量误删 / 页面尺寸变化）仍被 qa 硬拦截且绝不改动输出文件
        before_bytes = out_pdf.read_bytes()
        store.save_edits(task_id, {fkey: {row["key"]: "3小时耐火墙"}})
        fake_bad_qa = {
            "status": "review",
            "qpdf": {"ok": True},
            "page": {"same": True},
            "images": {"identical": False},
            "vector_paths": {"removed_outside_written_rects": 0, "examples": []},
            "numbers": {"failures": []},
            "unexpected_written_collisions": [],
        }
        with patch("core.formats.pdf.pdf_vector.qa.run", return_value=fake_bad_qa), self.assertRaises(RewriteError) as ctx:
            pdf_rewrite.rewrite(task_id)
        self.assertIn("图片有变化", str(ctx.exception))
        self.assertEqual(out_pdf.read_bytes(), before_bytes)
        # edits.json 未被清空，方便用户调整
        self.assertIn(row["key"], store.load_edits(task_id).get(fkey, {}))

    # ── 3. overflow / no_fit / 缺字警告 & writable=False 拦截测试 ──────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_overflow_no_fit_unsupported_script_warnings_and_unwritable_blocked(self) -> None:
        # 3a) overflow_policy="write_translation" + 超长文本 → 触发 overflow 警告
        task_overflow = "warn-overflow"
        _runner, _prep, _src, _out = self._run_mixed_pdf_task(
            task_id=task_overflow,
            name="overflow_test.pdf",
            compressed=False,
            overflow_policy="write_translation",
        )
        ledger_ov = store.load_ledger(task_overflow)
        assert ledger_ov is not None
        fkey_ov, row_ov = _find_row(ledger_ov, "Plan de toiture")
        long_text = "超长屋面结构平面布置总说明文字" * 25
        store.save_edits(task_overflow, {fkey_ov: {row_ov["key"]: long_text}})
        outcome_ov = pdf_rewrite.rewrite(task_overflow)
        self.assertGreaterEqual(outcome_ov.overflow_count, 1)
        self.assertTrue(any(w["kind"] == "overflow" for w in outcome_ov.warnings), outcome_ov.warnings)

        # 3b) overflow_policy="preserve_original" + 超长文本 → 触发 no_fit，绝不静默标成已更新
        task_nofit = "warn-nofit"
        _runner2, _prep2, _src2, _out2 = self._run_mixed_pdf_task(
            task_id=task_nofit,
            name="nofit_test.pdf",
            compressed=False,
            overflow_policy="preserve_original",
        )
        ledger_nf = store.load_ledger(task_nofit)
        assert ledger_nf is not None
        fkey_nf, row_nf = _find_row(ledger_nf, "Plan de toiture")
        store.save_edits(task_nofit, {fkey_nf: {row_nf["key"]: long_text}})
        outcome_nf = pdf_rewrite.rewrite(task_nofit)
        self.assertGreaterEqual(outcome_nf.skipped_count, 1)
        self.assertTrue(any(w["kind"] in {"no_fit", "layout_failed"} for w in outcome_nf.warnings), outcome_nf.warnings)
        updated_row_nf = _find_row(store.load_ledger(task_nofit) or {}, "Plan de toiture")[1]
        self.assertNotIn("applied", updated_row_nf)
        self.assertTrue(updated_row_nf["review"])
        # 改之前成品里有译文：放回去的是那个译文，不是原文
        self.assertFalse(updated_row_nf["kept"])
        self.assertEqual(updated_row_nf["reason"], "修改后的译文空间放不下，这一条仍是改之前的译文")
        self.assertIn(updated_row_nf["translation"], "".join(_page_text(Path(_prep2.record.translated_pdf_path), 0).split()))

        # 3c) 含需连写脚本（阿拉伯文）→ unsupported_script 警告且不静默标已更新
        store.save_edits(task_nofit, {fkey_nf: {row_nf["key"]: "مخطط السقف"}})
        outcome_rtl = pdf_rewrite.rewrite(task_nofit)
        self.assertGreaterEqual(outcome_rtl.skipped_count, 1)
        self.assertTrue(any(w["kind"] == "unsupported_script" for w in outcome_rtl.warnings), outcome_rtl.warnings)
        updated_row_rtl = _find_row(store.load_ledger(task_nofit) or {}, "Plan de toiture")[1]
        self.assertNotIn("applied", updated_row_rtl)
        self.assertIn("不支持原位替换", updated_row_rtl["reason"])

        # 3d) writable=False 行修改被直接拦截
        ledger_blk = store.load_ledger(task_nofit)
        assert ledger_blk is not None
        for r in ledger_blk["files"][0]["rows"]:
            if r["key"] == row_nf["key"]:
                r["writable"] = False
                r["reason"] = "擦掉原文会连带擦掉旁边的图形，无法原位改写"
        store.update_ledger(task_nofit, ledger_blk)
        store.save_edits(task_nofit, {fkey_nf: {row_nf["key"]: "新屋面"}})
        with self.assertRaises(RewriteError) as ctx:
            pdf_rewrite.rewrite(task_nofit)
        self.assertIn("不可原位改写", str(ctx.exception))
        self.assertIn("图形", str(ctx.exception))

    # ── 4. 压缩版写回失败原子回滚高清版测试 ────────────────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_compressed_replace_failure_rolls_back_hd_pdf(self) -> None:
        task_id = "rollback-dual"
        _runner, prepared, _source_pdf, _out_dir = self._run_mixed_pdf_task(task_id=task_id, compressed=True)
        out_pdf = Path(prepared.record.translated_pdf_path)
        comp_pdf = Path(prepared.record.compressed_pdf_path)
        hd_before = out_pdf.read_bytes()
        comp_before = comp_pdf.read_bytes()

        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey, row = _find_row(ledger, "Plan de toiture")
        store.save_edits(task_id, {fkey: {row["key"]: "回滚测试屋面"}})

        real_replace = os.replace
        comp_resolved = comp_pdf.resolve()

        def fail_on_compressed(src, dst):
            if Path(dst).resolve() == comp_resolved:
                raise PermissionError("simulated compressed file lock")
            return real_replace(src, dst)

        with (
            patch("core.formats.pdf.review_edit.pdf_rewrite.os.replace", side_effect=fail_on_compressed),
            self.assertRaises(RewriteError) as ctx,
        ):
            pdf_rewrite.rewrite(task_id)
        self.assertIn("回滚", str(ctx.exception))

        # 高清版已从 previous/ 完整回滚，压缩版保持原样，两者均未损坏且一致
        self.assertEqual(out_pdf.read_bytes(), hd_before)
        self.assertEqual(comp_pdf.read_bytes(), comp_before)
        self.assertIn("屋面平面图", _page_text(out_pdf, 0))
        self.assertNotIn("回滚测试屋面", _page_text(out_pdf, 0))

    def _redraw(self, runner: PdfImageTranslationRunner) -> str:
        """Generate page 2 again. Returns what the panel shows when it fails."""
        with patch("core.model_roles.get_key", return_value="secret"):
            runner.rerun_page(relative_path=runner._prepared_files[0].record.relative_path, page_number=2)
            thread = runner._rerun_thread
            if thread:
                thread.join()
        return runner._rerun_error

    def _edit(self, task_id: str, text: str) -> None:
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey, row = _find_row(ledger, "Plan de toiture")
        store.save_edits(task_id, {fkey: {row["key"]: text}})

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_what_could_not_be_rolled_back_is_named_and_goes_back_before_the_next_try(self) -> None:
        runner, prepared, _source, _out = self._run_mixed_pdf_task(task_id="stuck", compressed=True)
        manager = SimpleNamespace(live_pdf_runner=lambda _task_id: runner)
        hd, small = Path(prepared.record.translated_pdf_path), Path(prepared.record.compressed_pdf_path)
        before = [hd.read_bytes(), small.read_bytes()]
        real_replace, held = os.replace, {small}

        def replace(src, dst):
            if Path(dst) in held and (Path(dst) == small or "before-rewrite" in str(src)):
                raise PermissionError(13, "in use")
            return real_replace(src, dst)

        def fail() -> str:
            with self.assertRaises(RewriteError) as ctx:
                pdf_rewrite.rewrite("stuck", task_manager=manager)
            self.assertEqual(small.read_bytes(), before[1])
            return str(ctx.exception)

        self._edit("stuck", "屋面图甲")
        with patch.object(os, "replace", replace), patch.object(number_redraw, "time", SimpleNamespace(sleep=lambda _seconds: None)):
            held.add(hd)
            message = fail()
            self.assertIn(f"「{hd.name}」没能退回上一版", message)
            self.assertNotIn("回滚", message)
            self.assertIn("屋面图甲", _page_text(hd, 0))
            asked = len(runner._image_client.calls)
            self.assertIn("还没恢复", fail())
            self.assertIn("还没恢复", self._redraw(runner))
            self.assertEqual(len(runner._image_client.calls), asked)
            self.assertIn("屋面图甲", _page_text(hd, 0))
            held.remove(hd)
            self.assertIn("已回滚至上一版，输出文件保持一致", fail())
            self.assertEqual(hd.read_bytes(), before[0])
        folder, away = hd.parent, hd.parent.with_name("unplugged")

        def unplug(src, dst):
            if Path(dst) == small:
                folder.rename(away)
            return real_replace(src, dst)

        with patch.object(os, "replace", unplug), self.assertRaises(RewriteError) as ctx:
            pdf_rewrite.rewrite("stuck", task_manager=manager)
        self.assertIn(f"「{hd.name}」", str(ctx.exception))
        self.assertIn("没能退回上一版", str(ctx.exception))
        away.rename(folder)
        self.assertEqual(self._redraw(runner), "", "what was replaced goes back first, so pages can be redrawn")
        pdf_rewrite.rewrite("stuck", task_manager=manager)
        self.assertEqual(self._redraw(runner), "")
        for path in (hd, small):
            self.assertIn("屋面图甲", _page_text(path, 0))
        self.assertEqual([p.name for p in hd.parent.iterdir() if p.name.startswith(".")], [])

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_a_locked_redraw_state_stops_the_rewrite_before_anything_changes(self) -> None:
        from core.formats.pdf import pdf_reopen
        from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name

        switch = patch.dict(os.environ, {env_name(SCAN_NUMBER_CONFIRM): "1"})
        switch.start()
        self.addCleanup(switch.stop)
        _runner, prepared, _source, _out = self._run_mixed_pdf_task(task_id="locked")
        self._edit("locked", "屋面图甲")
        output, real = Path(prepared.record.translated_pdf_path), Path.read_bytes
        before = output.read_bytes()

        def read_bytes(path: Path) -> bytes:
            if path.name == pdf_reopen.STATE_NAME:
                raise PermissionError(13, "in use")
            return real(path)

        with patch.object(Path, "read_bytes", read_bytes), patch.object(store, "_BUSY_ATTEMPTS", 1):
            with self.assertRaises(store.RecordBusyError):
                pdf_rewrite.rewrite("locked")
        self.assertEqual(output.read_bytes(), before)
        pdf_rewrite.rewrite("locked")
        self.assertIn("屋面图甲", _page_text(output, 0))
        self.assertIsNotNone(pdf_reopen.saved_run("locked"), "pages can still be redrawn")

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_killed_between_two_outputs_goes_back_at_the_next_start(self) -> None:
        from core.formats.pdf import pdf_reopen
        from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name

        switch = patch.dict(os.environ, {env_name(SCAN_NUMBER_CONFIRM): "1"})
        switch.start()
        self.addCleanup(switch.stop)
        # The longest name that main could still write back.
        _runner, prepared, _source, _out = self._run_mixed_pdf_task(
            task_id="killed", name="图" * 70 + ".pdf", compressed=True)
        assert pdf_reopen.saved_run("killed") is not None
        outputs = [Path(prepared.record.translated_pdf_path), Path(prepared.record.compressed_pdf_path)]
        before = [path.read_bytes() for path in outputs]
        publish = pdf_rewrite.replace_output

        def die_at_second(guard, staged, target, *args, **kwargs):
            if target == outputs[1]:
                raise SystemExit
            publish(guard, staged, target, *args, **kwargs)

        self._edit("killed", "屋面图甲")
        with (
            patch.object(pdf_rewrite, "replace_output", die_at_second),
            patch.object(pdf_rewrite, "_undo_replaced", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            pdf_rewrite.rewrite("killed")
        self.assertNotEqual(outputs[0].read_bytes(), before[0])
        self.assertIsNone(pdf_reopen.saved_run("killed"))
        with patch.object(number_redraw, "owner_alive", return_value=False):
            recover_interrupted()
        self.assertIsNotNone(pdf_reopen.saved_run("killed"), "pages can still be redrawn")
        self.assertEqual([path.read_bytes() for path in outputs], before)
        pdf_rewrite.rewrite("killed")
        for path in outputs:
            self.assertIn("屋面图甲", _page_text(path, 0))

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_an_error_after_the_outputs_were_replaced_says_so_and_redraws_stay_safe(self) -> None:
        full = OSError(28, "No space left on device")
        for name, target, again in (
            ("copies", (pdf_rewrite, "_atomic_copy_if_parent_exists"), True),
            ("ledger", (store, "update_ledger"), True),
            ("edits", (store, "save_edits"), True),
            ("prepare", (pdf_rewrite.Changes, "begin"), None),
            ("memory", (pdf_rewrite.review_memory, "remember"), False),
        ):
            with self.subTest(name):
                runner, prepared, _source, _out = self._run_mixed_pdf_task(
                    task_id=name, name=f"{name}.pdf", compressed=False)
                manager = SimpleNamespace(live_pdf_runner=lambda _task_id, runner=runner: runner)
                output = Path(prepared.record.translated_pdf_path)
                self._edit(name, "屋面图甲")
                if again is None:  # nothing was replaced yet
                    before = output.read_bytes()
                    with patch.object(*target, side_effect=full), self.assertRaisesRegex(RewriteError, "原输出文件未改动"):
                        pdf_rewrite.rewrite(name, task_manager=manager)
                    self.assertEqual(output.read_bytes(), before)
                    self.assertEqual([p.name for p in output.parent.iterdir() if p.name.startswith(".")], [])
                    continue
                with patch.object(*target, side_effect=full), self.assertRaises(WrittenThenFailedError) as ctx:
                    pdf_rewrite.rewrite(name, task_manager=manager)
                self.assertIn(f"译文已写回到：{output.name}", str(ctx.exception))
                self.assertEqual("再更新一次" in str(ctx.exception), again)
                self.assertEqual(any(store.load_edits(name).values()), again)
                self.assertEqual(self._redraw(runner), "")
                self.assertIn("屋面图甲", _page_text(output, 0))
                if again:
                    pdf_rewrite.rewrite(name, task_manager=manager)
                    self.assertFalse(any(store.load_edits(name).values()))
                    self.assertIn("屋面图甲", _page_text(output, 0))

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_a_comparison_copy_deleted_by_us_comes_back_and_one_deleted_by_the_user_does_not(self) -> None:
        from core.formats.pdf import pdf_reopen
        from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name

        switch = patch.dict(os.environ, {env_name(SCAN_NUMBER_CONFIRM): "1"})
        switch.start()
        self.addCleanup(switch.stop)
        runner, prepared, _source, _out = self._run_mixed_pdf_task(task_id="pair", compressed=False, bilingual=True)
        manager = SimpleNamespace(live_pdf_runner=lambda _task_id: runner)
        path = Path(prepared.record.bilingual_pdf_path)
        broken = patch("core.formats.pdf.pdf_bilingual.build_side_by_side_pdf", side_effect=OSError(28, "full"))
        stuck = patch.object(DeliveredOutputs, "remove", side_effect=PermissionError(13, "in use"))

        def rewrite(text: str) -> str:
            self._edit("pair", text)
            return "\n".join(pdf_rewrite.rewrite("pair", task_manager=manager).log_lines)

        with broken, stuck:
            self.assertIn("里面还是旧译文", rewrite("屋面图甲"))
        self.assertIn("屋面平面图", _page_text(path, 0))
        with broken:
            self.assertIn("旧的已删除", rewrite("屋面图乙"))
            self.assertFalse(path.exists())
            self.assertIn("仍没能生成", rewrite("屋面图丙"))
        self.assertIn("已重新生成", rewrite("屋面图丁"))
        self.assertIn("屋面图丁", _page_text(path, 0))
        path.unlink()  # by the user
        self.assertNotIn("双语", rewrite("屋面图戊"))
        self.assertFalse(path.exists())
        # Edited by the user, deleted by us, written again by a redraw, then deleted by the user.
        # The second time the task was reopened in between.
        for text, reopened in (("屋面图己", False), ("屋面图庚", True)):
            self.assertEqual(self._redraw(runner), "")
            with fitz.open(path) as doc:
                doc[0].add_text_annot((50, 50), "my note")
                doc.saveIncr()
            edited = path.read_bytes()
            with broken:
                log = rewrite(text)
            [copy] = path.parent.glob(f"{path.stem}_重画前_*")
            self.assertEqual(copy.read_bytes(), edited)
            self.assertIn(copy.name, log)
            self.assertIn("旧的已删除", log)
            self.assertFalse(path.exists())
            copy.unlink()
            if reopened:
                runner._bilingual_written = None
                run = pdf_reopen.saved_run("pair")
                assert run is not None
                run.install(runner)
            self.assertEqual(self._redraw(runner), "")
            self.assertIn(text, _page_text(path, 0))
            path.unlink()
            self.assertNotIn("双语", rewrite(text + "二"))
            self.assertFalse(path.exists())

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_the_comparison_copy_keeps_form_entries_and_comments_after_a_rewrite(self) -> None:
        def write(path: Path) -> None:
            _write_pdf(path, [A2, A4], with_text=[True, False], scan=(1,))
            with fitz.open(path) as doc:
                for number, page in enumerate(doc, 1):
                    widget = fitz.Widget()
                    widget.field_type, widget.field_name = fitz.PDF_WIDGET_TYPE_TEXT, f"field{number}"
                    widget.rect, widget.field_value = fitz.Rect(30, 300, 200, 322), f"FILLED{number}"
                    page.add_widget(widget)
                    page.add_freetext_annot(fitz.Rect(30, 330, 200, 352), f"NOTE{number}")
                doc.saveIncr()

        runner, prepared, _source, _out = self._run_mixed_pdf_task(
            task_id="forms", compressed=False, bilingual=True, write_source=write)
        path = Path(prepared.record.bilingual_pdf_path)
        [note] = prepared.record.bilingual_notes   # 第 2 页走图像翻译，填的内容不在图里
        self.assertIn("第 2 页", note)

        def reported(text: str) -> bool:
            return any(text in file.read_text(encoding="utf-8") for file in self.root.rglob("*.md"))

        def shown() -> list[int]:
            with fitz.open(path) as doc:
                return [doc[page].get_text().count(f"{kind}{page + 1}") for page in (0, 1) for kind in ("FILLED", "NOTE")]

        self.assertEqual((shown(), reported(note)), ([2, 2, 1, 1], True))
        self._edit("forms", "屋面图甲")
        self.assertIn(note, "\n".join(pdf_rewrite.rewrite("forms").log_lines))   # 软件重开过，任务不在内存里
        self.assertIn("屋面图甲", _page_text(path, 0))
        self.assertEqual(shown(), [2, 2, 1, 1])
        self._edit("forms", "屋面图乙")   # 任务还在内存里，组件刚断开：报告跟着改
        manager = SimpleNamespace(live_pdf_runner=lambda _task_id: runner)
        with patch("core.formats.pdf.pdf_component.is_available", return_value=False):
            log = "\n".join(pdf_rewrite.rewrite("forms", task_manager=manager).log_lines)
        self.assertEqual(("可能缺少" in log, reported("可能缺少"), reported(note)), (True, True, False))
        self.assertEqual((shown(), drawn_pages(prepared.record)), ([0, 0, 0, 0], [2]))
        prepared.record.pages[1].placeholder = True   # 没翻成的页，图里没有批注
        self.assertEqual(drawn_pages(prepared.record), [])

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_a_redraw_that_is_undone_leaves_the_comparison_copy_still_owed(self) -> None:
        from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name

        switch = patch.dict(os.environ, {env_name(SCAN_NUMBER_CONFIRM): "1"})
        switch.start()
        self.addCleanup(switch.stop)
        runner, prepared, _source, _out = self._run_mixed_pdf_task(task_id="owed", compressed=False, bilingual=True)
        manager = SimpleNamespace(live_pdf_runner=lambda _task_id: runner)
        path = Path(prepared.record.bilingual_pdf_path)
        self._edit("owed", "屋面图甲")
        with patch("core.formats.pdf.pdf_bilingual.build_side_by_side_pdf", side_effect=OSError(28, "full")):
            pdf_rewrite.rewrite("owed", task_manager=manager)
        self.assertFalse(path.exists())
        # A page whose numbers were redrawn before is changed as one, with everything put back on failure.
        runner._restore_numbers = lambda *_args: False
        runner.__dict__["_number_versions"] = {(prepared.record.relative_path, 2)}
        written = []

        def fail() -> None:
            written.append(path.exists())
            raise OSError(28, "full")

        with patch.object(runner, "_save_run_state", fail):
            self.assertTrue(self._redraw(runner))
        self.assertEqual((written[:1], path.exists()), ([True], False))
        self._edit("owed", "屋面图乙")
        log = "\n".join(pdf_rewrite.rewrite("owed", task_manager=manager).log_lines)
        self.assertIn("双语对照版已重新生成", log)
        self.assertIn("屋面图乙", _page_text(path, 0))

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_annotated_output_is_kept_when_the_text_is_rewritten_before_a_redraw(self) -> None:
        from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name

        def annotate(path: Path) -> bytes:
            with fitz.open(path) as doc:
                doc[0].add_text_annot((50, 50), "my note")
                doc.saveIncr()
            return path.read_bytes()

        def rewrite(text: str) -> None:
            ledger = store.load_ledger(task_id)
            assert ledger is not None
            fkey, row = _find_row(ledger, "Plan de toiture")
            store.save_edits(task_id, {fkey: {row["key"]: text}})
            pdf_rewrite.rewrite(task_id)

        task_id = "annotated"
        with patch.dict(os.environ, {env_name(SCAN_NUMBER_CONFIRM): "1"}):
            _runner, prepared, _source_pdf, _out_dir = self._run_mixed_pdf_task(task_id=task_id, compressed=True)
            out_pdf = Path(prepared.record.translated_pdf_path)
            comp_pdf = Path(prepared.record.compressed_pdf_path)
            edited = [annotate(out_pdf), annotate(comp_pdf)]
            with (
                patch("core.formats.pdf.review_edit.pdf_rewrite._commit_staged_outputs", side_effect=RewriteError("x")),
                self.assertRaises(RewriteError),
            ):
                rewrite("第一次")
            with (
                patch("core.output_guard.shutil.copy2", side_effect=OSError("full")),
                patch("core.formats.pdf.review_edit.pdf_rewrite._commit_staged_outputs") as commit,
                self.assertRaises(RewriteError),
            ):
                annotate(out_pdf)
                rewrite("第二次")
            commit.assert_not_called()
            edited.append(out_pdf.read_bytes())
            rewrite("屋面图甲")
            kept = [path.read_bytes() for path in out_pdf.parent.glob("*_重画前_*")]
            self.assertEqual(sorted(kept), sorted(edited))
            # The notes are carried over, and stay safe for as long as their copy exists.
            outputs = DeliveredOutputs(store.delivered_path(task_id))
            self.assertEqual([outputs.keep(path) for path in (out_pdf, comp_pdf)], [None, None])
            edited.append(annotate(out_pdf))
            rewrite("屋面图乙")
            self.assertIn("屋面图乙", _page_text(out_pdf, 0))
            kept = [path.read_bytes() for path in out_pdf.parent.glob("*_重画前_*")]
            self.assertEqual(sorted(kept), sorted(edited))

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_notes_carried_over_by_a_rewrite_are_copied_again_when_their_copy_is_gone(self) -> None:
        """The notes are still in the delivered file after a rewrite, so the user deletes the copy. A redraw drops them."""
        _runner, prepared, _source, out_dir = self._run_mixed_pdf_task(task_id="carried", compressed=True)
        outputs = [Path(prepared.record.translated_pdf_path), Path(prepared.record.compressed_pdf_path)]
        for path in outputs:
            with fitz.open(path) as doc:
                doc[1].add_text_annot((50, 50), "my note")
                doc.saveIncr()
        for text in ("屋面图甲", "屋面图乙"):
            ledger = store.load_ledger("carried")
            assert ledger is not None
            fkey, row = _find_row(ledger, "Plan de toiture")
            store.save_edits("carried", {fkey: {row["key"]: text}})
            pdf_rewrite.rewrite("carried")
            self.assertEqual(len(list(out_dir.rglob("*_重画前_*"))), 2)
        for copy in out_dir.rglob("*_重画前_*"):
            copy.unlink()
        guard = DeliveredOutputs(store.delivered_path("carried"))
        for path in outputs:
            copy = guard.keep(path)
            assert copy is not None
            with fitz.open(copy) as doc:
                self.assertEqual([note.info["content"] for note in doc[1].annots()], ["my note"])

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_a_page_copy_that_was_not_updated_is_not_used_to_rebuild_the_output(self) -> None:
        from core.formats.pdf import pdf_reopen
        from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name

        with patch.dict(os.environ, {env_name(SCAN_NUMBER_CONFIRM): "1"}):
            runner, prepared, _source, _out = self._run_mixed_pdf_task(task_id="stale", compressed=False)
            manager = SimpleNamespace(live_pdf_runner=lambda _task_id: runner)
            for live in (False, True):
                ledger = store.load_ledger("stale")
                assert ledger is not None
                fkey, row = _find_row(ledger, "Plan de toiture")
                store.save_edits("stale", {fkey: {row["key"]: f"屋面图{int(live)}"}})
                with patch.object(pdf_rewrite, "_atomic_copy_if_parent_exists", return_value=False):
                    pdf_rewrite.rewrite("stale", task_manager=manager if live else None)
                page_copy = Path(prepared.record.pages[0].inplace_pdf_path)
                self.assertNotIn(f"屋面图{int(live)}", _page_text(page_copy, 0))
                run = pdf_reopen.saved_run("stale")
                assert run is not None
                run.require_files(prepared.record.relative_path)
                if not live:
                    run.install(runner)  # what reopening the task does
            output = Path(prepared.record.translated_pdf_path)
            current, asked = output.read_bytes(), len(runner._image_client.calls)
            with fitz.open(output) as doc:
                doc.delete_page(1)
                doc.save(output.with_suffix(".cut"))
            output.with_suffix(".cut").replace(output)
            self.assertIn("没能一起更新", self._redraw(runner))
            self.assertEqual(len(runner._image_client.calls), asked, "no model is asked while a copy is behind")
            output.write_bytes(current)
            self.assertEqual(self._redraw(runner), "")
            self.assertIn("屋面图1", _page_text(output, 0))
            self.assertIn("屋面图1", _page_text(page_copy, 0))
            self.assertFalse(runner._pages_behind)

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_a_page_copy_that_is_read_for_a_moment_does_not_end_redraws(self) -> None:
        """Windows refuses to replace a file while a preview or a virus scanner reads it."""
        from core.formats.pdf import pdf_reopen
        from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name

        real_replace = os.replace
        with patch.dict(os.environ, {env_name(SCAN_NUMBER_CONFIRM): "1"}):
            runner, prepared, _source, _out = self._run_mixed_pdf_task(task_id="held", compressed=False)
            page_copy = Path(prepared.record.pages[0].inplace_pdf_path)
            manager = SimpleNamespace(live_pdf_runner=lambda _task_id: runner)
            # The last one stays blocked, so only then is the page marked.
            for text, live, refusals in (("屋面图甲", False, 3), ("屋面图乙", True, 3), ("屋面图丙", True, 10_000)):
                left = [refusals]

                def replace(src, dst, left=left):
                    if Path(dst) == page_copy and left[0]:
                        left[0] -= 1
                        raise PermissionError(13, "in use")
                    return real_replace(src, dst)

                ledger = store.load_ledger("held")
                assert ledger is not None
                fkey, row = _find_row(ledger, "Plan de toiture")
                store.save_edits("held", {fkey: {row["key"]: text}})
                with patch.object(os, "replace", replace), patch.object(store, "time", SimpleNamespace(sleep=lambda _seconds: None)):
                    pdf_rewrite.rewrite("held", task_manager=manager if live else None)
                self.assertIn(text, _page_text(Path(prepared.record.translated_pdf_path), 0))
                self.assertEqual(list(page_copy.parent.glob(".*.review-sync")), [])
                run = pdf_reopen.saved_run("held")
                assert run is not None
                run.require_files(prepared.record.relative_path)
                if refusals == 3:
                    self.assertEqual(left, [0])
                    self.assertIn(text, _page_text(page_copy, 0))
                    self.assertFalse(runner._pages_behind.get(prepared.record.relative_path))
                else:
                    self.assertNotIn(text, _page_text(page_copy, 0))
                    self.assertEqual(list(runner._pages_behind[prepared.record.relative_path]), [1])

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_rewritten_outputs_keep_the_mark_and_are_still_ours(self) -> None:
        _runner, prepared, _source, _out = self._run_mixed_pdf_task(task_id="marked", compressed=True, bilingual=True)
        record = prepared.record
        outputs = [Path(p) for p in (record.translated_pdf_path, record.compressed_pdf_path, record.bilingual_pdf_path)]
        self.assertEqual([is_translation_output(path) for path in outputs], [True] * 3)
        ledger = store.load_ledger("marked")
        assert ledger is not None
        fkey, row = _find_row(ledger, "Plan de toiture")
        store.save_edits("marked", {fkey: {row["key"]: "屋面图甲"}})
        pdf_rewrite.rewrite("marked")
        self.assertIn("屋面图甲", _page_text(outputs[2], 0))
        self.assertEqual([is_translation_output(path) for path in outputs], [True] * 3)
        marks = [read_translation_metadata(path) or {} for path in outputs]
        for mark in marks:
            mark.pop("generated_at")
        self.assertEqual(marks, [marks[0]] * 3)
        guard = DeliveredOutputs(store.delivered_path("marked"))
        self.assertEqual([guard.keep(path) for path in outputs], [None] * 3)

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_an_edit_that_leaves_size_and_time_alone_is_kept_and_a_stuck_temporary_copy_is_no_failure(self) -> None:
        """Edited before the rewrite reads the file, then again between reading and replacing it."""
        _runner, prepared, _source, out_dir = self._run_mixed_pdf_task(task_id="tick", compressed=False)
        output = Path(prepared.record.translated_pdf_path)
        assemble, unlink, edited, refused = pdf_rewrite._assemble_partial_pdf, os.unlink, [], []

        def edit() -> None:
            info, data = output.stat(), output.read_bytes()
            mark = data.rindex(b"%%") + 2
            output.write_bytes(data[:mark] + (b"Eof" if edited else b"eof") + data[mark + 3:])
            os.utime(output, ns=(info.st_atime_ns, info.st_mtime_ns))
            edited.append(output.read_bytes())

        def assemble_then_edit(*args, **kwargs):
            read = Content.of(output)
            base = assemble(*args, **kwargs)
            self.assertEqual(base, read)
            edit()
            return base

        def in_use(path, *args, **kwargs):
            if str(path).endswith(".base.pdf"):
                refused.append(path)
                raise PermissionError(13, "in use")
            unlink(path, *args, **kwargs)

        ledger = store.load_ledger("tick")
        assert ledger is not None
        fkey, row = _find_row(ledger, "Plan de toiture")
        store.save_edits("tick", {fkey: {row["key"]: "屋面图甲"}})
        edit()
        with patch.object(pdf_rewrite, "_assemble_partial_pdf", assemble_then_edit), patch.object(os, "unlink", in_use):
            outcome = pdf_rewrite.rewrite("tick")
        self.assertGreaterEqual(len(refused), 2)  # at once, and with the whole temporary folder
        self.assertEqual(outcome.changed_count, 1)
        self.assertFalse(any(store.load_edits("tick").values()))
        self.assertIn("屋面图甲", _page_text(output, 0))
        self.assertEqual([path.read_bytes() for path in out_dir.rglob("*_重画前_*")], edited[1:])
        # What it was made from was never copied, so the result does not pass for safe.
        self.assertIsNotNone(DeliveredOutputs(store.delivered_path("tick")).keep(output))

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_text_rewrite_after_a_restart_keeps_edited_and_unrecorded_outputs(self) -> None:
        """All three PDFs, with the number switch off. A task from before this record existed has nothing on file."""
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                task_id = f"kept-{int(recorded)}"
                _runner, prepared, _source, out_dir = self._run_mixed_pdf_task(
                    task_id=task_id, name=f"{task_id}.pdf", compressed=True, bilingual=True)
                record = prepared.record
                outputs = [Path(p) for p in (
                    record.translated_pdf_path, record.compressed_pdf_path, record.bilingual_pdf_path)]
                before = {path: path.read_bytes() for path in outputs}
                if recorded:
                    with fitz.open(outputs[2]) as doc:
                        doc[0].add_text_annot((50, 50), "my note")
                        doc.saveIncr()
                    before = {outputs[2]: outputs[2].read_bytes()}
                else:
                    store.delivered_path(task_id).unlink(missing_ok=True)
                for text in ("屋面图甲", "屋面图乙"):
                    ledger = store.load_ledger(task_id)
                    assert ledger is not None
                    fkey, row = _find_row(ledger, "Plan de toiture")
                    store.save_edits(task_id, {fkey: {row["key"]: text}})
                    pdf_rewrite.rewrite(task_id)
                    self.assertIn(text, _page_text(outputs[0], 0))
                kept = [path.read_bytes() for path in out_dir.rglob("*_重画前_*")]
                self.assertEqual(sorted(kept), sorted(before.values()))

    # ── 5. 重启后 + 删除 logs/process/ 写回 & task_history 刷新测试 ────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_rewrite_after_restart_and_process_dir_deleted_refreshes_history_and_state(self) -> None:
        task_id = "restart-detached"
        # 制造 1 条 model_missing，使任务初始为 completed_with_issues
        def partial_translate(texts, _prompt):
            return {t: ("" if t == "Plan de toiture" else LABELS.get(t, t)) for t in texts}

        runner, prepared, _source_pdf, _out_dir = self._run_mixed_pdf_task(
            task_id=task_id,
            name="restart_test.pdf",
            compressed=False,
            translate=partial_translate,
        )
        out_pdf = Path(prepared.record.translated_pdf_path)
        process_dir = runner._process_work_dir
        assert process_dir is not None

        # 写入一条离线历史记录（模拟重启后 _tasks 为空、仅剩 task_history.json）
        history_store = TaskHistoryStore(self.app_data_dir / "task_history.json")
        initial_patch = runner.result_patch()
        self.assertTrue(initial_patch["issues"], "预期初始包含未译复核项")
        history_store.upsert(
            {
                "task_id": task_id,
                "surface": "pdf",
                "state": "completed_with_issues",
                "terminal": True,
                "result": initial_patch,
                "logs": [],
                "updated_at": 1.0,
            }
        )
        manager = TranslationTaskManager(history_store=history_store)

        # 彻底删除 logs/process/ 过程目录，且无内存 runner
        shutil.rmtree(process_dir)
        self.assertFalse(process_dir.exists())
        self.assertIsNone(manager.live_pdf_runner(task_id))

        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey, row = _find_row(ledger, "Plan de toiture")
        store.save_edits(task_id, {fkey: {row["key"]: "补译屋面图"}})

        outcome = pdf_rewrite.rewrite(task_id, task_manager=manager)
        self.assertEqual(outcome.written, [out_pdf.name])
        self.assertIn("补译屋面图", _page_text(out_pdf, 0))

        # 校验 task_history.json：issues 清零、state 由 completed_with_issues 转为 done、manual_edit_count == 1
        saved_record = _history_record(history_store, task_id)
        assert saved_record is not None
        self.assertEqual(saved_record["state"], "done")
        self.assertEqual(saved_record["result"]["issues"], [])
        self.assertEqual(saved_record["result"]["kpi"]["manual_edit_count"], 1)
        self.assertEqual(saved_record["result"]["file_results"][0]["status"], PDF_OUTPUT_STATE_COMPLETED)

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_after_a_restart_filled_form_text_stays_listed(self) -> None:
        """重启后改同一页的另一条：表单没有翻译这条提示还在，表单标了「没问题」才消失。"""
        filled = "Entreprise de charpente"

        def with_form(path: Path) -> None:
            _write_pdf(path, [A2, A4], with_text=[True, False], scan=(1,))
            with fitz.open(path) as doc:
                widget = fitz.Widget()
                widget.field_name, widget.field_type = "client", fitz.PDF_WIDGET_TYPE_TEXT
                widget.rect, widget.field_value = fitz.Rect(60, 700, 330, 720), filled
                doc[0].add_widget(widget)
                doc.saveIncr()

        runner, _prepared, _source, _out = self._run_mixed_pdf_task(
            task_id="listed", compressed=False, write_source=with_form)
        form = "1 处表单里填的内容没有翻译"

        history_store = TaskHistoryStore(self.app_data_dir / "task_history.json")
        history_store.upsert({
            "task_id": "listed", "surface": "pdf", "state": "completed_with_issues", "terminal": True,
            "result": runner.result_patch(), "logs": [], "updated_at": 1.0,
        })
        manager = TranslationTaskManager(history_store=history_store)
        self.assertIsNone(manager.live_pdf_runner("listed"))

        def state() -> tuple[list[str], str, str]:
            record = _history_record(history_store, "listed")
            assert record is not None
            return ([item["problem"] for item in record["result"]["issues"]],
                    record["result"]["file_results"][0]["status"], record["state"])

        before = state()[0]
        self.assertEqual(before, [form])
        self._edit("listed", "屋面图甲")
        pdf_rewrite.rewrite("listed", task_manager=manager)
        self.assertEqual(state(), (before, PDF_OUTPUT_STATE_NEEDS_REVIEW, "completed_with_issues"))

        # 只标「没问题」、不重画页面
        for source, left in (("Plan de toiture", (before, PDF_OUTPUT_STATE_NEEDS_REVIEW, "completed_with_issues")),
                             (filled, ([], PDF_OUTPUT_STATE_COMPLETED, "done"))):
            fkey, row = _find_row(store.load_ledger("listed") or {}, source)
            store.save_edits("listed", {fkey: {row["key"]: store.CONFIRMED}})
            pdf_rewrite.rewrite("listed", task_manager=manager)
            self.assertEqual(state(), left)

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_an_edit_that_does_not_fit_stays_listed_when_another_line_is_confirmed(self) -> None:
        """改后的译文放不下：只给同页另一条标「没问题」时提示还在，改短以后才消失。重启前后都一样。"""
        from core.formats.pdf.pdf_vector import writeback

        too_long = "放不下的译文"
        real = writeback.run

        def run(*args, **kwargs):
            report = real(*args, **kwargs)
            rows = json.loads(Path(args[1]).read_text(encoding="utf-8"))["rows"]
            long_ids = {row["id"] for row in rows if row.get("translation") == too_long}
            for item in report["written"]:
                if item["id"] in long_ids:
                    item["fit"] = "overflow"
            return report

        for live in (True, False):
            with self.subTest(live=live), patch.object(writeback, "run", run):
                task_id = f"overflow-{live}"
                runner, _prepared, _source, _out = self._run_mixed_pdf_task(
                    task_id=task_id, name=f"{task_id}.pdf", compressed=False)
                latest = {"result": runner.result_patch()}
                manager = SimpleNamespace(
                    live_pdf_runner=lambda _id, runner=runner, live=live: runner if live else None,
                    task_result_snapshot=lambda _id, latest=latest: latest["result"],
                    apply_review_rewrite=lambda _id, result, _log, latest=latest, **_kw: latest["result"].update(result),
                )

                def update(source: str, value: str, *, task_id=task_id, manager=manager, latest=latest):
                    fkey, row = _find_row(store.load_ledger(task_id) or {}, source)
                    store.save_edits(task_id, {fkey: {row["key"]: value}})
                    pdf_rewrite.rewrite(task_id, task_manager=manager)
                    result = latest["result"]
                    return [item["problem"] for item in result["issues"]], result["file_results"][0]["status"]

                other = next(label for label in LABELS if label != "Plan de toiture"
                             and any(row["source"] == label for entry in store.load_ledger(task_id)["files"]
                                     for row in entry["rows"]))
                listed = (["1 处空间不足，仍写入了译文，需复核"], PDF_OUTPUT_STATE_NEEDS_REVIEW)
                self.assertEqual(update("Plan de toiture", too_long), listed)
                self.assertEqual(update(other, store.CONFIRMED), listed)
                # 对这一行点「没问题」：提示清掉，译文照旧；同页重画也不回来，再改长了才重新提示
                output = Path(_prepared.record.translated_pdf_path)
                done = ([], PDF_OUTPUT_STATE_COMPLETED)
                self.assertEqual(update("Plan de toiture", store.CONFIRMED), done)
                self.assertIn(too_long, _page_text(output, 0))
                self.assertEqual(update(other, "改过"), done)
                self.assertIn(too_long, _page_text(output, 0))
                self.assertEqual(update("Plan de toiture", "屋面"), done)
                self.assertEqual(update("Plan de toiture", too_long), listed)
                self.assertEqual(update("Plan de toiture", "屋面"), done)
                self.assertEqual(update(other, store.CONFIRMED), ([], PDF_OUTPUT_STATE_COMPLETED))

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_hints_of_untouched_lines_survive_an_update_after_a_restart(self) -> None:
        """重启后只给同页另一条标「没问题」：没拿到译文、一行兼有两种原因的空间不足、没按首选方式翻译，都还在。

        没拿到译文的那行填了写不进去的译文：成品里还是原文，提示也还在。
        """
        from core.formats.pdf.pdf_vector import runner as vector_runner, writeback

        real_write, real_classify = writeback.run, vector_runner.classify_and_translate
        fits = {"Mur coupe feu 1 heure": "overflow"}
        broken = ["缺字一", "缺字二"]

        def classify(rows, **kwargs):
            summary = real_classify(rows, **kwargs)
            for row in rows:
                if row["source_text"] == "Mur coupe feu 1 heure":
                    row["term_review"] = "设定译法：主楼梯"
                elif row["source_text"] == "Plan de toiture":
                    row.update(decision="review", decision_reason="model_missing", translation=row["source_text"])
            return summary

        def run(*args, **kwargs):
            manifest = json.loads(Path(args[1]).read_text(encoding="utf-8"))
            rows = {row["id"]: row for row in manifest["rows"]}
            bad = {rid for rid, row in rows.items() if row.get("translation") in broken}
            # 写不进去的行不交给写回器：成品里真的留着原文
            manifest["rows"] = [row for rid, row in rows.items() if rid not in bad]
            writable = Path(args[1]).with_name("writable_rows.json")
            writable.write_text(json.dumps(manifest), encoding="utf-8")
            report = real_write(args[0], writable, *args[2:], **kwargs)
            report["written"] = [{**item, "fit": fits.get(rows[item["id"]]["source_text"], item.get("fit"))}
                                 for item in report["written"]]
            report["skipped"] += [{"id": rid, "reason": "font_missing_glyph"} for rid in bad]
            Path(args[4]).write_text(json.dumps(report), encoding="utf-8")
            return report

        with patch.object(writeback, "run", run), patch.object(vector_runner, "classify_and_translate", classify):
            runner, prepared, _source, _out = self._run_mixed_pdf_task(task_id="hints", compressed=False)
            output = Path(prepared.record.translated_pdf_path)
            page = prepared.record.pages[0]
            page.route_review, page.route_note = True, "几种方式都没通过检查，用了问题最少的原位替换"
            runner._rewrite_finished_report(extra_elapsed_sec=0.0)
            latest = {"result": runner.result_patch()}
            manager = SimpleNamespace(
                live_pdf_runner=lambda _id: None, task_result_snapshot=lambda _id: latest["result"],
                apply_review_rewrite=lambda _id, result, _log, **_kw: latest["result"].update(result))

            def problems() -> list[str]:
                self.assertEqual(latest["result"]["file_results"][0]["status"], PDF_OUTPUT_STATE_NEEDS_REVIEW)
                return sorted(item["problem"] for item in latest["result"]["issues"])

            def update(source: str, value: str) -> list[str]:
                fkey, row = _find_row(store.load_ledger("hints") or {}, source)
                store.save_edits("hints", {fkey: {row["key"]: value}})
                pdf_rewrite.rewrite("hints", task_manager=manager)
                return problems()

            missing, overflow = "1 处未获得译文，已保留原文，需复核", "1 处空间不足，仍写入了译文，需复核"
            listed = sorted([page.route_note, missing, overflow])
            self.assertEqual(problems(), listed)
            other = next(row["source"] for entry in (store.load_ledger("hints") or {})["files"] for row in entry["rows"]
                         if row["source"] not in {"Mur coupe feu 1 heure", "Plan de toiture"})
            self.assertEqual(update(other, store.CONFIRMED), listed)
            self.assertEqual(update("Plan de toiture", "缺字一"), listed)
            self.assertEqual(update(other, "改过"), listed)
            # 另一行手改过，标「没问题」不动译文，这一页不重画：成品里还是原文，提示也还在
            before = output.read_bytes()
            self.assertEqual(update(other, store.CONFIRMED), listed)
            self.assertEqual(output.read_bytes(), before)
            self.assertIn("Plan de toiture", _page_text(output, 0))
            self.assertEqual(update("Plan de toiture", "屋面图"), sorted([page.route_note, overflow]))
            # 写成功过的，再改成写不进去的字：成品留着上一次的译文，「未获得译文」不回来
            self.assertEqual(update("Plan de toiture", "缺字二"), sorted([page.route_note, overflow]))
            self.assertIn("屋面图", _page_text(output, 0))
            # 改另一行，整页重画，上次写成功的「屋面图」又写了进去：成品里有译文了，提示就该消失
            self.assertEqual(update(other, "又改"), sorted([page.route_note, overflow]))
            self.assertIn("屋面图", _page_text(output, 0))
            # 以前写成功的译文，改别的行重画时没写进去：成品里又是原文，提示要回来，以后也不丢
            broken.append("屋面图")
            self.assertEqual(update(other, "再改"), listed)
            self.assertIn("Plan de toiture", _page_text(output, 0))
            self.assertEqual(update("Mur coupe feu 1 heure", store.CONFIRMED), sorted([page.route_note, missing]))

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_detached_rewrite_updates_manifest_file_when_present(self) -> None:
        task_id = "restart-with-manifest"
        _runner, prepared, _source_pdf, _out_dir = self._run_mixed_pdf_task(
            task_id=task_id,
            name="manifest_sync.pdf",
            compressed=False,
        )
        replay = pdf_ledger.load_pdf_replay(task_id)
        assert replay is not None
        manifest_path = Path(replay["manifest_path"])
        self.assertTrue(manifest_path.is_file())

        # 无内存 runner（不传 task_manager），但 manifest_path 仍在磁盘上
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey, row = _find_row(ledger, "Plan de toiture")
        store.save_edits(task_id, {fkey: {row["key"]: store.KEEP_SOURCE}})
        pdf_rewrite.rewrite(task_id)

        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        page1 = next(p for p in manifest_data["files"][0]["pages"] if p["page_number"] == 1)
        self.assertEqual(page1["inplace_written"], 2)
        self.assertGreaterEqual(page1["inplace_kept"], 1)
        # 过程目录单页 PDF 也被同步更新
        inplace_copy = Path(prepared.record.pages[0].inplace_pdf_path)
        self.assertIn("Plan de toiture", _page_text(inplace_copy, 0))

    # ── 6. 仅标 CONFIRMED 跳过重渲染测试 ──────────────────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_confirmed_only_skips_writeback_and_pdf_reassembly(self) -> None:
        task_id = "confirmed-only"
        def partial_translate(texts, _prompt):
            return {t: ("" if t == "Plan de toiture" else LABELS.get(t, t)) for t in texts}

        runner, prepared, _source_pdf, _out_dir = self._run_mixed_pdf_task(
            task_id=task_id,
            name="confirmed_only.pdf",
            compressed=False,
            translate=partial_translate,
        )
        out_pdf = Path(prepared.record.translated_pdf_path)
        pdf_before = out_pdf.read_bytes()

        history_store = TaskHistoryStore(self.app_data_dir / "task_history.json")
        history_store.upsert(
            {
                "task_id": task_id,
                "surface": "pdf",
                "state": "completed_with_issues",
                "terminal": True,
                "result": runner.result_patch(),
                "logs": [],
                "updated_at": 1.0,
            }
        )
        manager = TranslationTaskManager(history_store=history_store)

        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey, row = _find_row(ledger, "Plan de toiture")
        store.save_edits(task_id, {fkey: {row["key"]: store.CONFIRMED}})

        with patch("core.formats.pdf.pdf_vector.writeback.run", side_effect=AssertionError("仅标 CONFIRMED 不得触发 writeback.run")):
            outcome = pdf_rewrite.rewrite(task_id, task_manager=manager)

        self.assertEqual(outcome.written, [])
        self.assertEqual(outcome.updated_pages, {})
        self.assertEqual(outcome.confirmed_count, 1)
        self.assertEqual(outcome.manual_count, 0)
        self.assertEqual(out_pdf.read_bytes(), pdf_before)
        self.assertEqual(store.load_edits(task_id), {})
        self.assertEqual(_find_row(store.load_ledger(task_id) or {}, "Plan de toiture")[1]["applied"], store.CONFIRMED)

        saved_record = _history_record(history_store, task_id)
        assert saved_record is not None
        self.assertEqual(saved_record["state"], "done")
        self.assertEqual(saved_record["result"]["issues"], [])
        self.assertTrue(any(item["false_positive"] is True for item in review_history.read_all()))

    # ── 7. 截图原位无模型重绘 PNG 测试 ────────────────────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_screenshot_inplace_model_free_rerenders_png_and_backs_up_previous(self) -> None:
        img_path = self.root / "shot.png"
        boxes = _make_screenshot_image(img_path)
        with Image.open(img_path) as im:
            src_w, src_h = im.size

        translations = {
            "Les semelles sont coulées": "基础底板已浇筑",
            "Plan de coffrage niveau 2": "2层模板图",
        }
        hooks = _make_hooks(
            translate=lambda texts, _prompt: {t: translations.get(t, t) for t in texts},
            ocr_reader=_fake_ocr_reader(boxes, src_w),
            ocr_wanted=True,
        )
        settings = _make_settings(route="auto", target="zh")
        runner = PdfImageTranslationRunner(
            [
                PdfFileItem(
                    path=img_path,
                    name="shot",
                    size_kb=1.0,
                    page_count=1,
                    source_type=SOURCE_TYPE_IMAGE,
                    relative_path="shot.png",
                    format="png",
                    width_px=src_w,
                    height_px=src_h,
                )
            ],
            settings,
            source_root=self.root,
            task_logger_enabled=False,
            inplace_hooks=hooks,
        )
        out_dir = self.root / "shot_out"
        process_dir = self.root / "shot_proc"
        translated_dir = process_dir / "translated_pages"
        source_copy = process_dir / "source_pages" / "page_1.png"
        source_copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(img_path, source_copy)

        record = PdfFileRecord(
            name="shot.png",
            source_path=str(img_path),
            relative_path="shot.png",
            source_type=SOURCE_TYPE_IMAGE,
            page_count=1,
        )
        page = PdfPageRecord(
            page_number=1,
            source_image_path=str(source_copy),
            file_name="shot.png",
            source_width_px=src_w,
            source_height_px=src_h,
        )
        record.pages.append(page)
        prepared = _PreparedPdfFile(
            item=runner._files[0],
            relative_pdf=Path("shot.png"),
            record=record,
            source_pages_dir=source_copy.parent,
            translated_pages_dir=translated_dir,
            review_candidates_dir=process_dir / "review_candidates",
            translated_pdf_path=out_dir / "shot_ZH.pdf",
            compressed_pdf_path=out_dir / "shot_ZH_compressed.pdf",
            app_managed=True,
            final_output_dir=out_dir,
        )
        runner._prepared_files = [prepared]
        self.assertEqual(runner._translate_screenshot(page, translated_dir, "shot.png"), "")
        runner._finalize_image_record(record, prepared)
        out_png = Path(record.translated_image_path)
        self.assertTrue(out_png.is_file())
        before_png_bytes = out_png.read_bytes()

        task_id = "screenshot-rewrite"
        self.assertIsNotNone(
            pdf_ledger.save(runner, task_id=task_id, state="completed", result={"output_dir": str(out_dir)})
        )
        # 删除过程目录后仍可无模型重绘 PNG
        shutil.rmtree(process_dir)

        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey, row = _find_row(ledger, "Les semelles sont coulées")
        store.save_edits(task_id, {fkey: {row["key"]: "独立基础浇筑完成"}})

        with patch("core.formats.pdf.pdf_vector.extract.run", side_effect=AssertionError("截图写回不得跑 OCR")):
            outcome = pdf_rewrite.rewrite(task_id)

        self.assertEqual(outcome.written, [out_png.name])
        self.assertEqual(outcome.updated_pages, {fkey: [1]})
        after_png_bytes = out_png.read_bytes()
        self.assertNotEqual(after_png_bytes, before_png_bytes)
        with Image.open(out_png) as rendered_im:
            self.assertEqual(rendered_im.size, (src_w * 2, src_h * 2))
        prev = store.previous_copy(task_id, fkey, out_png)
        self.assertIsNotNone(prev)
        assert prev is not None
        self.assertEqual(prev.read_bytes(), before_png_bytes)

    # ── 8. 并发互斥与内存 Runner 同步测试 ──────────────────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_rerun_active_mutex_and_live_runner_sync(self) -> None:
        task_id = "live-runner-mutex"
        def partial_translate(texts, _prompt):
            return {t: ("" if t == "Plan de toiture" else LABELS.get(t, t)) for t in texts}

        runner, prepared, _source_pdf, _out_dir = self._run_mixed_pdf_task(
            task_id=task_id,
            name="live_sync.pdf",
            compressed=False,
            translate=partial_translate,
        )
        history_store = TaskHistoryStore(self.app_data_dir / "task_history.json")
        manager = TranslationTaskManager(history_store=history_store)
        live_task = ApiTask(
            task_id=task_id,
            surface="pdf",
            source_path=str(prepared.record.source_path),
            source_label=prepared.record.name,
            runner=runner,
            lease=None,
            created_at=1.0,
            state="completed_with_issues",
            terminal=True,
            result=runner.result_patch(),
        )
        manager._tasks[task_id] = live_task

        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey, row = _find_row(ledger, "Plan de toiture")
        store.save_edits(task_id, {fkey: {row["key"]: "实时同步屋面图"}})

        # 8a) task.rerun_active 为忙时写回被安全拒绝
        live_task.rerun_active = True
        live_task.rerun_kind = "rerun"
        with self.assertRaises(RewriteError) as ctx:
            pdf_rewrite.rewrite(task_id, task_manager=manager)
        self.assertIn("重新生成", str(ctx.exception))
        self.assertTrue(live_task.rerun_active)
        self.assertEqual(live_task.rerun_kind, "rerun")

        # 8b) 持有 review_rewrite 锁期间，rerun_pdf_page 与 restore_pdf_page_previous 均被 409 拒绝
        live_task.rerun_active = False
        live_task.rerun_kind = ""
        with manager.pdf_review_rewrite_lock(task_id) as locked_runner:
            self.assertIs(locked_runner, runner)
            self.assertTrue(live_task.rerun_active)
            self.assertEqual(live_task.rerun_kind, "review_rewrite")
            with self.assertRaises(TaskConflictError) as rerun_err:
                manager.rerun_pdf_page(task_id, relative_path=prepared.record.relative_path, page_number=2)
            self.assertIn("按修改更新译文", str(rerun_err.exception))
            with self.assertRaises(TaskConflictError) as restore_err:
                manager.restore_pdf_page_previous(
                    task_id, relative_path=prepared.record.relative_path, page_number=2
                )
            self.assertIn("按修改更新译文", str(restore_err.exception))
        self.assertFalse(live_task.rerun_active)
        self.assertEqual(live_task.rerun_kind, "")

        # 8c) 空闲时写回成功：原地刷新内存 PdfPageRecord、inplace_pdf_path、manifest、report 与任务终态
        page1 = prepared.record.pages[0]
        self.assertEqual(page1.inplace_untranslated, 1)
        self.assertEqual(prepared.record.status, PDF_OUTPUT_STATE_NEEDS_REVIEW)

        outcome = pdf_rewrite.rewrite(task_id, task_manager=manager)
        self.assertFalse(live_task.rerun_active)
        self.assertEqual(outcome.manual_count, 1)

        # 内存 PdfPageRecord 计数已刷新
        self.assertEqual(page1.inplace_untranslated, 0)
        self.assertEqual(page1.inplace_written, 3)
        self.assertEqual(page1.inplace_review_items, [])
        self.assertIn("已替换 3 处", page1.inplace_message)
        self.assertEqual(prepared.record.status, PDF_OUTPUT_STATE_COMPLETED)

        # 过程目录单页 PDF 已原子更新（后续图像页重生成不会把改好的文字冲回旧版）
        self.assertIn("实时同步屋面图", _page_text(Path(page1.inplace_pdf_path), 0))

        # manifest、report 与 task 终态均已刷新
        self.assertEqual(live_task.state, "done")
        self.assertEqual(live_task.result["issues"], [])
        self.assertEqual(live_task.result["kpi"]["manual_edit_count"], 1)
        manifest_path = Path(live_task.result["manifest_path"])
        report_path = Path(live_task.result["report_path"])
        self.assertTrue(manifest_path.is_file())
        self.assertTrue(report_path.is_file())
        manifest_json = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest_json["files"][0]["pages"][0]["inplace_untranslated"], 0)
        self.assertIn("已替换 3 处", report_path.read_text(encoding="utf-8"))

    # ── 9. 前置校验与 _PAGE_RENDERERS 扩展路由分派（PR 4 预留）──────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_preflight_checks_and_extensible_route_renderer_dispatch(self) -> None:
        task_id = "preflight-and-dispatch"
        _runner, prepared, source_pdf, _out_dir = self._run_mixed_pdf_task(
            task_id=task_id,
            name="dispatch_test.pdf",
            compressed=False,
        )
        out_pdf = Path(prepared.record.translated_pdf_path)
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey, row = _find_row(ledger, "Plan de toiture")
        store.save_edits(task_id, {fkey: {row["key"]: "校验测试"}})

        # 输出文件被占用时拦截
        with patch("core.formats.pdf.review_edit.pdf_rewrite._locked", return_value=True), self.assertRaises(
            RewriteError
        ) as lock_err:
            pdf_rewrite.rewrite(task_id)
        self.assertIn("请先关掉", str(lock_err.exception))

        # 源文件被篡改（source_sha256 不一致）时拦截
        orig_source_bytes = source_pdf.read_bytes()
        try:
            source_pdf.write_bytes(orig_source_bytes + b"%modified")
            with self.assertRaises(RewriteError) as sha_err:
                pdf_rewrite.rewrite(task_id)
            self.assertIn("改过", str(sha_err.exception))
        finally:
            source_pdf.write_bytes(orig_source_bytes)

        # 验证 _PAGE_RENDERERS 可无缝接纳自定义路由（模拟 PR 4 babeldoc 接入同一局部装订事务）
        custom_called: list[list[int]] = []

        def fake_babeldoc_renderer(ctx: pdf_rewrite.PageRenderContext) -> dict[int, pdf_rewrite.RenderedPage]:
            custom_called.append(list(ctx.dirty_pages))
            out_single = ctx.work_dir / "babeldoc_p2.pdf"
            doc = fitz.open()
            p = doc.new_page(width=A4[0], height=A4[1])
            p.insert_text((60, 120), "BabelDOC Rerendered Page 2", fontsize=14)
            doc.save(out_single)
            doc.close()
            return {
                2: pdf_rewrite.RenderedPage(
                    page_number=2,
                    route="babeldoc",
                    output_page_index=1,
                    rendered_pdf=out_single,
                )
            }

        replay = pdf_ledger.load_pdf_replay(task_id)
        assert replay is not None
        replay["files"][fkey]["pages"]["2"] = {
            "route": "babeldoc",
            "source_page_index": 1,
            "output_page_index": 1,
            "batch_id": "main",
        }
        store.write_json(store.task_dir(task_id) / pdf_ledger.PDF_REPLAY_NAME, replay)
        with fitz.open(out_pdf) as doc:  # a page is only written where its recorded translation is found
            doc[1].insert_text((60, 120), "Second part", fontsize=14)
            doc.saveIncr()
        ledger["files"][0]["rows"].append(
            {
                "key": "p2:B0001",
                "page": 2,
                "route": "babeldoc",
                "source": "Paragraph two",
                "translation": "Second part",
                "review": False,
                "reason": "",
                "kept": False,
                "count": 1,
                "location": "第 2 页",
                "writable": True,
                "issue": None,
            }
        )
        store.update_ledger(task_id, ledger)
        store.save_edits(task_id, {fkey: {row["key"]: "混合一事务屋面", "p2:B0001": "改后的第二段"}})

        with patch.dict(pdf_rewrite._PAGE_RENDERERS, {"babeldoc": fake_babeldoc_renderer}):
            mixed_outcome = pdf_rewrite.rewrite(task_id)

        self.assertEqual(custom_called, [[2]])
        self.assertEqual(mixed_outcome.updated_pages, {fkey: [1, 2]})
        self.assertIn("混合一事务屋面", _page_text(out_pdf, 0))
        self.assertIn("BabelDOC Rerendered Page 2", _page_text(out_pdf, 1))
