"""单页重新生成或换回上一版以后，译文 PDF 的页序可能变（对照页增减），「复核译文」的写回记录要跟着变。"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
from itertools import pairwise
from pathlib import Path
from typing import Any
import unicodedata

from loguru import logger

from core.formats.pdf.pdf_bilingual import bilingual_page_pairs
from core.review_edit.ledger import file_key
from core.review_edit.store import CONFIRMED, KEEP_SOURCE, task_dir, write_json

PDF_REPLAY_NAME = "pdf_replay.json"


def replay_path(task_id: str) -> Path:
    return task_dir(task_id) / PDF_REPLAY_NAME


def update(task_id: str, record: Any, page_map: Mapping[str, Any]) -> None:
    """Never fails the caller. A record that cannot follow the output is removed: it would write over other pages."""
    path = replay_path(task_id)
    try:
        if not path.is_file():
            return
        replay = json.loads(path.read_text(encoding="utf-8"))
        entry = replay["files"].get(file_key(str(record.source_path)))
        if entry is None or entry["source_type"] != "pdf":
            return
        before = json.dumps(entry)
        slots = page_map["page_output_indices"]
        entry["output_page_count"] = page_map["output_page_count"]
        for number, page in entry["pages"].items():
            page["output_page_index"] = slots[int(number)]
        if "bilingual_page_pairs" in entry:
            entry["bilingual_page_pairs"] = [
                list(pair) for pair in bilingual_page_pairs(record.pages, slots, page_map["segment_output_ranges"])]
        if json.dumps(entry) != before:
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
    """What the output has for this row, with ``value`` as the edit applied to it."""
    if value in (None, CONFIRMED):
        return str(row.get("source" if row.get("kept") else "translation") or "")
    return str(row.get("source") or "") if value == KEEP_SOURCE else str(value)


def misplaced_page(output: Iterable[str], entry: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]],
                   pending: Mapping[str, str], dirty: Iterable[int]) -> int | None:
    """The first page whose translation is not found where the record places it.

    Every page with a record is compared, also those not being rewritten: pages can look alike, and a shift shows on
    the ones that do not. ``output`` is the text of its pages. ``pending`` counts too: an update that failed half way may have written it already."""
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
        found = [len(text & page) for page in shown]
        here = found[slot] if isinstance(slot, int) and 0 <= slot < len(found) else 0
        return here == max(found, default=0) and bool(here or number not in to_write)

    for number, page in sorted((int(number), page) for number, page in entry["pages"].items()):
        slot = page.get("output_page_index")
        if not any(in_place(number, slot, texts.get(number, set())) for texts in (applied, written)):
            return number
    return None
