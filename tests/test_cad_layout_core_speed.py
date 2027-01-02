"""CAD 新排版核心与翻译单元在大图上的速度、等价性与停止（2026-12-14）。

市政排水总图（几万处文字、几十万条线段、几百个旋转方向）打开 ``cad_layout_core`` / ``cad_layout_units`` 时，
以前会在两处卡死且无法停止：
1. ``_apply_layout_core`` 预循环对每条标注都把全图线段旋转一遍再做 ``find_shoulder``，随后每个旋转方向又各自重建
   整张图的全量 ``_SpatialGridIndex``，且 ``LayoutCore.place`` 内部不报进度、不检查停止；
2. ``find_layout_merges`` 对每个 0.1° 旋转角分组（含单条分组）都重建全图 ``_ObstacleIndex``，且不检查停止；
   ``find_existing_translations`` 在大规模双语图上对来源/候选做平方级全表扫描。

这里核对：
- 空间索引优化后的肩线查找、共享索引的 ``LayoutCore``、世界坐标索引的 ``find_layout_merges``、网格索引的
  ``find_existing_translations`` 与逐条全扫算法结果完全一致；
- 大规模多旋转角合成样本（三开关全开）在性能上限内完成，并逐条发出「排图上标注」进度与周期性日志；
- ``cad_layout_core`` / ``cad_layout_units`` 阶段中途触发取消均在几秒内干净中止。
"""

from __future__ import annotations

import math
import random
import time
from pathlib import Path

import pytest

import core.formats.cad.cad_bilingual_v3 as v3
import core.formats.cad.cad_layout_units as layout_units
import core.formats.cad.cad_translation as cad_translation
from core.formats.cad.cad_geometry import ObstacleIndex as _ObstacleIndex, to_local as _to_local
from core.formats.cad.cad_spatial_index import (
    OrientedBox,
    SegmentBoxIndex as _SegmentBoxIndex,
    SpatialGridIndex as _SpatialGridIndex,
    local_rect_world_aabb as _local_rect_world_aabb,
)
from core.formats.cad.cad_layout_core import LayoutCore, LayoutItem, LayoutParams, find_shoulder
from core.formats.cad.cad_layout_units import (
    ExistingTranslation,
    _column_beside,
    _comparable,
    _content_matches,
    _is_block,
    _list_region,
    _matching_list,
    _numbered_lists,
    _stack_match,
    _wordy,
    find_existing_translations,
    restore_legacy_text,
)
from core.formats.cad.cad_layout_units import (
    _boxes as _unit_boxes,
)
from core.formats.cad.cad_text_merge import find_layout_merges
from core.formats.cad.cad_translation import (
    CadPipelineOptions,
    CadStopRequested,
    CadTranslationPipeline,
    _plain_text,
    _read_dxf_records,
    extract_cad_text_units,
)
from core.internal_switches import (
    CAD_LAYOUT_CORE,
    CAD_LAYOUT_UNITS,
    CAD_TARGET_LANGUAGE_CHECK,
)
from core.text_language import FOREIGN, classify_text_language

# ── 1. 肩线查找：空间索引与全图旋转扫描完全一致 ─────────────────────────────────


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_segment_box_index_find_shoulder_matches_full_scan(seed):
    rng = random.Random(seed)
    shift = 350_000.0  # 贴近市政总图的大坐标系
    segments: list[tuple[float, float, float, float]] = []
    queries: list[tuple[float, float, float, float, float]] = []
    rotations = [0.0, 31.5, 90.0, 104.578, 180.0, 227.3]

    # 造一批带肩线和杂线的查询
    for i in range(120):
        rot = rng.choice(rotations)
        h = rng.choice([1.5, 2.5, 4.0])
        lx = shift + rng.uniform(0, 600)
        ly = shift + rng.uniform(0, 600)
        width = rng.uniform(4.0 * h, 18.0 * h)
        queries.append((lx, lx + width, ly, h, rot))
        if i % 3 == 0:
            # 放一条精确肩线（在局部坐标系里转回世界坐标）
            sy = ly - rng.uniform(0.05 * h, 0.45 * h)
            sx0 = lx - rng.uniform(0.0, h)
            sx1 = lx + width + rng.uniform(0.0, 2.0 * h)
            rad = math.radians(rot)
            c, s = math.cos(rad), math.sin(rad)
            segments.append((sx0 * c - sy * s, sx0 * s + sy * c, sx1 * c - sy * s, sx1 * s + sy * c))
            if i % 6 == 0:
                # 再放一条等距肩线测试平局顺序一致
                segments.append((sx0 * c - sy * s, sx0 * s + sy * c, (sx1 + h) * c - sy * s, (sx1 + h) * s + sy * c))

    # 杂线（短线 + 贯穿长线）
    for _ in range(800):
        x0 = shift + rng.uniform(-200, 800)
        y0 = shift + rng.uniform(-200, 800)
        ang = rng.uniform(0, math.tau)
        length = rng.choice([rng.uniform(2, 40), rng.uniform(300, 2000)])
        segments.append((x0, y0, x0 + length * math.cos(ang), y0 + length * math.sin(ang)))

    index = _SegmentBoxIndex(segments, 10.0)
    hits = 0
    for left, right, bottom, h, rot in queries:
        full_local = [(*_to_local(x1, y1, rot), *_to_local(x2, y2, rot)) for x1, y1, x2, y2 in segments]
        expected = find_shoulder(left, right, bottom, h, full_local)

        band_aabb = _local_rect_world_aabb(left, right, bottom - 0.65 * h, bottom + 0.20 * h, rot)
        nearby = index.query(*band_aabb)
        rad = math.radians(rot)
        c, s = math.cos(rad), math.sin(rad)
        fast_local = (
            nearby
            if abs(rot % 360.0) < 1e-9
            else [(x1 * c + y1 * s, -x1 * s + y1 * c, x2 * c + y2 * s, -x2 * s + y2 * c) for x1, y1, x2, y2 in nearby]
        )
        actual = find_shoulder(left, right, bottom, h, fast_local)
        assert actual == expected
        if actual is not None:
            hits += 1
    assert hits >= 30


# ── 2. LayoutCore 共享容器空间索引 + wrap_lines 缓存与逐组重建一致 ────────────────


def test_layout_core_shared_index_and_wrap_cache_match_unshared():
    rng = random.Random(17)
    rotations = [0.0, 30.0, 90.0, 145.25]
    items_by_rot: dict[float, list[LayoutItem]] = {r: [] for r in rotations}
    all_texts: list[OrientedBox] = []
    for i in range(160):
        rot = rng.choice(rotations)
        h = rng.choice([2.5, 3.5])
        x = rng.uniform(0, 220)
        y = rng.uniform(0, 220)
        box = OrientedBox(x, y, rng.uniform(12.0, 38.0), h, rot)
        all_texts.append(box)
        items_by_rot[rot].append(
            LayoutItem(
                key=f"k{i}",
                translation="排水检查井混凝土盖板及爬梯详图" if i % 4 == 0 else "污水管线",
                source=box,
                char_height=h,
                width_factor=0.9,
                font_class="shx",
                source_width=box.width,
            )
        )
    lines = [
        (rng.uniform(0, 220), rng.uniform(0, 220), rng.uniform(0, 220), rng.uniform(0, 220))
        for _ in range(300)
    ]
    params = LayoutParams()

    # 共享同一容器空间索引（新路径）
    heights = sorted(min(b.width, b.height) for b in all_texts if b.height > 0)
    shared = _SpatialGridIndex(max(heights[len(heights) // 2] * 4.0, 1e-3), (), lines, all_texts)
    fast_results = []
    for rot, group in items_by_rot.items():
        core = LayoutCore(rot, (), (), params, index=shared)
        fast_results.extend(core.place(group))

    # 每旋转角重建独立索引（旧路径）
    placed_so_far: list[OrientedBox] = []
    slow_results = []
    for rot, group in items_by_rot.items():
        core = LayoutCore(rot, [*all_texts, *placed_so_far], lines, params)
        res = core.place(group)
        slow_results.extend(res)
        placed_so_far.extend(p.box for p in res)

    assert fast_results == slow_results


# ── 3. 大规模市政合成图：三开关全开的性能上限、进度日志与中途停止 ───────────────────


def _municipal_drawing(
    *,
    n_items: int = 1200,
    n_exempt: int = 2000,
    n_segments: int = 4000,
    n_rotations: int = 120,
) -> tuple[str, dict[str, str]]:
    rng = random.Random(42)
    handle = 0x200

    def next_h() -> str:
        nonlocal handle
        handle += 1
        return f"{handle:X}"

    parts: list[tuple[int, str]] = [
        (0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1027"),
        (9, "$DWGCODEPAGE"), (3, "ANSI_1252"), (9, "$HANDSEED"), (5, "FFFFFF"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "LAYER"), (5, "2"), (70, "1"),
        (0, "LAYER"), (5, "10"), (100, "AcDbSymbolTableRecord"), (100, "AcDbLayerTableRecord"),
        (2, "0"), (70, "0"), (62, "7"), (6, "CONTINUOUS"),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "STYLE"), (5, "3"), (70, "1"),
        (0, "STYLE"), (5, "11"), (100, "AcDbSymbolTableRecord"), (100, "AcDbTextStyleTableRecord"),
        (2, "Standard"), (70, "0"), (40, "0.0"), (41, "1.0"), (50, "0.0"), (71, "0"), (3, "txt.shx"),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "APPID"), (5, "9"), (70, "1"),
        (0, "APPID"), (5, "12"), (100, "AcDbSymbolTableRecord"), (100, "AcDbRegAppTableRecord"),
        (2, "ACAD"), (70, "0"),
        (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
    ]

    # 旋转角列表：含 0°、90° 及大量管线斜角（含孤立单条旋转角）
    angles = [0.0, 90.0] + [round(rng.uniform(1.0, 359.0), 3) for _ in range(n_rotations - 2)]
    base_x, base_y = 350_000.0, 380_000.0
    mapping: dict[str, str] = {}
    phrases = [
        "Regard eaux usees",
        "Conduite PVC assainissement",
        "Station de relevage",
        "Collecteur principal beton",
        "Fosse a sable existante",
        "Raccordement reseau pluvial",
    ]

    for i in range(n_items):
        # 保留不少孤立角度组，覆盖单条旋转角路径
        rot = angles[i] if i < len(angles) else rng.choice(angles[:20])
        x = base_x + rng.uniform(0, 4000)
        y = base_y + rng.uniform(0, 4000)
        text = f"{phrases[i % len(phrases)]} {i}"
        mapping[text] = f"市政排水标注{i}"
        parts.extend([
            (0, "TEXT"), (5, next_h()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
            (10, f"{x:.3f}"), (20, f"{y:.3f}"), (30, "0.0"), (40, "2.5"), (1, text),
            (50, f"{rot:.3f}"), (7, "Standard"), (100, "AcDbText"),
        ])
        # 给一部分标注造已有中文对照，覆盖 find_existing_translations 路径
        if i < 60 and rot == 0.0:
            parts.extend([
                (0, "TEXT"), (5, next_h()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
                (10, f"{x:.3f}"), (20, f"{y - 4.0:.3f}"), (30, "0.0"), (40, "2.0"),
                (1, f"已有中文排水标注{i}"), (50, "0.0"), (7, "Standard"), (100, "AcDbText"),
            ])

    # 免译标高数字
    for _ in range(n_exempt):
        x = base_x + rng.uniform(0, 4000)
        y = base_y + rng.uniform(0, 4000)
        val = f"{rng.uniform(10.0, 200.0):.2f}"
        parts.extend([
            (0, "TEXT"), (5, next_h()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
            (10, f"{x:.3f}"), (20, f"{y:.3f}"), (30, "0.0"), (40, "2.0"), (1, val), (7, "Standard"),
            (100, "AcDbText"),
        ])

    # 短线与贯穿全图的管线长线
    for i in range(n_segments):
        x0 = base_x + rng.uniform(0, 4000)
        y0 = base_y + rng.uniform(0, 4000)
        ang = rng.uniform(0, math.tau)
        length = rng.uniform(500, 3500) if i % 5 == 0 else rng.uniform(2, 40)
        x1, y1 = x0 + length * math.cos(ang), y0 + length * math.sin(ang)
        parts.extend([
            (0, "LINE"), (5, next_h()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbLine"),
            (10, f"{x0:.3f}"), (20, f"{y0:.3f}"), (30, "0.0"),
            (11, f"{x1:.3f}"), (21, f"{y1:.3f}"), (31, "0.0"),
        ])

    parts.extend([(0, "ENDSEC"), (0, "EOF")])
    return "".join(f"{c}\n{v}\n" for c, v in parts), mapping


def _enable_all_three_switches(monkeypatch) -> None:
    for name in (CAD_LAYOUT_UNITS, CAD_LAYOUT_CORE, CAD_TARGET_LANGUAGE_CHECK):
        monkeypatch.setenv(f"TRANSLATOR_SWITCH_{name.upper()}", "1")


def test_large_municipal_drawing_with_all_three_switches_scales_and_logs_progress(tmp_path: Path, monkeypatch):
    _enable_all_three_switches(monkeypatch)
    # 调短周期日志间隔，确认「排图上标注」阶段会分批打出心跳日志
    monkeypatch.setattr(cad_translation, "_WRITE_LOG_SECONDS", 0.05)

    drawing, mapping = _municipal_drawing(n_items=1200, n_exempt=2000, n_segments=4000, n_rotations=120)
    source = tmp_path / "municipal.dxf"
    output = tmp_path / "municipal_out.dxf"
    source.write_text(drawing, encoding="utf-8")

    events: list = []
    steps: list[tuple[str, int, int]] = []
    orig_writeback = cad_translation.apply_v3_bilingual_writeback

    def spy_writeback(records, *, progress=None, **kwargs):
        def spy(step, done, total):
            steps.append((step, done, total))
            if progress is not None:
                progress(step, done, total)

        return orig_writeback(records, progress=spy, **kwargs)

    monkeypatch.setattr(cad_translation, "apply_v3_bilingual_writeback", spy_writeback)

    pipeline = CadTranslationPipeline(
        converter=None,
        translator=lambda texts, _g: {t: mapping[t] for t in texts if t in mapping},
        progress=events.append,
        trust_translations=True,
    )
    options = CadPipelineOptions(
        source_lang="fr", target_lang="zh", display_mode="source_first", notes_layout_mode="auto", bilingual_v3=True,
    )

    started = time.perf_counter()
    result = pipeline.translate_file(source, output, options=options)
    elapsed = time.perf_counter() - started

    assert output.is_file()
    assert result.stats.bilingual_added >= 1000
    # 改动前同等规模（1200 条 × 4000 线段 + 120 旋转角）要卡几分钟；留足余量防退回 O(N*S)。
    assert elapsed < 25.0

    # 进度单调不倒退，发出开始提示与分批心跳日志
    percents = [ev.percent for ev in events]
    assert percents == sorted(percents)
    write_msgs = [ev.message for ev in events if ev.stage == "write" and ev.message]
    assert any("正在排图上标注的译文" in msg for msg in write_msgs)
    assert any("正在排版译文：图上标注" in msg for msg in write_msgs)

    # 排图上标注逐条上报进度（0..total）
    callout_done = [done for step, done, _ in steps if step == v3.V3_STEP_CALLOUTS]
    assert callout_done[0] == 0
    assert callout_done == sorted(callout_done)
    assert callout_done[-1] >= 1000


def test_stop_during_layout_core_callout_stage_ends_within_seconds(tmp_path: Path, monkeypatch):
    _enable_all_three_switches(monkeypatch)
    drawing, mapping = _municipal_drawing(n_items=600, n_exempt=800, n_segments=2000, n_rotations=60)
    source = tmp_path / "municipal_stop.dxf"
    output = tmp_path / "municipal_stop_out.dxf"
    source.write_text(drawing, encoding="utf-8")

    state = {"stop": False, "asked_at": 0.0}

    def on_progress(ev) -> None:
        if ev.stage == "write" and "正在排图上标注" in (ev.message or "") and not state["stop"]:
            state["stop"] = True
            state["asked_at"] = time.monotonic()

    pipeline = CadTranslationPipeline(
        converter=None,
        translator=lambda texts, _g: {t: mapping[t] for t in texts if t in mapping},
        progress=on_progress,
        trust_translations=True,
    )
    options = CadPipelineOptions(
        source_lang="fr", target_lang="zh", display_mode="source_first", notes_layout_mode="auto", bilingual_v3=True,
    )

    with pytest.raises(CadStopRequested):
        pipeline.translate_file(source, output, options=options, stop_requested=lambda: state["stop"])

    assert state["asked_at"] > 0.0, "应进入「排图上标注」阶段再触发停止"
    assert time.monotonic() - state["asked_at"] < 3.0
    assert not output.exists()


def test_layout_core_place_and_units_respect_check_stop(tmp_path: Path):
    # 1) LayoutCore.place 内部每条检查 check_stop，且逐条触发 progress
    items = [
        LayoutItem(
            key=f"i{i}",
            translation="检查井盖板",
            source=OrientedBox(i * 30.0, 0.0, 15.0, 2.5, 0.0),
            char_height=2.5,
            source_width=15.0,
        )
        for i in range(200)
    ]

    class _Stop(Exception):
        pass

    seen_progress: list[tuple[int, int]] = []
    calls = {"n": 0}

    def stop_soon() -> None:
        calls["n"] += 1
        if calls["n"] > 10:
            raise _Stop

    core = LayoutCore(0.0, [it.source for it in items], [], check_stop=stop_soon)
    with pytest.raises(_Stop):
        core.place(items, progress=lambda d, t: seen_progress.append((d, t)))
    assert len(seen_progress) < len(items)

    # 2) find_layout_merges 和 find_existing_translations 支持立即中止
    drawing, _ = _municipal_drawing(n_items=40, n_exempt=20, n_segments=100, n_rotations=10)
    dxf = tmp_path / "mini.dxf"
    dxf.write_text(drawing, encoding="utf-8")
    records = _read_dxf_records(dxf, "utf-8")
    units = extract_cad_text_units(records)
    with pytest.raises(_Stop):
        find_layout_merges(
            records, units, {u.unit_id for u in units}, _plain_text, lambda _t: True,
            joinable=lambda _t: False, check_stop=lambda: (_ for _ in ()).throw(_Stop()),
        )
    with pytest.raises(_Stop):
        find_existing_translations(
            records, units, units, plain_text=_plain_text, source_lang="fr", target_lang="zh",
            check_stop=lambda: (_ for _ in ()).throw(_Stop()),
        )


# ── 4. find_existing_translations 网格/二分/编号缓存与全表扫描完全一致 ───────────────


def _dxf_wrap(entities: list[tuple[int, str]]) -> str:
    header: list[tuple[int, str]] = [
        (0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1027"),
        (9, "$DWGCODEPAGE"), (3, "ANSI_1252"), (9, "$HANDSEED"), (5, "FFFFFF"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "LAYER"), (5, "2"), (70, "1"),
        (0, "LAYER"), (5, "10"), (100, "AcDbSymbolTableRecord"), (100, "AcDbLayerTableRecord"),
        (2, "0"), (70, "0"), (62, "7"), (6, "CONTINUOUS"),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "STYLE"), (5, "3"), (70, "1"),
        (0, "STYLE"), (5, "11"), (100, "AcDbSymbolTableRecord"), (100, "AcDbTextStyleTableRecord"),
        (2, "Standard"), (70, "0"), (40, "0.0"), (41, "1.0"), (50, "0.0"), (71, "0"), (3, "gbenor.shx"),
        (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
    ]
    return "".join(f"{c}\n{v}\n" for c, v in (*header, *entities, (0, "ENDSEC"), (0, "EOF")))


def _dxf_text(handle: str, text: str, x: float, y: float, h: float = 2.5, rot: float = 0.0) -> list[tuple[int, str]]:
    return [
        (0, "TEXT"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
        (10, f"{x:.3f}"), (20, f"{y:.3f}"), (30, "0.0"), (40, f"{h:.3f}"), (1, text),
        (50, f"{rot:.3f}"), (7, "Standard"), (100, "AcDbText"),
    ]


def _dxf_mtext(handle: str, text: str, x: float, y: float, h: float = 2.5, width: float = 80.0) -> list[tuple[int, str]]:
    return [
        (0, "MTEXT"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbMText"),
        (10, f"{x:.3f}"), (20, f"{y:.3f}"), (30, "0.0"), (40, f"{h:.3f}"), (41, f"{width:.3f}"),
        (71, "1"), (1, text), (7, "Standard"),
    ]


def _dxf_line(handle: str, x0: float, y0: float, x1: float, y1: float) -> list[tuple[int, str]]:
    return [
        (0, "LINE"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbLine"),
        (10, f"{x0:.3f}"), (20, f"{y0:.3f}"), (30, "0.0"),
        (11, f"{x1:.3f}"), (21, f"{y1:.3f}"), (31, "0.0"),
    ]


def _brute_find_existing_translations(
    records, units, candidates, *, source_lang: str, target_lang: str, unsure: list[ExistingTranslation],
) -> dict[str, ExistingTranslation]:
    """未加空间索引、二分与编号缓存前的全表扫描对照实现。"""
    candidate_ids = {u.unit_id for u in candidates}
    boxes = _unit_boxes(records, units, _plain_text)
    sources = [b for b in boxes if b.unit_id in candidate_ids and _wordy(b.text, source_lang)]
    partners = [
        b for b in boxes
        if b.unit_id not in candidate_ids
        and _wordy(b.text, target_lang)
        and classify_text_language(b.text, target_lang) != FOREIGN
        and restore_legacy_text(b.text) is None
    ]
    if not sources or not partners:
        return {}
    by_container: dict[tuple[str, str], list] = {}
    for b in partners:
        by_container.setdefault(b.container, []).append(b)
    pairs: list[tuple[float, int, int]] = []
    near: list[tuple[float, int, int]] = []
    for s_no, src in enumerate(sources):
        for p in by_container.get(src.container, ()):
            if not _comparable(src, p):
                continue
            stacked = _stack_match(src, p)
            if stacked is not None and p.line_count <= max(src.line_count, 1) + 1:
                if _content_matches(src.text, p.text, source_lang, target_lang):
                    pairs.append((stacked, s_no, id(p)))
                else:
                    near.append((stacked, s_no, id(p)))
    found: dict[str, ExistingTranslation] = {}
    partner_text = {id(b): b.text for b in partners}
    claimed: set[int] = set()
    for _gap, s_no, p_id in sorted(pairs):
        src = sources[s_no]
        if src.unit_id in found or p_id in claimed:
            continue
        claimed.add(p_id)
        found[src.unit_id] = ExistingTranslation(src.unit_id, src.text, partner_text[p_id], True)
    for src_list in _numbered_lists([b for b in sources if b.unit_id not in found]):
        p_list = _matching_list(src_list, _numbered_lists([b for b in partners if id(b) not in claimed]))
        if p_list is None:
            continue
        claimed.update(id(b) for b in p_list.members)
        joined = "\n".join(b.text for b in p_list.members)
        whole = set(src_list.numbers) <= set(p_list.numbers)
        for src in _list_region(src_list, p_list, [b for b in sources if b.unit_id not in found]):
            found.setdefault(src.unit_id, ExistingTranslation(src.unit_id, src.text, joined, whole))
    open_sources = [b for b in sources if b.unit_id not in found]
    for p in partners:
        if id(p) in claimed or not _is_block(p):
            continue
        column = _column_beside(p, [b for b in open_sources if _comparable(b, p)])
        if len(column) < 2:
            continue
        claimed.add(id(p))
        for src in column:
            found.setdefault(src.unit_id, ExistingTranslation(src.unit_id, src.text, p.text, False))
    for src in open_sources:
        if src.unit_id in found or not _is_block(src):
            continue
        column = _column_beside(src, [
            b for b in partners if id(b) not in claimed and b.line_count == 1 and _comparable(src, b)
        ])
        if len(column) < 2:
            continue
        claimed.update(id(b) for b in column)
        found[src.unit_id] = ExistingTranslation(
            src.unit_id, src.text, "\n".join(b.text for b in column), False,
        )
    asked: set[str] = set()
    for _gap, s_no, p_id in sorted(near):
        src = sources[s_no]
        if src.unit_id in found or src.unit_id in asked or p_id in claimed:
            continue
        claimed.add(p_id)
        asked.add(src.unit_id)
        unsure.append(ExistingTranslation(src.unit_id, src.text, partner_text[p_id], False))
    return found


def test_find_existing_translations_grid_matches_brute_force(tmp_path: Path, monkeypatch):
    h_seq = 0x300

    def nh() -> str:
        nonlocal h_seq
        h_seq += 1
        return f"{h_seq:X}"

    ents: list[tuple[int, str]] = []
    # 1) 0° 与跨 0°/360° 旋转堆叠对照 + 数字不匹配进 unsure
    ents += _dxf_text(nh(), "Regard eaux usees 100", 10.0, 200.0, 2.5, 0.0)
    ents += _dxf_text(nh(), "污水检查井 100", 10.0, 196.0, 2.2, 0.0)
    ents += _dxf_text(nh(), "Conduite principale 200", 10.0, 160.0, 2.5, 355.0)
    ents += _dxf_text(nh(), "主排水管道 200", 10.0, 156.0, 2.2, 4.0)
    ents += _dxf_text(nh(), "Station pompage 300", 10.0, 120.0, 2.5, 0.0)
    ents += _dxf_text(nh(), "提升泵站 999", 10.0, 116.0, 2.2, 0.0)

    # 2) 两套独立编号清单（命中第 1 套后触发 partner_lists_cache 失效重算，再命中第 2 套）
    for list_no, x0 in enumerate((200.0, 500.0)):
        for i in range(1, 4):
            ents += _dxf_text(nh(), f"{i}. Beton arme fondation {list_no}", x0, 300.0 - i * 5.0, 2.5)
            ents += _dxf_text(nh(), f"{i}. 钢筋混凝土基础说明{list_no}", x0, 278.0 - i * 5.0, 2.5)

    # 3) _column_beside 方向 A（open_by_y 二分）：多行中文块旁一列法文单行（含同 top 异 height 平局）
    ents += _dxf_mtext(nh(), r"本工程采用钢筋混凝土管材\P接口须采用橡胶圈密封\P施工前核对高程", 800.0, 300.0, 2.5, 40.0)
    # 两条同 top=298.0、不同 height（2.0 与 2.5，精确二进浮点），按原序先放 2.0 再放 2.5（mid 更低）检验平局顺序稳定
    ents += _dxf_text(nh(), "Tuyaux en beton arme", 842.0, 296.0, 2.0)  # top = 298.0, mid = 297.0
    ents += _dxf_text(nh(), "Joints etanches elastomeres", 842.0, 295.5, 2.5)  # top = 298.0, mid = 296.75
    ents += _dxf_text(nh(), "Verifier les cotes avant pose", 842.0, 289.0, 2.5)

    # 4) _column_beside 方向 B（single_partners_by_y 二分）：多行法文块旁一列中文单行（同样含同 top 异 height）
    ents += _dxf_mtext(
        nh(),
        r"Les regards seront coules en place\PEtancheite verifiee avant remblai\PRespecter la pente minimale",
        1100.0, 300.0, 2.5, 50.0,
    )
    ents += _dxf_text(nh(), "检查井采用现浇混凝土", 1152.0, 296.0, 2.0)  # top = 298.0, mid = 297.0
    ents += _dxf_text(nh(), "回填前须做闭水试验", 1152.0, 295.5, 2.5)  # top = 298.0, mid = 296.75
    ents += _dxf_text(nh(), "管道坡度符合设计要求", 1152.0, 289.0, 2.5)

    # 额外远处干扰项，检验二分窗口过滤
    for k in range(20):
        ents += _dxf_text(nh(), f"Note eloignee numero {k}", 880.0, 1000.0 + k * 20.0, 2.5)
        ents += _dxf_text(nh(), f"远处干扰中文说明{k}", 1180.0, 1000.0 + k * 20.0, 2.5)

    dxf = tmp_path / "existing_all_branches.dxf"
    dxf.write_text(_dxf_wrap(ents), encoding="utf-8")
    records = _read_dxf_records(dxf, "utf-8")
    units = extract_cad_text_units(records)
    candidates = [u for u in units if any("a" <= ch.lower() <= "z" for ch in u.plain_text)]

    col_calls = {"n": 0}
    num_calls = {"n": 0}
    orig_col = layout_units._column_beside
    orig_num = layout_units._numbered_lists

    def spy_col(*args, **kwargs):
        col_calls["n"] += 1
        return orig_col(*args, **kwargs)

    def spy_num(*args, **kwargs):
        num_calls["n"] += 1
        return orig_num(*args, **kwargs)

    monkeypatch.setattr(layout_units, "_column_beside", spy_col)
    monkeypatch.setattr(layout_units, "_numbered_lists", spy_num)

    unsure_fast: list[ExistingTranslation] = []
    fast = find_existing_translations(
        records, units, candidates, plain_text=_plain_text, source_lang="fr", target_lang="zh", unsure=unsure_fast,
    )

    unsure_brute: list[ExistingTranslation] = []
    brute = _brute_find_existing_translations(
        records, units, candidates, source_lang="fr", target_lang="zh", unsure=unsure_brute,
    )

    assert fast == brute
    assert list(fast.items()) == list(brute.items())
    assert unsure_fast == unsure_brute
    assert len(unsure_fast) >= 1
    assert col_calls["n"] >= 2, "应同时覆盖 open_by_y 与 single_partners_by_y 两条 _column_beside 分支"
    assert num_calls["n"] >= 3, "两套编号清单命中后应触发 partner_lists_cache 失效重算"
    # 明确验证方向 B 同 top 异 height 拼接顺序与修前完全一致
    block_hit = next(v for v in fast.values() if "Les regards seront" in v.source)
    assert block_hit.partner.splitlines()[:2] == ["检查井采用现浇混凝土", "回填前须做闭水试验"]


# ── 5. find_layout_merges 新世界索引与旧 _ObstacleIndex 一致 ──────────────────────


def test_find_layout_merges_world_index_matches_obstacle_index(tmp_path: Path, monkeypatch):
    import core.formats.cad.cad_text_merge as tm

    h_seq = 0x500

    def nh() -> str:
        nonlocal h_seq
        h_seq += 1
        return f"{h_seq:X}"

    ents: list[tuple[int, str]] = []

    # 1) 同行左右相邻（0° 无阻隔 -> 应合；0° 隔短竖线 -> 不合；0° 隔贯穿长竖线 -> 不合）
    #    「染整车间」宽 7.5、「配电房」/「水泵房」宽 5.625，右侧紧挨 1.0~1.5 单位
    ents += _dxf_text(nh(), "染整车间", 10.0, 100.0, 2.5, 0.0)
    ents += _dxf_text(nh(), "办公区", 18.8, 100.0, 2.5, 0.0)

    ents += _dxf_text(nh(), "配电房", 10.0, 80.0, 2.5, 0.0)
    ents += _dxf_line(nh(), 16.4, 78.0, 16.4, 84.0)  # 短竖线阻隔（位于 15.625..17.2 之间）
    ents += _dxf_text(nh(), "控制室", 17.2, 80.0, 2.5, 0.0)

    ents += _dxf_text(nh(), "水泵房", 10.0, 60.0, 2.5, 0.0)
    ents += _dxf_line(nh(), 16.4, -500.0, 16.4, 800.0)  # 跨多格长线（进 _CoarseBoxIndex）阻隔
    ents += _dxf_text(nh(), "值班室", 17.2, 60.0, 2.5, 0.0)

    # 2) 旋转 35° 同行左右相邻（「坡道0」宽 5.25）：一组无阻隔应合，一组被局部竖线阻隔不合
    for idx, (ox, oy, blocked) in enumerate(((120.0, 100.0, False), (120.0, 60.0, True))):
        rad = math.radians(35.0)
        c, s = math.cos(rad), math.sin(rad)
        dx = 6.8
        ents += _dxf_text(nh(), f"坡道{idx}", ox, oy, 2.5, 35.0)
        ents += _dxf_text(nh(), f"入口{idx}", ox + dx * c, oy + dx * s, 2.5, 35.0)
        if blocked:
            # 在两词之间（局部 x = 6.0，y ∈ [-1, 4]）放一条垂直于 35° 基线的短线
            lx = 6.0
            x0, y0 = ox + lx * c - (-1.0) * s, oy + lx * s + (-1.0) * c
            x1, y1 = ox + lx * c - 4.0 * s, oy + lx * s + 4.0 * c
            ents += _dxf_line(nh(), x0, y0, x1, y1)

    # 3) 旋转 90° 同行左右相邻（「雨水井」宽 5.625，无阻隔 -> 应合）
    ents += _dxf_text(nh(), "雨水井", 220.0, 100.0, 2.5, 90.0)
    ents += _dxf_text(nh(), "盖板", 220.0, 107.0, 2.5, 90.0)

    # 4) 逐字拆开：无阻隔合并成整词；中间隔竖线断开成两段
    for k, ch in enumerate("设计说明"):
        ents += _dxf_text(nh(), ch, 300.0 + k * 3.4, 100.0, 2.5, 0.0)
    for k, ch in enumerate("施工要求"):
        ents += _dxf_text(nh(), ch, 300.0 + k * 3.4, 80.0, 2.5, 0.0)
    ents += _dxf_line(nh(), 306.3, 78.0, 306.3, 84.0)  # 在「工」与「要」之间竖线切断

    # 5) 竖向拆行（lines）：无横线应合，隔横线不合
    ents += _dxf_text(nh(), "地下室外墙防水卷材保护层", 400.0, 100.0, 2.5, 0.0)
    ents += _dxf_text(nh(), "施工做法详图", 400.0, 95.5, 2.5, 0.0)

    ents += _dxf_text(nh(), "屋面保温隔热防水构造层次", 400.0, 70.0, 2.5, 0.0)
    ents += _dxf_line(nh(), 395.0, 68.5, 480.0, 68.5)  # 水平格线阻隔
    ents += _dxf_text(nh(), "建筑节能专篇", 400.0, 65.5, 2.5, 0.0)

    dxf = tmp_path / "merge_real.dxf"
    dxf.write_text(_dxf_wrap(ents), encoding="utf-8")
    records = _read_dxf_records(dxf, "utf-8")
    units = extract_cad_text_units(records)
    cand_ids = {u.unit_id for u in units}

    fast_crossed = {"calls": 0, "hits": 0}
    orig_crossed = tm._Lines.crossed

    def spy_crossed(self, *args, **kwargs):
        fast_crossed["calls"] += 1
        hit = orig_crossed(self, *args, **kwargs)
        if hit:
            fast_crossed["hits"] += 1
        return hit

    monkeypatch.setattr(tm._Lines, "crossed", spy_crossed)
    fast = find_layout_merges(
        records, units, cand_ids, _plain_text, lambda _t: True, joinable=lambda _t: False,
    )

    legacy_crossed = {"calls": 0}

    class _LegacyLines:
        def __init__(self, segments, rotation, items, **_kw) -> None:
            bottom = min((item.bottom for item in items), default=0.0)
            top = max((item.top for item in items), default=0.0)
            self.index = _ObstacleIndex(segments, rotation, bottom, top) if segments and items else None

        def crossed(self, left, bottom, right, top, *, across_x) -> bool:
            legacy_crossed["calls"] += 1
            if self.index is None or right - left <= 1e-9 or top - bottom <= 1e-9:
                return False
            idx = self.index
            first = max(math.floor((bottom - idx.low) / idx.size), 0)
            last = min(math.floor((top - idx.low) / idx.size), idx._BUCKETS)
            for bucket in range(first, last + 1):
                for seg in idx.segments(bucket):
                    piece = tm.clip_segment(seg, left, bottom, right, top)
                    if piece is None:
                        continue
                    dx, dy = abs(piece[2] - piece[0]), abs(piece[3] - piece[1])
                    if across_x and dx >= dy and dx >= 0.5 * (right - left):
                        return True
                    if not across_x and dy >= dx and dy >= 0.5 * (top - bottom):
                        return True
            return False

    monkeypatch.setattr(tm, "_Lines", _LegacyLines)
    slow = find_layout_merges(
        records, units, cand_ids, _plain_text, lambda _t: True, joinable=lambda _t: False,
    )

    assert fast_crossed["calls"] > 0 and legacy_crossed["calls"] > 0
    assert fast_crossed["hits"] >= 4, "应实际命中短线、贯穿长线、旋转线与横线阻隔"
    assert len(fast) >= 5
    assert {"row", "chars", "lines"} <= {g.kind for g in fast}
    merged_texts = {g.text for g in fast}
    assert "设计说明" in merged_texts
    assert "配电房控制室" not in merged_texts and "水泵房值班室" not in merged_texts
    assert "施工要求" not in merged_texts
    assert [(g.kind, g.unit_ids, g.text) for g in fast] == [(g.kind, g.unit_ids, g.text) for g in slow]


# ── 6. 超大/退化包围盒与 NaN/inf 防护（v11.4.0 图 C 卡死回归） ─────────────────────────


def test_spatial_grid_huge_bbox_matches_brute_force_and_stays_fast():
    from core.formats.cad.cad_bilingual_v3 import (
        DxfTextGeometry,
        _CompanionIndex,
        _lowest_companion_bottom,
        _TextCenterIndex,
    )
    from core.formats.cad.cad_spatial_index import CoarseBoxIndex as _CoarseBoxIndex
    from core.formats.cad.cad_layout_units import _Box, _BoxGrid

    # 同时含细网格小物件与进 _CoarseBoxIndex 的大物件，验证退回线性扫描时不漏不重。
    text_boxes = [
        OrientedBox(10.0, 10.0, 8.0, 2.5, 0.0),
        OrientedBox(500.0, 500.0, 400.0, 300.0, 0.0),  # > 256 格，进 _text_big
        OrientedBox(-200.0, 30.0, 12.0, 3.0, 25.0),
    ]
    hard_segs = [
        (5.0, 5.0, 15.0, 5.0),
        (-1000.0, 20.0, 2000.0, 20.0),  # 贯穿长线，进 _hard_big
    ]
    bg_segs = [
        (0.0, 0.0, 4.0, 4.0),
        (8.0, 12.0, 12.0, 8.0),
        (-2000.0, -50.0, 3000.0, 50.0),  # 贯穿长线，进 _bg_big
        (1e5, 1e5, 1e5 + 10.0, 1e5 + 10.0),
    ]
    grid = _SpatialGridIndex(1.0, hard_segs, bg_segs, text_boxes)

    huge_boxes = [
        OrientedBox(0.0, 0.0, 1e9, 1e9, 0.0),
        OrientedBox(0.0, 10.0, 1e9, 20.0, 0.0),  # 极宽扁条
        OrientedBox(50.0, 50.0, 1e9, 100.0, 35.0),  # 旋转超大框
        OrientedBox(0.0, 1e12, 1e9, 10.0, 0.0),  # 远离全部障碍（应返回 False / 0）
    ]

    started = time.perf_counter()
    for cand in huge_boxes:
        pad = 0.5
        padded = cand.expanded(pad, pad)
        expected_hard = any(padded.intersects(b) for b in text_boxes) or any(
            cand.intersects_segment(*s, pad=pad * 0.5) for s in hard_segs
        )
        assert grid.hits_hard_obstacle(cand, pad) is expected_hard

        # text_overlap 与暴力全扫一致
        c_min_x, c_min_y, c_max_x, c_max_y = cand.aabb()
        c_area = max(0.0, c_max_x - c_min_x) * max(0.0, c_max_y - c_min_y)
        exp_worst, exp_total = 0.0, 0.0
        for b in text_boxes:
            o_min_x, o_min_y, o_max_x, o_max_y = b.aabb()
            w = min(c_max_x, o_max_x) - max(c_min_x, o_min_x)
            h = min(c_max_y, o_max_y) - max(c_min_y, o_min_y)
            if w > 0 and h > 0:
                other = (o_max_x - o_min_x) * (o_max_y - o_min_y)
                exp_total += w * h
                exp_worst = max(exp_worst, w * h / max(1e-12, min(c_area, other)))
        got_worst, got_total = grid.text_overlap(cand)
        assert math.isclose(got_worst, exp_worst, rel_tol=1e-12, abs_tol=1e-12)
        assert math.isclose(got_total, exp_total, rel_tol=1e-12, abs_tol=1e-12)

        # count_background_crossings 与暴力全扫一致（粗网格线段不可重复计数）
        expected_bg = sum(1 for s in bg_segs if cand.intersects_segment(*s))
        assert grid.count_background_crossings(cand) == expected_bg

    # 直接调用 _query_indices、_CoarseBoxIndex、_CompanionIndex、_SegmentBoxIndex、_TextCenterIndex、_BoxGrid
    assert grid._query_indices(grid._text_grid, (-1e9, -1e9, 1e9, 1e9)) == {0, 2}

    coarse = _CoarseBoxIndex(1.0)
    coarse.insert(0, 0.0, 0.0, 20.0, 20.0)
    coarse.insert(1, -1e6, -1e6, 1e6, 1e6)
    coarse.insert(2, -1e20, -1e20, 1e20, 1e20)  # 进 _everywhere
    assert coarse.query(-1e18, -1e18, 1e18, 1e18) == {0, 1, 2}

    companions = [
        OrientedBox(10.0, -3.5, 8.0, 2.0, 0.0),
        OrientedBox(500.0, -4.0, 300.0, 2.0, 0.0),
        OrientedBox(20.0, -50.0, 8.0, 2.0, 0.0),
    ]
    comp_idx = _CompanionIndex(companions, 1.0)
    huge_src = OrientedBox(0.0, 0.0, 1e9, 4.0, 0.0)
    assert comp_idx.find_below(huge_src) == _lowest_companion_bottom(huge_src, companions)

    seg_idx = _SegmentBoxIndex(bg_segs, 1.0)
    assert seg_idx.query(-1e9, -1e9, 1e9, 1e9) == bg_segs

    def _geom(box: OrientedBox) -> DxfTextGeometry:
        left, right, bottom, top = box.local_bounds()
        return DxfTextGeometry(
            entity_type="TEXT", text="A", clean_text="A", anchor_x=box.cx, anchor_y=box.cy,
            rotation_deg=box.rotation_deg, height=box.height, width_factor=1.0,
            halign=0, valign=0, attachment_point=0, ref_width=0.0, layer="0",
            style="Standard", font_class="shx", obb=box,
            local_left=left, local_right=right, local_bottom=bottom, local_top=top,
        )

    center_items = [(i, _geom(b)) for i, b in enumerate(text_boxes)]
    center_idx = _TextCenterIndex(center_items, 1.0)
    assert center_idx.query_world_aabb(-1e9, -1e9, 1e9, 1e9) == center_items

    unit_boxes = [
        _Box("u0", "A", ("SPACE", "0"), 0.0, 2.0, 0.0, 0.0, 10.0, 2.0, 1, 0),
        _Box("u1", "B", ("SPACE", "0"), 0.0, 2.0, 500.0, 500.0, 900.0, 800.0, 1, 0),
    ]
    box_grid = _BoxGrid(unit_boxes)
    assert box_grid.query(-1e9, -1e9, 1e9, 1e9) == unit_boxes

    elapsed = time.perf_counter() - started
    assert elapsed < 2.0


def test_spatial_grid_guards_nan_inf_and_inverted_bboxes():
    from core.formats.cad.cad_bilingual_v3 import (
        DxfTextGeometry,
        _CompanionIndex,
        _TextCenterIndex,
    )
    from core.formats.cad.cad_spatial_index import CoarseBoxIndex as _CoarseBoxIndex
    from core.formats.cad.cad_layout_units import _Box, _BoxGrid

    valid_box = OrientedBox(0.0, 0.0, 10.0, 4.0, 0.0)
    nan_box = OrientedBox(math.nan, 0.0, 10.0, 4.0, 0.0)
    inf_box = OrientedBox(0.0, 0.0, math.inf, 4.0, 0.0)
    far_inf_box = OrientedBox(math.inf, 0.0, 10.0, 4.0, 0.0)
    valid_seg = (-5.0, 0.0, 5.0, 0.0)
    bad_segs = [(math.nan, 0.0, 1.0, 1.0), (0.0, -math.inf, 1.0, math.inf)]

    started = time.perf_counter()

    # 非有限 cell_size 与含 NaN/inf 的障碍不会崩溃
    grid = _SpatialGridIndex(math.nan, [valid_seg, *bad_segs], [valid_seg, *bad_segs], [valid_box, nan_box, inf_box])
    grid.add_text_box(nan_box)
    grid.add_text_box(inf_box)
    assert grid.hits_hard_obstacle(valid_box, 0.1) is True
    for bad in (nan_box, inf_box, far_inf_box):
        assert grid.hits_hard_obstacle(bad, 0.1) is False
        assert grid.text_overlap(bad) == (0.0, 0.0)
        assert grid.count_background_crossings(bad) == 0
    assert grid.hits_hard_obstacle(valid_box, math.nan) is False
    assert grid.hits_hard_obstacle(valid_box, math.inf) is False

    # 倒置超大框（X 宽 1e9、Y 倒置导致面积乘积为负）必须瞬间返回空，不能绕过 4096 上限
    fine_grid = _SpatialGridIndex(10.0, [valid_seg], [valid_seg], [valid_box])
    assert fine_grid._query_indices(fine_grid._text_grid, (0.0, 10.0, 1e9, 0.0)) == set()
    assert fine_grid._query_indices(fine_grid._text_grid, (math.nan, 0.0, 10.0, 10.0)) == set()
    assert fine_grid._query_indices(fine_grid._text_grid, (-math.inf, -math.inf, math.inf, math.inf)) == {0}
    assert fine_grid._query_indices(fine_grid._text_grid, (-1e308, -1e308, 1e308, 1e308)) == {0}
    assert grid._text_big.query(-math.inf, -math.inf, math.inf, math.inf) == {0}

    coarse = _CoarseBoxIndex(math.inf)
    coarse.insert(0, 0.0, 0.0, 20.0, 20.0)
    coarse.insert(1, math.nan, 0.0, 10.0, 10.0)
    coarse.insert(2, -math.inf, 0.0, math.inf, 10.0)
    assert coarse.query(math.nan, 0.0, 10.0, 10.0) == set()
    assert coarse.query(0.0, 10.0, 1e9, 0.0) == set()
    assert coarse.query(-math.inf, -math.inf, math.inf, math.inf) == {0, 2}

    seg_idx = _SegmentBoxIndex([valid_seg, *bad_segs], 0.01)
    assert seg_idx.query(math.nan, 0.0, 10.0, 10.0) == []
    assert seg_idx.query(0.0, 10.0, 1e9, 0.0) == []
    assert seg_idx.query(-math.inf, -math.inf, math.inf, math.inf) == [valid_seg, *bad_segs]
    assert seg_idx.query(-1e308, -1e308, 1e308, 1e308) == [valid_seg, *bad_segs]

    def _geom(box: OrientedBox) -> DxfTextGeometry:
        return DxfTextGeometry(
            entity_type="TEXT", text="A", clean_text="A", anchor_x=box.cx, anchor_y=box.cy,
            rotation_deg=0.0, height=box.height, width_factor=1.0,
            halign=0, valign=0, attachment_point=0, ref_width=0.0, layer="0",
            style="Standard", font_class="shx", obb=box,
            local_left=0.0, local_right=0.0, local_bottom=0.0, local_top=0.0,
        )

    huge_center = (1, _geom(OrientedBox(1e308, 0.0, 10.0, 4.0, 0.0)))
    center_items = [(0, _geom(valid_box)), huge_center, (2, _geom(nan_box))]
    center_idx = _TextCenterIndex(center_items, 0.01)
    assert center_idx.query_world_aabb(math.nan, 0.0, 10.0, 10.0) == []
    assert center_idx.query_world_aabb(0.0, 10.0, 1e9, 0.0) == []
    assert center_idx.query_world_aabb(-math.inf, -math.inf, math.inf, math.inf) == center_items
    assert center_idx.query_world_aabb(-1e308, -1e308, 1e308, 1e308) == center_items
    # 1e308 * (1/0.01) 溢出的点进入 _overflow，常规查询不会漏且不崩溃
    assert huge_center in center_idx.query_world_aabb(-1.0, -1.0, 1.0, 1.0)

    comp_idx = _CompanionIndex([OrientedBox(0.0, -3.5, 8.0, 2.0, 0.0), nan_box, inf_box], 0.01)
    assert comp_idx.find_below(nan_box) is None
    assert comp_idx.find_below(inf_box) is None
    assert comp_idx.find_below(valid_box) is not None

    unit_boxes = [
        _Box("u0", "A", ("SPACE", "0"), 0.0, 2.0, 0.0, 0.0, 10.0, 2.0, 1, 0),
        _Box("u1", "B", ("SPACE", "0"), 0.0, 2.0, math.nan, 0.0, 10.0, 2.0, 1, 0),
    ]
    box_grid = _BoxGrid(unit_boxes)
    assert box_grid.query(math.nan, 0.0, 10.0, 10.0) == []
    assert box_grid.query(0.0, 10.0, 1e9, 0.0) == []
    assert box_grid.query(-math.inf, -math.inf, math.inf, math.inf) == unit_boxes
    assert box_grid.query(-1e308, -1e308, 1e308, 1e308) == unit_boxes

    elapsed = time.perf_counter() - started
    assert elapsed < 2.0


def test_layout_core_with_zero_width_texts_and_huge_note_stays_fast():
    # 大量空文本（width=0）不能把网格步长压成 1e-3，叠加超大说明框也必须在 2 秒内完成。
    empty_boxes = [OrientedBox(float(i * 10), 0.0, 0.0, 300.0, 0.0) for i in range(50)]
    normal_box = OrientedBox(0.0, 1000.0, 1200.0, 300.0, 0.0)
    huge_note = OrientedBox(0.0, 5000.0, 1e8, 5e7, 0.0)
    started = time.perf_counter()
    core = LayoutCore(0.0, [*empty_boxes, normal_box, huge_note], [(0.0, 0.0, 1e8, 0.0)])
    assert core.index.cell_size >= 100.0
    placed = core.place([
        LayoutItem(
            key="n1",
            translation="Fondation en béton armé",
            source=normal_box,
            char_height=300.0,
            source_width=normal_box.width,
        ),
    ])
    assert len(placed) == 1
    assert time.perf_counter() - started < 2.0
