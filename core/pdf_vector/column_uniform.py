"""PDF 原位替换：同一列统一字号（maple 2026-12-05）。

放不下时每行各自按档缩（writeback.layout_row → _fit_ladder），同一表格列里会出现 100%、70%、60% 混在一起。
这里先照现在的做法排一遍拿到每行的比例，把「同一列」的行分成一组，组里统一用最小的那个比例，再排第二遍。
做法照 CAD #495/#496 的口径：

- 一组：同一旋转方向、左边对齐或居中对齐、原文字号相同（smooth_em 之后的 ``_em``）、上下挨着的单行文字。
- 每组最上面那一行（表头）不并组，保持自己的大小；比正文大的行字号不同，本来就不进组。
- 写到最小档还放不下（``overflow``）的行不拉低整组，照旧列入复核。
- 第二遍每一行的档位上限 = 第一遍自己的比例，组里的行再压到组里最小的比例：只缩小不放大，不会多出碰撞。
"""
from __future__ import annotations

from .common import adv_up

# 两行算「对齐」：起点（或中点）相差不超过这么多像素，或行高的这个倍数
ALIGN_MIN_PX = 3.0
ALIGN_THICK = 0.3
# 上下相邻：两行中线相距不超过行高的这个倍数（表格一行常是字高的两到三倍）
NEIGHBOUR_THICK = 4.0
# 原文字号算相同
EM_TOLERANCE = 0.08
EPS = 1e-9


def _geometry(row):
    """(旋转, 起点, 中点, 中线, 行高)，显示像素。"""
    from .writeback import slot_geometry

    rot = int(row.get("display_rotation", 0))
    box = row["display_box"]
    start, length, centre, thick = slot_geometry(box, rot)
    mid = (box[0] + box[2]) / 2 if rot % 180 == 0 else (box[1] + box[3]) / 2
    return rot, start, mid, centre, thick, length


def _top_score(row) -> float:
    """越大越靠上（按阅读方向的「上」）。"""
    rot = int(row.get("display_rotation", 0))
    _, (ux, uy) = adv_up(rot)
    x0, y0, x1, y1 = row["display_box"]
    return (x0 + x1) / 2 * ux + (y0 + y1) / 2 * uy


def _pairs(a, b) -> bool:
    ra, sa, ma, ca, ta, _ = a["geo"]
    rb, sb, mb, cb, tb, _ = b["geo"]
    if ra != rb:
        return False
    ea, eb = a["em"], b["em"]
    if not ea or not eb or abs(ea - eb) > EM_TOLERANCE * max(ea, eb):
        return False
    t = max(ta, tb)
    if not 0 < abs(ca - cb) <= NEIGHBOUR_THICK * t:
        return False
    tol = max(ALIGN_MIN_PX, ALIGN_THICK * min(ta, tb))
    return abs(sa - sb) <= tol or abs(ma - mb) <= tol


def groups(rows) -> list[list[dict]]:
    """同一列的单行文字分组（每组至少两行，已去掉最上面那行表头）。"""
    items = [{"row": r, "geo": _geometry(r), "em": float(r.get("_em") or 0.0)}
             for r in rows if len(r.get("line_boxes") or [r["display_box"]]) == 1]
    parent = list(range(len(items)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    # 只比起点（或中点）相近的两行：按起点、按中点各排一次，往后看到差得超过最大容差为止（图纸页几千行也快）
    reach = max([ALIGN_MIN_PX] + [ALIGN_THICK * it["geo"][4] for it in items])
    for axis in (1, 2):
        order = sorted(range(len(items)), key=lambda n: items[n]["geo"][axis])
        for a, i in enumerate(order):
            for j in order[a + 1:]:
                if items[j]["geo"][axis] - items[i]["geo"][axis] > reach:
                    break
                if _pairs(items[i], items[j]):
                    parent[find(i)] = find(j)
    by_root: dict[int, list[dict]] = {}
    for i, it in enumerate(items):
        by_root.setdefault(find(i), []).append(it["row"])
    out = []
    for members in by_root.values():
        if len(members) < 3:
            continue
        members = sorted(members, key=_top_score, reverse=True)[1:]
        out.append(members)
    return out


def caps(rows, plans: dict) -> tuple[dict[str, float], list[dict]]:
    """第一遍的结果 ``plans``（行 id → layout_row 的 plan）→ 第二遍每行的档位上限，和统一了哪些列。

    没有哪一列需要统一时返回 ``({}, [])``：第二遍不用排，输出和不开这个开关一样。"""
    columns = []
    group_cap: dict[str, float] = {}
    for members in groups(rows):
        laid = [(r, plans[r["id"]]) for r in members if r["id"] in plans]
        scales = [p["scale"] for _r, p in laid if p["how"] != "overflow"]
        if len(scales) < 2:
            continue
        low = min(scales)
        lowered = [r for r, p in laid if p["how"] != "overflow" and p["scale"] > low + EPS]
        if not lowered:
            continue
        for r, _p in laid:
            group_cap[r["id"]] = low
        columns.append({"rows": len(laid), "lowered": len(lowered), "scale": round(low, 3),
                        "ids": [r["id"] for r, _p in laid]})
    if not columns:
        return {}, []
    # 其余各行也不超过第一遍自己的比例：别的行让出了地方，这一行不会因此变大挤到后面的行
    out = {rid: p["scale"] for rid, p in plans.items()}
    for rid, low in group_cap.items():
        out[rid] = min(out.get(rid, low), low)
    return out, columns


def capped_ladder(ladder: tuple[list[float], list[float]], cap: float | None) -> tuple[list[float], list[float]]:
    """``_fit_ladder`` 的两串档位只留不超过 ``cap`` 的；一档都不剩就留最小那档。"""
    if cap is None:
        return ladder
    one, wrapped = ladder
    return ([s for s in one if s <= cap + EPS] or one[-1:],
            [s for s in wrapped if s <= cap + EPS] or wrapped[-1:])
