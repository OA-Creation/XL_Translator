"""段落重排排译文时用哪一类字体：照原文（maple 2026-12-07）。

段落重排组件（BabelDOC）按原文字体的「衬线」标记选字体，可很多 PDF 里这个标记靠不住：Arial、Calibri
这类无衬线字的幻灯片、宣传页，中文也排成了宋体，一看就不像原文。原文那款字体里没有中文字，用不了，
只能挑同一类：原文以无衬线为主就用黑体（思源黑体），以衬线为主就用宋体（思源宋体）。

按字体名认（去掉子集前缀「ABCDEF+」）；名字认不出的看 PDF 里这个字的衬线标记。数字数的是字数，
一类占到六成以上才定；两类差不多、或一个字也认不出，交还给组件自己按标记选。
"""
from __future__ import annotations

import re
from pathlib import Path

SERIF = "serif"
SANS = "sans-serif"

#: 认出就算无衬线的字体名片段（小写、去掉空格连字符后比）
_SANS_NAMES = (
    "arial", "helvetica", "calibri", "verdana", "tahoma", "segoe", "trebuchet", "candara", "corbel",
    "gillsans", "futura", "frutiger", "univers", "myriad",
    "roboto", "opensans", "lato", "montserrat", "sourcesans", "notosans", "dejavusans", "liberationsans",
    "ptsans", "ubuntu", "avenir", "proxima", "raleway", "poppins", "nunito", "lucidasans",
    "microsoftyahei", "yahei", "simhei", "heiti", "pingfang", "dengxian", "sourcehansans",
    "notosanscjk", "malgun", "meiryo",
)
#: 认出就算衬线的字体名片段（先比这一组：「NotoSerif」「SourceHanSerif」里也有 sans 以外的字）
_SERIF_NAMES = (
    "serif", "times", "georgia", "garamond", "cambria", "constantia", "palatino", "bookantiqua", "baskerville",
    "bodoni", "didot", "minion", "caslon", "century", "bookman", "charter", "utopia", "cmr", "cmu", "lmroman",
    "nimbusrom", "stix", "simsun", "nsimsun", "songti", "song", "mingliu", "pmingliu", "fangsong",
    "kaiti", "stkaiti", "msmincho", "mincho", "batang", "sourcehanserif", "notoserif",
)
_SUBSET = re.compile(r"^[A-Z]{6}\+")
#: 一类占到这么多才定
_MAJORITY = 0.6
#: span flags 里的衬线位（PyMuPDF：bit 2）
_FLAG_SERIF = 4


def font_class(name: str, flags: int = 0) -> str:
    """一个字体名 → SERIF / SANS；名字认不出时看 ``flags`` 的衬线位，没有也算不出就返回空串。"""
    key = re.sub(r"[\s_\-,]", "", _SUBSET.sub("", name or "")).casefold()
    if key:
        if ("sans" in key and "serif" not in key.replace("sansserif", "")) or "gothic" in key:
            return SANS
        if any(part in key for part in _SERIF_NAMES):
            return SERIF
        if any(part.replace(" ", "") in key for part in _SANS_NAMES):
            return SANS
    if flags:
        return SERIF if flags & _FLAG_SERIF else ""
    return ""


def dominant_family(pdf_path: Path | str, pages: list[int]) -> str:
    """原文 ``pages``（从 1 数）里大多数字是哪一类字体：SERIF / SANS；拿不准返回空串（交给组件自己选）。"""
    from core.formats.pdf.pdf_component import require_fitz

    fitz = require_fitz()
    counts = {SERIF: 0, SANS: 0}
    with fitz.open(str(pdf_path)) as doc:
        for number in pages:
            if not 1 <= number <= doc.page_count:
                continue
            for block in doc[number - 1].get_text("dict").get("blocks", []):
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        letters = sum(1 for char in span.get("text", "") if char.isalpha())
                        kind = font_class(str(span.get("font", "")), int(span.get("flags", 0) or 0)) if letters else ""
                        if kind:
                            counts[kind] += letters
    total = counts[SERIF] + counts[SANS]
    if not total:
        return ""
    for kind in (SANS, SERIF):
        if counts[kind] / total >= _MAJORITY:
            return kind
    return ""
