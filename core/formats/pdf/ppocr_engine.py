"""Chinese / Japanese text recognition with the PP-OCR models (ONNX Runtime).

Tesseract's Chinese data reads drawing lettering badly (wrong characters, junk
around table lines); the PP-OCR models (PaddleOCR, Apache-2.0, as shipped by
RapidOCR) read Chinese, Japanese and Latin script in one pass.  This module is
only the networks and their pre/post-processing -- text detection (DB) and
line recognition (CTC) -- following RapidOCR / PaddleOCR; how a drawing is cut
into tiles and how the lines become rows lives in ``core.pdf_vector.extract``.

The base recogniser has no Korean, Cyrillic or Arabic letters (Russian comes out
as Latin look-alikes: ОХРАНА -> OXPAHA).  Language packs -- PaddleOCR's PP-OCRv5
recognisers for those scripts, on the same detector -- read the same line crops
again when asked, and a pack's reading replaces the base one line by line when it
holds the pack's script and is about as sure (``recognize(crops, packs)``), so a
Chinese-Russian drawing keeps its Chinese lines from the base model.

Needs ``onnxruntime``, ``numpy`` and ``cv2`` (the last two come with the PDF
component).  This module lives under ``core`` and must never import from ``api``.
"""
from __future__ import annotations

import math
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# DB post-processing (RapidOCR defaults for PP-OCRv6)
DET_THRESH = 0.3
DET_BOX_THRESH = 0.5
DET_UNCLIP = 1.6
DET_MAX_CANDIDATES = 3000
DET_MIN_SIZE = 3
REC_HEIGHT = 48
REC_MIN_WIDTH = 320
REC_BATCH = 8

# language packs: the script a pack's reading must hold to replace the base reading,
# and how much less sure than the base it may be (measured on public sample pages,
# 2026-12: Korean 15 -> 94 %, Russian 8 -> 83 %, Arabic 0 -> 80 % of lines exactly right)
PACK_SCRIPTS = {
    "korean": re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]"),
    "cyrillic": re.compile(r"[\u0400-\u04ff]"),
    "arabic": re.compile(r"[\u0600-\u06ff\u0750-\u077f]"),
}
PACK_MARGIN = 0.05
# Capital Russian words made only of letters that look Latin (ОХРАНА, ВЕНТКАМЕРА) are read
# surely by the base model (OXPAHA, score 1.0) and unsurely by the pack, which mixes the two
# alphabets.  On a page whose own language is written in Cyrillic, such a base reading is
# the Cyrillic word.
_LOOK_ALIKES = {"cyrillic": str.maketrans("ABCEHKMOPTXYacepoxy", "АВСЕНКМОРТХУасероху")}
# CTC reads left to right: these packs' lines are written right to left
RTL_PACKS = frozenset({"arabic"})


@dataclass
class LineRead:
    text: str
    score: float
    # per character: probability and position (x from the left edge of the crop, px)
    chars: list[tuple[str, float, float, float]] = field(default_factory=list)
    # read by a right-to-left pack: text and chars are in visual (left to right)
    # order, ``logical_order`` gives the reading order
    rtl: bool = False


def _cv2():
    import cv2  # noqa: PLC0415 - loaded with the PDF component

    return cv2


def _ort():
    import onnxruntime  # noqa: PLC0415 - part of the optional Chinese recognition pack

    return onnxruntime


def _session_options(threads: int | None):
    ort = _ort()
    opts = ort.SessionOptions()
    if threads:
        opts.intra_op_num_threads = int(threads)
    opts.inter_op_num_threads = 1
    opts.log_severity_level = 3
    # no memory arena: tiles and line widths vary, and an arena keeps its largest
    # allocation for the life of the process (RapidOCR's setting too)
    opts.enable_cpu_mem_arena = False
    return opts


class _Recognizer:
    """One line-recognition model and its character list."""

    def __init__(self, model: Path | str, opts, rtl: bool = False):
        self.session = _ort().InferenceSession(str(model), sess_options=opts, providers=["CPUExecutionProvider"])
        meta = self.session.get_modelmeta().custom_metadata_map
        keys = (meta.get("character") or "").splitlines()
        if not keys:
            raise ValueError("recognition model has no character list")
        # CTC: index 0 is the blank, the space comes last (PaddleOCR's dictionary convention)
        self.chars = ["", *keys, " "]
        self.input = self.session.get_inputs()[0].name
        self.rtl = rtl


class PPOCR:
    """One detector, the base recogniser and optional language packs (``packs``:
    pack name -> model file, loaded on first use); ``detect`` / ``recognize`` are
    thread-safe."""

    def __init__(self, det_model: Path | str, rec_model: Path | str, threads: int | None = None,
                 packs: Mapping[str, Path | str] | None = None):
        self._opts = _session_options(threads)
        self.det = _ort().InferenceSession(str(det_model), sess_options=self._opts,
                                           providers=["CPUExecutionProvider"])
        self._base = _Recognizer(rec_model, self._opts)
        self.chars = self._base.chars
        self._det_in = self.det.get_inputs()[0].name
        self._pack_files = {name: path for name, path in (packs or {}).items() if name in PACK_SCRIPTS}
        self._packs: dict[str, _Recognizer] = {}
        self._lock = threading.Lock()

    @property
    def packs(self) -> frozenset[str]:
        """The language packs this reader has."""
        return frozenset(self._pack_files)

    def _pack(self, name: str) -> _Recognizer:
        with self._lock:
            if name not in self._packs:
                self._packs[name] = _Recognizer(self._pack_files[name], self._opts, rtl=name in RTL_PACKS)
            return self._packs[name]

    # ------------------------------------------------------------ detection

    def detect(self, gray: np.ndarray) -> list[tuple[np.ndarray, float]]:
        """Text boxes in ``gray`` (uint8, H x W) as (4 x 2 float corners: tl, tr, br, bl; score).

        The image is read at its own size (rounded to a multiple of 32): drawings
        keep small lettering only at full resolution, so callers cut big pages
        into tiles rather than shrinking them.
        """
        cv2 = _cv2()
        h, w = gray.shape[:2]
        rh, rw = max(32, int(round(h / 32) * 32)), max(32, int(round(w / 32) * 32))
        img = cv2.resize(gray, (rw, rh)) if (rh, rw) != (h, w) else gray
        x = (img.astype(np.float32) / 255.0 - 0.5) / 0.5
        x = np.repeat(x[None, None, :, :], 3, axis=1)
        prob = self.det.run(None, {self._det_in: x})[0][0, 0]
        mask = cv2.dilate((prob > DET_THRESH).astype(np.uint8), np.ones((2, 2), np.uint8))
        contours, _ = cv2.findContours(mask * 255, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        out = []
        for contour in contours[:DET_MAX_CANDIDATES]:
            rect = cv2.minAreaRect(contour)
            if min(rect[1]) < DET_MIN_SIZE:
                continue
            pts = cv2.boxPoints(rect)
            score = _box_score(prob, pts)
            if score < DET_BOX_THRESH:
                continue
            (cx, cy), (bw, bh), angle = rect
            # unclip: grow every side by area * ratio / perimeter (PaddleOCR's DB rule;
            # for a rectangle the rounded offset polygon has this bounding rectangle)
            d = bw * bh * DET_UNCLIP / (2 * (bw + bh))
            bw, bh = bw + 2 * d, bh + 2 * d
            if min(bw, bh) < DET_MIN_SIZE + 2:
                continue
            pts = cv2.boxPoints(((cx, cy), (bw, bh), angle))
            pts[:, 0] = np.clip(np.round(pts[:, 0] / rw * w), 0, w - 1)
            pts[:, 1] = np.clip(np.round(pts[:, 1] / rh * h), 0, h - 1)
            pts = _order(pts)
            if np.linalg.norm(pts[0] - pts[1]) <= 3 or np.linalg.norm(pts[0] - pts[3]) <= 3:
                continue
            out.append((pts, float(score)))
        return out

    # ---------------------------------------------------------- recognition

    def recognize(self, crops: list[np.ndarray], packs=(), own: str = "") -> list[LineRead]:
        """Read text lines; every crop is one horizontal line (uint8 gray, any size).

        With ``packs`` every line is read again by each of those language packs; a
        pack's reading wins when it holds the pack's script and its score is at most
        PACK_MARGIN under the base reading's (the surest such pack wins).  ``own`` is
        the pack of the page's own language: where it reads its script but loses, a
        base reading made only of look-alike letters is taken as that script."""
        best = self._read(self._base, crops)
        base = list(best)
        for name in packs:
            if name not in self._pack_files:
                continue
            script = PACK_SCRIPTS[name]
            table = _LOOK_ALIKES.get(name) if name == own else None
            for i, read in enumerate(self._read(self._pack(name), crops)):
                if not script.search(read.text):
                    continue
                if read.score >= base[i].score - PACK_MARGIN:
                    if best[i] is base[i] or read.score > best[i].score:
                        best[i] = read
                elif table and best[i] is base[i]:
                    best[i] = _as_script(base[i], table) or best[i]
        return best

    def _read(self, model: _Recognizer, crops: list[np.ndarray]) -> list[LineRead]:
        cv2 = _cv2()
        results: list[LineRead | None] = [None] * len(crops)
        order = sorted(range(len(crops)), key=lambda i: crops[i].shape[1] / max(1, crops[i].shape[0]))
        for start in range(0, len(order), REC_BATCH):
            idx = order[start:start + REC_BATCH]
            ratios = [crops[i].shape[1] / max(1, crops[i].shape[0]) for i in idx]
            width = int(REC_HEIGHT * max(REC_MIN_WIDTH / REC_HEIGHT, *ratios))
            batch = np.zeros((len(idx), 3, REC_HEIGHT, width), np.float32)
            used = []
            for n, i in enumerate(idx):
                c = crops[i]
                rw = min(width, int(math.ceil(REC_HEIGHT * c.shape[1] / max(1, c.shape[0]))))
                rw = max(1, rw)
                img = cv2.resize(c, (rw, REC_HEIGHT)).astype(np.float32)
                batch[n, :, :, :rw] = ((img / 255.0) - 0.5) / 0.5
                used.append(rw)
            preds = model.session.run(None, {model.input: batch})[0]
            frames = preds.shape[1]
            for n, i in enumerate(idx):
                results[i] = _decode(model, preds[n], width / frames, crops[i].shape[1] / used[n])
        return [r or LineRead("", 0.0) for r in results]


def _decode(model: _Recognizer, pred: np.ndarray, frame_px: float, scale: float) -> LineRead:
    ids = pred.argmax(axis=1)
    probs = pred.max(axis=1)
    chars = []
    prev = -1
    for t, k in enumerate(ids):
        k = int(k)
        if k != prev and k != 0:
            chars.append([model.chars[k] if k < len(model.chars) else "", float(probs[t]), t, t])
        elif k == prev and k != 0 and chars:
            chars[-1][3] = t
        prev = k
    out = []
    for ch, p, t0, t1 in chars:
        if not ch:
            continue
        out.append((ch, p, t0 * frame_px * scale, (t1 + 1) * frame_px * scale))
    text = "".join(c[0] for c in out)
    score = float(np.mean([c[1] for c in out])) if out else 0.0
    return LineRead(text, score, out, rtl=model.rtl)


def logical_order(text: str) -> str:
    """A right-to-left line read left to right, in reading order: runs of Latin
    letters, digits and the signs between them stay as they are, everything else
    turns around (PaddleOCR's ``CTCLabelDecode.pred_reverse``)."""
    parts: list[str] = []
    run = ""
    for ch in text:
        if re.match(r"[a-zA-Z0-9 :*./%+-]", ch):
            run += ch
            continue
        if run:
            parts.append(run)
            run = ""
        parts.append(ch)
    if run:
        parts.append(run)
    return "".join(reversed(parts))


def _as_script(read: LineRead, table: dict) -> LineRead | None:
    """``read`` in the other alphabet when all its letters (two or more) have a look-alike there."""
    letters = [c for c in read.text if c.isalpha()]
    if len(letters) < 2 or any(ord(c) not in table for c in letters):
        return None
    chars = [(c.translate(table), p, a, b) for c, p, a, b in read.chars]
    return LineRead(read.text.translate(table), read.score, chars, rtl=read.rtl)


def _order(pts: np.ndarray) -> np.ndarray:
    """Corners as top-left, top-right, bottom-right, bottom-left."""
    xs = pts[np.argsort(pts[:, 0]), :]
    left = xs[:2][np.argsort(xs[:2, 1])]
    right = xs[2:][np.argsort(xs[2:, 1])]
    return np.array([left[0], right[0], right[1], left[1]], dtype=np.float32)


def _box_score(prob: np.ndarray, pts: np.ndarray) -> float:
    cv2 = _cv2()
    h, w = prob.shape
    x0 = int(np.clip(np.floor(pts[:, 0].min()), 0, w - 1))
    x1 = int(np.clip(np.ceil(pts[:, 0].max()), 0, w - 1))
    y0 = int(np.clip(np.floor(pts[:, 1].min()), 0, h - 1))
    y1 = int(np.clip(np.ceil(pts[:, 1].max()), 0, h - 1))
    mask = np.zeros((y1 - y0 + 1, x1 - x0 + 1), np.uint8)
    shifted = pts.copy()
    shifted[:, 0] -= x0
    shifted[:, 1] -= y0
    cv2.fillPoly(mask, shifted.reshape(1, -1, 2).astype(np.int32), 1)
    return float(cv2.mean(prob[y0:y1 + 1, x0:x1 + 1], mask)[0])


def crop_quad(gray: np.ndarray, quad: np.ndarray) -> np.ndarray:
    """The quad straightened into an upright crop (PaddleOCR's get_rotate_crop_image)."""
    cv2 = _cv2()
    w = int(max(np.linalg.norm(quad[0] - quad[1]), np.linalg.norm(quad[2] - quad[3])))
    h = int(max(np.linalg.norm(quad[0] - quad[3]), np.linalg.norm(quad[1] - quad[2])))
    dst = np.array([[0, 0], [w, 0], [w, h], [0, h]], np.float32)
    m = cv2.getPerspectiveTransform(quad.astype(np.float32), dst)
    return cv2.warpPerspective(gray, m, (max(1, w), max(1, h)), borderMode=cv2.BORDER_REPLICATE,
                               flags=cv2.INTER_CUBIC)
