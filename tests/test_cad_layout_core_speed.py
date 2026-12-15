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

import core.cad_bilingual_v3 as v3
import core.cad_translation as cad_translation
from core.cad_bilingual_v3 import (
    OrientedBox,
    _local_rect_world_aabb,
    _SegmentBoxIndex,
    _SpatialGridIndex,
)
from core.cad_layout import _ObstacleIndex, _to_local
from core.cad_layout_core import LayoutCore, LayoutItem, LayoutParams, find_shoulder
from core.cad_layout_units import (
    _boxes as _unit_boxes,
)
from core.cad_layout_units import (
    _comparable,
    _content_matches,
    _stack_match,
    find_existing_translations,
)
from core.cad_text_merge import find_layout_merges
from core.cad_translation import (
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


# ── 4. find_existing_translations 网格加速与全表扫描一致 ──────────────────────────


def test_find_existing_translations_grid_matches_brute_force(tmp_path: Path):
    drawing, _ = _municipal_drawing(n_items=120, n_exempt=40, n_segments=50, n_rotations=10)
    dxf = tmp_path / "existing.dxf"
    dxf.write_text(drawing, encoding="utf-8")
    records = _read_dxf_records(dxf, "utf-8")
    units = extract_cad_text_units(records)
    candidates = [u for u in units if any("a" <= ch.lower() <= "z" for ch in u.plain_text)]

    unsure_fast: list = []
    fast = find_existing_translations(
        records, units, candidates, plain_text=_plain_text, source_lang="fr", target_lang="zh", unsure=unsure_fast,
    )

    # 对拍：用全表双层循环算堆叠配对
    candidate_ids = {u.unit_id for u in candidates}
    boxes = _unit_boxes(records, units, _plain_text)
    sources = [b for b in boxes if b.unit_id in candidate_ids]
    partners = [
        b for b in boxes
        if b.unit_id not in candidate_ids and classify_text_language(b.text, "zh") != FOREIGN
    ]
    brute_pairs = []
    for s_no, src in enumerate(sources):
        for p in partners:
            if not _comparable(src, p):
                continue
            gap = _stack_match(src, p)
            if gap is not None and p.line_count <= max(src.line_count, 1) + 1 and _content_matches(src.text, p.text, "fr", "zh"):
                brute_pairs.append((gap, s_no, id(p)))
    claimed: set[int] = set()
    expected_ids: set[str] = set()
    for _gap, s_no, p_id in sorted(brute_pairs):
        uid = sources[s_no].unit_id
        if uid in expected_ids or p_id in claimed:
            continue
        claimed.add(p_id)
        expected_ids.add(uid)

    assert set(fast) == expected_ids
    assert len(fast) >= 5  # 确认确实命中有已有译文的对


# ── 5. find_layout_merges 新世界索引与旧 _ObstacleIndex 一致 ──────────────────────


def test_find_layout_merges_world_index_matches_obstacle_index(tmp_path: Path, monkeypatch):
    import core.cad_text_merge as tm

    drawing, _ = _municipal_drawing(n_items=80, n_exempt=40, n_segments=200, n_rotations=15)
    dxf = tmp_path / "merge.dxf"
    dxf.write_text(drawing, encoding="utf-8")
    records = _read_dxf_records(dxf, "utf-8")
    units = extract_cad_text_units(records)
    cand_ids = {u.unit_id for u in units}

    fast = find_layout_merges(
        records, units, cand_ids, _plain_text, lambda _t: True, joinable=lambda _t: False,
    )

    class _LegacyLines:
        def __init__(self, segments, rotation, items, **_kw) -> None:
            bottom = min((item.bottom for item in items), default=0.0)
            top = max((item.top for item in items), default=0.0)
            self.index = _ObstacleIndex(segments, rotation, bottom, top) if segments and items else None

        def crossed(self, left, bottom, right, top, *, across_x) -> bool:
            if self.index is None or right - left <= 1e-9 or top - bottom <= 1e-9:
                return False
            idx = self.index
            first = max(math.floor((bottom - idx.low) / idx.size), 0)
            last = min(math.floor((top - idx.low) / idx.size), idx._BUCKETS)
            for bucket in range(first, last + 1):
                for seg in idx.segments(bucket):
                    piece = tm._clip(seg, left, bottom, right, top)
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
    assert [(g.kind, g.unit_ids, g.text) for g in fast] == [(g.kind, g.unit_ids, g.text) for g in slow]
