"""「转成 Word 再翻译」（Beta）：把文字型 PDF 转成 .docx，交给 Word 翻译流程。

一份文件的流程：
1. pdf2docx 把 PDF 转成 .docx（段落、表格、图片、页眉页脚尽量还原）。
2. 修字体：PDF 里嵌的子集字体名（ABCDEF+Arial）、CIDFont+F1 这类名字在
   Word 里不存在，译文会落到默认字体；同时给东亚文字指定一个中文字体，
   否则 Word 用的是转换时记下的西文字体，中文显示成方块或宋体。
3. 用 Word 翻译流程（术语库、翻译记忆、漏译复查都照常）翻成「只保留译文」
   的 .docx，放进 PDF 任务的输出文件夹。

只用于整份都是普通排版页的文档（见 core.pdf_routes）；图纸、扫描件不走这里。
pdf2docx 不随软件分发：它是用户在「插件」页自己连接的可选组件（开源命令行工具，
见 core.pdf2docx_plugin），这里只是调用它的命令行。没连接时这条路不可用，
调用方改用保底方式。
"""
from __future__ import annotations

import re
import shutil
from collections import Counter
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict

from loguru import logger

from core.math_words import TEX_MATH_FONT
from core.formats.pdf.pdf_parse_cache import get_or_build_pdf_word_docx
from core.formats.pdf.pdf_word_bars import trim_bar_padding
from core.formats.pdf.pdf_word_box_lines import join_box_lines, join_line_pieces, join_split_lines
from core.formats.pdf.pdf_word_char_order import restore_char_order_from_pdf
from core.formats.pdf.pdf_word_cjk_room import make_room_above_tables
from core.formats.pdf.pdf_word_columns import columns_to_tables
from core.formats.pdf.pdf_word_guard import REASON_BROKEN_PAGE, BrokenPagesError, broken_docx_pages, lost_text_pages
from core.formats.pdf.pdf_word_figures import uncover_pictures
from core.formats.pdf.pdf_word_formulas import picture_formulas, read_pictured_regions
from core.formats.pdf.pdf_word_full_lines import justify_full_lines
from core.formats.pdf.pdf_word_grid import refine_tables_from_pdf
from core.formats.pdf.pdf_word_lines import restore_line_order
from core.formats.pdf.pdf_word_paragraph_breaks import split_at_indented_breaks
from core.formats.pdf.pdf_word_section_marks import split_justified_section_marks
from core.formats.pdf.pdf_word_rules import restore_rules_from_pdf
from core.formats.pdf.pdf_word_scripts import restore_scripts_from_pdf
from core.formats.pdf.pdf_word_shading import recolor_cells_from_pdf
from core.formats.pdf.pdf_word_stacked_rows import unstack_rows
from core.formats.pdf.pdf_word_symbol_fonts import unicode_out_of_symbol_fonts
from core.formats.pdf.pdf_word_symbols import MATH_FONT, math_symbols_in_math_font, tex_glyphs_to_unicode, upright_tex_symbols
from core.formats.pdf.wrapped_lines import LIST_START, SENTENCE_END

LogFn = Callable[[str, str], None]
# progress(done, total)：整段 Word 翻译做完了多少（按 Word 各阶段的权重折算好，千分之一）。
ProgressFn = Callable[[int, int], None]
# Word 流程各阶段在整段里的份额：读取 / 翻译 / 写文件，与 api/surfaces/word.py 的
# phase_weights 相同（core 不引 api）。
_WORD_PHASE_WEIGHTS = (5, 80, 15)


def _word_run_fraction(phase_index: int, phase_total: int, done: int, total: int) -> float:
    """One Word-runner ProgressMsg (phase-local) as a share of the whole Word run."""
    weights = _WORD_PHASE_WEIGHTS if phase_total == len(_WORD_PHASE_WEIGHTS) else (1,) * max(1, phase_total)
    index = max(1, min(len(weights), phase_index))
    within = min(1.0, max(0.0, done / max(1, total)))
    return (sum(weights[: index - 1]) + weights[index - 1] * within) / sum(weights)

# 东亚文字用的字体。Windows 自带微软雅黑；macOS 的 Word/WPS 会自动替换成苹方。
EAST_ASIAN_FONT = "Microsoft YaHei"
# 繁体：微軟正黑體（Windows 自带，字形按台湾标准）；macOS 上同样会换成苹方。
EAST_ASIAN_TRADITIONAL_FONT = "Microsoft JhengHei"
# LaTeX 讲义里的数学符号（∨ ⊆ ∅ ∧ …）用的是 TeX 自己的字体：CMSY10、CMMI10、MSAM10 等。
# PDF 里嵌了它们的子集，转成 Word 后字体名还是 CMSY10，可用户电脑上一般没有，Word 换成
# 别的字体又缺这些字形，就显示成方框（反馈 #28，Mac 上的 Word）。Office 在 Windows 和
# macOS 上都带 Cambria Math，它有全部数学符号。译文里新写出来的符号见 core.pdf_word_symbols。
_TEX_MATH_FONT = TEX_MATH_FONT


class WordRouteStopped(Exception):
    pass


class _BatchCounts(TypedDict):
    retry_count: int
    rate_limit_reduction_count: int


@dataclass
class WordRouteResult:
    ok: bool
    output_path: str = ""
    error: str = ""
    stopped: bool = False
    issues: list[dict] = field(default_factory=list)
    word_result: dict = field(default_factory=dict)
    # 这一段的「记忆库」结果（TaskTermSession.finish），PDF 任务把几段合并后显示。
    terms: dict = field(default_factory=dict)
    # 这一段的批次重试（缩小重试 + 接口临时故障重发）和降速次数，算进 PDF 报告。
    retry_count: int = 0
    rate_limit_reduction_count: int = 0
    # pdf2docx 转坏了的页（从 1 数，按这一段的页序），见 core.pdf_word_guard。
    broken_pages: list[int] = field(default_factory=list)
    # 这一段送去翻译的请求全部失败（core/nothing_translated）：没拿到译文的段数和原因。
    nothing_translated: int = 0
    nothing_translated_reason: str = ""
    # 转出的 Word 里换成原文图的整行公式：{这一段第几页（从 1 数）: [原文上的范围（磅）]}，
    # 转回 PDF 后逐页检查时这几块的字不算（core.pdf_word_formulas.read_pictured_regions）。
    pictured: dict[int, list[tuple[float, float, float, float]]] = field(default_factory=dict)


def word_route_available() -> bool:
    """PDF 处理组件已一键安装，或连接了用户自己装的 pdf2docx。"""
    try:
        return _active_converter() is not None
    except Exception:  # noqa: BLE001 - missing or broken optional component
        return False


def _fix_rfonts(tag: str, font: str = EAST_ASIAN_FONT) -> str:
    tag = re.sub(r'w:(ascii|hAnsi|cs)="[A-Z]{6}\+([^"]+)"', r'w:\1="\2"', tag)
    tag = re.sub(r'w:(ascii|hAnsi|cs)="CIDFont\+F\d+"', r'w:\1="Arial"', tag)
    tag = re.sub(r'w:(ascii|hAnsi|cs)="([^"]+)"',
                 lambda m: f'w:{m.group(1)}="{MATH_FONT}"' if _TEX_MATH_FONT.fullmatch(m.group(2)) else m.group(0), tag)
    tag = re.sub(r'\s?w:eastAsiaTheme="[^"]*"', "", tag)
    tag = re.sub(r'\s?w:eastAsia="[^"]*"', "", tag)
    return tag.replace("<w:rFonts", f'<w:rFonts w:eastAsia="{font}"', 1)


def normalize_fonts_xml(xml: str, font: str = EAST_ASIAN_FONT) -> str:
    """Only <w:rFonts .../> tags are touched (w:lang also has a w:eastAsia attribute)."""
    return re.sub(r"<w:rFonts\b[^>]*/>", lambda m: _fix_rfonts(m.group(0), font), xml)


def loosen_row_heights_xml(xml: str) -> str:
    """pdf2docx 把表格行高定成「固定值」，正好装下原文那几行。中文换行位置不同、
    字形也高，固定行高会把多出来的一行裁掉；改成「最小值」，原文一样高，译文长了
    行跟着长。

    只用在页眉页脚上。正文的表格由 Word 流程在写入译文时逐行放开
    （core.word_layout_fixes.loosen_row_height）：没写译文的行不放开。pdf2docx 的固定
    行高常比 Word 排出来的内容矮一点，超出的部分被裁掉、不占地方；一律放开后，
    这些行（真值表一格里一列 T/F、每个各占一段）都被撑高，#28 的讲义英文原文没翻译
    就从 110 页变成 124 页。"""
    return re.sub(r'(<w:trHeight\b[^>]*?)w:hRule="exact"', r'\1w:hRule="atLeast"', xml)


_EAST_ASIAN_LOCALES = {"zh": "zh-CN", "zh-cn": "zh-CN", "zh-tw": "zh-TW", "zh-hant": "zh-TW", "zh-hk": "zh-HK", "ja": "ja-JP", "ko": "ko-KR"}


def east_asian_locale(target_lang: str | None) -> str:
    lang = str(target_lang or "").strip().lower().replace("_", "-")
    return _EAST_ASIAN_LOCALES.get(lang) or _EAST_ASIAN_LOCALES.get(lang.split("-")[0], "")


def set_default_east_asian_lang_xml(styles_xml: str, locale: str) -> str:
    """pdf2docx 把文档默认东亚语言写成 en-US，Word 就不按中文的断行规则排：句号、
    逗号会跑到行首。把默认东亚语言改成译文的语言。"""
    if not locale:
        return styles_xml
    match = re.search(r"<w:rPrDefault>\s*<w:rPr>(.*?)</w:rPr>", styles_xml, re.S)
    if not match:
        return styles_xml
    inner = match.group(1)
    if re.search(r"<w:lang\b", inner):
        if re.search(r'<w:lang\b[^>]*w:eastAsia="', inner):
            new_inner = re.sub(r'(<w:lang\b[^>]*?w:eastAsia=")[^"]*"', rf'\g<1>{locale}"', inner, count=1)
        else:
            new_inner = re.sub(r"<w:lang\b", f'<w:lang w:eastAsia="{locale}"', inner, count=1)
    else:
        new_inner = inner + f'<w:lang w:eastAsia="{locale}"/>'
    return styles_xml[: match.start(1)] + new_inner + styles_xml[match.end(1):]


def normalize_docx_fonts(path: Path, east_asian_lang: str = "") -> None:
    tmp = path.with_suffix(".fonts.docx")
    font = EAST_ASIAN_TRADITIONAL_FONT if east_asian_lang in ("zh-TW", "zh-HK") else EAST_ASIAN_FONT
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename in ("word/document.xml", "word/styles.xml") or (
                item.filename.startswith(("word/header", "word/footer")) and item.filename.endswith(".xml")
            ):
                text = normalize_fonts_xml(data.decode("utf-8"), font)
                if item.filename != "word/document.xml":
                    text = loosen_row_heights_xml(text)
                if item.filename == "word/styles.xml":
                    text = set_default_east_asian_lang_xml(text, east_asian_lang)
                data = text.encode("utf-8")
            zout.writestr(item, data)
    tmp.replace(path)


_SENTENCE_END = SENTENCE_END
_LIST_START = LIST_START


def _run_look(run) -> tuple:
    font = run.font
    return (bool(run.bold), bool(run.italic), font.size, font.name)


#: 一行里大多数字（按字数）用的字体、字号占到这么多，才算这一行的正文字体。
_MAIN_SHARE = 0.6


def _main_look(runs) -> tuple | None:
    """一行正文的字体：(字号, 字体, 整行粗体, 整行斜体)。字号、字体按字数取最多的那种，占到 _MAIN_SHARE 以上才算；
    行里夹着的粗体「定义 6.6.」、斜体的术语和公式字母不算，整行都是粗体（标题）、整行斜体的另算。"""
    counts: Counter = Counter()
    bold = italic = True
    for run in runs:
        letters = len(run.text.strip())
        if not letters:
            continue
        look = _run_look(run)
        counts[(look[2], look[3])] += letters
        bold, italic = bold and look[0], italic and look[1]
    if not counts:
        return None
    (size, name), letters = counts.most_common(1)[0]
    if letters < _MAIN_SHARE * sum(counts.values()):
        return None
    return (bold, italic, size, name)


def _plain_line(paragraph, *, numbered_ok: bool = False) -> bool:
    """A paragraph that is one wrapped line of text: no tabs, breaks, fields, pictures.

    numbered_ok: one tab right after a short number or bullet（「4<tab>正文」）is allowed.
    """
    from docx.oxml.ns import qn

    # 只看正文里的节点：段落属性里的 <w:tabs><w:tab/> 是制表位定义，不是制表符
    tags = [el.tag.rsplit("}", 1)[-1] for child in paragraph._p if child.tag != qn("w:pPr")
            for el in child.iter() if isinstance(el.tag, str)]
    if paragraph.text.strip() == "" or {"br", "drawing", "pict", "fldChar", "instrText",
                                        "footnoteReference", "endnoteReference"} & set(tags):
        return False
    tabs = tags.count("tab")
    if not tabs:
        return True
    return numbered_ok and tabs == 1 and len(paragraph.text.split("\t", 1)[0].strip()) <= 4


def _runs_after_number(paragraph) -> list:
    """「4<tab>正文」这种带编号的行，只比较编号后面的正文字体。"""
    from docx.oxml.ns import qn

    runs = list(paragraph.runs)
    for index, run in enumerate(runs):
        if run._r.find(qn("w:tab")) is not None:
            return runs[index:]
    return runs


def _hyphen_broken(first, second) -> bool:
    """前一行以断词的连字符结尾（「For ex-」），后一行接小写字母（「ample, …」）：一个词被拆在两行，
    一定是同一段。讲义第 48 页这两行之间隔着公式的斜体字母，字体不全一样，以前不并，两半各译一次，
    译文出现两个「例如」。"""
    return bool(re.search(r"[^\W\d_]-$", first.text.rstrip())) and second.text.strip()[:1].islower()


def paragraph_continues(first, second) -> bool:
    """后一段是不是前一段折下来的（core.pdf_word_box_lines 也用）。"""
    return _continues(first, second)


def _continues(first, second) -> bool:
    a, b = first.text.rstrip(), second.text.strip()
    if not a or not b or a.endswith(_SENTENCE_END) or _LIST_START.match(b):
        return False
    if not (_plain_line(first, numbered_ok=True) and _plain_line(second)):
        return False
    looks_a = {_run_look(r) for r in _runs_after_number(first) if r.text.strip()}
    looks_b = {_run_look(r) for r in second.runs if r.text.strip()}
    main_a, main_b = _main_look(_runs_after_number(first)), _main_look(second.runs)
    if first.alignment == 3 and main_a is not None and main_a == main_b:
        # 原文排满的正文行（两端对齐，core.pdf_word_full_lines 对照原 PDF 认的）夹着公式斜体字母、斜体术语：
        # 按大多数字的字体比（讲义第 59 页定义 6.6 五行以前是五段，逐行翻译）。没排满的短行（表格里一行
        # 一条的「j. A」「k. B」）照旧要整行字体一样
        looks_a = {main_a}
    elif len(looks_a) != 1 or looks_a != looks_b:
        # 断词的两半：接口处前后两个字字体一样就行（行里别处可以有公式的斜体字母）
        texts_a = [r for r in first.runs if r.text.strip()]
        texts_b = [r for r in second.runs if r.text.strip()]
        if not (_hyphen_broken(first, second) and texts_a and texts_b
                and _run_look(texts_a[-1]) == _run_look(texts_b[0])):
            return False
        looks_a = {_run_look(texts_a[-1])}
    # 后一行离前一行太远（隔了一段空白）就是另一段
    gap = second.paragraph_format.space_before
    size = next(iter(looks_a))[2]
    return gap is None or size is None or gap <= size * 1.2


def _keep_line_pitch(first, second) -> None:
    """并成一段后行距照原文：pdf2docx 每行一段时，行距是固定的字高、行与行的空当记在下一段的段前距里；
    并起来只剩前一段的行距，几行字挤在一起（讲义第 59 页定义 6.6）。行距改成「下一行的行距 + 段前距」，
    第一行多出来的高度从段前距里扣掉，第一行的位置不变。"""
    from docx.oxml.ns import qn

    spacings = [p._p.find(f"{qn('w:pPr')}/{qn('w:spacing')}") for p in (first, second)]
    if any(s is None or s.get(qn("w:lineRule")) != "exact" for s in spacings):
        return
    try:
        line = float(spacings[0].get(qn("w:line")) or 0)
        before = float(spacings[0].get(qn("w:before")) or 0)
        pitch = float(spacings[1].get(qn("w:line")) or 0) + float(spacings[1].get(qn("w:before")) or 0)
    except ValueError:
        return
    if line <= 0 or pitch <= line:
        return
    spacings[0].set(qn("w:line"), str(round(pitch)))
    spacings[0].set(qn("w:before"), str(round(max(0.0, before - (pitch - line)))))


def _keep_space_after(first, second) -> None:
    """并成一段后，段后距用原来最后一行（second）的：pdf2docx 把段落和下面表格之间的空当记在最后一行的
    段后距里。只留第一行的段后距（多半是 0），下面的表格就顶上来，整页后面的字都往上错（讲义第 48 页图 12
    的方框上移约 20 磅，下面图 13、14 的 A、B 跑到灰框上沿，图注压到图上：图是按页面摆的，不跟着走）。"""
    from docx.oxml.ns import qn

    after = None
    spacing = second._p.find(f"{qn('w:pPr')}/{qn('w:spacing')}")
    if spacing is not None:
        after = spacing.get(qn("w:after"))
    target = first._p.find(f"{qn('w:pPr')}/{qn('w:spacing')}")
    if target is None:
        if after is None:
            return
        target = first._p.get_or_add_pPr().get_or_add_spacing()
    if after is None:
        target.attrib.pop(qn("w:after"), None)
    else:
        target.set(qn("w:after"), after)


def _merge_paragraph_pairs(paragraphs) -> int:
    merged = 0
    pitched: list = []
    items = list(paragraphs)
    i = 0
    while i < len(items) - 1:
        first, second = items[i], items[i + 1]
        if first._p.getnext() is not second._p or not _continues(first, second):
            i += 1
            continue
        # 中文行尾、断词的连字符后面不加空格（「ex-」「ample」接成「ex-ample」，连字符留着：分不清是断词
        # 还是本来就带连字符的词，如 well-known）
        joiner = "" if re.search(r"[\u3000-\u9fff]$", first.text.rstrip()) or _hyphen_broken(first, second) else " "
        if first.runs:
            first.runs[-1].text = first.runs[-1].text.rstrip() + joiner
        if all(first._p is not done for done in pitched):
            # 只按头两行定一次：后面几行的段前距里可能带着框底的留白
            _keep_line_pitch(first, second)
            pitched.append(first._p)
        for run in list(second.runs):
            first._p.append(run._r)
        _keep_space_after(first, second)
        # 标题：整段粗体或字大。看整段大多数字的字体，粗体开头的「定义 6.6.」不算标题
        look = _main_look(first.runs) or (_run_look(first.runs[0]) if first.runs else (False, False, None, None))
        heading = look[0] or (look[2] is not None and look[2].pt >= 12)
        if heading and second.alignment != first.alignment and 1 in (first.alignment, second.alignment):
            first.alignment = 1  # 标题：pdf2docx 用缩进模拟的居中，合并后改成真正居中
            first.paragraph_format.left_indent = None
            first.paragraph_format.first_line_indent = None
        elif not heading and first.alignment == 1 and second.alignment not in (None, 1):
            # 两端对齐的正文：排满的行 pdf2docx 标成居中，只有最后一行靠左。并成一段后照原文两端对齐，
            # 不然译文每段居中、左边参差（讲义第 59、60、66 页的框）。每行都居中的（真居中的图注）不动
            first.alignment = 3
        second._p.getparent().remove(second._p)
        items.pop(i + 1)
        merged += 1
    return merged


def _join_soft_breaks(paragraph) -> int:
    """段落里的换行符（w:br）多是 PDF 原来的折行位置：前面是没说完的半句（有字母、
    没有句末标点），后面还有字，就换成空格，让 Word 按译文重新折行。分页符、
    只有符号的那种对齐用换行（如一列「-」）保留。"""
    joined = 0
    from docx.oxml.ns import qn

    for br in list(paragraph._p.iter(qn("w:br"))):
        if br.get(qn("w:type")) not in (None, "textWrapping"):
            continue
        before, after = [], []
        seen = False
        for node in paragraph._p.iter(qn("w:t"), qn("w:br")):
            if node is br:
                seen = True
                continue
            if node.tag == qn("w:br"):
                if seen:
                    break
                before.clear()
                continue
            (after if seen else before).append(node.text or "")
        raw_head, raw_tail = "".join(before), "".join(after)
        head, tail = raw_head.rstrip(), raw_tail.strip()
        if not tail or not head or not re.search(r"[^\W\d_]", head) or head.endswith(_SENTENCE_END):
            continue
        run = br.getparent()
        t = run.makeelement(qn("w:t"), {})
        # 折行前后本来就带空格（pdf2docx 常见）时不再加，免得原文里出现两个空格
        t.text = "" if raw_head[-1:].isspace() or raw_tail[:1].isspace() else " "
        t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        run.replace(br, t)
        joined += 1
    return joined


def _join_wrapped_tabs(paragraph) -> int:
    """pdf2docx 把列表项的折行（第二行和第一行的正文对齐、比「•」靠右）写成一个制表符：
    「…si elle<tab>est prévue au programme.」。一句话被切成两截，Word 按译文重排时制表符
    把后半截推到奇怪的位置，模型也会把后半截当成另一句（本机实测这里译出了一个俄文词）。
    前面是没说完的半句、后面接小写字母的，换成空格；「名称<tab>数值」这类对齐用的照旧保留。
    以「•」开头的段落改用悬挂缩进，折行仍然和第一行的正文对齐。"""
    from docx.oxml.ns import qn

    joined = 0
    # 连着的几个制表符算一处：悬挂缩进的编号列表，折下来的一行缩进两档，pdf2docx 写成「into<tab><tab>
    # intermediate」（反馈 #34 第 9 页）
    groups: list[list] = []
    previous = None
    for node in paragraph._p.iter(qn("w:t"), qn("w:tab"), qn("w:br")):
        is_tab = node.tag == qn("w:tab") and node.getparent() is not None and node.getparent().tag == qn("w:r")
        if is_tab and previous is not None and previous.tag == qn("w:tab") and groups and groups[-1][-1] is previous:
            groups[-1].append(node)
        elif is_tab:
            groups.append([node])
        if node.tag != qn("w:t") or node.text:
            previous = node
    for tabs in groups:
        before, after = [], []
        seen = False
        for node in paragraph._p.iter(qn("w:t"), qn("w:tab"), qn("w:br")):
            if node in tabs:
                seen = True
                continue
            if node.tag != qn("w:t"):
                if seen:
                    break
                before.clear()
                continue
            (after if seen else before).append(node.text or "")
        raw_head, raw_tail = "".join(before), "".join(after)
        head, tail = raw_head.rstrip(), raw_tail.lstrip()
        # 断词的连字符后面（「ab-<tab><tab>sent.」「Work-<tab>shop」）也接上，不再加空格
        hyphen = re.search(r"[^\W\d_]-$", head) is not None
        if (not hyphen and not re.search(r"[^\W\d_],?$", head)) or not tail[:1].isalpha() or not tail[:1].islower():
            continue
        run = tabs[0].getparent()
        t = run.makeelement(qn("w:t"), {})
        t.text = "" if hyphen or raw_head[-1:].isspace() or raw_tail[:1].isspace() else " "
        t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        run.replace(tabs[0], t)
        for extra in tabs[1:]:
            extra.getparent().remove(extra)
        joined += 1
    if joined and _BULLET_START.match(paragraph.text):
        _hang_after_bullet(paragraph)
    return joined


def _hang_after_bullet(paragraph) -> None:
    """「•」段落：段落里唯一的制表位就是原来折行的位置，改成悬挂缩进到那里。"""
    from docx.oxml.ns import qn

    p_pr = paragraph._p.pPr
    if p_pr is None:
        return
    stops = [tab for tab in p_pr.iter(qn("w:tab")) if tab.get(qn("w:val")) not in ("clear", "bar")]
    ind = p_pr.find(qn("w:ind"))
    if len(stops) != 1 or ind is None or ind.get(qn("w:hanging")):
        return
    try:
        position = int(stops[0].get(qn("w:pos")))
        left = int(ind.get(qn("w:left")) or ind.get(qn("w:start")) or 0)
        first_line = int(ind.get(qn("w:firstLine")) or 0)
    except (TypeError, ValueError):
        return
    if first_line or position <= left:
        return
    ind.set(qn("w:left"), str(position))
    ind.set(qn("w:hanging"), str(position - left))
    for name in ("w:start", "w:firstLine"):
        if ind.get(qn(name)) is not None:
            del ind.attrib[qn(name)]


# 列表项开头的符号。只认不会出现在正文中间的那几个：「-」「–」也常用作连字符、破折号。
_BULLET_CHARS = "•▪●◦■○‣⁃\uf0b7\uf0a7\uf0d8\uf076"
_BULLET_START = re.compile(f"^\\s*[{_BULLET_CHARS}]")
# 拆列表项时还认「-」「–」开头的：后面跟两个以上空格或制表符（Word 列表转成 PDF 后常见的
# 「-          Décision…」）。正文里的连字符、破折号后面最多一个空格，不会被当成列表符号。
_ITEM_MARK = f"(?:[{_BULLET_CHARS}]|[-–](?:\\s{{2,}}|\\t))"
_ITEM_START = re.compile(f"^\\s*{_ITEM_MARK}")
# 同一段里一句话结束、紧接着另一个列表符号：「…programme validé.• Enregistrement…」
_GLUED_BULLET = re.compile(f"(?<=[.!?;:。！？；：])\\s*(?={_ITEM_MARK})")


def _is_line_break(element) -> bool:
    """普通的换行（w:br 不带 type，或 type=textWrapping，也没有绕排图片用的 clear）。"""
    from docx.oxml.ns import qn

    return (element.tag == qn("w:br") and element.get(qn("w:type")) in (None, "textWrapping")
            and not element.get(qn("w:clear")))


def _split_run_at(run, offset: int):
    """把 run 在第 offset 个字处切成两个格式相同的 run，返回后一个。"""
    import copy

    from docx.oxml.ns import qn

    clone = copy.deepcopy(run)
    text_nodes = run.findall(qn("w:t"))
    clone_nodes = clone.findall(qn("w:t"))
    head_text = "".join(node.text or "" for node in text_nodes)
    for node in text_nodes[1:]:
        run.remove(node)
    for node in clone_nodes[1:]:
        clone.remove(node)
    for node, text in ((text_nodes[0], head_text[:offset].rstrip()), (clone_nodes[0], head_text[offset:])):
        node.text = text
        node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    run.addnext(clone)
    return clone


def _split_glued_bullets_in(paragraph) -> int:
    """一段里装着好几条列表项时，每条拆成单独一段。两种来路：

    - pdf2docx 把相邻两条「•」（PDF 里各占一行、各是一块）合进了同一段，Word 里接着排成
      「…programme validé.• Enregistrement…」。只输出译文时这一格行数就和译文对不上
      （模型会把两条拆回两行）。
    - pdf2docx 把一块里的几行写成一段、行间用换行（w:br）隔开，可一行快排满整行宽时它当成
      句中折行，不加换行：「…du terrain ; -          Plan d’exécution… ; -          Rapport…」，
      三条挤成一行（DAT 土方许可资料清单）。

    前一条以句末标点结束、或刚换过行、或整段本来就是列表项，后一条以列表符号开头的，
    拆开；拆开处的换行随之去掉。每条单独成段，送翻和写回都按段走，条目之间的分隔不再
    靠模型照抄换行符。"""
    import copy

    from docx.oxml.ns import qn

    runs = [child for child in paragraph._p if child.tag == qn("w:r")]
    if len(runs) != len(paragraph._p.findall(f".//{qn('w:r')}")):
        return 0  # 超链接、域里的 run 不动
    # 只有纯文字的 run 和只装着普通换行的 run 才拆，图片、制表符、分页符不跟着搬家
    def plain(run) -> bool:
        tags = {el.tag for el in run if el.tag != qn("w:rPr")}
        return tags <= {qn("w:t")} or (tags == {qn("w:br")} and all(map(_is_line_break, run.findall(qn("w:br")))))

    if not all(map(plain, runs)):
        return 0
    # 一个 run 里就粘着两条的，先在列表符号前把 run 切开
    for run in list(runs):
        text = "".join(node.text or "" for node in run.findall(qn("w:t")))
        if run.find(qn("w:br")) is not None:
            continue
        cuts = [match.end() for match in _GLUED_BULLET.finditer(text) if match.end() < len(text)]
        for offset in reversed(cuts):
            if text[:offset].strip():
                _split_run_at(run, offset)
    runs = [child for child in paragraph._p if child.tag == qn("w:r")]
    starts: list[int] = []
    breaks_to_drop: list = []
    head = ""
    after_break = None  # 紧挨在前面的那个换行 run
    for index, run in enumerate(runs):
        if run.find(qn("w:br")) is not None:
            after_break = run
            head += "\n"
            continue
        text = "".join(node.text or "" for node in run.findall(qn("w:t")))
        if index and head.strip() and _ITEM_START.match(text) and (
            after_break is not None or head.rstrip().endswith(_SENTENCE_END) or _ITEM_START.match(head)
        ):
            starts.append(index)
            if after_break is not None:
                breaks_to_drop.append(after_break)
        if text:
            after_break = None
        head += text
    if not starts:
        return 0
    bounds = [0, *starts, len(runs)]
    anchor = paragraph._p
    p_pr = anchor.pPr
    for begin, end in zip(bounds[1:-1], bounds[2:]):
        piece = anchor.makeelement(qn("w:p"), {})
        if p_pr is not None:
            piece.append(copy.deepcopy(p_pr))
        for run in runs[begin:end]:
            piece.append(run)
        anchor.addnext(piece)
        anchor = piece
    for run in breaks_to_drop:
        run.getparent().remove(run)
    pieces = [paragraph._p]
    node = paragraph._p
    for _ in starts:
        node = node.getnext()
        pieces.append(node)
    # 分节符只能留在最后一段上；段前距只给第一段、段后距只给最后一段
    for index, piece in enumerate(pieces):
        piece_pr = piece.pPr
        if piece_pr is None:
            continue
        if index < len(pieces) - 1:
            for sect in piece_pr.findall(qn("w:sectPr")):
                piece_pr.remove(sect)
        spacing = piece_pr.find(qn("w:spacing"))
        if spacing is not None:
            if index > 0:
                spacing.set(qn("w:before"), "0")
            if index < len(pieces) - 1:
                spacing.set(qn("w:after"), "0")
            for name in ("w:beforeAutospacing", "w:afterAutospacing", "w:beforeLines", "w:afterLines"):
                if spacing.get(qn(name)) is not None:
                    del spacing.attrib[qn(name)]
    return len(starts)


def split_glued_bullets(path: Path) -> int:
    from docx import Document

    doc = Document(str(path))
    count = sum(_split_glued_bullets_in(p) for p in list(doc.paragraphs))
    for table in _all_tables(doc.tables):
        for row in table.rows:
            for cell in row.cells:
                count += sum(_split_glued_bullets_in(p) for p in list(cell.paragraphs))
    if count:
        doc.save(str(path))
    return count


# 页脚：pdf2docx 不生成页眉页脚，PDF 每页底部的页脚是正文里的最后一行（常是一行表格），
# 前面垫一个固定行高的空段把它顶到页底。译文只要比原文高一点，垫高的空段加页脚就挤到
# 下一页，一页变两页（本机实测 3 页变 6 页）。
_FOOTER_MAX_CHARS = 200


def _has_visible_content(element) -> bool:
    from docx.oxml.ns import qn

    if "".join(node.text or "" for node in element.iter(qn("w:t"))).strip():
        return True
    return any(True for _ in element.iter(qn("w:drawing"), qn("w:pict"), qn("w:object")))


def _section_blocks(body) -> list[tuple[list, object]]:
    """正文按节切开：[(这一节的元素, 这一节的 sectPr)]。"""
    from docx.oxml.ns import qn

    blocks: list[tuple[list, object]] = []
    current: list = []
    for child in body:
        if child.tag == qn("w:sectPr"):
            blocks.append((current, child))
            current = []
            continue
        current.append(child)
        p_pr = child.find(qn("w:pPr")) if child.tag == qn("w:p") else None
        sect = p_pr.find(qn("w:sectPr")) if p_pr is not None else None
        if sect is not None:
            blocks.append((current, sect))
            current = []
    return blocks


def _trailing_footer(children: list):
    """这一节末尾的页脚：最后一个有内容的元素（短短一段，或一两行的小表格），后面只剩空段。
    返回 (页脚元素, 前面垫高用的空段或 None)。"""
    from docx.oxml.ns import qn

    for index in range(len(children) - 1, -1, -1):
        element = children[index]
        if not _has_visible_content(element):
            if element.tag != qn("w:p"):
                return None
            continue
        if any(True for _ in element.iter(qn("w:drawing"), qn("w:pict"), qn("w:object"))):
            return None
        if element.tag == qn("w:tbl"):
            if len(element.findall(qn("w:tr"))) > 2 or element.find(f".//{qn('w:tbl')}") is not None:
                return None
        elif element.tag != qn("w:p"):
            return None
        if len("".join(node.text or "" for node in element.iter(qn("w:t")))) > _FOOTER_MAX_CHARS:
            return None
        spacer = children[index - 1] if index else None
        if spacer is not None and not _is_exact_spacer(spacer):
            spacer = None
        return element, spacer
    return None


def _is_exact_spacer(element) -> bool:
    from docx.oxml.ns import qn

    if element.tag != qn("w:p") or _has_visible_content(element):
        return False
    p_pr = element.find(qn("w:pPr"))
    if p_pr is None or p_pr.find(qn("w:sectPr")) is not None:
        return False
    spacing = p_pr.find(qn("w:spacing"))
    return spacing is not None and spacing.get(qn("w:lineRule")) == "exact"


def _footer_key(element) -> str:
    """同一句页脚在各页只差页码：去掉数字、空白和大小写再比。"""
    from docx.oxml.ns import qn

    text = "".join(node.text or "" for node in element.iter(qn("w:t")))
    return re.sub(r"[\d\s]+", "", text).casefold()


def _tiny_paragraph(parent):
    """页脚以表格结尾时 Word 要求后面再有一段；给它最小的行高，免得把页脚顶高。"""
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    return parse_xml(
        f'<w:p {nsdecls("w")}><w:pPr><w:spacing w:before="0" w:after="0" w:line="20" w:lineRule="exact"/>'
        '<w:rPr><w:sz w:val="2"/></w:rPr></w:pPr></w:p>'
    )


def _shrink_paragraph(paragraph) -> None:
    """只剩段落标记的空段：行高压到最小，不再占一行。"""
    from docx.oxml.ns import qn

    p_pr = paragraph.find(qn("w:pPr"))
    if p_pr is None:
        p_pr = paragraph.makeelement(qn("w:pPr"), {})
        paragraph.insert(0, p_pr)
    spacing = p_pr.find(qn("w:spacing"))
    if spacing is None:
        spacing = p_pr.makeelement(qn("w:spacing"), {})
        # w:spacing 在 pPr 里要排在分节符、段落标记格式之前
        anchor = next((child for child in p_pr if child.tag in (qn("w:ind"), qn("w:jc"), qn("w:rPr"), qn("w:sectPr"))), None)
        if anchor is not None:
            anchor.addprevious(spacing)
        else:
            p_pr.append(spacing)
    for name, value in (("w:before", "0"), ("w:after", "0"), ("w:line", "20"), ("w:lineRule", "exact")):
        spacing.set(qn(name), value)
    for name in ("w:beforeLines", "w:afterLines", "w:beforeAutospacing", "w:afterAutospacing"):
        if spacing.get(qn(name)) is not None:
            del spacing.attrib[qn(name)]


def _drop_space_before(paragraph) -> None:
    """挪进页脚的那段去掉段前距。pdf2docx 用段前距把页码垫到页底（反馈 #28 的讲义一页
    垫了 140 磅）；进了页脚，这段空白算在页脚的高度里，Word 把页脚区往上撑，正文能用的
    地方就少了，每页最后几行挤到下一页（本机 Word 实测：数学样本 6 页变 7 页，代码样本
    5 页变 7 页）。页脚的底边由页脚距离定，不用再垫。"""
    from docx.oxml.ns import qn

    spacing = paragraph.find(f"{qn('w:pPr')}/{qn('w:spacing')}")
    if spacing is None:
        return
    for name in ("w:before", "w:beforeLines", "w:beforeAutospacing"):
        if spacing.get(qn(name)) is not None:
            del spacing.attrib[qn(name)]


def _trim_section_tail(children: list, body) -> None:
    """页脚挪走以后，这一节末尾只剩几个空段（pdf2docx 用来占位、或带着分节符）。页面
    排满时它们会单独挤到下一页（本机实测第 2 页多出一张只有页脚的空白页）。带分节符的
    那段把分节符交给最后一段正文；最后是表格时留一个压到最小的空段（表格后面必须有段落）。"""
    from docx.oxml.ns import qn

    last = max((index for index, child in enumerate(children) if _has_visible_content(child)), default=-1)
    if last < 0:
        return
    tail = [child for child in children[last + 1:] if child.tag == qn("w:p")]
    if not tail:
        return
    content = children[last]
    sect = None
    for paragraph in tail:
        p_pr = paragraph.find(qn("w:pPr"))
        found = p_pr.find(qn("w:sectPr")) if p_pr is not None else None
        if found is not None:
            sect = (paragraph, found)
    keep = None
    if content.tag == qn("w:p") and sect is not None:
        p_pr = content.find(qn("w:pPr"))
        if p_pr is None:
            p_pr = content.makeelement(qn("w:pPr"), {})
            content.insert(0, p_pr)
        if p_pr.find(qn("w:sectPr")) is None:
            change = p_pr.find(qn("w:pPrChange"))
            if change is not None:
                change.addprevious(sect[1])
            else:
                p_pr.append(sect[1])
    elif content.tag == qn("w:tbl"):
        keep = sect[0] if sect is not None else tail[-1]
    elif sect is not None:
        keep = sect[0]
    for paragraph in tail:
        if paragraph is keep:
            _shrink_paragraph(paragraph)
        elif paragraph.getparent() is body:
            body.remove(paragraph)


def move_running_footers(path: Path) -> int:
    """每页底部同一句页脚（各页只差页码）挪进这一页（一节）的页脚里，前面垫高的空段去掉。
    页脚放在页脚区，正文长短不再把它挤到下一页。只有一页有、或各页不一样的不动。"""
    from docx import Document
    from docx.oxml.ns import qn

    doc = Document(str(path))
    body = doc.element.body
    blocks = _section_blocks(body)
    found = [_trailing_footer(children) for children, _sect in blocks]
    keys = Counter(_footer_key(item[0]) for item in found if item)
    if not any(item and keys[_footer_key(item[0])] >= 2 for item in found):
        return 0
    sections = {id(section._sectPr): section for section in doc.sections}
    if any(sect.find(qn("w:titlePg")) is not None or sect.find(qn("w:footerReference")) is not None
           for _children, sect in blocks):
        return 0  # 已经有页脚、或首页另设页脚的不碰
    moved = 0
    for (children, sect), item in zip(blocks, found):
        section = sections.get(id(sect))
        if section is None:
            continue
        footer = section.footer
        # 每节都给一个自己的页脚：没挪页脚的那一节也要有（空的），否则 Word 让它沿用上一节的
        footer.is_linked_to_previous = False
        ftr = footer._element
        if not item or keys[_footer_key(item[0])] < 2:
            continue
        element, spacer = item
        for child in list(ftr):
            ftr.remove(child)
        ftr.append(element)
        if element.tag == qn("w:tbl"):
            ftr.append(_tiny_paragraph(ftr))
        else:
            _drop_space_before(element)
        if spacer is not None and spacer.getparent() is body:
            body.remove(spacer)
        _trim_section_tail([child for child in children if child.getparent() is body], body)
        # 页脚放回原来的高度：页脚到页底的距离用原来的下边距（pdf2docx 写的 720 偏高，
        # 页脚区一高，正文就少几行）。
        margins = sect.find(qn("w:pgMar"))
        if margins is not None and margins.get(qn("w:bottom")) and margins.get(qn("w:footer")):
            try:
                bottom = int(margins.get(qn("w:bottom")))
                if int(margins.get(qn("w:footer"))) > bottom:
                    margins.set(qn("w:footer"), str(max(bottom, 0)))
            except ValueError:
                pass
        moved += 1
    doc.save(str(path))
    return moved


# 相邻两段文字之间补空格的条件：前一段以西文字母、数字或句读结尾，后一段以西文字母、
# 数字或左括号、左引号开头。中日韩文字不在里面，不会被插进空格。
_SPACE_BEFORE = re.compile(r"[A-Za-z0-9.,;:!?)\]’'\"”%]$")
_SPACE_AFTER = re.compile(r"^[A-Za-z0-9(\[“‘\"]")
_TOKEN_END = re.compile(r"[\w’'-]+$")
_TOKEN_START = re.compile(r"^[\w’'-]+")


def pdf_words(pdf_path: Path) -> set[str]:
    """PDF 里的词（PyMuPDF 按字距判断词界，不依赖空格字符）：用来认出被拆成两段的同一个词。"""
    try:
        from core.formats.pdf.pdf_component import require_fitz

        fitz = require_fitz()

        with fitz.open(pdf_path) as doc:
            return {match.group(0) for page in doc for word in page.get_text("words")
                    for match in [_TOKEN_START.search(word[4].strip("([“‘\"")) ] if match}
    except Exception:  # noqa: BLE001 - without the word list we only add spaces where both sides are words
        return set()


def _restore_spaces_in(paragraph, words: set[str]) -> int:
    """pdf2docx 会丢掉只有空格的文字片段。不少 PDF（LaTeX、troff 排的论文）词和词之间
    的空格是单独一段，转出来就成了「shell’ssyntax」「Anumber」，读着别扭，翻译也容易
    失败。同一段里前后两段文字直接相接、两边都是西文时补回一个空格；换行、制表符、
    上下标（脚注号）两侧不补；两段拼起来正好是 PDF 里的一个词（「ev」+「al」）也不补。"""
    from docx.oxml.ns import qn

    added = 0
    weight: dict[bytes, int] = {}
    for t in paragraph._p.iter(qn("w:t")):
        key = _run_look_xml(t.getparent())
        weight[key] = weight.get(key, 0) + len(t.text or "")
    base = max(weight, key=weight.get) if weight else b""
    prev = None  # 上一个 w:t
    for node in paragraph._p.iter(qn("w:t"), qn("w:br"), qn("w:tab"), qn("w:cr")):
        if node.tag != qn("w:t"):
            prev = None
            continue
        text = node.text or ""
        if not text:
            continue
        run = node.getparent()
        rpr = run.find(qn("w:rPr")) if run is not None else None
        script = rpr is not None and rpr.find(qn("w:vertAlign")) is not None
        if (prev is not None and not script and prev.getparent() is not run
                and _SPACE_BEFORE.search(prev.text or "") and _SPACE_AFTER.match(text)
                and not _split_word(prev.text or "", text, words)):
            # 两段格式不同时，空格补在段落主体格式那一侧，免得落进加粗、链接这类格式
            # 标记里（译文里成了「<g1> STOP</g1>」）。
            target = node
            if _run_look_xml(run) != _run_look_xml(prev.getparent()) and _run_look_xml(prev.getparent()) == base:
                target = prev
            if target is node:
                node.text = " " + text
            else:
                prev.text = (prev.text or "") + " "
            target.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            added += 1
        prev = None if script else node
    return added


def _run_look_xml(run) -> bytes:
    from docx.oxml.ns import qn
    from lxml import etree

    rpr = run.find(qn("w:rPr")) if run is not None else None
    return b"" if rpr is None else etree.tostring(rpr)


def _split_word(before: str, after: str, words: set[str]) -> bool:
    left, right = _TOKEN_END.search(before), _TOKEN_START.match(after)
    return bool(left and right and left.group(0) + right.group(0) in words)


def restore_word_spaces(path: Path, words: set[str] | None = None) -> int:
    """words: 源 PDF 的词表（pdf_words），拼起来是一个词的两段不补空格。"""
    from docx import Document

    words = words or set()
    doc = Document(str(path))
    count = sum(_restore_spaces_in(p, words) for p in doc.paragraphs)
    for table in _all_tables(doc.tables):
        for row in table.rows:
            for cell in row.cells:
                count += sum(_restore_spaces_in(p, words) for p in cell.paragraphs)
    if count:
        doc.save(str(path))
    return count


def merge_wrapped_lines(path: Path) -> int:
    """pdf2docx 有时把同一段的几行（多见于标题、图注、居中的作者单位）拆成几个段落。
    按段翻译时每一行都成了半句话，译文出现「……」。相邻两段字体完全相同、前一段
    没以句末标点结束、后一段不是列表项、中间没有空行，就并成一段。"""
    from docx import Document

    doc = Document(str(path))
    # 换行后缩进另起的段先拆开，免得下面把换行当成折行、两段并成一句（core.pdf_word_paragraph_breaks）
    count = sum(split_at_indented_breaks(p._p) for p in list(doc.paragraphs))
    count += _merge_paragraph_pairs(doc.paragraphs)
    count += sum(_join_soft_breaks(p) + _join_wrapped_tabs(p) for p in doc.paragraphs)
    for table in _all_tables(doc.tables):
        for row in table.rows:
            for cell in row.cells:
                count += sum(split_at_indented_breaks(p._p) for p in list(cell.paragraphs))
                count += _merge_paragraph_pairs(cell.paragraphs)
                count += sum(_join_soft_breaks(p) + _join_wrapped_tabs(p) for p in cell.paragraphs)
    if count:
        doc.save(str(path))
    return count


def _grid_widths(tbl, columns: int) -> list[int] | None:
    """按格子宽度（tcW）推出每一列的宽度；推不全返回 None。

    先取只占一列的格子；跨几列的格子（gridSpan）若只差一列没定，用它的宽度减去已定的列；
    整格都没定的，在那一格里平分。"""
    from docx.oxml.ns import qn

    known: list[int | None] = [None] * columns
    spans: list[tuple[int, int, int]] = []  # (起始列, 占几列, 宽度)
    for tr in tbl.findall(qn("w:tr")):
        before = tr.find(f"{qn('w:trPr')}/{qn('w:gridBefore')}")
        col = int(before.get(qn("w:val"), "0")) if before is not None else 0
        for tc in tr.findall(qn("w:tc")):
            tc_pr = tc.find(qn("w:tcPr"))
            span_el = tc_pr.find(qn("w:gridSpan")) if tc_pr is not None else None
            span = int(span_el.get(qn("w:val"), "1")) if span_el is not None else 1
            width_el = tc_pr.find(qn("w:tcW")) if tc_pr is not None else None
            if (width_el is not None and width_el.get(qn("w:type")) == "dxa"
                    and col + span <= columns):
                try:
                    width = int(float(width_el.get(qn("w:w"), "0")))
                except ValueError:
                    width = 0
                if width > 0:
                    if span == 1:
                        if known[col] is None:
                            known[col] = width
                    else:
                        spans.append((col, span, width))
            col += span
    changed = True
    while changed and None in known:
        changed = False
        for start, span, width in spans:
            missing = [index for index in range(start, start + span) if known[index] is None]
            if len(missing) == 1:
                rest = width - sum(known[index] or 0 for index in range(start, start + span))
                if rest > 0:
                    known[missing[0]] = rest
                    changed = True
    # 只出现在跨列格子里的列（表单里「2 列 + 4 列 + 3 列」拼成一行）：在那一格里平分。
    for start, span, width in spans:
        columns_in_span = range(start, start + span)
        if all(known[index] is None for index in columns_in_span):
            for index in columns_in_span:
                known[index] = width // span
    widths = [width for width in known if width is not None]
    return widths if len(widths) == columns else None


def sync_table_grids(path: Path) -> int:
    """pdf2docx 只给每个格子写了宽度（tcW），表格的列宽定义（tblGrid）却是 python-docx
    默认的等宽列。Microsoft Word 按格子宽度排，看不出问题；WPS、LibreOffice、网盘预览
    按列宽定义排，审核清单这类「窄序号 + 宽正文 + 两个勾选框」的表格，正文列被挤成
    四分之一宽，字一个一个竖着排。按格子宽度把列宽定义改对，返回改了几张表。"""
    from docx import Document
    from docx.oxml.ns import qn

    doc = Document(str(path))
    count = 0
    for table in _all_tables(doc.tables):
        tbl = table._tbl
        grid_cols = tbl.findall(f"{qn('w:tblGrid')}/{qn('w:gridCol')}")
        if not grid_cols:
            continue
        widths = _grid_widths(tbl, len(grid_cols))
        if widths is None:
            continue
        current = [grid_col.get(qn("w:w")) for grid_col in grid_cols]
        if current == [str(width) for width in widths]:
            continue
        for grid_col, width in zip(grid_cols, widths):
            grid_col.set(qn("w:w"), str(width))
        count += 1
    if count:
        doc.save(str(path))
    return count


def _all_tables(tables):
    for table in tables:
        yield table
        for row in table.rows:
            for cell in row.cells:
                yield from _all_tables(cell.tables)


def _active_converter() -> tuple[str, Path] | None:
    from core.formats.pdf.pdf_component import active_converter

    return active_converter()


def _conversion_timeout(pdf_path: Path) -> float:
    """pdf2docx 一页大约一秒；按页数给足时间，卡死的转换也不会一直挂着。"""
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(str(pdf_path))
        try:
            pages = len(doc)
        finally:
            doc.close()
    except Exception:  # noqa: BLE001 - unreadable PDF: let the converter report it
        pages = 0
    return float(max(300, 30 * pages))


def _pdf_page_count(pdf_path: Path) -> int:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        return len(doc)
    finally:
        doc.close()


def _tex_glyphs(docx_path: Path, _pdf_path: Path) -> int:
    """TeX 大号运算符、黑板粗体的字符换成 Unicode（P → ∑）；要在 normalize_docx_fonts 改掉字体名之前做。"""
    return tex_glyphs_to_unicode(docx_path)


def _upright_tex_symbols(docx_path: Path, _pdf_path: Path) -> int:
    """TeX 符号字体的字去掉斜体（| 不再斜成 /）；要在 _tex_glyphs 和 normalize_docx_fonts 改掉字体名之前做。"""
    return upright_tex_symbols(docx_path)


def _try_fix(fix: Callable[[Path, Path], int], docx_path: Path, pdf_path: Path) -> None:
    try:
        fix(docx_path, pdf_path)
    except Exception as exc:  # noqa: BLE001 - a cosmetic fix must never fail the conversion
        logger.opt(exception=exc).warning(f"[PDF] {fix.__name__} 没做成，按转出的样子继续：{exc!r}")


def convert_pdf_to_docx(
    pdf_path: Path,
    docx_path: Path,
    *,
    should_stop: Callable[[], bool] | None = None,
    target_lang: str = "",
    source_pdf: Path | None = None,
    pages: Sequence[int] | None = None,
) -> None:
    from core.formats.pdf.pdf2docx_plugin import Pdf2DocxPluginError, convert_with_command, convert_with_plugin
    from core.formats.pdf.pdf_component import SOURCE_MANAGED, managed_convert_command

    active = _active_converter()
    if active is None:
        raise Pdf2DocxPluginError("PDF component (pdf2docx) is not installed")
    if should_stop and should_stop():
        raise WordRouteStopped()
    source, where = active
    ea_locale = east_asian_locale(target_lang)

    def _run_conversion() -> None:
        timeout = _conversion_timeout(pdf_path)
        if source == SOURCE_MANAGED:
            # 一键安装的组件：在单独的子进程里跑 pdf2docx，NumPy、OpenCV 不进翻译引擎。
            convert_with_command(managed_convert_command(where, pdf_path, docx_path), docx_path, timeout)
        else:
            convert_with_plugin(where, pdf_path, docx_path, timeout)
        broken = sorted({*broken_docx_pages(docx_path, _pdf_page_count(pdf_path)), *lost_text_pages(docx_path, pdf_path)})
        if broken:
            raise BrokenPagesError(broken)
        # 先对照原 PDF（这时转出的文字还和 PDF 一字不差）：彩色框的底色、标题条高度、丢了的上下标、
        # 上划线和分数线（做成 Word 公式，放在 TeX 字符换 Unicode 之后，公式里的字也是换好的）。
        # 框里一行一张表、行高从框顶累加的，先改回每行自己的高度，再按原文收标题条的空白（core.pdf_word_stacked_rows）；
        # 原文排满的正文行不再标成居中（core.pdf_word_full_lines），框里同一段折下来的几行并进同一格（core.pdf_word_box_lines）
        # 整行倒着存的字（从右往左写的 Word 导出的编号「3.4」存成 4、.、3）最先按页面上的左右摆正，
        # 这时转出的字还和 PDF 存的先后一字不差（core.pdf_word_char_order）
        # 项目符号「•」这类已是标准字符、却标着 Symbol 字体的，改用旁边正文的字体（core.pdf_word_symbol_fonts）
        for fix in (restore_char_order_from_pdf, unicode_out_of_symbol_fonts, refine_tables_from_pdf,
                    recolor_cells_from_pdf, uncover_pictures, join_split_lines, justify_full_lines, unstack_rows,
                    trim_bar_padding, join_box_lines, restore_scripts_from_pdf, _upright_tex_symbols, _tex_glyphs,
                    restore_rules_from_pdf):
            _try_fix(fix, docx_path, pdf_path)
        normalize_docx_fonts(docx_path, ea_locale)
        restore_word_spaces(docx_path, pdf_words(pdf_path))
        merge_wrapped_lines(docx_path)
        # 一行一行摆的表格按原文一行一段重排：放在合并折行之后，不然拆开的一行一段又被并回去
        # （「Premise」「Premise」「Assumption」字体一样、没有句末标点，看着像一句话折了行）
        _try_fix(restore_line_order, docx_path, pdf_path)
        # 重排时原文一行在格子里被切成两段的（证明表「⇒Elim 1,」「2」），接回一段（core.pdf_word_box_lines）
        _try_fix(join_line_pieces, docx_path, pdf_path)
        split_glued_bullets(docx_path)
        sync_table_grids(docx_path)
        move_running_footers(docx_path)
        # 页眉那种左右分栏改成无边框表格：WPS 会把分栏上下叠起来（core.pdf_word_columns）
        columns_to_tables(docx_path)
        # 两端对齐的每页最后一段：分节符挪到自己的空段，Word 不再把最后一行拉满（core.pdf_word_section_marks）
        split_justified_section_marks(docx_path)
        # 整行都是公式、没有要翻译的字的那几处换成原文的图：pdf2docx 拆散了它们，也不该送去翻译
        # （core.pdf_word_formulas）。放在分段、并段都做完之后，换下的就是最后排出来的那几段
        _try_fix(picture_formulas, docx_path, pdf_path)
        if ea_locale:
            # 译成中日韩文：紧挨着表格的段落照原文留出到表格的空当，中文字不压表格边框（core.pdf_word_cjk_room）
            _try_fix(make_room_above_tables, docx_path, pdf_path)

    get_or_build_pdf_word_docx(
        pdf_path,
        docx_path,
        active_converter=active,
        east_asian_locale=ea_locale,
        builder=_run_conversion,
        should_stop=should_stop,
        stop_error=WordRouteStopped,
        source_pdf=source_pdf,
        pages=pages,
    )


def translate_pdf_via_word(
    pdf_path: Path,
    work_dir: Path,
    final_path: Path,
    settings,
    *,
    source_lang: str,
    should_stop: Callable[[], bool],
    log: LogFn,
    progress: ProgressFn | None = None,
    file_label: str = "",
    key_overrides: dict[str, str] | None = None,
    term_file_paths: list[Path] | None = None,
    document_profile: str | None = None,
    source_pdf: Path | None = None,
    pages: Sequence[int] | None = None,
    resume_records: tuple[Any, Any] | None = None,
    connection_chain: tuple[str, ...] = (),
) -> WordRouteResult:
    """Convert, translate with the Word pipeline, and place the .docx at final_path.

    ``document_profile``: the PDF's own description, reused instead of asking the
    model again (None: the Word pipeline writes one if its switch is on).
    ``resume_records``: the PDF task's resume record (this run's writer, the last
    run's answers): a stopped segment is not kept, but its paid answers are.
    """
    from core.task_runner import DoneMsg, ErrorMsg, LogMsg, ProgressMsg, StoppedMsg
    from core.word_document import scan_word_path
    from core.word_task_runner import WordTaskRunner
    from core.request_log import is_request_log_line
    from core.surface_rate import pdf_text_as_word

    prefix = f"[{file_label}] " if file_label else ""
    work_dir.mkdir(parents=True, exist_ok=True)
    docx = work_dir / f"{pdf_path.stem}.docx"
    origin_pdf = (
        Path(source_pdf)
        if source_pdf is not None
        else next(
            (Path(candidate) for candidate in (term_file_paths or ()) if Path(candidate).suffix.lower() == ".pdf"),
            None,
        )
    )
    try:
        convert_pdf_to_docx(
            pdf_path, docx, should_stop=should_stop,
            target_lang=settings.pdf.target_lang or settings.target_lang,
            source_pdf=origin_pdf,
            pages=pages,
        )
    except WordRouteStopped:
        return WordRouteResult(ok=False, stopped=True, error="任务已停止")
    except BrokenPagesError as exc:
        return WordRouteResult(ok=False, error=REASON_BROKEN_PAGE, broken_pages=exc.pages)
    except Exception as exc:  # noqa: BLE001 - conversion failure is reported per file
        logger.opt(exception=exc).warning(f"[PDF] 转 Word 失败：{exc!r}")
        return WordRouteResult(ok=False, error="转成 Word 失败，这份文件可能不是普通排版的文字文档。")
    log("INFO", f"{prefix}已读出版面，开始翻译。")

    word_settings = settings.model_copy(deep=True)
    word_settings.target_lang = settings.pdf.target_lang or settings.target_lang
    # 速率与重试用「翻译参数 → PDF → 文字翻译」那一组，不是 Word 页签的（每批条数按
    # Word 的上限 8 段收敛）。
    word_settings.rate.word = pdf_text_as_word(settings)
    word_settings.word_output.use_custom_output_dir = True
    word_settings.word_output.custom_output_dir = str(work_dir / "out")
    word_settings.word_output.output_translation_only = True
    word_settings.word_output.translate_output_filename = False
    (work_dir / "out").mkdir(parents=True, exist_ok=True)
    items = scan_word_path(docx)
    if not items:
        return WordRouteResult(ok=False, error="转出来的 Word 里没有可翻译的文字。")
    # 用 PDF 任务开始时拿到的密钥快照，和整个任务用同一套连接
    # 记忆库词条的「只在…中生效」按原 PDF 的文件名和文件夹判断，不按临时转出的 Word。
    runner = WordTaskRunner(items, word_settings, source_root=work_dir, source_lang=source_lang,
                            key_overrides=key_overrides,
                            term_file_paths=term_file_paths or [pdf_path],
                            document_profile=document_profile,
                            # 每页底部的页脚转换时挪进了页脚区（move_running_footers），要一起翻
                            translate_headers_footers=True,
                            resume_records=resume_records,
                            connection_chain=connection_chain)
    runner.start()
    stop_sent = False
    done = None
    failure = ""
    stopped = False
    terms: dict = {}
    while runner.needs_poll():
        if not stop_sent and should_stop():
            runner.stop()
            stop_sent = True
        message = runner.get_message(timeout=0.2)
        if message is None:
            continue
        if isinstance(message, LogMsg):
            # Word 流程自己的读取、生成等说明不转（说的是临时转出的 Word）；警告、错误、
            # 逐批请求日志（分几批、每批返回和用时）和写盘前修正译文的说明（relay）照转，
            # 和直接翻 Word 时看到的一样。
            if message.level in ("WARN", "ERROR") or (
                message.visible and (message.relay or is_request_log_line(message.message))
            ):
                log(message.level, f"{prefix}{message.message}")
            continue
        if isinstance(message, ProgressMsg):
            if progress is not None and message.step_total:
                fraction = _word_run_fraction(int(message.phase_index), int(message.phase_total),
                                              int(message.step_done), int(message.step_total))
                progress(round(1000 * fraction), 1000)
            continue
        if isinstance(message, (DoneMsg, ErrorMsg, StoppedMsg)):
            terms = dict(getattr(message, "terms", None) or {})
        if isinstance(message, DoneMsg):
            done = message
        elif isinstance(message, ErrorMsg):
            failure = message.message
        elif isinstance(message, StoppedMsg):
            stopped = True
    stats = getattr(runner, "batch_stats", None)
    # 写成两个具名参数：dict 展开时类型检查认不出键，会以为整数也可能传给别的参数。
    counts = _BatchCounts(
        retry_count=(int(getattr(stats, "retry_count", 0) or 0)
                     + int(getattr(stats, "transient_retry_count", 0) or 0)),
        rate_limit_reduction_count=int(getattr(stats, "adaptive_concurrency_reductions", 0) or 0),
    )
    if done is None:
        return WordRouteResult(ok=False, stopped=stopped or stop_sent, terms=terms, **counts,
                               error="任务已停止" if (stopped or stop_sent) else (failure or "Word 翻译没有完成。"),
                               nothing_translated=int(getattr(runner, "nothing_translated_count", 0) or 0),
                               nothing_translated_reason=str(getattr(runner, "nothing_translated_reason", "") or ""))
    outputs = [item for item in done.file_results if item.get("success") and item.get("output")]
    if not outputs or not Path(outputs[0]["output"]).is_file():
        errors = [str(item.get("error") or "") for item in done.file_results]
        return WordRouteResult(ok=False, terms=terms, **counts,
                               error=next((e for e in errors if e), "Word 翻译没有生成文件。"))
    final_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(outputs[0]["output"], final_path)
    try:
        # 译文里的「A ∨ B」用的是正文字体，用户电脑上没有这些符号的字形（反馈 #28）
        math_symbols_in_math_font(final_path)
    except Exception as exc:  # noqa: BLE001 - a cosmetic fix must never fail the translation
        logger.opt(exception=exc).warning(f"[PDF] 译文数学符号换字体没做成，按原样交付：{exc!r}")
    return WordRouteResult(ok=True, output_path=str(final_path), issues=list(done.issues or []),
                           word_result=dict(outputs[0]), terms=terms, **counts,
                           pictured=read_pictured_regions(docx))


# --------------------------------------------------------------------------
# 混合文件里的正文段：译好的 Word 要转回 PDF，才能和扫描页、图纸页按原页序拼成一份。
# Word 转 PDF 要本机的 Microsoft Word（软件转 .doc 时已经在用同一条自动化通道），
# 没有 Word 时退到 LibreOffice。两样都没有，正文页就不走转 Word（见调用方）。
# --------------------------------------------------------------------------

WORD_PDF_FORMAT = 17  # wdFormatPDF


def cjk_text_visible(pdf_path: Path, max_pages: int = 3) -> bool:
    """转回的 PDF 里中文看不看得见。本机缺中文字体时（实测 macOS 上的 LibreOffice）
    中文照样写进了文字层，却画成空白；按中文字所在区域的墨迹判断。没有中文时算看得见。

    墨迹是「和这块地方的底色不一样的点」，不是「比某个灰度深的点」：浅灰色正文、
    深底上的白字都画出来了，画成空白时整块只有底色（反馈：浅灰正文的设备手册）。"""
    import statistics
    from collections import Counter

    from core.formats.pdf.pdf_component import PdfComponentMissing, require_fitz

    try:
        fitz = require_fitz()
    except PdfComponentMissing:
        return True  # 查不了就不拦：转回的 PDF 照常拼入

    values: list[float] = []
    with fitz.open(pdf_path) as doc:
        for page in list(doc)[:max_pages]:
            spans = [span for block in page.get_text("dict")["blocks"] for line in block.get("lines", [])
                     for span in line["spans"]
                     if sum("\u3000" <= ch <= "\u9fff" for ch in span["text"]) >= 2]
            if not spans:
                continue
            pix = page.get_pixmap(dpi=72, colorspace=fitz.csGRAY)
            for span in spans[:40]:
                rect = fitz.IRect(fitz.Rect(span["bbox"])) & pix.irect
                if rect.is_empty:
                    continue
                pixels = [value for y in range(rect.y0, rect.y1)
                          for value in pix.samples[y * pix.stride + rect.x0: y * pix.stride + rect.x1]]
                ground = Counter(pixels).most_common(1)[0][0]
                ink = sum(1 for value in pixels if abs(value - ground) > _INK_STEP)
                values.append(ink / len(pixels))
    return not values or statistics.median(values) >= 0.03


_INK_STEP = 16  # 和底色差这么多灰度才算画了东西：浅灰字的边缘也够，纸面杂色不够


class OfficePdfError(Exception):
    pass


def office_pdf_engine() -> tuple[str, str]:
    """("word" | "libreoffice" | "", message). Never starts an application."""
    from core.word_converter import _find_soffice, get_local_word_automation_availability

    ok, message = get_local_word_automation_availability()
    if ok:
        return "word", message
    if _find_soffice() is not None:
        return "libreoffice", "未检测到 Microsoft Word，改用 LibreOffice 把 Word 转回 PDF。"
    return "", "本机没有 Microsoft Word，也没有 LibreOffice，译好的 Word 没法转回 PDF。"


def docx_to_pdf(docx_path: Path, pdf_path: Path, *, timeout: int = 300) -> str:
    """Render a .docx to PDF with Microsoft Word (or LibreOffice); returns the engine used.

    先把文件复制到一个短路径、固定的临时文件夹里，用唯一的文件名交给 Word：
    - 过程文件夹的路径很长，macOS 版 Word 另存超过约 255 个字符的路径会直接报错
      （Windows 也有 260 的上限）；
    - macOS 版 Word 在沙盒里，每遇到一个没授权过的文件夹都要弹窗请用户授权，所以
      文件夹必须固定，和软件转 .doc 时用的是同一个（word_converter._get_temp_docx_path），
      授权一次就够；
    - 唯一的文件名避免撞上 Word 里已经开着的同名文档。
    """
    import platform
    import subprocess
    import tempfile
    import uuid

    from core.word_converter import _find_soffice, get_local_word_automation_availability

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.unlink(missing_ok=True)
    errors: list[str] = []
    stage = Path(tempfile.gettempdir()) / "word_translator_temp"
    stage.mkdir(parents=True, exist_ok=True)
    staged_docx = stage / f"pdfseg_{uuid.uuid4().hex[:8]}.docx"
    staged_pdf = stage / f"{staged_docx.stem}.pdf"
    out_dir = stage / f"{staged_docx.stem}_lo"
    try:
        shutil.copy2(docx_path, staged_docx)
        word_ok, _message = get_local_word_automation_availability()
        if word_ok:
            try:
                if platform.system() == "Windows":
                    _docx_to_pdf_windows_word(staged_docx, staged_pdf)
                else:
                    _docx_to_pdf_macos_word(staged_docx, staged_pdf, timeout)
                if staged_pdf.is_file() and staged_pdf.stat().st_size > 0:
                    if cjk_text_visible(staged_pdf):
                        shutil.move(str(staged_pdf), str(pdf_path))
                        return "word"
                    errors.append("Word 转出的 PDF 里中文显示不出来")
                else:
                    errors.append("Word 没有生成 PDF")
            except Exception as exc:  # noqa: BLE001 - try LibreOffice next
                logger.debug(f"[PDF] Word 转 PDF 失败：{exc!r}")
                errors.append(f"Word：{exc}")
        soffice = _find_soffice()
        if soffice is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                # 独立的临时配置目录：用户开着 LibreOffice 时，不带它的命令会转交给那个
                # 正在运行的实例，结果什么都不生成。
                profile = out_dir / "lo_profile"
                subprocess.run(
                    [str(soffice), "--headless", "--norestore", f"-env:UserInstallation={profile.as_uri()}",
                     "--convert-to", "pdf", "--outdir", str(out_dir), str(staged_docx)],
                    capture_output=True, timeout=timeout, check=False,
                )
                produced = out_dir / f"{staged_docx.stem}.pdf"
                if produced.is_file() and produced.stat().st_size > 0:
                    if cjk_text_visible(produced):
                        shutil.move(str(produced), str(pdf_path))
                        return "libreoffice"
                    errors.append("LibreOffice 转出的 PDF 里中文显示不出来（缺少中文字体）")
                else:
                    errors.append("LibreOffice 没有生成 PDF")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"LibreOffice：{exc}")
    finally:
        for leftover in (staged_docx, staged_pdf):
            leftover.unlink(missing_ok=True)
        shutil.rmtree(out_dir, ignore_errors=True)
    raise OfficePdfError("；".join(errors) or "本机没有可以把 Word 转成 PDF 的程序。")


def _docx_to_pdf_macos_word(docx_path: Path, pdf_path: Path, timeout: int) -> None:
    import subprocess

    # 只动自己打开的这一份：按文件名找到它，用完关掉；用户在 Word 里开着的其他文档不碰。
    script = """
on run argv
    set inputPath to POSIX file (item 1 of argv)
    set outputPath to (item 2 of argv)
    set docName to (item 3 of argv)
    tell application "Microsoft Word"
        try
            set display alerts to false
        end try
        open inputPath
        set theDoc to missing value
        set n to 0
        repeat while theDoc is missing value and n < 60
            repeat with i from 1 to (count documents)
                if name of document i is docName then set theDoc to document i
            end repeat
            if theDoc is missing value then
                delay 1
                set n to n + 1
            end if
        end repeat
        if theDoc is missing value then error "Word 没有打开这份文件"
        -- 文件刚打开时 Word 可能还在排版，这时另存会报「不认识 save as」；等一下再试。
        set lastErr to ""
        set didExport to false
        repeat with attempt from 1 to 3
            delay 2
            try
                save as theDoc file name outputPath file format format PDF
                set didExport to true
                exit repeat
            on error errMsg
                set lastErr to errMsg
            end try
        end repeat
        try
            close theDoc saving no
        end try
        if not didExport then error lastErr
    end tell
end run
"""
    result = subprocess.run(
        ["/usr/bin/osascript", "-e", script, str(docx_path), str(pdf_path), docx_path.name],
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    if result.returncode != 0:
        raise OfficePdfError((result.stderr or result.stdout or "Word 自动化失败").strip())


def _docx_to_pdf_windows_word(docx_path: Path, pdf_path: Path) -> None:
    import pythoncom
    import win32com.client

    word = None
    document = None
    pythoncom.CoInitialize()
    try:
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        document = word.Documents.Open(str(docx_path), ReadOnly=True, AddToRecentFiles=False,
                                       ConfirmConversions=False)
        document.SaveAs2(str(pdf_path), FileFormat=WORD_PDF_FORMAT)
    finally:
        if document is not None:
            try:
                document.Close(False)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"关闭 Word 文档失败，已忽略：{exc!r}")
                pass
        if word is not None:
            try:
                word.Quit()
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"退出 Word 进程失败，已忽略：{exc!r}")
                pass
        pythoncom.CoUninitialize()
