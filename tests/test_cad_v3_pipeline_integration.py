"""W4 端到端集成测试：DWG 双语 V3 主管道三级路由、无损重译恢复、默认双语对照与生产入口。"""

from __future__ import annotations

import itertools
import json
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import settings as app_settings
from api.task_contracts import TaskOptions
from api.task_manager import TranslationTaskManager
from core.formats.cad.cad_bilingual_v3 import (
    UNIFIED_TRANSLATION_LAYER,
    OrientedBox,
    resolve_dxf_text_geometry,
)
from core.formats.cad.cad_geometry import read_style_fonts as _style_fonts
from core.formats.cad.cad_task_runner import CadTaskRunner
from core.formats.cad.cad_translation import (
    CadPipelineOptions,
    CadTranslationPipeline,
    _parse_dxf,
)
from core.formats.cad.cad_writeback import APP_NAME, restore_previous_run
from settings import AppSettings, CadOutputSettings, load_settings, save_settings


def _dxf(*pairs: tuple[int, str]) -> str:
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def _drawing(
    *entities: tuple[int, str],
    blocks: tuple[tuple[int, str], ...] = (),
    extra_layers: tuple[str, ...] = (),
    version: str = "AC1027",
) -> str:
    layer_records: list[tuple[int, str]] = [
        (0, "LAYER"), (5, "10"), (100, "AcDbSymbolTableRecord"), (100, "AcDbLayerTableRecord"),
        (2, "0"), (70, "0"), (62, "7"), (6, "CONTINUOUS"),
    ]
    handle_num = 0x100
    for lname in extra_layers:
        handle_num += 1
        layer_records.extend([
            (0, "LAYER"), (5, f"{handle_num:X}"), (100, "AcDbSymbolTableRecord"), (100, "AcDbLayerTableRecord"),
            (2, lname), (70, "0"), (62, "7"), (6, "CONTINUOUS"),
        ])
    pairs: list[tuple[int, str]] = [
        (0, "SECTION"), (2, "HEADER"),
        (9, "$ACADVER"), (1, version),
        (9, "$DWGCODEPAGE"), (3, "ANSI_936"),
        (9, "$HANDSEED"), (5, "500"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "LAYER"), (5, "2"), (70, str(1 + len(extra_layers))),
        *layer_records,
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "STYLE"), (5, "3"), (70, "1"),
        (0, "STYLE"), (5, "11"), (100, "AcDbSymbolTableRecord"), (100, "AcDbTextStyleTableRecord"),
        (2, "Standard"), (70, "0"), (40, "0.0"), (41, "1.0"), (50, "0.0"), (71, "0"),
        (3, "txt.shx"), (4, "gbcbig.shx"),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "APPID"), (5, "9"), (70, "1"),
        (0, "APPID"), (5, "12"), (100, "AcDbSymbolTableRecord"), (100, "AcDbRegAppTableRecord"),
        (2, "ACAD"), (70, "0"),
        (0, "ENDTAB"),
        (0, "ENDSEC"),
    ]
    if blocks:
        pairs.extend([(0, "SECTION"), (2, "BLOCKS"), *blocks, (0, "ENDSEC")])
    pairs.extend([(0, "SECTION"), (2, "ENTITIES"), *entities, (0, "ENDSEC"), (0, "EOF")])
    return _dxf(*pairs)


def _line(handle: str, x1: float, y1: float, x2: float, y2: float, *, layer: str = "0") -> tuple[tuple[int, str], ...]:
    return (
        (0, "LINE"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, layer), (100, "AcDbLine"),
        (10, str(x1)), (20, str(y1)), (30, "0.0"), (11, str(x2)), (21, str(y2)), (31, "0.0"),
    )


def _rect(prefix: str, x0: float, y0: float, x1: float, y1: float, *, layer: str = "0") -> tuple[tuple[int, str], ...]:
    return (
        *_line(f"{prefix}1", x0, y0, x1, y0, layer=layer),
        *_line(f"{prefix}2", x1, y0, x1, y1, layer=layer),
        *_line(f"{prefix}3", x1, y1, x0, y1, layer=layer),
        *_line(f"{prefix}4", x0, y1, x0, y0, layer=layer),
    )


def _text(
    handle: str,
    value: str,
    *,
    x: float,
    y: float,
    height: float = 3.0,
    layer: str = "0",
    style: str = "Standard",
    wf: float | None = None,
) -> tuple[tuple[int, str], ...]:
    out: list[tuple[int, str]] = [
        (0, "TEXT"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, layer), (100, "AcDbText"),
        (10, str(x)), (20, str(y)), (30, "0.0"), (40, str(height)), (1, value),
    ]
    if wf is not None:
        out.append((41, str(wf)))
    out.extend([(7, style), (100, "AcDbText")])
    return tuple(out)


def _mtext_rotated(
    handle: str,
    value: str,
    *,
    x: float,
    y: float,
    height: float = 3.0,
    dx: float = 1.0,
    dy: float = 0.0,
    attach: int = 5,
    layer: str = "0",
) -> tuple[tuple[int, str], ...]:
    return (
        (0, "MTEXT"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, layer), (100, "AcDbMText"),
        (10, str(x)), (20, str(y)), (30, "0.0"), (40, str(height)), (41, "0.0"),
        (71, str(attach)), (72, "5"), (1, value), (7, "Standard"),
        (11, str(dx)), (21, str(dy)), (31, "0.0"), (50, "0.0"),
    )


def _entities(path: Path, entity_type: str) -> list[list[tuple[int, str]]]:
    records = _parse_dxf(path.read_text(encoding="utf-8"))
    starts = [i for i, r in enumerate(records) if r.code == 0] + [len(records)]
    out: list[list[tuple[int, str]]] = []
    for s, e in itertools.pairwise(starts):
        if records[s].value.strip().upper() == entity_type.upper():
            out.append([(r.code, r.value) for r in records[s + 1:e]])
    return out


def _field(body: list[tuple[int, str]], code: int, default: str | None = None) -> str | None:
    return next((v for c, v in body if c == code), default)


def _mtext_full_text(body: list[tuple[int, str]]) -> str:
    return "".join(v for c, v in body if c in {1, 3})


def _translate_v3(
    tmp_path: Path,
    drawing_text: str,
    mapping: dict[str, str],
    *,
    name: str = "plan",
    display_mode: str = "source_first",
    notes_layout_mode: str = "auto",
    target_lang: str = "zh",
    source_lang: str = "auto",
    bilingual_v3: bool = True,
    translation_font: str = "compatible",
):
    src = tmp_path / f"{name}.dxf"
    out = tmp_path / f"{name}_out.dxf"
    src.write_text(drawing_text, encoding="utf-8")
    seen_inputs: list[str] = []

    def translator(texts: list[str], _glossary: dict[str, str]) -> dict[str, str]:
        seen_inputs.extend(texts)
        return {t: mapping[t] for t in texts if t in mapping}

    messages: list[str] = []
    pipeline = CadTranslationPipeline(
        converter=None,
        translator=translator,
        progress=lambda p: messages.append(p.message) if p.message else None,
        trust_translations=True,
    )
    options = CadPipelineOptions(
        source_lang=source_lang,
        target_lang=target_lang,
        display_mode=display_mode,
        notes_layout_mode=notes_layout_mode,
        bilingual_v3=bilingual_v3,
        translation_font=translation_font,
    )
    result = pipeline.translate_file(src, out, options=options)
    return result, out, messages, seen_inputs


# ── 1. 默认配置与真实生产入口（settings / CadSurface / CadTaskRunner） ───────


def test_default_settings_switch_to_source_first_while_preserving_legacy_translation_only(tmp_path, monkeypatch):
    monkeypatch.setattr(app_settings, "APP_DATA_DIR", tmp_path / "app-data")
    monkeypatch.setattr(app_settings, "SETTINGS_PATH", tmp_path / "app-data" / "settings.json")

    fresh = CadOutputSettings()
    assert fresh.display_mode == "source_first"
    assert fresh.notes_layout_mode == "auto"
    assert CadOutputSettings(display_mode="invalid_mode").display_mode == "source_first"

    # 存量老用户磁盘上显式保存的 "translation" 绝对不被强行篡改。
    legacy = AppSettings()
    legacy.cad_output.display_mode = "translation"
    save_settings(legacy)
    reloaded = load_settings()
    assert reloaded.cad_output.display_mode == "translation"
    raw = json.loads((tmp_path / "app-data" / "settings.json").read_text(encoding="utf-8"))
    assert raw["cad_output"]["display_mode"] == "translation"


def test_production_entries_enable_bilingual_v3_and_forward_notes_layout_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(app_settings, "APP_DATA_DIR", tmp_path / "app-data")
    monkeypatch.setattr(app_settings, "SETTINGS_PATH", tmp_path / "app-data" / "settings.json")

    settings = AppSettings()
    settings.cad_output.notes_layout_mode = "sidecar"
    save_settings(settings)

    sample = tmp_path / "sheet.dxf"
    sample.write_text(_drawing(*_text("20", "Poutre principale", x=10, y=10)), encoding="utf-8")

    # 1) API / 应用主入口（api/surfaces/cad.py::CadSurface.build_runner）
    manager = TranslationTaskManager(settings_loader=lambda: settings)
    with (
        patch("api.surfaces.cad.probe_status", return_value={"converter": ""}),
        patch("core.engine_dispatcher.build_role_engine", return_value=object()),
        patch("core.engine_dispatcher.get_system_prompt", return_value="CAD prompt"),
    ):
        runner = manager._build_runner(
            surface="cad",
            files=[SimpleNamespace(path=sample, name=sample.name, format="dxf")],
            settings=settings,
            source_root=tmp_path,
            options=TaskOptions(cad_display_mode=settings.cad_output.display_mode),
            source_lang="auto",
            key_overrides={},
        )
    assert runner._options.bilingual_v3 is True
    assert runner._options.display_mode == "source_first"
    assert runner._options.notes_layout_mode == "sidecar"

    # 2) 直接构造 CadTaskRunner(options=None) 同样继承 settings.cad_output 并开启 V3
    direct_runner = CadTaskRunner(
        [SimpleNamespace(path=sample, name=sample.name, format="dxf")],
        source_root=tmp_path,
        output_dir=tmp_path / "out",
    )
    assert direct_runner._options.bilingual_v3 is True
    assert direct_runner._options.display_mode == "source_first"
    assert direct_runner._options.notes_layout_mode == "sidecar"


# ── 2. Tier 1：设计说明块续行合并、四模式路由与正交保样式外迁 ─────────────────


def _notes_block_drawing(*, frame_right: float = 400.0) -> tuple[str, dict[str, str]]:
    """构造含图框、标题、4 条单行 TEXT 设计说明（其中第 2 条手工硬断成两行续行）的图纸。"""
    entities: list[tuple[int, str]] = [
        *_rect("F", 0, 0, frame_right, 160),
        *_text("20", "GENERAL NOTES:", x=10, y=145, height=3.2, layer="NOTES"),
        *_text("21", "1. All concrete shall be class C25/30 minimum.", x=10, y=136, height=3.0, layer="NOTES"),
        *_text("22", "2. Reinforcement steel shall comply with", x=10, y=129, height=3.0, layer="NOTES"),
        *_text("23", "grade B500B high ductility requirements.", x=10, y=123, height=3.0, layer="NOTES"),
        *_text("24", "3. Minimum concrete cover is 35mm for slabs.", x=10, y=116, height=3.0, layer="NOTES"),
        *_text("25", "4. Verify all dimensions on site before casting.", x=10, y=109, height=3.0, layer="NOTES"),
    ]
    merged_clause_2 = "2. Reinforcement steel shall comply with grade B500B high ductility requirements."
    mapping = {
        "GENERAL NOTES:": "设计总说明：",
        "1. All concrete shall be class C25/30 minimum.": "1. 所有混凝土强度等级不低于 C25/30。",
        merged_clause_2: "2. 钢筋应符合 B500B 高延性级要求。",
        "3. Minimum concrete cover is 35mm for slabs.": "3. 板混凝土最小保护层厚度为 35mm。",
        "4. Verify all dimensions on site before casting.": "4. 浇筑前应在现场核对全部尺寸。",
    }
    return _drawing(*entities, extra_layers=("NOTES",)), mapping


@pytest.mark.parametrize("mode", ["auto", "dual_column", "interleaved", "sidecar", "invalid_fallback"])
def test_tier1_notes_block_continuation_merge_and_all_four_modes(tmp_path, monkeypatch, mode):
    # 本用例验收旧 Tier 1（cad_notes_layout）四模式与横幅提示；显式 =0 走旧路径。
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "0")
    drawing, mapping = _notes_block_drawing(frame_right=420.0)
    result, out, messages, seen = _translate_v3(
        tmp_path,
        drawing,
        mapping,
        name=f"notes_{mode}",
        notes_layout_mode=mode,
        target_lang="zh",
    )
    assert result.stats.changed >= 5
    # 译前续行合并生效：模型收到的是完整第 2 条句子，而不是残缺半截行。
    merged_clause = "2. Reinforcement steel shall comply with grade B500B high ductility requirements."
    assert merged_clause in seen
    assert "2. Reinforcement steel shall comply with" not in seen
    assert "grade B500B high ductility requirements." not in seen

    mtexts = _entities(out, "MTEXT")
    joined_all = "\n".join(_mtext_full_text(m) for m in mtexts)
    assert "B500B" in joined_all and "钢筋应符合" in joined_all
    assert any("设计说明排版" in msg for msg in messages)

    # 伴生图层 NOTES_TRANS 懒创建且带 TrueColor 420 + 细线宽 370=18。
    layers = {_field(body, 2): body for body in _entities(out, "LAYER")}
    assert "NOTES_TRANS" in layers
    assert _field(layers["NOTES_TRANS"], 420) is not None
    assert _field(layers["NOTES_TRANS"], 370) == "18"
    assert APP_NAME in [_field(body, 2) for body in _entities(out, "APPID")]

    if mode == "sidecar":
        # sidecar 模式下原图框内 6 条 TEXT 原位不动，外侧生成副栏 MTEXT（落在图框外侧）。
        assert len(_entities(out, "TEXT")) == 6
        assert any(
            float(_field(m, 10) or "0") > 420.0 or float(_field(m, 20) or "0") < 0.0
            for m in mtexts
        )


def test_tier1_tight_frame_migrates_outside_orthogonally(tmp_path):
    # 极窄图框（宽仅 58，图内双栏无法满足硬门槛）→ 手动 dual_column 自动正交保样式迁出图框外。
    drawing, mapping = _notes_block_drawing(frame_right=58.0)
    _result, out, _messages, _seen = _translate_v3(
        tmp_path,
        drawing,
        mapping,
        name="tight_notes",
        notes_layout_mode="dual_column",
        target_lang="zh",
    )
    # 原图框内 6 条原文 TEXT 保持零位移，外侧副栏落在图框范围之外。
    assert len(_entities(out, "TEXT")) == 6
    mtexts = _entities(out, "MTEXT")
    assert any(
        float(_field(m, 10) or "0") > 58.0 or float(_field(m, 20) or "0") < 0.0
        for m in mtexts
    )


# ── 3. Tier 2：封闭单元格 B3（宽矮 B1 / 方窄 B2 / ATTRIB 落 SEQEND 后 / 微格告警）─


def test_tier2_closed_cells_b1_b2_attrib_and_micro_warning(tmp_path, monkeypatch):
    # 本用例验收旧 Tier 2（B1/B2 封闭格合写与重锚定）；显式 =0 走旧路径。
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "0")
    block_def = (
        (0, "BLOCK"), (5, "80"), (8, "0"), (2, "TB"), (70, "2"), (10, "0"), (20, "0"), (30, "0"),
        (0, "ENDBLK"), (5, "81"), (8, "0"),
    )
    entities: list[tuple[int, str]] = [
        # 1) 宽矮格 (0..80, 0..6)，aspect=13.3，h=2.5 → B1 同行 100% 满字高
        *_rect("A", 0, 0, 80, 6, layer="TITLE"),
        *_text("20", "PROJET", x=2, y=1.5, height=2.5, layer="TITLE", wf=0.7),
        # 2) 方窄格 (0..22, 10..20)，aspect=2.2、行高 10，长译文 → B2 居中对称等大双行
        *_rect("B", 0, 10, 22, 20, layer="TITLE"),
        *_text("21", "STRUCTURE", x=2, y=13.5, height=3.0, layer="TITLE", wf=0.7),
        # 3) ATTRIB 在方窄封闭格 (30..44, 10..20) 内（aspect=1.4 < 2.2 → B2 伴生 MTEXT 必须插在 SEQEND 之后！）
        *_rect("C", 30, 10, 44, 20, layer="TITLE"),
        (0, "INSERT"), (5, "90"), (330, "1F"), (100, "AcDbEntity"), (8, "TITLE"), (100, "AcDbBlockReference"),
        (66, "1"), (2, "TB"), (10, "0"), (20, "0"), (30, "0"),
        (0, "ATTRIB"), (5, "91"), (330, "90"), (100, "AcDbEntity"), (8, "TITLE"), (100, "AcDbText"),
        (10, "32"), (20, "13.5"), (30, "0"), (40, "3.0"), (1, "DESSIN"), (7, "Standard"),
        (100, "AcDbAttribute"), (2, "DRAWING"), (70, "0"),
        (0, "SEQEND"), (5, "92"), (330, "90"), (100, "AcDbEntity"), (8, "TITLE"),
        # 4) 极限微格 (60..66, 10..13.5)，短原文在格内但装不下 1.80mm 等大双行 → 锁定底线并记录复核告警
        *_rect("D", 60, 10, 66, 13.5, layer="TITLE"),
        *_text("22", "N°", x=61.0, y=10.8, height=2.0, layer="TITLE"),
    ]
    drawing = _drawing(*entities, blocks=block_def, extra_layers=("TITLE",))
    mapping = {
        "PROJET": "工程项目",
        "STRUCTURE": "主体结构专业",
        "DESSIN": "施工图纸",
        "N°": "重要施工注意事项说明",
    }
    result, out, _messages, _seen = _translate_v3(
        tmp_path, drawing, mapping, name="cells", target_lang="zh",
    )

    # 1) 格线 100% 原地不动（16 条 LINE 坐标完全未变）
    orig_lines = [(f[0], f[1]) for body in _entities(tmp_path / "cells.dxf", "LINE") for f in body if f[0] in {10, 20, 11, 21}]
    out_lines = [(f[0], f[1]) for body in _entities(out, "LINE") for f in body if f[0] in {10, 20, 11, 21}]
    assert orig_lines == out_lines

    # 2) B1 宽矮格：同行合写且严禁二次连乘压成 < 0.68 畸变细条，字高仍为 2.5
    texts_by_handle = {_field(b, 5): b for b in _entities(out, "TEXT")}
    b1 = texts_by_handle["20"]
    assert _field(b1, 1) == "PROJET / 工程项目"
    assert float(_field(b1, 40) or "0") == pytest.approx(2.5)
    assert float(_field(b1, 41) or "1") >= 0.68 - 1e-6

    # 3) B2 方窄格：原文重锚定至格心 x=11，伴生译文 MTEXT 与原文完全等大
    b2_src = texts_by_handle["21"]
    assert float(_field(b2_src, 11) or "0") == pytest.approx(11.0, abs=0.05)
    b2_trn = next(m for m in _entities(out, "MTEXT") if "主体结构专业" in _mtext_full_text(m))
    assert float(_field(b2_trn, 40) or "0") == pytest.approx(float(_field(b2_src, 40) or "0"), abs=1e-4)
    assert _field(b2_trn, 8) == "TITLE_TRANS"

    # 4) ATTRIB 序列结构合法：INSERT → ATTRIB → SEQEND 中间绝不插入 MTEXT！
    out_records = _parse_dxf(out.read_text(encoding="utf-8"))
    entity_types = [r.value.strip().upper() for r in out_records if r.code == 0 and r.value.strip().upper() in {"INSERT", "ATTRIB", "SEQEND", "MTEXT"}]
    ins_idx = entity_types.index("INSERT")
    assert entity_types[ins_idx:ins_idx + 3] == ["INSERT", "ATTRIB", "SEQEND"]
    assert any("施工图纸" in _mtext_full_text(m) for m in _entities(out, "MTEXT"))

    # 5) 微格告警进入 layout_unresolved
    assert result.stats.layout_unresolved >= 1


# ── 4. Tier 3：7 跨水平配筋阵列（0 引线 + 锁向 + 90=3 遮罩）+ 旋转 MTEXT + XREF ─


def test_tier3_seven_span_rebar_array_zero_leaders_mask_and_rotated_mtext(tmp_path, monkeypatch):
    # 本用例验收旧 Tier 3（C3 背景遮罩 90=3 / 45=1.15）；显式 =0 走旧路径。
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "0")
    entities: list[tuple[int, str]] = []
    # 外图框
    entities.extend(_rect("F", 0, 0, 500, 300, layer="0"))
    # 双向配筋网格背景线（穿过所有 Tier 1 周边槽位，按 C3 规则绝不诱发引线且自动开启 90=3 / 45=1.15 遮罩）
    for r_idx, ry in enumerate((154.5, 143.5)):
        entities.extend(_line(f"RH{r_idx}", 20, ry, 460, ry, layer="REBAR"))
    for v_idx in range(30):
        vx = 35.0 + v_idx * 14.0
        entities.extend(_line(f"RV{v_idx}", vx, 135.0, vx, 165.0, layer="REBAR"))
    # 7 跨水平配筋标注 + 紧贴正下方的免译长度标注 L=2.20m
    for idx in range(7):
        x = 40.0 + idx * 58.0
        entities.extend(_text(f"A{idx}", "Chap T8e=15 Sup", x=x, y=150.0, height=2.5, layer="REBAR"))
        entities.extend(_text(f"B{idx}", "L=2.20m", x=x + 2.0, y=146.5, height=2.2, layer="REBAR"))
    # 90° 竖向 MTEXT（组码 50=0，旋转由 11/21=(0, 1) 决定！）
    entities.extend(_mtext_rotated("C1", "JOINT DE DILATATION", x=470.0, y=150.0, height=2.8, dx=0.0, dy=1.0, attach=5, layer="XREF_A|TEXT"))

    drawing = _drawing(*entities, extra_layers=("REBAR", "XREF_A|TEXT"))
    mapping = {
        "Chap T8e=15 Sup": "上部支座负筋 T8@150",
        "JOINT DE DILATATION": "变形缝",
    }
    _result, out, _messages, _seen = _translate_v3(
        tmp_path, drawing, mapping, name="rebar_array", target_lang="zh",
    )

    # 1) 7 跨水平阵列：0 根引线！
    assert _entities(out, "LEADER") == []

    # 2) 7 个配筋译文 MTEXT 均落在 REBAR_TRANS 图层，Y 坐标拉平一致，且 0 互相重叠，且开启 90=3 / 45=1.15 背景遮罩
    rebar_mtexts = [m for m in _entities(out, "MTEXT") if "上部支座负筋" in _mtext_full_text(m)]
    assert len(rebar_mtexts) == 7
    ys = [float(_field(m, 20) or "0") for m in rebar_mtexts]
    assert max(ys) - min(ys) < 1e-3
    assert all(_field(m, 8) == "REBAR_TRANS" for m in rebar_mtexts)
    assert any(_field(m, 90) == "3" and float(_field(m, 45) or "0") == pytest.approx(1.15) for m in rebar_mtexts)

    # 验证 7 个译文 OBB 彼此 0 碰撞且不撞任何原文/L=2.20m
    out_records = _parse_dxf(out.read_text(encoding="utf-8"))
    out_style_fonts = _style_fonts(out_records)
    starts = [i for i, r in enumerate(out_records) if r.code == 0] + [len(out_records)]
    rebar_obbs: list[OrientedBox] = []
    source_obbs: list[OrientedBox] = []
    for s, e in itertools.pairwise(starts):
        et = out_records[s].value.strip().upper()
        if et == "MTEXT":
            body = [(r.code, r.value) for r in out_records[s + 1:e]]
            if "上部支座负筋" in _mtext_full_text(body):
                rebar_obbs.append(resolve_dxf_text_geometry(out_records[s:e], style_fonts=out_style_fonts).obb)
        elif et == "TEXT":
            source_obbs.append(resolve_dxf_text_geometry(out_records[s:e], style_fonts=out_style_fonts).obb)
    for i in range(len(rebar_obbs)):
        for j in range(i + 1, len(rebar_obbs)):
            assert not rebar_obbs[i].intersects(rebar_obbs[j])
        for sobb in source_obbs:
            assert not rebar_obbs[i].intersects(sobb)

    # 3) 90° 竖向 MTEXT 保留 11/21=(0, 1) 方向角，且 XREF 图层 XREF_A|TEXT 安全回落 XL_BILINGUAL_TRANS
    rot_trn = next(m for m in _entities(out, "MTEXT") if "变形缝" in _mtext_full_text(m))
    assert _field(rot_trn, 8) == UNIFIED_TRANSLATION_LAYER
    dx = float(_field(rot_trn, 11) or "0")
    dy = float(_field(rot_trn, 21) or "0")
    assert math.degrees(math.atan2(dy, dx)) % 360.0 == pytest.approx(90.0, abs=0.5)


# ── 5. 100% 幂等无损重译恢复（V3 重译 + 切回仅译文 + 兼容旧 V1/V2 剥离） ───────


def test_v3_idempotent_retranslation_and_legacy_v1_restore(tmp_path):
    # 综合三层图纸：设计说明块（含续行）+ 封闭格 B1/B2 + 散落配筋标注
    notes_dxf, notes_map = _notes_block_drawing(frame_right=420.0)
    # 在图框内追加封闭格与局部配筋标注
    extra = (
        *_rect("C", 320, 10, 400, 18, layer="TITLE"),
        *_text("60", "ECHELLE", x=322, y=12.5, height=2.5, layer="TITLE"),
        *_text("61", "Chap T8e=15 Sup", x=250, y=50, height=2.5, layer="REBAR"),
        *_text("62", "L=2.20m", x=252, y=46.5, height=2.2, layer="REBAR"),
    )
    # 插入到 ENTITIES 末尾
    marker = "0\nENDSEC\n0\nEOF"
    composite_dxf = notes_dxf.replace(marker, _dxf(*extra) + marker)
    mapping_1 = {
        **notes_map,
        "ECHELLE": "比例",
        "Chap T8e=15 Sup": "上部支座负筋 T8@150",
    }
    mapping_2 = {
        **notes_map,
        "ECHELLE": "绘图比例",
        "Chap T8e=15 Sup": "支座负筋 T8@150",
    }

    # 第一次 V3 双语翻译
    _res1, out1, _m1, _s1 = _translate_v3(tmp_path, composite_dxf, mapping_1, name="run1", notes_layout_mode="dual_column")
    count_text_1 = len(_entities(out1, "TEXT"))
    count_mtext_1 = len(_entities(out1, "MTEXT"))

    # 直接调用 restore_previous_run 验证 100% 还原至原始实体集合与文本
    restored_recs = _parse_dxf(out1.read_text(encoding="utf-8"))
    touched = restore_previous_run(restored_recs)
    assert touched > 0
    orig_texts = sorted(_field(b, 1) or "" for b in _entities(tmp_path / "run1.dxf", "TEXT"))
    restored_path = tmp_path / "restored.dxf"
    restored_path.write_text("".join(f"{r.code}\n{r.value}\n" for r in restored_recs), encoding="utf-8")
    restored_texts = sorted(_field(b, 1) or "" for b in _entities(restored_path, "TEXT"))
    assert restored_texts == orig_texts
    assert _entities(restored_path, "MTEXT") == []
    assert _entities(restored_path, "LEADER") == []

    # 第二次用 V3 对第一次输出重新翻译（换译文）：0 重影、0 残留、实体数量与首次完全一致
    _res2, out2, msgs2, _s2 = _translate_v3(
        tmp_path, out1.read_text(encoding="utf-8"), mapping_2, name="run2", notes_layout_mode="dual_column",
    )
    assert any("此前写入的双语译文" in msg for msg in msgs2)
    assert len(_entities(out2, "TEXT")) == count_text_1
    assert len(_entities(out2, "MTEXT")) == count_mtext_1
    all_out2 = "\n".join(
        [*(f or "" for b in _entities(out2, "TEXT") for f in [_field(b, 1)]), *(_mtext_full_text(m) for m in _entities(out2, "MTEXT"))]
    )
    assert "绘图比例" in all_out2 and "支座负筋 T8@150" in all_out2
    assert "上部支座负筋 T8@150" not in all_out2

    # 第三次从 V3 双语输出切回「仅译文」：100% 干净剥离伴生实体，只留原始数量 TEXT
    _res3, out3, _msgs3, _s3 = _translate_v3(
        tmp_path,
        out2.read_text(encoding="utf-8"),
        {
            "GENERAL NOTES:": "设计总说明：",
            "1. All concrete shall be class C25/30 minimum.": "1. 混凝土 C25/30。",
            "2. Reinforcement steel shall comply with": "2. 钢筋应符合",
            "grade B500B high ductility requirements.": "B500B 要求。",
            "3. Minimum concrete cover is 35mm for slabs.": "3. 保护层 35mm。",
            "4. Verify all dimensions on site before casting.": "4. 现场核对尺寸。",
            "ECHELLE": "绘图比例",
            "Chap T8e=15 Sup": "支座负筋 T8@150",
        },
        name="run3_only",
        display_mode="translation",
    )
    assert _entities(out3, "MTEXT") == []
    assert len(_entities(out3, "TEXT")) == len(orig_texts)

    # 兼容老图纸：先跑旧版 V1/V2 双语（bilingual_v3=False），再用新版 V3 重译，零叠加残留
    legacy_dxf = _drawing(*_text("20", "Poutre principale", x=20, y=50, height=3.0))
    _r_v1, out_v1, _m_v1, _s_v1 = _translate_v3(
        tmp_path, legacy_dxf, {"Poutre principale": "主梁旧译"}, name="legacy_v1", bilingual_v3=False,
    )
    assert len(_entities(out_v1, "TEXT")) == 2
    _r_v3, out_v3, msgs_v3, _s_v3 = _translate_v3(
        tmp_path, out_v1.read_text(encoding="utf-8"), {"Poutre principale": "主梁新译"}, name="legacy_to_v3", bilingual_v3=True,
    )
    assert any("此前写入的双语译文" in msg for msg in msgs_v3)
    assert [_field(b, 1) for b in _entities(out_v3, "TEXT")] == ["Poutre principale"]
    mtexts_v3 = [_mtext_full_text(m) for m in _entities(out_v3, "MTEXT")]
    assert len(mtexts_v3) == 1 and "主梁新译" in mtexts_v3[0] and "主梁旧译" not in mtexts_v3[0]


def test_cad_task_runner_default_runs_v3_bilingual_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(app_settings, "APP_DATA_DIR", tmp_path / "app-data")
    monkeypatch.setattr(app_settings, "SETTINGS_PATH", tmp_path / "app-data" / "settings.json")

    src_dir = tmp_path / "src"
    out_dir = tmp_path / "out"
    src_dir.mkdir()
    sample = src_dir / "slab.dxf"
    sample.write_text(
        _drawing(
            *_rect("F", 0, 0, 300, 200),
            *_text("20", "Chap T8e=15 Sup", x=40, y=100, height=2.5, layer="REBAR"),
            *_text("21", "L=2.20m", x=42, y=96.5, height=2.2, layer="REBAR"),
            extra_layers=("REBAR",),
        ),
        encoding="utf-8",
    )

    runner = CadTaskRunner(
        [SimpleNamespace(path=sample, name=sample.name, format="dxf")],
        source_root=src_dir,
        output_dir=out_dir,
        translator=lambda texts, _g: {t: "上部支座负筋 T8e=15" for t in texts if "Chap" in t},
    )
    runner.start()
    assert runner._thread is not None
    runner._thread.join(timeout=10)
    assert not runner._thread.is_alive()

    outputs = [p for p in out_dir.glob("*.dxf") if not p.name.endswith(".work.dxf")]
    assert len(outputs) == 1
    out_dxf = outputs[0]
    assert _entities(out_dxf, "LEADER") == []
    assert any("上部支座负筋" in _mtext_full_text(m) and _field(m, 8) == "REBAR_TRANS" for m in _entities(out_dxf, "MTEXT"))

