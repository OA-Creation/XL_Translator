"""涂字前，把 PDF 里两个少用的「换行写字」命令换成等价写法。

PDF 的 ``'`` 和 ``"`` 命令是「换到下一行再写字」。PyMuPDF 1.28 涂字（apply_redactions）时会重写整页内容，
把用这两个命令写的字全丢掉，不管在不在涂抹范围里：涂一个词，整页没译的原文都可能没了。按 PDF 规范，
它们和 ``T*``、``Tj`` 的组合完全等价，换过以后就不会丢：

    (字) '            →  T* (字) Tj
    aw ac (字) "      →  aw Tw ac Tc T* (字) Tj

页上没有这两个命令时一个字节都不动。换完后字或位置有任何不同、或者出错，就恢复原样，和没有这一步时一样。
"""

from __future__ import annotations

import re

from loguru import logger

# 紧跟在字符串或空白后面的 ' 或 "：先用它快速排除，绝大多数页到这里就结束（字符串里的引号会误中，由 rewrite 逐个认）
_CANDIDATE = re.compile(rb"""[)>\x00\t\n\f\r ]['"]""")
_TOKEN = re.compile(
    rb"""(?P<space>[\x00\t\n\f\r ]+|%[^\r\n]*)|(?P<open>\()|(?P<hex><(?!<)[^>]*>)"""
    rb"""|(?P<mark><<|>>|[\[\]{}])|(?P<word>/?[^\x00\t\n\f\r ()<>\[\]{}/%]+|/)""")
_PAREN = re.compile(rb"\\.|[()]", re.DOTALL)
# 内嵌图片的结尾 EI 前面不一定有空白；后面跟着一小段正常文本才算，免得误认图片数据
_IMAGE_END = re.compile(rb"EI(?=\Z|[\x00\t\n\f\r ](?:[\t\n\f\r\x20-\x7e]{5}|[\t\n\f\r\x20-\x7e]{0,4}\Z))")
_REFERENCE = re.compile(r"(\d+)\s+\d+\s+R\b")
_NUMBER = re.compile(rb"[-+]?(?:\d+\.?\d*|\.\d+)\Z")


def _string_end(data: bytes, start: int) -> int:
    """``start`` 处的 ``(`` 对应的 ``)`` 之后的位置。"""
    depth = 0
    for match in _PAREN.finditer(data, start):
        if match[0] == b"(":
            depth += 1
        elif match[0] == b")":
            depth -= 1
            if not depth:
                return match.end()
    raise ValueError("unterminated string")


def rewrite(data: bytes) -> bytes:
    """内容流里的 ``'`` 和 ``"`` 换成等价写法；没有时原样返回。读不到头的内容抛 ValueError。"""
    if not _CANDIDATE.search(data):
        return data
    out: list[bytes] = []
    copied = pos = 0
    operands: list[tuple[str, int, int]] = []  # 当前命令前面的参数：种类、起点、终点
    while pos < len(data):
        match = _TOKEN.match(data, pos)
        if match is None:  # 多余的 ) 或 >：MuPDF 不理它
            pos += 1
            continue
        kind, start, pos = str(match.lastgroup), pos, match.end()
        if kind == "space":
            continue
        if kind == "open":
            pos = _string_end(data, start)
        if kind in ("open", "hex"):
            operands.append(("string", start, pos))
            continue
        word = data[start:pos]
        if kind == "mark" or word.startswith(b"/"):
            operands.append(("other", start, pos))
            continue
        if _NUMBER.match(word):
            operands.append(("number", start, pos))
            continue
        if word in (b"true", b"false", b"null"):
            operands.append(("other", start, pos))
            continue
        texts = [item for item in operands if item[0] == "string"]
        numbers = [data[a:b] for kind, a, b in operands if kind == "number"]
        if texts and (word == b"'" or word == b'"' and len(numbers) >= 2):
            # 参数写多了时和 MuPDF 一样：字取最后一个，间距取最前两个
            spacing = b"" if word == b"'" else numbers[0] + b" Tw " + numbers[1] + b" Tc "
            text = data[texts[-1][1]:texts[-1][2]]
            out += [data[copied:operands[0][1]], b" ", spacing, b"T* ", text, b" Tj "]
            copied = pos
        elif word == b"ID":  # 内嵌图片的数据不是命令，跳到 EI
            header = data[operands[0][1]:start] if operands else b""
            if b"A85" in header or b"ASCII85Decode" in header:  # 这种数据里什么字符都有，自带结尾 ~>
                pos = max(pos, data.find(b"~>", pos))
            end = _IMAGE_END.search(data, pos)
            if end is None:
                raise ValueError("unterminated inline image")
            pos = end.end()
        operands = []
    out.append(data[copied:])
    return b"".join(out)


def _drawn_text(page) -> list:
    """页上每个字：是什么字、多大、在哪、什么颜色、看不看得见。"""
    return [(span["type"], round(span["size"], 2), span["color"], span["opacity"], char[0], char[1],
             round(char[2][0], 2), round(char[2][1], 2))
            for span in page.get_texttrace() for char in span["chars"]]


def _forms(page) -> list[int]:
    """页上用到的全部表单（Form XObject），包括套在别的表单里的。

    page.get_xobjects() 碰到看过的表单就停，排在后面的会漏，所以自己接着往下找。"""
    doc = page.parent
    found = dict.fromkeys(item[0] for item in page.get_xobjects())
    waiting = [page.xref, *found]
    while waiting:
        kind, value = doc.xref_get_key(waiting.pop(), "Resources/XObject")
        if kind == "xref":
            value = doc.xref_object(int(value.split()[0]))
        elif kind != "dict":
            continue
        for xref in map(int, _REFERENCE.findall(value)):
            try:
                nested = xref not in found and doc.xref_get_key(xref, "Subtype")[1] == "/Form"
            except Exception as exc:  # noqa: BLE001 - 指向不存在的对象：跳过这一条，别的照样找
                logger.debug(f"[PDF] 第 {page.number + 1} 页的资源 {xref} 读不了，跳过：{exc!r}")
                continue
            if nested:
                found[xref] = None
                waiting.append(xref)
    return list(found)


def _replace_stream(doc, xref: int, data: bytes) -> None:
    # compress=0：默认的压缩会留下旧的 DecodeParms，写进去的内容就读不出来了
    doc.update_stream(xref, data, compress=0)
    if doc.xref_stream(xref) != data:
        raise ValueError(f"stream {xref} did not survive the update")


def _try_rewrite(data: bytes, page) -> bytes:
    """读不到头的那一段照原样留着，不连累页上别的内容。"""
    try:
        return rewrite(data)
    except ValueError as exc:
        logger.warning(f"[PDF] 第 {page.number + 1} 页有一段内容读不到头，换行写字命令没换：{exc}")
        return data


def keep_text_when_redacting(page) -> bool:
    """在涂字（apply_redactions，包括只删线的）之前调用；返回这一页有没有改写。"""
    doc = page.parent
    undo: list[tuple[int, bytes]] = []
    contents = None
    try:
        # 一条命令可以跨两段内容流，所以整页合起来看；表单（Form XObject）各看各的
        merged = page.read_contents()
        body = _try_rewrite(merged, page)
        forms = {}
        for xref in _forms(page):
            old = doc.xref_stream(xref) or b""
            new = _try_rewrite(old, page)
            if new != old:
                forms[xref] = (old, new)
        if body == merged and not forms:
            return False
        before = _drawn_text(page)
        for xref, (old, new) in forms.items():
            undo.append((xref, old))
            _replace_stream(doc, xref, new)
        if body != merged:
            contents = doc.xref_get_key(page.xref, "Contents")
            # 写进新的内容流：原来那段可能和别的页共用
            fresh = doc.get_new_xref()
            doc.update_object(fresh, "<<>>")
            doc.update_stream(fresh, body, new=True)
            page.set_contents(fresh)
        if _drawn_text(page) != before:
            raise ValueError("text changed after rewriting")
        return True
    except Exception as exc:  # noqa: BLE001 - 这一步只是补救，做不成就照原来的走
        logger.warning(f"[PDF] 第 {page.number + 1} 页的换行写字命令没换成，照原样处理：{exc!r}")
        if contents is not None:
            doc.xref_set_key(page.xref, "Contents", contents[1])
        for xref, old in undo:
            try:
                _replace_stream(doc, xref, old)
            except Exception as failed:  # noqa: BLE001 - 一个写不回，别的照样还原
                logger.warning(f"[PDF] 第 {page.number + 1} 页的表单 {xref} 没能还原：{failed!r}")
        return False
