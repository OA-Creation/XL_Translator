"""PDF 原位替换与截图原位「复核译文」台账持久化测试（PR 1）。

L1 自动化测试：不调用真实模型、不访问网络，使用隔离的 APP_DATA_DIR，覆盖：
1. 端到端旁路一致性：开启台账落盘前后输出 PDF 页数与逐页文本/结构完全一致；
2. 混合 PDF（原位成功 + 原位失败 kept_original + 图像翻译 + 跳过 + 模拟 ROUTE_WORD 变页数偏移）：
   校验 output_page_index、output_page_count、pdf_scope、editable_page_numbers、image_page_numbers、
   source_sha256、p{page}:{row_id} 独立键、review 仅标需复核行、writable=False 对
   source_not_removable / graphics_nearby 生效、书签章节 position；
3. 截图原位替换：验证 route="screenshot"、p1:{row_id} 与持久化 manifest.json；
4. 过程目录清理耐受：删除 logs/process/<run> 后，review-edits/<task_id>/ 完整独立且
   manifest_sha256 匹配，且不复制源 PDF 或整页 PNG；
5. 纯图像 PDF 与非可写回终态降级、以及台账异常不拖垮主任务。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw, ImageFont

from core.api_scheduler import WeightedApiScheduler
from core.model_roles import (
    ROLE_IMAGE,
    SOURCE_INDEPENDENT,
    resolve_effective_model_config,
)
from core.formats.pdf.pdf_image_translation import (
    PDF_PAGE_STATUS_SKIPPED_OVERSIZE,
    SOURCE_TYPE_IMAGE,
    PdfFileItem,
    PdfFileRecord,
    PdfImageTranslationRunner,
    PdfPageRecord,
    _PreparedPdfFile,
    max_page_generation_attempts,
)
from core.formats.pdf.pdf_vector import InplaceHooks, find_cjk_font
from core.formats.pdf.review_edit import pdf_ledger
from core.review_edit import store
from core.review_edit.surfaces import review_edit_supported, uses_generic_review_recorder
from settings import AppSettings, PdfSettings
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_pdf_image_translation import _png_bytes, _RecordingImageClient

fitz = pytest.importorskip("fitz")

A4 = (595.276, 841.89)
A2 = (1190.551, 1683.78)

LABELS = {
    "Plan de toiture": "屋面平面图",
    "Mur coupe feu 1 heure": "1小时防火墙",
    "Détection automatique d'incendie": "自动火灾探测",
}


def _make_settings(*, route: str = "auto", target: str = "zh", extra: dict | None = None) -> AppSettings:
    settings = AppSettings(target_lang=target)
    settings.pdf = PdfSettings.model_validate({"target_lang": target, "translation_route": route, **(extra or {})})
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


def _write_pdf(
    path: Path,
    sizes: list[tuple[float, float]],
    *,
    with_text: list[bool],
    blank: tuple[int, ...] = (),
    scan: tuple[int, ...] = (),
    toc: list[list] | None = None,
) -> None:
    doc = fitz.open()
    for index, ((w, h), text) in enumerate(zip(sizes, with_text, strict=True)):
        page = doc.new_page(width=w, height=h)
        if index in blank:
            continue
        if index in scan:
            pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), 0)
            pix.clear_with(200)
            page.insert_image(page.rect, pixmap=pix)
            continue
        page.draw_line((40, 200), (w - 40, 200), color=(1, 0, 0), width=1)
        if text:
            y = 120
            for label in LABELS:
                page.insert_text((60, y), label, fontsize=14)
                y += 30
    if toc:
        doc.set_toc(toc)
    doc.save(path)
    doc.close()


def _pdf_page_signature(pdf_path: Path) -> list[dict]:
    with fitz.open(pdf_path) as doc:
        return [
            {
                "width": round(page.rect.width, 2),
                "height": round(page.rect.height, 2),
                "text": page.get_text("text"),
                "drawings": len(page.get_drawings()),
                "images": len(page.get_images(full=True)),
            }
            for page in doc
        ]


def _make_screenshot_image(path: Path) -> dict[str, tuple[int, int, int, int]]:
    im = Image.new("RGB", (900, 500), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    font = ImageFont.load_default(32)
    lines = (
        ("Les semelles sont coulées", 60, 80),
        ("Plan de coffrage niveau 2", 60, 200),
    )
    boxes: dict[str, tuple[int, int, int, int]] = {}
    for text, x, y in lines:
        draw.text((x, y), text, font=font, fill=(20, 20, 20))
        boxes[text] = draw.textbbox((x, y), text, font=font)
    im.save(path)
    return boxes


def _fake_ocr_reader(boxes: dict[str, tuple[int, int, int, int]], source_width: int):
    def read(gray, progress=None, **_kw):
        if progress:
            progress(1, 1)
        k = gray.size[0] / source_width
        return [
            {
                "origin": "ocr",
                "source_text": text,
                "display_box": [v * k for v in box],
                "display_rotation": 0,
                "words": None,
                "ocr_score": 0.98,
                "source_passes": ["ppocr_h"],
                "clipped": False,
                "engine": "ppocr",
            }
            for text, box in boxes.items()
        ]

    return read


class PdfReviewLedgerTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _run_pdf_runner(
        self,
        source_pdf: Path,
        *,
        out_dir: Path,
        page_count: int,
        route: str = "auto",
        hooks: InplaceHooks | None = None,
        extra: dict | None = None,
    ) -> tuple[PdfImageTranslationRunner, _PreparedPdfFile]:
        settings = _make_settings(route=route, target="zh", extra=extra)
        client = _RecordingImageClient(_png_bytes(2481, 3508))
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name=source_pdf.stem, size_kb=1.0, page_count=page_count)],
            settings,
            source_root=source_pdf.parent,
            image_client=client,
            task_logger_enabled=False,
            inplace_hooks=hooks or _make_hooks(),
        )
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
        return runner, prepared

    # ── 1. 端到端旁路一致性测试 ────────────────────────────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_sidecar_ledger_does_not_alter_output_pdf(self) -> None:
        source_pdf = self.root / "drawing.pdf"
        _write_pdf(source_pdf, [A4, A2], with_text=[False, True], scan=(0,))

        _runner_a, prep_a = self._run_pdf_runner(source_pdf, out_dir=self.root / "out_a", page_count=2)
        sig_without_ledger = _pdf_page_signature(Path(prep_a.record.translated_pdf_path))

        runner_b, prep_b = self._run_pdf_runner(source_pdf, out_dir=self.root / "out_b", page_count=2)
        saved_dir = pdf_ledger.save(
            runner_b,
            task_id="pdf-sidecar-check",
            state="completed",
            result={"output_dir": str(self.root / "out_b")},
        )
        self.assertIsNotNone(saved_dir)
        sig_with_ledger = _pdf_page_signature(Path(prep_b.record.translated_pdf_path))

        self.assertEqual(len(sig_without_ledger), len(sig_with_ledger))
        self.assertEqual(sig_without_ledger, sig_with_ledger)
        # PR 3a 已放开 surfaces.py 中的 "pdf"，但 PDF 不挂通用 ReviewRecorder
        self.assertTrue(review_edit_supported("pdf"))
        self.assertFalse(uses_generic_review_recorder("pdf"))

    # ── 2. 混合 PDF + ROUTE_WORD 变页数偏移 + review / writable 语义 ──

    def test_mixed_pdf_word_page_offset_scope_review_and_writable(self) -> None:
        source_pdf = self.root / "mixed.pdf"
        _write_pdf(
            source_pdf,
            [A4, A4, A2, A2, A4, A4],
            with_text=[True, True, True, True, False, False],
            scan=(4,),
            blank=(5,),
            toc=[[1, "1. Structure", 1], [2, "1.2 Toiture", 3]],
        )
        out_dir = self.root / "mixed_out"
        process_dir = self.root / "logs_process" / "run_001"
        translated_dir = process_dir / "_pdf_pages" / "translated_pages" / "mixed"
        translated_dir.mkdir(parents=True, exist_ok=True)

        # 构造模拟的 ROUTE_WORD 段 PDF（源 PDF 第 1-2 页共 2 页，但转回 Word 段只有 1 页，造成后续页码整体 -1 偏移）
        word_seg_pdf = translated_dir / "word_seg_1.pdf"
        doc = fitz.open()
        p = doc.new_page(width=A4[0], height=A4[1])
        p.insert_text((60, 100), "Word segment merged to 1 page", fontsize=12)
        doc.save(word_seg_pdf)
        doc.close()

        # 构造第 3 页原位替换成功产物（含多类行：正常通过 / 未译 / 术语复核 / 溢出 / source_not_removable / graphics_nearby / keep_source）
        p3_dir = translated_dir / "inplace" / "page_0003"
        p3_dir.mkdir(parents=True, exist_ok=True)
        p3_pdf = p3_dir / "page_inplace.pdf"
        doc = fitz.open()
        p = doc.new_page(width=A2[0], height=A2[1])
        p.insert_text((60, 100), "Page 3 inplace translated", fontsize=14)
        doc.save(p3_pdf)
        doc.close()

        manifest_p3 = {
            "dpi": 200,
            "page_rect": [0, 0, A2[0], A2[1]],
            "page_rotation": 0,
            "summary": {"scene_profile": "工业厂房结构施工图"},
            "rows": [
                {
                    "id": "R0001",
                    "origin": "native",
                    "source_text": "Plan de toiture",
                    "translation": "屋面平面图",
                    "decision": "write",
                    "decision_reason": "model",
                    "display_box": [10, 10, 200, 40],
                    "line_boxes": [[10, 10, 200, 40]],
                    "math_atoms": [],
                },
                {
                    "id": "R0002",
                    "origin": "native",
                    "source_text": "DN 100",
                    "translation": "DN 100",
                    "decision": "keep_source",
                    "decision_reason": "retained_identifier",
                    "display_box": [10, 50, 100, 80],
                },
                {
                    "id": "R0003",
                    "origin": "native",
                    "source_text": "COUPURE GÉNÉRALE",
                    "translation": "总开关",
                    "decision": "write",
                    "decision_reason": "model",
                    "term_review": "记忆库设定译法为「总断路器」",
                    "display_box": [10, 90, 220, 120],
                },
                {
                    "id": "R0004",
                    "origin": "native",
                    "source_text": "Long engineering specification text",
                    "translation": "很长的工程规范说明文字",
                    "decision": "write",
                    "decision_reason": "model",
                    "display_box": [10, 130, 180, 160],
                },
                {
                    "id": "R0005",
                    "origin": "native",
                    "source_text": "Untranslated phrase",
                    "translation": "Untranslated phrase",
                    "decision": "review",
                    "decision_reason": "model_missing",
                    "display_box": [10, 170, 200, 200],
                },
                {
                    "id": "R0006",
                    "origin": "ocr",
                    "source_text": "Logo text on bitmap",
                    "translation": "位图标志文字",
                    "decision": "write",
                    "decision_reason": "model",
                    "display_box": [10, 210, 200, 240],
                },
                {
                    "id": "R0007",
                    "origin": "ocr",
                    "source_text": "Curved text near symbol",
                    "translation": "Curved text near symbol",
                    "decision": "keep_source",
                    "decision_reason": "graphics_nearby",
                    "display_box": [10, 250, 200, 280],
                },
                {
                    "id": "R0008",
                    "origin": "native",
                    "source_text": "Narrow cell label",
                    "translation": "很长导致放不下的单元格标签",
                    "decision": "write",
                    "decision_reason": "model",
                    "display_box": [10, 290, 100, 310],
                },
            ],
        }
        writeback_p3 = {
            "written": [
                {"id": "R0001", "fit": "normal"},
                {"id": "R0003", "fit": "normal"},
                {"id": "R0004", "fit": "overflow"},
            ],
            "skipped": [
                {"id": "R0006", "reason": "source_not_removable"},
                {"id": "R0008", "reason": "no_fit"},
            ],
        }
        (p3_dir / "manifest.json").write_text(json.dumps(manifest_p3, ensure_ascii=False), encoding="utf-8")
        (p3_dir / "writeback.json").write_text(json.dumps(writeback_p3, ensure_ascii=False), encoding="utf-8")

        # 第 5 页为图像翻译页
        p5_img = translated_dir / "page_005.png"
        p5_img.write_bytes(_png_bytes(400, 600))

        # 源副本供装订直传（第 4 页 kept_original 和第 6 页空白跳过页）
        source_copy = process_dir / "source_copy.pdf"
        shutil.copy2(source_pdf, source_copy)

        record = PdfFileRecord(
            name="mixed.pdf",
            source_path=str(source_pdf),
            relative_path="mixed.pdf",
            source_copy_path=str(source_copy),
            page_count=6,
            word_segments=[
                {
                    "segment": 1,
                    "first_page": 1,
                    "last_page": 2,
                    "pdf_path": str(word_seg_pdf),
                    "status": "done",
                }
            ],
            pages=[
                PdfPageRecord(page_number=1, source_image_path="", word_requested=True, word_segment=1, word_status="done"),
                PdfPageRecord(page_number=2, source_image_path="", word_requested=True, word_segment=1, word_status="done"),
                PdfPageRecord(
                    page_number=3,
                    source_image_path="",
                    page_width_pt=A2[0],
                    page_height_pt=A2[1],
                    skipped_oversize=True,
                    inplace_requested=True,
                    inplace_status="done",
                    inplace_pdf_path=str(p3_pdf),
                    status=PDF_PAGE_STATUS_SKIPPED_OVERSIZE,
                ),
                PdfPageRecord(
                    page_number=4,
                    source_image_path="",
                    page_width_pt=A2[0],
                    page_height_pt=A2[1],
                    skipped_oversize=True,
                    inplace_requested=True,
                    inplace_status="kept_original",
                    inplace_message="自检没有通过，这一页保留原样",
                    status=PDF_PAGE_STATUS_SKIPPED_OVERSIZE,
                ),
                PdfPageRecord(
                    page_number=5,
                    source_image_path="",
                    translated_image_path=str(p5_img),
                    page_width_pt=A4[0],
                    page_height_pt=A4[1],
                    status="success",
                ),
                PdfPageRecord(
                    page_number=6,
                    source_image_path="",
                    page_width_pt=A4[0],
                    page_height_pt=A4[1],
                    skipped_oversize=True,
                    blank_page=True,
                    status=PDF_PAGE_STATUS_SKIPPED_OVERSIZE,
                ),
            ],
        )

        settings = _make_settings(route="auto", target="zh")
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name="mixed", size_kb=1.0, page_count=6)],
            settings,
            source_root=self.root,
            task_logger_enabled=False,
        )
        out_pdf = out_dir / "mixed_ZH.pdf"
        compressed_pdf = out_dir / "mixed_ZH_compressed.pdf"
        prepared = _PreparedPdfFile(
            item=PdfFileItem(path=source_pdf, name="mixed", size_kb=1.0, page_count=6),
            relative_pdf=Path("mixed.pdf"),
            record=record,
            source_pages_dir=process_dir / "source_pages",
            translated_pages_dir=translated_dir,
            review_candidates_dir=process_dir / "review_candidates",
            translated_pdf_path=out_pdf,
            compressed_pdf_path=compressed_pdf,
            app_managed=True,
            final_output_dir=out_dir,
        )
        runner._prepared_files = [prepared]
        runner._record_inplace_review_meta(
            str(source_pdf),
            3,
            route="inplace",
            manifest_path=str(p3_dir / "manifest.json"),
            writeback_path=str(p3_dir / "writeback.json"),
            paint_raster=False,
            source_lang="fr",
            inplace_pdf_path=str(p3_pdf),
            scene_profile="工业厂房结构施工图",
        )
        # 真实运行 _assemble_translated_pdf，验证高清 + 压缩装配下的 output_page_index 追踪
        runner._assemble_translated_pdf(record, out_pdf, compressed=False)
        runner._assemble_translated_pdf(record, compressed_pdf, compressed=True)
        record.translated_pdf_path = str(out_pdf)
        record.compressed_pdf_path = str(compressed_pdf)

        manifest_file = process_dir / "pdf_translation_manifest.json"
        manifest_file.write_text("{}", encoding="utf-8")

        task_id = "mixed-pdf-task"
        saved_dir = pdf_ledger.save(
            runner,
            task_id=task_id,
            state="completed_with_issues",
            result={"output_dir": str(out_dir), "manifest_path": str(manifest_file)},
        )
        self.assertIsNotNone(saved_dir)

        # 校验 ledger.json
        ledger = store.load_ledger(task_id)
        self.assertIsNotNone(ledger)
        assert ledger is not None
        self.assertEqual(ledger["surface"], "pdf")
        self.assertEqual(ledger["flow"], "pdf_pages")
        self.assertTrue(ledger["rewritable"])
        self.assertEqual(ledger["reason"], "")
        self.assertEqual(ledger["profile"], "工业厂房结构施工图")
        self.assertEqual(
            ledger["pdf_scope"],
            {
                "total_pages": 6,
                "editable_pages": 1,
                "image_pages": 1,
                "other_uneditable_pages": 4,  # 2 页 Word + 1 页 kept_original + 1 页空白跳过
                "supported_routes": ["inplace", "screenshot", "babeldoc"],
            },
        )
        self.assertEqual(len(ledger["files"]), 1)
        fentry = ledger["files"][0]
        self.assertEqual(fentry["editable_page_numbers"], [3])
        self.assertEqual(fentry["image_page_numbers"], [5])
        self.assertEqual(fentry["source_sha256"], store.sha256_of(source_pdf))
        self.assertEqual(fentry["compressed_output_path"], str(compressed_pdf))

        rows = {row["key"]: row for row in fentry["rows"]}
        self.assertEqual(set(rows), {f"p3:R000{i}" for i in range(1, 9)})

        # 正常通过的写入行与保留编号行：review=False，writable=True
        self.assertFalse(rows["p3:R0001"]["review"])
        self.assertTrue(rows["p3:R0001"]["writable"])
        self.assertFalse(rows["p3:R0001"]["kept"])
        self.assertIsNone(rows["p3:R0001"]["issue"])

        self.assertFalse(rows["p3:R0002"]["review"])
        self.assertTrue(rows["p3:R0002"]["writable"])
        self.assertTrue(rows["p3:R0002"]["kept"])

        # 术语复核 / 溢出 / 未译：review=True，writable=True，带页码与书签章节 position
        self.assertTrue(rows["p3:R0003"]["review"])
        self.assertTrue(rows["p3:R0003"]["writable"])
        self.assertEqual(rows["p3:R0003"]["issue"]["kind"], "term")
        self.assertEqual(
            rows["p3:R0003"]["issue"]["position"],
            {"kind": "page", "page": 3, "section_path": ["1. Structure", "1.2 Toiture"]},
        )

        self.assertTrue(rows["p3:R0004"]["review"])
        self.assertTrue(rows["p3:R0004"]["writable"])
        self.assertEqual(rows["p3:R0004"]["issue"]["kind"], "overflow")

        self.assertTrue(rows["p3:R0005"]["review"])
        self.assertTrue(rows["p3:R0005"]["writable"])
        self.assertTrue(rows["p3:R0005"]["kept"])
        self.assertEqual(rows["p3:R0005"]["issue"]["kind"], "untranslated")

        # 不可擦除行：source_not_removable 与 graphics_nearby 必须标 writable=False + 清晰中文原因
        self.assertTrue(rows["p3:R0006"]["review"])
        self.assertFalse(rows["p3:R0006"]["writable"])
        self.assertIn("无法原位改写", rows["p3:R0006"]["reason"])

        self.assertTrue(rows["p3:R0007"]["review"])
        self.assertFalse(rows["p3:R0007"]["writable"])
        self.assertIn("图形", rows["p3:R0007"]["reason"])
        self.assertIn("无法原位改写", rows["p3:R0007"]["reason"])

        # no_fit 是空间不足放不下，用户改短译文后可以写回 → writable=True
        self.assertTrue(rows["p3:R0008"]["review"])
        self.assertTrue(rows["p3:R0008"]["writable"])
        self.assertTrue(rows["p3:R0008"]["kept"])

        # 校验 pdf_replay.json：第 1-2 页 Word 合并为 1 页，所以总输出页数 = 5，第 3 页的 output_page_index = 1（而非 2）
        replay = pdf_ledger.load_pdf_replay(task_id)
        self.assertIsNotNone(replay)
        assert replay is not None
        self.assertEqual(replay["schema_version"], 1)
        self.assertEqual(replay["target_lang"], "zh")
        self.assertEqual(replay["render_settings"]["font_style"], "sans")
        self.assertEqual(replay["render_settings"]["fit"], {"default_scale": 1.0, "min_scale": 0.4})
        self.assertEqual(replay["manifest_path"], str(manifest_file))

        rfile = replay["files"][fentry["key"]]
        self.assertEqual(rfile["source_type"], "pdf")
        self.assertEqual(rfile["output_page_count"], 5)
        with fitz.open(out_pdf) as out_doc:
            self.assertEqual(len(out_doc), 5)
        # 仅入账第 3 页；第 4 页 kept_original 不入账
        self.assertEqual(list(rfile["pages"].keys()), ["3"])
        p3_replay = rfile["pages"]["3"]
        self.assertEqual(p3_replay["route"], "inplace")
        self.assertEqual(p3_replay["source_page_index"], 2)
        self.assertEqual(p3_replay["output_page_index"], 1)
        self.assertFalse(p3_replay["paint_raster"])
        self.assertEqual(p3_replay["source_lang"], "fr")
        self.assertEqual(p3_replay["inplace_pdf_path"], str(p3_pdf))

        # ── 4. 过程目录清理耐受测试 ────────────────────────────────────
        shutil.rmtree(process_dir)
        self.assertFalse(process_dir.exists())

        # 删除 logs/process 后，review-edits/<task_id>/ 完整独立且 manifest_sha256 精确匹配
        reloaded_ledger = store.load_ledger(task_id)
        reloaded_replay = pdf_ledger.load_pdf_replay(task_id)
        self.assertIsNotNone(reloaded_ledger)
        self.assertIsNotNone(reloaded_replay)
        loaded_manifest = pdf_ledger.load_page_manifest(
            task_id,
            p3_replay["manifest_relpath"],
            expected_sha256=p3_replay["manifest_sha256"],
        )
        self.assertIsNotNone(loaded_manifest)
        assert loaded_manifest is not None
        self.assertEqual(len(loaded_manifest["rows"]), 8)
        self.assertEqual(loaded_manifest["rows"][0]["math_atoms"], [])
        self.assertEqual(loaded_manifest["rows"][6]["decision_reason"], "graphics_nearby")

        # 严禁复制源 PDF 或整页 PNG 到 review-edits/<task_id>/
        # （scan-runner.pickle 是重建任务用的页记录，每个结束的 PDF 任务都有，不含文件和页图。）
        saved_files = [p.name for p in store.task_dir(task_id).rglob("*") if p.is_file() and p.name != "scan-runner.pickle"]
        self.assertFalse(any(name.lower().endswith((".pdf", ".png", ".jpg", ".pickle")) for name in saved_files), saved_files)

    # ── 3. 截图原位替换测试 ────────────────────────────────────────────

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_screenshot_inplace_persists_ledger_and_manifest(self) -> None:
        img_path = self.root / "chat_shot.png"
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
                    name="chat_shot",
                    size_kb=1.0,
                    page_count=1,
                    source_type=SOURCE_TYPE_IMAGE,
                    relative_path="chat_shot.png",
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
        process_dir = self.root / "shot_process"
        translated_dir = process_dir / "translated_pages"
        source_copy = process_dir / "source_pages" / "page_1.png"
        source_copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(img_path, source_copy)

        record = PdfFileRecord(
            name="chat_shot.png",
            source_path=str(img_path),
            relative_path="chat_shot.png",
            source_type=SOURCE_TYPE_IMAGE,
            page_count=1,
        )
        page = PdfPageRecord(
            page_number=1,
            source_image_path=str(source_copy),
            file_name="chat_shot.png",
            source_width_px=src_w,
            source_height_px=src_h,
        )
        record.pages.append(page)
        prepared = _PreparedPdfFile(
            item=runner._files[0],
            relative_pdf=Path("chat_shot.png"),
            record=record,
            source_pages_dir=source_copy.parent,
            translated_pages_dir=translated_dir,
            review_candidates_dir=process_dir / "review_candidates",
            translated_pdf_path=out_dir / "chat_shot_ZH.pdf",
            compressed_pdf_path=out_dir / "chat_shot_ZH_compressed.pdf",
            app_managed=True,
            final_output_dir=out_dir,
        )
        runner._prepared_files = [prepared]

        note = runner._translate_screenshot(
            page,
            translated_dir,
            "chat_shot.png",
        )
        self.assertEqual(note, "")
        self.assertEqual(page.status, "success")
        runner._finalize_image_record(record, prepared)
        self.assertTrue(Path(record.translated_image_path).is_file())

        task_id = "screenshot-inplace-task"
        saved_dir = pdf_ledger.save(
            runner,
            task_id=task_id,
            state="completed",
            result={"output_dir": str(out_dir)},
        )
        self.assertIsNotNone(saved_dir)

        # 删除过程目录后依然完整独立
        shutil.rmtree(process_dir)

        ledger = store.load_ledger(task_id)
        replay = pdf_ledger.load_pdf_replay(task_id)
        self.assertIsNotNone(ledger)
        self.assertIsNotNone(replay)
        assert ledger is not None and replay is not None

        self.assertTrue(ledger["rewritable"])
        self.assertEqual(ledger["pdf_scope"]["total_pages"], 1)
        self.assertEqual(ledger["pdf_scope"]["editable_pages"], 1)
        self.assertEqual(ledger["pdf_scope"]["image_pages"], 0)
        fentry = ledger["files"][0]
        self.assertEqual(fentry["editable_page_numbers"], [1])
        self.assertEqual(fentry["output_path"], record.translated_image_path)
        self.assertTrue(fentry["rows"])
        self.assertTrue(all(row["key"].startswith("p1:") for row in fentry["rows"]))
        self.assertTrue(all(row["route"] == "screenshot" for row in fentry["rows"]))

        rfile = replay["files"][fentry["key"]]
        self.assertEqual(rfile["source_type"], "screenshot")
        self.assertEqual(rfile["output_page_count"], 1)
        p1 = rfile["pages"]["1"]
        self.assertEqual(p1["route"], "screenshot")
        self.assertEqual(p1["source_page_index"], 0)
        self.assertEqual(p1["output_page_index"], 0)
        self.assertTrue(p1["paint_raster"])
        manifest = pdf_ledger.load_page_manifest(
            task_id, p1["manifest_relpath"], expected_sha256=p1["manifest_sha256"]
        )
        self.assertIsNotNone(manifest)

    # ── 5. 纯图像 PDF 与非可写回终态降级测试 ───────────────────────────

    def test_pure_image_pdf_produces_no_ledger(self) -> None:
        source_pdf = self.root / "scan_only.pdf"
        _write_pdf(source_pdf, [A4, A4], with_text=[False, False], scan=(0, 1))
        runner, _prep = self._run_pdf_runner(
            source_pdf,
            out_dir=self.root / "scan_out",
            page_count=2,
            route="image",
        )
        task_id = "pure-image-pdf"
        saved = pdf_ledger.save(runner, task_id=task_id, state="completed", result={"output_dir": str(self.root / "scan_out")})
        self.assertIsNone(saved)
        self.assertIsNone(store.load_ledger(task_id))
        self.assertIsNone(pdf_ledger.load_pdf_replay(task_id))
        # 只留重开后标「没问题」、重画单页要用的状态，没有可编辑的译文记录。
        self.assertLessEqual({path.name for path in store.task_dir(task_id).iterdir()},
                             {"scan-runner.pickle", "delivered-outputs.json"})

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_stopped_state_marks_ledger_non_rewritable_and_skips_replay(self) -> None:
        source_pdf = self.root / "stopped.pdf"
        _write_pdf(source_pdf, [A4, A2], with_text=[False, True], scan=(0,))
        runner, _prep = self._run_pdf_runner(source_pdf, out_dir=self.root / "stopped_out", page_count=2)

        task_id = "stopped-pdf-task"
        saved = pdf_ledger.save(
            runner,
            task_id=task_id,
            state="stopped",
            result={"output_dir": str(self.root / "stopped_out")},
        )
        self.assertIsNotNone(saved)
        ledger = store.load_ledger(task_id)
        self.assertIsNotNone(ledger)
        assert ledger is not None
        self.assertFalse(ledger["rewritable"])
        self.assertEqual(ledger["reason"], "state:stopped")
        self.assertIsNone(pdf_ledger.load_pdf_replay(task_id))

    def test_task_manager_hook_dispatches_pdf_and_swallows_sidecar_errors(self) -> None:
        from api.task_manager import TranslationTaskManager

        manager = TranslationTaskManager.__new__(TranslationTaskManager)
        manager._review_recorders = {}
        fake_task = SimpleNamespace(task_id="tm-pdf-hook", surface="pdf", runner=object())
        with patch("core.formats.pdf.review_edit.pdf_ledger.save") as mock_save:
            manager._save_review_ledger(fake_task, "completed", {"output_dir": "/tmp/out"})
        mock_save.assert_called_once_with(fake_task.runner, task_id="tm-pdf-hook", state="completed", result={"output_dir": "/tmp/out"})

        # 旁路异常必须被吞掉并记录日志，不能向外抛出拖垮主任务
        with patch("core.formats.pdf.review_edit.pdf_ledger._save", side_effect=RuntimeError("disk full")):
            result = pdf_ledger.save(object(), task_id="err-safe", state="completed", result={})
        self.assertIsNone(result)
