"""双语时英文放不下，把这一列的中文原文也缩小一点（maple 2026-12-04）。

说明、表格里行距常常只有字高的一倍半：原文下面再塞一行译文，只缩译文要缩到原文的四成，
还是压着下一行。这时让原文也让一点地方：

1. 先照旧只缩译文（见 core.cad_layout.fit_added_lines）。放得下、且译文不小于原文 6 成的，
   原文一律不动。
2. 有放不下、或译文要小于原文 6 成的，这一列原文按 90/80/70/60% 一档档试，停在第一档
   「这一列译文都放得下、且都不小于（缩过的）原文 6 成」的；原文最低 60%。
3. 到 60% 仍不行：选压字最少的一档（一样多就选大的）；比只缩译文也没好的，原文不动。
   放不下的照旧写最小比例、列进复核。

同一列（同一容器、同角度、同对齐、插入点横坐标和原字高都一样、上下挨着）用同一个比例，
整列字一样大。冒号结尾的标题（「说明：」）不缩。只缩单行文字（TEXT）。
先后顺序（maple 12-04 21:30 认可）：原位原字号 → 只缩英文到中文 6 成 → 中英一起缩
→ 单行说明/表格写最小 + 复核；分栏说明在这一步不够时才挪到图框外。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from core.formats.cad.cad_geometry import local_anchor

if TYPE_CHECKING:  # pragma: no cover
    from core.formats.cad.cad_layout import _AddedLinePlan
    from core.drawing import FitSettings

# 原文从大到小试的比例；最后一档是底线。
SOURCE_TIERS = (0.9, 0.8, 0.7, 0.6)
# 译文至少是（缩过的）原文的这么多，不然原文也要缩。
MIN_TRANSLATION_RATIO = 0.6
# 同一列：上下相邻两条原文的插入点相距不超过原字高的这么多倍。
_COLUMN_SPACING = 4.0


def _bad(lines: dict[int, tuple[bool, float, float]], members: list[int]) -> int:
    """这几行译文里放不下、或比原文 6 成还小的有几行。"""
    count = 0
    for added_no in members:
        item = lines.get(added_no)
        if item is None:
            continue
        fits, height, source_height = item
        if not fits or height < MIN_TRANSLATION_RATIO * source_height - 1e-9:
            count += 1
    return count


def source_columns(plan: "_AddedLinePlan") -> list[list[tuple[int, int]]]:
    """按原文分列：每列是 ``[(译文行序号, 原文序号), ...]``，从上往下。"""
    buckets: dict[tuple[Any, ...], list[tuple[float, int, int]]] = {}
    for added_no, (source_no, _below) in plan.order:
        source = plan.by_no[source_no]
        if source.entity_type != "TEXT" or source.text.rstrip().endswith((":", "：")):
            continue
        x, y = local_anchor(source)
        key = (source.container, round(source.rotation, 1), source.halign, source.font_class,
               round(x / (0.1 * source.height)), round(source.height, 3))
        buckets.setdefault(key, []).append((y, added_no, source_no))
    columns: list[list[tuple[int, int]]] = []
    for key, members in buckets.items():
        height = key[-1]
        members.sort(key=lambda item: -item[0])
        run: list[tuple[int, int]] = []
        for index, (y, added_no, source_no) in enumerate(members):
            run.append((added_no, source_no))
            if index == len(members) - 1 or y - members[index + 1][0] > _COLUMN_SPACING * height:
                columns.append(run)
                run = []
    return columns


def choose_source_scales(
    plan: "_AddedLinePlan", settings: "FitSettings", base: dict[int, tuple[bool, float, float]] | None = None,
) -> dict[int, float]:
    """原文序号 → 缩放比例；不用缩的不在里面。``base`` 是只缩译文排出来的结果（没给就现排）。"""
    if base is None:
        base = plan.solve(settings).lines
    if not _bad(base, list(base)):
        return {}
    chosen: dict[int, float] = {}
    for column in source_columns(plan):
        members = [added_no for added_no, _ in column]
        before = _bad(base, members)
        if not before:
            continue
        only = set(members)
        best_bad, best_scale = before, 1.0
        for scale in SOURCE_TIERS:
            trial = {**chosen, **{source_no: scale for _, source_no in column}}
            bad = _bad(plan.solve(settings, trial, only=only).lines, members)
            if bad < best_bad:
                best_bad, best_scale = bad, scale
            if bad == 0:
                break
        if best_scale < 1.0:
            chosen.update({source_no: best_scale for _, source_no in column})
    return chosen
