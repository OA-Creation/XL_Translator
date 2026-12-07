"""段落重排（BabelDOC）逐页检查里看「线」和「文字种类」的几条（core/pdf_babeldoc_check.py 调用）。

BabelDOC 只重排文字，原页上画的线（上划线、分数线、表格的竖线）原样留在原来的位置。字挪走了，
线还在老地方：讲义第 17、48 页的 Ā（A 的补集）只剩 A，第 58 页 (y−1)/2 拆成了 y₂⁻¹、分数线
飘到行尾，第 84 页 q/p 整个没了，横线还留在原处；第 5 页两列的小表（Server 1 | Task 1）排成
了一段，字横穿中间那条竖线。数字、列表这些检查都看不出来，这里按线来看：

- 公式横线：原文里压在字上方或下方的短横线（上划线、分数线），原来贴着哪些字，译文里
  同一个位置还得贴着其中的字；一处也没贴上就算错开。证明结束的小方框（□）四条边不算，
  一行字下面的下划线（_is_underline）也不算。
- 表格竖线：原文两边都有字的竖线（表格的列线），原来不穿过字；译文里有字横穿它，多出 3 处以上
  就算压线。框的左右边（只有一边有字）不算。
- 别的文字：译文里出现了原文这一页和目标语言都不用的文字（讲义第 7、60 页「Convince yourself」
  译成了「убедитесь」），3 个字母以上就算。

只判断，不改文件（stray_rules 找出的孤立横线由 core/pdf_route_pick.py 删）。
"""
from __future__ import annotations

import re

# ── 公式横线 ─────────────────────────────────────────────────────────────

#: 短横线：长 2–40 磅（再长是表格线、标题下的横线），粗不到 1.2 磅。
_RULE_MIN = 2.0
_RULE_MAX = 40.0
_RULE_THICK = 1.2
#: 字和横线之间的距离（磅）：上划线在字顶上一两磅，分数线上下各一个字。
_RULE_GAP_BELOW = 4.0
_RULE_GAP_ABOVE = 3.0
#: 证明结束的小方框：同样长短的另一条横线在这么近（磅）的上方或下方。
_BOX_SIDE = 15.0

# ── 表格竖线 ─────────────────────────────────────────────────────────────

_COLUMN_MIN = 4.0
_COLUMN_MAX = 300.0
#: 竖线左右这么近（磅）以内都有字，才算两列之间的线。
_COLUMN_NEIGHBOUR = 25.0
_COLUMN_EXTRA = 3

# ── 别的文字 ─────────────────────────────────────────────────────────────

_SCRIPTS = {
    "cyrillic": re.compile(r"[Ѐ-ӿ]"),
    "greek": re.compile(r"[Ͱ-Ͽ]"),
    "arabic": re.compile(r"[؀-ۿ]"),
    "hebrew": re.compile(r"[֐-׿]"),
    "thai": re.compile(r"[฀-๿]"),
    "devanagari": re.compile(r"[ऀ-ॿ]"),
    "hangul": re.compile(r"[가-힯ᄀ-ᇿ]"),
    "kana": re.compile(r"[぀-ヿ]"),
}
#: 目标语言自己用的文字（别的都算外来的）。
_TARGET_SCRIPTS = {
    "ru": "cyrillic", "uk": "cyrillic", "be": "cyrillic", "bg": "cyrillic", "sr": "cyrillic", "mk": "cyrillic",
    "kk": "cyrillic", "ky": "cyrillic", "mn": "cyrillic", "tg": "cyrillic",
    "el": "greek", "ar": "arabic", "fa": "arabic", "ur": "arabic", "he": "hebrew", "th": "thai",
    "hi": "devanagari", "mr": "devanagari", "ne": "devanagari", "ko": "hangul", "ja": "kana",
}
_FOREIGN_MIN = 3


def foreign_script(source_text: str, output_text: str, target_lang: str) -> str:
    """译文里混进来的别的文字（原文这一页和目标语言都不用的），返回第一处的样子；没有返回空串。"""
    own = _TARGET_SCRIPTS.get(str(target_lang or "").lower().split("-", 1)[0].split("_", 1)[0])
    for name, pattern in _SCRIPTS.items():
        if name == own or pattern.search(source_text):
            continue
        letters = pattern.findall(output_text)
        if len(letters) >= _FOREIGN_MIN:
            match = re.search(r"\S*" + pattern.pattern + r"+\S*", output_text)
            return f"{name}: {(match.group(0) if match else ''.join(letters))[:20]!r}"
    return ""


def _glyphs(page) -> list[tuple[tuple[float, float, float, float], str]]:
    out = []
    for block in page.get_text("rawdict").get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                for char in span.get("chars", []):
                    text = str(char.get("c") or "")
                    if text.strip():
                        x0, y0, x1, y1 = (float(value) for value in char.get("bbox") or (0, 0, 0, 0))
                        out.append(((x0, y0, x1, y1), text))
    return out


def _short_rules(page) -> list[tuple[float, float, float, float]]:
    """一笔画成的短横线（单独一条线或一个细长方块），去掉小方框的边。"""
    rules = []
    for drawing in page.get_drawings():
        items = drawing.get("items") or []
        if len(items) != 1:
            continue
        item = items[0]
        if item[0] == "l":
            start, end = item[1], item[2]
            if abs(start.y - end.y) < 0.3 and _RULE_MIN < abs(start.x - end.x) < _RULE_MAX:
                rules.append((min(start.x, end.x), start.y - 0.3, max(start.x, end.x), start.y + 0.3))
        elif item[0] == "re":
            rect = item[1]
            if rect.height < _RULE_THICK and _RULE_MIN < rect.width < _RULE_MAX:
                rules.append((rect.x0, rect.y0, rect.x1, rect.y1))

    def box_side(rule) -> bool:
        return any(other is not rule and abs(other[0] - rule[0]) < 0.6 and abs(other[2] - rule[2]) < 0.6
                   and 1.0 < abs(other[1] - rule[1]) < _BOX_SIDE for other in rules)

    return [rule for rule in rules if not box_side(rule)]


def _touching(rule, glyphs) -> tuple[set[str], set[str]]:
    """紧贴这条横线、横向和它重叠的字：（横线上方的字，横线下方的字）。横线穿过的字两边都算。"""
    x0, y0, x1, y1 = rule
    over: set[str] = set()
    under: set[str] = set()
    for (gx0, gy0, gx1, gy1), text in glyphs:
        if gx1 <= x0 + 0.5 or gx0 >= x1 - 0.5:
            continue
        through = gy0 < y0 < gy1
        if -4.0 < y0 - gy1 < _RULE_GAP_ABOVE or through:
            over.add(text)
        if -3.0 < gy0 - y1 < _RULE_GAP_BELOW or through:
            under.add(text)
    return over, under


#: 下划线在字框里的位置：从字顶往下算，过了字高的这么多（基线附近或更低）才像下划线；上划线在字顶，分数线在两行字中间。
_UNDERLINE_LOW = 0.72
#: 线上方那一行字至少盖住线长的这么多，才算「宽度≈这一行」的下划线。
_UNDERLINE_COVER = 0.6


def _is_underline(rule, glyphs) -> bool:
    """贴在一行字下方、长短和这行字差不多的线（日期、签名栏、强调的下划线），不是公式横线。

    报价单（12-07）抬头「Fès le, 06 décembre 2026」下的线被当成公式横线：译成「菲斯，2026年12月6日」后
    原来的字当然不在了，报「横线错开」，三种方式都没过。下划线跟着整行字走，字换了线还在原处是对的。
    和公式横线分开看三样：线在字的下半截（上划线 Ā 在字顶）；线下面没有紧贴的字（分数线下面是分母）；
    上方的字连起来盖住大半条线、至少两个字（单个字母下的短线可能是记号，照旧按公式横线查）。"""
    x0, y0, x1, y1 = rule
    width = max(x1 - x0, 0.1)
    covered: list[tuple[float, float]] = []
    for (gx0, gy0, gx1, gy1), _text in glyphs:
        if gx1 <= x0 + 0.5 or gx0 >= x1 - 0.5:
            continue
        if y1 <= gy0 < y1 + _RULE_GAP_BELOW:
            return False  # 线下面紧贴着字：分母
        height = max(gy1 - gy0, 0.1)
        if gy0 < y0 <= gy1 + _RULE_GAP_ABOVE:
            if (y0 - gy0) / height < _UNDERLINE_LOW:
                return False  # 线穿过字的上半截：上划线、删除线
            covered.append((max(gx0, x0), min(gx1, x1)))
    if len(covered) < 2:
        return False
    covered.sort()
    total, end = 0.0, x0
    for left, right in covered:
        if right > end:
            total += right - max(left, end)
            end = right
    return total / width >= _UNDERLINE_COVER


def misplaced_rules(source_page, output_page) -> list[str]:
    """原文贴着字的短横线，译文里同一处已经不贴着原来那些字：返回这些横线原来贴着的字。

    上下分开看：分数线上面是分子、下面是分母，两边都得还贴着原来的字。讲义第 84 页 q/p 排成了并排
    的「q p」，分数线还在原处，上方碰巧是另一句「p|q」里的 p，只看「贴着哪些字」就放过了。"""
    source_glyphs = _glyphs(source_page)
    rules = [(rule, _touching(rule, source_glyphs)) for rule in _short_rules(source_page)
             if not _is_underline(rule, source_glyphs)]
    rules = [(rule, sides) for rule, sides in rules if sides[0] or sides[1]]
    if not rules:
        return []
    output_glyphs = _glyphs(output_page)
    moved = _moved_rules(output_page)
    lost = []
    for rule, sides in rules:
        now = _touching(rule, output_glyphs)
        if any(before and not before & after for before, after in zip(sides, now)):
            if any(_carried(rule, sides, other, output_glyphs) for other in moved if not _same_place(rule, other)):
                continue
            lost.append("".join(sorted(sides[0] | sides[1])))
    return lost


def _moved_rules(output_page) -> list[tuple[float, float, float, float]]:
    """原位替换把句中公式（连同「∆T」上的横线）整块贴到译文里的新位置（core.pdf_vector.inline_math）：
    这些横线也要看。开关关着就不看，和以前一样。"""
    from core.internal_switches import PDF_INLINE_MATH, is_enabled

    return _short_rules(output_page) if is_enabled(PDF_INLINE_MATH) else []


def _same_place(rule, other) -> bool:
    return all(abs(a - b) < 1.0 for a, b in zip(rule, other))


def _carried(rule, sides, other, output_glyphs) -> bool:
    """``other`` 是不是跟着字一起挪走的同一条线：长短差不多（译文字号缩小时公式块跟着缩），至少一边贴着的
    还是原来那些字，另一边要么还是原来的字、要么什么也不贴（「∆T」上的横线原来上面挨着上一行的字，
    公式块贴过去以后上面是空的）。"""
    width, other_width = rule[2] - rule[0], other[2] - other[0]
    if not 0.5 * width <= other_width <= 1.2 * width:
        return False
    now = _touching(other, output_glyphs)
    same = [bool(before & after) for before, after in zip(sides, now)]
    return any(same) and all(ok or not before or not after for ok, before, after in zip(same, sides, now))


def stray_rules(source_page, output_page) -> list[tuple[float, float, float, float]]:
    """原文贴着字的短横线，译文里还画在原处、上下却一个字也不贴了（字挪走了，线留在老地方）：返回这些线。

    只用在原位排字的方式（段落重排、原位替换）：讲义第 14 页 ½ 挪走后，原来的分数线成了练习框右边一小段
    孤立的「−」。调用方（core/pdf_route_pick.py）把它们删掉。"""
    source_glyphs = _glyphs(source_page)
    output_glyphs = _glyphs(output_page)
    drawn = _short_rules(output_page)
    stray = []
    for rule in _short_rules(source_page):
        if _is_underline(rule, source_glyphs):
            continue  # 下划线跟着这行字的位置走，字换了线留在原处是对的，不删
        if not any(_touching(rule, source_glyphs)) or any(_touching(rule, output_glyphs)):
            continue
        if any(all(abs(a - b) < 0.5 for a, b in zip(rule, other)) for other in drawn):
            stray.append(rule)
    return stray


def _column_rules(page) -> list[tuple[float, float, float, float]]:
    rules = []
    for drawing in page.get_drawings():
        for item in drawing.get("items") or []:
            if item[0] == "l":
                start, end = item[1], item[2]
                if abs(start.x - end.x) < 0.3 and _COLUMN_MIN < abs(start.y - end.y) < _COLUMN_MAX:
                    rules.append((start.x - 0.3, min(start.y, end.y), start.x + 0.3, max(start.y, end.y)))
            elif item[0] == "re":
                rect = item[1]
                if rect.width < _RULE_THICK and _COLUMN_MIN < rect.height < _COLUMN_MAX:
                    rules.append((rect.x0, rect.y0, rect.x1, rect.y1))
    return rules


def _crossings(rules, glyphs) -> int:
    count = 0
    for x0, y0, x1, y1 in rules:
        middle = (x0 + x1) / 2
        for (gx0, gy0, gx1, gy1), _text in glyphs:
            quarter = (gx1 - gx0) / 4
            if gx0 + quarter < middle < gx1 - quarter and gy0 + 1 < y1 and gy1 - 1 > y0:
                count += 1
    return count


def crossed_columns(source_page, output_page) -> int:
    """译文比原文多出几处字横穿表格竖线（只看原文两边都有字的竖线）。"""
    source_glyphs = _glyphs(source_page)

    def between_columns(rule) -> bool:
        x0, y0, x1, y1 = rule
        middle = (x0 + x1) / 2
        rows = [box for box, _text in source_glyphs if box[3] > y0 and box[1] < y1]
        left = any(box[2] <= middle and middle - box[2] < _COLUMN_NEIGHBOUR for box in rows)
        right = any(box[0] >= middle and box[0] - middle < _COLUMN_NEIGHBOUR for box in rows)
        return left and right

    rules = [rule for rule in _column_rules(source_page) if between_columns(rule)]
    if not rules:
        return 0
    return _crossings(rules, _glyphs(output_page)) - _crossings(rules, source_glyphs)


COLUMN_EXTRA = _COLUMN_EXTRA
