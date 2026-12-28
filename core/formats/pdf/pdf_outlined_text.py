"""这一页有没有画成曲线的字（没有文字层，要靠文字识别才读得到），是不是多半都这样。

排版软件导出 PDF 时可以把字「转成曲线」：每个字形是一块填充路径。页上另有一小条真文字（页边的
图号、栏目名）时，只数文字层会把这一页当成普通文字页，画成曲线的字不识别、也不翻。

这里从填充路径里认字形：同一行上一个挨一个、高矮相近、形状各不相同、多半带曲线或斜线的小块。
柱状图（全是直边）、点线和成排的图标（形状都一样）、大小不一的圆点不算；和文字层重叠的也不算（字已经读得到）。
只看线条还不够密、没被当成图纸的页，所以要看的线条不多（上限见 pdf_routes._DRAWING_ITEMS）。
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence

Box = tuple[float, float, float, float]

# 画成曲线的字至少这么多个，而且不少于看得见的文字层字数的一半，才算「多半画成了曲线」：
# 正文页上的徽标、插图里的几个标注达不到，照旧不识别。版式页本来就用原位替换，够这么多个就识别。
MIN_GLYPHS = 30
MIN_SHARE = 0.5
_MIN_HEIGHT_PT = 2.0
_MAX_HEIGHT_PT = 72.0
_MIN_RUN = 5            # 一行至少几个字形
_MIN_SHAPES = 3         # ……至少几种不同的宽高比
_MIN_CURVED = 0.4       # ……至少多少带曲线或斜线（E、H、l 这类全是直边）
_MIN_LEVEL = 0.7        # ……至少多少站在同一条基线上（g、p、逗号会伸到下面）
_BASELINE = 0.12        # 基线允许差几个行高
_MAX_GAP = 1.2          # 相邻两个字形最多隔几个行高（含词间空格）


def _around(points: Sequence) -> Box:
    xs, ys = [p.x for p in points], [p.y for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _contours(drawings: Iterable[dict]) -> list[tuple[Box, bool]]:
    """填充路径拆成一个个闭合轮廓：(框, 有没有曲线或斜线)。整行字可能是一条路径。"""
    out: list[tuple[Box, bool]] = []
    for path in drawings:
        opacity = path.get("fill_opacity")
        if path.get("fill") is None or (opacity is not None and opacity <= 0):
            continue
        spots: list = []        # 当前轮廓的点
        curved = False
        last = None
        for item in path["items"]:
            if item[0] == "re":  # 直边的字（l、I、横画）读出来是一个矩形
                r = item[1]
                out.append(((r.x0, r.y0, r.x1, r.y1), False))
            if item[0] not in ("l", "c"):
                continue
            points = item[1:]
            if last is None or abs(points[0].x - last.x) > 0.01 or abs(points[0].y - last.y) > 0.01:
                if spots:
                    out.append((_around(spots), curved))
                spots, curved = [], False
            spots.extend(points)
            if item[0] == "c" or (abs(points[0].x - points[1].x) > 0.1 and abs(points[0].y - points[1].y) > 0.1):
                curved = True
            last = points[-1]
        if spots:
            out.append((_around(spots), curved))
    return out


def _glyphs_in_rows(boxes: Sequence[tuple[Box, bool]]) -> set[int]:
    """横排成行的字形的序号。竖排的行由调用方把横竖对调后再查。"""
    order = sorted((i for i, (b, _c) in enumerate(boxes) if _MIN_HEIGHT_PT <= b[3] - b[1] <= _MAX_HEIGHT_PT
                    and b[2] - b[0] <= 2 * (b[3] - b[1])), key=lambda i: boxes[i][0][0])
    runs: list[list[int]] = []
    open_runs: list[list[int]] = []
    for i in order:
        x0, y0, x1, y1 = boxes[i][0]
        height = y1 - y0
        still_open, home = [], None
        for run in open_runs:
            _left, b0, a1, b1 = boxes[run[-1]][0]
            tall = max(height, b1 - b0)
            if x0 - a1 > _MAX_GAP * tall:
                continue  # 按左边从小到大排，后面的只会更远
            still_open.append(run)
            level = abs(y1 - b1) <= 0.35 * tall or abs(y0 - b0) <= 0.35 * tall
            if home is None and level and min(height, b1 - b0) >= 0.45 * tall:
                home = run
        if home is None:
            home = []
            runs.append(home)
            still_open.append(home)
        elif x1 <= boxes[home[-1]][0][2]:
            open_runs = still_open
            continue  # 上一个字形里面的孔（o、a、e）
        home.append(i)
        open_runs = still_open
    found: set[int] = set()
    for run in runs:
        if len(run) < _MIN_RUN or sum(boxes[i][1] for i in run) < _MIN_CURVED * len(run):
            continue
        glyphs = [boxes[i][0] for i in run]
        bottoms = sorted(b[3] for b in glyphs)
        base, tall = bottoms[len(run) // 2], max(b[3] - b[1] for b in glyphs)
        level = sum(1 for y in bottoms if abs(y - base) <= _BASELINE * tall)
        # 看宽高比：大小不一的圆点（气泡图）比例都一样，字母有宽有窄
        shapes = {round((b[2] - b[0]) / (b[3] - b[1]) / 0.15) for b in glyphs}
        if level >= _MIN_LEVEL * len(run) and len(shapes) >= _MIN_SHAPES:
            found.update(run)
    return found


def _count(boxes: Sequence[tuple[Box, bool]]) -> int:
    turned = [((b[1], b[0], b[3], b[2]), curved) for b, curved in boxes]
    return max(len(_glyphs_in_rows(boxes)), len(_glyphs_in_rows(turned)))


def mostly_outlined(drawings: Iterable[dict], words: Sequence[Sequence], *, visible: int, slanted: int) -> bool:
    """看得见的字多半画成了曲线。``visible``：文字层里看得见的字数；其余同 some_outlined。"""
    return _enough(drawings, words, slanted, max(MIN_GLYPHS, MIN_SHARE * visible))


def some_outlined(drawings: Iterable[dict], words: Sequence[Sequence], *, slanted: int) -> bool:
    """文字层以外还有几行字画成了曲线。``words``：文字层的词框（前四项是坐标），落在里面的字形不算；
    ``slanted``：页上曲线和斜线的段数。"""
    return _enough(drawings, words, slanted, MIN_GLYPHS)


def _enough(drawings: Iterable[dict], words: Sequence[Sequence], slanted: int, need: float) -> bool:
    if slanted < _MIN_CURVED * need:
        return False  # 正文页、没有曲线的页到这里就完了
    boxes = _contours(drawings)
    if _count(boxes) < need:
        return False
    unread = [(box, curved) for box, curved in boxes
              if not any(w[0] <= (box[0] + box[2]) / 2 <= w[2] and w[1] <= (box[1] + box[3]) / 2 <= w[3] for w in words)]
    return len(unread) == len(boxes) or _count(unread) >= need
