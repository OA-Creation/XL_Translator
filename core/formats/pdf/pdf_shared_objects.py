"""装配好的译文 PDF：相同的对象只存一份。

逐页拼装（段落重排、原位替换、转 Word 的段、原样保留的页）时，pdfium 每导入一页都会把
这一页引用的字体、图片整份复制一遍。段落重排的单页是从整份结果里拆出来的，每页都带着
整份文档共用的那套中文字体，132 页就有 132 份一模一样的字体，1.7 MB 的原文拼出 105 MB。
这里用 PyMuPDF 存一遍，把内容完全相同的对象合成一个，不改任何一页的内容。

为什么不直接用 PyMuPDF 的 garbage=4：它找相同对象时拿每个对象和它前面的所有对象逐个比，再整轮
重复到不再合并为止（合了字体文件，下一轮才轮到引用它们的字体描述、字体……），对象数的平方乘轮数。
400 页原位替换的译文约 2 万个对象，比一遍要一分多钟（200 页 19 秒、100 页 6 秒，页数翻倍约慢四倍）；
双语对照每页带两份，更慢。_merge_duplicates 按同一套规则合并，只是先按内容分组再比，每轮线性；
合并完存盘只用 garbage=2（去掉没人引用的副本、压紧编号），存出的文件和 garbage=4 逐字节相同
（文件标识 /ID 的第二段每次存盘都重新生成，本来就不同）。"""

from __future__ import annotations

import hashlib
import os
import re
from collections import defaultdict
from pathlib import Path

from loguru import logger

# 对象文本里的间接引用「12 0 R」
_REF = re.compile(rb"(\d+) (\d+) R")


def merge_identical_objects(path: Path) -> bool:
    """把 ``path`` 里内容相同的对象合成一份，原地替换；变小了返回 True。

    PyMuPDF 属于「PDF 处理组件」，没装时（这时也不会有段落重排、原位替换的页）原样不动。
    合并失败也原样不动：文件只是大一些，内容没有问题。"""
    from core.formats.pdf.pdf_component import PdfComponentMissing, require_fitz

    try:
        fitz = require_fitz()
    except PdfComponentMissing as exc:
        logger.debug(f"[PDF] 没有 PDF 处理组件，装配结果不合并相同对象：{exc}")
        return False
    merged = path.with_name(f"{path.name}.merged")
    try:
        with fitz.open(str(path), filetype="pdf") as doc:
            pages = doc.page_count
            try:
                fast = _merge_duplicates(fitz, doc)
            except Exception as exc:  # noqa: BLE001 - 照旧让 PyMuPDF 自己比（慢，但结果一样）
                logger.opt(exception=exc).debug("[PDF] 按内容分组合并相同对象出错，改用 garbage=4")
                fast = False
            if fast:
                # 相同的对象已合并、引用都指向留下的那份：garbage=2 去掉没人引用的副本并压紧编号。
                doc.save(str(merged), garbage=2, deflate=True)
        if not fast:
            with fitz.open(str(path), filetype="pdf") as doc:
                # garbage=4：去掉没用到的对象，并把内容完全相同的对象（含字体、图片的数据流）合成一个。
                doc.save(str(merged), garbage=4, deflate=True)
        with fitz.open(str(merged), filetype="pdf") as check:
            if check.page_count != pages:
                raise RuntimeError(f"合并后页数不对：{check.page_count} ≠ {pages}")
        before, after = path.stat().st_size, merged.stat().st_size
        if after >= before:
            merged.unlink(missing_ok=True)
            return False
        os.replace(merged, path)
        logger.info(f"[PDF] 合并相同的字体、图片：{before / 1e6:.1f} MB → {after / 1e6:.1f} MB")
        return True
    except Exception as exc:  # noqa: BLE001 - the unmerged file is still a correct PDF
        logger.opt(exception=exc).warning("[PDF] 合并相同对象失败，保留未合并的文件")
        try:
            merged.unlink(missing_ok=True)
        except OSError as cleanup_exc:
            logger.debug(f"[PDF] 清理合并临时文件失败：{cleanup_exc!r}")
        return False


def _merge_duplicates(fitz, doc) -> bool:
    """在内存里把相同的对象合并：引用副本的地方都改指向编号最小的那份。做不了（有指向不存在
    对象的引用）返回 False，由调用方照旧用 garbage=4。

    规则和 MuPDF garbage=4 相同（pdf-write.c removeduplicateobjs / pdf_objcmp_deep）：只看从文件
    尾部能引用到的对象；两个对象相同 = 字典的键值一样（键的先后不论）、数据流的原始字节一样；页面
    对象从不合并；留编号最小的；合并一轮后引用变了，再来一轮，直到没有可合并的。MuPDF 拿每个对象和
    前面所有对象比；这里先按「对象文本里的字符（不计空白、不论先后）+ 数据流摘要」分组，只在组内
    用 MuPDF 自己的比较（pdf_objcmp_deep）确认，所以每轮是线性的。不论字符先后，是因为同样的字典
    键的先后可以不同（pdfium 存的键排好序，PyMuPDF 新建的按加入的先后），MuPDF 照样算相同。"""
    if doc.is_encrypted:
        return False
    mupdf = fitz.mupdf
    pdf = fitz._as_pdf_document(doc)
    size = doc.xref_length()
    # MuPDF 存盘前先把间接给出的 /Length 换成数字（bake_stream_length），比较时用的是换好的。
    length_name = mupdf.pdf_new_name("Length")
    for num in range(1, size):
        if doc.xref_is_stream(num):
            obj = mupdf.pdf_load_object(pdf, num)
            length = mupdf.pdf_dict_get(obj, length_name)
            if mupdf.pdf_is_indirect(length):
                mupdf.pdf_dict_put_int(obj, length_name, mupdf.pdf_to_int(length))
    texts: dict[int, bytes] = {}  # 对象文本；改了引用的对象下一轮重读
    parsed: dict[bytes, tuple[list[tuple[bytes, bytes]], bytes]] = {}
    digests: dict[int, bytes] = {}

    def parse(text: bytes) -> tuple[list[tuple[bytes, bytes]], bytes]:
        """文本里的引用；文本的字符组成（不计空白、不论先后，分组用）。"""
        got = parsed.get(text)
        if got is None:
            got = parsed[text] = (_REF.findall(text), bytes(sorted(text.translate(None, b" \t\r\n"))))
        return got

    def digest(num: int) -> bytes:
        """数据流原始字节的摘要；不是数据流的对象为空。"""
        if num not in digests:
            raw = doc.xref_stream_raw(num) if doc.xref_is_stream(num) else None
            digests[num] = b"" if raw is None else b"s" + hashlib.sha256(raw).digest()
        return digests[num]

    while True:
        reachable = _reachable(doc, size, texts, parse)
        if reachable is None:
            return False
        groups: dict[bytes, list[int]] = defaultdict(list)
        for num in sorted(reachable):
            groups[parse(texts[num])[1]].append(num)
        remap: dict[int, int] = {}
        for candidates in groups.values():
            if len(candidates) < 2:
                continue
            by_digest: dict[bytes, list[int]] = defaultdict(list)
            for num in candidates:
                by_digest[digest(num)].append(num)
            for nums in by_digest.values():
                if len(nums) < 2:
                    continue
                kept: list[tuple[int, object]] = []
                for num in nums:  # 从小到大：和 MuPDF 一样并到前面第一个相同的
                    obj = mupdf.pdf_load_object(pdf, num)
                    if doc.xref_get_key(num, "Type") != ("name", "/Page"):
                        same = next((other for other, other_obj in kept
                                     if mupdf.pdf_objcmp_deep(obj, other_obj) == 0), None)
                        if same is not None:
                            remap[num] = same
                            continue
                    kept.append((num, obj))
        if not remap:
            return True
        dups = {str(num).encode() for num in remap}
        for num in reachable:
            if num not in remap and any(ref in dups for ref, _gen in parse(texts[num])[0]):
                _relink(mupdf, pdf, mupdf.pdf_load_object(pdf, num), remap)
                del texts[num]
        _relink(mupdf, pdf, mupdf.pdf_trailer(pdf), remap)


def _reachable(doc, size: int, texts: dict[int, bytes], parse) -> set[int] | None:
    """从文件尾部能引用到的对象编号；顺带把还没读过的对象文本（数据流只含字典）读进 ``texts``。
    这两种返回 None、交回 garbage=4：引用指向不存在的对象（MuPDF 会先把它改成 null 再比，这里不仿）；
    引用带非 0 的代号（MuPDF 合并一轮后代号都归 0，这里改引用时也写 0，混着比会漏合并）。
    pdfium 存的文件都不会有。"""
    seen: set[int] = set()
    stack = [_REF.findall(doc.pdf_trailer(compressed=True).encode())]
    while stack:
        for ref, gen in stack.pop():
            num = int(ref)
            if gen != b"0" or not 0 < num < size:
                return None
            if num in seen:
                continue
            seen.add(num)
            text = texts.get(num)
            if text is None:
                text = texts[num] = doc.xref_object(num, compressed=True).encode()
                if text == b"null":
                    return None
            stack.append(parse(text)[0])
    return seen


def _relink(mupdf, pdf, obj, remap: dict[int, int]) -> None:
    """把 ``obj`` 里（含套在里面的字典、数组）指向副本的引用改指向留下的那份。"""
    if mupdf.pdf_is_dict(obj):
        for index in range(mupdf.pdf_dict_len(obj)):
            value = mupdf.pdf_dict_get_val(obj, index)
            if mupdf.pdf_is_indirect(value):
                target = remap.get(mupdf.pdf_to_num(value))
                if target is not None:
                    mupdf.pdf_dict_put(obj, mupdf.pdf_dict_get_key(obj, index), mupdf.pdf_new_indirect(pdf, target, 0))
            elif mupdf.pdf_is_dict(value) or mupdf.pdf_is_array(value):
                _relink(mupdf, pdf, value, remap)
    elif mupdf.pdf_is_array(obj):
        for index in range(mupdf.pdf_array_len(obj)):
            value = mupdf.pdf_array_get(obj, index)
            if mupdf.pdf_is_indirect(value):
                target = remap.get(mupdf.pdf_to_num(value))
                if target is not None:
                    mupdf.pdf_array_put(obj, index, mupdf.pdf_new_indirect(pdf, target, 0))
            elif mupdf.pdf_is_dict(value) or mupdf.pdf_is_array(value):
                _relink(mupdf, pdf, value, remap)
