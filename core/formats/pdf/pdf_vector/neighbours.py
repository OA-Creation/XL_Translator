"""How a short label reads together with the text beside it on the page.

原位替换一行一行单独送去翻译，模型只看到「Xtra」这一个词，看不到上一行的
「the Firebeam」，就把产品名当普通英文译成「额外」。这里给每条短文字找出页面上紧挨着它的
几行，按阅读顺序连起来（「the Firebeam / 「Xtra」」），附在这一页的翻译要求后面，只供理解，
不另外翻译。和 CAD 给文档说明附「短词和相邻文字连起来的样子」是同一个意思。

图纸里的表格一格宽、一行高，「紧挨着」的范围里常常一个字都没有：断路器那一列的「合」「分」
离左边的「1#进线」十几个字高、离上面的表头三四个字高，以前什么上下文都没有，几次翻译在
closed / ensemble / minute 之间乱跳。现在再按位置认行和列（core.grid_context）：同一行左右
最近的文字、同一列往上连着的文字（最上面那段多半是表头），也写进这一行。
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right

from core.grid_context import GridIndex, TextBox, aligned_places, describe

from .common import geo, norm_text

SHORT_WORDS = 2
SHORT_CHARS = 24
MAX_LABELS = 60  # 认行和列，图纸表格里的短格子多
MAX_NEIGHBOURS = 4
NEIGHBOUR_CHARS = 40

HEADING = ("本页上单独成条、离开上下文容易译错的短文字，和它在页面上紧挨着的文字连起来是这样"
           "（每行一条，「」里是要翻译的那条，「/」是换行；只用来理解意思，不要翻译这一段）：")
GRID_NOTE = ("图纸里的表格：「；」后面是这条在同一行左右、同一列往上的文字，同一列最上面那段多半是表头，"
             "一格只有一两个字或缩写时，按它所在列的表头和同一行的名称理解意思，同一列的同一个词译法保持一致。")


def is_short(text: str) -> bool:
    t = norm_text(text)
    return bool(t) and any(c.isalpha() for c in t) and len(t) <= SHORT_CHARS and len(t.split()) <= SHORT_WORDS


def _near(a, b) -> float | None:
    """Distance from label ``a`` to row ``b`` (in line heights), or None when too far."""
    sa, ca, ta, la = a
    sb, cb, tb, lb = b
    t = max(ta, tb, 1e-6)
    cross = abs((ca + ta / 2) - (cb + tb / 2))
    if cross > 1.6 * t:
        return None
    gap = max(sb - (sa + la), sa - (sb + lb), 0.0)
    if gap > 3 * t:
        return None
    return cross / t + gap / t


def _units(rows: list[dict]):
    """Every text line on the page: (row, rotation, box, text); a paragraph gives one per line."""
    for o in rows:
        if not o.get("display_box"):
            continue
        rot = o.get("display_rotation", 0)
        boxes, texts = o.get("line_boxes"), o.get("line_texts")
        if boxes and texts and len(boxes) == len(texts):
            for b, t in zip(boxes, texts):
                yield o, rot, b, t
        else:
            yield o, rot, o["display_box"], o["source_text"]


def _clip(text: str, limit: int = NEIGHBOUR_CHARS) -> str:
    text = norm_text(text)
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _box(key, rot: int, box, text: str) -> TextBox:
    s, c, t, length = geo(box, rot)
    return TextBox(key=key, text=norm_text(text), left=s, top=c, right=s + length, bottom=c + t, group=rot)


def neighbour_lines(rows: list[dict], labels: list[dict]) -> list[str]:
    """One line per distinct short label in ``labels``: it and its nearest lines, in reading order,
    then the text on the same table row and up the same column."""
    units = [u for u in _units(rows) if any(c.isalpha() for c in u[3])]
    grid = GridIndex(_box(("unit", i), rot, box, text) for i, (_o, rot, box, text) in enumerate(units))
    unit_key = {id(o): ("unit", i) for i, (o, _r, _b, _t) in enumerate(units) if not o.get("line_boxes")}
    picked = [r for r in labels if r.get("display_box") and is_short(r["source_text"]) and not r.get("line_boxes")]
    # 字少的最容易译错，先给；同样长的按页面上的先后
    picked.sort(key=lambda r: len(norm_text(r["source_text"])))
    out: list[str] = []
    seen: set[str] = set()
    for r in picked:
        key = r.get("model_input") or norm_text(r["source_text"])
        if key in seen:
            continue
        rot = r.get("display_rotation", 0)
        g = geo(r["display_box"], rot)
        near = []
        for o, orot, box, text in units:
            if o is r or orot != rot:
                continue
            go = geo(box, rot)
            d = _near(g, go)
            if d is not None:
                near.append((d, go, text))
        near.sort(key=lambda x: x[0])
        near = near[:MAX_NEIGHBOURS]
        shown = {norm_text(text) for _d, _go, text in near}
        me = _box(unit_key.get(id(r), ("label", id(r))), rot, r["display_box"], r["source_text"])
        table = describe(grid.place(me), skip=lambda text: norm_text(text) in shown)
        if not near and not table:
            continue
        seen.add(key)
        group = [(g, None)] + [(go, text) for _d, go, text in near]
        t = g[2] or 1.0
        group.sort(key=lambda x: (round((x[0][1] + x[0][2] / 2) / t), x[0][0]))
        out_line, last = "", None
        for go, text in group:
            line = round((go[1] + go[2] / 2) / t)
            piece = f"「{norm_text(r['source_text'])}」" if text is None else _clip(text)
            if out_line:
                out_line += " / " if line != last else " "
            out_line += piece
            last = line
        if table:
            out_line += "；" + table
        out.append(out_line)
        if len(out) >= MAX_LABELS:
            break
    return out


def neighbour_block(rows: list[dict], labels: list[dict]) -> str:
    lines = neighbour_lines(rows, labels)
    if not lines:
        return ""
    heading = HEADING + (GRID_NOTE if any("；同一" in line for line in lines) else "")
    return heading + "\n" + "\n".join(lines)


def review_contexts(rows: list[dict], labels: list[dict]) -> dict[str, str]:
    """Build unambiguous per-input review context from same-annotation and same-column geometry."""
    units = [u for u in _units(rows) if any(c.isalpha() for c in u[3])]
    boxes = [_box(("review-unit", i), rot, box, text)
             for i, (_o, rot, box, text) in enumerate(units)]
    places = aligned_places(boxes)
    grid = GridIndex(boxes)
    # Index cross-axis centres in reading coordinates. Use the tallest line as
    # a conservative bound, then keep _near as the exact distance predicate.
    geometry = [geo(box, rot) for _, rot, box, _ in units]
    centres = sorted((g[1] + g[2] / 2, i) for i, g in enumerate(geometry))
    offsets = [y for y, _ in centres]
    tallest = max((g[2] for g in geometry), default=0.0)
    unit_key = {id(o): ("review-unit", i) for i, (o, _rot, _box_value, _text) in enumerate(units)
                if not o.get("line_boxes")}
    candidates: dict[str, list[str]] = {}
    occurrence_count: dict[str, int] = {}
    for row in rows:
        source = str(row.get("source_text") or "")
        if row.get("display_box") and not row.get("line_boxes") and is_short(source):
            key = str(row.get("model_input") or norm_text(source))
            occurrence_count[key] = occurrence_count.get(key, 0) + 1
    for index, row in enumerate(labels):
        if not row.get("display_box") or row.get("line_boxes") or not is_short(str(row.get("source_text") or "")):
            continue
        key = str(row.get("model_input") or norm_text(row["source_text"]))
        rot = row.get("display_rotation", 0)
        box = row["display_box"]
        g = geo(box, rot)
        nearby = []
        middle = g[1] + g[2] / 2
        radius = 1.6 * max(tallest, g[2], 1e-6)
        lo = bisect_left(offsets, middle - radius)
        hi = bisect_right(offsets, middle + radius)
        for _, i in centres[lo:hi]:
            other, other_rot, _, text = units[i]
            if other is row or other_rot != rot:
                continue
            distance = _near(g, geometry[i])
            if distance is not None:
                nearby.append((distance, i, text))
        nearby.sort()  # Original page order breaks ties, even across different centres.
        nearby_text = []
        for _distance, _, text in nearby[:MAX_NEIGHBOURS]:
            cleaned = _clip(text)
            if cleaned and cleaned not in nearby_text:
                nearby_text.append(cleaned)
        own_key = unit_key.get(id(row), ("review-label", index))
        place = places.get(own_key)
        if place is None:
            place = grid.place(_box(own_key, rot, box, row["source_text"]))
        skipped = {norm_text(text) for text in nearby_text}
        table = describe(place, skip=lambda text: norm_text(text) in skipped)
        parts = []
        if nearby_text:
            parts.append("同一标注附近「" + " / ".join(nearby_text) + "」")
        if table:
            parts.append(table)
        if parts:
            candidates.setdefault(key, []).append("；".join(parts))
    return {
        key: values[0]
        for key, values in candidates.items()
        if len(values) == occurrence_count.get(key, 0) and len(set(values)) == 1
    }
