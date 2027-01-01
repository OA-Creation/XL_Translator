"""CAD 译文对照表：翻完以后查看、修改每句译文，改完只重新写回图纸，不再调用模型。

数据都来自任务自己留下的记录：批次清单（``manifest.json``，列出每张图纸的原图、
输出和逐张清单）和逐张清单里的 ``units``（每段原文和它的译文）。用户改过的译文存在
批次目录的 ``cad-review-edits.json`` 里，按逐张清单的路径分开记。

重新写回走的仍是 ``CadTranslationPipeline``：只是把「翻译」换成按对照表查表，所以
双语、防重叠、译文字体、表格单元格这些写法和第一次翻译完全一样。
"""

from __future__ import annotations

import functools
import io
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any

from core.busy_files import keep_broken
from core.output_guard import Content, DeliveredOutputs
from core.output_metadata import build_translation_metadata, read_translation_metadata, write_translation_metadata
from core.formats.cad.cad_pair_check import RecordedPairs
from core.formats.cad.cad_parse_cache import hash_cad_file, resolve_parse_cache
from core.formats.cad.cad_note_edits import NoteEdits
from core.review_edit import workbook_changes
from core.review_edit.store import EDITS_BROKEN
from core.formats.cad.cad_single_line import single_line_literal
from core.formats.cad.cad_translation import (
    CadPipelineError,
    CadPipelineOptions,
    CadTranslationPipeline,
    _has_translatable_content,
)

EDITS_FILENAME = "cad-review-edits.json"
# 对照表里的状态：translated 已翻译、kept 已是目标语言保留原文、unresolved 没译出来。
# review：译文已写入，但未采用记忆库「始终采用」词条的设定译法，需复核。
_STATUSES = frozenset({"translated", "kept", "unresolved", "review"})
# Excel 里的列。第一列是图纸文件名，导回时按「图纸 + 原文」找到对应的那一行。
EXPORT_HEADERS = ("图纸", "原文", "译文", "状态", "出现次数")
_STATUS_LABELS = {"translated": "已翻译", "kept": "保留原文", "unresolved": "未译出", "review": "需复核", "edited": "已修改"}


_REPLACE_ATTEMPTS = 6
_BUSY = "复核记录正被其他程序占用，暂时读不了。已有的修改都还在，请稍后再试。"
RECORD_NOT_UPDATED = "图纸已更新，但修改记录没能更新。请稍后再更新一次。"
_NOT_KEPT = "没能先留一份上次译好的图纸，所以没有写回，图纸没有改动。请检查磁盘空间后再试。"
_NOT_FOUND = "重新写回时没能在图上认出这句原文，译文没有写进图纸"
_DAMAGED = "这次任务的译文记录已被清理或损坏，无法查看。请重新翻译这批图纸。"


class CadReviewError(Exception):
    """对照表做不了这件事：消息直接给用户看。"""


class CadReviewBusy(CadReviewError):
    """记录在，只是现在不能用（读不了，或坏了却没能先留备份）：过一会儿再试，不等于没有。"""


def _atomic_replace(path: Path, write_staged: Callable[[Path], Any], *, suffix: str = ".tmp") -> None:
    """写到同目录临时文件再原子替换，避免并发读取撞上写到一半的截断文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}{suffix}")
    try:
        write_staged(staged)
        # Windows 上读取方正打开目标文件时 os.replace 可能短暂报 PermissionError，稍等重试。
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(staged, path)
                return
            except PermissionError:
                if attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        staged.unlink(missing_ok=True)
        raise


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    _atomic_replace(path, lambda staged: staged.write_text(text, encoding="utf-8"))


def _read_text(path: Path) -> str:
    """文件不存在抛 ``FileNotFoundError``；在但一直读不了（Windows 上正被替换或扫描）报占用，绝不当成没有。"""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise
        except OSError as exc:
            if not isinstance(exc, PermissionError) or attempt == _REPLACE_ATTEMPTS - 1:
                raise CadReviewBusy(_BUSY) from exc
            time.sleep(0.05 * (attempt + 1))
    raise CadReviewBusy(_BUSY)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(_read_text(path))
    except (OSError, ValueError) as exc:
        raise CadReviewError(_DAMAGED) from exc
    if not isinstance(value, dict):
        raise CadReviewError(_DAMAGED)
    return value


def _edits_path(batch_manifest: Path) -> Path:
    return batch_manifest.parent / EDITS_FILENAME


def load_edits(batch_manifest: Path) -> dict[str, dict[str, str]]:
    """还没写回的修改。没有是空的，内容损坏先留一份再当成空的；读不了抛 ``CadReviewError``：
    当成空的，再存一次就会盖掉用户的修改。"""
    path = _edits_path(batch_manifest)
    try:
        files = json.loads(_read_text(path))["files"]
        if not isinstance(files, dict):
            raise ValueError("files 不是对象")
    except FileNotFoundError:
        return {}
    except (ValueError, KeyError, TypeError):
        try:
            keep_broken(path, path.read_bytes())
        except OSError as exc:
            raise CadReviewBusy(EDITS_BROKEN) from exc
        return {}
    return {
        str(key): {str(source): str(target) for source, target in edits.items()}
        for key, edits in files.items()
        if isinstance(edits, dict)
    }


def _write_edits(batch_manifest: Path, edits: Mapping[str, Mapping[str, str]]) -> None:
    path = _edits_path(batch_manifest)
    payload = {"schema_version": 1, "files": {key: dict(value) for key, value in edits.items() if value}}
    _write_json(path, payload)


def _file_entries(batch: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries = []
    for item in batch.get("files") or []:
        if not isinstance(item, dict):
            continue
        manifest = str(item.get("manifest_path") or "").strip()
        if not manifest:
            continue  # 失败、停止的图纸没有译文记录
        entries.append(item)
    return entries


def _rows(file_manifest: Mapping[str, Any], edits: Mapping[str, str]) -> list[dict[str, Any]]:
    """同一段原文在图上出现多次时只列一行（写回时也是按原文整体替换）。"""
    crowded = {
        str(item.get("source") or "")
        for item in file_manifest.get("layout_overflow") or []
        if isinstance(item, dict)
    }
    rows: dict[str, dict[str, Any]] = {}
    for unit in file_manifest.get("units") or []:
        if not isinstance(unit, dict):
            continue
        source = str(unit.get("source") or "")
        if not source:
            continue
        status = str(unit.get("status") or "")
        # 旧版本的记录把多行文字里的纯数字、符号小段（「3.0」「Φ4@50」）也记成没译出；
        # 它们不翻译、原样保留，填了译文也写不回去，不列出来。
        if status == "unresolved" and not _has_translatable_content(source):
            continue
        row = rows.get(source)
        if row is not None:
            row["count"] += 1
            continue
        rows[source] = {
            "source": source,
            "original": str(unit.get("translation") or ""),
            "status": status if status in _STATUSES else "translated",
            "count": 1,
            "crowded": source in crowded,
            "reason": str(unit.get("reason") or "") if status == "review" else "",
        }
    out = []
    for row in rows.values():
        edited = edits.get(row["source"])
        row["translation"] = edited if edited is not None else row["original"]
        row["edited"] = edited is not None
        out.append(row)
    return out


def load_review(batch_manifest: str | Path) -> dict[str, Any]:
    """批次里每张图纸的对照表，以及能不能按它重新写回。"""
    batch_path = Path(batch_manifest)
    batch = _read_json(batch_path)
    edits = load_edits(batch_path)
    rewritable_batch = isinstance(batch.get("pipeline_options"), dict)
    files = []
    for entry in _file_entries(batch):
        key = str(entry["manifest_path"])
        path = Path(key)
        source = Path(str(entry.get("source_path") or ""))
        output = Path(str(entry.get("output_path") or ""))
        if not path.is_file():
            files.append({
                "key": key, "name": source.name or output.name, "rows": [], "available": False,
                "source_path": str(entry.get("source_path") or ""), "rewritable": False, "reason": "这张图纸的译文记录已被清理。",
            })
            continue
        manifest = _read_json(path)
        reason = ""
        if not rewritable_batch:
            reason = "这批图纸是旧版本翻译的，只能查看和导出，不能直接重新写回；重新翻译一次后即可使用。"
        elif not source.is_file():
            reason = "原图纸已被移动或删除，无法重新写回。"
        elif not output.parent.is_dir():
            reason = "译好的图纸所在文件夹已被移动或删除，无法重新写回。"
        files.append({
            "key": key,
            "name": source.name or output.name,
            "output_name": output.name,
            # 只在后端用（「按要求重译」定词条的生效范围），复核接口不交给界面。
            "source_path": str(source),
            "rows": _rows(manifest, edits.get(key, {})),
            "available": True,
            "rewritable": not reason,
            "reason": reason,
            "edited": len(edits.get(key, {})),
        })
    return {
        "target_lang": str((batch.get("pipeline_options") or {}).get("target_lang") or ""),
        "files": files,
    }


def memory_context(batch_manifest: str | Path) -> dict[str, Any]:
    """修改存进记忆库要用的语言和每张图纸的原图路径。"""
    batch = _read_json(Path(batch_manifest))
    options = batch.get("pipeline_options")
    options = options if isinstance(options, dict) else {}
    return {
        "source_lang": str(options.get("source_lang") or "auto"),
        "target_lang": str(options.get("target_lang") or ""),
        "paths": {str(entry["manifest_path"]): str(entry.get("source_path") or "") for entry in _file_entries(batch)},
    }


def save_edits(batch_manifest: str | Path, key: str, changes: Mapping[str, str]) -> dict[str, str]:
    """记下一张图纸里改过的译文；改回和第一次译文一样（或清空）就当没改过。

    返回这次真正改动、需要存进记忆库的 ``{原文: 新译文}``。
    """
    batch_path = Path(batch_manifest)
    batch = _read_json(batch_path)
    entry = next((item for item in _file_entries(batch) if str(item["manifest_path"]) == key), None)
    if entry is None:
        raise CadReviewError("找不到这张图纸，请刷新后重试。")
    manifest = _read_json(Path(key))
    originals = {row["source"]: row["original"] for row in _rows(manifest, {})}
    all_edits = load_edits(batch_path)
    current = dict(all_edits.get(key, {}))
    saved: dict[str, str] = {}
    for source, raw in changes.items():
        if source not in originals:
            continue
        value = str(raw or "").strip()
        if not value or value == originals[source]:
            current.pop(source, None)
            continue
        if current.get(source) != value:
            saved[source] = value
        current[source] = value
    all_edits[key] = current
    _write_edits(batch_path, all_edits)
    return saved


# ── Excel 导出 / 导入 ─────────────────────────────────────────


def export_workbook(review: Mapping[str, Any]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    workbook = Workbook()
    # 两张表（maple 12-05）：「需复核」只放被标出来的；「全部译文」放全部，需复核的标黄。
    review_sheet = workbook.active
    review_sheet.title = "需复核"
    all_sheet = workbook.create_sheet("全部译文")
    for sheet in (review_sheet, all_sheet):
        sheet.append(list(EXPORT_HEADERS))
        for cell in sheet[1]:
            cell.font = Font(bold=True)
    review_fill = PatternFill("solid", fgColor="FFF2CC")
    labels = _file_labels(review)
    for file in review.get("files") or []:
        for row in file.get("rows") or []:
            status = "edited" if row.get("edited") else str(row.get("status") or "")
            values = [labels[str(file.get("key"))], row["source"], row["translation"], _STATUS_LABELS.get(status, status), row["count"]]
            flagged = str(row.get("status") or "") in {"unresolved", "review"} or bool(row.get("crowded"))
            if flagged:
                review_sheet.append(values)
            all_sheet.append(values)
            if flagged and status != "edited":
                for cell in all_sheet[all_sheet.max_row]:
                    cell.fill = review_fill
    for sheet in (review_sheet, all_sheet):
        for column, width in zip("ABCDE", (28, 48, 48, 12, 10)):
            sheet.column_dimensions[column].width = width
        workbook_changes.keep_as_text(sheet, "译文")
        for row in sheet.iter_rows(min_row=2):
            for cell in row[1:3]:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
        sheet.freeze_panes = "B2"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _file_labels(review: Mapping[str, Any]) -> dict[str, str]:
    return workbook_changes.file_labels(
        (str(file.get("key")), str(file.get("name") or ""), str(file.get("source_path") or ""))
        for file in review.get("files") or []
    )


def parse_workbook(review: Mapping[str, Any], payload: bytes) -> dict[str, dict[str, str]]:
    """导回的表里改过的行：``{逐张清单路径: {原文: 新译文}}``。

    和当前译文、第一次的译文都不一样才算改过。
    """
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
    except Exception as exc:
        raise CadReviewError("读不出这个文件，请选择从这里导出、改好后保存的 Excel 文件（.xlsx）。") from exc
    by_name: dict[str, list[Mapping[str, Any]]] = {}
    labels = _file_labels(review)
    for file in review.get("files") or []:
        by_name.setdefault(labels[str(file.get("key"))], []).append(file)
    twins = {str(file.get("name") or "").strip() for file in review.get("files") or []} - set(by_name)
    changes: dict[str, dict[str, str]] = {}
    matched = False
    # 先读「需复核」再读「全部译文」（老表只有一张也能读）；同一句以先读到的修改为准。
    for sheet in sorted(workbook.worksheets, key=lambda item: item.title != "需复核"):
        sheet.reset_dimensions()  # 登记的数据范围写错时照实际格子读
        rows = sheet.iter_rows(values_only=True)
        header = [str(value or "").strip() for value in next(rows, ())]
        try:
            name_col, source_col, target_col = (header.index(name) for name in EXPORT_HEADERS[:3])
        except ValueError:
            continue
        matched = True
        for values in rows:
            if not values:
                continue
            cells = list(values) + [None] * len(header)  # 行尾的空格子不会读出来
            name = "" if cells[name_col] is None else str(cells[name_col])
            source = "" if cells[source_col] is None else str(cells[source_col])
            target = ("" if cells[target_col] is None else str(cells[target_col])).strip()
            if not source or not target:
                continue
            if name.strip() in twins:  # 以前导出的表：分不清是哪一张，猜错会写进另一张图，一条都不导入
                workbook.close()
                raise CadReviewError(workbook_changes.same_name_refusal(name.strip()))
            for file in by_name.get(name.strip(), []):
                current = next((row for row in file.get("rows") or [] if row["source"] == source), None)
                # 表里还是第一次的译文，说明拿到表的人没改这一行：不能拿它盖掉导出之后在这里
                # 做的修改。
                if current is None or target in (current["translation"], current["original"]):
                    continue
                changes.setdefault(str(file["key"]), {}).setdefault(source, target)
    if not matched:
        workbook.close()
        raise CadReviewError("表头不对：需要「图纸」「原文」「译文」三列，请用从这里导出的表格修改。")
    workbook.close()
    return changes


# ── 重新写回 ─────────────────────────────────────────────────


def _pipeline_options(snapshot: Mapping[str, Any]) -> CadPipelineOptions:
    known = {item.name for item in fields(CadPipelineOptions)}
    values = {key: value for key, value in snapshot.items() if key in known}
    for key in ("locked_blocks", "locked_layers"):
        if key in values:
            values[key] = tuple(values[key] or ())
    return CadPipelineOptions(**values)


def pipeline_options_snapshot(options: CadPipelineOptions) -> dict[str, Any]:
    """存进批次清单的写回设置，重新写回时原样还原。"""
    return asdict(options)


def _sha256(path: Path, *, cache: Any = None) -> str:
    return hash_cad_file(path, parse_cache_instance=resolve_parse_cache(cache) if cache is not None else None)


def rewrite_files(
    batch_manifest: str | Path,
    keys: Iterable[str],
    *,
    converter: Any,
    dxf_cache: Any = None,
    progress: Callable[[str, int, int], None] | None = None,
    stop_requested: Callable[[], bool] | None = None,
    keep_previous: Callable[[str, Path], object] | None = None,
    delivered: DeliveredOutputs | None = None,
) -> list[dict[str, Any]]:
    """按对照表（第一次的译文 + 用户的修改）重新生成这些图纸，覆盖上次译好的文件。

    不调用模型、不查记忆库：每段文字的译文都从对照表里取。原图纸改过（和翻译时的
    内容不一样）就不写，免得把旧的译文套到新图纸上。

    ``keep_previous(key, output)`` 在覆盖前留一份上一版。只在有句子这次变成没有译文时才留，那句的译文只剩那一份图纸里有。
    ``delivered`` 认得软件写出过的图纸：用户后来在 CAD 里改过的，覆盖前在旁边原样留一份。
    """
    batch_path = Path(batch_manifest)
    batch = _read_json(batch_path)
    snapshot = batch.get("pipeline_options")
    if not isinstance(snapshot, dict):
        raise CadReviewError("这批图纸是旧版本翻译的，不能直接重新写回；重新翻译一次后即可使用。")
    options = _pipeline_options(snapshot)
    edits = load_edits(batch_path)
    entries = {str(item["manifest_path"]): item for item in _file_entries(batch)}
    wanted = [key for key in keys if key in entries]
    results: list[dict[str, Any]] = []
    for index, key in enumerate(wanted):
        entry = entries[key]
        source = Path(str(entry.get("source_path") or ""))
        output = Path(str(entry.get("output_path") or ""))
        name = source.name or output.name
        if progress is not None:
            progress(name, index, len(wanted))
        if stop_requested is not None and stop_requested():
            break
        try:
            results.append({"key": key, "name": name, **_rewrite_one(
                Path(key), source, output, edits.get(key, {}), options,
                converter=converter, dxf_cache=dxf_cache, stop_requested=stop_requested,
                keep_previous=functools.partial(keep_previous, key) if keep_previous else None,
                delivered=delivered,
            )})
        except (CadReviewError, CadPipelineError) as exc:
            results.append({"key": key, "name": name, "ok": False, "message": str(exc)})
    if progress is not None:
        progress("", len(wanted), len(wanted))
    return results


def _untranslated(manifest: Mapping[str, Any]) -> set[str]:
    return {row["source"] for row in _rows(manifest, {}) if row["status"] == "unresolved"}


def _carry_missing(manifest: Mapping[str, Any], new_manifest: dict[str, Any], rows: Iterable[Mapping[str, Any]]) -> int:
    """上次有译文、这次图上却没认出来的原文：连同译文留在新记录里，列「未译出」，不悄悄消失。返回有几句。"""
    units = new_manifest.setdefault("units", [])
    present = {str(unit.get("source") or "") for unit in units if isinstance(unit, dict)}
    missing = {row["source"] for row in rows if row["translation"]} - present
    units.extend(
        {**unit, "status": "unresolved", "reason": _NOT_FOUND}
        for unit in manifest.get("units") or [] if isinstance(unit, dict) and unit.get("source") in missing
    )
    return len(missing)


def _rewrite_one(
    manifest_path: Path,
    source: Path,
    output: Path,
    edits: Mapping[str, str],
    options: CadPipelineOptions,
    *,
    converter: Any,
    dxf_cache: Any,
    stop_requested: Callable[[], bool] | None,
    keep_previous: Callable[[Path], object] | None = None,
    delivered: DeliveredOutputs | None = None,
) -> dict[str, Any]:
    manifest = _read_json(manifest_path)
    if not source.is_file():
        raise CadReviewError("原图纸已被移动或删除，无法重新写回。")
    expected = str(manifest.get("source_sha256") or "")
    if expected and _sha256(source, cache=dxf_cache) != expected:
        raise CadReviewError("原图纸在翻译之后改过，对照表已经对不上，请重新翻译这张图纸。")
    if source.suffix.lower() == ".dwg" and converter is None:
        raise CadReviewError("重新写回 DWG 图纸前，请先在「插件」中连接图纸转换工具。")
    rows = _rows(manifest, edits)
    mapping = {row["source"]: row["translation"] for row in rows if row["translation"]}
    kept = {row["source"] for row in rows if row["status"] == "kept" and not row["edited"]}
    note_edits = NoteEdits(rows, mapping)
    target = re.split(r"[-_]", str(options.target_lang or "").lower(), maxsplit=1)[0]

    def translator(texts: list[str], glossary: Mapping[str, str], **_: Any) -> dict[str, str]:
        return {text: mapping[text] for text in texts if text in mapping}

    def language_translator(texts: list[str], glossary: Mapping[str, str], **_: Any) -> dict[str, Any]:
        # 第一次由模型确认「已是目标语言」的文字照样保留原文；其余按对照表。
        out: dict[str, Any] = {}
        for text in texts:
            if text in mapping:
                out[text] = (mapping[text], "")
            elif text in kept:
                out[text] = (text, target)
        return out

    with (
        tempfile.TemporaryDirectory(prefix="xl-cad-rewrite-") as temporary,
        single_line_literal(bool(manifest.get("single_line_literal"))),
    ):
        staged = Path(temporary) / output.name
        result = CadTranslationPipeline(
            converter=converter,
            recorded_pairs=RecordedPairs.from_manifest(manifest),
            translator=translator,
            language_translator=language_translator,
            dxf_cache=dxf_cache,
            note_edits=note_edits,
            trust_translations=True,
            reviewed_sources={row["source"] for row in rows},
        ).translate_file(source, staged, options=options, stop_requested=stop_requested)
        # 要读的都在换图纸之前读好：读不了时图纸还没动，提示「被占用」才是对的。
        # 新的逐张清单换掉旧的：对照表里的「第一次译文」从此就是这次写进图纸的译文，
        # 已经写进去的修改从修改记录里拿掉。
        new_manifest = _read_json(Path(result.manifest))
        new_manifest.update({key: manifest[key] for key in manifest if key not in new_manifest})
        new_manifest["output"] = str(output)
        new_manifest["manifest"] = str(manifest_path)
        new_manifest["rewritten_from_review"] = True
        note_edits.flag(new_manifest.get("units") or [])
        # 未采用设定译法、这次也没改的文字仍是需复核（写回不经过记忆库核对）。
        still_review = {
            row["source"]: row
            for row in rows
            if row["status"] == "review" and not row["edited"]
        }
        if still_review:
            reasons = {
                str(unit.get("source") or ""): str(unit.get("reason") or "")
                for unit in manifest.get("units") or []
                if isinstance(unit, dict) and unit.get("status") == "review"
            }
            for unit in new_manifest.get("units") or []:
                source_text = str(unit.get("source") or "") if isinstance(unit, dict) else ""
                if source_text in still_review and unit.get("status") == "translated":
                    unit["status"] = "review"
                    unit["reason"] = reasons.get(source_text, "")
        missing = _carry_missing(manifest, new_manifest, rows)
        if keep_previous is not None and _untranslated(new_manifest) - _untranslated(manifest):
            try:
                keep_previous(output)
            except OSError as exc:
                raise CadReviewError(_NOT_KEPT) from exc

        copies: list[Path | None] = []

        def publish(target: Path) -> None:
            shutil.copy2(result.output, target)
            # 没有「本软件输出」标记，下次扫描会把译好的图纸当成原图。图纸被移走，或在 CAD 里保存过，标记就没了。
            marker = read_translation_metadata(output) or build_translation_metadata(
                surface="cad", source_path=source, target_lang=options.target_lang, source_lang=options.source_lang,
                parameters={"pipeline": pipeline_options_snapshot(options)},
            )
            write_translation_metadata(target, marker)
            if delivered is None:
                return
            delivered.vouch(Content.of(target))
            delivered.recognise(output)
            try:
                copies.append(delivered.keep(output, marker=marker))
            except OSError as exc:
                raise CadReviewError(_NOT_KEPT) from exc

        _atomic_replace(output, publish, suffix=".rewrite")
        try:
            _write_json(manifest_path, new_manifest)
        except OSError as exc:
            raise CadReviewError(RECORD_NOT_UPDATED) from exc
        # 核对每条修改是否真的写进了图纸：没写进去的留在修改记录里，不能悄悄丢掉。
        written = {
            str(unit.get("source") or "")
            for unit in new_manifest.get("units") or []
            if isinstance(unit, dict) and unit.get("status") in {"translated", "review"}
        }
        stats = result.stats
        return {
            "ok": True,
            "applied": sorted(source for source in edits if source in written),
            "changed": stats.changed,
            "untranslated": stats.untranslated + missing,
            "layout_unresolved": stats.layout_unresolved,
            "kept_copy": any(copies),
            "message": "",
        }


def clear_applied_edits(batch_manifest: str | Path, results: Iterable[Mapping[str, Any]]) -> None:
    """写回成功的图纸：已经写进新逐张清单的修改从修改记录里拿掉，没写进去的留着。"""
    batch_path = Path(batch_manifest)
    edits = load_edits(batch_path)
    for result in results:
        if not result.get("ok"):
            continue
        key = str(result.get("key") or "")
        remaining = {
            source: value
            for source, value in edits.get(key, {}).items()
            if source not in set(result.get("applied") or ())
        }
        if remaining:
            edits[key] = remaining
        else:
            edits.pop(key, None)
    _write_edits(batch_path, edits)
