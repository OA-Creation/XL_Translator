"""Word 里套在文字外面的外壳标签：智能标记（``w:smartTag``）、自定义 XML（``w:customXml``）、
书写方向（``w:dir`` / ``w:bdo``）。

Word 2003/2007 会自动给日期、尺寸、地名套上智能标记，一处可以套好几层。它们不影响显示，
但 python-docx 只看段落的直接子节点：套在里面的字读不到、不送翻译，只输出译文时还会被挤到
句尾。自定义 XML 同理，还能套住整段、整张表。

打开文档后先把外壳拆掉，里面的 run、段落原样留在原位（格式都在它们自己身上），后面的抽取、
写回、复核就都按普通文字处理。新版 Word 打开时本来也会丢掉自定义 XML 外壳。没有这些标签的
文档一个节点都不动。

书写方向的外壳会改变里面文字的显示顺序，ISO/IEC 29500 规定它等同于在里面的文字前后加一对方向控制
字符。所以拆掉的同时在原来的首尾各放一个「方向记号」（我们自己的智能标记，不碰已有的文字）：处理期间
是空的，不会混进送翻的原文、记忆库和复核页，写盘时才填上控制字符。文字换成译文时记号一起去掉。

行内内容控件（``w:sdt``：日期、下拉框、填空框）里的字也读不到，同样先拆开当普通文字读写；但控件
本身有用（表单还要接着填），所以记下拆了哪些，存盘前（:func:`save_document`）里面的字没动过的原样
套回去：双语版式的原文段、没翻的段落控件都在。只输出译文时整段换成了译文，那一段的控件跟着去掉。
还显示着「单击此处输入文字」的控件不拆，里面只有提示。

用域写的超链接也在这一步换成 ``w:hyperlink``，见 core/markup_links.py。
"""
from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass
from typing import Any

from loguru import logger
from lxml import etree  # pyright: ignore[reportAttributeAccessIssue] lxml 没带类型存根

from core.markup_links import LINK_TYPE, convert_link_fields, forget_marks, may_hide_missing_text

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DIRECTIONS = (f"{_W}dir", f"{_W}bdo")
_ANNOTATIONS = (f"{_W}smartTag", f"{_W}customXml")
_WRAPPER_PROPERTIES = (f"{_W}smartTagPr", f"{_W}customXmlPr")

#: 方向记号：带这个 uri 的智能标记；w:element 是名字，对应写盘时的控制字符
_MARK = f"{_W}smartTag"
_MARK_URI = "urn:xl-translator:direction"
#: 嵌入（LRE / RLE）、强制（LRO / RLO）；结尾都是 PDF
_CONTROLS = {"dir-ltr": "\u202a", "dir-rtl": "\u202b", "bdo-ltr": "\u202d", "bdo-rtl": "\u202e", "end": "\u202c"}
#: 会翻译的部件（正文、页眉页脚、脚注尾注）
_TRANSLATED_PART_RE = re.compile(r"word/(?:document|header|footer|footnotes|endnotes)\d*\.xml")
#: 直接装段落的容器：外壳往上先遇到它们，套的就是整段、整张表
_BLOCKS = tuple(f"{_W}{name}" for name in ("body", "tbl", "tr", "tc", "txbxContent", "hdr", "ftr", "footnote", "endnote"))


def _is_mark(element) -> bool:
    return element.tag == _MARK and element.get(f"{_W}uri") == _MARK_URI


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


def _splice(shell) -> None:
    for child in list(shell):
        if child.tag not in _WRAPPER_PROPERTIES:
            shell.addprevious(child)
    shell.getparent().remove(shell)


def _unwrap_direction(shell) -> None:
    if _cuts_a_field(shell):
        logger.info("[Word] 书写方向的外壳里只有半截域，保留原样，里面的字不翻译")
        return
    if next(shell.iter(f"{_W}t"), None) is not None:
        value = "rtl" if shell.get(f"{_W}val") == "rtl" else "ltr"
        for index, name in ((0, f"{etree.QName(shell).localname}-{value}"), (len(shell) + 1, "end")):
            shell.insert(index, etree.Element(_MARK, {f"{_W}uri": _MARK_URI, f"{_W}element": name}))
    _splice(shell)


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
    nodes = list(root.iter(*_ANNOTATIONS, *_DIRECTIONS))
    for node in nodes:
        if _is_mark(node):
            for child in list(node):  # 以前写出的成品：控制字符只在盘上有，读进来是空的
                node.remove(child)
        elif node.tag in _DIRECTIONS:
            _unwrap_direction(node)
        else:
            _splice(node)
    return bool(nodes)


def open_root(root, part) -> None:
    """打开一个部件：拆外壳、换掉用域写的超链接、拆行内控件（记在 part.opened_controls 上）。"""
    unwrap_root(root)
    convert_link_fields(root, lambda address: part.relate_to(address, LINK_TYPE, is_external=True))
    opened = open_inline_controls(root)
    if opened:
        part.opened_controls = opened


def drop_direction_marks(paragraph) -> None:
    """这一段（w:p）的文字换成译文了：原文的书写方向不再适用，去掉记号。文本框里的段落不算。"""
    for mark in [node for node in paragraph.iter(_MARK) if _is_mark(node)]:
        if next(mark.iterancestors(f"{_W}p"), None) is paragraph:
            mark.getparent().remove(mark)


def leading_direction_mark(run):
    """紧挨在 run（或它所在的超链接）前面的开头记号（有几个取最外层的）；没有返回 None。"""
    found, holder = None, run.getparent()
    node = (holder if holder.tag == f"{_W}hyperlink" else run).getprevious()
    while node is not None and _is_mark(node) and node.get(f"{_W}element") != "end":
        found, node = node, node.getprevious()
    return found


def fill_direction_marks(root) -> None:
    for mark in root.iter(_MARK):
        if _is_mark(mark) and len(mark) == 0:
            run = etree.SubElement(mark, f"{_W}r")
            etree.SubElement(run, f"{_W}t").text = _CONTROLS[mark.get(f"{_W}element")]


def _loses_text(shell) -> bool:
    """旧版本读不到这个外壳里的字，而且从成品上看不出来：外壳里有字、现在会拆、在段落或单元格里面。

    单元格整格判断有没有译文，漏了其中一段看不出来。别处套住整段、整张表的不算：旧版本整段没翻，补译会补上。
    """
    if _cuts_a_field(shell) or not any((node.text or "").strip() for node in shell.iter(f"{_W}t")):
        return False
    holder = next(shell.iterancestors(f"{_W}p", *_BLOCKS), None)
    return holder is not None and holder.tag in (f"{_W}p", f"{_W}tc")


#: 控件在新成品里也会套回去，看有没有控件分不出新旧：写出时在文档设置里记一个文档变量，界面上看不见
_CONTROLS_READ = "TranslatorInlineControlsRead"
#: 成品里这个文档变量表示：未接受的「移动」修订里的字已经读过、按「修订一起翻译」处理过。
_MOVES_READ = "TranslatorTrackedMovesRead"
_MOVES = (f"{_W}moveFrom", f"{_W}moveTo")
#: 文档设置里按标准必须排在文档变量后面的节点
_AFTER_VARIABLES = ("rsids", "attachedSchema", "themeFontLang", "clrSchemeMapping", "doNotIncludeSubdocsInStats",
                    "doNotAutoCompressPictures", "forceUpgrade", "captions", "readModeInkLockDown", "smartTagType",
                    "shapeDefaults", "doNotEmbedSmartTags", "decimalSymbol", "listSeparator")


def _note_variable(settings, name: str) -> None:
    variables = settings.find(f"{_W}docVars")
    if variables is None:
        variables = etree.SubElement(settings, f"{_W}docVars")
        later = [node for node in settings if not str(node.tag).startswith(_W) or node.tag[len(_W):] in _AFTER_VARIABLES]
        if later:
            later[0].addprevious(variables)
    if not any(item.get(f"{_W}name") == name for item in variables):
        etree.SubElement(variables, f"{_W}docVar", {f"{_W}name": name, f"{_W}val": "1"})


def note_moves_read(doc) -> None:
    """「修订一起翻译」写出的成品：有移动修订的记一笔，续译时才认得出不是旧版本写的。"""
    if next(doc.element.body.iter(*_MOVES), None) is not None:
        _note_variable(doc.settings.element, _MOVES_READ)


def output_may_miss_text(path, *, translate_revisions: bool = False) -> bool:
    """这份成品是不是旧版本写的、译文可能缺字：会翻译的部件里还有套着字的外壳（拆过再写出的没有），
    或者有带字的行内控件、又没记过读过控件，或者还有该换没换的超链接域。``translate_revisions``：这次要把修订一起翻译，
    成品里有移动修订、又没记过翻过的也算（当时没翻，旁边别的译文会被当成它的译文）。"""
    unread_control = controls_read = unread_move = moves_read = False
    with zipfile.ZipFile(path) as package:
        for name in package.namelist():
            if name == "word/settings.xml" or _TRANSLATED_PART_RE.fullmatch(name):
                try:
                    root = etree.fromstring(package.read(name), etree.XMLParser(resolve_entities=False))
                except etree.XMLSyntaxError:
                    continue  # 读不出的部件本来就不翻译
                if any(not _is_mark(shell) and _loses_text(shell) for shell in root.iter(*_ANNOTATIONS, *_DIRECTIONS)):
                    return True
                if any(map(may_hide_missing_text, convert_link_fields(root, lambda _address: "rId0"))):
                    return True
                if any(item.get(f"{_W}name") == _CONTROLS_READ for item in root.iter(f"{_W}docVar")):
                    controls_read = True
                if any(item.get(f"{_W}name") == _MOVES_READ for item in root.iter(f"{_W}docVar")):
                    moves_read = True
                if translate_revisions and name == "word/document.xml":
                    unread_move = any(next(item.iter(f"{_W}t", f"{_W}delText"), None) is not None for item in root.iter(*_MOVES))
                unread_control = unread_control or any(_is_readable_control(item) for item in root.iter(f"{_W}sdt"))
    return (unread_control and not controls_read) or (unread_move and not moves_read)


def _parts(doc):
    for part in doc.part.package.iter_parts():
        root = getattr(part, "element", None)  # 只有解析成 XML 的部件才有
        if root is not None:
            yield part, root


def unwrap_wrapper_tags(doc):
    """拆掉已解析部件里的外壳，原样返回 doc；写盘用 save_document。脚注、尾注由 word_embedded_text 自己拆。"""
    for part, root in _parts(doc):
        open_root(root, part)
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


def save_document(doc, path, *, source_edited: bool = False, working_copy: bool = False) -> None:
    """存盘：先把拆开的行内控件套回去，再填方向记号（填了以后控件里的字就和拆开时对不上了）。

    ``working_copy``：存的是翻译前的工作副本，链接是不是由域换来的还要记着。"""
    parts = [part for part in doc.part.package.iter_parts() if hasattr(part, "opened_controls")]
    for part in parts:
        close_inline_controls(part.opened_controls, source_edited=source_edited)
    if parts:
        _note_variable(doc.settings.element, _CONTROLS_READ)
    for _part, root in _parts(doc):
        fill_direction_marks(root)
        if not working_copy:
            forget_marks(root)
    doc.save(str(path))
