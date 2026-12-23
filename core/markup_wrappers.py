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
"""
from __future__ import annotations

import zipfile
from copy import deepcopy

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


def unwrap_root(root) -> bool:
    """拆掉 root 里的外壳，返回有没有拆过。"""
    if next(root.iter(*_ANNOTATIONS, *_DIRECTIONS), None) is None:
        return False
    etree.strip_elements(root, *_WRAPPER_PROPERTIES, with_tail=False)
    etree.strip_tags(root, *_ANNOTATIONS)
    for shell in list(root.iter(*_DIRECTIONS)):
        _unwrap_direction(shell)
    return True


def has_wrapper_tags(path) -> bool:
    """正文、脚注、页眉等任何一处还有没有该拆的外壳。

    拆过再写出的成品没有；有就是旧版本的成品，里面的译文可能缺字。
    """
    with zipfile.ZipFile(path) as package:
        for name in package.namelist():
            if name.startswith("word/") and name.endswith(".xml"):
                try:
                    root = parse_xml(package.read(name))
                except etree.XMLSyntaxError:
                    continue  # 读不出的部件本来就不翻译
                if any(not _cuts_a_field(shell) for shell in root.iter(*_ANNOTATIONS, *_DIRECTIONS)):
                    return True
    return False


def unwrap_wrapper_tags(doc):
    """拆掉正文、页眉页脚等已解析部件里的外壳，原样返回 doc。

    脚注、尾注在 python-docx 里只是一段字节，由 core/word_embedded_text.py 解析后自己调
    :func:`unwrap_root`。
    """
    for part in doc.part.package.iter_parts():
        root = getattr(part, "element", None)  # 只有解析成 XML 的部件才有
        if root is not None:
            unwrap_root(root)
    return doc
