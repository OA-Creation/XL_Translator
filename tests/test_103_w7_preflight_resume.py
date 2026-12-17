"""Item 103 · Wave 2 · W7 单元测试：
- A-01: CAD 句/批级断点续译账本（DrawingCoreFlow / CadTaskRunner）
- B-05: 拖入/扫描 1 秒静默体检（CAD 天正代理实体探测 & PDF 页面构成 1 句人话概况）
- A-07: 老 .xls / .doc 自动按 Office → LibreOffice 静默无损转换，仅双缺失才轻提示
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api.surfaces import get_surface
from api.surfaces.pdf import (
    PdfSurface,
    format_pdf_page_composition_summary,
    probe_pdf_page_composition,
)
from api.task_contracts import REASON_NEEDS_CONFIRMATION, TaskInputError, TaskOptions
from core.formats.cad.cad_scan import PROXY_ENTITY_WARNING, probe_cad_proxy, scan_dxf_proxy_entities
from core.formats.cad.cad_task_runner import CadTaskRunner
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.legacy_office_converter import (
    convert_legacy_office_silent,
    probe_legacy_office_converter,
)
from core.formats.pdf.pdf_models import PdfFileItem, PdfScanResult, SOURCE_TYPE_PDF
from core.formats.pdf.pdf_routes import PageKindCounts
from core.translation_core import resume_ledger
from core.translation_core.drawing_flow import attach_resume_ledger
from settings import AppSettings


def _minimal_dxf(*texts: str, extra_entities: str = "") -> str:
    body = "".join(
        f"0\nTEXT\n8\nA\n10\n{i * 20}\n20\n0\n40\n2.5\n1\n{text}\n"
        for i, text in enumerate(texts)
    )
    return f"0\nSECTION\n2\nENTITIES\n{body}{extra_entities}0\nENDSEC\n0\nEOF\n"


class _CountingTranslator:
    """按原文返回译文并记录每次真实调用，便于断言续译零重复计费。"""

    def __init__(self, mapping: dict[str, str], *, fail_on: set[str] | None = None) -> None:
        self.mapping = dict(mapping)
        self.fail_on = set(fail_on or ())
        self.calls: list[list[str]] = []

    def __call__(self, texts, _glossary, progress=None, **_kwargs):
        items = list(texts)
        self.calls.append(items)
        out: dict[str, str] = {}
        for text in items:
            if text in self.fail_on:
                continue
            out[text] = self.mapping.get(text, f"EN:{text}")
        if progress is not None:
            progress(len(out), max(1, len(items)))
        return out


# ── A-01: CAD 句/批级断点续译账本 ─────────────────────────────────────────


def test_a01_drawing_core_flow_records_and_replays_finals_with_zero_api_calls(tmp_path: Path) -> None:
    dxf = tmp_path / "plan.dxf"
    dxf.write_text(_minimal_dxf("钢筋混凝土结构总说明", "抗震设防烈度七度"), encoding="utf-8")
    ledger_path = tmp_path / resume_ledger.LEDGER_NAME
    mapping = {
        "钢筋混凝土结构总说明": "General Notes for Reinforced Concrete Structure",
        "抗震设防烈度七度": "Seismic Fortification Intensity 7",
    }

    first_model = _CountingTranslator(mapping)
    writer1 = resume_ledger.LedgerWriter(ledger_path)
    writer1.task(surface="cad", target_lang="en", files=[str(dxf)])
    pipeline1 = CadTranslationPipeline(converter=None, translator=first_model)
    attach_resume_ledger(pipeline1, writer=writer1, replay=None)
    options = CadPipelineOptions(source_lang="zh", target_lang="en", display_mode="translation")
    res1 = pipeline1.translate_file(dxf, tmp_path / "out1.dxf", options=options)
    assert res1.stats.changed == 2
    assert len(first_model.calls) == 1
    assert ledger_path.is_file()

    # 第二次续译：加载账本后，已定稿句段全部零模型命中，不发任何 API 请求。
    replay = resume_ledger.load([ledger_path])
    finals_count, _answered_count = replay.counts()
    assert finals_count == 2

    second_model = _CountingTranslator(mapping)
    pipeline2 = CadTranslationPipeline(converter=None, translator=second_model)
    attach_resume_ledger(pipeline2, writer=resume_ledger.LedgerWriter(tmp_path / "ledger2.jsonl"), replay=replay)
    res2 = pipeline2.translate_file(dxf, tmp_path / "out2.dxf", options=options)
    assert res2.stats.changed == 2
    assert second_model.calls == []


def test_a01_drawing_core_flow_replays_partial_paid_answers_after_mid_drawing_interruption(
    tmp_path: Path,
) -> None:
    dxf = tmp_path / "big_drawing.dxf"
    dxf.write_text(
        _minimal_dxf("柱网平面布置图", "基础底板配筋图", "屋面排水坡度详图"),
        encoding="utf-8",
    )
    ledger_path = tmp_path / resume_ledger.LEDGER_NAME
    mapping = {
        "柱网平面布置图": "Column Grid Plan",
        "基础底板配筋图": "Foundation Slab Reinforcement Drawing",
        "屋面排水坡度详图": "Roof Drainage Slope Detail",
    }

    # 模拟第一轮翻完前两句、第三句请求失败/中断（前两句已写入 answer，第三句缺失）。
    partial_model = _CountingTranslator(mapping, fail_on={"屋面排水坡度详图"})
    writer1 = resume_ledger.LedgerWriter(ledger_path)
    pipeline1 = CadTranslationPipeline(converter=None, translator=partial_model)
    attach_resume_ledger(pipeline1, writer=writer1, replay=None)
    options = CadPipelineOptions(source_lang="zh", target_lang="en", display_mode="translation")
    pipeline1.translate_file(dxf, tmp_path / "out_partial.dxf", options=options)
    assert len(partial_model.calls) == 1
    assert len(partial_model.calls[0]) == 3

    # 人为移除 final 行以模拟「中途崩溃/强退、只留 answer 行」的极端断点场景。
    only_answers = [
        line for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if '"k":"final"' not in line
    ]
    ledger_path.write_text("\n".join(only_answers) + "\n", encoding="utf-8")

    replay = resume_ledger.load([ledger_path])
    finals_count, answered_count = replay.counts()
    assert finals_count == 0
    assert answered_count == 2

    # 第二轮续译（哪怕换了新模型，指纹不含模型名）：前 2 句从 answer 直接零模型命中，
    # 模型仅被请求未付过费的第 3 句！
    resume_model = _CountingTranslator(mapping)
    pipeline2 = CadTranslationPipeline(converter=None, translator=resume_model)
    attach_resume_ledger(pipeline2, writer=resume_ledger.LedgerWriter(tmp_path / "ledger_resume.jsonl"), replay=replay)
    res2 = pipeline2.translate_file(dxf, tmp_path / "out_resumed.dxf", options=options)
    assert res2.stats.changed == 3
    assert resume_model.calls == [["屋面排水坡度详图"]]


def test_a01_drawing_core_flow_replays_language_translator_answers(tmp_path: Path) -> None:
    dxf = tmp_path / "mixed.dxf"
    dxf.write_text(_minimal_dxf("Type A", "剪力墙配筋"), encoding="utf-8")
    ledger_path = tmp_path / resume_ledger.LEDGER_NAME

    lang_calls: list[list[str]] = []

    def fake_lang_translator(texts, _glossary, **_kwargs):
        lang_calls.append(list(texts))
        return {t: (t if t == "Type A" else f"ZH:{t}", "en" if t == "Type A" else "zh") for t in texts}

    plain_model = _CountingTranslator({"剪力墙配筋": "Shear Wall Reinforcement"})
    writer1 = resume_ledger.LedgerWriter(ledger_path)
    pipeline1 = CadTranslationPipeline(
        converter=None,
        translator=plain_model,
        language_translator=fake_lang_translator,
    )
    attach_resume_ledger(pipeline1, writer=writer1, replay=None)
    options = CadPipelineOptions(source_lang="auto", target_lang="en", display_mode="translation")
    pipeline1.translate_file(dxf, tmp_path / "out1.dxf", options=options)

    replay = resume_ledger.load([ledger_path])
    lang_calls_before = len(lang_calls)
    plain_model2 = _CountingTranslator({"剪力墙配筋": "Shear Wall Reinforcement"})
    pipeline2 = CadTranslationPipeline(
        converter=None,
        translator=plain_model2,
        language_translator=fake_lang_translator,
    )
    attach_resume_ledger(pipeline2, writer=None, replay=replay)
    pipeline2.translate_file(dxf, tmp_path / "out2.dxf", options=options)
    assert plain_model2.calls == []
    assert len(lang_calls) == lang_calls_before


def test_a01_cad_task_runner_resumes_from_previous_run_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path / "appdata"))
    dxf = tmp_path / "site.dxf"
    dxf.write_text(_minimal_dxf("总平面图", "给排水设计说明"), encoding="utf-8")
    out1 = tmp_path / "out_first"
    out2 = tmp_path / "out_second"

    mapping = {"总平面图": "Site Master Plan", "给排水设计说明": "Plumbing Design Notes"}
    file_item = SimpleNamespace(path=dxf, name=dxf.name, format="dxf")
    options = CadPipelineOptions(source_lang="zh", target_lang="en", display_mode="translation")

    # 模拟真实引擎在单张图纸翻译中途分批落盘后遭遇断网崩溃（第 1 批已写入账本，第 2 批抛异常）。
    resume_ctx: dict[str, object] = {"fp": "", "replay": None, "writer": None}
    run1_calls: list[list[str]] = []

    def crashing_translator(texts, _glossary, **_kwargs):
        writer = resume_ctx["writer"]
        fp = str(resume_ctx["fp"])
        run1_calls.append(list(texts))
        if isinstance(writer, resume_ledger.LedgerWriter):
            writer.answer(fp, "总平面图", mapping["总平面图"])
        raise RuntimeError("模拟翻译至一半断网中断")

    setattr(
        crashing_translator,
        "_set_resume_context",
        lambda *, fp, replay, writer: resume_ctx.update({"fp": fp, "replay": replay, "writer": writer}),
    )

    runner1 = CadTaskRunner(
        [file_item],
        source_root=tmp_path,
        output_dir=out1,
        translator=crashing_translator,
        options=options,
    )
    runner1._run()
    assert run1_calls == [["总平面图", "给排水设计说明"]]
    assert (runner1._run_dir / resume_ledger.LEDGER_NAME).is_file()

    # 第二次传入 resume_output_dir=out1：上次整图未能写完，但账本里已有「总平面图」的已付费回答，
    # 续译时直接零模型命中复用，仅将未译出的「给排水设计说明」发给模型！
    model2 = _CountingTranslator(mapping)
    runner2 = CadTaskRunner(
        [file_item],
        source_root=tmp_path,
        output_dir=out2,
        translator=model2,
        options=options,
        resume_output_dir=out1,
    )
    runner2._run()
    assert model2.calls == [["给排水设计说明"]]


def test_a01_fingerprint_changes_on_target_lang_change(tmp_path: Path) -> None:
    dxf = tmp_path / "fp.dxf"
    dxf.write_text(_minimal_dxf("结构说明"), encoding="utf-8")
    ledger_path = tmp_path / resume_ledger.LEDGER_NAME

    model_en = _CountingTranslator({"结构说明": "Structural Notes"})
    p1 = CadTranslationPipeline(converter=None, translator=model_en)
    attach_resume_ledger(p1, writer=resume_ledger.LedgerWriter(ledger_path), replay=None)
    p1.translate_file(dxf, tmp_path / "en.dxf", options=CadPipelineOptions(source_lang="zh", target_lang="en"))

    # 目标语言换为法文时，指纹不一致，不应错用英文定稿。
    model_fr = _CountingTranslator({"结构说明": "Notes de structure"})
    p2 = CadTranslationPipeline(converter=None, translator=model_fr)
    attach_resume_ledger(p2, writer=None, replay=resume_ledger.load([ledger_path]))
    p2.translate_file(dxf, tmp_path / "fr.dxf", options=CadPipelineOptions(source_lang="zh", target_lang="fr"))
    assert model_fr.calls == [["结构说明"]]


# ── B-05: 拖入/扫描 1 秒静默体检（CAD 天正代理预警 & PDF 人话概况）──────────


def test_b05_cad_proxy_probe_detects_acad_proxy_and_tarch_entities(tmp_path: Path) -> None:
    tarch_dxf = tmp_path / "tarch.dxf"
    tarch_dxf.write_text(
        _minimal_dxf(
            "平面图",
            extra_entities="0\nACAD_PROXY_ENTITY\n100\nAcDbProxyEntity\n2\nTCH_TEXT\n0\nTD_WALL\n",
        ),
        encoding="utf-8",
    )
    probe = scan_dxf_proxy_entities(tarch_dxf)
    assert probe.has_proxy is True
    assert probe.proxy_entity_count == 1
    assert probe.tarch_marker_count >= 2
    assert "ACAD_PROXY_ENTITY" in probe.markers
    assert probe.note == PROXY_ENTITY_WARNING

    clean_dxf = tmp_path / "clean.dxf"
    clean_dxf.write_text(_minimal_dxf("普通图纸标注"), encoding="utf-8")
    clean_probe = scan_dxf_proxy_entities(clean_dxf)
    assert clean_probe.has_proxy is False
    assert clean_probe.note == ""


def test_b05_cad_proxy_probe_checks_cached_work_dxf_for_dwg(tmp_path: Path) -> None:
    dwg = tmp_path / "drawing.dwg"
    dwg.write_bytes(b"AC1032 dummy dwg")
    cached_dxf = tmp_path / "drawing_cached.dxf"
    cached_dxf.write_text(
        _minimal_dxf("标注", extra_entities="0\nACAD_PROXY_ENTITY\n8\n0\n"),
        encoding="utf-8",
    )

    class _FakeCache:
        def get(self, path: Path) -> Path | None:
            return cached_dxf if Path(path) == dwg else None

    probe = probe_cad_proxy(dwg, cache=_FakeCache())
    assert probe.has_proxy is True
    assert probe.note == PROXY_ENTITY_WARNING


def test_b05_cad_surface_scan_response_includes_non_blocking_proxy_warning(tmp_path: Path) -> None:
    tarch_dxf = tmp_path / "tarch_plan.dxf"
    tarch_dxf.write_text(
        _minimal_dxf("设计总说明", extra_entities="0\nACAD_PROXY_ENTITY\n2\nTCH_ELEVATION\n"),
        encoding="utf-8",
    )
    req = SimpleNamespace(
        source_language="auto",
        target_language="en",
        include_block_text=True,
        locked_blocks="",
        locked_layers="",
    )
    with patch("api.surfaces.cad.probe_status", return_value={"converter": "/fake/oda", "enabled": True, "oda": "connected"}):
        payload = get_surface("cad").scan_response(req, [tarch_dxf])
    assert payload is not None
    assert payload["items"][0]["has_proxy_entities"] is True
    assert payload["items"][0]["note"] == PROXY_ENTITY_WARNING
    assert payload["summary"]["proxy_warning_file_count"] == 1
    assert payload["summary"]["note"] == PROXY_ENTITY_WARNING
    assert payload["risk"]["proxy_warning"] == PROXY_ENTITY_WARNING
    # 保持既有契约：已连接转换工具时 risk.message 仍为空串，不阻断正常流程。
    assert payload["risk"]["message"] == ""


def test_b05_pdf_page_composition_human_summary_formats_and_probes(tmp_path: Path) -> None:
    assert (
        format_pdf_page_composition_summary(total_pages=18, text_pages=14, drawing_pages=0, scan_pages=4)
        == "共 18 页：14 页文字页保持排版，4 页扫描图页图像重绘"
    )
    assert (
        format_pdf_page_composition_summary(total_pages=12, text_pages=6, drawing_pages=2, scan_pages=4)
        == "共 12 页：6 页文字页保持排版，2 页图纸页原位替换，4 页扫描图页图像重绘"
    )
    assert (
        format_pdf_page_composition_summary(total_pages=0, text_pages=0, drawing_pages=0, scan_pages=0, image_count=3)
        == "共 3 张图片：图像重绘"
    )

    fake_pdf = tmp_path / "spec.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4 dummy")
    items = [
        PdfFileItem(path=fake_pdf, name="spec.pdf", size_kb=100.0, page_count=18, source_type=SOURCE_TYPE_PDF),
    ]
    with patch("core.formats.pdf.pdf_routes.count_page_kinds", return_value=PageKindCounts(text=14, drawing=0, scan=4)):
        info = probe_pdf_page_composition(items, budget_seconds=0.9)
    assert info["text_page_count"] == 14
    assert info["scan_page_count"] == 4
    assert info["note"] == "共 18 页：14 页文字页保持排版，4 页扫描图页图像重绘"

    raw_scan = PdfScanResult(root=tmp_path, include_images=False, items=items)
    with (
        patch("core.formats.pdf.pdf_image_translation.scan_pdf_sources", return_value=raw_scan),
        patch("core.formats.pdf.pdf_routes.count_page_kinds", return_value=PageKindCounts(text=14, drawing=0, scan=4)),
    ):
        scanned = PdfSurface().scan_sources(tmp_path, SimpleNamespace(include_images=False))
        summary = scanned.summary
    assert summary["page_composition_note"] == "共 18 页：14 页文字页保持排版，4 页扫描图页图像重绘"
    assert summary["note"] == summary["page_composition_note"]
    assert summary["total_page_or_image_count"] == 18


# ── A-07: 老 .xls / .doc 自动按 Office → LibreOffice 静默无损转换 ──────────


def test_a07_excel_preflight_silent_with_libreoffice_and_prompts_only_when_both_missing(tmp_path: Path) -> None:
    settings = AppSettings()
    xls_item = SimpleNamespace(path=tmp_path / "legacy.xls", format="xls")

    # 仅有 LibreOffice（无本机 Excel）：静默放行，不抛阻断弹窗异常！
    with (
        patch("api.surfaces.excel.require_translation_model"),
        patch("api.surfaces.excel.get_local_excel_availability", return_value=(False, "未安装")),
        patch("api.surfaces.excel.libreoffice_xls_conversion_available", return_value=True),
    ):
        get_surface("excel").validate_preflight(files=[xls_item], settings=settings, options=TaskOptions())

    # Excel 与 LibreOffice 双缺失：给出清晰简短引导，保留 confirmable accept。
    with (
        patch("api.surfaces.excel.require_translation_model"),
        patch("api.surfaces.excel.get_local_excel_availability", return_value=(False, "未安装")),
        patch("api.surfaces.excel.libreoffice_xls_conversion_available", return_value=False),
    ):
        with pytest.raises(TaskInputError) as exc_info:
            get_surface("excel").validate_preflight(files=[xls_item], settings=settings, options=TaskOptions())
    assert exc_info.value.reason == REASON_NEEDS_CONFIRMATION
    assert exc_info.value.accept == {"allow_xls_fallback": True}
    assert "LibreOffice" in str(exc_info.value)


def test_a07_word_preflight_silent_with_libreoffice_and_prompts_only_when_both_missing(tmp_path: Path) -> None:
    settings = AppSettings()
    doc_item = SimpleNamespace(path=tmp_path / "legacy.doc", format="doc")

    # 仅有 LibreOffice（无本机 Word）：静默放行！
    with (
        patch("api.surfaces.word.require_translation_model"),
        patch("api.surfaces.word._native_word_automation_availability", return_value=(False, "未安装")),
        patch("api.surfaces.word.libreoffice_doc_conversion_available", return_value=True),
    ):
        get_surface("word").validate_preflight(files=[doc_item], settings=settings, options=TaskOptions())

    # Word 与 LibreOffice 双缺失：给出轻提示。
    with (
        patch("api.surfaces.word.require_translation_model"),
        patch("api.surfaces.word._native_word_automation_availability", return_value=(False, "未安装")),
        patch("api.surfaces.word.libreoffice_doc_conversion_available", return_value=False),
    ):
        with pytest.raises(TaskInputError) as exc_info:
            get_surface("word").validate_preflight(files=[doc_item], settings=settings, options=TaskOptions())
    assert exc_info.value.reason == REASON_NEEDS_CONFIRMATION
    assert exc_info.value.accept == {"allow_doc_fallback": True}
    assert "LibreOffice" in str(exc_info.value)


def test_a07_legacy_converter_prefers_office_then_falls_back_to_libreoffice_headless(tmp_path: Path) -> None:
    xls = tmp_path / "report.xls"
    xls.write_bytes(b"legacy xls")
    lo_out = tmp_path / "lo_tmp.xlsx"
    lo_out.write_bytes(b"PK\x03\x04 xlsx")
    work_dir = tmp_path / "work"

    with (
        patch("core.legacy_office_converter.get_local_excel_availability", return_value=(False, "未安装")),
        patch("core.legacy_office_converter.libreoffice_xls_conversion_available", return_value=True),
        patch("core.legacy_office_converter.convert_xls_with_libreoffice", return_value=lo_out) as lo_mock,
    ):
        avail = probe_legacy_office_converter("xls")
        assert avail.available is True
        assert avail.engine == "libreoffice"
        converted = convert_legacy_office_silent(xls, work_dir=work_dir)
    lo_mock.assert_called_once_with(xls)
    assert converted.engine == "libreoffice"
    assert converted.lossless is True
    assert converted.path == work_dir / "report.xlsx"
    assert converted.path.is_file()

    # 检查 LibreOffice 无头转换命令包含防抢焦点参数。
    doc = tmp_path / "contract.doc"
    doc.write_bytes(b"legacy doc")
    captured_cmd: list[str] = []

    def _fake_run_cmd(cmd: list[str], *, timeout: int) -> None:
        captured_cmd.extend(cmd)
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        (outdir / f"{doc.stem}.docx").write_bytes(b"PK\x03\x04 docx")

    with (
        patch("core.word_converter._find_soffice", return_value=Path("/fake/soffice")),
        patch("core.word_converter._run_command", side_effect=_fake_run_cmd),
    ):
        from core.word_converter import convert_with_libreoffice

        out_docx = convert_with_libreoffice(doc)
        try:
            assert "--headless" in captured_cmd
            assert "--invisible" in captured_cmd
            assert "--nologo" in captured_cmd
            assert "--nofirststartwizard" in captured_cmd
        finally:
            out_docx.unlink(missing_ok=True)
