"""PDF 原位替换：原文带下划线的行，译文写在线的上方，不压线（报价单 12-07）。

写回时译文按原文那一行文字框的正中放（core.pdf_vector.writeback._baseline），不沿用原文的基线。Times 斜体
这类上高下低的框，按正中放中文，基线比原文低了约 1.5 磅；中文方块字的下边本来又比基线低约十分之一个字高。
法文字母坐在基线上，下划线在基线下 0.9 磅碰不到字，换成中文就压在线上了。下划线是页面上单独画的一条线，
写回时不动它。

这里只在原文那一行下面贴着一条下划线（长短和这行字差不多、在字框下半截或刚出框）时，把这一行译文往上挪到
墨迹底离线有一点空，最多挪这一行字高的三分之一（再多会碰上一行）。只改摆放，不改译文、不改字号。
内部开关 ``pdf_inplace_underline_clear``，关着时输出和以前逐字节相同。
"""
from __future__ import annotations

from .fonts import has_cjk

#: 墨迹底到下划线顶至少留这么多（磅）
GAP_PT = 0.5
#: 下划线本身的半个粗细（磅），从线的中线算到线顶
HALF_RULE_PT = 0.3
#: 最多往上挪这一行字高的这么多
MAX_LIFT = 1 / 3
#: 墨迹底在行中线下方多少个字号：中文方块字到框底，西文到基线（下伸的 g、p 压线是排版的常态）
_INK_BELOW = {True: 0.5, False: 0.33}


def enabled() -> bool:
    from core.internal_switches import PDF_INPLACE_UNDERLINE_CLEAR, is_enabled

    return is_enabled(PDF_INPLACE_UNDERLINE_CLEAR)


def underline_below(box, horizontals) -> float | None:
    """原文这一行（显示坐标的框）下面贴着的下划线的中线 y；没有为 None。

    线在框的下半截或刚出框（字高的两成以内），横向盖住这一行一半以上，又不比这一行长出很多（表格的
    横线、整页的分隔线不算）。"""
    x0, y0, x1, y1 = box
    height, width = y1 - y0, x1 - x0
    found = None
    for y, s0, s1 in horizontals:
        if not ((y0 + y1) / 2 <= y <= y1 + 0.2 * height):
            continue
        covered = min(s1, x1) - max(s0, x0)
        if covered < 0.5 * width or (s1 - s0) > width + 4 * height:
            continue
        found = y if found is None else min(found, y)
    return found


def lift(row, placements, fontsize, horizontals, dpi):
    """横排行的 [(这一行的字, 起点, 中线)]：压到下划线的那几行中线往上挪；别的原样返回。"""
    if int(row.get("display_rotation", 0)) != 0 or not horizontals:
        return placements
    k = dpi / 72.0
    boxes = row.get("line_boxes") or [row["display_box"]]
    rules = [(box, underline_below(box, horizontals)) for box in boxes]
    rules = [(box, y) for box, y in rules if y is not None]
    if not rules:
        return placements
    out = []
    for line, start, centre in placements:
        near = [(box, y) for box, y in rules if box[1] <= centre <= box[3]]
        if near:
            box, y = near[0]
            ink_bottom = centre + _INK_BELOW[has_cjk(line)] * fontsize * k
            need = ink_bottom + (GAP_PT + HALF_RULE_PT) * k - y
            if need > 0:
                centre -= min(need, MAX_LIFT * (box[3] - box[1]))
        out.append((line, start, centre))
    return out
