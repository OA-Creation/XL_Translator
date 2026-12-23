"""PDF「复核译文」后端服务层与 HTTP 接口集成测试（PR 3a）。

纯 L1 自动化测试：不调用真实模型、不联网、隔离 ``APP_DATA_DIR``，覆盖：
1. 混合 PDF 与截图原位的 ``summary / page / save / undo_all / rewrite / export / import`` 全端点；
2. 锁定 API 契约字段校验：``kind == "pdf"``、``pdf_scope``、``editable_pages_by_file``、
   ``page_count`` / ``editable_page_numbers`` / ``image_page_numbers``、
   ``page`` / ``row_id`` / ``route`` / ``writable`` 及 ``validate_edit_value`` 保存期校验挂钩；
3. ``writable == False`` 行被 ``save`` 与 ``ask`` 明确拒绝（HTTP 422 + 行级 ``reason``），
   而「没问题（``confirm=True``）」允许消除告警；
4. 纯图像 PDF 任务、老版本无台账 PDF 历史任务 ``summary.available == False`` 且零报错，
   以及 ``pdf_replay.json`` 缺失损坏时优雅降级为只读；
5. 仅点「没问题（``CONFIRMED``）」走 ``rewrite`` 跳过 PDF 重渲染，同时清除任务 ``issues``
   并将状态从 ``completed_with_issues`` 转为 ``done``；
6. Excel 导出含「位置」列与不可写回行说明；多页同原文按「位置」列精确导入不误改他页；
   老表头（无「位置」列）向后兼容；跳过 ``writable == False`` 行不报错并准确统计条数；
7. 写回结果含 ``overflow_count`` / ``skipped_count`` / ``warnings`` / ``updated_pages`` 时
   通过 ``summary().rewrite`` 与 ``page().rewrite`` 正确返回；
8. 「按要求重译」（``ReviewAskService``）联调：读取 ``ledger.profile``、``pdf_replay.json``
   的 ``source_lang``、前后文、找相似句自动跳过 ``writable == False`` 行、批量采用与确认存词条；
9. ``TranslationTaskManager._attach_review_recorder`` 对 PDF 不挂通用 ``ReviewRecorder``。
"""

from __future__ import annotations

import base64
import io
import json
import shutil
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from PIL import Image

from core.api_scheduler import WeightedApiScheduler
from core.model_roles import (
    ROLE_IMAGE,
    resolve_effective_model_config,
)
from core.formats.pdf.pdf_image_translation import (
    SOURCE_TYPE_IMAGE,
    PdfFileItem,
    PdfFileRecord,
    PdfImageTranslationRunner,
    PdfPageRecord,
    _PreparedPdfFile,
    max_page_generation_attempts,
)
from core.formats.pdf.pdf_vector import find_cjk_font
from core.formats.pdf.review_edit import pdf_ledger, pdf_rewrite
from core.review_edit import store
from core.review_edit.surfaces import (
    review_edit_supported,
    uses_generic_review_recorder,
)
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
from tests.test_review_edit_pdf_rewrite import (
    _clean_page_png_bytes,
    _make_hooks,
    _make_settings,
    _page_rendered_sha256,
    _page_text,
)

fitz = pytest.importorskip("fitz")


def _build_two_page_same_source_pdf(path: Path) -> None:
    """生成两页 A2 矢量 PDF，两页均包含相同原文 ``Plan de toiture`` 与各自特有文字。"""
    doc = fitz.open()
    for idx, unique in enumerate(("Zone nord niveau 1", "Zone sud niveau 2"), start=1):
        page = doc.new_page(width=A2[0], height=A2[1])
        page.insert_text((90, 120), "Plan de toiture", fontsize=22, fontname="helv")
        page.insert_text((90, 210), unique, fontsize=18, fontname="helv")
        page.insert_text((90, 300), f"Mur coupe feu {idx} heure", fontsize=18, fontname="helv")
    doc.save(path)
    doc.close()


class _FakeAskEngine:
    engine_name = "fake"
    chats: ClassVar[list[tuple[str, str]]] = []

    def chat(self, system: str, user: str) -> str:
        _FakeAskEngine.chats.append((system, user))
        if "下面每条是原文" in user:
            items = json.loads(user.split("\n", 1)[1].split("\n\n用户的要求")[0])
            return json.dumps(
                {item["id"]: str(item["translation"]).replace("屋面", "屋顶") for item in items},
                ensure_ascii=False,
            )
        current = user.split("现在的译文：\n", 1)[1].split("\n", 1)[0]
        return json.dumps(
            {"1": current.replace("屋面", "屋顶"), "note": "已按要求将屋面改为屋顶"},
            ensure_ascii=False,
        )


class PdfReviewEditServiceTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        _FakeAskEngine.chats = []
        stack = ExitStack()
        self.addCleanup(stack.close)
        from api.app import create_app

        self.app = create_app()
        self.client = stack.enter_context(TestClient(self.app))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    # ── 测试辅助：注册终态 PDF 历史记录 ─────────────────────────────────

    def _register_history_task(
        self,
        task_id: str,
        *,
        surface: str = "pdf",
        state: str = "done",
        source_path: str = "",
        result: dict | None = None,
    ) -> None:
        history_store = self.app.state.task_manager._history
        record = {
            "task_id": task_id,
            "surface": surface,
            "source_path": source_path or str(self.root / f"{task_id}.pdf"),
            "source_label": Path(source_path).name if source_path else f"{task_id}.pdf",
            "state": state,
            "terminal": True,
            "created_at": time.time(),
            "updated_at": time.time(),
            "progress": {},
            "result": result or {},
            "logs": [],
        }
        history_store.upsert(record)

    def _run_mixed_pdf(
        self,
        *,
        task_id: str,
        name: str = "mixed.pdf",
        overflow_policy: str = "write_translation",
        translate=None,
        profile_text: str = "法文建筑屋面与防火分区施工图",
    ) -> tuple[PdfImageTranslationRunner, object, Path, Path]:
        source_pdf = self.root / name
        _write_pdf(source_pdf, [A2, A4], with_text=[True, False], scan=(1,))

        out_dir = self.root / f"out_{task_id}"
        process_dir = self.root / f"proc_{task_id}"
        process_dir.mkdir(parents=True, exist_ok=True)
        settings = _make_settings(
            route="auto",
            target="zh",
            extra={
                "generate_compressed_pdf": True,
                "inplace_overflow_policy": overflow_policy,
            },
        )
        client = _RecordingImageClient(_clean_page_png_bytes(1200, 1696))
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name=source_pdf.stem, size_kb=1.0, page_count=2)],
            settings,
            source_root=source_pdf.parent,
            image_client=client,
            task_logger_enabled=False,
            inplace_hooks=_make_hooks(translate=translate),
        )
        runner._process_work_dir = process_dir
        runner._document_contexts = {str(source_pdf): profile_text}
        with (
            patch("core.model_roles.get_key", return_value="secret"),
            patch("core.formats.pdf.pdf_word_route.word_route_available", return_value=True),
            patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=("", "no office")),
            patch("core.formats.pdf.pdf_word_segments._word_page_problems", return_value={}),
            patch("core.formats.pdf.pdf_routes.layout_inplace_first", return_value=False),  # 合成单行页算版式页，这里量文字页路线
        ):
            prepared = runner._prepare_pdf_files(output_dir=out_dir, app_managed=True)[0]
            runner._run_word_segments([prepared])
            runner._total_page_count = 2
            runner._process_prepared_pages(
                [prepared],
                max_attempts=max_page_generation_attempts(0),
                scheduler=WeightedApiScheduler(1),
                review_scheduler=WeightedApiScheduler(1),
                model_config=resolve_effective_model_config(settings, ROLE_IMAGE),
                review_model_config=None,
                concurrency=1,
                total_pages=2,
            )
            runner._finalize_file_record(prepared, should_assemble=True)

        runner._prepared_files = [prepared]
        runner._finished_output_dir = out_dir
        runner._rewrite_finished_report(extra_elapsed_sec=0.3)
        result_patch = runner.result_patch()
        state = "completed_with_issues" if result_patch.get("issues") else "done"
        saved = pdf_ledger.save(
            runner,
            task_id=task_id,
            state="completed_with_issues" if result_patch.get("issues") else "completed",
            result=result_patch,
        )
        self.assertIsNotNone(saved)
        self._register_history_task(
            task_id,
            surface="pdf",
            state=state,
            source_path=str(source_pdf),
            result=result_patch,
        )
        return runner, prepared, source_pdf, out_dir

    def _run_two_page_inplace_pdf(self, *, task_id: str) -> tuple[Path, Path]:
        source_pdf = self.root / f"{task_id}.pdf"
        _build_two_page_same_source_pdf(source_pdf)
        out_dir = self.root / f"out_{task_id}"
        process_dir = self.root / f"proc_{task_id}"
        process_dir.mkdir(parents=True, exist_ok=True)
        settings = _make_settings(route="auto", target="zh", extra={"generate_compressed_pdf": False})

        def translate_two(texts, _prompt):
            mapping = {
                "Plan de toiture": "屋面平面图",
                "Zone nord niveau 1": "北侧一层区域",
                "Zone sud niveau 2": "南侧二层区域",
                "Mur coupe feu 1 heure": "一小时防火墙",
                "Mur coupe feu 2 heure": "二小时防火墙",
            }
            return {t: mapping.get(t, t) for t in texts}

        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name=source_pdf.stem, size_kb=1.0, page_count=2)],
            settings,
            source_root=source_pdf.parent,
            image_client=_RecordingImageClient(_clean_page_png_bytes(1200, 1696)),
            task_logger_enabled=False,
            inplace_hooks=_make_hooks(translate=translate_two),
        )
        runner._process_work_dir = process_dir
        with (
            patch("core.model_roles.get_key", return_value="secret"),
            patch("core.formats.pdf.pdf_word_route.word_route_available", return_value=True),
            patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=("", "no office")),
            patch("core.formats.pdf.pdf_word_segments._word_page_problems", return_value={}),
            patch("core.formats.pdf.pdf_routes.layout_inplace_first", return_value=False),  # 合成单行页算版式页，这里量文字页路线
        ):
            prepared = runner._prepare_pdf_files(output_dir=out_dir, app_managed=True)[0]
            runner._run_word_segments([prepared])
            runner._total_page_count = 2
            runner._process_prepared_pages(
                [prepared],
                max_attempts=max_page_generation_attempts(0),
                scheduler=WeightedApiScheduler(1),
                review_scheduler=WeightedApiScheduler(1),
                model_config=resolve_effective_model_config(settings, ROLE_IMAGE),
                review_model_config=None,
                concurrency=1,
                total_pages=2,
            )
            runner._finalize_file_record(prepared, should_assemble=True)

        runner._prepared_files = [prepared]
        runner._finished_output_dir = out_dir
        runner._rewrite_finished_report(extra_elapsed_sec=0.3)
        result_patch = runner.result_patch()
        saved = pdf_ledger.save(runner, task_id=task_id, state="completed", result=result_patch)
        self.assertIsNotNone(saved)
        self._register_history_task(
            task_id,
            surface="pdf",
            state="done",
            source_path=str(source_pdf),
            result=result_patch,
        )
        return source_pdf, Path(prepared.record.translated_pdf_path)

    def _run_screenshot_task(self, *, task_id: str) -> tuple[Path, Path]:
        shot_path = self.root / f"{task_id}.png"
        boxes = _make_screenshot_image(shot_path)
        with Image.open(shot_path) as im:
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
        out_dir = self.root / f"out_{task_id}"
        process_dir = self.root / f"proc_{task_id}"
        translated_dir = process_dir / "translated_pages"
        source_copy = process_dir / "source_pages" / "page_1.png"
        source_copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(shot_path, source_copy)

        settings = _make_settings(route="auto", target="zh")
        runner = PdfImageTranslationRunner(
            [
                PdfFileItem(
                    path=shot_path,
                    name=shot_path.stem,
                    size_kb=1.0,
                    page_count=1,
                    source_type=SOURCE_TYPE_IMAGE,
                    relative_path=shot_path.name,
                    format="png",
                    width_px=src_w,
                    height_px=src_h,
                )
            ],
            settings,
            source_root=shot_path.parent,
            task_logger_enabled=False,
            inplace_hooks=hooks,
        )
        record = PdfFileRecord(
            name=shot_path.name,
            source_path=str(shot_path),
            relative_path=shot_path.name,
            source_type=SOURCE_TYPE_IMAGE,
            page_count=1,
        )
        page = PdfPageRecord(
            page_number=1,
            source_image_path=str(source_copy),
            file_name=shot_path.name,
            source_width_px=src_w,
            source_height_px=src_h,
        )
        record.pages.append(page)
        prepared = _PreparedPdfFile(
            item=runner._files[0],
            relative_pdf=Path(shot_path.name),
            record=record,
            source_pages_dir=source_copy.parent,
            translated_pages_dir=translated_dir,
            review_candidates_dir=process_dir / "review_candidates",
            translated_pdf_path=out_dir / f"{shot_path.stem}_ZH.pdf",
            compressed_pdf_path=out_dir / f"{shot_path.stem}_ZH_compressed.pdf",
            app_managed=True,
            final_output_dir=out_dir,
        )
        runner._prepared_files = [prepared]
        self.assertEqual(runner._translate_screenshot(page, translated_dir, shot_path.name), "")
        runner._finalize_image_record(record, prepared)
        out_png = Path(record.translated_image_path)
        self.assertTrue(out_png.is_file())

        result_patch = {"output_dir": str(out_dir)}
        saved = pdf_ledger.save(runner, task_id=task_id, state="completed", result=result_patch)
        self.assertIsNotNone(saved)
        self._register_history_task(
            task_id,
            surface="pdf",
            state="done",
            source_path=str(shot_path),
            result=result_patch,
        )
        return shot_path, out_png

    def _wait_rewrite(self, task_id: str) -> dict:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            resp = self.client.get(f"/api/tasks/{task_id}/review-edit/summary")
            self.assertEqual(resp.status_code, 200, resp.text)
            state = resp.json()["rewrite"]
            if not state.get("active"):
                return state
            time.sleep(0.05)
        self.fail("pdf review rewrite timed out")

    # ── 1 & 2. 混合 PDF + 截图原位全端点与锁定契约校验 ──────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_mixed_pdf_full_endpoints_and_locked_contract(self) -> None:
        task_id = "svc-mixed-full"
        _runner, prepared, _source_pdf, _out_dir = self._run_mixed_pdf(task_id=task_id)
        out_pdf = Path(prepared.record.translated_pdf_path)
        before_p2_pixels = _page_rendered_sha256(out_pdf, 1)

        # 1) summary 锁定契约
        summary_resp = self.client.get(f"/api/tasks/{task_id}/review-edit/summary")
        self.assertEqual(summary_resp.status_code, 200, summary_resp.text)
        summary = summary_resp.json()
        self.assertTrue(summary["available"])
        self.assertEqual(summary["kind"], "pdf")
        self.assertTrue(summary["rewritable"])
        self.assertEqual(
            summary["pdf_scope"],
            {
                "total_pages": 2,
                "editable_pages": 1,
                "image_pages": 1,
                "other_uneditable_pages": 0,
                "supported_routes": ["inplace", "screenshot", "babeldoc"],
            },
        )
        self.assertIn("editable_pages_by_file", summary)

        # 2) page 锁定契约
        page_resp = self.client.get(f"/api/tasks/{task_id}/review-edit")
        self.assertEqual(page_resp.status_code, 200, page_resp.text)
        page = page_resp.json()
        self.assertEqual(page["kind"], "pdf")
        self.assertEqual(page["pdf_scope"], summary["pdf_scope"])
        self.assertEqual(len(page["files"]), 1)
        fentry = page["files"][0]
        fkey = fentry["key"]
        self.assertEqual(fentry["page_count"], 2)
        self.assertEqual(fentry["editable_page_numbers"], [1])
        self.assertEqual(fentry["image_page_numbers"], [2])
        self.assertEqual(summary["editable_pages_by_file"], {fkey: [1]})

        target_row = next(r for r in fentry["rows"] if r["source"] == "Plan de toiture")
        self.assertEqual(target_row["page"], 1)
        self.assertTrue(target_row["row_id"].startswith("R"))
        self.assertEqual(target_row["key"], f"p1:{target_row['row_id']}")
        self.assertEqual(target_row["route"], "inplace")
        self.assertTrue(target_row["writable"])

        # 3) validate_edit_value 保存期轻量校验挂钩（为 PR 4 BabelDOC {v1} 预留）
        with patch.dict(
            pdf_ledger._ROUTE_VALUE_VALIDATORS,
            {"inplace": lambda _row, val: "缺少公式占位符 {v1}" if "{v1}" in val else None},
        ):
            bad_resp = self.client.put(
                f"/api/tasks/{task_id}/review-edit/edits",
                json={"file": fkey, "key": target_row["key"], "value": "非法 {v1}"},
            )
            self.assertEqual(bad_resp.status_code, 422, bad_resp.text)
            self.assertIn("{v1}", bad_resp.json()["detail"])

        # 4) save + undo_all
        save_resp = self.client.put(
            f"/api/tasks/{task_id}/review-edit/edits",
            json={"file": fkey, "key": target_row["key"], "value": "屋顶总平图"},
        )
        self.assertEqual(save_resp.status_code, 200, save_resp.text)
        self.assertEqual(save_resp.json()["pending"], 1)

        undo_resp = self.client.delete(f"/api/tasks/{task_id}/review-edit/edits")
        self.assertEqual(undo_resp.status_code, 200, undo_resp.text)
        self.assertEqual(undo_resp.json()["pending"], 0)

        # 再次修改并触发后台无模型写回
        self.client.put(
            f"/api/tasks/{task_id}/review-edit/edits",
            json={"file": fkey, "key": target_row["key"], "value": "屋顶总平图"},
        )
        rw_resp = self.client.post(f"/api/tasks/{task_id}/review-edit/rewrite")
        self.assertEqual(rw_resp.status_code, 200, rw_resp.text)
        self.assertTrue(rw_resp.json()["accepted"])

        state = self._wait_rewrite(task_id)
        self.assertTrue(state.get("ok"), state)
        self.assertEqual(state["updated_pages"], {fkey: [1]})
        self.assertEqual(state["overflow_count"], 0)
        self.assertEqual(state["skipped_count"], 0)
        self.assertEqual(state["warnings"], [])
        self.assertEqual(state["files"], [out_pdf.name])

        # 校验第 1 页更新、第 2 页图像像素无损保留
        self.assertIn("屋顶总平图", _page_text(out_pdf, 0))
        self.assertEqual(_page_rendered_sha256(out_pdf, 1), before_p2_pixels)

        # 校验 page 与 summary 同步透传 rewrite 状态
        page_after = self.client.get(f"/api/tasks/{task_id}/review-edit").json()
        self.assertEqual(page_after["totals"]["pending"], 0)
        self.assertEqual(page_after["totals"]["applied"], 1)
        self.assertEqual(page_after["rewrite"]["updated_pages"], {fkey: [1]})

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_screenshot_inplace_endpoints_and_export_location(self) -> None:
        task_id = "svc-shot-full"
        _shot_path, out_png = self._run_screenshot_task(task_id=task_id)
        before_bytes = out_png.read_bytes()

        summary = self.client.get(f"/api/tasks/{task_id}/review-edit/summary").json()
        self.assertTrue(summary["available"])
        self.assertEqual(summary["kind"], "pdf")
        self.assertEqual(summary["pdf_scope"]["editable_pages"], 1)

        page = self.client.get(f"/api/tasks/{task_id}/review-edit").json()
        fentry = page["files"][0]
        row = fentry["rows"][0]
        self.assertEqual(row["route"], "screenshot")
        self.assertEqual(row["page"], 1)
        self.assertTrue(row["writable"])

        # 导出表应包含「图片文件 · {row_id}」位置列
        exp = self.client.get(f"/api/tasks/{task_id}/review-edit/export")
        self.assertEqual(exp.status_code, 200)
        wb = load_workbook(io.BytesIO(exp.content))
        headers = [cell.value for cell in wb["全部译文"][1]]
        self.assertEqual(headers, ["文件", "位置", "原文", "模型译文", "改成", "复核原因", "出现次数"])
        locations = [r[1].value for r in wb["全部译文"].iter_rows(min_row=2)]
        self.assertIn(f"图片文件 · {row['row_id']}", locations)

        # 修改并写回截图 PNG
        self.assertEqual(
            self.client.put(
                f"/api/tasks/{task_id}/review-edit/edits",
                json={"file": fentry["key"], "key": row["key"], "value": "系统设置"},
            ).status_code,
            200,
        )
        self.assertEqual(self.client.post(f"/api/tasks/{task_id}/review-edit/rewrite").status_code, 200)
        state = self._wait_rewrite(task_id)
        self.assertTrue(state.get("ok"), state)
        self.assertEqual(state["files"], [out_png.name])
        self.assertNotEqual(out_png.read_bytes(), before_bytes)

    # ── 3. writable == False 拦截（save + ask）─────────────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_unwritable_row_rejected_by_save_and_ask_but_allows_confirm(self) -> None:
        task_id = "svc-unwritable"
        self._run_mixed_pdf(task_id=task_id)

        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey = str(ledger["files"][0]["key"])
        unwritable_row = ledger["files"][0]["rows"][0]
        reason = "原文位于图片或不可安全擦除区域，无法原位改写"
        unwritable_row["writable"] = False
        unwritable_row["review"] = True
        unwritable_row["reason"] = reason
        store.update_ledger(task_id, ledger)

        # page 透传 writable=False
        page = self.client.get(f"/api/tasks/{task_id}/review-edit").json()
        row_view = next(r for r in page["files"][0]["rows"] if r["key"] == unwritable_row["key"])
        self.assertFalse(row_view["writable"])

        # save 修改文本被拒绝（HTTP 422）且携带 row.reason
        save_text = self.client.put(
            f"/api/tasks/{task_id}/review-edit/edits",
            json={"file": fkey, "key": unwritable_row["key"], "value": "强行改写"},
        )
        self.assertEqual(save_text.status_code, 422, save_text.text)
        self.assertIn(reason, save_text.json()["detail"])

        # save 保留原文也被拒绝（HTTP 422）
        save_keep = self.client.put(
            f"/api/tasks/{task_id}/review-edit/edits",
            json={"file": fkey, "key": unwritable_row["key"], "keep_source": True},
        )
        self.assertEqual(save_keep.status_code, 422, save_keep.text)
        self.assertIn(reason, save_keep.json()["detail"])

        # ask 按要求重译也被明确拒绝（HTTP 422）
        ask_resp = self.client.post(
            f"/api/tasks/{task_id}/review-edit/ask",
            json={"file": fkey, "key": unwritable_row["key"], "request": "改正式一点"},
        )
        self.assertEqual(ask_resp.status_code, 422, ask_resp.text)
        self.assertIn(reason, ask_resp.json()["detail"])

        # 点「没问题（confirm=True）」允许保存以消除告警
        confirm_resp = self.client.put(
            f"/api/tasks/{task_id}/review-edit/edits",
            json={"file": fkey, "key": unwritable_row["key"], "confirm": True},
        )
        self.assertEqual(confirm_resp.status_code, 200, confirm_resp.text)
        self.assertEqual(confirm_resp.json()["pending"], 1)

    # ── 4. 纯图像 PDF / 老版本无台账 PDF / 损坏 replay 降级 ────────────

    def test_pure_image_and_legacy_pdf_tasks_unavailable_without_error(self) -> None:
        # 4a) 老版本无台账 PDF 历史任务
        legacy_id = "legacy-pdf-no-ledger"
        self._register_history_task(legacy_id, surface="pdf", state="done")
        res_legacy = self.client.get(f"/api/tasks/{legacy_id}/review-edit/summary")
        self.assertEqual(res_legacy.status_code, 200, res_legacy.text)
        self.assertEqual(res_legacy.json()["available"], False)

        # 4b) 纯图像 PDF 任务（即使手动写了 editable_pages=0 的 ledger.json 也不开放入口）
        image_only_id = "pure-image-pdf"
        self._register_history_task(image_only_id, surface="pdf", state="done")
        store.write_json(
            store.task_dir(image_only_id) / store.LEDGER_NAME,
            {
                "schema_version": store.SCHEMA_VERSION,
                "task_id": image_only_id,
                "surface": "pdf",
                "flow": pdf_ledger.PDF_FLOW,
                "target_lang": "zh",
                "rewritable": False,
                "reason": "",
                "pdf_scope": {
                    "total_pages": 3,
                    "editable_pages": 0,
                    "image_pages": 3,
                    "other_uneditable_pages": 0,
                    "supported_routes": ["inplace", "screenshot"],
                },
                "files": [],
                "rewrites": [],
            },
        )
        res_img = self.client.get(f"/api/tasks/{image_only_id}/review-edit/summary")
        self.assertEqual(res_img.status_code, 200, res_img.text)
        self.assertEqual(res_img.json()["available"], False)

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_missing_pdf_replay_degrades_to_read_only(self) -> None:
        task_id = "svc-broken-replay"
        self._run_mixed_pdf(task_id=task_id)
        (store.task_dir(task_id) / pdf_ledger.PDF_REPLAY_NAME).unlink()

        summary = self.client.get(f"/api/tasks/{task_id}/review-edit/summary").json()
        self.assertTrue(summary["available"])
        self.assertFalse(summary["rewritable"])
        self.assertTrue(summary["reason"])

        page = self.client.get(f"/api/tasks/{task_id}/review-edit").json()
        self.assertFalse(page["rewritable"])

    # ── 5. 仅点「没问题」不重渲染 PDF，清除 issues 并转 done ────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_confirm_only_skips_pdf_rerender_clears_issues_and_marks_done(self) -> None:
        task_id = "svc-confirm-only"

        def translate_with_missing(texts, _prompt):
            return {t: ("" if t == "Plan de toiture" else LABELS.get(t, t)) for t in texts}

        _runner, prepared, _source_pdf, _out_dir = self._run_mixed_pdf(
            task_id=task_id,
            translate=translate_with_missing,
        )
        out_pdf = Path(prepared.record.translated_pdf_path)
        before_bytes = out_pdf.read_bytes()

        task_before = self.client.get(f"/api/tasks/{task_id}").json()
        self.assertEqual(task_before["state"], "completed_with_issues")
        self.assertTrue(task_before["result"].get("issues"))

        page = self.client.get(f"/api/tasks/{task_id}/review-edit").json()
        fkey = page["files"][0]["key"]
        review_rows = [r for r in page["files"][0]["rows"] if r["review"]]
        self.assertTrue(review_rows)

        for r in review_rows:
            resp = self.client.put(
                f"/api/tasks/{task_id}/review-edit/edits",
                json={"file": fkey, "key": r["key"], "confirm": True},
            )
            self.assertEqual(resp.status_code, 200, resp.text)

        # 确认 writeback.run 不会被调用，输出 PDF 逐字节不变
        with patch("core.formats.pdf.pdf_vector.writeback.run", side_effect=AssertionError("仅确认没问题不应触发 PDF 重渲染")):
            rw = self.client.post(f"/api/tasks/{task_id}/review-edit/rewrite")
            self.assertEqual(rw.status_code, 200, rw.text)
            state = self._wait_rewrite(task_id)

        self.assertTrue(state.get("ok"), state)
        self.assertEqual(state["files"], [])
        self.assertEqual(state["updated_pages"], {})
        self.assertEqual(out_pdf.read_bytes(), before_bytes)

        task_after = self.client.get(f"/api/tasks/{task_id}").json()
        self.assertEqual(task_after["state"], "done", task_after)
        self.assertEqual(task_after["result"].get("issues") or [], [])
        self.assertEqual(task_after["result"]["kpi"]["manual_edit_count"], 0)

    # ── 6. Excel 导出位置列、多页同原文精确导入、老表头兼容与不可写跳过 ─

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_excel_export_and_import_location_precision_legacy_header_and_unwritable_skip(self) -> None:
        task_id = "svc-excel-loc"
        self._run_two_page_inplace_pdf(task_id=task_id)

        # 将第 1 页特有行标记为不可写回，验证导出标注与导入跳过
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        file_name = str(ledger["files"][0]["name"])
        rows = ledger["files"][0]["rows"]
        p1_same = next(r for r in rows if r["page"] == 1 and r["source"] == "Plan de toiture")
        p2_same = next(r for r in rows if r["page"] == 2 and r["source"] == "Plan de toiture")
        unwritable = next(r for r in rows if r["page"] == 1 and r["source"] == "Zone nord niveau 1")
        unwritable["writable"] = False
        unwritable["review"] = True
        unwritable["reason"] = "擦掉原文会连带擦掉旁边的图形，无法原位改写"
        store.update_ledger(task_id, ledger)

        # 1) 导出：核对「位置」列与不可写回行标注
        exp = self.client.get(f"/api/tasks/{task_id}/review-edit/export")
        self.assertEqual(exp.status_code, 200, exp.text)
        wb = load_workbook(io.BytesIO(exp.content))
        visible = [sheet.title for sheet in wb.worksheets if sheet.sheet_state == "visible"]
        self.assertEqual(visible, ["需复核", "全部译文"])
        all_sheet = wb["全部译文"]
        headers = [cell.value for cell in all_sheet[1]]
        self.assertEqual(headers, ["文件", "位置", "原文", "模型译文", "改成", "复核原因", "出现次数"])

        expected_p2_loc = f"第 2 页 · {p2_same['row_id']}"
        expected_unw_loc = f"第 1 页 · {unwritable['row_id']}"
        found_p2 = False
        found_unw = False
        for row_cells in all_sheet.iter_rows(min_row=2):
            loc_val = row_cells[1].value
            if loc_val == expected_p2_loc:
                row_cells[4].value = "第二页屋顶平面图"
                found_p2 = True
            elif loc_val == expected_unw_loc:
                self.assertIn("无法原位改写", str(row_cells[5].value or ""))
                # 故意给不可写行填「改成」，验证导入时静默跳过不崩溃
                row_cells[4].value = "试图修改不可写行"
                found_unw = True
        self.assertTrue(found_p2 and found_unw)

        buf = io.BytesIO()
        wb.save(buf)
        imp_resp = self.client.post(
            f"/api/tasks/{task_id}/review-edit/import",
            json={"data": base64.b64encode(buf.getvalue()).decode("ascii")},
        )
        self.assertEqual(imp_resp.status_code, 200, imp_resp.text)
        imp = imp_resp.json()
        self.assertEqual(imp["rows"], 1, imp)
        self.assertEqual(imp.get("skipped"), 1, imp)

        # 精确命中第 2 页行，绝不误改第 1 页同原文行
        page = self.client.get(f"/api/tasks/{task_id}/review-edit").json()
        rows_by_key = {r["key"]: r for r in page["files"][0]["rows"]}
        self.assertEqual(rows_by_key[p2_same["key"]]["current"], "第二页屋顶平面图")
        self.assertTrue(rows_by_key[p2_same["key"]]["pending"])
        self.assertEqual(rows_by_key[p1_same["key"]]["current"], "屋面平面图")
        self.assertFalse(rows_by_key[p1_same["key"]]["pending"])
        self.assertFalse(rows_by_key[unwritable["key"]]["pending"])

        # 2) 老表头（无「位置」列）向后兼容，按 (文件, 原文) 匹配
        self.client.delete(f"/api/tasks/{task_id}/review-edit/edits")
        legacy_wb = Workbook()
        sheet = legacy_wb.active
        assert sheet is not None
        sheet.title = "全部译文"
        sheet.append(["文件", "原文", "模型译文", "改成", "复核原因", "出现次数"])
        sheet.append([file_name, "Zone sud niveau 2", "南侧二层区域", "南区二层", "", 1])
        sheet.append([file_name, "Zone nord niveau 1", "北侧一层区域", "不可写应跳过", "", 1])
        legacy_buf = io.BytesIO()
        legacy_wb.save(legacy_buf)
        legacy_imp = self.client.post(
            f"/api/tasks/{task_id}/review-edit/import",
            json={"data": base64.b64encode(legacy_buf.getvalue()).decode("ascii")},
        )
        self.assertEqual(legacy_imp.status_code, 200, legacy_imp.text)
        self.assertEqual(legacy_imp.json()["rows"], 1)
        self.assertEqual(legacy_imp.json().get("skipped"), 1)

        page2 = self.client.get(f"/api/tasks/{task_id}/review-edit").json()
        south = next(r for r in page2["files"][0]["rows"] if r["source"] == "Zone sud niveau 2")
        self.assertEqual(south["current"], "南区二层")
        self.assertTrue(south["pending"])

    # ── 7. 写回结果 overflow_count / skipped_count / warnings 透传 ──────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_rewrite_propagates_overflow_skipped_and_warnings_in_status(self) -> None:
        task_id = "svc-warnings"
        self._run_mixed_pdf(task_id=task_id)
        page = self.client.get(f"/api/tasks/{task_id}/review-edit").json()
        fkey = page["files"][0]["key"]
        row = next(r for r in page["files"][0]["rows"] if r["source"] == "Plan de toiture")

        self.client.put(
            f"/api/tasks/{task_id}/review-edit/edits",
            json={"file": fkey, "key": row["key"], "value": "超长译文测试"},
        )
        fake_outcome = pdf_rewrite.PdfRewriteOutcome(
            written=["mixed_ZH.pdf"],
            result={},
            applied={fkey: {row["key"]: "超长译文测试"}},
            updated_pages={fkey: [1]},
            overflow_count=2,
            skipped_count=1,
            warnings=[
                {
                    "kind": "overflow",
                    "page": 1,
                    "row_key": row["key"],
                    "source": row["source"],
                    "edited": True,
                    "message": "第 1 页有译文空间偏紧，已缩小或溢出写入，建议打开检查",
                },
                {
                    "kind": "no_fit",
                    "page": 1,
                    "row_key": "p1:R0099",
                    "source": "Other",
                    "edited": True,
                    "message": "第 1 页：修改后的译文空间放不下，这一条仍保留原文，请缩短译文",
                },
            ],
            changed_count=1,
            edited_count=1,
            confirmed_count=0,
            manual_count=1,
            remembered=1,
        )
        with patch("core.formats.pdf.review_edit.pdf_rewrite.rewrite", return_value=fake_outcome) as mock_rw:
            resp = self.client.post(f"/api/tasks/{task_id}/review-edit/rewrite")
            self.assertEqual(resp.status_code, 200, resp.text)
            state = self._wait_rewrite(task_id)

        mock_rw.assert_called_once()
        kwargs = mock_rw.call_args.kwargs
        self.assertIs(kwargs["task_manager"], self.app.state.task_manager)
        self.assertTrue(kwargs["acquire_lock"])

        # summary 与 page 均透传 overflow_count / skipped_count / warnings / updated_pages
        self.assertTrue(state["ok"])
        self.assertEqual(state["overflow_count"], 2)
        self.assertEqual(state["skipped_count"], 1)
        self.assertEqual(state["updated_pages"], {fkey: [1]})
        self.assertEqual(len(state["warnings"]), 2)

        page_rw = self.client.get(f"/api/tasks/{task_id}/review-edit").json()["rewrite"]
        self.assertEqual(page_rw["overflow_count"], 2)
        self.assertEqual(page_rw["skipped_count"], 1)
        self.assertEqual(len(page_rw["warnings"]), 2)

    # ── 8. 「按要求重译」（ReviewAskService）PDF 联调 ───────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_review_ask_on_pdf_reads_profile_source_lang_and_skips_unwritable_similar(self) -> None:
        task_id = "svc-pdf-ask"
        self._run_two_page_inplace_pdf(task_id=task_id)

        # 写入文档 profile，并把一条同原文行设为可写、另一条相似行设为不可写
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        ledger["profile"] = "法文建筑屋面与防火分区施工图"
        fkey = str(ledger["files"][0]["key"])
        rows = ledger["files"][0]["rows"]
        p1_row = next(r for r in rows if r["page"] == 1 and r["source"] == "Plan de toiture")
        p2_row = next(r for r in rows if r["page"] == 2 and r["source"] == "Plan de toiture")
        # 追加一条含相同原文但不可写的模拟行，确认 _similar 自动排除
        unwritable_clone = {
            **p2_row,
            "key": "p2:R0099",
            "row_id": "R0099",
            "writable": False,
            "reason": "原文位于图片或不可安全擦除区域，无法原位改写",
        }
        rows.append(unwritable_clone)
        store.update_ledger(task_id, ledger)

        engine = _FakeAskEngine()
        with patch("core.engine_dispatcher.build_role_engine", return_value=engine):
            start_resp = self.client.post(
                f"/api/tasks/{task_id}/review-edit/ask",
                json={"file": fkey, "key": p1_row["key"], "request": "Plan de toiture 都译成屋顶平面图"},
            )
            self.assertEqual(start_resp.status_code, 200, start_resp.text)

            deadline = time.monotonic() + 15
            ask_state = None
            while time.monotonic() < deadline:
                page = self.client.get(f"/api/tasks/{task_id}/review-edit").json()
                cur = next(r for r in page["files"][0]["rows"] if r["key"] == p1_row["key"])
                if (cur.get("ask") or {}).get("state") == "ready":
                    ask_state = cur["ask"]
                    break
                time.sleep(0.05)
            self.assertIsNotNone(ask_state, "ask did not finish")
            assert ask_state is not None
            self.assertEqual(ask_state["translation"], "屋顶平面图")
            # 确认 ledger.profile 进入了系统提示
            self.assertTrue(_FakeAskEngine.chats)
            self.assertIn("法文建筑屋面与防火分区施工图", _FakeAskEngine.chats[0][0])
            # 确认只找到可写的 p2_row，不包含 writable=False 的 p2:R0099
            self.assertEqual(ask_state["similar"]["count"], 1)

            # 一起改 + 采用
            batch_resp = self.client.post(
                f"/api/tasks/{task_id}/review-edit/ask/batch",
                json={"file": fkey, "key": p1_row["key"]},
            )
            self.assertEqual(batch_resp.status_code, 200, batch_resp.text)
            batch_items = None
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                page = self.client.get(f"/api/tasks/{task_id}/review-edit").json()
                cur = next(r for r in page["files"][0]["rows"] if r["key"] == p1_row["key"])
                batch = (cur.get("ask") or {}).get("batch") or {}
                if batch.get("state") == "ready":
                    batch_items = batch["items"]
                    break
                time.sleep(0.05)
            self.assertIsNotNone(batch_items)
            assert batch_items is not None
            self.assertEqual([item["key"] for item in batch_items], [p2_row["key"]])

            adopt = self.client.post(
                f"/api/tasks/{task_id}/review-edit/ask/batch/adopt",
                json={"file": fkey, "key": p1_row["key"], "items": [{"file": fkey, "key": p2_row["key"]}]},
            )
            self.assertEqual(adopt.status_code, 200, adopt.text)
            self.assertEqual(adopt.json(), {"adopted": 1})

            # 确认确定（settle）可以正常读取 pdf_replay.json 的 source_lang（fr）不报错
            settle = self.client.post(
                f"/api/tasks/{task_id}/review-edit/ask/settle",
                json={"file": fkey, "key": p1_row["key"], "accept": True, "picks": []},
            )
            self.assertEqual(settle.status_code, 200, settle.text)

    # ── 9. surfaces 与 task_manager 通用录制器隔离 ──────────────────────

    def test_surfaces_and_task_manager_recorder_isolation(self) -> None:
        self.assertTrue(review_edit_supported("pdf"))
        self.assertTrue(review_edit_supported("word"))
        self.assertTrue(review_edit_supported("excel"))
        self.assertTrue(review_edit_supported("ext:subtitle"))
        self.assertFalse(review_edit_supported("tm_clean"))

        self.assertFalse(uses_generic_review_recorder("pdf"))
        self.assertTrue(uses_generic_review_recorder("word"))
        self.assertTrue(uses_generic_review_recorder("excel"))
        self.assertTrue(uses_generic_review_recorder("ext:subtitle"))

        manager = self.app.state.task_manager
        dummy_runner = SimpleNamespace()
        dummy_prepared = SimpleNamespace(
            surface="pdf",
            source_path=str(self.root / "x.pdf"),
            source_lang="auto",
            settings=_make_settings(),
            options=SimpleNamespace(untranslated_only=False, resume_output_dir=""),
            files=[],
        )
        manager._attach_review_recorder("pdf-no-generic-rec", dummy_prepared, dummy_runner)
        self.assertFalse(hasattr(dummy_runner, "review_recorder"))
        self.assertNotIn("pdf-no-generic-rec", manager._review_recorders)


if __name__ == "__main__":
    unittest.main()
