"""Per-task number choices. Confirmation and applying a change are separate operations."""
from __future__ import annotations

import json
from collections import Counter
from copy import deepcopy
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


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class _Choice(_Record):
    kind: Literal["pick", "typed", "unsure"]
    value: str = Field(max_length=200)


class _Item(_Record):
    id: int = Field(gt=0)
    current: str = Field(min_length=1)
    alternatives: list[str]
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


class _Page(_Record):
    file: str = Field(min_length=1)
    page: int = Field(gt=0)
    items: list[_Item] = Field(min_length=1)
    confirmed: bool
    image: str | None = None

    @model_validator(mode="after")
    def check_page(self):
        if len({i.id for i in self.items}) != len(self.items) or (self.confirmed and any(not i.choice for i in self.items)):
            raise ValueError("数字确认记录不完整")
        return self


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
    if not is_enabled(SCAN_NUMBER_CONFIRM):
        return {"enabled": False, "pages": []}
    with _lock:
        data = _load(task_id)
        return {"enabled": True, "pages": [_summary(page) for page in data["pages"]],
                "recovery": data.get("recovery", [])}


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
        data = _load(task_id) if is_enabled(SCAN_NUMBER_CONFIRM) else {}
        entry = _page(data, file, page)
        if any(not item.get("choice") for item in entry["items"]):
            raise ValueError("请先逐处选择读法。看不清的数字可以选「暂不确定」。")
        entry["confirmed"] = True
        write_json(task_dir(task_id) / _NAME, data)
        return _summary(entry)
