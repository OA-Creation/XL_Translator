"""Number occurrences from existing page recognition, in top-left image fractions."""
from __future__ import annotations

import math
import re
from typing import Any

from loguru import logger

from core.internal_switches import SCAN_NUMBER_CONFIRM, is_enabled

# Keep identifiers such as V-028 together. Units remain outside the editable value.
_TOKEN = re.compile(r"(?:[A-Za-z]+[-_]?|[+−-])?\d+(?:[.,]\d+)*")
Box = tuple[float, float, float, float]


def _box(row: dict, size: tuple[float, float]) -> Box | None:
    box = row.get("display_box") or row.get("review_box")
    if not box or len(box) != 4 or min(size) <= 0:
        return None
    coords = [float(v) / size[i % 2] for i, v in enumerate(box)]
    if not all(map(math.isfinite, coords)):
        return None
    x, y, r, b = (max(0., min(1., c)) for c in coords)
    return (x, y, r, b) if x < r and y < b else None


def _portion(box: Box, match: re.Match, angle: int, rotation: int) -> Box:
    # OCR provides line boxes, not character boxes. Estimate the span on the reading axis.
    x, y, r, b = box
    start, end = (i / len(match.string) for i in match.span())
    if angle in (180, 270):
        start, end = 1 - end, 1 - start
    if angle in (90, 270):
        y, b = y + start * (b - y), y + end * (b - y)
    else:
        x, r = x + start * (r - x), x + end * (r - x)
    for _ in range(rotation // 90):
        x, y, r, b = y, 1 - r, b, 1 - x
    return x, y, r, b


def build_numbers(rows: list[dict], size: tuple[float, float], rotation: int = 0) -> list[dict]:
    items = []
    for row in rows:
        if row.get("origin") not in {"ocr", "model_read"} and not (row.get("invisible_text") or row.get("scan_size")):
            continue
        box = _box(row, size)
        if not box:
            continue
        source = str(row.get("source_text") or "")
        ocr = str(row.get("ocr_text") or "")
        matches = list(_TOKEN.finditer(source)) or list(_TOKEN.finditer(ocr))
        local = _TOKEN.findall(ocr)
        translated = _TOKEN.findall(str(row.get("translation") or "")) if row.get("decision") == "write" else []
        for index, match in enumerate(matches):
            # Don't shift readings onto a neighbour if recognition lost a number.
            current = translated[index] if len(translated) == len(matches) else match[0]
            values = [match[0]]
            if len(local) == len(matches):
                values.append(local[index])
            span = _portion(box, match, int(row.get("display_rotation") or 0), rotation)
            x, y, r, b = span
            pad = min(r - x, b - y) * .5
            crop = [max(0., x-pad), max(0., y-pad), min(1., r+pad), min(1., b+pad)]
            items.append({"id": len(items) + 1, "box": list(span), "crop": crop,
                          "current": current, "alternatives": [v for v in dict.fromkeys(values) if v != current],
                          "choice": None})
    return items


def remember_numbers(runner: Any, key: tuple[str, int], rows: list[dict], size: tuple[float, float]) -> None:
    if not is_enabled(SCAN_NUMBER_CONFIRM):
        return
    try:
        rotation = getattr(runner, "_scan_page_rotations", {}).get(key, 0)
        items = build_numbers(rows, size, rotation)
        with runner._page_text_lock:
            runner.__dict__.setdefault("_scan_numbers", {})[key] = items
    except (ValueError, TypeError, ArithmeticError) as exc:
        logger.warning(f"[PDF] 第 {key[1]} 页数字定位失败：{exc!r}")


def _apply_output(items: list[dict], rows: list[dict], size: tuple[int, int]) -> None:
    # Use an existing redrawn OCR reading only for an unambiguous, colocated number.
    outputs = []
    for row in rows:
        box = _box(row, size)
        if box:
            for match in _TOKEN.finditer(str(row.get("source_text") or "")):
                outputs.append((_portion(box, match, int(row.get("display_rotation") or 0), 0), match[0]))
    for item in items:
        x, y, r, b = item["box"]
        hits = [(box, value) for box, value in outputs
                if x <= (box[0]+box[2])/2 <= r and y <= (box[1]+box[3])/2 <= b]
        if len(hits) == 1:
            box, value = hits[0]
            item["translated_box"] = list(box)
            item["alternatives"] = [v for v in [item["current"], *item["alternatives"]] if v != value]
            item["current"] = value


def number_page(runner: Any, record: Any, page: Any) -> dict | None:
    key = (str(record.source_path), int(page.page_number))
    items = [dict(i) for i in getattr(runner, "_scan_numbers", {}).get(key, [])]
    if not items or not page.translated_image_path or page.placeholder:
        return None
    cached = getattr(runner, "_redrawn_ocr_cache", {}).get(key)
    if cached:
        _apply_output(items, *cached)
    return {"file": record.relative_path, "page": key[1], "items": items, "confirmed": False}
