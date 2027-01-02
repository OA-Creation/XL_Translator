"""段落重排（BabelDOC）译出的每一页，先过一遍我们自己的检查，不过的页退回别的方式。

BabelDOC 没有自检：模型改了数字、把清单并成一段、字缩到看不清，它都照样交出来，用户
看不出来。这里逐页拿原文页和译文页比（2026-11-27 Mac 上用 4 份样本实测过的规则，见
scripts/gate.py 的来历，阈值没改）：

- 数字：原文里的每个数（连在一起的一串数字）都要在译文里原样找到，少一个就挡；译文多出来的
  数字字符到 2 个才挡（可以是把「two」写成「2」）。比对前通过 ``core.pdf_vector.common.normalize_dates``
  把日期写法归一（如「06 décembre 2026」↔「2026 年 12 月 6 日」「2026 年 12 月 06 日」），非日期里的
  前导零不变。ICAO 页脚 14/6/24 被改成「2024年6月14日」、
  示例数据被「本地化」、第 19 页表题「Table 6.」整个没了，都是少了数；讲义目录几行并成一行、
  页码和下一节的编号粘成「31.2」，算法几行并成一段、「q ← 0」和行号「4:」粘成「04:」，数字一个
  没少，但原来的数没了，也挡；ICAO 第 102 页「02」被折成两行同样算少了；只有原文上下标里的编号（作者右上角
  的 ¹ ²）粘成一个数、数字字符一个没少时不算（两个挨着的上标读出来就是连着的）；
- 缩字：译文里字号小于 max(5pt, 全文正文字号 × 0.6) 的字比原文这一页多出 3% 以上；
- 残留标记：``<style id='1'>``、``{v1}`` 这类排版标记漏进了正文（原文本来就有的不算）；
- 列表合并：原文行首有 3 个以上列表标记，译文剩下不到 60%，或者少了 3 个及以上（讲义第 21 页
  几组「(i)…(ii)…」各并成一行，13 个剩 10 个）；
- 文字重叠：译文行框互相压住 35% 以上的比原文多出 3 处及以上；
- 漏翻：原文里成句的行（5 个以上单词，或 8 个以上汉字）原样出现在译文页上，2 行及以上，
  或占这一页成句行的 20% 以上；
- 译文偏少（只看中日韩目标语言）：这一页每个原文单词对应的译文字数，低于全文中位数的 45%；
- 公式横线错开、表格竖线压字、混进别的文字：见 core/pdf_babeldoc_geometry.py（讲义 #28 整本实测，
  2026-11-29）。
- 上下标压平、图或框线丢了、边框和细线没了、两条清单挤到一行、某几行字缩得太小、短行被并掉：见
  core/pdf_layout_loss.py（同一天，讲义整本三种方式实测）。

转 Word 译出的页（core/pdf_word_segments.py）也用这里检查：``output_pages`` 给出原文每页在译文 PDF 里
是第几页；``kept_layout=False`` 时不看按原来位置比的几条（公式横线、表格竖线、某几行缩小、短行被并掉），转 Word
的字会整体挪位。

只做判断，不改文件。用「PDF 处理组件」里的 PyMuPDF 读页面。
"""
from __future__ import annotations

import collections
import re
import statistics
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

REASON_MISSING_PAGE = "这一页没有排出来"
REASON_NUMBERS = "数字和原文对不上"
REASON_TINY = "字缩得太小"
REASON_MARKUP = "正文里留下了排版标记"
REASON_LIST = "列表被并成了一段"
#: 列表条目真挤到了同一行（不只是行首编号少了）的那条细节的开头；几种方式打平时，有它的那份靠后（core/pdf_route_pick.py）
LIST_JOINED_DETAIL = "list items on one line"
REASON_OVERLAP = "文字叠在一起"
REASON_UNTRANSLATED = "有段落没有翻译"
REASON_SHORT = "译文明显比原文少"
REASON_RULES = "公式里的横线和字错开了"
REASON_COLUMNS = "表格里的字压到了表格线上"
REASON_SCRIPT = "译文里混进了别的语言的文字"
REASON_SUBSCRIPTS = "上下标被排成了正文大小"
REASON_FIGURES = "图或框线丢了"
REASON_FRAMES = "边框和细线没了"
REASON_ROWS = "一行一行的算法、步骤挤成了一段"

_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_WORD = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿĀ-ſА-я]{2,}")
# 公式占位符 {v1}：模型有时把右括号写错（讲义第 47 页漏出「{v38>」），只认左半边。
_MARKUP = re.compile(r"<\s*/?\s*(?:style|b\d*|i|span|font|sup|sub)\b[^>]*>|\{\s*v\s*\d+|<\|", re.I)
# 标记后面是空白或行尾：Word 转出的 PDF 里，单独一格的「•」「-」后面不带空格（原文带），以前少数了。
_LIST_MARK = re.compile(r"^\s*(?:[-•–▪◦●]|\(?[ivx]{1,4}\)|\(?\d{1,2}[.)]|\([a-h]\))(?:\s|$)")
_ZERO_WIDTH = re.compile(r"[\u200b-\u200d\u2060\ufeff]")
_SPACE = re.compile(r"\s+")

_CJK_TARGETS = ("zh", "ja", "ko")
_NUMBER = re.compile(r"\d+")
_DIGITS_ADDED_LIMIT = 2
_TINY_SHARE = 0.03
_TINY_FLOOR_PT = 5.0
_TINY_FACTOR = 0.6
_LIST_MIN = 3
_LIST_KEEP = 0.6
_LIST_LOST = 3
_OVERLAP_SHARE = 0.35
_OVERLAP_EXTRA = 3
_SENTENCE_WORDS = 5
_SENTENCE_CJK = 8
_UNTRANSLATED_LINES = 2
_UNTRANSLATED_SHARE = 0.2
_SHORT_MIN_WORDS = 40
_SHORT_FACTOR = 0.45


@dataclass
class PageVerdict:
    page_number: int
    reasons: list[str] = field(default_factory=list)
    #: 写进诊断日志的细节（少了哪些数字、最小字号……），不给用户看
    details: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.reasons

    def add(self, reason: str, detail: str = "") -> None:
        if reason not in self.reasons:
            self.reasons.append(reason)
        if detail:
            self.details.append(detail)


@dataclass
class _Line:
    text: str
    sizes: list[tuple[float, int]]  # (字号, 这个字号的字数)
    rect: tuple[float, float, float, float]
    #: sizes 里每一截是不是上下标（比这一行最大的字小、基线又错开）：上下标本来就小，「缩字」不算它们
    scripts: list[bool] = field(default_factory=list)
    #: 上下标那几截的字（一截一项）
    script_texts: list[str] = field(default_factory=list)
    #: 比这一行最大的字小一截的字，挨着的几截连成一项（不管基线错没错开）
    small_runs: list[str] = field(default_factory=list)
    #: 不是横排向右的行（竖排、旋转 90°/180°/270°）：段落重排会把它们原样跳过
    rotated: bool = False


def _inside(bbox, regions) -> bool:
    """这截字的中心落在 ``regions`` 的某一块里。"""
    x0, y0, x1, y1 = (float(value) for value in bbox)
    middle_x, middle_y = (x0 + x1) / 2, (y0 + y1) / 2
    return any(rx0 <= middle_x <= rx1 and ry0 <= middle_y <= ry1 for rx0, ry0, rx1, ry1 in regions)


def _lines(page, skip=()) -> list[_Line]:
    """这一页的行；中心落在 ``skip`` 里的字不算（换成原文图的公式，译文里看不见这些字）。"""
    out: list[_Line] = []
    for block in page.get_text("dict").get("blocks", []):
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            if skip:
                spans = [span for span in spans if not _inside(span.get("bbox") or (0, 0, 0, 0), skip)]
                if not spans:
                    continue
            text = "".join(str(span.get("text") or "") for span in spans)
            if not text.strip():
                continue
            sizes = [(float(span.get("size") or 0.0), _letters(str(span.get("text") or ""))) for span in spans]
            x0, y0, x1, y1 = (float(value) for value in (line.get("bbox") or (0, 0, 0, 0)))
            if skip:
                x0, y0 = min(float(span["bbox"][0]) for span in spans), min(float(span["bbox"][1]) for span in spans)
                x1, y1 = max(float(span["bbox"][2]) for span in spans), max(float(span["bbox"][3]) for span in spans)
            scripts = _script_spans(spans)
            dx, dy = (float(value) for value in (line.get("dir") or (1.0, 0.0)))
            out.append(_Line(_ZERO_WIDTH.sub("", text), sizes, (x0, y0, x1, y1), scripts,
                             [str(span.get("text") or "") for span, script in zip(spans, scripts) if script],
                             _small_runs(spans), rotated=abs(dy) >= 0.01 or dx <= 0))
    return out


def _script_spans(spans: list[dict]) -> list[bool]:
    """每一截是不是上下标：比这一行最大的字小到 0.85 以下，基线又错开它字号的 5% 以上（同 core.pdf_layout_loss）。
    LibreOffice 排的上标只有正文的 58%（11 磅正文的上标 6.4 磅），以前带上标多的页被算成「字缩得太小」。"""
    from core.formats.pdf.pdf_layout_loss import _SCRIPT_SHIFT, _SCRIPT_SIZE

    largest = max(spans, key=lambda span: float(span.get("size") or 0.0))
    size = float(largest.get("size") or 0.0)
    baseline = float((largest.get("origin") or (0, 0))[1])
    return [float(span.get("size") or 0.0) < _SCRIPT_SIZE * size
            and abs(float((span.get("origin") or (0, 0))[1]) - baseline) > _SCRIPT_SHIFT * size
            for span in spans]


def _small_runs(spans: list[dict]) -> list[str]:
    """比这一行最大的字小到 0.85 以下的字，挨着的几截连成一段（段落重排挪过来的上标基线常和正文一样）。"""
    from core.formats.pdf.pdf_layout_loss import _SCRIPT_SIZE

    largest = max(float(span.get("size") or 0.0) for span in spans)
    runs: list[str] = []
    previous_small = False
    for span in spans:
        small = float(span.get("size") or 0.0) < _SCRIPT_SIZE * largest
        if small:
            if previous_small:
                runs[-1] += str(span.get("text") or "")
            else:
                runs.append(str(span.get("text") or ""))
        previous_small = small
    return runs


#: 平方、立方的单位：「m²」「m2」、抬高的「m」+「2」，译文常写成「平方米」「м²」，所以这个次方多了、少了都不算
_UNIT_POWER = re.compile(r"(?<=[^\W\d_])[²³]|(?:(?<![A-Za-zÀ-ɏͰ-ӿ])(?:[kdcmµμ]?m|ft|in))[23](?![0-9A-Za-zÀ-ɏͰ-ӿ])")
_MARKS = re.compile("[⁰¹²³⁴-⁹₀-₉]+")


def _number_text(page, skip=(), *, small_apart: bool = False) -> tuple[str, collections.Counter]:
    """(一页的字, 单位上的次方各有几个)，只用来数数字：数字右上角的注号、次方（字体里的「¹」，或抬高的小号「1」）和前面的数隔开，
    「48¹」是 48 和 1，不是 481。原文页和译文页用同一条规则（pdf_vector.common.raise_digits）。

    ``small_apart``：小一截的字都隔开，不看抬没抬高（段落重排挪过来的注号基线常和正文一样）。"""
    from core.formats.pdf.pdf_layout_loss import _SCRIPT_SIZE
    from core.formats.pdf.pdf_vector.common import raise_digits

    import pymupdf

    lines: list[str] = []
    flags = pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    for block in page.get_text("rawdict", flags=flags).get("blocks", []):
        for line in block.get("lines", []):
            spans = [span for span in line.get("spans", []) if not _inside(span.get("bbox") or (0, 0, 0, 0), skip)]
            if not spans:
                continue
            raise_digits(dict(line, spans=spans))
            largest = max(float(span["size"]) for span in spans)
            text, previous = "", False
            for span in spans:
                small = small_apart and float(span["size"]) < _SCRIPT_SIZE * largest
                text += (" " if small != previous else "") + "".join(char["c"] for char in span["chars"])
                previous = small
            lines.append(text)
    text = _ZERO_WIDTH.sub("", "\n".join(lines))
    powers = collections.Counter(unicodedata.normalize("NFKC", m.group())[-1] for m in _UNIT_POWER.finditer(text))
    text = _UNIT_POWER.sub(lambda m: m.group()[:-1], text)
    return _MARKS.sub(lambda m: f" {unicodedata.normalize('NFKC', m.group())} ", text), powers


def _numbers_compared(source_page, output_page, skip) -> tuple[list[str], int]:
    """(译文少了的数, 多出来的数字字符个数)。"""
    source, source_powers = _number_text(source_page, skip)
    found: list[tuple[list[str], int]] = []
    for small_apart in (False, True):
        output, output_powers = _number_text(output_page, small_apart=small_apart)
        found.append((sorted((_numbers(source) - _numbers(output) - (output_powers - source_powers)).elements()),
                      sum((_digits(output) - _digits(source) - (source_powers - output_powers)).values())))
        if not found[-1][0]:
            break
    return min(found, key=lambda item: len(item[0]))


def _letters(text: str) -> int:
    return sum(1 for ch in text if ch.isalpha())


def _numbers(text: str) -> collections.Counter:
    from core.formats.pdf.pdf_vector.common import normalize_dates

    return collections.Counter(_NUMBER.findall(normalize_dates(text)))


def _digits(text: str) -> collections.Counter:
    from core.formats.pdf.pdf_vector.common import normalize_dates

    return collections.Counter(ch for ch in normalize_dates(text) if ch.isdigit())


def _tiny_share(lines: list[_Line], limit: float) -> tuple[float, float]:
    """(小于 limit 的字占的比例, 最小字号)。"""
    total = tiny = 0
    smallest = 0.0
    for line in lines:
        for index, (size, count) in enumerate(line.sizes):
            if not count or (index < len(line.scripts) and line.scripts[index]):
                continue
            total += count
            if size < limit:
                tiny += count
            smallest = size if not smallest else min(smallest, size)
    return (tiny / total if total else 0.0), smallest


def _overlaps(lines: list[_Line]) -> int:
    rects = [line.rect for line in lines
             if len(line.text.strip()) > 2 and line.rect[2] - line.rect[0] > 5 and line.rect[3] - line.rect[1] > 3]
    count = 0
    for index, first in enumerate(rects):
        area_a = (first[2] - first[0]) * (first[3] - first[1])
        for second in rects[index + 1:]:
            width = min(first[2], second[2]) - max(first[0], second[0])
            height = min(first[3], second[3]) - max(first[1], second[1])
            if width <= 0 or height <= 0:
                continue
            area_b = (second[2] - second[0]) * (second[3] - second[1])
            if width * height > _OVERLAP_SHARE * min(area_a, area_b):
                count += 1
    return count


def _normalized(text: str) -> str:
    return _SPACE.sub(" ", _ZERO_WIDTH.sub("", text)).strip().casefold()


def _sentence_like(text: str) -> bool:
    return len(_WORD.findall(text)) >= _SENTENCE_WORDS or len(_CJK.findall(text)) >= _SENTENCE_CJK


def _untranslated(source_lines: list[_Line], output_text: str) -> tuple[int, int, str]:
    """(原样留在译文里的成句行数, 这一页成句行数, 第一行的开头)。"""
    haystack = _normalized(output_text)
    kept = total = 0
    sample = ""
    for line in source_lines:
        if not _sentence_like(line.text):
            continue
        total += 1
        needle = _normalized(line.text)
        if needle and needle in haystack:
            kept += 1
            sample = sample or needle[:40]
    return kept, total, sample


_ANY_WORD = re.compile(r"[^\W\d_]{2,}")
_ANY_LETTER = re.compile(r"[^\W\d_]")
_ARXIV_STAMP = re.compile(r"\barxiv\s*:\s*\d{4}\.\d+", re.I)
_ROTATED_MIN_WORDS = 3
_ROTATED_DIGIT_SHARE = 0.2
_ROTATED_MIN_LETTERS = 10
# 开关 pdf_check_rotated_mixed：发票/单据侧栏「阿文/外文+编号/日期」含大量数字（反馈 #43 实测 35%–51%），
# 且 BabelDOC 写回时把竖排行拆碎成逐字逆序断行。放宽数字占比上限至 60%，同时要求至少 2 个 ≥3 字母实词并排除
# arXiv 边注，避免竖排页码（「Page 12 of 120」）与表格竖排数字/单位列（「100 kg 200 mm 300 cm」）误报。
_ROTATED_MIXED_DIGIT_SHARE = 0.60
_ROTATED_MIXED_MIN_LONG_WORDS = 2
_ROTATED_MIXED_LONG_WORD_LEN = 3
_ROTATED_FRAGMENT_KEEP = 0.75
_ROTATED_REGION_PAD = 8.0


def _foreign_letter_chars(text: str, target_lang: str, *, normalize_nfkc: bool = False) -> list[str]:
    """``text`` 里不是目标语言文字的字母列表；``normalize_nfkc`` 把阿拉伯文呈现形式等归一到基本字母。"""
    from core.formats.pdf.pdf_babeldoc_geometry import _SCRIPTS, _TARGET_SCRIPTS

    source = unicodedata.normalize("NFKC", text) if normalize_nfkc else text
    letters = _ANY_LETTER.findall(source)
    lang = str(target_lang or "").lower().split("-", 1)[0].split("_", 1)[0]
    if lang in _CJK_TARGETS:
        return [ch.casefold() for ch in letters if not _CJK.match(ch)]
    own = _SCRIPTS.get(_TARGET_SCRIPTS.get(lang, ""))
    if own is not None:
        return [ch.casefold() for ch in letters if not own.match(ch)]
    return [ch.casefold() for ch in letters if not ("A" <= ch <= "z" or "\u00c0" <= ch <= "\u024f")]


def _foreign_letters(text: str, target_lang: str) -> int:
    """``text`` 里不是目标语言文字的字母数：译成中日韩时汉字、假名、谚文以外的字母；译成别的语言时，
    目标文字（core.pdf_babeldoc_geometry._TARGET_SCRIPTS，没列的按拉丁字母）以外的字母。"""
    return len(_foreign_letter_chars(text, target_lang))


def _rect_near(a: tuple[float, float, float, float], b: tuple[float, float, float, float],
               pad: float = _ROTATED_REGION_PAD) -> bool:
    """两个框外扩 ``pad`` 磅后相交（任一框为空/全零时放行，便于无坐标单测）。"""
    if a == (0.0, 0.0, 0.0, 0.0) or b == (0.0, 0.0, 0.0, 0.0):
        return True
    return not (a[2] + pad < b[0] or b[2] + pad < a[0] or a[3] + pad < b[1] or b[3] + pad < a[1])


def _rotated_untranslated(source_lines: list[_Line], output_text: str, target_lang: str) -> tuple[int, str]:
    """(原样留在译文里的竖排/旋转原文行的外文字母数, 第一行的开头)。

    段落重排（BabelDOC）不翻旋转的行，原样留着（反馈 #43 发票左侧竖排的阿拉伯文窄条）。只算像句子的：至少
    3 个词、数字不超过两成（论文页边竖排的 arXiv 编号「arXiv:2301.00001v1 [cs.CL] 1 Jan 2023」不算）、含目标
    语言以外的字母。"""
    haystack = _normalized(output_text)
    kept = 0
    sample = ""
    for line in source_lines:
        if not line.rotated:
            continue
        text = line.text
        if len(_ANY_WORD.findall(text)) < _ROTATED_MIN_WORDS:
            continue
        visible = [ch for ch in text if not ch.isspace()]
        if not visible or sum(ch.isdigit() for ch in visible) > _ROTATED_DIGIT_SHARE * len(visible):
            continue
        foreign = _foreign_letters(text, target_lang)
        needle = _normalized(text)
        if foreign and needle and needle in haystack:
            kept += foreign
            sample = sample or needle[:40]
    return kept, sample


def _rotated_untranslated_mixed(
    source_lines: list[_Line],
    output_lines: list[_Line],
    output_text: str,
    target_lang: str,
) -> tuple[int, str]:
    """(原样留在译文里的竖排/旋转原文行的外文字母数, 第一行的开头)——开关 pdf_check_rotated_mixed。

    兼容「外文标签 + 编号/日期」的竖排窄条（数字占比 ≤ 60%、≥ 3 词且含 ≥ 2 个 ≥ 3 字母实词、排除 arXiv 边注），
    并兼容 BabelDOC 写回时把旋转行拆碎/逆序断行：整行子串未命中时，取译文里落在同一位置附近的旋转行，比对
    外文字母多重集的留存比例（≥ 75% 判漏翻）。"""
    haystack = _normalized(output_text)
    rotated_out = [line for line in output_lines if line.rotated]
    kept = 0
    sample = ""
    for line in source_lines:
        if not line.rotated:
            continue
        text = line.text
        if _ARXIV_STAMP.search(text):
            continue
        words = _ANY_WORD.findall(text)
        if len(words) < _ROTATED_MIN_WORDS:
            continue
        if sum(1 for word in words if len(word) >= _ROTATED_MIXED_LONG_WORD_LEN) < _ROTATED_MIXED_MIN_LONG_WORDS:
            continue
        visible = [ch for ch in text if not ch.isspace()]
        if not visible or sum(ch.isdigit() for ch in visible) > _ROTATED_MIXED_DIGIT_SHARE * len(visible):
            continue
        src_letters = _foreign_letter_chars(text, target_lang, normalize_nfkc=True)
        if not src_letters:
            continue
        needle = _normalized(text)
        if needle and needle in haystack:
            kept += len(src_letters)
            sample = sample or needle[:40]
            continue
        out_counts: collections.Counter[str] = collections.Counter()
        for out_line in rotated_out:
            if _rect_near(line.rect, out_line.rect):
                out_counts.update(_foreign_letter_chars(out_line.text, target_lang, normalize_nfkc=True))
        if not out_counts:
            continue
        src_counts = collections.Counter(src_letters)
        matched = sum((src_counts & out_counts).values())
        if matched >= _ROTATED_FRAGMENT_KEEP * len(src_letters):
            kept += matched
            sample = sample or needle[:40]
    return kept, sample


def _only_script_marks_glued(lost: list[str], source_lines: list[_Line], output_lines: list[_Line],
                             src_text: str, out_text: str) -> bool:
    """少了的数都是原文上下标里单独的编号（作者右上角的 ¹ ²），译文一个数字字符也没少，译文多出来的数
    都排成了小字、正好由这几个编号拼成：两个挨着的上标读出来粘成了一个数（README 样本论文第 1 页
    「Coauthor²」后面跟着挪上来的「¹」，读成「21」），不是丢了数。正文里的数粘连（目录页码和下一节编号
    粘成「31.2」，正文字号）照旧算少了。"""
    if _digits(src_text) - _digits(out_text):
        return False
    marks = collections.Counter(number for line in source_lines for text in line.script_texts
                                for number in _NUMBER.findall(text))
    if collections.Counter(lost) - marks:
        return False
    new = _numbers(out_text) - _numbers(src_text)
    small = collections.Counter(number for line in output_lines for text in line.small_runs
                                for number in _NUMBER.findall(text))
    return not new - small and collections.Counter("".join(new.elements())) == collections.Counter("".join(lost))


def _main_size(line: _Line) -> float:
    """这一行字数最多的字号。"""
    return max(line.sizes, key=lambda pair: pair[1])[0] if line.sizes else 0.0


def check_pages(source_pdf: Path, output_pdf: Path, pages: list[int], *, target_lang: str,
                output_pages: dict[int, int] | None = None, kept_layout: bool = True,
                pictured: dict[int, list[tuple[float, float, float, float]]] | None = None,
                ) -> dict[int, PageVerdict]:
    """逐页比对 ``pages``（从 1 数）。

    ``output_pages``：原文第几页对应译文 PDF 的第几页（都从 1 数）；不给时页序相同（BabelDOC 不加页、
    不删页）。``kept_layout``：译文是不是排在原来的位置上（段落重排、原位替换是，转 Word 不是）。
    ``pictured``：原文第几页上哪些地方（磅）在译文里是原文那一块的图（转 Word 时整行公式换成了图，
    core.pdf_word_formulas）。图里的字读不出来，但它们原样在页面上：比数字、上下标、列表、漏翻时，原文
    这几块里的字不算。"""
    from core.formats.pdf import pdf_babeldoc_geometry as geometry
    from core.formats.pdf import pdf_layout_loss as loss
    from core.internal_switches import (
        PDF_CHECK_ROTATED_MIXED,
        PDF_CHECK_ROTATED_UNTRANSLATED,
        is_enabled,
    )
    from core.formats.pdf.pdf_component import require_fitz
    from core.formats.pdf.pdf_leftover_words import LEFTOVER_MIN, leftover_function_words

    fitz = require_fitz()
    cjk_target = str(target_lang or "").lower().split("-", 1)[0] in _CJK_TARGETS
    verdicts = {number: PageVerdict(number) for number in pages}
    with fitz.open(str(source_pdf)) as source, fitz.open(str(output_pdf)) as output:
        wanted = [number for number in sorted(verdicts) if 0 < number <= source.page_count]
        hidden = {number: list((pictured or {}).get(number) or ()) for number in wanted}
        source_lines = {number: _lines(source[number - 1], hidden[number]) for number in wanted}
        # 全文正文字号：原文每个字母按它的字号计，取中位数。
        sizes = [size for lines in source_lines.values() for line in lines for size, count in line.sizes
                 for _ in range(min(count, 50))]
        base = statistics.median(sizes) if sizes else 10.0
        tiny_limit = max(_TINY_FLOOR_PT, _TINY_FACTOR * base)
        # 「译文偏少」比的是全文的中位数：先把每页的比例算出来。
        ratios: dict[int, tuple[int, int]] = {}
        output_texts: dict[int, str] = {}
        output_lines: dict[int, list[_Line]] = {}
        where = {number: (output_pages or {}).get(number, number) for number in wanted}
        for number in wanted:
            if not 0 < where[number] <= output.page_count:
                verdicts[number].add(REASON_MISSING_PAGE, f"output has {output.page_count} pages")
                continue
            page = output[where[number] - 1]
            output_texts[number] = _ZERO_WIDTH.sub("", page.get_text())
            output_lines[number] = _lines(page)
            words = sum(len(_WORD.findall(line.text)) for line in source_lines[number])
            ratios[number] = (words, len(_CJK.findall(output_texts[number])))
        typical = [cjk / words for words, cjk in ratios.values() if words >= _SHORT_MIN_WORDS]
        median_ratio = statistics.median(typical) if typical else 0.0
        for number in wanted:
            if number not in output_texts:
                continue
            verdict = verdicts[number]
            source_page, output_page = source[number - 1], output[where[number] - 1]
            src_text = _ZERO_WIDTH.sub("", source_page.get_text())
            if hidden[number]:
                src_text = "\n".join(line.text for line in source_lines[number])
            out_text = output_texts[number]
            lost, added = _numbers_compared(source_page, output_page, hidden[number])
            if lost and not added and _only_script_marks_glued(lost, source_lines[number], output_lines[number], src_text,
                                                                   out_text):
                verdict.details.append(f"superscript marks read together: {lost[:12]}")
                lost = []
            if lost or added >= _DIGITS_ADDED_LIMIT:
                verdict.add(REASON_NUMBERS, f"numbers lost {lost[:12]}, digits added {added}")
            src_tiny, _ = _tiny_share(source_lines[number], tiny_limit)
            out_tiny, smallest = _tiny_share(output_lines[number], tiny_limit)
            if out_tiny - src_tiny > _TINY_SHARE:
                verdict.add(REASON_TINY, f"{out_tiny:.0%} of letters below {tiny_limit:.1f}pt (smallest {smallest:.1f}pt)")
            marker = _MARKUP.search(out_text)
            if marker and not _MARKUP.search(src_text):
                verdict.add(REASON_MARKUP, f"leaked {marker.group(0)[:20]!r}")
            src_marks = sum(1 for line in source_lines[number] if _LIST_MARK.match(line.text))
            out_marks = sum(1 for line in output_lines[number] if _LIST_MARK.match(line.text))
            if src_marks >= _LIST_MIN and (out_marks < _LIST_KEEP * src_marks or src_marks - out_marks >= _LIST_LOST):
                verdict.add(REASON_LIST, f"list markers {src_marks} -> {out_marks}")
            joined = loss.joined_list_items([(line.text, line.rect) for line in source_lines[number]],
                                            [(line.text, line.rect) for line in output_lines[number]])
            if joined:
                verdict.add(REASON_LIST, f"{LIST_JOINED_DETAIL}: {joined[:4]}")
            extra_overlaps = _overlaps(output_lines[number]) - _overlaps(source_lines[number])
            if extra_overlaps >= _OVERLAP_EXTRA:
                verdict.add(REASON_OVERLAP, f"{extra_overlaps} more overlapping lines than the source")
            kept, total, sample = _untranslated(source_lines[number], out_text)
            if kept >= _UNTRANSLATED_LINES or (kept and kept >= _UNTRANSLATED_SHARE * total):
                verdict.add(REASON_UNTRANSLATED, f"{kept}/{total} source lines kept, e.g. {sample!r}")
            if is_enabled(PDF_CHECK_ROTATED_MIXED):
                rotated_kept, rotated_sample = _rotated_untranslated_mixed(
                    source_lines[number], output_lines[number], out_text, target_lang
                )
                if rotated_kept >= _ROTATED_MIN_LETTERS:
                    verdict.add(REASON_UNTRANSLATED, f"{rotated_kept} letters of rotated source lines kept, "
                                                     f"e.g. {rotated_sample!r}")
            elif is_enabled(PDF_CHECK_ROTATED_UNTRANSLATED):
                rotated_kept, rotated_sample = _rotated_untranslated(source_lines[number], out_text, target_lang)
                if rotated_kept >= _ROTATED_MIN_LETTERS:
                    verdict.add(REASON_UNTRANSLATED, f"{rotated_kept} letters of rotated source lines kept, "
                                                     f"e.g. {rotated_sample!r}")
            if cjk_target:
                # 一个词一条翻的行：虚词原样夹在译文里（「UNE 大 部分 DE SE 课程 EST 插座」，rtcm-bee 12-07）
                leftover = leftover_function_words(src_text, output_page.get_text("words"))
                if len(leftover) >= LEFTOVER_MIN:
                    verdict.add(REASON_UNTRANSLATED, f"{len(leftover)} source words left between translated words, "
                                                     f"e.g. {leftover[:6]}")
            foreign = geometry.foreign_script(src_text, out_text, target_lang)
            if foreign:
                verdict.add(REASON_SCRIPT, f"foreign letters {foreign}")
            src_scripts = loss.script_glyphs(source_page, skip=hidden[number])
            if src_scripts >= loss.SCRIPTS_MIN:
                out_scripts = loss.script_glyphs(output_page)
                if out_scripts < loss.SCRIPTS_KEEP * src_scripts:
                    verdict.add(REASON_SUBSCRIPTS, f"sub/superscript glyphs {src_scripts} -> {out_scripts}")
            lost_ink, lost_lines = loss.ink_lost(source_page, output_page)
            if lost_ink:
                verdict.add(REASON_FIGURES, f"graphics ink cells {lost_ink[0]} -> {lost_ink[1]}")
            elif lost_lines:
                verdict.add(REASON_FRAMES, f"thin line cells {lost_lines[0]} -> {lost_lines[1]}")
            if kept_layout:
                misplaced = geometry.misplaced_rules(source_page, output_page)
                if misplaced:
                    verdict.add(REASON_RULES, f"{len(misplaced)} rules no longer on their glyphs, e.g. {misplaced[:3]}")
                crossed = geometry.crossed_columns(source_page, output_page)
                if crossed >= geometry.COLUMN_EXTRA:
                    verdict.add(REASON_COLUMNS, f"{crossed} more glyphs across table column lines")
                shrunk = loss.shrunk_lines([(line.text, line.rect, _main_size(line)) for line in source_lines[number]],
                                           output_page)
                if len(shrunk) >= loss.SHRINK_LINES:
                    verdict.add(REASON_TINY, f"{len(shrunk)} lines much smaller than the source, e.g. {shrunk[:3]}")
                collapsed = loss.collapsed_rows([(line.text, line.rect) for line in source_lines[number]],
                                                [(line.text, line.rect) for line in output_lines[number]])
                if collapsed:
                    verdict.add(REASON_ROWS, f"short lines run together: {collapsed[:3]}")
            words, cjk = ratios.get(number, (0, 0))
            if cjk_target and median_ratio and words >= _SHORT_MIN_WORDS and cjk / words < _SHORT_FACTOR * median_ratio:
                verdict.add(REASON_SHORT, f"{cjk} characters for {words} words (median {median_ratio:.2f})")
    for number, verdict in verdicts.items():
        if number not in output_texts and not verdict.reasons:
            verdict.add(REASON_MISSING_PAGE, "page number outside the source")
    return verdicts
