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
"""
from __future__ import annotations

import re
import zipfile

from loguru import logger
from lxml import etree  # pyright: ignore[reportAttributeAccessIssue] lxml 没带类型存根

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


def output_may_miss_text(path) -> bool:
    """这份成品是不是旧版本写的、译文可能缺字：会翻译的部件里还有套着字的外壳。拆过再写出的没有。"""
    with zipfile.ZipFile(path) as package:
        for name in package.namelist():
            if _TRANSLATED_PART_RE.fullmatch(name):
                try:
                    root = etree.fromstring(package.read(name), etree.XMLParser(resolve_entities=False))
                except etree.XMLSyntaxError:
                    continue  # 读不出的部件本来就不翻译
                if any(not _is_mark(shell) and _loses_text(shell) for shell in root.iter(*_ANNOTATIONS, *_DIRECTIONS)):
                    return True
    return False


def _roots(doc):
    for part in doc.part.package.iter_parts():
        root = getattr(part, "element", None)  # 只有解析成 XML 的部件才有
        if root is not None:
            yield root


def unwrap_wrapper_tags(doc):
    """拆掉已解析部件里的外壳，原样返回 doc；写盘用 save_document。脚注、尾注由 word_embedded_text 自己拆。"""
    for root in _roots(doc):
        unwrap_root(root)
    return doc


def save_document(doc, path) -> None:
    for root in _roots(doc):
        fill_direction_marks(root)
    doc.save(str(path))
