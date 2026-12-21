"""Number occurrences from existing page recognition, in top-left image fractions."""
from __future__ import annotations

from difflib import SequenceMatcher
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import math
import re
from typing import Any

from loguru import logger
from PIL import Image

from core.internal_switches import SCAN_NUMBER_CONFIRM, is_enabled

# Keep identifiers such as V-028 together. Units remain outside the editable value.
_TOKEN = re.compile(r"(?:(?<![A-Za-z0-9])[A-Za-z]+[-_]?|(?<!\d)[+−-])?\d+(?:[.,]\d+)*")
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
    if angle in (90, 180):
        start, end = 1 - end, 1 - start
    if angle in (90, 270):
        y, b = y + start * (b - y), y + end * (b - y)
    else:
        x, r = x + start * (r - x), x + end * (r - x)
    for _ in range(rotation // 90):
        x, y, r, b = y, 1 - r, b, 1 - x
    return x, y, r, b


def _aligned(source: str, ocr: str):
    primary, local = (list(_TOKEN.finditer(text)) for text in (source, ocr))
    if not primary or not local or len(primary) == len(local):
        for i, match in enumerate(primary or local):
            yield match, match[0], local[i][0] if local else None, not primary
        return
    # Anchor on identical tokens. Unequal gaps are independent evidence, never
    # candidate replacements for the adjacent matched token.
    matcher = SequenceMatcher(None, [m[0] for m in primary], [m[0] for m in local], autojunk=False)
    for _, a, b, c, d in matcher.get_opcodes():
        if b - a == d - c:
            for first, second in zip(primary[a:b], local[c:d]):
                yield second if len(local) > len(primary) else first, first[0], second[0], False
        else:
            for match in primary[a:b] + local[c:d]:
                yield match, match[0], None, True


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
        matches = list(_aligned(source, ocr))
        translated = _TOKEN.findall(str(row.get("translation") or "")) if row.get("decision") == "write" else []
        for index, (match, reading, other, unresolved) in enumerate(matches):
            current = translated[index] if not unresolved and len(translated) == len(matches) else reading
            values = [reading, other] if other else [reading]
            span = _portion(box, match, int(row.get("display_rotation") or 0), rotation)
            x, y, r, b = span
            pad = min(r - x, b - y) * .5
            crop = [max(0., x-pad), max(0., y-pad), min(1., r+pad), min(1., b+pad)]
            items.append({"id": len(items) + 1, "box": list(span), "crop": crop,
                          "current": current, "alternatives": [v for v in dict.fromkeys(values) if v != current],
                          "choice": None, "unresolved": unresolved})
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


def _fingerprint(image: Image.Image) -> str:
    digest = sha256(str(image.size).encode())
    for y in range(0, image.height, 256):
        strip = image.crop((0, y, image.width, min(y + 256, image.height)))
        digest.update(strip.convert("RGBA").tobytes())
    return digest.hexdigest()


def remember_output(context: Any, image: bytes | Image.Image, rows: list[dict]) -> None:
    # Retry scoring may select any candidate. Bind each reading to its pixels,
    # including the existing second OCR pass after a local repair.
    if not is_enabled(SCAN_NUMBER_CONFIRM) or context is None:
        return
    try:
        if isinstance(image, bytes):
            with Image.open(BytesIO(image)) as decoded:
                remember_output(context, decoded, rows)
            return
        context.number_readings[_fingerprint(image)] = (
            [row for row in rows if _TOKEN.search(str(row.get("source_text") or ""))], image.size
        )
    except (AttributeError, OSError, ValueError) as exc:
        logger.debug(f"[PDF] 无法记录译图数字：{exc!r}")


def number_page(runner: Any, record: Any, page: Any) -> dict | None:
    key = (str(record.source_path), int(page.page_number))
    items = [dict(i) for i in getattr(runner, "_scan_numbers", {}).get(key, [])]
    if not items or not page.translated_image_path or page.placeholder:
        return None
    result = {"file": record.relative_path, "page": key[1], "items": items, "confirmed": False}
    context = getattr(runner, "_page_text_contexts", {}).get(key)
    try:
        with Image.open(Path(page.translated_image_path)) as image:
            fingerprint = _fingerprint(image)
        result["image"] = fingerprint
        cached = getattr(context, "number_readings", {}).get(fingerprint)
        if cached:
            _apply_output(items, *cached)
    except (OSError, ValueError, TypeError) as exc:
        logger.debug(f"[PDF] 译图数字无法匹配，保留原读法：{exc!r}")
    return result
