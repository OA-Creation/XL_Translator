"""Local PP-OCR benchmark. Run from the repo root with an isolated app directory.

TRANSLATOR_APP_DATA_DIR=$(mktemp -d) .venv/bin/python3 -m scripts.ocr_mixed
The first run installs the same local components as scripts.ocr_benchmark.
"""

import io
import math
import os
import re
import sys
from pathlib import Path

import numpy as np
import pymupdf
from PIL import Image, ImageFilter

from scripts import ocr_benchmark as bench

# Original drawing labels and scan recipe from the mixed OCR experiment (ba1c0969).
PACKS = {"ru": "cyrillic", "ko": "korean"}
LABELS = {
    "ru": ("ВЕСТИБЮЛЬ", "ОФИС", "Шахта коммуникаций", "120 мм", "1000 кг"),
    "ko": ("출입구", "사무실", "배관 샤프트", "200 mm", "1150 kg"),
}


def drawing(language):
    lobby, office, shaft, wall, load = LABELS[language]
    with pymupdf.open() as doc:
        page = doc.new_page(width=432, height=288)
        for x in (54, 162, 270, 378):
            page.draw_line((x, 48), (x, 208), width=2)
        for y in (48, 128, 208):
            page.draw_line((54, y), (378, y), width=2)
        page.draw_rect((54, 226, 378, 270))
        page.draw_line((216, 226), (216, 270))

        def put(text, x, y, rotation=0):
            w, h = (14, 96) if rotation else (51, 14)
            rect = pymupdf.Rect(x - w, y - h, x + w, y + h)
            spare, scale = page.insert_htmlbox(
                rect,
                text,
                css="* {font: 10pt sans-serif; text-align: center}",
                rotate=rotation,
            )
            if spare < 0 or scale != 1:
                raise ValueError(text)

        for x, dim, room, spec in zip(
            (108, 216, 324),
            ("3600", "7200", "3600"),
            (lobby, "会议室", office),
            (wall, "25 mm", load),
        ):
            put(dim, x, 30)
            put(room, x, 92)
            put(spec, x, 172)
        put("管道井", 30, 128, 90)
        put(shaft, 408, 128, 270)
        put("一层平面图", 135, 252)
        put("图号 JS-101", 297, 252)
        pix = page.get_pixmap(dpi=300, colorspace=pymupdf.csGRAY)
        image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
        from core.formats.pdf.pdf_vector import extract

        return image, extract.native_rows(page, 300)


def scan(image, truth, seed):
    size = tuple(int(v * 0.75) for v in image.size)
    paper = image.resize(size, Image.Resampling.BILINEAR)
    paper = paper.rotate(0.6, resample=Image.Resampling.BICUBIC, fillcolor=255)
    pixels = np.asarray(paper.filter(ImageFilter.GaussianBlur(0.7)), dtype=np.float32)
    noise = np.random.default_rng(seed).normal(0, 9, pixels.shape)
    noisy = Image.fromarray(
        np.clip(pixels * 0.85 + 30 + noise, 0, 255).astype(np.uint8)
    )
    buf = io.BytesIO()
    noisy.save(buf, "JPEG", quality=55)

    # Pillow rotates about the image centre, with y increasing downwards.
    cx, cy = size[0] / 2, size[1] / 2
    c, s = math.cos(math.radians(0.6)), math.sin(math.radians(0.6))

    def transform(x, y):
        x, y = x * 0.75 - cx, y * 0.75 - cy
        return cx + c * x + s * y, cy - s * x + c * y

    def bounds(box):
        xs, ys = zip(*(transform(x, y) for x in box[::2] for y in box[1::2]))
        return [min(xs), min(ys), max(xs), max(ys)]

    return Image.open(buf).convert("L"), [
        dict(t, display_box=bounds(t["display_box"])) for t in truth
    ]


def score(truth, rows):
    """Count exact normalized labels, digit runs (including IDs), complete
    measurements, and exact transcriptions of vertically printed labels.
    """
    # A detection can contribute to only one label, even if it spans two cells.
    groups = [[] for _ in truth]
    for row in rows:
        box = row["display_box"]
        overlaps = [bench._inter(box, t["display_box"]) for t in truth]
        if overlaps and max(overlaps) >= 0.5 * bench._area(box):
            groups[overlaps.index(max(overlaps))].append(row)

    totals = {}
    for label, hits in zip(truth, groups):
        want = bench._norm(label["source_text"])
        if label["display_rotation"]:
            text = bench._matched_text(label, hits)
        else:
            # Each cell is a single line. Scan skew can shift adjacent tops
            # across the page benchmark's 20-pixel line boundary.
            hits.sort(key=lambda row: row["display_box"][0])
            text = "".join(row["source_text"] for row in hits)
        got = bench._norm(text)
        checks = {"labels": want == got}
        if label["display_rotation"]:
            checks["rotated"] = want == got
        if re.search(r"\d", want):
            checks["numbers"] = re.findall(r"\d+", want) == re.findall(r"\d+", got)
        if want.endswith(("mm", "kg", "мм", "кг")):
            checks["units"] = want == got
        for category, correct in checks.items():
            counts = totals.setdefault(category, [0, 0])
            counts[0] += int(correct)
            counts[1] += 1
    return totals


def check_app_data_dir():
    data = os.environ.get("TRANSLATOR_APP_DATA_DIR")
    if not data or not data.strip():
        raise SystemExit("Set TRANSLATOR_APP_DATA_DIR to a temporary directory")
    from tests.app_data_isolation import is_inside_real_app_data_dir

    candidate = Path(data).expanduser().resolve()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    if is_inside_real_app_data_dir(candidate) or candidate.is_relative_to(
        (base / "Translator").resolve()
    ):
        raise SystemExit("Set TRANSLATOR_APP_DATA_DIR to a temporary directory")


def main():
    check_app_data_dir()
    from core.formats.pdf.ppocr_component import make_reader, shutdown_reader

    bench._install(False)
    reader = make_reader()
    if reader is None or not set(PACKS.values()).issubset(reader.packs):
        raise SystemExit("Install PP-OCR with the Korean and Cyrillic packs")
    try:
        for language, pack in PACKS.items():
            clean = drawing(language)
            scanned = scan(*clean, seed=sum(map(ord, "dzh" + language)))
            for variant, (image, truth) in (("drawing", clean), ("scan", scanned)):
                rows = reader(image, packs=(pack,))
                print(language, variant, score(truth, rows))
    finally:
        shutdown_reader()


if __name__ == "__main__":
    main()
