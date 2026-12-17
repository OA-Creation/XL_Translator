"""排图上标注、识别设计说明在大图上的速度和停止（2026-12-14）。

一张市政排水总图（7660 条散落标注、几万个标高数字、成千上万条贯穿全图的管线）在 Mac 上
「排图上标注」开头停了约 29 分钟，日志一条没有，点停止也停不下来。原因是每条标注、每个候选
位置都把全图的免译文字和贯穿长线挨个比一遍；翻译前识别设计说明也是每个文字方向把全图线段
转一遍、两两比对。

这里核对新算法与改动前的算法（tests/_cad_layout_reference.py 原样留底）结果完全一样，
并核对排版途中能报进度、能立即停止。
"""

from __future__ import annotations

import math
import random
import time

import pytest

import core.formats.cad.cad_bilingual_v3 as v3
import core.formats.cad.cad_notes_layout as notes
from core.formats.cad.cad_bilingual_v3 import (
    CalloutItem,
    CalloutObstacles,
    ClosedCellGridIndex,
    OrientedBox,
    plan_local_callout_bilingual,
)
from core.formats.cad.cad_geometry import from_local, to_local
from core.formats.cad.cad_notes_layout import NoteTextItem, cluster_note_blocks
from core.formats.cad.cad_segment_directions import SegmentDirections
from tests import _cad_layout_reference as ref

# ── 造一片「市政总图」：散落标注、成排标注、标高数字、贯穿长线、短线、尺寸线 ────────────


def _site(seed: int, n_items: int = 260, n_long: int = 160, n_exempt: int = 700, width: float = 900.0):
    rng = random.Random(seed)
    items: list[CalloutItem] = []
    for i in range(n_items):
        h = rng.choice([2.5, 2.5, 3.5, 5.0])
        rot = rng.choice([0.0, 0.0, 90.0, 180.0, rng.uniform(0, 360)])
        if i % 40 < 8:  # 同排阵列
            x, y, rot = (i % 40) * 20.0 + (i // 40) * 31 % width, (i // 40) * 57 % width, 0.0
        else:
            x, y = rng.uniform(0, width), rng.uniform(0, width)
        text = "Regard EU" if i % 3 else "Conduite PVC DN300 pente 1.5%"
        items.append(CalloutItem(
            callout_id=f"c{i}",
            source_text=text,
            translated_text="检查井" if i % 3 else "PVC 排水管",
            source_obb=OrientedBox(x, y, len(text) * h * 0.7, h, rot),
            source_layer="TXT",
        ))
    exempt = []
    for i in range(n_exempt):
        if i % 5 == 0 and items:  # 紧贴在某条标注正下方的副标
            src = items[rng.randrange(len(items))].source_obb
            lx, ly = to_local(src.cx, src.cy, src.rotation_deg)
            wx, wy = from_local(lx, ly - src.height * rng.uniform(1.0, 2.0), src.rotation_deg)
            exempt.append(OrientedBox(wx, wy, src.width * 0.6, src.height * 0.8, src.rotation_deg))
        else:
            exempt.append(OrientedBox(rng.uniform(0, width), rng.uniform(0, width), 10.5, 2.5, rng.choice([0.0, 90.0])))
    background = []
    for _ in range(n_long):
        x0, y0 = rng.uniform(0, width), rng.uniform(0, width)
        angle, length = rng.uniform(0, math.tau), rng.uniform(100, 3000)
        background.append((x0, y0, x0 + length * math.cos(angle), y0 + length * math.sin(angle)))
    for _ in range(n_long * 3):
        x0, y0 = rng.uniform(0, width), rng.uniform(0, width)
        angle, length = rng.uniform(0, math.tau), rng.uniform(1, 30)
        background.append((x0, y0, x0 + length * math.cos(angle), y0 + length * math.sin(angle)))
    dims = []
    for i in range(n_long // 2):
        x0, y0 = rng.uniform(0, width), rng.uniform(0, width)
        length = rng.uniform(5, 1500)
        dims.append((x0, y0, x0 + length, y0) if i % 2 else (x0, y0, x0, y0 + length))
    obstacles = CalloutObstacles(
        text_obstacles=[OrientedBox(rng.uniform(0, width), rng.uniform(0, width), 400.0, 300.0, 0.0)],
        exempt_text_obstacles=exempt,
        dimension_segments=dims,
        table_segments=[],
        background_segments=background,
    )
    return items, obstacles


def _old_plan(monkeypatch, items, obstacles):
    with monkeypatch.context() as patch:
        patch.setattr(v3, "SpatialGridIndex", ref.OldSpatialGridIndex)
        patch.setattr(v3, "_CompanionIndex", ref.OldCompanionLookup)
        patch.setattr(v3, "_detect_array_clusters", ref.old_detect_array_clusters)
        return plan_local_callout_bilingual(items, obstacles)


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_callout_layout_is_identical_to_the_old_exhaustive_search(monkeypatch, seed):
    items, obstacles = _site(seed)
    new = plan_local_callout_bilingual(items, obstacles)
    old = _old_plan(monkeypatch, items, obstacles)
    assert new == old
    # 样本确实走到了各条路：有锁定阵列、有副标槽位、有长线穿过要加遮罩的
    assert any(p.array_locked for p in new)
    assert any(p.slot == "below_companion" for p in new) or any(p.tier > 1 for p in new)
    assert any(p.use_background_mask for p in new)


def test_callout_layout_stays_identical_with_huge_coordinates(monkeypatch):
    items, obstacles = _site(9, n_items=80, n_long=60, n_exempt=200)
    shift = 5.0e6
    moved = [
        CalloutItem(
            callout_id=it.callout_id,
            source_text=it.source_text,
            translated_text=it.translated_text,
            source_obb=OrientedBox(it.source_obb.cx + shift, it.source_obb.cy - shift, it.source_obb.width,
                                   it.source_obb.height, it.source_obb.rotation_deg),
        )
        for it in items
    ]
    moved_obs = CalloutObstacles(
        text_obstacles=[],
        exempt_text_obstacles=[OrientedBox(b.cx + shift, b.cy - shift, b.width, b.height, b.rotation_deg)
                               for b in obstacles.exempt_text_obstacles],
        dimension_segments=[(a + shift, b - shift, c + shift, d - shift) for a, b, c, d in obstacles.dimension_segments],
        background_segments=[(a + shift, b - shift, c + shift, d - shift)
                             for a, b, c, d in obstacles.background_segments],
    )
    assert plan_local_callout_bilingual(moved, moved_obs) == _old_plan(monkeypatch, moved, moved_obs)


def test_callout_layout_scales_and_reports_every_placement():
    items, obstacles = _site(5, n_items=1500, n_long=800, n_exempt=5000, width=6000.0)
    seen: list[tuple[int, int]] = []
    started = time.perf_counter()
    placements = plan_local_callout_bilingual(items, obstacles, progress=lambda d, t: seen.append((d, t)))
    elapsed = time.perf_counter() - started
    assert len(placements) == len(items)
    assert seen[-1] == (len(items), len(items))
    assert [d for d, _ in seen] == list(range(1, len(items) + 1))
    # 改动前同样规模要两分多钟（逐条比对全图）；留足余量，防止退回逐条比对。
    assert elapsed < 30.0


def test_stop_during_callout_layout_ends_at_once():
    items, obstacles = _site(6, n_items=400)
    calls = {"n": 0}

    class Stop(Exception):
        pass

    def check_stop() -> None:
        calls["n"] += 1
        if calls["n"] > 50:
            raise Stop

    placed: list[int] = []
    with pytest.raises(Stop):
        plan_local_callout_bilingual(items, obstacles, check_stop=check_stop, progress=lambda d, _t: placed.append(d))
    assert len(placed) < len(items)


# ── 按方向取线段：横平竖直的一条不漏 ───────────────────────────────────────────


def test_segment_directions_keep_every_axis_aligned_segment():
    rng = random.Random(11)
    segments = []
    for _ in range(3000):
        x0, y0 = rng.uniform(-1e5, 1e5), rng.uniform(-1e5, 1e5)
        kind = rng.random()
        if kind < 0.4:  # 和某个整度数方向精确或几乎对齐
            angle = math.radians(rng.randrange(360)) + rng.choice([0.0, 1e-9, -3e-7, 2e-6])
        elif kind < 0.5:  # 极短
            angle = rng.uniform(0, math.tau)
        else:
            angle = rng.uniform(0, math.tau)
        length = rng.choice([1e-4, 0.05, 0.9, 3.0, 50.0, 4000.0]) if kind < 0.5 else rng.uniform(0.01, 5000)
        segments.append((x0, y0, x0 + length * math.cos(angle), y0 + length * math.sin(angle)))
    segments.append((1.0, 2.0, 1.0, 2.0))
    segments.append((math.nan, 0.0, 1.0, 1.0))
    for tolerance in (1e-5, 1e-6):
        directions = SegmentDirections(segments, slope_tolerance=tolerance)
        for rotation in range(0, 360, 7):
            kept = set(directions.axis_aligned(float(rotation)))
            for seg in segments:
                (ax, ay), (bx, by) = to_local(seg[0], seg[1], rotation), to_local(seg[2], seg[3], rotation)
                dx, dy = abs(bx - ax), abs(by - ay)
                if tolerance == 1e-5:
                    straight = dy <= 1e-5 * max(dx, 1.0) or dx <= 1e-5 * max(dy, 1.0)
                else:
                    length = math.hypot(bx - ax, by - ay)
                    straight = dx <= 1e-6 * length or dy <= 1e-6 * length
                if straight:
                    assert seg in kept, (rotation, seg)


def test_cell_index_from_filtered_segments_finds_the_same_cells():
    rng = random.Random(12)
    segments = []
    for _ in range(400):  # 若干方向的网格 + 杂线
        rot = math.radians(rng.choice([0, 30, 90, 137]))
        x0, y0 = rng.uniform(0, 500), rng.uniform(0, 500)
        length = rng.uniform(5, 200)
        for angle in (rot, rot + math.pi / 2):
            segments.append((x0, y0, x0 + length * math.cos(angle), y0 + length * math.sin(angle)))
        a = rng.uniform(0, math.tau)
        segments.append((x0, y0, x0 + 40 * math.cos(a), y0 + 40 * math.sin(a)))
    directions = SegmentDirections(segments, slope_tolerance=1e-6)
    for rotation in (0.0, 30.0, 90.0, 137.0, 200.0):
        full = ClosedCellGridIndex(segments, rotation)
        filtered = ClosedCellGridIndex(directions.axis_aligned(rotation), rotation)
        for _ in range(300):
            box = OrientedBox(rng.uniform(0, 500), rng.uniform(0, 500), rng.uniform(2, 30), rng.uniform(1, 5), rotation)
            assert full.find_cell(box) == filtered.find_cell(box)


# ── 设计说明聚类：与逐条比对的旧算法一致 ─────────────────────────────────────────


class _AllSegments:
    def __init__(self, segments, **_kwargs) -> None:
        self._segments = list(segments)

    def axis_aligned(self, _rotation: float):
        return list(self._segments)


class _PlainCandidates(notes._LeftAlignedCandidates):
    def __init__(self, items, local_boxes) -> None:
        super().__init__(items, local_boxes)
        self._usable = False


def _note_items(seed: int) -> tuple[list[NoteTextItem], list[tuple[float, float, float, float]]]:
    rng = random.Random(seed)
    items: list[NoteTextItem] = []
    eid = 0

    def add(text: str, x: float, y: float, h: float, rot: float = 0.0) -> None:
        nonlocal eid
        eid += 1
        width = len(text) * h * 0.7
        # (x, y) 是文字自身坐标系里的左下角
        corners = [from_local(x + dx, y + dy, rot) for dx in (0.0, width) for dy in (0.0, h)]
        xs, ys = [c[0] for c in corners], [c[1] for c in corners]
        items.append(NoteTextItem(
            entity_id=eid, text=text, left=min(xs), right=max(xs), bottom=min(ys), top=max(ys),
            height=h, rotation=rot,
        ))

    for block in range(6):  # 几栏编号说明，带行内短数值和续行
        rot = rng.choice([0.0, 0.0, 90.0, 33.0])
        lx0, ly0 = rng.uniform(0, 3000), rng.uniform(0, 3000)
        for line in range(rng.randint(4, 9)):
            text = f"{line + 1}. Les regards seront en béton armé coulé en place" if line % 3 != 2 else "suite de la clause précédente sur deux lignes"
            lxl, lyl = lx0 + (6.0 if line % 3 == 2 else 0.0), ly0 - line * 4.0
            add(text, lxl, lyl, 2.5, rot)
            if line % 4 == 1:
                add("5cm", lxl + 140.0, lyl, 2.5, rot)
    for block in range(3):  # 每行比上一行再往左缩进 1.2h 的说明：列的左边界逐行外扩
        lx0, ly0 = rng.uniform(500, 3000), rng.uniform(0, 3000)
        for line in range(7):
            add(f"{line + 1}. Les tuyaux seront posés sur lit de sable compacté", lx0 - line * 3.0, ly0 - line * 4.0, 2.5)
    for _ in range(1500):  # 散落的标高数字和短标注
        rot = rng.choice([0.0, 0.0, 0.0, 90.0, float(rng.randrange(360))])
        x, y = to_local(rng.uniform(0, 3000), rng.uniform(0, 3000), rot)
        add(rng.choice([f"{rng.uniform(10, 200):.2f}", "Regard", "C25/30", "Conduite PVC"]), x, y, 2.5, rot)
    segments = []
    for _ in range(600):
        x0, y0 = rng.uniform(0, 3000), rng.uniform(0, 3000)
        angle = math.radians(rng.choice([0, 90, 33, 123])) if rng.random() < 0.6 else rng.uniform(0, math.tau)
        length = rng.uniform(5, 2500)
        segments.append((x0, y0, x0 + length * math.cos(angle), y0 + length * math.sin(angle)))
    return items, segments


@pytest.mark.parametrize("seed", [21, 22, 23])
def test_note_clustering_is_identical_to_scanning_everything(monkeypatch, seed):
    items, segments = _note_items(seed)
    new = cluster_note_blocks(items, segments)
    with monkeypatch.context() as patch:
        patch.setattr(notes, "SegmentDirections", _AllSegments)
        patch.setattr(notes, "_LeftAlignedCandidates", _PlainCandidates)
        patch.setattr(notes, "_pair_right_kv_values", ref.old_pair_right_kv_values)
        old = cluster_note_blocks(items, segments)
    assert new == old
    assert new  # 样本里确实认出了说明块


def test_note_clustering_stops_when_asked():
    items, segments = _note_items(24)

    class Stop(Exception):
        pass

    def check_stop() -> None:
        raise Stop

    with pytest.raises(Stop):
        cluster_note_blocks(items, segments, check_stop=check_stop)


# ── 整条流水线：排标注时逐条报进度（心跳日志据此每 20 秒写一行），排完再写入 ─────────


def test_pipeline_reports_callout_layout_before_writing_them(tmp_path, monkeypatch):
    import core.formats.cad.cad_translation as cad_translation
    from tests.test_cad_writeback_speed import _sample_drawing, _translate

    steps: list[tuple[str, int, int]] = []
    original = cad_translation.apply_v3_bilingual_writeback

    def recording(records, *, progress=None, **kwargs):
        def spy(step, done, total):
            steps.append((step, done, total))
            if progress is not None:
                progress(step, done, total)

        return original(records, progress=spy, **kwargs)

    monkeypatch.setattr(cad_translation, "apply_v3_bilingual_writeback", recording)
    drawing, mapping = _sample_drawing()
    _translate(tmp_path, "callout_steps", drawing, mapping)
    layout = [done for step, done, _ in steps if step == v3.V3_STEP_CALLOUTS]
    writes = [done for step, done, _ in steps if step == v3.V3_STEP_CALLOUT_WRITES]
    assert layout[0] == 0 and layout[-1] == steps[[s for s, _, _ in steps].index(v3.V3_STEP_CALLOUTS)][2]
    assert layout == sorted(layout) and len(layout) > 2
    assert writes and writes == sorted(writes)
    last_layout = max(i for i, s in enumerate(steps) if s[0] == v3.V3_STEP_CALLOUTS)
    first_write = min(i for i, s in enumerate(steps) if s[0] == v3.V3_STEP_CALLOUT_WRITES)
    assert last_layout < first_write
