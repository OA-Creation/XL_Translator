"""Per-task number choices. Confirmation and applying a change are separate operations."""
from __future__ import annotations

from threading import Lock
from typing import Any

from core.internal_switches import SCAN_NUMBER_CONFIRM, is_enabled
from core.review_edit.store import read_json, task_dir, write_json

_NAME = "scan-numbers.json"
_lock = Lock()


def save_numbers(task_id: str, pages: list[dict]) -> None:
    if not pages or not is_enabled(SCAN_NUMBER_CONFIRM):
        return
    with _lock:
        path = task_dir(task_id) / _NAME
        # Re-saving the review ledger must never erase a user's work.
        if not path.exists():
            write_json(path, {"version": 1, "pages": pages})


def _load(task_id: str) -> dict:
    if not is_enabled(SCAN_NUMBER_CONFIRM):
        return {}
    data = read_json(task_dir(task_id) / _NAME) or {}
    return data if data.get("version") == 1 else {}


def _changed(page: dict) -> bool:
    return any(
        choice["kind"] != "unsure" and choice["value"] != item["current"]
        for item in page["items"] if (choice := item.get("choice"))
    )


def _summary(page: dict) -> dict:
    pending = sum(not item.get("choice") for item in page["items"])
    unsure = sum((item.get("choice") or {}).get("kind") == "unsure" for item in page["items"])
    return {**page, "pending": pending, "unsure": unsure, "needs_review": bool(pending or unsure),
            "changed": _changed(page)}


def list_numbers(task_id: str) -> dict:
    return {"enabled": is_enabled(SCAN_NUMBER_CONFIRM),
            "pages": [_summary(page) for page in _load(task_id).get("pages", [])]}


def changed_pages(task_id: str) -> list[tuple[str, int]]:
    return [(p["file"], p["page"]) for p in _load(task_id).get("pages", [])
            if p["confirmed"] and _changed(p)]


def _page(data: dict, file: str, page: int) -> dict:
    for entry in data.get("pages", []):
        if entry["file"] == file and entry["page"] == page:
            return entry
    raise ValueError("这一页没有可确认的数字。")


def choose_number(task_id: str, *, file: str, page: int, item_id: int, kind: str, value: str = "") -> dict:
    with _lock:
        data = _load(task_id)
        entry = _page(data, file, page)
        item = next((i for i in entry["items"] if i["id"] == item_id), None)
        if item is None:
            raise ValueError("找不到这个数字。")
        value = value.strip()
        if kind == "pick":
            if value != item["current"] and value not in item["alternatives"]:
                raise ValueError("请选择已有读法，或手动填写。")
        elif kind == "typed":
            if len(value) > 200 or not value.isprintable() or not any(c.isdecimal() for c in value):
                raise ValueError("请填写含数字的读法，最多 200 个字。")
        elif kind not in {"clear", "unsure"} or value:
            raise ValueError("请选择有效的读法。")
        choice: dict[str, Any] | None = None if kind == "clear" else {"kind": kind, "value": value}
        if item.get("choice") != choice:
            item["choice"] = choice
            entry["confirmed"] = False
            write_json(task_dir(task_id) / _NAME, data)
        return _summary(entry)


def confirm_page(task_id: str, *, file: str, page: int) -> dict:
    with _lock:
        data = _load(task_id)
        entry = _page(data, file, page)
        if any(not item.get("choice") for item in entry["items"]):
            raise ValueError("请先逐处选择读法。看不清的数字可以选「暂不确定」。")
        entry["confirmed"] = True
        write_json(task_dir(task_id) / _NAME, data)
        return _summary(entry)
