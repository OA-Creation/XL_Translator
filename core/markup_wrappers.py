"""Word 里套在文字外面的外壳标签：智能标记（``w:smartTag``）、自定义 XML（``w:customXml``）、
书写方向（``w:dir`` / ``w:bdo``）。

Word 2003/2007 会自动给日期、尺寸、地名套上智能标记，一处可以套好几层。它们不影响显示，
但 python-docx 只看段落的直接子节点：套在里面的字读不到、不送翻译，只输出译文时还会被挤到
句尾。自定义 XML 同理，还能套住整段、整张表；书写方向的外壳
阿拉伯文、希伯来文里才有，每个 run 自己另有从右到左的标记（``w:rtl``），拆掉外壳后照旧。

打开文档后先把外壳拆掉，里面的 run、段落原样留在原位（格式都在它们自己身上），后面的抽取、
写回、复核就都按普通文字处理。新版 Word 打开时本来也会丢掉自定义 XML 外壳。没有这些标签的
文档一个节点都不动。

行内内容控件（``w:sdt``：日期、下拉框、填空框）里的字也读不到，同样先拆开当普通文字读写；但控件
本身有用（表单还要接着填），所以记下拆了哪些，存盘前（:func:`save_document`）里面的字没动过的原样
套回去：双语版式的原文段、没翻的段落控件都在。只输出译文时整段换成了译文，那一段的控件跟着去掉。
还显示着「单击此处输入文字」的控件不拆，里面只有提示。

用域写的超链接（``HYPERLINK "地址"``）换成 Word 现在用的 ``w:hyperlink``，指向不变：域里的字按「刷新
就没了」一律不翻，可链接上显示的字刷新不会变，是作者自己写的。目录条目不换。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from lxml import etree  # pyright: ignore[reportAttributeAccessIssue] lxml 没带类型存根

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_WRAPPERS = (f"{_W}smartTag", f"{_W}customXml", f"{_W}dir", f"{_W}bdo")
#: 外壳自己的属性节点，跟外壳一起去掉
_WRAPPER_PROPERTIES = (f"{_W}smartTagPr", f"{_W}customXmlPr")

#: 行内内容控件只会直接挂在这些节点下面（或挂在另一个行内控件里）
_INLINE_PARENTS = frozenset(f"{_W}{name}" for name in ("p", "hyperlink", "ins", "del", "moveFrom", "moveTo", "fldSimple"))


@dataclass(frozen=True)
class OpenedControl:
    """拆开的一个行内控件：空壳、原来在里面的节点、当时里面的字。"""

    shell: Any
    nodes: tuple
    text: str


def _text_of(nodes) -> str:
    return "".join(text.text or "" for node in nodes for text in node.iter(f"{_W}t"))


def _is_inline_control(control) -> bool:
    parent = control.getparent()
    while parent is not None and parent.tag == f"{_W}sdtContent":
        parent = parent.getparent().getparent()
    return parent is not None and parent.tag in _INLINE_PARENTS


def open_inline_controls(root) -> list[OpenedControl]:
    """拆开 root 里的行内内容控件，里面的节点留在原位。返回的清单交给 :func:`close_inline_controls`。"""
    opened: list[OpenedControl] = []
    for control in reversed(list(root.iter(f"{_W}sdt"))):  # 倒着来：套着的先拆里层
        content = control.find(f"{_W}sdtContent")
        if (
            content is None
            or not _is_inline_control(control)
            or control.find(f"{_W}sdtPr/{_W}showingPlcHdr") is not None
            or not any((node.text or "").strip() for node in content.iter(f"{_W}t"))
        ):
            continue
        nodes = tuple(content)
        opened.append(OpenedControl(control, nodes, _text_of(nodes)))
        for node in nodes:
            control.addprevious(node)
        control.getparent().remove(control)
    return opened


def close_inline_controls(opened: list[OpenedControl], *, source_edited: bool = False) -> None:
    """里面的字没动过、节点还连在一起的控件套回去。``source_edited``：翻译前整理原文（合并折行），字
    变了也还是原文，照样套回去。"""
    while opened:
        control = opened.pop()  # 后拆的（外层）先套回
        first = control.nodes[0]
        parent = first.getparent()
        if parent is None or not (source_edited or _text_of(control.nodes) == control.text):
            continue
        start = parent.index(first)
        if tuple(parent[start : start + len(control.nodes)]) != control.nodes:
            continue
        first.addprevious(control.shell)
        control.shell.find(f"{_W}sdtContent").extend(control.nodes)


_RELATIONSHIPS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_LINK_RE = re.compile(r'\s*HYPERLINK((?:\s+(?:"[^"]*"|\\[lot]\s+"[^"]*"|\\[hn]))+)\s*', re.IGNORECASE)
_LINK_PART_RE = re.compile(r'(?:\\([lot])\s+)?"([^"]*)"', re.IGNORECASE)
#: 域的开关 → w:hyperlink 的属性
_LINK_SWITCHES = {"l": "anchor", "o": "tooltip", "t": "tgtFrame"}
_LINK_CONTENT = frozenset(f"{_W}{name}" for name in ("r", "proofErr", "bookmarkStart", "bookmarkEnd"))
_LINK_CODE = frozenset((f"{_W}r", f"{_W}proofErr"))


def _new_link(paragraph, instruction: str, part):
    """按域代码建一个空的 w:hyperlink；看不懂的写法、目录条目返回 None。"""
    match = _LINK_RE.fullmatch(instruction)
    if match is None:
        return None
    values = {(switch or "").lower(): value for switch, value in _LINK_PART_RE.findall(match.group(1))}
    if values.get("l", "").startswith("_Toc") or not (values.get("") or values.get("l")):
        return None
    link = paragraph.makeelement(f"{_W}hyperlink", nsmap={"r": _RELATIONSHIPS})
    if values.get(""):
        address = values[""].replace("\\\\", "\\")
        link.set(f"{{{_RELATIONSHIPS}}}id", part.relate_to(address, f"{_RELATIONSHIPS}/hyperlink", is_external=True))
    for switch, name in _LINK_SWITCHES.items():
        if values.get(switch):
            link.set(f"{_W}{name}", values[switch])
    return link


def _field_mark(run) -> str | None:
    """run 里只有一个域标记（和格式）时返回它的种类；没有域标记返回空串，混着别的返回 None。"""
    marks = run.findall(f"{_W}fldChar")
    if not marks:
        return ""
    if len(marks) > 1 or any(child is not marks[0] and child.tag != f"{_W}rPr" for child in run):
        return None
    return str(marks[0].get(f"{_W}fldCharType"))


def _convert_link_fields(paragraph, part) -> None:
    for simple in list(paragraph.iterchildren(f"{_W}fldSimple")):
        link = _new_link(paragraph, simple.get(f"{_W}instr") or "", part)
        if link is not None and all(child.tag in _LINK_CONTENT for child in simple):
            simple.addprevious(link)
            link.extend(list(simple))
            paragraph.remove(simple)
    machinery: list = []  # 域标记和域代码所在的 run
    shown: list = []  # 显示的字
    state = ""
    for child in list(paragraph):
        mark = _field_mark(child) if child.tag == f"{_W}r" else ""
        if mark == "begin" and not state:
            machinery, shown, state = [child], [], "code"
        elif not state:
            continue
        elif mark == "separate" and state == "code":
            machinery.append(child)
            state = "shown"
        elif mark == "end" and state == "shown":
            machinery.append(child)
            state = ""
            code = "".join(node.text or "" for run in machinery for node in run.iter(f"{_W}instrText"))
            link = _new_link(paragraph, code, part) if shown else None
            if link is not None:
                machinery[0].addprevious(link)
                link.extend(shown)
                for run in machinery:
                    paragraph.remove(run)
        elif mark or mark is None or child.tag not in (_LINK_CONTENT if state == "shown" else _LINK_CODE):
            return  # 域套着域、写法特别：后面的边界说不准，都不动
        else:
            (machinery if state == "code" else shown).append(child)


def convert_link_fields(root, part) -> None:
    """root 里用域写的超链接换成 w:hyperlink。"""
    codes = [*root.iter(f"{_W}instrText"), *root.iter(f"{_W}fldSimple")]
    paragraphs = []
    for node in codes:
        if "HYPERLINK" in (node.text or node.get(f"{_W}instr") or "").upper():
            paragraph = next(node.iterancestors(f"{_W}p"), None)
            if paragraph is not None and not any(paragraph is known for known in paragraphs[-1:]):
                paragraphs.append(paragraph)
    for paragraph in paragraphs:
        _convert_link_fields(paragraph, part)


def unwrap_root(root) -> bool:
    """拆掉 root 里的外壳，返回有没有拆过。"""
    if next(root.iter(*_WRAPPERS), None) is None:
        return False
    etree.strip_elements(root, *_WRAPPER_PROPERTIES, with_tail=False)
    etree.strip_tags(root, *_WRAPPERS)
    return True


def unwrap_wrapper_tags(doc):
    """拆掉正文、页眉页脚等已解析部件里的外壳，原样返回 doc。

    脚注、尾注在 python-docx 里只是一段字节，由 core/word_embedded_text.py 解析后自己调
    :func:`unwrap_root`。
    """
    for part in doc.part.package.iter_parts():
        root = getattr(part, "element", None)  # 只有解析成 XML 的部件才有
        if root is not None:
            unwrap_root(root)
            convert_link_fields(root, part)
            opened = open_inline_controls(root)
            if opened:
                part.opened_controls = opened
    return doc


def starts_opened_control(part, run) -> bool:
    """这个 run 是不是拆开的某个行内控件里的第一个。"""
    return any(control.nodes[0] is run for control in getattr(part, "opened_controls", None) or [])


def save_document(doc, path, *, source_edited: bool = False) -> None:
    """存盘；:func:`unwrap_wrapper_tags` 拆开的行内控件先套回去。"""
    for part in doc.part.package.iter_parts():
        close_inline_controls(getattr(part, "opened_controls", None) or [], source_edited=source_edited)
    doc.save(str(path))
