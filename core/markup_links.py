"""Word 里用域写的超链接（``HYPERLINK "地址"``）换成现在通用的 ``w:hyperlink``，指向不变。

域的结果按「一刷新就没了」一律不翻，可链接上显示的字刷新不会变，是作者自己写的，该翻。换成
``w:hyperlink`` 以后，读原文、写译文、保留链接都走已有的那一套。

只换看得懂的。这些原样留着，和以前一样不翻：目录条目（指向 ``_Toc`` 书签，或在目录之类更大的域里面，
Word 更新目录时会重写）、域里套域、带图片或注音的链接、修订里的链接、起止对不上的域。

换出来的链接带一个自己的记号：整句改写时靠它把链接留住（以前是域，本来就会留着）。写成品时去掉记号，
翻译前整理原文的工作副本里留着。
"""
from __future__ import annotations

import re
from collections.abc import Callable

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_RELATIONSHIPS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
LINK_TYPE = f"{_RELATIONSHIPS}/hyperlink"

#: 记号：值是原来的写法（complex / simple）
_MARK = "translatorField"

_VALUE = r'(?:"[^"]*"|[^\s"\\][^\s"]*)'  # 参数可以不带引号（WPS 常这样写）
_LINK_RE = re.compile(rf"\s*HYPERLINK((?:\s+(?:\\[lot]\s+{_VALUE}|\\[hn]|{_VALUE}))+)\s*", re.IGNORECASE)
_LINK_PART_RE = re.compile(rf"\\([lot])\s+({_VALUE})|\\([hn])(?=\s|$)|({_VALUE})", re.IGNORECASE)
_ADDRESS_RE = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.|mailto:)[!-~]+|[!-~]+@[!-~]+", re.IGNORECASE)
#: 域的开关 → w:hyperlink 的属性
_LINK_SWITCHES = {"l": "anchor", "o": "tooltip", "t": "tgtFrame"}
_SHOWN = frozenset(f"{_W}{name}" for name in ("r", "proofErr", "bookmarkStart", "bookmarkEnd"))
_CODE = frozenset((f"{_W}r", f"{_W}proofErr"))
#: 图片、注音：链接里有这些就不换
_NOT_TEXT = tuple(f"{_W}{name}" for name in ("drawing", "pict", "object", "ruby"))
#: 能直接装 w:hyperlink 的节点（行内内容控件里也可以）
_HOLDERS = (f"{_W}p", f"{_W}sdtContent")


def _target(address: str) -> str:
    """域代码里的地址 → 关系里的地址：反斜杠在域代码里写两遍；关系里不能有空格等字符。"""
    address = address.replace("\\\\", "\\")
    if re.match(r"[A-Za-z]:\\|\\\\", address):
        address = f"file:///{address}"
    return re.sub(r'%(?![0-9A-Fa-f]{2})|[\s<>"^`{|}]', lambda match: f"%{ord(match.group()):02X}", address)


def _new_link(holder, instruction: str, relate: Callable[[str], str]):
    """按域代码建一个空的 w:hyperlink；看不懂的写法、目录条目返回 None。"""
    match = _LINK_RE.fullmatch(instruction)
    if match is None:
        return None
    values: dict[str, str] = {}
    for switch, value, _flag, address in _LINK_PART_RE.findall(match.group(1)):
        if switch or address:
            key = switch.lower()
            if key in values:
                return None  # 两个地址：多半是没加引号的带空格地址
            values[key] = (value or address).strip('"').strip()
    if values.get("l", "").startswith("_Toc") or not (values.get("") or values.get("l")):
        return None
    link = holder.makeelement(f"{_W}hyperlink", nsmap={"r": _RELATIONSHIPS})
    if values.get(""):
        link.set(f"{{{_RELATIONSHIPS}}}id", relate(_target(values[""])))
    for switch, name in _LINK_SWITCHES.items():
        if values.get(switch):
            link.set(f"{_W}{name}", values[switch])
    return link


def _shows_only_text(nodes) -> bool:
    return any((text.text or "").strip() for node in nodes for text in node.iter(f"{_W}t")) and not any(
        True for node in nodes for _ in node.iter(*_NOT_TEXT)
    )


def _field_mark(run) -> str | None:
    """run 里只有一个域标记（和格式）时返回它的种类；没有域标记返回空串，混着别的返回 None。"""
    marks = run.findall(f"{_W}fldChar")
    if not marks:
        return ""
    if len(marks) > 1 or any(child is not marks[0] and child.tag != f"{_W}rPr" for child in run):
        return None
    return str(marks[0].get(f"{_W}fldCharType"))


def _put_link(holder, field: list, shown: list, instruction: str, relate: Callable[[str], str], form: str):
    """在原处放上链接，去掉域。书签挪到链接外面：整句改写时链接里的东西会清掉，书签不能丢。"""
    link = _new_link(holder, instruction, relate) if _shows_only_text(shown) else None
    if link is None:
        return None
    link.set(_MARK, form)
    field[0].addprevious(link)
    for node in shown:
        if node.tag == f"{_W}bookmarkStart":
            link.addprevious(node)
        elif node.tag != f"{_W}bookmarkEnd":
            link.append(node)
    for node in reversed([node for node in shown if node.tag == f"{_W}bookmarkEnd"]):
        link.addnext(node)
    for node in field:
        holder.remove(node)
    return link


def is_from_field(link) -> bool:
    return link.get(_MARK) is not None


def forget_marks(root) -> None:
    """写成品前去掉记号。"""
    for link in root.iter(f"{_W}hyperlink"):
        link.attrib.pop(_MARK, None)


def _convert_in(holder, relate: Callable[[str], str]) -> list:
    links = []
    machinery: list = []  # 域标记和域代码所在的 run
    shown: list = []  # 显示的字
    state = ""
    for child in list(holder):
        mark = _field_mark(child) if child.tag == f"{_W}r" else ""
        if mark is None:
            break  # 几个域标记挤在一个 run 里：后面的边界说不准，都不动
        if mark == "begin" and not state:
            machinery, shown, state = [child], [], "code"
        elif not state:
            if mark:
                break
            if child.tag == f"{_W}fldSimple" and all(node.tag in _SHOWN and not _field_mark(node) for node in child):
                links.append(_put_link(holder, [child], list(child), child.get(f"{_W}instr") or "", relate, "simple"))
        elif mark == "separate" and state == "code":
            machinery.append(child)
            state = "shown"
        elif mark == "end":
            machinery.append(child)
            code = "".join(node.text or "" for run in machinery for node in run.iter(f"{_W}instrText"))
            if state == "shown":
                links.append(_put_link(holder, machinery, shown, code, relate, "complex"))
            state = ""
        elif mark or child.tag not in (_SHOWN if state == "shown" else _CODE):
            break  # 域套着域、写法特别
        else:
            (machinery if state == "code" else shown).append(child)
    return [link for link in links if link is not None]


def only_link_fields(paragraph) -> bool:
    """这一段里的域全是写完整的超链接，没有目录条目。"""
    codes: list[str] = []
    for node in paragraph.iter(f"{_W}fldChar", f"{_W}instrText", f"{_W}delInstrText", f"{_W}fldSimple"):
        kind = node.get(f"{_W}fldCharType")
        if node.tag == f"{_W}fldSimple":
            codes.append(node.get(f"{_W}instr") or "")
        elif kind == "begin":
            codes.append("")
        elif kind is None:
            if not codes:
                return False  # 域从前面的段落开始
            codes[-1] += node.text or ""
    return bool(codes) and all(_LINK_RE.fullmatch(code) and "_Toc" not in code for code in codes)


def _bring_ends_back(root) -> None:
    """链接的结束标记落在下一段开头（在链接末尾按回车就会这样）：挪回链接那一段，不然两段都当成域、都不翻。"""
    for paragraph in root.iter(f"{_W}p"):
        following = paragraph.getnext()
        if following is None or following.tag != f"{_W}p":
            continue
        first = next((node for node in following if node.tag in _CODE and len(node)), None)
        if first is None or _field_mark(first) != "end":
            continue
        fields: list[str] = []  # 这一段里还没结束的域，各自的域代码
        for node in paragraph.iter(f"{_W}fldChar", f"{_W}instrText"):
            kind = node.get(f"{_W}fldCharType")
            if kind == "begin":
                fields.append("")
            elif kind == "end":
                fields = fields[:-1]
            elif kind is None and fields:
                fields[-1] += node.text or ""
        if len(fields) == 1 and _LINK_RE.fullmatch(fields[0]) and "_Toc" not in fields[0]:
            paragraph.append(first)


def convert_link_fields(root, relate: Callable[[str], str]) -> list:
    """root 里用域写的超链接换成 w:hyperlink，返回换出来的。``relate``：登记外部地址，返回关系编号。"""
    if not any(
        "HYPERLINK" in "".join((node.text or node.get(f"{_W}instr") or "") for node in paragraph).upper()
        for paragraph in _codes_by_paragraph(root)
    ):
        return []
    _bring_ends_back(root)
    holders = []
    depth = 0
    for node in root.iter(f"{_W}fldChar", *_HOLDERS):
        if node.tag == f"{_W}fldChar":
            depth = max(0, depth + {"begin": 1, "end": -1}.get(node.get(f"{_W}fldCharType"), 0))
        elif depth == 0:  # 整段在更大的域（目录、索引）里的不换
            holders.append(node)
    return [link for holder in holders for link in _convert_in(holder, relate)]


def _codes_by_paragraph(root):
    """每段的域代码节点；域代码常被拆到好几个 run 里，要合起来看。"""
    groups: dict = {}
    for node in root.iter(f"{_W}instrText", f"{_W}fldSimple"):
        groups.setdefault(next(node.iterancestors(f"{_W}p"), None), []).append(node)
    return groups.values()


def may_hide_missing_text(link) -> bool:
    """旧版本没翻这个链接上的字，而且从成品上看不出来：同一段还有别的字，或在按整格判断的单元格里。

    整段都是链接的不算，补译时会当成没翻的段落补上；显示的就是网址、邮箱的也不算，本来就不翻
    （fldSimple 除外：旧版本读一段的文字时读不到它，译文里会缺这个网址）。
    """
    text = "".join(node.text or "" for node in link.iter(f"{_W}t")).strip()
    if link.get(_MARK) != "simple" and (not any(char.isalpha() for char in text) or _ADDRESS_RE.fullmatch(text)):
        return False
    paragraph = next(link.iterancestors(f"{_W}p"), None)
    if paragraph is None:
        return False
    whole = "".join(node.text or "" for node in paragraph.iter(f"{_W}t")).strip()
    parent = paragraph.getparent()
    return whole != text or (parent is not None and parent.tag == f"{_W}tc")
