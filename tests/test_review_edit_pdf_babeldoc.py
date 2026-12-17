"""PDF 段落重排（BabelDOC）无模型复核台账与确定性局部写回 L1 自动化测试（PR 4）。

纯 L1 离线测试（零 ONNX 模型、零真实 LLM、零联网、隔离 ``APP_DATA_DIR``），完整覆盖 7 组核心场景：
1. 精确 1-based 页码与 ``para_index`` 采集（三波次乱序派发无 ``page=0``/错页）、``p{page}:B{idx:04d}`` 主键、
   严格「只放需要复核的」；
2. ``{v1}`` 公式占位与 ``<style>`` 双层校验（``save`` / ``import_workbook`` / ``rewrite``）、未改段保留原
   ``styled_translation``、保守样式回贴与 ``KEEP_SOURCE`` 还原 ``babeldoc_source``；
3. 两档窗口（Tier 1 脏页+邻页 → Tier 2 原批次兜底）与真实假子进程 ``strict_abort_on_error`` 硬熔断
   （模拟 BabelDOC 吞错仍发 ``done``，验证立即 kill 且输出 PDF 零改动）及组件升级版本提示；
4. 单次混合 PDF 写回事务（原位页 + 图像页 + BabelDOC 页 + 空白跳过页，删空 ``logs/process/`` 重启仍可写回，
   图像页像素 100% 不变，压缩版替换失败回滚高清版，以及内存 Runner ``babeldoc_pdf_path`` 同步）；
5. ``_remove_stray_rules`` 后处理复用、``babeldoc-layout/`` 多批次与 ``least_bad`` 选中页覆盖；
6. 段落重排组件缺失优雅降级（纯 BabelDOC 只读提示；混合任务原位页仍可正常编辑与写回，BabelDOC 行标
   ``writable=False`` 并跳过导出导入）；
7. 没接统一核心的段落重排页（没有 ``_babeldoc_batches``）安全归入不可编辑页与 ``check_pages`` 分级豁免（硬拦残损标记/新增失图，
   放行手动数字/保留原文/异语种/上下标压平并附警告）。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from api.review_edit_service import ReviewEditService
from api.task_contracts import TaskInputError
from core.formats.pdf import babeldoc_component as component
from core.formats.pdf import babeldoc_component_install as bd_installer
from core.formats.pdf.pdf_babeldoc_check import (
    REASON_FIGURES,
    REASON_FRAMES,
    REASON_MARKUP,
    REASON_NUMBERS,
    REASON_RULES,
    REASON_SCRIPT,
    REASON_SUBSCRIPTS,
    REASON_UNTRANSLATED,
    PageVerdict,
)
from core.formats.pdf.pdf_image_translation import (
    PdfFileItem,
    PdfFileRecord,
    PdfImageTranslationRunner,
    PdfPageRecord,
)
from core.formats.pdf.pdf_reflow_core import (
    CollectedParagraph,
    load_collected_paragraphs,
    reapply_babeldoc_styles,
    validate_babeldoc_edit,
)
from core.formats.pdf.pdf_vector import find_cjk_font
from core.formats.pdf.review_edit import pdf_babeldoc_rewrite, pdf_ledger, pdf_rewrite
from core.review_edit import store
from core.review_edit.rewrite import RewriteError
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_pdf_image_translation import _RecordingImageClient
from tests.test_review_edit_pdf_ledger import A2, A4
from tests.test_review_edit_pdf_rewrite import (
    _clean_page_png_bytes,
    _make_hooks,
    _make_settings,
    _page_rendered_sha256,
    _page_text,
)

fitz = pytest.importorskip("fitz")


def _sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_text_pdf(path: Path, page_texts: list[list[str]], *, size: tuple[float, float] = A4) -> None:
    doc = fitz.open()
    for lines in page_texts:
        page = doc.new_page(width=size[0], height=size[1])
        y = 80.0
        for line in lines:
            cjk = any("\u4e00" <= ch <= "\u9fff" for ch in line)
            page.insert_text((50, y), line, fontsize=11, fontname="china-s" if cjk else "helv")
            y += 24.0
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    doc.close()


def _make_single_page_pdf(path: Path, lines: list[str], *, size: tuple[float, float] = A4) -> Path:
    _make_text_pdf(path, [lines], size=size)
    return path


def _build_babeldoc_ledger_fixture(
    root: Path,
    task_id: str,
    *,
    source_pages: list[list[str]],
    output_pages: list[list[str]],
    batches: dict[str, dict],
    page_batch: dict[int, str],
    verdict_reasons: dict[int, list[str]] | None = None,
    stray_pages: set[int] | None = None,
    include_compressed: bool = True,
) -> tuple[Path, Path, Path | None, str]:
    """用真实 PyMuPDF 文件与轻量 runner stub 持久化 BabelDOC 台账与批次元数据。"""
    source_pdf = root / f"{task_id}_src.pdf"
    out_pdf = root / f"{task_id}_out.pdf"
    comp_pdf = (root / f"{task_id}_comp.pdf") if include_compressed else None
    _make_text_pdf(source_pdf, source_pages)
    _make_text_pdf(out_pdf, output_pages)
    if comp_pdf is not None:
        shutil.copy2(out_pdf, comp_pdf)

    process_pages_dir = root / "logs" / "process" / task_id / "babeldoc" / "pages"
    process_pages_dir.mkdir(parents=True, exist_ok=True)

    pages: list[PdfPageRecord] = []
    page_output_indices: dict[int, int] = {}
    for pnum in range(1, len(source_pages) + 1):
        single_pdf = process_pages_dir / f"page_{pnum:04d}.pdf"
        _make_single_page_pdf(single_pdf, output_pages[pnum - 1])
        pages.append(
            PdfPageRecord(
                page_number=pnum,
                source_image_path="",
                babeldoc_status="done",
                babeldoc_pdf_path=str(single_pdf),
                status="success",
            )
        )
        page_output_indices[pnum] = pnum - 1

    record = PdfFileRecord(
        name=source_pdf.name,
        source_path=str(source_pdf),
        relative_path=source_pdf.name,
        source_copy_path=str(source_pdf),
        translated_pdf_path=str(out_pdf),
        compressed_pdf_path=str(comp_pdf) if comp_pdf is not None else "",
        status="completed",
        page_count=len(source_pages),
        pages=pages,
    )
    prepared = SimpleNamespace(
        item=PdfFileItem(path=source_pdf, name=source_pdf.name, size_kb=1.0, page_count=len(source_pages)),
        record=record,
        translated_pages_dir=root / "logs" / "process" / task_id,
    )
    runner = SimpleNamespace(
        _prepared_files=[prepared],
        _settings=_make_settings(),
        _assembled_page_maps={
            str(source_pdf): {
                "output_page_count": len(output_pages),
                "page_output_indices": page_output_indices,
            }
        },
        _review_inplace_pages={},
        _document_contexts={str(source_pdf): "技术文档"},
        _babeldoc_batches={str(source_pdf): batches},
        _babeldoc_page_batch={(str(source_pdf), p): bid for p, bid in page_batch.items()},
        _babeldoc_verdict_reasons={(str(source_pdf), p): rs for p, rs in (verdict_reasons or {}).items()},
        _babeldoc_stray_rules_pages={(str(source_pdf), p) for p in (stray_pages or set())},
        _finished_output_dir=str(root),
        _finished_manifest_path="",
    )
    saved = pdf_ledger.save(runner, task_id=task_id, state="done", result={"output_dir": str(root)})
    assert saved is not None
    ledger = store.load_ledger(task_id)
    assert ledger is not None
    fkey = ledger["files"][0]["key"]
    return source_pdf, out_pdf, comp_pdf, fkey


# 模拟 BabelDOC Rust llm_only_translation.rs 吞掉 Python 回调异常并仍输出 done 的假子进程
_SWALLOW_ERROR_WORKER = textwrap.dedent(
    '''
    import json, sys
    from pathlib import Path

    job = json.loads(Path(sys.argv[-1]).read_text(encoding="utf-8"))
    def send(message):
        sys.stdout.write(json.dumps(message) + "\\n")
        sys.stdout.flush()

    send({"ready": True, "version": "0.7.1"})
    send({
        "call": {
            "id": 0,
            "kind": "plain",
            "text": "UNSEEN PARAGRAPH THAT CAUSES MISS",
            "meta": {"mode": "batch", "batch_inputs": ["UNSEEN PARAGRAPH THAT CAUSES MISS"], "batch_pos": 0},
        }
    })
    reply = json.loads(sys.stdin.readline())
    # 模拟 llm_only_translation.rs:618 吞掉错误并继续写出残缺 PDF 后发 done
    out = Path(job["output_dir"])
    out.mkdir(parents=True, exist_ok=True)
    mono = out / "broken_mono.pdf"
    mono.write_bytes(b"%PDF-1.4 fake broken output")
    send({"done": {"mono": str(mono), "version": "0.7.1"}})
    '''
)


class PdfReviewEditBabeldocTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        from api.app import create_app

        self.app = create_app()
        self.client = stack.enter_context(TestClient(self.app))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fake_bd_paths = (self.root / "bd-site", self.root / "bd-home", self.root / "np-site")

    def _register_history_task(self, task_id: str, *, source_path: Path, state: str = "done") -> None:
        self.app.state.task_manager._history.upsert(
            {
                "task_id": task_id,
                "surface": "pdf",
                "source_path": str(source_path),
                "source_label": source_path.name,
                "state": state,
                "terminal": True,
                "created_at": time.time(),
                "updated_at": time.time(),
                "progress": {},
                "result": {"issues": [], "file_results": []},
                "logs": [],
            }
        )

    # ── 1. 精确 1-based 页码与 para_index 采集 + p{page}:B{idx:04d} + 只放需复核 ──

    def test_01_exact_page_collection_three_waves_and_review_filtering(self) -> None:
        # 模拟 BabelDOC 3 波次乱序派发：Wave 1 CrossPage（第1页末段 + 第4页首段，含重复 "Note:"）、
        # Wave 2 CrossColumn（短公式段 "x = {v1}"）、Wave 3 Page（正文段与断词段）
        recorder = component._CollectRecorder(token_counter=lambda s: max(1, len(s.split())))
        w1 = recorder.record_batch([(0, "Note:", "plain text"), (1, "Note:", "plain text")], "1. Intro")
        w2 = recorder.record_batch([(0, "x = {v1}", "plain text")], "2. Math")
        w3 = recorder.record_batch(
            [(0, "Normal <style id='1'>body</style> paragraph.", "plain text"), (1, "Flagged term paragraph.", "plain text")],
            "3. Body",
        )
        # 构造模拟 MDocument.artifact_json()：page_number 为 0-based（0→第1页，3→第4页）
        artifact = {
            "document": {
                "page": [
                    {
                        "page_number": 0,
                        "pdf_paragraph": [
                            {"unicode": w3[0][1], "box": {"x": 50, "y": 100, "x2": 500, "y2": 130}},
                            {"unicode": w1[0][1], "box": {"x": 50, "y": 700, "x2": 200, "y2": 720}},
                        ],
                    },
                    {
                        "page_number": 3,
                        "pdf_paragraph": [
                            {"unicode": w1[1][1], "box": {"x": 50, "y": 80, "x2": 200, "y2": 100}},
                            {"unicode": w2[0][1], "box": {"x": 50, "y": 200, "x2": 220, "y2": 220}},
                            {"unicode": w3[1][1], "box": {"x": 50, "y": 300, "x2": 500, "y2": 330}},
                        ],
                    },
                ]
            }
        }
        tracking_path = self.root / "translate_tracking.json"
        tracking_path.write_text(
            json.dumps({"cross_page": [{"input": "Note:", "fallback_input": "Note:"}]}),
            encoding="utf-8",
        )
        extracted = recorder.extract_from_artifact(json.dumps(artifact), tracking_path=tracking_path)
        collected_file = self.root / "collected_paragraphs.json"
        collected_file.write_text(json.dumps({"schema_version": 1, "items": extracted}, ensure_ascii=False), encoding="utf-8")

        loaded = load_collected_paragraphs(collected_file)
        self.assertEqual(len(loaded), 5)
        # 无任何 page=0，严格按 (page, para_index) 排序
        self.assertEqual([(it.page, it.para_index, it.text) for it in loaded], [
            (1, 0, "Normal <style id='1'>body</style> paragraph."),
            (1, 1, "Note:"),
            (4, 0, "Note:"),
            (4, 1, "x = {v1}"),
            (4, 2, "Flagged term paragraph."),
        ])
        self.assertTrue(all(it.page > 0 for it in loaded))

        # 落盘台账：校验 p{page}:B{para_index:04d} 主键、同原文逐页独立、剥离 <style> 保留 {v1}、只标需复核段
        batch = {
            "batch_id": "main",
            "batch_pages": [1, 2, 3, 4],
            "lang_in": "en",
            "lang_out": "zh",
            "font_family": "serif",
            "babeldoc_version": "0.7.1",
            "url_gaps_enabled": True,
            "collected_items": loaded,
            "answers": {
                "Normal <style id='1'>body</style> paragraph.": "普通<style id='1'>正文</style>段落。",
                "Note:": "注：",
                "x = {v1}": "x 等于 {v1}",
                "Flagged term paragraph.": "未采用术语的段落。",
            },
            "review_by_source": {"Flagged term paragraph.": ["未采用记忆库中的设定译法"]},
            "untranslated_sources": set(),
            "fallback_answers": {},
        }
        _src, _out, _comp, _fkey = _build_babeldoc_ledger_fixture(
            self.root,
            "t1-exact-pages",
            source_pages=[["p1"], ["p2"], ["p3"], ["p4"]],
            output_pages=[["第1页"], ["第2页"], ["第3页"], ["第4页"]],
            batches={"main": batch},
            page_batch={1: "main", 4: "main"},
        )
        ledger = store.load_ledger("t1-exact-pages")
        assert ledger is not None
        self.assertIn("babeldoc", ledger["pdf_scope"]["supported_routes"])
        self.assertEqual(ledger["pdf_scope"]["babeldoc_pages"], 2)
        rows = {row["key"]: row for row in ledger["files"][0]["rows"]}
        self.assertEqual(set(rows), {"p1:B0000", "p1:B0001", "p4:B0000", "p4:B0001", "p4:B0002"})
        # 两处 "Note:" 各自独立且页码精确
        self.assertEqual(rows["p1:B0001"]["page"], 1)
        self.assertEqual(rows["p4:B0000"]["page"], 4)
        # 展示文本剥离 <style>、保留 {v1}
        self.assertEqual(rows["p1:B0000"]["source"], "Normal body paragraph.")
        self.assertEqual(rows["p1:B0000"]["translation"], "普通正文段落。")
        self.assertTrue(rows["p1:B0000"]["has_inline_styles"])
        self.assertEqual(rows["p4:B0001"]["source"], "x = {v1}")
        self.assertEqual(rows["p4:B0001"]["protected_tokens"], ["{v1}"])
        # 严格「只放需要复核的」：仅被 CoreFlow 标复核的 p4:B0002 review=True
        self.assertTrue(rows["p4:B0002"]["review"])
        self.assertEqual(rows["p4:B0002"]["issue"]["kind"], "reflow_review")
        for ok_key in ("p1:B0000", "p1:B0001", "p4:B0000", "p4:B0001"):
            self.assertFalse(rows[ok_key]["review"], ok_key)
            self.assertIsNone(rows[ok_key]["issue"], ok_key)

    # ── 2. {v1} 公式占位与 <style> 双层校验 + 未改段保留样式 + KEEP_SOURCE ──

    def test_02_placeholder_and_style_validation_save_import_and_rewrite(self) -> None:
        items = [
            CollectedParagraph(
                seq=0,
                page=1,
                pages=[1],
                para_index=0,
                text="See <style id='2'>Table {v1}</style> and {v2}.",
                batch_inputs=["See <style id='2'>Table {v1}</style> and {v2}.", "Keep <style id='3'>bold</style> text."],
                batch_pos=0,
            ),
            CollectedParagraph(
                seq=1,
                page=1,
                pages=[1],
                para_index=1,
                text="Keep <style id='3'>bold</style> text.",
                batch_inputs=["See <style id='2'>Table {v1}</style> and {v2}.", "Keep <style id='3'>bold</style> text."],
                batch_pos=1,
            ),
        ]
        batch = {
            "batch_id": "main",
            "batch_pages": [1],
            "lang_in": "en",
            "lang_out": "zh",
            "font_family": "serif",
            "babeldoc_version": "0.7.1",
            "url_gaps_enabled": True,
            "collected_items": items,
            "answers": {
                items[0].text: "请见<style id='2'>表 {v1}</style>和 {v2}。",
                items[1].text: "保留<style id='3'>加粗</style>文字。",
            },
            "review_by_source": {},
            "untranslated_sources": set(),
            "fallback_answers": {},
        }
        src, _out, _comp, fkey = _build_babeldoc_ledger_fixture(
            self.root,
            "t2-validation",
            source_pages=[["See Table 1 and 2."]],
            output_pages=[["请见表 1 和 2。"]],
            batches={"main": batch},
            page_batch={1: "main"},
        )
        self._register_history_task("t2-validation", source_path=src)
        svc = ReviewEditService(self.app.state.task_manager, None)

        # 单元校验覆盖：缺失、多余、残损括号、非法/半截 <style>
        self.assertIn("{v1}", validate_babeldoc_edit(items[0].text, "请见表和 {v2}。") or "")
        self.assertIn("{v9}", validate_babeldoc_edit(items[0].text, "请见表 {v9} 和 {v2}。") or "")
        self.assertIn("不完整", validate_babeldoc_edit(items[0].text, "请见表 {v1> 和 {v2}。") or "")
        self.assertIn("不完整", validate_babeldoc_edit(items[0].text, "请见表 v1} 和 {v2}。") or "")
        self.assertIn("<style>", validate_babeldoc_edit(items[0].text, "请见<style id='2'>表 {v1} 和 {v2}。") or "")
        self.assertIn("<style>", validate_babeldoc_edit(items[0].text, "请见<style id='99'>表 {v1}</style> 和 {v2}。") or "")
        # 合法编辑（含 { v1 } 内部空格）通过，保守样式回贴保留 <style id='2'> 并规整 {v1}
        self.assertIsNone(validate_babeldoc_edit(items[0].text, "参考表 { v1 } 以及 {v2}。"))
        rewrapped = reapply_babeldoc_styles("请见<style id='2'>表 {v1}</style>和 {v2}。", "参考表 { v1 } 以及 {v2}。")
        self.assertEqual(rewrapped, "参考<style id='2'>表 {v1}</style> 以及 {v2}。")

        # 第 1 层：ReviewEditService.save 与 import_workbook 拦截
        with patch.object(component, "component_paths", return_value=self.fake_bd_paths):
            for bad in (
                "删掉了公式 {v2}",
                "改错了公式 {v9} 和 {v2}",
                "写残了 {v1> 和 {v2}",
                "半截 <style id='2'>标签 {v1} {v2}",
            ):
                with self.assertRaises(TaskInputError):
                    svc.save("t2-validation", fkey, "p1:B0000", bad)

            # Excel 导入同样触发实时校验拦截
            wb = Workbook()
            ws = wb.active
            assert ws is not None
            ws.title = "需复核"
            ws.append(["文件", "位置", "原文", "模型译文", "改成", "复核原因", "出现次数"])
            ws.append([src.name, "第 1 页 · B0000", "See Table {v1} and {v2}.", "请见表 {v1} 和 {v2}。", "少了公式 {v2}", "", 1])
            buf = io.BytesIO()
            wb.save(buf)
            with self.assertRaises(TaskInputError):
                svc.import_workbook("t2-validation", buf.getvalue())

            # 合法保存成功
            svc.save("t2-validation", fkey, "p1:B0000", "参考表 { v1 } 以及 {v2}。")

        # 第 2 层：手工改坏 edits.json，rewrite 在启动子进程前即硬拦截
        store.save_edits("t2-validation", {fkey: {"p1:B0000": "绕过保存删掉公式 {v2}"}})
        with patch.object(component, "component_paths", return_value=self.fake_bd_paths):
            with self.assertRaises(RewriteError) as ctx_err:
                pdf_rewrite.rewrite("t2-validation")
            self.assertIn("{v1}", str(ctx_err.exception))

        # 验证未改段保留原 styled_translation、KEEP_SOURCE 还原原始带 <style> 的 babeldoc_source
        replay = pdf_ledger.load_pdf_replay("t2-validation")
        assert replay is not None
        bref = replay["files"][fkey]["babeldoc_batches"]["main"]
        bdata = pdf_babeldoc_rewrite.load_babeldoc_batch("t2-validation", bref["relpath"], expected_sha256=bref["sha256"])
        assert bdata is not None
        effective = pdf_babeldoc_rewrite.build_effective_answers(bdata, {"p1:B0000": store.KEEP_SOURCE})
        self.assertEqual(effective["p1:B0000"], "See <style id='2'>Table {v1}</style> and {v2}.")
        self.assertEqual(effective["p1:B0001"], "保留<style id='3'>加粗</style>文字。")

    # ── 3. 两档窗口无模型重排 + 真实假子进程 strict_abort_on_error 硬熔断 ──

    def test_03_two_tier_window_and_strict_abort_with_zero_file_mutation(self) -> None:
        # 5 页批次 B=[1, 2, 3, 4, 5]：改第 3 页时，Tier 1 窗口应为 [2, 3, 4]（不传 1 和 5）
        self.assertEqual(pdf_babeldoc_rewrite.compute_tier1_window([1, 2, 3, 4, 5], {3}), [2, 3, 4])
        self.assertEqual(pdf_babeldoc_rewrite.compute_tier1_window([1, 2, 3, 4], {2}), [1, 2, 3, 4])

        items = [
            CollectedParagraph(seq=0, page=1, pages=[1], para_index=0, text="Page 1 body.", batch_inputs=["Page 1 body."], batch_pos=0),
            CollectedParagraph(seq=1, page=2, pages=[2], para_index=0, text="Page 2 edge <style id='1'>head</style>.", batch_inputs=["Page 2 edge <style id='1'>head</style>."], batch_pos=0),
            CollectedParagraph(seq=2, page=3, pages=[3], para_index=0, text="Note:", batch_inputs=["Note:", "Page 3 body."], batch_pos=0),
            CollectedParagraph(seq=3, page=3, pages=[3], para_index=1, text="Page 3 body.", batch_inputs=["Note:", "Page 3 body."], batch_pos=1),
            CollectedParagraph(seq=4, page=4, pages=[4], para_index=0, text="Note:", batch_inputs=["Note:", "Page 4 tail."], batch_pos=0),
            CollectedParagraph(seq=5, page=5, pages=[5], para_index=0, text="Page 5 body.", batch_inputs=["Page 5 body."], batch_pos=0),
        ]
        batch = {
            "batch_id": "main",
            "batch_pages": [1, 2, 3, 4, 5],
            "lang_in": "en",
            "lang_out": "zh",
            "font_family": "serif",
            "babeldoc_version": "0.7.1",
            "url_gaps_enabled": True,
            "collected_items": items,
            "answers": {
                "Page 1 body.": "第1页正文。",
                "Page 2 edge <style id='1'>head</style>.": "第2页页眉。",
                "Note:": "注：",
                "Page 3 body.": "第3页原译文。",
                "Page 4 tail.": "第4页末尾。",
                "Page 5 body.": "第5页正文。",
            },
            "review_by_source": {},
            "untranslated_sources": set(),
            "fallback_answers": {},
        }
        _src, out_pdf, comp_pdf, fkey = _build_babeldoc_ledger_fixture(
            self.root,
            "t3-window",
            source_pages=[[f"Source page {i} content."] for i in range(1, 6)],
            output_pages=[[f"第{i}页原始输出"] for i in range(1, 6)],
            batches={"main": batch},
            page_batch={i: "main" for i in range(1, 6)},
        )
        assert comp_pdf is not None

        # (A) Tier 1 命中：仅改第 3 页的两条（p3:B0000 点 KEEP_SOURCE 触发 Wave B single_item，p3:B0001 改文字），
        # 第 2 页外边界样式漂移走 neighbor 容错且第 2、4 页结果丢弃不覆盖输出。
        store.save_edits("t3-window", {fkey: {"p3:B0000": store.KEEP_SOURCE, "p3:B0001": "第3页手动新译文"}})
        seen_runs: list[dict] = []

        def fake_tier1_translate_pdf(source, work_dir, *, pages, translate, strict_abort_on_error=False, **kwargs):
            assert strict_abort_on_error is True
            # 模拟第 2 页外边界样式漂移（非脏邻页容错）
            edge_ans = translate("plain", "Page 2 edge <style id='9'>head</style>.", meta={"mode": "batch", "batch_inputs": ["Page 2 edge <style id='9'>head</style>."], "batch_pos": 0})
            # 模拟第 3 页 batch 查询（批指纹精确区分第 3 页与第 4 页的 "Note:"）
            p3_note = translate("plain", "Note:", meta={"mode": "batch", "batch_inputs": ["Note:", "Page 3 body."], "batch_pos": 0})
            # 模拟 Wave B single_item 二次回退（KEEP_SOURCE 与原文相同触发单段重问）
            p3_note_single = translate("plain", "Note:", meta={"mode": "single"})
            p3_body = translate("plain", "Page 3 body.", meta={"mode": "batch", "batch_inputs": ["Note:", "Page 3 body."], "batch_pos": 1})
            p4_note = translate("plain", "Note:", meta={"mode": "batch", "batch_inputs": ["Note:", "Page 4 tail."], "batch_pos": 0})
            seen_runs.append({
                "pages": list(pages),
                "edge": edge_ans,
                "p3_note": p3_note,
                "p3_note_single": p3_note_single,
                "p3_body": p3_body,
                "p4_note": p4_note,
            })
            out = Path(work_dir) / "out" / "mono.pdf"
            _make_text_pdf(
                out,
                [
                    ["第1页误写不应采用"],
                    ["第2页邻页不应采用"],
                    [f"{p3_note_single} {p3_body}"],
                    ["第4页邻页不应采用"],
                    ["第5页误写不应采用"],
                ],
            )
            return component.BabelDocResult(True, output_pdf=str(out), version="0.7.1")

        with patch.object(component, "component_paths", return_value=self.fake_bd_paths), \
                patch.object(component, "translate_pdf", side_effect=fake_tier1_translate_pdf):
            outcome = pdf_rewrite.rewrite("t3-window")

        self.assertEqual(len(seen_runs), 1)
        self.assertEqual(seen_runs[0]["pages"], [2, 3, 4])
        self.assertEqual(seen_runs[0]["p3_note"], "Note:")
        self.assertEqual(seen_runs[0]["p3_note_single"], "Note:")
        self.assertEqual(seen_runs[0]["p3_body"], "第3页手动新译文")
        self.assertEqual(seen_runs[0]["p4_note"], "注：")
        self.assertEqual(outcome.updated_pages, {fkey: [3]})
        self.assertIn("第3页手动新译文", _page_text(out_pdf, 2))
        self.assertIn("第3页手动新译文", _page_text(comp_pdf, 2))
        # 第 2 页与第 4 页邻居页绝不被覆盖
        self.assertIn("第2页原始输出", _page_text(out_pdf, 1))
        self.assertIn("第4页原始输出", _page_text(out_pdf, 3))

        # (B) Tier 1 遇 miss 自动切 Tier 2 原批次 [1,2,3,4,5] 成功
        store.save_edits("t3-window", {fkey: {"p3:B0001": "第3页二级兜底译文"}})
        tier_calls: list[list[int]] = []

        def fake_tier2_fallback(source, work_dir, *, pages, translate, strict_abort_on_error=False, **kwargs):
            tier_calls.append(list(pages))
            if len(tier_calls) == 1:
                return component.BabelDocResult(False, error="strict_lookup_miss: boundary drift")
            ans = translate("plain", "Page 3 body.", meta={"mode": "batch", "batch_inputs": ["Note:", "Page 3 body."], "batch_pos": 1})
            out = Path(work_dir) / "out" / "mono.pdf"
            _make_text_pdf(out, [[f"页{i}"] if i != 3 else [ans] for i in range(1, 6)])
            return component.BabelDocResult(True, output_pdf=str(out), version="0.7.1")

        with patch.object(component, "component_paths", return_value=self.fake_bd_paths), \
                patch.object(component, "translate_pdf", side_effect=fake_tier2_fallback):
            outcome2 = pdf_rewrite.rewrite("t3-window")
        self.assertEqual(tier_calls, [[2, 3, 4], [1, 2, 3, 4, 5]])
        self.assertEqual(outcome2.updated_pages, {fkey: [3]})
        self.assertIn("第3页二级兜底译文", _page_text(out_pdf, 2))

        # (C) 真实假子进程模拟 BabelDOC 吞掉异常仍发 done：strict_abort_on_error 立即 kill 且零文件改动
        script = self.root / "swallow_worker.py"
        script.write_text(_SWALLOW_ERROR_WORKER, encoding="utf-8")
        hd_before_sha = _sha256_bytes(out_pdf)
        comp_before_sha = _sha256_bytes(comp_pdf)
        store.save_edits("t3-window", {fkey: {"p3:B0001": "不应写入的译文"}})

        with patch.object(component, "component_paths", return_value=self.fake_bd_paths), \
                patch.object(component, "_sidecar_command", side_effect=lambda *args: [sys.executable, str(script), *args]), \
                patch.object(bd_installer, "installed_info", return_value={"installed": True, "babeldoc": "0.8.0"}):
            with self.assertRaises(RewriteError) as err_box:
                pdf_rewrite.rewrite("t3-window")
            # 组件版本号变化时给出带旧/新版本号的升级提示
            self.assertIn("0.7.1", str(err_box.exception))
            self.assertIn("0.8.0", str(err_box.exception))

        self.assertEqual(_sha256_bytes(out_pdf), hd_before_sha)
        self.assertEqual(_sha256_bytes(comp_pdf), comp_before_sha)

    # ── 4. 单次混合 PDF 写回事务 + 删空 logs/process/ + 压缩失败回滚 + Runner 同步 ──

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_04_mixed_single_transaction_restart_resilience_rollback_and_runner_sync(self) -> None:
        source_pdf = self.root / "mixed4.pdf"
        # 4 页混合 PDF：第 1 页 inplace 矢量页，第 2 页 image 图像页，第 3 页 babeldoc 重排页，第 4 页空白跳过页
        doc = fitz.open()
        p1 = doc.new_page(width=A2[0], height=A2[1])
        p1.insert_text((90, 120), "Plan de toiture", fontsize=22, fontname="helv")
        p1.insert_text((90, 210), "Zone nord", fontsize=18, fontname="helv")
        p2 = doc.new_page(width=A4[0], height=A4[1])
        p2.insert_text((80, 120), "Scanned illustration page 2", fontsize=14, fontname="helv")
        p3 = doc.new_page(width=A4[0], height=A4[1])
        p3.insert_text((60, 100), "Reflow paragraph on page three.", fontsize=11, fontname="helv")
        doc.new_page(width=A4[0], height=A4[1])  # 第 4 页空白跳过
        doc.save(source_pdf)
        doc.close()

        settings = _make_settings()
        translations = {"Plan de toiture": "屋面平面图", "Zone nord": "北区"}
        hooks = _make_hooks(lambda texts, _p: {t: translations.get(t, t) for t in texts})
        client = _RecordingImageClient(_clean_page_png_bytes())
        out_dir = self.root / "out_mixed"
        process_dir = self.root / "logs" / "process" / "run-mixed"
        process_dir.mkdir(parents=True, exist_ok=True)
        babeldoc_p3_single = process_dir / "babeldoc" / "pages" / "page_0003.pdf"
        _make_single_page_pdf(babeldoc_p3_single, ["第三页段落重排原译文"])

        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=source_pdf, name=source_pdf.name, size_kb=2.0, page_count=4)],
            settings,
            source_root=self.root,
            image_client=client,
            task_logger_enabled=False,
            inplace_hooks=hooks,
        )
        prepared = runner._prepare_pdf_files(output_dir=out_dir, app_managed=True)[0]
        runner._prepared_files = [prepared]
        # 注入第 1 页原位替换 + 第 2 页图像翻译 + 第 3 页 BabelDOC + 第 4 页空白跳过
        runner._total_page_count = 4
        runner._babeldoc_pages[(str(source_pdf), 3)] = {
            "status": "done",
            "message": "",
            "note": "段落重排",
            "pdf_path": str(babeldoc_p3_single),
        }
        p3_item = CollectedParagraph(
            seq=0,
            page=3,
            pages=[3],
            para_index=0,
            text="Reflow paragraph on page three.",
            batch_inputs=["Reflow paragraph on page three."],
            batch_pos=0,
        )
        runner._babeldoc_batches[str(source_pdf)] = {
            "main": {
                "batch_id": "main",
                "batch_pages": [3],
                "lang_in": "en",
                "lang_out": "zh",
                "font_family": "serif",
                "babeldoc_version": "0.7.1",
                "url_gaps_enabled": True,
                "collected_items": [p3_item],
                "answers": {"Reflow paragraph on page three.": "第三页段落重排原译文"},
                "review_by_source": {},
                "untranslated_sources": set(),
                "fallback_answers": {},
            }
        }
        runner._babeldoc_page_batch[(str(source_pdf), 3)] = "main"
        runner._babeldoc_verdict_reasons[(str(source_pdf), 3)] = []

        # 手动设置第 1 页 inplace、第 2 页 image、第 3 页 babeldoc、第 4 页 blank skip 并走完整装订
        from core.formats.pdf.pdf_vector import runner as vec_runner

        p1_work = process_dir / "inplace" / "page_0001"
        p1_work.mkdir(parents=True, exist_ok=True)
        res_p1 = vec_runner.translate_page_inplace(
            source_pdf,
            0,
            p1_work,
            translate=hooks.translate,
            target_lang="zh",
            font_style="sans",
            source_lang="fr",
            native_only=True,
        )
        self.assertTrue(res_p1.ok)
        runner._review_inplace_pages[(str(source_pdf), 1)] = {
            "route": "inplace",
            "manifest_path": str(p1_work / "manifest.json"),
            "writeback_path": str(p1_work / "writeback.json"),
            "inplace_pdf_path": str(res_p1.output_pdf),
            "source_lang": "fr",
        }
        p2_png = process_dir / "page_0002.png"
        p2_png.write_bytes(_clean_page_png_bytes())

        prepared.record.pages = [
            PdfPageRecord(
                page_number=1,
                source_image_path="",
                skipped_oversize=True,
                inplace_requested=True,
                inplace_status="done",
                inplace_pdf_path=str(res_p1.output_pdf),
                status="success",
            ),
            PdfPageRecord(
                page_number=2,
                source_image_path="",
                translated_image_path=str(p2_png),
                status="success",
                page_width_pt=A4[0],
                page_height_pt=A4[1],
            ),
            PdfPageRecord(
                page_number=3,
                source_image_path="",
                babeldoc_status="done",
                babeldoc_pdf_path=str(babeldoc_p3_single),
                status="success",
            ),
            PdfPageRecord(
                page_number=4,
                source_image_path="",
                skipped_oversize=True,
                blank_page=True,
                status="skipped_oversize",
            ),
        ]
        runner._assemble_translated_pdf(prepared.record, prepared.translated_pdf_path, compressed=False)
        prepared.record.translated_pdf_path = str(prepared.translated_pdf_path)
        runner._assemble_translated_pdf(prepared.record, prepared.compressed_pdf_path, compressed=True)
        prepared.record.compressed_pdf_path = str(prepared.compressed_pdf_path)
        out_pdf = Path(prepared.record.translated_pdf_path)
        comp_pdf = Path(prepared.record.compressed_pdf_path)

        task_id = "t4-mixed-tx"
        saved = pdf_ledger.save(runner, task_id=task_id, state="done", result={"output_dir": str(out_dir)})
        self.assertIsNotNone(saved)

        before_p2_pixels = _page_rendered_sha256(out_pdf, 1)
        before_comp_p2_pixels = _page_rendered_sha256(comp_pdf, 1)
        before_p4_pixels = _page_rendered_sha256(out_pdf, 3)

        ledger = store.load_ledger(task_id)
        assert ledger is not None
        fkey = ledger["files"][0]["key"]
        p1_row = next(r for r in ledger["files"][0]["rows"] if r["route"] == "inplace" and r["source"] == "Plan de toiture")
        p3_row = next(r for r in ledger["files"][0]["rows"] if r["route"] == "babeldoc")

        def fake_bd_rewrite(source, work_dir, *, pages, translate, **kwargs):
            new_text = translate("plain", "Reflow paragraph on page three.", meta={"mode": "batch", "batch_inputs": ["Reflow paragraph on page three."], "batch_pos": 0})
            out = Path(work_dir) / "out" / "mono.pdf"
            _make_text_pdf(out, [["p1"], ["p2"], [new_text], [""]])
            return component.BabelDocResult(True, output_pdf=str(out), version="0.7.1")

        # 1) 驻留内存 Runner 同步验证：babeldoc_pdf_path 副本被同步更新防回冲
        store.save_edits(task_id, {fkey: {p1_row["key"]: "屋顶总平图一", p3_row["key"]: "第三页同步新译文"}})
        fake_tm = SimpleNamespace(
            pdf_review_rewrite_lock=lambda _tid: ExitStack(),
            live_pdf_runner=lambda _tid: runner,
            apply_review_rewrite=lambda *a, **k: None,
        )
        with patch.object(component, "component_paths", return_value=self.fake_bd_paths), \
                patch.object(component, "translate_pdf", side_effect=fake_bd_rewrite):
            live_outcome = pdf_rewrite.rewrite(task_id, task_manager=fake_tm, acquire_lock=False)
        self.assertEqual(live_outcome.updated_pages, {fkey: [1, 3]})
        self.assertIn("第三页同步新译文", _page_text(babeldoc_p3_single, 0))

        # 2) 彻底删除 logs/process/ 目录且无内存 runner（模拟重启）仍可混合写回
        shutil.rmtree(self.root / "logs")
        self.assertFalse(babeldoc_p3_single.exists())
        store.save_edits(task_id, {fkey: {p1_row["key"]: "屋顶总平图二", p3_row["key"]: "第三页重启后新译文"}})
        with patch.object(component, "component_paths", return_value=self.fake_bd_paths), \
                patch.object(component, "translate_pdf", side_effect=fake_bd_rewrite):
            outcome = pdf_rewrite.rewrite(task_id)

        self.assertEqual(outcome.updated_pages, {fkey: [1, 3]})
        self.assertIn("屋顶总平图二", _page_text(out_pdf, 0))
        self.assertIn("第三页重启后新译文", _page_text(out_pdf, 2))
        self.assertIn("屋顶总平图二", _page_text(comp_pdf, 0))
        self.assertIn("第三页重启后新译文", _page_text(comp_pdf, 2))
        # 第 2 页图像像素与第 4 页空白页 100% 原样保留
        self.assertEqual(_page_rendered_sha256(out_pdf, 1), before_p2_pixels)
        self.assertEqual(_page_rendered_sha256(comp_pdf, 1), before_comp_p2_pixels)
        self.assertEqual(_page_rendered_sha256(out_pdf, 3), before_p4_pixels)

        # 3) 压缩版 os.replace 抛 OSError 时高清版完整回滚
        hd_before = out_pdf.read_bytes()
        comp_before = comp_pdf.read_bytes()
        store.save_edits(task_id, {fkey: {p3_row["key"]: "将被回滚的译文"}})
        real_replace = os.replace

        def fail_on_compressed(src_p, dst_p):
            if Path(dst_p) == comp_pdf:
                raise OSError("disk full on compressed")
            return real_replace(src_p, dst_p)

        with patch.object(component, "component_paths", return_value=self.fake_bd_paths), \
                patch.object(component, "translate_pdf", side_effect=fake_bd_rewrite), \
                patch("core.formats.pdf.review_edit.pdf_rewrite.os.replace", side_effect=fail_on_compressed), \
                self.assertRaises(RewriteError):
            pdf_rewrite.rewrite(task_id)
        self.assertEqual(out_pdf.read_bytes(), hd_before)
        self.assertEqual(comp_pdf.read_bytes(), comp_before)

    # ── 5. _remove_stray_rules 后处理复用 + babeldoc-layout/ + least_bad ──

    def test_05_stray_rules_replay_layout_batch_and_least_bad_exemption(self) -> None:
        main_item = CollectedParagraph(seq=0, page=1, pages=[1], para_index=0, text="Main page text.", batch_inputs=["Main page text."], batch_pos=0)
        layout_item = CollectedParagraph(seq=0, page=2, pages=[2], para_index=0, text="Layout fallback text.", batch_inputs=["Layout fallback text."], batch_pos=0)
        batches = {
            "main": {
                "batch_id": "main",
                "batch_pages": [1],
                "lang_in": "en",
                "lang_out": "zh",
                "font_family": "serif",
                "babeldoc_version": "0.7.1",
                "url_gaps_enabled": True,
                "collected_items": [main_item],
                "answers": {"Main page text.": "主页译文。"},
                "review_by_source": {},
                "untranslated_sources": set(),
                "fallback_answers": {},
            },
            "layout": {
                "batch_id": "layout",
                "batch_pages": [2],
                "lang_in": "en",
                "lang_out": "zh",
                "font_family": "sans-serif",
                "babeldoc_version": "0.7.1",
                "url_gaps_enabled": True,
                "collected_items": [layout_item],
                "answers": {"Layout fallback text.": "版式回退译文。"},
                "review_by_source": {},
                "untranslated_sources": set(),
                "fallback_answers": {},
            },
        }
        _src, out_pdf, _comp, fkey = _build_babeldoc_ledger_fixture(
            self.root,
            "t5-layout-stray",
            source_pages=[["Main page text."], ["Layout fallback text."]],
            output_pages=[["主页译文。"], ["版式回退译文。"]],
            batches=batches,
            page_batch={1: "main", 2: "layout"},
            verdict_reasons={2: [REASON_FRAMES, REASON_RULES]},
            stray_pages={2},
        )
        replay = pdf_ledger.load_pdf_replay("t5-layout-stray")
        assert replay is not None
        self.assertEqual(set(replay["files"][fkey]["babeldoc_batches"]), {"main", "layout"})
        self.assertTrue(replay["files"][fkey]["pages"]["2"]["remove_stray_rules"])
        self.assertEqual(replay["files"][fkey]["pages"]["2"]["initial_check_reasons"], [REASON_FRAMES, REASON_RULES])

        store.save_edits("t5-layout-stray", {fkey: {"p2:B0000": "版式页手动修改"}})
        stray_calls: list[int] = []

        def fake_bd(source, work_dir, *, pages, translate, font_family="", **kwargs):
            self.assertEqual(font_family, "sans-serif")
            ans = translate("plain", "Layout fallback text.", meta={"mode": "batch", "batch_inputs": ["Layout fallback text."], "batch_pos": 0})
            out = Path(work_dir) / "out" / "mono.pdf"
            _make_text_pdf(out, [["p1"], [ans]])
            return component.BabelDocResult(True, output_pdf=str(out), version="0.7.1")

        # 模拟 check_pages 仍报原已存在的 REASON_FRAMES（不应拦截 least_bad 页！）
        def fake_check(source, output, pages, **kwargs):
            return {p: PageVerdict(p, reasons=[REASON_FRAMES]) for p in pages}

        with patch.object(component, "component_paths", return_value=self.fake_bd_paths), \
                patch.object(component, "translate_pdf", side_effect=fake_bd), \
                patch("core.formats.pdf.pdf_babeldoc_check.check_pages", side_effect=fake_check), \
                patch("core.formats.pdf.pdf_route_pick._remove_stray_rules", side_effect=lambda src_p, pnum, pdf_p: stray_calls.append(pnum) or 2):
            outcome = pdf_rewrite.rewrite("t5-layout-stray")

        self.assertEqual(outcome.updated_pages, {fkey: [2]})
        self.assertEqual(stray_calls, [2])
        self.assertIn("版式页手动修改", _page_text(out_pdf, 1))

    # ── 6. 组件缺失降级：纯 BabelDOC 只读；混合任务原位页仍可编辑写回 ──

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_06_missing_component_degrades_pure_and_preserves_mixed_inplace(self) -> None:
        # (A) 纯 BabelDOC 任务在组件缺失时降级只读
        p1_item = CollectedParagraph(seq=0, page=1, pages=[1], para_index=0, text="Pure reflow text.", batch_inputs=["Pure reflow text."], batch_pos=0)
        pure_src, _pure_out, _pure_comp, pure_fkey = _build_babeldoc_ledger_fixture(
            self.root,
            "t6-pure-bd",
            source_pages=[["Pure reflow text."]],
            output_pages=[["纯段落重排译文"]],
            batches={
                "main": {
                    "batch_id": "main",
                    "batch_pages": [1],
                    "lang_in": "en",
                    "lang_out": "zh",
                    "font_family": "serif",
                    "babeldoc_version": "0.7.1",
                    "url_gaps_enabled": True,
                    "collected_items": [p1_item],
                    "answers": {"Pure reflow text.": "纯段落重排译文"},
                    "review_by_source": {},
                    "untranslated_sources": set(),
                    "fallback_answers": {},
                }
            },
            page_batch={1: "main"},
        )
        self._register_history_task("t6-pure-bd", source_path=pure_src)
        svc = ReviewEditService(self.app.state.task_manager, None)

        with patch.object(component, "component_paths", return_value=None):
            summary = svc.summary("t6-pure-bd")
            self.assertTrue(summary["available"])
            self.assertFalse(summary["rewritable"])
            self.assertIn("段落重排组件", summary["reason"])
            self.assertFalse(summary["pdf_scope"]["babeldoc_component_installed"])
            page_data = svc.page("t6-pure-bd")
            self.assertFalse(page_data["files"][0]["rows"][0]["writable"])
            with self.assertRaises(TaskInputError):
                svc.save("t6-pure-bd", pure_fkey, "p1:B0000", "改不动")

        # (B) 混合 inplace + babeldoc 任务在组件缺失时：inplace 页照常编辑写回，babeldoc 行标 writable=False
        mix_src = self.root / "t6_mix.pdf"
        mdoc = fitz.open()
        mp1 = mdoc.new_page(width=A2[0], height=A2[1])
        mp1.insert_text((90, 120), "Plan de toiture", fontsize=22, fontname="helv")
        mp2 = mdoc.new_page(width=A4[0], height=A4[1])
        mp2.insert_text((60, 100), "Reflow p2", fontsize=11, fontname="helv")
        mdoc.save(mix_src)
        mdoc.close()
        settings = _make_settings()
        hooks = _make_hooks(lambda texts, _p: {t: {"Plan de toiture": "屋面平面图"}.get(t, t) for t in texts})
        from core.formats.pdf.pdf_vector import runner as vec_runner

        p1_work = self.root / "t6_p1"
        p1_work.mkdir(parents=True, exist_ok=True)
        res1 = vec_runner.translate_page_inplace(
            mix_src,
            0,
            p1_work,
            translate=hooks.translate,
            target_lang="zh",
            font_style="sans",
            source_lang="fr",
            native_only=True,
        )
        self.assertTrue(res1.ok)
        p2_single = self.root / "t6_p2.pdf"
        _make_single_page_pdf(p2_single, ["第二页原重排译文"])
        mix_out = self.root / "t6_mix_out.pdf"
        with fitz.open() as out_doc, fitz.open(res1.output_pdf) as d1, fitz.open(p2_single) as d2:
            out_doc.insert_pdf(d1)
            out_doc.insert_pdf(d2)
            out_doc.save(mix_out)

        p2_item = CollectedParagraph(seq=0, page=2, pages=[2], para_index=0, text="Reflow p2", batch_inputs=["Reflow p2"], batch_pos=0)
        record = PdfFileRecord(
            name=mix_src.name,
            source_path=str(mix_src),
            relative_path=mix_src.name,
            source_copy_path=str(mix_src),
            translated_pdf_path=str(mix_out),
            status="completed",
            page_count=2,
            pages=[
                PdfPageRecord(page_number=1, source_image_path="", inplace_requested=True, inplace_status="done", inplace_pdf_path=str(res1.output_pdf), status="success"),
                PdfPageRecord(page_number=2, source_image_path="", babeldoc_status="done", babeldoc_pdf_path=str(p2_single), status="success"),
            ],
        )
        runner = SimpleNamespace(
            _prepared_files=[SimpleNamespace(item=PdfFileItem(path=mix_src, name=mix_src.name, size_kb=1.0, page_count=2), record=record, translated_pages_dir=self.root)],
            _settings=settings,
            _assembled_page_maps={str(mix_src): {"output_page_count": 2, "page_output_indices": {1: 0, 2: 1}}},
            _review_inplace_pages={(str(mix_src), 1): {"route": "inplace", "manifest_path": str(p1_work / "manifest.json"), "writeback_path": str(p1_work / "writeback.json"), "inplace_pdf_path": str(res1.output_pdf), "source_lang": "fr"}},
            _document_contexts={},
            _babeldoc_batches={
                str(mix_src): {
                    "main": {
                        "batch_id": "main",
                        "batch_pages": [2],
                        "lang_in": "en",
                        "lang_out": "zh",
                        "font_family": "serif",
                        "babeldoc_version": "0.7.1",
                        "url_gaps_enabled": True,
                        "collected_items": [p2_item],
                        "answers": {"Reflow p2": "第二页原重排译文"},
                        "review_by_source": {},
                        "untranslated_sources": set(),
                        "fallback_answers": {},
                    }
                }
            },
            _babeldoc_page_batch={(str(mix_src), 2): "main"},
            _babeldoc_verdict_reasons={},
            _babeldoc_stray_rules_pages=set(),
            _finished_output_dir=str(self.root),
            _finished_manifest_path="",
        )
        pdf_ledger.save(runner, task_id="t6-mixed-degrade", state="done", result={"output_dir": str(self.root)})
        self._register_history_task("t6-mixed-degrade", source_path=mix_src)

        with patch.object(component, "component_paths", return_value=None):
            mix_summary = svc.summary("t6-mixed-degrade")
            self.assertTrue(mix_summary["available"])
            self.assertTrue(mix_summary["rewritable"])  # 不连累原位替换页！
            mix_page = svc.page("t6-mixed-degrade")
            mix_fkey = mix_page["files"][0]["key"]
            inplace_row = next(r for r in mix_page["files"][0]["rows"] if r["route"] == "inplace")
            bd_row = next(r for r in mix_page["files"][0]["rows"] if r["route"] == "babeldoc")
            self.assertTrue(inplace_row["writable"])
            self.assertFalse(bd_row["writable"])
            self.assertIn("段落重排组件", bd_row["unwritable_reason"])
            # 改 babeldoc 行被拒，改 inplace 行成功并正常写回，且第 2 页 BabelDOC 原样保留
            with self.assertRaises(TaskInputError):
                svc.save("t6-mixed-degrade", mix_fkey, bd_row["key"], "改不动")
            svc.save("t6-mixed-degrade", mix_fkey, inplace_row["key"], "降级模式屋顶图")
            mix_outcome = pdf_rewrite.rewrite("t6-mixed-degrade")
            self.assertEqual(mix_outcome.updated_pages, {mix_fkey: [1]})
            self.assertIn("降级模式屋顶图", _page_text(mix_out, 0))
            self.assertIn("第二页原重排译文", _page_text(mix_out, 1))
            # 若待写回中强行塞入 babeldoc 改动，rewrite 抛混合提示
            store.save_edits("t6-mixed-degrade", {mix_fkey: {bd_row["key"]: "强塞修改"}})
            with self.assertRaises(RewriteError) as mix_err:
                pdf_rewrite.rewrite("t6-mixed-degrade")
            self.assertIn("撤销对段落重排页的修改", str(mix_err.exception))

    # ── 7. 没接核心的旧通路安全忽略 + check_pages 分级豁免 ──

    def test_07_old_path_ignored_and_tiered_check_pages_gate(self) -> None:
        # (A) 没接统一核心（无文本翻译服务、接核心以前的旧任务）时无 _babeldoc_batches，BabelDOC 页安全归入
        # other_uneditable_pages，不崩溃
        src = self.root / "t7_old.pdf"
        out = self.root / "t7_old_out.pdf"
        _make_text_pdf(src, [["Old path page 1"]])
        _make_text_pdf(out, [["旧通路译文"]])
        old_runner = SimpleNamespace(
            _prepared_files=[
                SimpleNamespace(
                    item=PdfFileItem(path=src, name=src.name, size_kb=1.0, page_count=1),
                    record=PdfFileRecord(
                        name=src.name,
                        source_path=str(src),
                        relative_path=src.name,
                        translated_pdf_path=str(out),
                        status="completed",
                        page_count=1,
                        pages=[PdfPageRecord(page_number=1, source_image_path="", babeldoc_status="done", status="success")],
                    ),
                    translated_pages_dir=self.root,
                )
            ],
            _settings=_make_settings(),
            _assembled_page_maps={str(src): {"output_page_count": 1, "page_output_indices": {1: 0}}},
            _review_inplace_pages={},
            _babeldoc_batches={},
            _babeldoc_page_batch={},
            _finished_output_dir=str(self.root),
            _finished_manifest_path="",
        )
        self.assertIsNone(pdf_ledger.save(old_runner, task_id="t7-old-path", state="done", result={}))

        # (B) check_pages 分级豁免验证
        # 1. 手动编辑豁免（数字 / 保留原文 / 异语种）：无报错、无警告
        exempt_verdict = PageVerdict(1, reasons=[REASON_NUMBERS, REASON_UNTRANSLATED, REASON_SCRIPT])
        self.assertEqual(pdf_babeldoc_rewrite.evaluate_rewrite_verdict(1, exempt_verdict), [])

        # 2. 软警告（上下标压平）：放行并附中文警告
        soft_verdict = PageVerdict(2, reasons=[REASON_SUBSCRIPTS, REASON_NUMBERS])
        warnings = pdf_babeldoc_rewrite.evaluate_rewrite_verdict(2, soft_verdict)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["kind"], "babeldoc_subscripts")
        self.assertIn("上下标", warnings[0]["message"])

        # 3. 硬拦截（残留标记 REASON_MARKUP / 新增图丢失 REASON_FIGURES）：中止且不覆盖输出
        with self.assertRaises(RewriteError) as mk_err:
            pdf_babeldoc_rewrite.evaluate_rewrite_verdict(3, PageVerdict(3, reasons=[REASON_MARKUP]))
        self.assertIn("排版标记", str(mk_err.exception))

        with self.assertRaises(RewriteError) as fig_err:
            pdf_babeldoc_rewrite.evaluate_rewrite_verdict(3, PageVerdict(3, reasons=[REASON_FIGURES]), initial_check_reasons=[])
        self.assertIn("图或框线丢了", str(fig_err.exception))

        # 4. 端到端验证：若重排结果正文漏出 {v1}，被 REASON_MARKUP 硬拦截且原输出 PDF 零字节改动
        p1_item = CollectedParagraph(seq=0, page=1, pages=[1], para_index=0, text="Value is {v1}.", batch_inputs=["Value is {v1}."], batch_pos=0)
        _src2, out_pdf2, _comp2, fkey2 = _build_babeldoc_ledger_fixture(
            self.root,
            "t7-markup-block",
            source_pages=[["Value is 42."]],
            output_pages=[["数值为 42。"]],
            batches={
                "main": {
                    "batch_id": "main",
                    "batch_pages": [1],
                    "lang_in": "en",
                    "lang_out": "zh",
                    "font_family": "serif",
                    "babeldoc_version": "0.7.1",
                    "url_gaps_enabled": True,
                    "collected_items": [p1_item],
                    "answers": {"Value is {v1}.": "数值为 {v1}。"},
                    "review_by_source": {},
                    "untranslated_sources": set(),
                    "fallback_answers": {},
                }
            },
            page_batch={1: "main"},
        )
        before_sha = _sha256_bytes(out_pdf2)
        store.save_edits("t7-markup-block", {fkey2: {"p1:B0000": "修改后值为 {v1}。"}})

        def fake_leaked_markup(source, work_dir, *, pages, translate, **kwargs):
            out_m = Path(work_dir) / "out" / "mono.pdf"
            # 模拟 BabelDOC 把 {v1} 原样漏印进了 PDF 正文
            _make_text_pdf(out_m, [["修改后值为 {v1}。"]])
            return component.BabelDocResult(True, output_pdf=str(out_m), version="0.7.1")

        with patch.object(component, "component_paths", return_value=self.fake_bd_paths), \
                patch.object(component, "translate_pdf", side_effect=fake_leaked_markup):
            with self.assertRaises(RewriteError) as leak_err:
                pdf_rewrite.rewrite("t7-markup-block")
            self.assertIn("排版标记", str(leak_err.exception))
        self.assertEqual(_sha256_bytes(out_pdf2), before_sha)
