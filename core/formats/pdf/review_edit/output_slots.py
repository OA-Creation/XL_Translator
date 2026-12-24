"""单页重新生成或换回上一版以后，译文 PDF 的页序可能变（对照页增减），「复核译文」的写回记录要跟着变。"""
from __future__ import annotations

from collections.abc import Container, Iterable, Mapping
import json
from itertools import pairwise
from pathlib import Path
from typing import Any
import unicodedata

from loguru import logger

from core.formats.pdf.pdf_annot_overlay import drawn_pages
from core.formats.pdf.pdf_bilingual import bilingual_page_pairs
from core.output_guard import DeliveredOutputs
from core.review_edit.ledger import file_key
from core.review_edit.store import CONFIRMED, KEEP_SOURCE, task_dir, write_json

PDF_REPLAY_NAME = "pdf_replay.json"


def replay_path(task_id: str) -> Path:
    return task_dir(task_id) / PDF_REPLAY_NAME


def digests(outputs: DeliveredOutputs, record: Any) -> dict[str, str | None]:
    """What the files with these places hold. Empty: changed by somebody. None: an older copy, or none at all."""
    compressed = str(record.compressed_pdf_path or "")
    return {"output_digest": outputs.digest(Path(record.translated_pdf_path)),
            "compressed_digest": outputs.digest(Path(compressed)) if compressed else None}


def rewritten(task_id: str, outputs: DeliveredOutputs, files: Mapping[str, tuple[Path, Path | None]],
              compared: Container[Path]) -> None:
    """After a text rewrite. Without this the next one compares the text, so a failure costs nothing.

    The files in ``compared`` were let through by their text, which proves the places of the rewritten pages only.
    They get no digest: it would make the next rewrite trust the places of all pages."""
    path = replay_path(task_id)
    try:
        replay = json.loads(path.read_text(encoding="utf-8"))
        for key, (output, compressed) in files.items():
            entry = replay["files"][key]
            if output not in compared:
                entry["output_digest"] = outputs.digest(output)
            if compressed is None:  # not written, so it holds older text from now on
                entry["compressed_digest"] = None
            elif compressed not in compared:
                entry["compressed_digest"] = outputs.digest(compressed)
        write_json(path, replay)
    except Exception as exc:  # noqa: BLE001 - see above.
        logger.warning(f"[复核译文] 成品的摘要没存下，下次写回前改为核对文字：{exc!r}")


def update(task_id: str, outputs: DeliveredOutputs, record: Any, page_map: Mapping[str, Any]) -> None:
    """Never fails the caller. A record that cannot follow the output is removed: it would write over other pages."""
    path = replay_path(task_id)
    try:
        if not path.is_file():
            return
        replay = json.loads(path.read_text(encoding="utf-8"))
        entry = replay["files"].get(file_key(str(record.source_path)))
        if entry is None or entry["source_type"] != "pdf":
            return
        slots = page_map["page_output_indices"]
        entry["output_page_count"] = page_map["output_page_count"]
        for number, page in entry["pages"].items():
            page["output_page_index"] = slots[int(number)]
        if "bilingual_page_pairs" in entry:
            entry["bilingual_drawn_pages"] = drawn_pages(record)
            entry["bookmark_titles"] = record.bookmark_titles
            entry["bilingual_page_pairs"] = [
                list(pair) for pair in bilingual_page_pairs(record.pages, slots, page_map["segment_output_ranges"])]
        entry.update(digests(outputs, record))
        if record.compressed_pdf_path:
            entry["compressed_output_path"] = str(record.compressed_pdf_path)
        write_json(path, replay)
    except Exception as exc:  # noqa: BLE001 - the output is already written; only later text rewrites depend on this.
        logger.warning(f"[复核译文] 页序记录没能更新，这次任务的译文只能查看：{exc!r}")
        try:
            path.unlink(missing_ok=True)
        except OSError as unlink_exc:
            logger.warning(f"[复核译文] 过期的写回记录没能删除：{unlink_exc!r}")


def _pairs(text: str) -> set[str]:
    """Neighbouring characters, in either order: line breaks and right-to-left text come back from a PDF differently."""
    clean = "".join(unicodedata.normalize("NFKC", text).split())
    return {"".join(sorted(pair)) for pair in pairwise(clean)} or set(clean)


def _shown(row: Mapping[str, Any], value: str | None) -> str:
    """The text in the output for this row, with ``value`` as the edit applied to it."""
    kept = row.get("kept") if value in (None, CONFIRMED) else value == KEEP_SOURCE
    if kept:  # words read from a picture stay a picture
        return "" if row.get("origin") == "ocr" else str(row.get("source") or "")
    text = str(row.get("translation") or "") if value in (None, CONFIRMED) else str(value)
    for token in row.get("protected_tokens") or ():  # stands for something the page shows instead
        text = text.replace(token, " ")
    return text


def misplaced_page(output: Iterable[str], entry: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]],
                   pending: Mapping[str, str], dirty: Iterable[int]) -> int | None:
    """The first page whose translation is not found where the record places it, by the text of the ``output`` pages.
    Only for a file whose digest is not the recorded one.

    Every page with a record is compared, also those not being rewritten: a shift may show only on one of them.
    ``pending`` counts too: an update that failed half way may have written it already."""
    applied: dict[int, set[str]] = {}
    written: dict[int, set[str]] = {}
    for key, row in rows.items():
        if row.get("page") is None:
            continue
        number, value = int(row["page"]), row.get("applied")
        applied.setdefault(number, set()).update(_pairs(_shown(row, value)))
        written.setdefault(number, set()).update(_pairs(_shown(row, pending.get(key, value))))
    shown = [_pairs(text) for text in output]
    to_write = set(dirty)

    def in_place(number: int, slot: Any, text: set[str]) -> bool:
        # How alike, not how much is found: a contents page has every heading, and some letters may not be readable.
        common = [len(text & page) for page in shown]
        alike = [count / (len(text) + len(page) - count) if count else 0.0 for count, page in zip(common, shown)]
        if not isinstance(slot, int) or not 0 <= slot < len(shown):
            return False
        if number not in to_write:
            return alike[slot] == max(alike)
        others = alike[:slot] + alike[slot + 1:]
        # A paragraph may go on on the next page, so a quarter is enough. A draw is not.
        return 4 * common[slot] >= len(text) > 0 and alike[slot] > max(others, default=0.0)

    for number, page in sorted((int(number), page) for number, page in entry["pages"].items()):
        slot = page.get("output_page_index")
        if not any(in_place(number, slot, texts.get(number, set())) for texts in (applied, written)):
            return number
    return None
