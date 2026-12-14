"""CAD 双语排版体检：把样图用假模型翻一遍，量出压字、出格、重复翻译、拆片、超宽单行。

方案见 /mnt/project-files/cad-layout-rules/方案-2026-12-14.md（maple 2026-12-14 确认）第 4⑤、9 节。
和 ``cad_layout_check.py`` 的区别：那个只比两张图报新出现的压字和穿线；这个按「一条译文对一段原文」
配对，出比例和距离这类数字，改排版前后各跑一次就能对比。

两种用法（仓库根目录）::

    # 1) 合成样图 + 仓库里的测试图，用假模型跑应用默认的双语对照，结果写到 --out
    ./.venv/bin/python3 agent/testing/cad_layout_bench.py run --out .runtime/self-tests/cad-layout-bench

    # 2) 量一张已经翻好的真图（Mac 上命令行用）：原图 DXF、译图 DXF
    ./.venv/bin/python3 agent/testing/cad_layout_bench.py measure 原图.dxf 译图.dxf --source-lang zh --target-lang fr

指标（模型空间和图纸空间里的文字，含 INSERT 引用的图块及嵌套块里的文字）：

- ``overlap_rate``：译文外框压到别的文字（重叠面积超过较小框的 5%）的比例；
- ``out_of_container_rate``：原文在一个封闭小格或房间里（线围成，宽 ≤60 字高、高 ≤20 字高），
  译文外框出了这个格的比例；
- ``wide_single_line_15`` / ``wide_single_line_20``：译文只有一行、宽度超过原文 1.5 / 2 倍的比例；
- ``duplicate_existing``：原图里这段原文旁边（上下 2.5 字高内且左右有重叠，或多行说明左右 6 字高内并排）
  已有目标语言文字，
  我们还是又翻了一遍的条数；
- ``fragment_groups`` / ``fragment_texts``：同一行紧挨着（间隔 ≤1 个字高、中间没有竖线、同一格）的
  几段原文被拆开各翻各的，组数和条数；
- ``gap_mean_h`` / ``gap_max_h`` / ``far_count``：译文离原文的空隙（按原文字高计）均值、最大值、超过
  3 个字高的条数；
- ``height_ratio_median`` / ``height_ratio_max``：译文字高 ÷ 原文字高的中位数、最大值；
- ``joined_single_line``：几段原文（多行文字的几段、说明的几条）的译文被拼成一行的条数；
- ``unplaced``：送去翻译、拿到译文、图上却找不到这条译文的条数；
- ``legacy_gbk_untranslated``：老编码中文（GBK 字节被当西文读成 »ù 这类）没有翻的条数；
- ``side_table_texts``：画在旁边另一张译文表里的译文条数（译文在新画的格里，原图那里没有格）。
  这些不算距离、不算超宽，出格按新表的格算。

查原因用的细分（写进 metrics.json 和 diagnose.md，不进 metrics.md 的表）：

- ``overlap_kinds``：压字压到的是什么——``own_source`` 自己的原文、``other_source`` 别的原文、
  ``existing_target`` 原图里本来就有的目标语言文字、``translation`` 别的新译文；
- ``overlap_flagged``：压字的译文里，报告里已经列进「请复核」（layout_overflow）的条数；
- ``duplicate_matching``：重复翻译里，旁边那段目标语言文字数字和长度也对得上（按「已有译文」同一套内容核对）的条数，
  这些是「已有译文跳过」本该认出来的；其余多半只是挨得近的别的文字；
- ``overflow_reasons``：报告里 layout_overflow 按原因分的条数；``existing_translation``：报告里认出已有译文跳过的条数。

真图各张语言不同时，``--drawing 图::fr>zh`` 给这张图单独指定方向（不写用 --source-lang/--target-lang）。

外框按应用里同一套字宽估算（``core.cad_bilingual_v3.resolve_dxf_text_geometry``），旋转文字用外接
矩形近似，对数字的影响只在旋转文字多的图上明显。
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import re
import statistics
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.cad_bilingual_v3 import resolve_dxf_text_geometry
from core.cad_control_codes import strip_cad_controls
from core.cad_layout import _style_fonts
from core.cad_layout_units import _content_matches
from core.cad_translation import (
    CadPipelineOptions,
    CadTranslationPipeline,
    _detect_dxf_encoding,
    _read_dxf_records,
)
from core.text_language import TARGET, classify_text_language

SAMPLES_DIR = ROOT / "tests" / "fixtures" / "cad" / "layout_bench"
TEXT_TYPES = {"TEXT", "MTEXT", "ATTRIB"}
_CJK = re.compile(r"[㐀-鿿]")

# (样图, 原文语言, 目标语言)。合成样图见 tests/fixtures/cad/layout_bench/make_samples.py。
DEFAULT_SAMPLES: tuple[tuple[str, str, str], ...] = (
    ("tests/fixtures/cad/layout_bench/dense_rooms.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/legend_table.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/section_table.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/leader_callouts.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/notes_mtext.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/existing_bilingual.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/bilingual_notes_fr_source.dxf", "fr", "zh"),
    ("tests/fixtures/cad/layout_bench/legacy_gbk_codepage.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/dense_structure.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/numbered_notes.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/title_block.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/legacy_notes_bilingual.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/existing_pairs_unsure.dxf", "zh", "fr"),
    ("tests/quality_bench/readme_samples/floor_plan.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layered_sample.dxf", "zh", "fr"),
)


@dataclass
class TextItem:
    handle: str
    etype: str
    layer: str
    text: str
    height: float
    line_count: int
    box: tuple[float, float, float, float]  # left, bottom, right, top（外接矩形）

    @property
    def width(self) -> float:
        return self.box[2] - self.box[0]

    @property
    def center(self) -> tuple[float, float]:
        return ((self.box[0] + self.box[2]) / 2, (self.box[1] + self.box[3]) / 2)


@dataclass
class Drawing:
    texts: list[TextItem]
    horizontals: list[tuple[float, float, float]]  # y, x0, x1
    verticals: list[tuple[float, float, float]]  # x, y0, y1


@dataclass
class Metrics:
    name: str
    source_lang: str
    target_lang: str
    translated_sources: int = 0
    translation_entities: int = 0
    overlap: int = 0
    out_of_container: int = 0
    in_container: int = 0
    wide_15: int = 0
    wide_20: int = 0
    single_line: int = 0
    duplicate_existing: int = 0
    fragment_groups: int = 0
    fragment_texts: int = 0
    gaps_h: list[float] = field(default_factory=list)
    height_ratios: list[float] = field(default_factory=list)
    joined_single_line: int = 0
    unplaced: int = 0
    legacy_gbk_untranslated: int = 0
    side_table_texts: int = 0
    overlap_kinds: dict[str, int] = field(default_factory=dict)
    overlap_flagged: int = 0
    duplicate_matching: int = 0
    overflow_reasons: dict[str, int] = field(default_factory=dict)
    existing_translation: int = 0
    examples: dict[str, list[str]] = field(default_factory=dict)

    def example(self, kind: str, text: str, limit: int = 5) -> None:
        bucket = self.examples.setdefault(kind, [])
        if len(bucket) < limit:
            bucket.append(text[:120])

    def summary(self) -> dict[str, Any]:
        def rate(part: int, whole: int) -> float:
            return round(part / whole, 3) if whole else 0.0

        return {
            "name": self.name,
            "languages": f"{self.source_lang}->{self.target_lang}",
            "translated_sources": self.translated_sources,
            "translation_entities": self.translation_entities,
            "overlap_rate": rate(self.overlap, self.translation_entities),
            "out_of_container_rate": rate(self.out_of_container, self.in_container),
            "in_container": self.in_container,
            "wide_single_line_15": rate(self.wide_15, self.translation_entities),
            "wide_single_line_20": rate(self.wide_20, self.translation_entities),
            "single_line_rate": rate(self.single_line, self.translation_entities),
            "duplicate_existing": self.duplicate_existing,
            "fragment_groups": self.fragment_groups,
            "fragment_texts": self.fragment_texts,
            "gap_mean_h": round(statistics.fmean(self.gaps_h), 2) if self.gaps_h else 0.0,
            "gap_max_h": round(max(self.gaps_h), 2) if self.gaps_h else 0.0,
            "far_count": sum(1 for g in self.gaps_h if g > 3.0),
            "height_ratio_median": round(statistics.median(self.height_ratios), 2) if self.height_ratios else 0.0,
            "joined_single_line": self.joined_single_line,
            "height_ratio_max": round(max(self.height_ratios), 2) if self.height_ratios else 0.0,
            "unplaced": self.unplaced,
            "legacy_gbk_untranslated": self.legacy_gbk_untranslated,
            "side_table_texts": self.side_table_texts,
            "overlap_kinds": dict(sorted(self.overlap_kinds.items())),
            "overlap_flagged": self.overlap_flagged,
            "duplicate_matching": self.duplicate_matching,
            "overflow_reasons": dict(sorted(self.overflow_reasons.items(), key=lambda kv: -kv[1])),
            "existing_translation": self.existing_translation,
            "examples": self.examples,
        }


# ── 读图 ─────────────────────────────────────────────────────────────────────

_Transform = tuple[float, float, float, float, float, float]
_IDENTITY: _Transform = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_MAX_BLOCK_DEPTH = 32
_MAX_SEGMENTS = 200_000


def _section_entities(records: list[Any], section: str) -> Iterable[tuple[str, list[Any]]]:
    """指定段（如 ENTITIES、BLOCKS）里的每个实体（类型, 记录切片）。"""
    target = section.upper()
    in_section = False
    starts: list[int] = []
    for index, record in enumerate(records):
        value = str(record.value).strip().upper()
        if record.code == 0 and value == "SECTION":
            in_section = False
        if (
            record.code == 2
            and value == target
            and index > 0
            and records[index - 1].code == 0
            and str(records[index - 1].value).strip().upper() == "SECTION"
        ):
            in_section = True
            continue
        if in_section and record.code == 0:
            starts.append(index)
            if value == "ENDSEC":
                break
    for start, end in itertools.pairwise(starts):
        yield str(records[start].value).strip().upper(), records[start:end]


def _entities(records: list[Any]) -> Iterable[tuple[str, list[Any]]]:
    """ENTITIES 段里的每个实体（类型, 记录切片）。"""
    return _section_entities(records, "ENTITIES")


def _field(chunk: list[Any], code: int, default: str = "") -> str:
    return next((str(r.value).strip() for r in chunk if r.code == code), default)


def _floats(chunk: list[Any], code: int) -> list[float]:
    out = []
    for record in chunk:
        if record.code == code:
            try:
                out.append(float(record.value))
            except ValueError:
                continue
    return out


def _float_field(chunk: list[Any], code: int, default: float = 0.0) -> float:
    for value in _floats(chunk, code):
        if math.isfinite(value):
            return value
    return default


def _int_field(chunk: list[Any], code: int, default: int = 0) -> int:
    raw = _field(chunk, code)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _blocks(records: list[Any]) -> dict[str, tuple[tuple[float, float], list[tuple[str, list[Any]]]]]:
    """BLOCKS 段里每个图块定义：块名（大写）→ ``((base_x, base_y), [(etype, chunk), ...])``。"""
    blocks: dict[str, tuple[tuple[float, float], list[tuple[str, list[Any]]]]] = {}
    current_name = ""
    current_base = (0.0, 0.0)
    current_entities: list[tuple[str, list[Any]]] = []
    for etype, chunk in _section_entities(records, "BLOCKS"):
        if etype == "BLOCK":
            if current_name:
                blocks[current_name] = (current_base, current_entities)
            current_name = _field(chunk, 2).upper()
            current_base = (_float_field(chunk, 10, 0.0), _float_field(chunk, 20, 0.0))
            current_entities = []
        elif etype == "ENDBLK":
            if current_name:
                blocks[current_name] = (current_base, current_entities)
            current_name = ""
            current_base = (0.0, 0.0)
            current_entities = []
        elif current_name:
            current_entities.append((etype, chunk))
    if current_name:
        blocks[current_name] = (current_base, current_entities)
    return blocks


def _insert_transform(chunk: list[Any], base: tuple[float, float]) -> _Transform:
    """INSERT（含块基点、插入点、比例、旋转）对应的二维仿射变换 ``(a, b, c, d, tx, ty)``。"""
    ix = _float_field(chunk, 10, 0.0)
    iy = _float_field(chunk, 20, 0.0)
    sx = _float_field(chunk, 41, 1.0) or 1.0
    sy = _float_field(chunk, 42, 1.0) or 1.0
    angle = math.radians(_float_field(chunk, 50, 0.0))
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    a = sx * cos_a
    b = -sy * sin_a
    c = sx * sin_a
    d = sy * cos_a
    base_x, base_y = base
    tx = ix - (a * base_x + b * base_y)
    ty = iy - (c * base_x + d * base_y)
    return (a, b, c, d, tx, ty)


def _compose(outer: _Transform, inner: _Transform) -> _Transform:
    a1, b1, c1, d1, tx1, ty1 = outer
    a2, b2, c2, d2, tx2, ty2 = inner
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        a1 * tx2 + b1 * ty2 + tx1,
        c1 * tx2 + d1 * ty2 + ty1,
    )


def _apply_point(transform: _Transform, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, tx, ty = transform
    return (a * x + b * y + tx, c * x + d * y + ty)


def _transform_text_box(geometry: Any, transform: _Transform) -> tuple[tuple[float, float, float, float], float]:
    """把文字 OBB 与字高按仿射变换转到图纸坐标，返回 ``((left, bottom, right, top), height)``。"""
    if transform == _IDENTITY:
        left, bottom, right, top = geometry.obb.aabb()
        return (left, bottom, right, top), geometry.height or (top - bottom)
    corners = [_apply_point(transform, x, y) for x, y in geometry.obb.corners()]
    xs = [pt[0] for pt in corners]
    ys = [pt[1] for pt in corners]
    left, bottom, right, top = min(xs), min(ys), max(xs), max(ys)
    _, (vx, vy) = geometry.obb.axes()
    a, b, c, d, _tx, _ty = transform
    height_scale = math.hypot(a * vx + b * vy, c * vx + d * vy)
    height = (geometry.height * height_scale) if geometry.height else (top - bottom)
    return (left, bottom, right, top), height or (top - bottom)


def load_drawing(path: Path) -> Drawing:
    records = _read_dxf_records(path, _detect_dxf_encoding(path), read_only=True)
    fonts = _style_fonts(records)
    blocks = _blocks(records)
    texts: list[TextItem] = []
    horizontals: list[tuple[float, float, float]] = []
    verticals: list[tuple[float, float, float]] = []

    def add_segment(x0: float, y0: float, x1: float, y1: float) -> None:
        if len(horizontals) + len(verticals) >= _MAX_SEGMENTS:
            return
        if abs(y0 - y1) <= 1e-6 * max(1.0, abs(x1 - x0)) and abs(x1 - x0) > 0:
            horizontals.append(((y0 + y1) / 2, min(x0, x1), max(x0, x1)))
        elif abs(x0 - x1) <= 1e-6 * max(1.0, abs(y1 - y0)) and abs(y1 - y0) > 0:
            verticals.append(((x0 + x1) / 2, min(y0, y1), max(y0, y1)))

    def collect(
        entities: Iterable[tuple[str, list[Any]]],
        transform: _Transform,
        prefix: str,
        stack: frozenset[str],
    ) -> None:
        insert_seq = 0
        text_seq = 0
        for etype, chunk in entities:
            if etype in TEXT_TYPES:
                try:
                    geometry = resolve_dxf_text_geometry(chunk, style_fonts=fonts)
                except Exception as exc:  # noqa: BLE001 体检脚本：坏实体跳过，不影响别的
                    print(f"跳过一个读不出外框的文字（{_field(chunk, 5)}）：{exc}", file=sys.stderr)
                    continue
                clean = " ".join(geometry.clean_text.split())
                if not clean:
                    continue
                box, height = _transform_text_box(geometry, transform)
                raw_handle = _field(chunk, 5)
                if prefix:
                    if raw_handle:
                        handle = f"{prefix}/{raw_handle}"
                    else:
                        handle = f"{prefix}/t{text_seq}"
                        text_seq += 1
                else:
                    handle = raw_handle
                texts.append(TextItem(
                    handle=handle, etype=etype, layer=geometry.layer, text=clean,
                    height=height, line_count=geometry.line_count, box=box,
                ))
            elif etype in {"INSERT", "MINSERT"}:
                name = _field(chunk, 2).upper()
                ins_id = _field(chunk, 5) or f"ins{insert_seq}"
                insert_seq += 1
                if not name or name in stack or len(stack) >= _MAX_BLOCK_DEPTH:
                    continue
                block = blocks.get(name)
                if block is None:
                    continue
                base, block_entities = block
                child_transform = _compose(transform, _insert_transform(chunk, base))
                child_prefix = f"{prefix}/{ins_id}" if prefix else ins_id
                collect(block_entities, child_transform, child_prefix, stack | {name})
            elif etype == "LINE":
                xs, ys, xe, ye = _floats(chunk, 10), _floats(chunk, 20), _floats(chunk, 11), _floats(chunk, 21)
                if xs and ys and xe and ye:
                    x0, y0 = _apply_point(transform, xs[0], ys[0])
                    x1, y1 = _apply_point(transform, xe[0], ye[0])
                    add_segment(x0, y0, x1, y1)
            elif etype == "LWPOLYLINE":
                xs, ys = _floats(chunk, 10), _floats(chunk, 20)
                points = [_apply_point(transform, x, y) for x, y in zip(xs, ys, strict=False)]
                closed = (_int_field(chunk, 70, 0) & 1) == 1
                pairs = list(itertools.pairwise(points)) + ([(points[-1], points[0])] if closed and len(points) > 2 else [])
                for (x0, y0), (x1, y1) in pairs:
                    add_segment(x0, y0, x1, y1)

    collect(_entities(records), _IDENTITY, "", frozenset())
    return Drawing(texts=texts, horizontals=horizontals, verticals=verticals)


# ── 几何 ─────────────────────────────────────────────────────────────────────


def _overlap_area(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0.0


def _area(box: tuple[float, float, float, float]) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _gap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = max(0.0, max(a[0], b[0]) - min(a[2], b[2]))
    dy = max(0.0, max(a[1], b[1]) - min(a[3], b[3]))
    return (dx * dx + dy * dy) ** 0.5


def _union(boxes: Iterable[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    boxes = list(boxes)
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def container(drawing: Drawing, item: TextItem) -> tuple[float, float, float, float] | None:
    """原文所在的封闭小格或房间：上下左右最近的、跨过原文中心的四条线围成的框。"""
    cx, cy = item.center
    h = max(item.height, 1e-6)
    above = [y for y, x0, x1 in drawing.horizontals if x0 <= cx <= x1 and y >= cy]
    below = [y for y, x0, x1 in drawing.horizontals if x0 <= cx <= x1 and y <= cy]
    left = [x for x, y0, y1 in drawing.verticals if y0 <= cy <= y1 and x <= cx]
    right = [x for x, y0, y1 in drawing.verticals if y0 <= cy <= y1 and x >= cx]
    if not (above and below and left and right):
        return None
    box = (max(left), max(below), min(right), min(above))
    if box[2] - box[0] > 60 * h or box[3] - box[1] > 20 * h:
        return None
    # 原文本身要在框里（文字压在线上的不算格里的字）。
    tol = 0.1 * h
    if item.box[0] < box[0] - tol or item.box[2] > box[2] + tol or item.box[1] < box[1] - tol or item.box[3] > box[3] + tol:
        return None
    return box


def _vertical_line_between(drawing: Drawing, a: TextItem, b: TextItem) -> bool:
    lo, hi = sorted((a.box[2], b.box[0])) if a.box[0] <= b.box[0] else sorted((b.box[2], a.box[0]))
    y = (a.center[1] + b.center[1]) / 2
    return any(lo <= x <= hi and y0 <= y <= y1 for x, y0, y1 in drawing.verticals)


def _wordy(text: str, lang: str) -> bool:
    """像一句话的文字（两个以上的词或两个以上汉字），面积、编号这类不算「已有译文」。"""
    if lang.startswith(("zh", "ja", "ko")):
        return len(_CJK.findall(text)) >= 2
    if _CJK.search(text):
        return False
    # 至少一个带小写字母的词：MF/ABC4、SG24A65 这类型号不算。
    words = re.findall(r"[^\W\d_]{2,}", text)
    return any(w != w.upper() and len(w) >= 3 for w in words) and (len(words) >= 2 or any(len(w) >= 5 for w in words))


def legacy_gbk(text: str) -> str | None:
    """GBK 字节被当成西文（cp1252）读出来的串，还原成中文；不是就返回 None。"""
    high = sum(1 for ch in text if 0x80 <= ord(ch) <= 0xFF)
    letters = sum(1 for ch in text if ch.isalpha())
    # 法文这类带重音的正常西文，高位字符只占一小部分；GBK 乱码里每个汉字两个高位字节。
    if high < 2 or high < 0.6 * letters or any(ord(ch) > 0xFF and ch not in "€‚ƒ„…†‡ˆ‰Š‹ŒŽ‘’“”•–—˜™š›œžŸ" for ch in text):
        return None
    try:
        restored = text.encode("cp1252").decode("gbk")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return None
    return restored if _CJK.search(restored) else None


_LIGATURES = str.maketrans({"œ": "oe", "Œ": "OE", "æ": "ae", "Æ": "AE"})


def _drop_clause_number(source: str, text: str) -> str:
    """原文以条款编号开头（「3. 防火门…」）时，译文开头、句尾的同一个编号去掉。"""
    match = re.match(r"^\s*[(（]?(\d{1,2})[)）.、]", source)
    if not match:
        return text
    n = match.group(1)
    text = re.sub(rf"^\s*[(（]?{n}[)）.、]\s*", "", text)
    return re.sub(rf"\s+{n}\s*[.、]?\s*$", "", text)


def _norm(text: str) -> str:
    # 兼容字体写回时 œ 会换成 oe，配对时两边都按拆开算。
    return re.sub(r"\s+", "", text.translate(_LIGATURES))


# ── 量指标 ───────────────────────────────────────────────────────────────────


def measure(
    name: str,
    source: Drawing,
    output: Drawing,
    *,
    source_lang: str,
    target_lang: str,
    translations: Mapping[str, str] | None = None,
    flagged: Iterable[str] = (),
    existing: Iterable[str] = (),
    truth: Mapping[str, str] | None = None,
) -> Metrics:
    """``translations`` 是送去翻译的原文 → 译文（假模型跑时有）；没有时按语言和就近配对（真图）。

    ``flagged`` 是报告里列进「请复核」（layout_overflow）的那些译文，用来分开压字里哪些已经报了。
    ``existing`` 是报告里认作「旁边已有译文、没再翻译」的原文，老编码漏译不算它们。
    ``truth`` 是样图自带的标准答案（``*.pairs.json``，原文 → 原图里它的译文）：给了时「重复翻译」只算真有
    译文的那些，旁边碰巧有段不相干的外文（「详图 1」下面的「Voir note 3」）照样翻不算重复。
    """
    metrics = Metrics(name=name, source_lang=source_lang, target_lang=target_lang)
    flagged_norm = [n for n in (_norm(t) for t in flagged) if n]
    source_text_of = {t.handle: t.text for t in source.texts}
    # 新加的文字，和原位改写过的文字（「原文 / 译文」同行写法沿用原句柄）。
    new_texts = [t for t in output.texts if source_text_of.get(t.handle) != t.text]
    # 说明条款的编号程序会挪回译文开头（假模型把编号写在句尾）：配对时去掉开头、句尾的条款编号再比。
    norm_values = {_norm(_drop_clause_number(k, v)): k for k, v in (translations or {}).items() if _norm(v)}

    def _skey(item: TextItem) -> str:
        # 老编码中文按还原出来的中文送翻（CAD 排版第 2 步），送翻的键是还原后的中文。
        return _norm(legacy_gbk(item.text) or item.text)

    def is_translation(item: TextItem) -> list[str]:
        """这段新文字里含哪些译文（返回原文键）；真图模式按语言判断。"""
        if translations is None:
            return ["?"] if classify_text_language(item.text, target_lang) == TARGET else []
        text = _norm(item.text)
        # 长的译文先认、占住位置；短译文（如表头一个词）只在没被长译文盖住的地方出现才算——假模型的词会重复。
        keys: list[str] = []
        covered: list[tuple[int, int]] = []
        for value, key in sorted(norm_values.items(), key=lambda kv: -len(kv[0])):
            if not value:
                continue
            start = text.find(value)
            while start >= 0:
                end = start + len(value)
                if not any(a <= start and end <= b for a, b in covered):
                    keys.append(key)
                    covered.append((start, end))
                    break
                start = text.find(value, start + 1)
        if not keys and len(text) >= 3:
            # 一句译文被拆成上下几个实体（格内两行写法）：这段是某句译文的一截。
            partial = [key for value, key in norm_values.items() if text in value]
            keys = partial if len(partial) == 1 else []
        return keys

    def sources_for(item: TextItem, keys: list[str]) -> list[TextItem]:
        if translations is None:
            candidates = [s for s in source.texts if classify_text_language(s.text, target_lang) != TARGET]
            return [min(candidates, key=lambda s: _gap(s.box, item.box))] if candidates else []
        found: list[TextItem] = []
        for key in keys:
            nk = _norm(key)
            exact = [s for s in source.texts if _skey(s) == nk]
            # 合并送翻（几段原文一句译文）或一段多行文字拆段送翻（一段原文几句译文）都要认。
            pool = exact or [s for s in source.texts if _skey(s) and (_skey(s) in nk or nk in _skey(s))]
            if not pool:
                continue
            if exact:
                found.append(min(exact, key=lambda s: _gap(s.box, item.box)))
            else:
                near = min(pool, key=lambda s: _gap(s.box, item.box))
                found.extend(s for s in pool if _gap(s.box, near.box) <= 3 * max(near.height, 1e-6))
        return found

    placed_keys: set[str] = set()
    for item in new_texts:
        keys = is_translation(item)
        if not keys:
            continue
        placed_keys.update(keys)
        sources = sources_for(item, keys)
        if not sources:
            continue
        metrics.translation_entities += 1
        src_box = _union(s.box for s in sources)
        h = min(s.height for s in sources) or 1.0
        # 压字：和图上任何别的文字（含别的译文、留着的原文）重叠。
        source_handles = {s.handle for s in sources}
        for other in output.texts:
            if other.handle == item.handle:
                continue
            overlap = _overlap_area(item.box, other.box)
            if overlap > 0.05 * max(1e-9, min(_area(item.box), _area(other.box))):
                metrics.overlap += 1
                if source_text_of.get(other.handle) != other.text:
                    kind = "translation"
                elif other.handle in source_handles:
                    kind = "own_source"
                elif _wordy(other.text, target_lang) and classify_text_language(other.text, target_lang) == TARGET:
                    kind = "existing_target"
                else:
                    kind = "other_source"
                metrics.overlap_kinds[kind] = metrics.overlap_kinds.get(kind, 0) + 1
                own = _norm(item.text)
                if any(value in own for value in flagged_norm):
                    metrics.overlap_flagged += 1
                metrics.example("overlap", f"{item.text} × {other.text}")
                metrics.example(f"overlap_{kind}", f"({item.box[0]:.0f},{item.box[1]:.0f}) h={item.height:g} "
                                f"{item.text} × ({other.box[0]:.0f},{other.box[1]:.0f}) {other.text}", limit=12)
                break
        # 并排译文表：译文在新画的格里（原图这个位置没有格）。
        side_cell = container(output, item) if container(source, item) is None else None
        if side_cell is not None and any(container(source, s) is not None for s in sources):
            metrics.side_table_texts += 1
            metrics.in_container += 1
            if item.height > 0:
                metrics.height_ratios.append(item.height / h)
            continue
        # 出格：原文在小格/房间里，译文出了格。
        cells = [c for c in (container(source, s) for s in sources) if c is not None]
        if cells:
            metrics.in_container += 1
            cell = cells[0]
            tol = 0.1 * h
            if (item.box[0] < cell[0] - tol or item.box[2] > cell[2] + tol
                    or item.box[1] < cell[1] - tol or item.box[3] > cell[3] + tol):
                metrics.out_of_container += 1
                metrics.example("out_of_container", item.text)
        src_width = src_box[2] - src_box[0]
        if item.line_count <= 1 and len(keys) == 1:
            metrics.single_line += 1
            if src_width > 0 and item.width > 1.5 * src_width:
                metrics.wide_15 += 1
            if src_width > 0 and item.width > 2.0 * src_width:
                metrics.wide_20 += 1
                metrics.example("wide_single_line", item.text)
        metrics.gaps_h.append(_gap(item.box, src_box) / h)
        if item.height > 0:
            metrics.height_ratios.append(item.height / h)
        if len(keys) >= 2 and item.line_count <= 1:
            metrics.joined_single_line += 1
            metrics.example("joined_single_line", item.text)

    # 原文侧：翻了哪些、重复翻译、拆片、老编码漏译。
    def got_translation(item: TextItem) -> bool:
        if translations is None:
            return any(sources_for(t, ["?"]) == [item] for t in new_texts if is_translation(t))
        nk = _skey(item)
        return any(nk == _norm(k) or (nk and (nk in _norm(k) or _norm(k) in nk)) for k in placed_keys)

    translated = [s for s in source.texts if got_translation(s)]
    metrics.translated_sources = len(translated)
    if translations is not None:
        metrics.unplaced = sum(1 for k in translations if k not in placed_keys and translations[k] != k)
    targets = [t for t in source.texts if _wordy(t.text, target_lang) and not legacy_gbk(t.text)]
    truth_keys = {_norm(k) for k in truth} if truth is not None else None
    for item in translated:
        h = max(item.height, 1e-6)
        if truth_keys is not None and _skey(item) not in truth_keys:
            continue
        for other in targets:
            if other.handle == item.handle:
                continue
            overlap_x = min(item.box[2], other.box[2]) - max(item.box[0], other.box[0])
            overlap_y = min(item.box[3], other.box[3]) - max(item.box[1], other.box[1])
            dx = max(0.0, max(item.box[0], other.box[0]) - min(item.box[2], other.box[2]))
            dy = max(0.0, max(item.box[1], other.box[1]) - min(item.box[3], other.box[3]))
            # 上下紧挨（标签、表头），或左右并排的说明块（BAT 6 那种中文一列、法文一列）。
            stacked = overlap_x > 0 and dy <= 2.5 * h
            side_by_side = overlap_y > 0 and dx <= 6.0 * h and max(item.line_count, other.line_count) >= 2
            if stacked or side_by_side:
                metrics.duplicate_existing += 1
                metrics.example("duplicate_existing", f"{item.text} ← 已有 {other.text}")
                if _content_matches(legacy_gbk(item.text) or item.text, other.text, source_lang, target_lang):
                    metrics.duplicate_matching += 1
                    how = "上下" if stacked else "左右"
                    metrics.example("duplicate_matching", f"{how} gap={max(dx, dy) / h:.1f}h "
                                    f"h比={other.height / h:.2f} ({item.box[0]:.0f},{item.box[1]:.0f}) "
                                    f"{item.text} ← {other.text}", limit=12)
                break
    key_of: dict[str, str] = {}
    if translations is not None:
        for s in translated:
            # 合成一句翻的几段（「染整车间」「(130人)」→「染整车间(130人)」）共用整句那条译文，不算拆片。
            nk = _skey(s)
            exact = next((k for k in placed_keys if _norm(k) == nk), None)
            whole = max((k for k in placed_keys if nk and nk in _norm(k)), key=len, default=None)
            key_of[s.handle] = exact or whole or s.text
    groups: list[set[str]] = []
    by_handle = {s.handle: s for s in translated}
    for a, b in itertools.combinations(translated, 2):
        if translations is not None and key_of.get(a.handle) == key_of.get(b.handle):
            continue
        ha, hb = a.height, b.height
        if not ha or not hb or abs(ha - hb) > 0.2 * max(ha, hb):
            continue
        if abs(a.box[1] - b.box[1]) > 0.3 * ha:
            continue
        gap = max(a.box[0], b.box[0]) - min(a.box[2], b.box[2])
        if gap > 1.0 * ha or gap < -0.5 * ha:
            continue
        if _vertical_line_between(source, a, b) or container(source, a) != container(source, b):
            continue
        hit = [g for g in groups if a.handle in g or b.handle in g]
        merged = {a.handle, b.handle}.union(*hit) if hit else {a.handle, b.handle}
        groups = [g for g in groups if g not in hit] + [merged]
    metrics.fragment_groups = len(groups)
    metrics.fragment_texts = sum(len(g) for g in groups)
    for group in groups[:12]:
        first = min((by_handle[h] for h in group), key=lambda t: t.box[0])
        metrics.example("fragments", f"({first.box[0]:.0f},{first.box[1]:.0f}) " + " | ".join(
            by_handle[h].text for h in sorted(group, key=lambda h: by_handle[h].box[0])), limit=12)
    translated_handles = {s.handle for s in translated}
    existing_norm = {_norm(t) for t in existing if t}
    for item in source.texts:
        restored = legacy_gbk(item.text)
        if restored and _norm(restored) in existing_norm:
            continue
        if restored and item.handle not in translated_handles:
            metrics.legacy_gbk_untranslated += 1
            metrics.example("legacy_gbk", legacy_gbk(item.text) or "")
    return metrics


# ── 假模型 ───────────────────────────────────────────────────────────────────

_FR_WORDS = ["poutre", "poteau", "dalle", "mur", "fondation", "béton", "acier", "armature", "escalier", "toiture", "local", "bureau", "atelier", "salle", "vestiaire", "réserve", "stockage", "niveau", "plan", "coupe", "détail", "nœud", "section", "élément", "garde-corps", "hauteur", "selon", "exécution", "conforme", "réseau", "eau", "tuyau", "gaine", "traversée", "protection", "incendie", "extincteur", "chariot", "poudre", "portatif", "robinet", "enrouleur", "éclairage", "secours", "batterie", "nombre", "ensemble", "personnes", "équipe"]
_ZH_CHARS = "本工程钢结构设计规范采用材料焊条构件安装基础标高复核依据施工要求按照现行执行检查验收"


def fake_translation(text: str, target_lang: str, used: set[str]) -> str:
    """按长度造一条假译文：中→法约每个汉字 3.2 个字母，法→中约每 2.2 个字母一个汉字；保证互不相同。"""
    is_zh = target_lang.startswith("zh")
    base_count = 0
    if is_zh:
        stripped = strip_cad_controls(text)
        letters = sum(1 for ch in stripped if ch.isalpha())
        if letters == 0 and not _CJK.search(stripped):
            return text  # 纯数字、符号、CAD 控制码：真模型也原样返回
        base_count = max(2, round(letters / 2.2))
    elif not _CJK.search(text):
        return text  # 型号、规格这类：真模型也原样返回
    digest = int(hashlib.sha256(text.encode("utf-8")).hexdigest(), 16)
    for attempt in itertools.count():
        seed = digest + attempt * 7919
        if is_zh:
            count = base_count + attempt // 20
            state = seed & 0xFFFFFFFFFFFFFFFF
            chars: list[str] = []
            for _ in range(count):
                state = (state * 6364136223846793005 + 1442695040888963407) & 0xFFFFFFFFFFFFFFFF
                chars.append(_ZH_CHARS[(state >> 32) % len(_ZH_CHARS)])
            value = "".join(chars)
        else:
            cjk = len(_CJK.findall(text))
            target = max(4, round(cjk * 3.2 + (len(text) - cjk)))
            words: list[str] = []
            i = 0
            while sum(len(w) + 1 for w in words) < target:
                words.append(_FR_WORDS[(seed // (i + 3)) % len(_FR_WORDS)])
                i += 1
            value = " ".join(words).capitalize()
        # 数字和代号原样保留，像真模型一样。
        codes = re.findall(r"[A-Za-z]*\d[A-Za-z0-9./×Φ-]*", text) if not is_zh else []
        if codes:
            value = f"{value} {' '.join(codes)}"
        if value not in used:
            used.add(value)
            return value
    raise AssertionError("unreachable")


class FakePairJudge:
    """假的「统一与复核」模型核对已有译文：真走 :func:`core.cad_pair_check.check_pairs` 的批量、提示词和解析，
    只是回答由这里给。样图旁边有 ``*.pairs.json``（原图里的真译文）就按它答，旁边那段里有这条的译文算「是」；
    没有的样图按规则那层原来的判断答（拿不准跳过的答「是」、紧贴但对不上的答「不是」），排版指标不变。
    报告里的 ``existing_translation_model_check`` 记问了几对、几次请求、发了多少字，估费用用。"""

    def __init__(self, truth: Mapping[str, str] | None = None) -> None:
        self.truth = dict(truth or {})

    def judge_translation_pairs(self, checks: Any, *, source_lang: str, target_lang: str,
                                should_stop: Any = None) -> Any:
        from core.cad_pair_check import check_pairs

        kinds = {(c.source.strip(), c.candidate.strip()[:200]): c.kind for c in checks}

        def answer(source: str, candidate: str) -> bool:
            if self.truth:
                expected = self.truth.get(source)
                return bool(expected) and _norm(expected) in _norm(candidate)
            return kinds.get((source, candidate.strip()[:200])) == "review"

        def send(_system: str, user: str) -> str:
            head, items = user.split("\nItems:\n", 1)
            candidates = {}
            for line in head.splitlines()[1:]:
                if line.strip():
                    key, value = line.split(": ", 1)
                    candidates[key] = json.loads(value)
            answers = {}
            for line in items.splitlines():
                number, rest = line.split(". A: ", 1)
                source_json, key = rest.rsplit(" -> ", 1)
                answers[number] = "yes" if answer(json.loads(source_json), candidates[key]) else "no"
            return json.dumps(answers)

        result = check_pairs(checks, send, source_lang=source_lang, target_lang=target_lang, should_stop=should_stop)
        result.answered_by = "bench"
        return result

    # 流水线的其他质量工序：体检不做（和不传 quality_steps 时一样）。
    def repair_residuals(self, _pairs: Any, **_kwargs: Any) -> Any:
        from core.aligned_quality_steps import ResidualRepairResult

        return ResidualRepairResult()

    def store_sentences(self, _pairs: Any, **_kwargs: Any) -> int:
        return 0


def translate_with_fake_model(
    source: Path, output: Path, *, source_lang: str, target_lang: str, display_mode: str = "source_first",
    options_hook: Callable[[CadPipelineOptions], CadPipelineOptions] | None = None,
    converter: Any = None, judge: FakePairJudge | None = None,
) -> dict[str, str]:
    mapping: dict[str, str] = {}
    used: set[str] = set()

    def translator(texts: list[str], _glossary: Mapping[str, str], **_kwargs: Any) -> dict[str, str]:
        for text in texts:
            if text not in mapping:
                mapping[text] = fake_translation(text, target_lang, used)
        return {text: mapping[text] for text in texts}

    pipeline = CadTranslationPipeline(converter=converter, translator=translator, progress=lambda _p: None,
                                      trust_translations=True, quality_steps=judge)
    options = CadPipelineOptions(
        source_lang=source_lang, target_lang=target_lang, display_mode=display_mode,
        notes_layout_mode="auto", bilingual_v3=True, translation_font="compatible", keep_work_dxf=False,
    )
    if options_hook is not None:
        options = options_hook(options)
    pipeline.translate_file(source, output, options=options)
    return mapping


def run_samples(
    out_dir: Path, samples: Iterable[tuple[str, str, str]] = DEFAULT_SAMPLES, *, display_mode: str = "source_first",
    options_hook: Callable[[CadPipelineOptions], CadPipelineOptions] | None = None,
    converter: Any = None,
) -> list[dict[str, Any]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for rel, source_lang, target_lang in samples:
        src = ROOT / rel
        if src.suffix.lower() == ".dwg":
            # DWG 先用转换工具转成 DXF，量的时候两边都读 DXF。
            if converter is None:
                raise SystemExit(f"{src.name} 是 DWG，要用 --converter 指定 ODA File Converter")
            dxf = out_dir / f"{src.stem}_source.dxf"
            converter.dwg_to_dxf(src, dxf)
            src = dxf
        out = out_dir / f"{src.stem}_{display_mode}.dxf"
        for stale in out_dir.glob(f"{out.name}*"):
            stale.unlink()
        truth_path = (ROOT / rel).with_suffix(".pairs.json")
        truth = (
            {str(item["source"]): str(item["translation"]) for item in json.loads(truth_path.read_text(encoding="utf-8"))}
            if truth_path.is_file() else None
        )
        judge = FakePairJudge(truth)
        mapping = translate_with_fake_model(src, out, source_lang=source_lang, target_lang=target_lang,
                                            display_mode=display_mode, options_hook=options_hook,
                                            converter=converter, judge=judge)
        report = _read_report(out)
        overflow = list(report.get("layout_overflow") or [])
        metrics = measure(src.stem, load_drawing(src), load_drawing(out), source_lang=source_lang,
                          target_lang=target_lang, translations=mapping,
                          flagged=[str(entry.get("translation") or "") for entry in overflow],
                          existing=[str(entry.get("source") or "") for entry in report.get("existing_translation_review") or []]
                          + [str(text) for text in report.get("existing_translation_skipped") or []],
                          truth=truth)
        for entry in overflow:
            reason = str(entry.get("reason") or "?")
            metrics.overflow_reasons[reason] = metrics.overflow_reasons.get(reason, 0) + 1
        metrics.existing_translation = int((report.get("stats") or {}).get("existing_translation") or 0)
        summary = metrics.summary()
        check = report.get("existing_translation_model_check") or {}
        summary["pair_check_pairs"] = int(check.get("asked") or 0)
        summary["pair_check_requests"] = int(check.get("requests") or 0)
        summary["pair_check_chars"] = int(check.get("sent_chars") or 0)
        results.append(summary)
    (out_dir / "metrics.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "metrics.md").write_text(render_markdown(results), encoding="utf-8")
    (out_dir / "diagnose.md").write_text(render_diagnosis(results), encoding="utf-8")
    return results


def _read_report(output: Path) -> dict[str, Any]:
    """译图旁边的 *.report.json（流水线写的，含 layout_overflow 和统计）；没有就空。"""
    path = output.with_suffix(output.suffix + ".report.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


_COLUMNS = (
    ("name", "样图"), ("translation_entities", "译文条数"), ("overlap_rate", "压字率"),
    ("out_of_container_rate", "出格率"), ("wide_single_line_20", "单行超 2 倍"),
    ("duplicate_existing", "重复翻译"), ("fragment_texts", "拆片条数"), ("gap_mean_h", "平均距离(字高)"),
    ("far_count", "超 3 字高"), ("height_ratio_median", "字高比"), ("height_ratio_max", "最大字高比"),
    ("joined_single_line", "多段并成一行"), ("unplaced", "未落位"),
    ("legacy_gbk_untranslated", "老编码漏译"), ("side_table_texts", "并排表"),
    ("pair_check_pairs", "模型核对对数"), ("pair_check_requests", "核对请求"), ("pair_check_chars", "核对发送字数"),
)


def render_markdown(results: list[dict[str, Any]]) -> str:
    head = "| " + " | ".join(label for _, label in _COLUMNS) + " |"
    rule = "|" + "---|" * len(_COLUMNS)
    rows = []
    for result in results:
        cells = []
        for key, _ in _COLUMNS:
            value = result.get(key, "")
            cells.append(f"{value:.0%}" if key.endswith("rate") or key.startswith("wide") else str(value))
        rows.append("| " + " | ".join(cells) + " |")
    return "\n".join([head, rule, *rows]) + "\n"


_KIND_LABELS = {
    "own_source": "压自己的原文", "other_source": "压别的原文", "existing_target": "压原图已有的目标语言字",
    "translation": "压别的新译文",
}


def render_diagnosis(results: list[dict[str, Any]]) -> str:
    """查原因用：压字压到什么、报了几条、重复翻译里内容对得上的、请复核按原因、例子带坐标。"""
    lines: list[str] = ["# 排版体检细分", ""]
    for result in results:
        lines += [f"## {result['name']}（{result.get('languages', '')}）", ""]
        overlap = round(result.get("overlap_rate", 0) * result.get("translation_entities", 0))
        kinds = result.get("overlap_kinds") or {}
        lines.append(f"- 压字 {overlap} 条：" + ("、".join(
            f"{_KIND_LABELS.get(k, k)} {v}" for k, v in kinds.items()) or "无")
            + f"；其中报告已列请复核 {result.get('overlap_flagged', 0)} 条")
        lines.append(f"- 重复翻译 {result.get('duplicate_existing', 0)} 条，其中旁边那段数字和长度也对得上"
                     f" {result.get('duplicate_matching', 0)} 条；报告里认出已有译文跳过"
                     f" {result.get('existing_translation', 0)} 条")
        reasons = result.get("overflow_reasons") or {}
        lines.append("- 请复核（layout_overflow）：" + ("；".join(f"{k} {v}" for k, v in reasons.items()) or "无"))
        lines.append(f"- 拆片 {result.get('fragment_texts', 0)} 条（{result.get('fragment_groups', 0)} 组）")
        lines.append("")
        examples = result.get("examples") or {}
        for kind in ("overlap_own_source", "overlap_other_source", "overlap_existing_target", "overlap_translation",
                     "duplicate_matching", "fragments", "out_of_container", "wide_single_line"):
            if examples.get(kind):
                lines.append(f"### {kind}")
                lines += [f"- {text}" for text in examples[kind]]
                lines.append("")
    return "\n".join(lines) + "\n"


def _parse_drawing(arg: str, source_lang: str, target_lang: str) -> tuple[str, str, str]:
    """``图`` 或 ``图::fr>zh``（这张图单独指定方向）。"""
    path, sep, langs = arg.rpartition("::")
    if sep and ">" in langs:
        src, _, tgt = langs.partition(">")
        if src.strip() and tgt.strip():
            return str(Path(path).expanduser().resolve()), src.strip(), tgt.strip()
    return str(Path(arg).expanduser().resolve()), source_lang, target_lang


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="合成样图 + 测试图，用假模型跑一遍再量")
    run.add_argument("--out", type=Path, default=ROOT / ".runtime" / "self-tests" / "cad-layout-bench")
    run.add_argument("--mode", default="source_first")
    run.add_argument("--drawing", action="append", default=[],
                     help="只跑这几张图（真图，DXF 或 DWG；可写多次），不跑合成样图；"
                          "「图::fr>zh」给这张图单独指定翻译方向")
    run.add_argument("--source-lang", default="zh")
    run.add_argument("--target-lang", default="fr")
    run.add_argument("--converter", type=Path, help="DWG 要用的 ODA File Converter 可执行文件")
    meas = sub.add_parser("measure", help="量一张已经翻好的图")
    meas.add_argument("source", type=Path)
    meas.add_argument("output", type=Path)
    meas.add_argument("--source-lang", default="zh")
    meas.add_argument("--target-lang", default="fr")
    meas.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    if args.command == "run":
        samples = (
            tuple(_parse_drawing(item, args.source_lang, args.target_lang) for item in args.drawing)
            if args.drawing else DEFAULT_SAMPLES
        )
        converter = None
        if args.converter is not None:
            from core.cad_translation import SubprocessCadConverter

            converter = SubprocessCadConverter(args.converter, timeout=600)
        results = run_samples(args.out, samples, display_mode=args.mode, converter=converter)
        print(render_markdown(results))
        print(f"写到 {args.out}")
        return 0
    metrics = measure(args.source.stem, load_drawing(args.source), load_drawing(args.output),
                      source_lang=args.source_lang, target_lang=args.target_lang).summary()
    text = json.dumps(metrics, ensure_ascii=False, indent=2)
    if args.json:
        args.json.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
