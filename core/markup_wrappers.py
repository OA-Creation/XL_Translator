"""Word 里套在文字外面的外壳标签：智能标记（``w:smartTag``）、自定义 XML（``w:customXml``）、
书写方向（``w:dir`` / ``w:bdo``）。

Word 2003/2007 会自动给日期、尺寸、地名套上智能标记，一处可以套好几层。它们不影响显示，
但 python-docx 只看段落的直接子节点：套在里面的字读不到、不送翻译，只输出译文时还会被挤到
句尾。自定义 XML 同理，还能套住整段、整张表。

打开文档后先把外壳拆掉，里面的 run、段落原样留在原位（格式都在它们自己身上），后面的抽取、
写回、复核就都按普通文字处理。新版 Word 打开时本来也会丢掉自定义 XML 外壳。没有这些标签的
文档一个节点都不动。

书写方向的外壳会改变里面文字的显示顺序，不能一拆了之。ISO/IEC 29500 规定它等同于在里面的
文字前后加一对方向控制字符，所以拆之前先把这对字符写进首尾的文字里，显示顺序照旧。
"""
from __future__ import annotations

from lxml import etree  # pyright: ignore[reportAttributeAccessIssue] lxml 没带类型存根

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DIRECTIONS = (f"{_W}dir", f"{_W}bdo")
_WRAPPERS = (f"{_W}smartTag", f"{_W}customXml", *_DIRECTIONS)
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


def _keep_direction(root) -> None:
    """把书写方向的外壳换成等效的控制字符。先里后外，嵌套时才能一层套一层。"""
    for shell in reversed(list(root.iter(*_DIRECTIONS))):
        texts = list(shell.iter(f"{_W}t"))
        if not texts:
            continue
        opening = _OPENING.get((shell.tag, shell.get(f"{_W}val"))) or _OPENING[shell.tag, "ltr"]
        texts[0].text = opening + (texts[0].text or "")
        texts[-1].text = (texts[-1].text or "") + _CLOSING


def unwrap_root(root) -> bool:
    """拆掉 root 里的外壳，返回有没有拆过。"""
    if next(root.iter(*_WRAPPERS), None) is None:
        return False
    _keep_direction(root)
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
    return doc
