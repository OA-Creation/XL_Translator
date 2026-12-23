"""Word 里套在文字外面的外壳标签：智能标记（``w:smartTag``）、自定义 XML（``w:customXml``）、
书写方向（``w:dir`` / ``w:bdo``）。

Word 2003/2007 会自动给日期、尺寸、地名套上智能标记，一处可以套好几层。它们不影响显示，
但 python-docx 只看段落的直接子节点：套在里面的字读不到、不送翻译，只输出译文时还会被挤到
句尾。自定义 XML 同理，还能套住整段、整张表。

打开文档后先把外壳拆掉，里面的 run、段落原样留在原位（格式都在它们自己身上），后面的抽取、
写回、复核就都按普通文字处理。新版 Word 打开时本来也会丢掉自定义 XML 外壳。没有这些标签的
文档一个节点都不动。

书写方向的外壳会改变里面文字的显示顺序，不能一拆了之。ISO/IEC 29500 规定它等同于在里面的
文字前后加一对方向控制字符，所以拆掉的同时在原来的首尾各放一个只有控制字符的 run：不写进已有的
文字里，那可能是域的结果、文本框或修订里的字，更新域、拒绝修订后就不成对了。

行内内容控件（``w:sdt``：日期、下拉框、填空框）里的字也读不到，同样先拆开当普通文字读写；但控件
本身有用（表单还要接着填），所以记下拆了哪些，存盘前（:func:`save_document`）里面的字没动过的原样
套回去：双语版式的原文段、没翻的段落控件都在。只输出译文时整段换成了译文，那一段的控件跟着去掉。
还显示着「单击此处输入文字」的控件不拆，里面只有提示。
"""
from __future__ import annotations

import zipfile
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from docx.oxml import parse_xml
from loguru import logger
from lxml import etree  # pyright: ignore[reportAttributeAccessIssue] lxml 没带类型存根

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DIRECTIONS = (f"{_W}dir", f"{_W}bdo")
_ANNOTATIONS = (f"{_W}smartTag", f"{_W}customXml")
#: 外壳自己的属性节点，跟外壳一起去掉
_WRAPPER_PROPERTIES = (f"{_W}smartTagPr", f"{_W}customXmlPr")

#: 外壳对应的开头控制字符：嵌入（LRE / RLE）、强制（LRO / RLO）；结尾都是 PDF
_OPENING = {
    (f"{_W}dir", "ltr"): "\u202a",
    (f"{_W}dir", "rtl"): "\u202b",
    (f"{_W}bdo", "ltr"): "\u202d",
    (f"{_W}bdo", "rtl"): "\u202e",
}
_CLOSING = "\u202c"


def _control_run(char: str, like):
    run = etree.Element(f"{_W}r")
    properties = like.find(f"{_W}rPr") if like is not None else None
    if properties is not None:
        run.append(deepcopy(properties))
    etree.SubElement(run, f"{_W}t").text = char
    return run


def _cuts_a_field(shell) -> bool:
    """书写方向的外壳只套住某个域的半截：控制字符会落进域里，这种外壳留着不拆。"""
    if shell.tag not in _DIRECTIONS:
        return False
    depth = 0
    for mark in shell.iter(f"{_W}fldChar"):
        depth += {"begin": 1, "end": -1}.get(mark.get(f"{_W}fldCharType"), 0)
        if depth < 0:
            return True
    return depth != 0


def _unwrap_direction(shell) -> None:
    """把书写方向的外壳换成首尾两个控制字符。"""
    if _cuts_a_field(shell):
        logger.info("[Word] 书写方向的外壳里只有半截域，保留原样，里面的字不翻译")
        return
    if next(shell.iter(f"{_W}t"), None) is not None:
        runs = shell.findall(f"{_W}r")
        opening = _OPENING.get((shell.tag, shell.get(f"{_W}val"))) or _OPENING[shell.tag, "ltr"]
        shell.insert(0, _control_run(opening, runs[0] if runs else None))
        shell.append(_control_run(_CLOSING, runs[-1] if runs else None))
    for child in list(shell):
        shell.addprevious(child)
    shell.getparent().remove(shell)


#: 行内内容控件只会直接挂在这些节点下面（或挂在另一个行内控件里）
_INLINE_PARENTS = frozenset(f"{_W}{name}" for name in ("p", "hyperlink", "ins", "del", "moveFrom", "moveTo", "fldSimple"))


@dataclass(frozen=True)
class OpenedControl:
    """拆开的一个行内控件：空壳、原来在里面的节点、当时里面的字。"""

    shell: Any
    nodes: tuple
    text: str


def _text_of(nodes) -> str:
    return "".join(text.text or "" for node in nodes for text in node.iter(f"{_W}t", f"{_W}delText"))


def _is_inline_control(control) -> bool:
    parent = control.getparent()
    while parent is not None and parent.tag == f"{_W}sdtContent":
        parent = parent.getparent().getparent()
    return parent is not None and parent.tag in _INLINE_PARENTS


def _is_readable_control(control) -> bool:
    """行内控件里有真的字（不是提示文字）：要拆开来读。"""
    content = control.find(f"{_W}sdtContent")
    return (
        content is not None
        and _is_inline_control(control)
        and control.find(f"{_W}sdtPr/{_W}showingPlcHdr") is None
        and any((node.text or "").strip() for node in content.iter(f"{_W}t", f"{_W}delText"))
    )


def open_inline_controls(root) -> list[OpenedControl]:
    """拆开 root 里的行内内容控件，里面的节点留在原位。返回的清单交给 :func:`close_inline_controls`。"""
    opened: list[OpenedControl] = []
    for control in reversed(list(root.iter(f"{_W}sdt"))):  # 倒着来：套着的先拆里层
        if not _is_readable_control(control):
            continue
        nodes = tuple(control.find(f"{_W}sdtContent"))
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


def unwrap_root(root) -> bool:
    """拆掉 root 里的外壳，返回有没有拆过。"""
    if next(root.iter(*_ANNOTATIONS, *_DIRECTIONS), None) is None:
        return False
    etree.strip_elements(root, *_WRAPPER_PROPERTIES, with_tail=False)
    etree.strip_tags(root, *_ANNOTATIONS)
    for shell in list(root.iter(*_DIRECTIONS)):
        _unwrap_direction(shell)
    return True


def _word_roots(path):
    with zipfile.ZipFile(path) as package:
        for name in package.namelist():
            # 子目录里的（文档构建基块 glossary）不读也不翻译
            if name.startswith("word/") and name.count("/") == 1 and name.endswith(".xml"):
                try:
                    yield parse_xml(package.read(name))
                except etree.XMLSyntaxError:
                    continue  # 读不出的部件本来就不翻译


def has_wrapper_tags(path) -> bool:
    """正文、脚注、页眉等任何一处还有没有该拆的外壳。

    拆过再写出的成品没有；有就是旧版本的成品，里面的译文可能缺字。
    """
    return any(
        not _cuts_a_field(shell) for root in _word_roots(path) for shell in root.iter(*_ANNOTATIONS, *_DIRECTIONS)
    )


#: 控件在新成品里也会套回去，看有没有控件分不出新旧：写出时在文档设置里记一个文档变量，界面上看不见
_CONTROLS_READ = "TranslatorInlineControlsRead"
#: 文档设置里按标准必须排在文档变量后面的节点
_AFTER_VARIABLES = ("rsids", "attachedSchema", "themeFontLang", "clrSchemeMapping", "doNotIncludeSubdocsInStats",
                    "doNotAutoCompressPictures", "forceUpgrade", "captions", "readModeInkLockDown", "smartTagType",
                    "shapeDefaults", "doNotEmbedSmartTags", "decimalSymbol", "listSeparator")


def _note_controls_read(settings) -> None:
    variables = settings.find(f"{_W}docVars")
    if variables is None:
        variables = etree.SubElement(settings, f"{_W}docVars")
        later = [node for node in settings if not str(node.tag).startswith(_W) or node.tag[len(_W):] in _AFTER_VARIABLES]
        if later:
            later[0].addprevious(variables)
    if not any(item.get(f"{_W}name") == _CONTROLS_READ for item in variables):
        etree.SubElement(variables, f"{_W}docVar", {f"{_W}name": _CONTROLS_READ, f"{_W}val": "1"})


def lacks_control_text(path) -> bool:
    """这份成品是读不到行内控件的旧版本写的：译文里缺控件里的字，却看不出来。"""
    readable = False
    for root in _word_roots(path):
        if any(item.get(f"{_W}name") == _CONTROLS_READ for item in root.iter(f"{_W}docVar")):
            return False
        readable = readable or any(_is_readable_control(control) for control in root.iter(f"{_W}sdt"))
    return readable


def unwrap_wrapper_tags(doc):
    """拆掉正文、页眉页脚等已解析部件里的外壳，原样返回 doc。

    脚注、尾注在 python-docx 里只是一段字节，由 core/word_embedded_text.py 解析后自己调
    :func:`unwrap_root`。
    """
    for part in doc.part.package.iter_parts():
        root = getattr(part, "element", None)  # 只有解析成 XML 的部件才有
        if root is not None:
            unwrap_root(root)
            opened = open_inline_controls(root)
            if opened:
                part.opened_controls = opened
    return doc


def label_position(paragraph, run, part):
    """段首编号要写成文字、又不能写进 run 里时，返回该插在哪个节点前面；直接写进 run 就行时返回 None。

    run 是这一段第一个有字的 run。段落以行内控件开头时，编号写在最外层那个控件外面（控件里第一个节点不
    一定是 run，也可能是拼写标记、书签、链接、修订、里层控件）；run 里挂着注音时写进去会把注音清掉。
    """
    holders = [run, *run.iterancestors()]
    top = holders[holders.index(paragraph) - 1]
    for sibling in top.itersiblings(preceding=True):
        if sibling.tag == f"{_W}sdt":  # 没拆的控件（显示着提示文字）排在最前面
            top = sibling
    if top.tag == f"{_W}sdt":
        return top
    for control in reversed(getattr(part, "opened_controls", None) or []):  # 外层的后拆，先看
        if any(node in holders for node in control.nodes):
            node = control.nodes[0]
            while node.getparent() is not paragraph:
                node = node.getparent()
            return node
    return run if top is run and run.find(f"{_W}ruby") is not None else None


def save_document(doc, path, *, source_edited: bool = False) -> None:
    """存盘；:func:`unwrap_wrapper_tags` 拆开的行内控件先套回去。"""
    parts = [part for part in doc.part.package.iter_parts() if hasattr(part, "opened_controls")]
    for part in parts:
        close_inline_controls(part.opened_controls, source_edited=source_edited)
    if parts:
        _note_controls_read(doc.settings.element)
    doc.save(str(path))
