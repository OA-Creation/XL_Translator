"""填充（``HATCH``）、椭圆的边线，和「点在不在填实的形状里」，供并排译文表落位避让。"""
from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Sequence
from typing import Any

from core.formats.cad.cad_geometry import arc_chords, bulge_chords, parse_float, parse_int
from core.formats.cad.cad_spatial_index import Segment2D


def ellipse_chords(
    cx: float, cy: float, mx: float, my: float, ratio: float, start: float, end: float, mirror_ocs: bool,
) -> list[Segment2D]:
    if math.hypot(mx, my) <= 1e-9 or ratio <= 0.0:
        return []
    sign = -1.0 if mirror_ocs else 1.0
    nx, ny = -my * ratio * sign, mx * ratio * sign
    sweep = (end - start) % (2.0 * math.pi)
    if sweep <= 1e-9:
        sweep = 2.0 * math.pi
    steps = max(4, math.ceil(abs(sweep) / (math.pi / 8.0)))
    pts = [
        (
            cx + mx * math.cos(start + sweep * i / steps) + nx * math.sin(start + sweep * i / steps),
            cy + my * math.cos(start + sweep * i / steps) + ny * math.sin(start + sweep * i / steps),
        )
        for i in range(steps + 1)
    ]
    return [(x1, y1, x2, y2) for (x1, y1), (x2, y2) in itertools.pairwise(pts) if (x1, y1) != (x2, y2)]


def contains_point(edges: Iterable[Segment2D], x: float, y: float) -> bool:
    """点在边线围成的形状里（奇偶规则，边线不必按顺序；中间挖空的洞不算里面）。"""
    inside = False
    for x1, y1, x2, y2 in edges:
        if (y1 > y) != (y2 > y) and x < x1 + (x2 - x1) * (y - y1) / (y2 - y1):
            inside = not inside
    return inside


def hatch_boundary(body: Sequence[Any]) -> list[Segment2D]:
    """一个 ``HATCH`` 实体各圈边界折成的线段；样条边按控制点连线。"""
    mirror = False
    started = False
    groups: list[tuple[int, list[tuple[int, str]]]] = []  # (边类型，0 是多段线圈，组码)
    polyline = False
    for record in body:
        code = record.code
        if code == 230 and not started:
            mirror = parse_float(record.value, 1.0) < 0.0
        elif code == 91 and not started:
            started = True
        elif not started:
            continue
        elif code in {75, 98} or code >= 1000:
            break
        elif code == 92:
            polyline = bool(parse_int(record.value) & 2)
            if polyline:
                groups.append((0, []))
        elif code == 72 and not polyline:
            groups.append((parse_int(record.value), []))
        elif groups:
            groups[-1][1].append((code, record.value))
    segments: list[Segment2D] = []
    for kind, pairs in groups:
        segments.extend(_edge_segments(kind, pairs))
    if mirror:
        segments = [(-x1, y1, -x2, y2) for x1, y1, x2, y2 in segments]
    return [seg for seg in segments if (seg[0], seg[1]) != (seg[2], seg[3])]


def _edge_segments(kind: int, pairs: Sequence[tuple[int, str]]) -> list[Segment2D]:
    fields: dict[int, float] = {}
    points: list[tuple[float, float, float]] = []
    for code, value in pairs:
        fields.setdefault(code, parse_float(value))
        if code == 10:
            points.append((parse_float(value), 0.0, 0.0))
        elif code == 20 and points:
            points[-1] = (points[-1][0], parse_float(value), 0.0)
        elif code == 42 and points:
            points[-1] = (points[-1][0], points[-1][1], parse_float(value))
    if not points:
        return []
    if kind == 0:
        out: list[Segment2D] = []
        for (x1, y1, bulge), (x2, y2, _next) in zip(points, points[1:] + points[:1], strict=True):
            out.extend(bulge_chords(x1, y1, x2, y2, bulge) if abs(bulge) > 1e-9 else [(x1, y1, x2, y2)])
        return out
    cx, cy, _bulge = points[0]
    if kind == 1:
        return [(cx, cy, fields.get(11, cx), fields.get(21, cy))]
    if kind in {2, 3}:
        start, end = math.radians(fields.get(50, 0.0)), math.radians(fields.get(51, 360.0))
        if not fields.get(73, 1.0):  # 顺时针的边，角度反着记
            start, end = -end, -start
        if kind == 3:
            return ellipse_chords(
                cx, cy, fields.get(11, 0.0), fields.get(21, 0.0), fields.get(40, 1.0), start, end, False,
            )
        return arc_chords(cx, cy, fields.get(40, 0.0), start, (end - start) % (2.0 * math.pi) or 2.0 * math.pi)
    return [(a[0], a[1], b[0], b[1]) for a, b in itertools.pairwise(points)]
