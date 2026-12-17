"""PDF 图像翻译页说明页、命名目标（Named Destinations）与书签（Outlines）。

不附复核页时，在输出 PDF 第 1 页插入「图像翻译页说明」，提醒用户图像重绘页的数字必须与原文核对，
并列出可点击的原文页码条目；同时为每页写入书签。

命名目标写在 ``/Catalog /Names /Dests`` 名字树里，直接指向目标页对象（``<page_xref> 0 R``），
说明页链接与书签都通过 ``/GoTo`` 引用同一个命名目标（不写死页码索引），因此用户事后删除 PDF 里的
其它页面、保存并重新打开后，所有跳转与书签仍然落到正确页面。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any

from loguru import logger

from core.formats.pdf.pdf_component import lazy_fitz
from core.formats.pdf.pdf_vector.fonts import FontSet

fitz = lazy_fitz()

NOTICE_TITLE = "图像翻译页说明"
NOTICE_CONTINUATION_TITLE = "图像翻译页说明（续）"
NOTICE_BODY = (
    "以下页面采用图像重绘方式翻译，译图中的数字、金额、日期与编号等内容必须与原文逐一核对。"
    "点击下方条目可跳转到对应页面。"
)
DEST_PREFIX = "xlt-src-p"

_PAGE_WIDTH, _PAGE_HEIGHT = 595.0, 842.0
_MARGIN_X, _MARGIN_TOP, _MARGIN_BOTTOM = 54.0, 54.0, 54.0
_CONTENT_WIDTH = _PAGE_WIDTH - 2.0 * _MARGIN_X

_COLOR_TITLE, _COLOR_SUBTITLE, _COLOR_RULE = (0.11, 0.13, 0.17), (0.28, 0.31, 0.37), (0.85, 0.87, 0.90)
_COLOR_WARN_BG, _COLOR_WARN_BORDER = (0.996, 0.965, 0.910), (0.93, 0.81, 0.62)
_COLOR_WARN_ACCENT, _COLOR_WARN_TEXT = (0.84, 0.45, 0.06), (0.24, 0.17, 0.08)
_COLOR_LINK = (0.07, 0.35, 0.72)

_XREF_RE = re.compile(r"^\s*(\d+)\s+\d+\s+R\b")
_INDIRECT_REF_AT_RE = re.compile(r"(\d+)\s+(\d+)\s+R(?=$|[\s\[\]<>()/%])")
_WS_COMMENT_RE = re.compile(r"(?:[ \t\r\n\x0c\x00]+|%[^\r\n]*)*")
_ATOM_RE = re.compile(r"[^\s\[\]<>()/%]+")
_LITERAL_ESC_RE = re.compile(r"\\(\r\n|\r|\n|[0-7]{1,3}|.)")
_SIMPLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "(": "(", ")": ")", "\\": "\\"}


def format_entry_title(source_page: int, label: str = "") -> str:
    """格式化书签与说明页条目标题：「原文第 N 页：label」，label 为空时去掉冒号部分。"""
    if isinstance(source_page, bool) or not isinstance(source_page, int) or source_page < 1:
        raise ValueError(f"source_page must be an integer >= 1, got {source_page!r}")
    clean_label = " ".join(str(label or "").split())
    return f"原文第 {source_page} 页：{clean_label}" if clean_label else f"原文第 {source_page} 页"


def add_page_anchor(doc: Any, page: Any, source_page: int, label: str = "") -> str:
    """为 ``page`` 注册指向页对象的命名目标，并添加指向同一命名目标的书签。"""
    title = format_entry_title(source_page, label)
    page_xref = int(getattr(page, "xref", 0) or 0)
    if page_xref <= 0:
        raise ValueError(f"page must have a positive PDF object xref, got {page_xref!r}")

    existing_dests = _read_dests_tree(doc)
    taken = _collect_taken_dest_names(doc, existing_dests)
    dest_name = f"{DEST_PREFIX}{source_page}"
    suffix = 2
    while dest_name in taken:
        dest_name = f"{DEST_PREFIX}{source_page}-{suffix}"
        suffix += 1

    existing_dests[dest_name.encode("utf-8")] = f"[{page_xref} 0 R /Fit]"
    _write_dests_tree(doc, existing_dests)
    _append_outline_item(doc, title, dest_name)
    return dest_name


def build_notice_page(doc: Any, entries: Sequence[Mapping[str, Any]]) -> Any:
    """在 ``doc`` 索引 0 处插入「图像翻译页说明」页，条目通过命名目标 GoTo 跳转。"""
    normalized: list[tuple[str, str]] = []
    for item in entries:
        title = format_entry_title(item["source_page"], str(item.get("label", "") or ""))
        dest_name = str(item.get("dest_name", "") or "").strip()
        if not dest_name:
            raise ValueError(f"entry for source_page={item['source_page']!r} is missing a non-empty dest_name")
        normalized.append((dest_name, title))

    sample = "\n".join(
        [NOTICE_TITLE, NOTICE_CONTINUATION_TITLE, NOTICE_BODY, "需核对页面（共 0123456789 页）"]
        + [title for _, title in normalized]
    )
    font_name, font_file, font_buffer, font_obj = _select_notice_font(sample)

    tmp = fitz.open()
    placements: list[tuple[int, tuple[float, float, float, float], str]] = []
    try:
        page_idx = 0
        page, y = _start_notice_page(tmp, True, len(normalized), font_name, font_file, font_buffer, font_obj)
        entry_fs, entry_lh, entry_gap = 11.5, 18.0, 6.0
        text_left, text_width = _MARGIN_X + 12.0, _CONTENT_WIDTH - 12.0

        for dest_name, title in normalized:
            lines = _wrap_text(title, font_obj, entry_fs, text_width)
            if y + len(lines) * entry_lh > _PAGE_HEIGHT - _MARGIN_BOTTOM:
                page_idx += 1
                page, y = _start_notice_page(tmp, False, len(normalized), font_name, font_file, font_buffer, font_obj)

            block_top, max_line_w = y, 0.0
            page.draw_circle(fitz.Point(_MARGIN_X + 4.0, y + entry_fs * 0.62), 2.0, color=_COLOR_LINK, fill=_COLOR_LINK)
            for line in lines:
                baseline_y = y + entry_fs
                page.insert_text(
                    fitz.Point(text_left, baseline_y), line, fontname=font_name, fontsize=entry_fs, color=_COLOR_LINK
                )
                line_w = min(text_width, float(font_obj.text_length(line, fontsize=entry_fs)))
                max_line_w = max(max_line_w, line_w)
                page.draw_line(
                    fitz.Point(text_left, baseline_y + 2.0), fitz.Point(text_left + line_w, baseline_y + 2.0),
                    color=_COLOR_LINK, width=0.6,
                )
                y += entry_lh

            rect = (
                _MARGIN_X, max(0.0, block_top - 2.0),
                min(_PAGE_WIDTH - _MARGIN_X, text_left + max_line_w + 6.0), min(_PAGE_HEIGHT, y + 1.0),
            )
            placements.append((page_idx, rect, dest_name))
            y += entry_gap

        try:
            tmp.subset_fonts()
        except Exception as exc:  # noqa: BLE001 - subsetting is a size optimization only
            logger.debug(f"[PDF] 说明页字体子集化跳过：{exc!r}")
        doc.insert_pdf(tmp, start_at=0)
    finally:
        tmp.close()

    _invalidate_resolved_names_cache(doc)
    for page_offset, rect, dest_name in placements:
        _add_named_goto_link(doc, doc[page_offset], rect, dest_name)
    return doc[0]


# ── 说明页字体与排版 ────────────────────────────────────────────────────────


def _select_notice_font(sample_text: str) -> tuple[str, str | None, bytes | None, Any]:
    try:
        choice = FontSet(target_lang="zh").pick(sample_text)
    except Exception as exc:  # noqa: BLE001 - fall back to bundled CJK font
        logger.debug(f"[PDF] 说明页查找系统 CJK 字体失败，回退内置字体：{exc!r}")
        choice = None
    if choice is not None:
        return choice.name, str(choice.path), None, choice.font
    cjk_font = fitz.Font("cjk")
    return "XLTNoticeCJK", None, bytes(cjk_font.buffer), cjk_font


def _wrap_text(text: str, font_obj: Any, fontsize: float, max_width: float) -> list[str]:
    if not text:
        return [""]
    lines: list[str] = []
    current = ""
    for ch in text:
        if ch == "\n":
            lines.append(current)
            current = ""
        elif current and float(font_obj.text_length(current + ch, fontsize=fontsize)) > max_width:
            lines.append(current)
            current = ch
        else:
            current += ch
    if current or not lines:
        lines.append(current)
    return lines


def _start_notice_page(
    tmp_doc: Any, is_first: bool, entry_count: int,
    font_name: str, font_file: str | None, font_buffer: bytes | None, font_obj: Any,
) -> tuple[Any, float]:
    page = tmp_doc.new_page(width=_PAGE_WIDTH, height=_PAGE_HEIGHT)
    if font_file is not None:
        page.insert_font(fontname=font_name, fontfile=font_file)
    elif font_buffer is not None:
        page.insert_font(fontname=font_name, fontbuffer=font_buffer)

    y = _MARGIN_TOP
    title, title_fs = (NOTICE_TITLE, 18.0) if is_first else (NOTICE_CONTINUATION_TITLE, 14.0)
    page.insert_text(fitz.Point(_MARGIN_X, y + title_fs), title, fontname=font_name, fontsize=title_fs, color=_COLOR_TITLE)
    y += title_fs + 12.0
    page.draw_line(fitz.Point(_MARGIN_X, y), fitz.Point(_PAGE_WIDTH - _MARGIN_X, y), color=_COLOR_RULE, width=0.8)
    y += 16.0
    if not is_first:
        return page, y

    body_fs, body_lh, pad_x, pad_y = 11.0, 17.5, 14.0, 12.0
    body_lines = _wrap_text(NOTICE_BODY, font_obj, body_fs, _CONTENT_WIDTH - 2.0 * pad_x - 4.0)
    box_h = len(body_lines) * body_lh + 2.0 * pad_y
    page.draw_rect(
        fitz.Rect(_MARGIN_X, y, _PAGE_WIDTH - _MARGIN_X, y + box_h), color=_COLOR_WARN_BORDER, fill=_COLOR_WARN_BG, width=0.8
    )
    page.draw_rect(
        fitz.Rect(_MARGIN_X, y, _MARGIN_X + 3.5, y + box_h), color=_COLOR_WARN_ACCENT, fill=_COLOR_WARN_ACCENT, width=0.0
    )
    text_y = y + pad_y
    for line in body_lines:
        page.insert_text(
            fitz.Point(_MARGIN_X + pad_x + 2.0, text_y + body_fs), line, fontname=font_name, fontsize=body_fs, color=_COLOR_WARN_TEXT
        )
        text_y += body_lh

    y += box_h + 22.0
    section = f"需核对页面（共 {entry_count} 页）" if entry_count else "需核对页面"
    page.insert_text(fitz.Point(_MARGIN_X, y + 12.0), section, fontname=font_name, fontsize=12.0, color=_COLOR_SUBTITLE)
    return page, y + 26.0


# ── PDF 命名目标树（/Names /Dests） ─────────────────────────────────────────


def _invalidate_resolved_names_cache(doc: Any) -> None:
    if hasattr(doc, "_resolved_names"):
        try:
            delattr(doc, "_resolved_names")
        except AttributeError as exc:
            logger.debug(f"[PDF] 清理 _resolved_names 缓存跳过：{exc!r}")


def _collect_taken_dest_names(doc: Any, existing_dests: Mapping[bytes, str]) -> set[str]:
    taken = {raw.decode("utf-8", errors="ignore") or raw.decode("latin-1") for raw in existing_dests}
    legacy_kind, legacy_val = doc.xref_get_key(doc.pdf_catalog(), "Dests")
    legacy_dict = legacy_val if legacy_kind == "dict" else ""
    if legacy_kind == "xref" and (legacy_xref := _parse_xref(legacy_val)) is not None:
        legacy_dict = doc.xref_object(legacy_xref, compressed=True)
    if legacy_dict:
        taken.update(_parse_pdf_dict_items(legacy_dict))
    return taken


def _read_dests_tree(doc: Any) -> dict[bytes, str]:
    kind, val = doc.xref_get_key(doc.pdf_catalog(), "Names/Dests")
    entries: dict[bytes, str] = {}
    if kind in ("xref", "dict"):
        _collect_name_tree_node(doc, kind, val, entries, visited=set())
    return entries


def _collect_name_tree_node(
    doc: Any, kind: str, val: str, out: dict[bytes, str], visited: set[int]
) -> None:
    if kind == "xref":
        xref = _parse_xref(val)
        if xref is None or xref in visited:
            return
        visited.add(xref)
        names_arr = _resolve_array_string(doc, *doc.xref_get_key(xref, "Names"))
        kids_arr = _resolve_array_string(doc, *doc.xref_get_key(xref, "Kids"))
    elif kind == "dict":
        fields = _parse_pdf_dict_items(val)
        names_arr = _resolve_array_string(
            doc, "xref" if _parse_xref(fields.get("Names", "")) else "array", fields.get("Names", "")
        )
        kids_arr = _resolve_array_string(
            doc, "xref" if _parse_xref(fields.get("Kids", "")) else "array", fields.get("Kids", "")
        )
    else:
        return

    if names_arr:
        items = _parse_pdf_container(names_arr, "[", "]")
        for idx in range(0, len(items) - 1, 2):
            key_bytes = _decode_pdf_string_object(items[idx])
            if key_bytes is not None:
                out[key_bytes] = items[idx + 1].strip()
    for item in _parse_pdf_container(kids_arr, "[", "]") if kids_arr else ():
        stripped = item.strip()
        if _parse_xref(stripped) is not None:
            _collect_name_tree_node(doc, "xref", stripped, out, visited)
        elif stripped.startswith("<<"):
            _collect_name_tree_node(doc, "dict", stripped, out, visited)


def _resolve_array_string(doc: Any, kind: str, val: str) -> str:
    if kind == "array" and val.lstrip().startswith("["):
        return val
    if kind == "xref" and (xref := _parse_xref(val)) is not None:
        return doc.xref_object(xref, compressed=True)
    return ""


def _write_dests_tree(doc: Any, entries: Mapping[bytes, str]) -> None:
    tokens = [
        tok
        for key_bytes, target_raw in sorted(entries.items(), key=lambda item: item[0])
        for tok in (_pdf_string_token(key_bytes), target_raw)
    ]
    cat = doc.pdf_catalog()
    dests_kind, dests_val = doc.xref_get_key(cat, "Names/Dests")
    dests_xref = _parse_xref(dests_val) if dests_kind == "xref" else None
    if dests_xref is None:
        dests_xref = doc.get_new_xref()
    doc.update_object(dests_xref, f"<< /Names [ {' '.join(tokens)} ] >>")

    names_kind, names_val = doc.xref_get_key(cat, "Names")
    if names_kind == "xref" and (names_xref := _parse_xref(names_val)) is not None:
        doc.xref_set_key(names_xref, "Dests", f"{dests_xref} 0 R")
    elif names_kind == "dict":
        doc.xref_set_key(cat, "Names/Dests", f"{dests_xref} 0 R")
    else:
        names_xref = doc.get_new_xref()
        doc.update_object(names_xref, f"<< /Dests {dests_xref} 0 R >>")
        doc.xref_set_key(cat, "Names", f"{names_xref} 0 R")
    _invalidate_resolved_names_cache(doc)


# ── PDF 书签（/Outlines）与命名目标链接注释（/Subtype /Link） ───────────────


def _append_outline_item(doc: Any, title: str, dest_name: str) -> int:
    cat = doc.pdf_catalog()
    out_kind, out_val = doc.xref_get_key(cat, "Outlines")
    outlines_xref = _parse_xref(out_val) if out_kind == "xref" else None
    if outlines_xref is None:
        outlines_xref = doc.get_new_xref()
        doc.update_object(outlines_xref, out_val if out_kind == "dict" else "<< /Type /Outlines >>")
        doc.xref_set_key(cat, "Outlines", f"{outlines_xref} 0 R")

    item_xref = doc.get_new_xref()
    title_hex = "<" + (b"\xfe\xff" + title.encode("utf-16-be")).hex().upper() + ">"
    action = f"<< /Type /Action /S /GoTo /D {_pdf_string_token(dest_name.encode('utf-8'))} >>"
    last_kind, last_val = doc.xref_get_key(outlines_xref, "Last")
    last_xref = _parse_xref(last_val) if last_kind == "xref" else None

    if last_xref is not None:
        doc.update_object(
            item_xref, f"<< /Title {title_hex} /Parent {outlines_xref} 0 R /Prev {last_xref} 0 R /A {action} >>"
        )
        doc.xref_set_key(last_xref, "Next", f"{item_xref} 0 R")
        doc.xref_set_key(outlines_xref, "Last", f"{item_xref} 0 R")
        count_kind, count_val = doc.xref_get_key(outlines_xref, "Count")
        if count_kind == "int":
            cur = int(count_val)
            doc.xref_set_key(outlines_xref, "Count", str(cur - 1 if cur < 0 else cur + 1))
        else:
            doc.xref_set_key(outlines_xref, "Count", str(_count_top_level_outlines(doc, outlines_xref)))
    else:
        doc.update_object(item_xref, f"<< /Title {title_hex} /Parent {outlines_xref} 0 R /A {action} >>")
        doc.xref_set_key(outlines_xref, "Type", "/Outlines")
        doc.xref_set_key(outlines_xref, "First", f"{item_xref} 0 R")
        doc.xref_set_key(outlines_xref, "Last", f"{item_xref} 0 R")
        doc.xref_set_key(outlines_xref, "Count", "1")
    return item_xref


def _count_top_level_outlines(doc: Any, outlines_xref: int) -> int:
    first_kind, first_val = doc.xref_get_key(outlines_xref, "First")
    cur = _parse_xref(first_val) if first_kind == "xref" else None
    count, seen = 0, set()
    while cur is not None and cur not in seen:
        seen.add(cur)
        count += 1
        next_kind, next_val = doc.xref_get_key(cur, "Next")
        cur = _parse_xref(next_val) if next_kind == "xref" else None
    return max(1, count)


def _add_named_goto_link(
    doc: Any, page: Any, rect: tuple[float, float, float, float], dest_name: str
) -> int:
    x0, y0, x1, y1 = rect
    page_h = float(page.rect.height)
    dest_tok = _pdf_string_token(dest_name.encode("utf-8"))
    annot_xref = doc.get_new_xref()
    doc.update_object(
        annot_xref,
        f"<< /Type /Annot /Subtype /Link /Rect [{x0:.2f} {page_h - y1:.2f} {x1:.2f} {page_h - y0:.2f}] "
        f"/Border [0 0 0] /A << /Type /Action /S /GoTo /D {dest_tok} >> >>",
    )
    annots_str = _resolve_array_string(doc, *doc.xref_get_key(page.xref, "Annots"))
    existing = _parse_pdf_container(annots_str, "[", "]") if annots_str else []
    existing.append(f"{annot_xref} 0 R")
    doc.xref_set_key(page.xref, "Annots", f"[ {' '.join(existing)} ]")
    return annot_xref


# ── 轻量 PDF 语法编解码（仅覆盖名字树与注释数组读写） ──────────────────────


def _parse_xref(value: str) -> int | None:
    match = _XREF_RE.match(str(value or ""))
    return int(match.group(1)) if match and int(match.group(1)) > 0 else None


def _pdf_string_token(raw: bytes) -> str:
    if all(0x20 <= b <= 0x7E for b in raw):
        escaped = raw.decode("ascii").replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        return f"({escaped})"
    return f"<{raw.hex().upper()}>"


def _read_pdf_object(text: str, pos: int) -> tuple[str, int]:
    pos = _WS_COMMENT_RE.match(text, pos).end()  # type: ignore[union-attr]
    length = len(text)
    if pos >= length:
        return "", pos
    ch = text[pos]
    if ch == "(":
        cur, depth = pos + 1, 1
        while cur < length and depth > 0:
            if text[cur] == "\\":
                cur += 2
                continue
            depth += 1 if text[cur] == "(" else (-1 if text[cur] == ")" else 0)
            cur += 1
        return text[pos:cur], cur
    if text.startswith("<<", pos) or ch == "[":
        close_tok = ">>" if ch == "<" else "]"
        cur = pos + len(close_tok)
        while cur < length:
            cur = _WS_COMMENT_RE.match(text, cur).end()  # type: ignore[union-attr]
            if text.startswith(close_tok, cur):
                return text[pos : cur + len(close_tok)], cur + len(close_tok)
            _, next_cur = _read_pdf_object(text, cur)
            if next_cur <= cur:
                break
            cur = next_cur
        return text[pos:cur], cur
    if ch == "<":
        end = text.find(">", pos + 1)
        end = length if end == -1 else end + 1
        return text[pos:end], end
    if ch == "/":
        match = _ATOM_RE.match(text, pos + 1)
        end = match.end() if match is not None else pos + 1
        return text[pos:end], end
    if (ref_match := _INDIRECT_REF_AT_RE.match(text, pos)) is not None:
        return ref_match.group(0), ref_match.end()
    atom = _ATOM_RE.match(text, pos)
    end = atom.end() if atom is not None else pos + 1
    return text[pos:end], end


def _parse_pdf_container(text: str, open_tok: str, close_tok: str) -> list[str]:
    pos = _WS_COMMENT_RE.match(text, 0).end()  # type: ignore[union-attr]
    if not text.startswith(open_tok, pos):
        return []
    pos += len(open_tok)
    items: list[str] = []
    while pos < len(text):
        pos = _WS_COMMENT_RE.match(text, pos).end()  # type: ignore[union-attr]
        if pos >= len(text) or text.startswith(close_tok, pos):
            break
        token, next_pos = _read_pdf_object(text, pos)
        if next_pos <= pos:
            break
        items.append(token)
        pos = next_pos
    return items


def _parse_pdf_dict_items(dict_str: str) -> dict[str, str]:
    tokens = _parse_pdf_container(dict_str, "<<", ">>")
    return {
        tokens[i][1:]: tokens[i + 1]
        for i in range(0, len(tokens) - 1, 2)
        if tokens[i].startswith("/")
    }


def _decode_pdf_string_object(token: str) -> bytes | None:
    stripped = token.strip()
    if stripped.startswith("(") and stripped.endswith(")"):
        def _replace(match: re.Match[str]) -> str:
            esc = match.group(1)
            if esc in ("\r\n", "\r", "\n"):
                return ""
            if esc in _SIMPLE_ESCAPES:
                return _SIMPLE_ESCAPES[esc]
            return chr(int(esc, 8) & 0xFF) if esc[0] in "01234567" else esc

        return _LITERAL_ESC_RE.sub(_replace, stripped[1:-1]).encode("latin-1", errors="replace")
    if stripped.startswith("<") and stripped.endswith(">") and not stripped.startswith("<<"):
        hex_digits = re.sub(r"\s+", "", stripped[1:-1])
        if len(hex_digits) % 2 == 1:
            hex_digits += "0"
        try:
            return bytes.fromhex(hex_digits)
        except ValueError as exc:
            logger.debug(f"[PDF] 解析十六进制字符串失败：{stripped!r}：{exc!r}")
            return None
    return None
