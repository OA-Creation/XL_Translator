"""PDF 转 Word 后，已经是标准 Unicode 字符、却还标着 Symbol 这类符号字体的字，换成旁边正文的字体
（反馈 #38 标书第 83 页）。

Word 导出的 PDF 里，项目符号「•」画在 SymbolMT 里。pdf2docx 读出来是标准的 U+2022，字体照抄成
Symbol。Symbol 是按自己的编码排字的符号字体，U+2022 不在它的字表里，Word 把这个圆点画成小方框。
字既然已经是标准字符，就不需要符号字体：换成同一段里挨着的正文的字体（没有正文就去掉，用默认字体）。

符号字体按一个字节编码：U+00FF 以内的字（Wingdings 的「l」是实心圆点）和私用区的字（Word 文档里 Symbol
的圆点 U+F0B7）只有在符号字体里才画得对，不动。
"""
from __future__ import annotations

from pathlib import Path

from loguru import logger

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
#: 按自己编码排字的符号字体
_SYMBOL_FONTS = ("symbol", "wingding", "webding", "dingbat")
_SLOTS = (f"{_W}ascii", f"{_W}hAnsi")


def _symbol_fonts(run):
    fonts = run.find(f"{_W}rPr/{_W}rFonts")
    if fonts is None:
        return None
    if any(word in str(fonts.get(slot) or "").lower() for slot in _SLOTS for word in _SYMBOL_FONTS):
        return fonts
    return None


def _text(run) -> str:
    return "".join(node.text or "" for node in run.iter(f"{_W}t"))


def _outside_symbol_encoding(text: str) -> bool:
    """每个字都不可能是符号字体自己编码里的字：符号字体按一个字节编码，只有 U+0000–U+00FF 和
    私用区（U+F000–U+F0FF）才可能是它的字（Wingdings 的「l」是实心圆点，不能换字体）。"""
    return all(ord(char) > 0xFF and not 0xE000 <= ord(char) <= 0xF8FF for char in text if not char.isspace())


def _neighbour_fonts(run):
    """同一段里离它最近的、有字又不是符号字体的 run 的字体（先往后找，再往前找）。"""
    for siblings in (run.itersiblings(), run.itersiblings(preceding=True)):
        for other in siblings:
            if other.tag == f"{_W}r" and _text(other).strip() and _symbol_fonts(other) is None:
                return other.find(f"{_W}rPr/{_W}rFonts")
    return None


def unicode_out_of_symbol_fonts(docx_path: Path, _pdf_path: Path | None = None) -> int:
    """标着符号字体的标准 Unicode 字改用旁边正文的字体，返回改了几处。"""
    from docx import Document

    doc = Document(str(docx_path))
    changed = 0
    for run in doc.element.body.iter(f"{_W}r"):
        fonts = _symbol_fonts(run)
        text = _text(run)
        if fonts is None or not text.strip() or not _outside_symbol_encoding(text):
            continue
        neighbour = _neighbour_fonts(run)
        for slot in _SLOTS:
            value = neighbour.get(slot) if neighbour is not None else None
            if value:
                fonts.set(slot, value)
            elif slot in fonts.attrib:
                del fonts.attrib[slot]
        changed += 1
    if changed:
        doc.save(str(docx_path))
        logger.info(f"[PDF] {changed} 处已是标准字符的符号（如项目符号 •）不再用 Symbol 这类符号字体")
    return changed
