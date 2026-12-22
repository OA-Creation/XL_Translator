"""Per-task number choices. Confirmation and applying a change are separate operations."""
from __future__ import annotations

import json
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Any, Literal
from uuid import uuid4

from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.internal_switches import SCAN_NUMBER_CONFIRM, is_enabled
from core.review_edit.store import task_dir, write_json

_NAME = "scan-numbers.json"
_lock = Lock()
# Only a live runner can own a redraw. An interrupted confirmation stays retryable on disk.
_active: set[tuple[str, str, int]] = set()
# Why the last redraw of a page did not reach the translation. Kept until a new choice, or until the page image changes.
_failures: dict[tuple[str, str, int], str] = {}


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class _Choice(_Record):
    kind: Literal["pick", "typed", "unsure"]
    value: str = Field(max_length=200)


class _Item(_Record):
    id: int = Field(gt=0)
    current: str = Field(min_length=1)
    alternatives: list[str]
    previous: str | None = None
    unverified: bool = False
    box: list[float]
    crop: list[float]
    translated_box: list[float] | None = None
    unresolved: bool = False
    choice: _Choice | None = None

    @model_validator(mode="after")
    def check_item(self):
        for box in (self.box, self.crop, self.translated_box):
            if box is not None and not (len(box) == 4 and 0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1):
                raise ValueError("数字定位框无效")
        if any(not value for value in self.alternatives):
            raise ValueError("备选读法为空")
        if self.choice:
            kind, value = self.choice.kind, self.choice.value
            if ((kind == "pick" and value not in [self.current, *self.alternatives])
                    or (kind == "typed" and (not value.isprintable() or not any(c.isdecimal() for c in value)))
                    or (kind == "unsure" and value)):
                raise ValueError("保存的读法无效")
        return self


class _Version(_Record):
    items: list[_Item] = Field(min_length=1)
    confirmed: bool
    image: str | None = None
    applied: bool = False

    @model_validator(mode="after")
    def check_page(self):
        if len({i.id for i in self.items}) != len(self.items) or (self.confirmed and any(not i.choice for i in self.items)):
            raise ValueError("数字确认记录不完整")
        return self


class _Page(_Version):
    file: str = Field(min_length=1)
    page: int = Field(gt=0)
    previous_image: str | None = None
    previous_version: _Version | None = None


def _version(page: dict) -> dict:
    return {k: page[k] for k in _Version.model_fields if k in page}


class _Snapshot(_Record):
    version: int = Field(ge=0, le=1)
    pages: list[_Page]
    recovery: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_pages(self):
        if len({(p.file, p.page) for p in self.pages}) != len(self.pages):
            raise ValueError("数字确认记录有重复页面")
        return self


def _backup(path: Path, data: dict, reason: str) -> None:
    backup = path.with_name(f"scan-numbers-{uuid4().hex}.bak")
    with backup.open("xb") as out:
        out.write(path.read_bytes())
    data.setdefault("recovery", []).append(f"{reason}。原记录已备份到 {backup}")


def _load(task_id: str) -> dict:
    path = task_dir(task_id) / _NAME
    empty: dict = {"version": 1, "pages": []}
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return empty
    # Other I/O failures must propagate. A temporarily unreadable file is not empty.
    try:
        data = json.loads(raw)
        _Snapshot.model_validate(data)
    except (ValueError, RecursionError) as exc:
        logger.warning(f"[PDF] 数字确认记录损坏或版本不受支持：{type(exc).__name__}")
        _backup(path, empty, "无法读取数字确认记录，已重新建立")
        write_json(path, empty)
        return empty
    if data["version"] == 0:
        _backup(path, data, "已升级旧版数字确认记录")
        data["version"] = 1
        write_json(path, data)
    return data


def _identity(item: dict) -> tuple:
    return tuple(item["box"]), item["current"]


def _reconcile(old: dict, new: dict) -> bool:
    """Keep only one-to-one matches. Return True if any choices need manual recovery."""
    previous = {_identity(i): i for i in old["items"]}
    counts = Counter(_identity(i) for i in old["items"] + new["items"])
    kept = 0
    for item in new["items"]:
        key = _identity(item)
        prior = previous.get(key)
        if not prior or counts[key] != 2:
            continue
        choice = prior.get("choice")
        if not choice or (choice["kind"] == "pick" and choice["value"] not in [item["current"], *item["alternatives"]]):
            continue
        item["choice"] = choice
        kept += 1
    new["confirmed"] = old["confirmed"] and {**new, "confirmed": True} == old
    return kept < sum(bool(i.get("choice")) for i in old["items"])


def save_numbers(task_id: str, pages: list[dict], *, replace_page: tuple[str, int] | None = None) -> None:
    if not is_enabled(SCAN_NUMBER_CONFIRM):
        return
    with _lock:
        path = task_dir(task_id) / _NAME
        data = _load(task_id)
        previous = {(p["file"], p["page"]): p for p in data["pages"]}
        if not pages and not previous:
            return
        fresh = deepcopy(pages)
        lost = False
        for page in fresh:
            page["confirmed"] = False
            for item in page["items"]:
                item["choice"] = None
            old = previous.pop((page["file"], page["page"]), None)
            if old:
                lost |= _reconcile(old, page)
                if replace_page and (old.get("applied") or old.get("previous_version")):
                    page["previous_version"] = _version(old)
        for key, removed in previous.items():
            if replace_page and key != replace_page:
                fresh.append(removed)
            elif any(i.get("choice") for i in removed["items"]):
                lost = True
        if lost:
            _backup(path, data, "页面已更新，部分选择无法与新数字匹配")
        data["pages"] = fresh
        _Snapshot.model_validate(data)
        write_json(path, data)
        for key in [k for k in _failures if k[0] == task_id and replace_page in (None, k[1:])]:
            del _failures[key]


def _changed(page: dict) -> bool:
    return any(
        choice["kind"] != "unsure" and choice["value"] != item["current"]
        for item in page["items"] if (choice := item.get("choice"))
    )


def _redraw_state(key: tuple[str, str, int], page: dict) -> str:
    """Where the confirmed numbers of this page stand. Empty when nothing needs to be said."""
    if key in _active:
        return "redrawing"
    if _changed(page):
        return "" if not page["confirmed"] else "failed" if key in _failures else "not_applied"
    # An unsure choice is reported by its own count, never as a failed check.
    return "unverified" if any(i.get("unverified") and (i.get("choice") or {}).get("kind") != "unsure"
                               for i in page["items"]) else ""


def _summary(task_id: str, page: dict) -> dict:
    key = (task_id, page["file"], page["page"])
    state = _redraw_state(key, page)
    pending = sum(not item.get("choice") for item in page["items"])
    unsure = sum((item.get("choice") or {}).get("kind") == "unsure" for item in page["items"])
    unverified = sum(bool(i.get("unverified")) for i in page["items"])
    public = {k: v for k, v in page.items() if k != "previous_version"}
    return {**public, "unverified": unverified, "applied": bool(page.get("applied")), "pages_to_redraw": int(_changed(page)),
            "pending": pending, "unsure": unsure, "needs_review": bool(pending or unsure or unverified),
            "changed": _changed(page), "redraw_state": state, "redrawing": state == "redrawing",
            "redraw_error": _failures.get(key, "") if state == "failed" else ""}


def list_numbers(task_id: str) -> dict:
    if not is_enabled(SCAN_NUMBER_CONFIRM):
        return {"enabled": False, "pages": []}
    with _lock:
        data = _load(task_id)
        pages = [_summary(task_id, page) for page in data["pages"]]
    return {"enabled": True, "recovery": data.get("recovery", []), "pages": pages, "pages_to_redraw": sum(p["changed"] for p in pages)}


def changed_pages(task_id: str) -> list[tuple[str, int]]:
    return [(p["file"], p["page"]) for p in list_numbers(task_id)["pages"]
            if p["confirmed"] and p["changed"]]


def _page(data: dict, file: str, page: int) -> dict:
    for entry in data.get("pages", []):
        if entry["file"] == file and entry["page"] == page:
            return entry
    raise ValueError("这一页没有可确认的数字。")


def choose_number(task_id: str, *, file: str, page: int, item_id: int, kind: str, value: str = "") -> dict:
    with _lock:
        data = _load(task_id) if is_enabled(SCAN_NUMBER_CONFIRM) else {}
        entry = _page(data, file, page)
        if (task_id, file, page) in _active:
            raise ValueError("正在重新生成这一页，请稍后再修改数字。")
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
            entry.pop("applied", None)
            write_json(task_dir(task_id) / _NAME, data)
            _failures.pop((task_id, file, page), None)
        return _summary(task_id, entry)


def confirm_page(task_id: str, *, file: str, page: int) -> dict:
    with _lock:
        data = _load(task_id) if is_enabled(SCAN_NUMBER_CONFIRM) else {}
        entry = _page(data, file, page)
        if any(not item.get("choice") for item in entry["items"]):
            raise ValueError("请先逐处选择读法。看不清的数字可以选「暂不确定」。")
        entry["confirmed"] = True
        write_json(task_dir(task_id) / _NAME, data)
        return _summary(task_id, entry)


@dataclass(frozen=True)
class Redraw:
    task_id: str
    snapshot: dict

    def release(self, error: str) -> None:
        release_redraw(self.task_id, self.snapshot, error)

    def commit(self, image: str | None, readings: list[dict]) -> None:
        commit_redraw(self.task_id, self.snapshot, image, readings)

    def restore_callback(self):
        return partial(restore_numbers, self.task_id)


def claim_redraw(task_id: str, snapshot: dict) -> bool:
    key = (task_id, snapshot["file"], snapshot["page"])
    with _lock:
        if key in _active:
            return False
        entry = _page(_load(task_id), key[1], key[2])
        if not entry["confirmed"] or entry["items"] != snapshot["items"] or not _changed(entry):
            return False
        _active.add(key)
        return True


def release_redraw(task_id: str, snapshot: dict, error: str | None = None) -> None:
    """End a claim. ``None`` means the redraw never started, so an earlier failure still stands."""
    key = (task_id, snapshot["file"], snapshot["page"])
    with _lock:
        _active.discard(key)
        if error:
            _failures[key] = error
        elif error is not None:
            _failures.pop(key, None)


def commit_redraw(task_id: str, snapshot: dict, image: str | None, readings: list[dict]) -> None:
    with _lock:
        data = _load(task_id)
        entry = _page(data, snapshot["file"], snapshot["page"])
        if entry["items"] != snapshot["items"] or entry.get("image") != snapshot.get("image"):
            raise ValueError("页图或数字记录已经更新，请重新核对。")
        entry["previous_version"] = deepcopy(_version(entry))
        for item, reading in zip(entry["items"], readings, strict=True):
            choice = item["choice"]
            item["translated_box"] = reading["translated_box"]
            item["unverified"] = reading["unverified"]
            if choice["kind"] != "unsure":
                _set_current(item, choice["value"])
            elif reading["translated_box"]:
                _set_current(item, reading["current"])
        entry["image"] = image
        entry["applied"] = True
        _Snapshot.model_validate(data)
        write_json(task_dir(task_id) / _NAME, data)


def _set_current(item: dict, value: str) -> None:
    values = dict.fromkeys([item["current"], *item["alternatives"]])
    item["alternatives"] = [v for v in values if v != value]
    item["current"] = value


def restore_numbers(task_id: str, file: str, page: int, image: str | None) -> bool:
    if not is_enabled(SCAN_NUMBER_CONFIRM):
        return False
    with _lock:
        data = _load(task_id)
        for entry in data["pages"]:
            if entry["file"] != file or entry["page"] != page:
                continue
            previous = entry.get("previous_version")
            if not previous:
                return False
            if not image or previous.get("image") != image:
                raise ValueError("上一版页图与数字记录不一致，请重新核对。")
            current = _version(entry)
            entry.clear()
            entry.update(previous, file=file, page=page, previous_version=current)
            _Snapshot.model_validate(data)
            write_json(task_dir(task_id) / _NAME, data)
            _failures.pop((task_id, file, page), None)
            return True
        return False
