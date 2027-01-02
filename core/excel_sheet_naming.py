"""Reference-aware, byte-preserving worksheet-title changes for OOXML workbooks.

Only XML parts containing a changed title/reference are serialized. An unsafe
reference cancels the entire rename; the output then contains the original book.
"""
from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from lxml import etree
from openpyxl.formula import Tokenizer

from core.output_guard import wrote
from core.xlsx_names import is_generated_original_sheet_title

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_CHART = "http://schemas.openxmlformats.org/drawingml/2006/chart"
_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_FORMULA_TAGS = {f"{{{_MAIN}}}{name}" for name in ("f", "definedName", "formula", "formula1", "formula2")}
_FORMULA_TAGS.add(f"{{{_CHART}}}f")
#: 新式图表（瀑布图、旭日图等，xl/charts/chartExN.xml）里的引用：和普通公式一样改表名。
_CHART_EX_FORMULA = "{http://schemas.microsoft.com/office/drawing/2014/chartex}f"
_INVALID_TITLE = re.compile(r"[\\/*?:\[\]]")
_DYNAMIC = re.compile(r"\b(?:_xlfn\.)?INDIRECT\s*\(", re.I)


@dataclass(frozen=True)
class RenameResult:
    status: str  # renamed, unchanged, or preserved
    names: dict[str, str]
    changed_parts: tuple[str, ...] = ()
    reason: str = ""
    #: Kept on purpose: a formula, link or other reference uses the name.
    kept_for_references: bool = False


class UnsafeSheetRename(ValueError):
    """A sheet reference cannot be changed with confidence."""


class SheetNameReferenced(UnsafeSheetRename):
    """Something in the workbook uses the sheet name in a way that cannot be rewritten."""


_MAX_TITLE = 31  # Excel 工作表名长度上限
# 截短后挂在名称末尾读不通的虚词（法、英、西、葡、意、德）。只在按词截断时去掉，
# 名称本身就以它们结尾（极少见）时不动。
_DANGLING_WORDS = frozenset(
    "à au aux d de del della des di du e en et for in la le les of on par pour sur the to "
    "und y da do dos das der die von zu".split()
)


def _fit_title(value: str, limit: int = _MAX_TITLE) -> str:
    """把名称收进 ``limit`` 个字符；有空格分词的语言在词边界截断。

    模型给的法文名常常比 31 个字符多一两个字母，硬截会截在单词中间
    （「Plomberie et évacuation des eau」）。按词截断宁可少一个词，也不留半个词；
    中文这类不用空格分词的名称没有词边界可找，仍按字符截。
    """
    value = value.strip()
    if len(value) <= limit:
        return value
    head = value[:limit]
    if value[limit].isspace() or not head[-1].isalnum():
        cut = head
    else:
        space = head.rfind(" ")
        # 一个词都留不下（整段没有空格，或第一个词就超长）时只能硬截。
        cut = head[:space] if space > 0 else head
    if " " in cut:
        # 括号截了一半（「Bill of Quantities (Civil」）就整个括号都不要。
        if cut.count("(") > cut.count(")"):
            cut = cut[: cut.rfind("(")]
        words = cut.split()
        while len(words) > 1 and words[-1].casefold() in _DANGLING_WORDS:
            words.pop()
        cut = " ".join(words)
    return cut.rstrip(" ,;-_&/.(") or head


def _title(value: str) -> str:
    value = value.strip().strip("'")
    value = _INVALID_TITLE.sub("_", value).strip()
    return _fit_title(value)


def _plans(names: list[str], requested: dict[str, str]) -> dict[str, str]:
    unknown = set(requested) - set(names)
    if unknown:
        raise UnsafeSheetRename(f"未知工作表：{', '.join(sorted(unknown))}")
    originals = {name for name in names if is_generated_original_sheet_title(name, names)}
    candidates = {name: _title(requested[name]) for name in names
                  if name in requested and name not in originals}
    fixed = {name.casefold() for name in names if not candidates.get(name)}
    plan: dict[str, str] = {}
    for old in names:
        base = candidates.get(old)
        if not base:
            continue
        candidate = base
        suffix = 2
        while candidate.casefold() in fixed:
            ending = f"_{suffix}"
            candidate = _fit_title(base, _MAX_TITLE - len(ending)) + ending
            suffix += 1
        fixed.add(candidate.casefold())
        if candidate != old:
            plan[old] = candidate
    return plan


def _rewrite_range(value: str, plan: dict[str, str]) -> str:
    # One substitution pass prevents cascades when two translated titles swap.
    patterns = []
    replacements = {}
    for old, new in plan.items():
        quoted = "'" + old.replace("'", "''") + "'!"
        replacement = "'" + new.replace("'", "''") + "'!"
        patterns.append(re.escape(quoted))
        replacements[quoted.casefold()] = replacement
        if re.fullmatch(r"[\w.]+", old):
            patterns.append(rf"(?<![\w.\[\]']){re.escape(old)}!")
            replacements[(old + "!").casefold()] = replacement
    if not patterns:
        return value
    compiled = re.compile("|".join(sorted(patterns, key=len, reverse=True)), re.I)
    return compiled.sub(lambda match: replacements[match.group().casefold()], value)


def rewrite_formula(value: str, plan: dict[str, str]) -> str:
    if _DYNAMIC.search(value):
        raise SheetNameReferenced("存在 INDIRECT 动态工作表引用")
    had_equals = value.startswith("=")
    try:
        tokens = Tokenizer(value if had_equals else "=" + value).items
    except Exception as exc:
        raise SheetNameReferenced("公式无法解析") from exc
    if re.search(r"\bHYPERLINK\s*\(", value, re.I) and any(
        token.subtype == "TEXT" and _has_direct_reference(token.value, plan)
        for token in tokens
    ):
        raise SheetNameReferenced("存在 HYPERLINK 文字形式的工作表跳转")
    updated = []
    for token in tokens:
        piece = token.value
        if token.type == "OPERAND" and token.subtype == "RANGE":
            head = piece.split("!", 1)[0] if "!" in piece else ""
            if (":" in head or "[" in head) and any(
                old.casefold() in head.casefold() for old in plan
            ):
                raise SheetNameReferenced("存在三维或外部工作簿引用")
            piece = _rewrite_range(piece, plan)
            if piece == token.value and any(
                re.search(re.escape(old) + r"!", token.value, re.I)
                for old in plan
            ):
                raise SheetNameReferenced("存在无法安全改写的工作表引用")
            if "!" in piece and (":" in piece.split("!", 1)[0] or "[" in piece.split("!", 1)[0]):
                if piece != token.value:
                    raise SheetNameReferenced("存在三维或外部工作簿引用")
        updated.append(piece)
    return ("=" if had_equals else "") + "".join(updated)


def _has_direct_reference(value: str, plan: dict[str, str]) -> bool:
    if "!" not in value:
        return False
    for old in plan:
        quoted = "'" + old.replace("'", "''") + "'!"
        if re.search(re.escape(quoted), value, re.I):
            return True
        if re.fullmatch(r"[\w.]+", old) and re.search(
            rf"(?<![\w.\[\]']){re.escape(old)}!", value, re.I
        ):
            return True
    return False


def rewrite_part(filename: str, data: bytes, plan: dict[str, str]) -> bytes:
    # docProps/app.xml 只是文件属性里的目录（Excel 给每个打印区域记一条「数据!Print_Area」），
    # 不是引用，Excel 存盘时自己重写。
    if not filename.endswith((".xml", ".rels")) or filename.startswith("docProps/"):
        return data
    known_part = (filename == "xl/workbook.xml" or filename.startswith("xl/worksheets/")
                  or filename.startswith("xl/charts/") or filename.endswith(".rels"))
    # An unknown part can hold references in XML entities, so inspect it when
    # it contains an exclamation mark even if the old title is not raw UTF-8.
    if not known_part and b"!" not in data and b"&#" not in data and b"\x00" not in data[:100]:
        return data
    try:
        root = etree.fromstring(data)
    except etree.XMLSyntaxError as exc:
        raise UnsafeSheetRename(f"XML 无法解析：{filename}") from exc
    dirty = False
    for node in root.iter():
        handled_text = False
        handled_attrs: set[str] = set()
        if filename == "xl/workbook.xml" and node.tag == f"{{{_MAIN}}}sheet":
            handled_attrs.add("name")
            current = node.get("name")
            if current in plan:
                node.set("name", plan[current])
                dirty = True
        if known_part and (node.tag in _FORMULA_TAGS or node.tag == _CHART_EX_FORMULA) and node.text:
            handled_text = True
            changed = rewrite_formula(node.text, plan)
            if changed != node.text:
                node.text = changed
                dirty = True
        if node.tag == f"{{{_MAIN}}}hyperlink":
            handled_attrs.add("location")
            location = node.get("location")
            if location:
                changed = _rewrite_range(location, plan)
                if changed != location:
                    node.set("location", changed)
                    dirty = True
        if node.tag == f"{{{_PKG_REL}}}Relationship" and str(node.get("Type", "")).endswith("/hyperlink"):
            target = node.get("Target", "")
            if target.startswith("#"):
                handled_attrs.add("Target")
                changed = "#" + _rewrite_range(target[1:], plan)
                if changed != target:
                    node.set("Target", changed)
                    dirty = True
        # Unknown fields are preserved only when they cannot contain a direct
        # reference to a title being changed. This covers table/pivot parts.
        if not handled_text and node.text and _has_direct_reference(node.text, plan):
            raise SheetNameReferenced(f"未处理的工作表引用：{filename}")
        if node.tail and _has_direct_reference(node.tail, plan):
            raise SheetNameReferenced(f"未处理的工作表引用：{filename}")
        for key, value in node.attrib.items():
            if key not in handled_attrs and _has_direct_reference(value, plan):
                raise SheetNameReferenced(f"未处理的工作表引用：{filename}")
    return etree.tostring(root, encoding="UTF-8", xml_declaration=data.lstrip().startswith(b"<?xml")) if dirty else data


def rename_worksheets(source: str | Path, destination: str | Path, requested: dict[str, str]) -> RenameResult:
    """Apply requested translated titles, or preserve the entire original file.

    ``requested`` maps existing titles to translated titles. Invalid characters
    become underscores; collisions receive _2, _3, etc. Original-copy sheets
    generated by the writer keep their original titles. The destination is
    atomically replaced only after a complete, readable ZIP has been written.
    """
    source = Path(source)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage_fd, stage_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    os.close(stage_fd)
    stage = Path(stage_name)
    try:
        try:
            changed_parts: list[str] = []
            with ZipFile(source) as package:
                workbook = etree.fromstring(package.read("xl/workbook.xml"))
                names = [node.get("name", "") for node in workbook.iter(f"{{{_MAIN}}}sheet")]
                plan = _plans(names, requested)
                if plan:
                    with ZipFile(stage, "w") as output:
                        for info in package.infolist():
                            original = package.read(info.filename)
                            changed = rewrite_part(info.filename, original, plan)
                            if changed != original:
                                changed_parts.append(info.filename)
                            output.writestr(info, changed)
            # 先关掉源文件再替换：调用方常把源和目标传成同一个文件，Windows 上开着的文件
            # 不能被替换（拒绝访问），整份 Excel 就写不出来。
            if plan:
                with ZipFile(stage) as check:
                    if check.testzip() is not None:
                        raise UnsafeSheetRename("输出压缩包校验未通过")
                wrote(destination, stage, over_own=source == destination)
                stage.replace(destination)
                return RenameResult("renamed", plan, tuple(changed_parts))
            reason = "无可改名工作表"
            kept_for_references = False
            status = "unchanged"
        except (UnsafeSheetRename, BadZipFile, KeyError, etree.XMLSyntaxError) as exc:
            reason = str(exc)
            status = "preserved"
            kept_for_references = isinstance(exc, SheetNameReferenced)
        # Preserve a complete deliverable even if references are unsupported.
        with source.open("rb") as inp, stage.open("wb") as out:
            while chunk := inp.read(1024 * 1024):
                out.write(chunk)
        wrote(destination, stage, over_own=source == destination)
        stage.replace(destination)
        return RenameResult(status, {}, reason=reason, kept_for_references=kept_for_references)
    finally:
        stage.unlink(missing_ok=True)
