"""PDF 上一段字折成几行时，哪一行是上一行折下来的（转 Word、原位替换都用）。

排版软件折行，是因为这一行排满了：下一行的第一个词放不进这一行剩下的地方。折下来的行可以比第一行
缩进（悬挂缩进的参考文献、编号列表：「121. Ostrom … Patterns of」下一行缩进「Metropolitan Policing…」）。
上一行在句末结束、下一行以编号或项目符号开头的，是另一条，不是折行。
"""
from __future__ import annotations

import re

SENTENCE_END = tuple(".!?:;。！？：；")
LIST_START = re.compile(r"^\s*(?:[-•▪●○◦*–—]|\(?\d{1,3}[.)]|\[\d+\]|[a-zA-Z][.)])\s")

#: 一个空格大约多宽（占行高的几成）。
SPACE = 0.4

#: 悬挂缩进最多缩进几个行高：再远就不是同一段折下来的（并排的另一栏、图上的标签）。
MAX_HANG = 6.0


def ends_sentence(text: str) -> bool:
    return text.rstrip().endswith(SENTENCE_END)


def starts_item(text: str) -> bool:
    """以编号、项目符号开头（「156. Shivakoti…」「• the actors…」）。"""
    return bool(LIST_START.match(text))


#: 一行开头的编号、项目符号（不算单个字母「a.」：行首的「W. Wilson 1885)」「E. Ostrom」是名字的缩写）。
NUMBERED_START = re.compile(r"^\s*(?:[-•▪●○◦*–—]|\(?\d{1,3}[.)]|\[\d+\])\s")


def new_item(above: str, below: str) -> bool:
    """上一行在句末结束、下一行以编号或项目符号开头：下一行是另一条（「…Harvard University Press.」
    下一行「156. Shivakoti…」）。"""
    return ends_sentence(above) and bool(NUMBERED_START.match(below))


#: 排满了的一行以这些结尾，才算一句话说完了：冒号、分号后面折下来的行照样是同一句（「Cambridge, MA:」
#: 下一行「Ballinger.」、书名「…in a Commons:」下一行副标题）。
FULL_STOP = tuple(".!?。！？")


def wrapped_text(above: str, below: str, *, hanging_head: bool = False) -> bool:
    """按字看，排满了的上一行 above 后面折下来的能是 below：上一行没在句末结束，下一行不是另一条。
    hanging_head：below 缩进在 above 下面（悬挂缩进），above 又以编号开头，就是这一条的第一行，
    句末标点（「…in Marco A.」「…Dilemmas?」）也挡不住折行：另一条会顶格从编号起，不会缩进。"""
    below = below.strip()
    if not below or starts_item(below) or below[0] in "-–•*":
        return False
    # 句号在括号、引号里面也算说完了：「(Recall that … when A is true.)」
    return (hanging_head and starts_item(above)) or not above.rstrip().rstrip(")]”’\"'").endswith(FULL_STOP)


def first_word(text: str) -> str:
    words = text.split()
    return words[0] if words else ""


def full(above_right: float, below_word: float, column_right: float, height: float) -> bool:
    """上一行排满了：后面再加一个空格和下一行的第一个词（宽 below_word），就超出这一栏的右边。"""
    return above_right + SPACE * height + below_word > column_right - 0.3 * height


def hanging(above_left: float, below_left: float, height: float) -> bool:
    """下一行比上一行缩进，缩进的距离像悬挂缩进（半个行高到 MAX_HANG 个行高）。"""
    return 0.5 * height <= below_left - above_left <= MAX_HANG * height
