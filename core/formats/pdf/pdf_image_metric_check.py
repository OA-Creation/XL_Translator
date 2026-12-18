"""PDF 图像重绘同行指标值核对（默认关，开关 ``pdf_image_metric_line_check``）。

对带比较符/公差符（``≥ ≤ > < ±`` 及全角/ASCII 变体）或明确指标/结果列内的数值按行配对核对，
补抓全页数字去重集合漏检的 2–3 位同页碰撞错数（如某行 ``≥40`` 误印成 ``≥10``，而同页已有 ``40`` 与 ``10``）。
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from core.formats.pdf.pdf_image_number_guard import normalize_for_numbers

if TYPE_CHECKING:
    from core.formats.pdf.pdf_image_ocr_patch import OcrItem

METRIC_VALUE_MISMATCH_KIND = "metric_value_mismatch"

_REQUIREMENT_HEADER_RE = re.compile(
    r"^(?:标准要求|技术要求|标准指标|技术指标|指标要求|规定值|标准值|指\s*标|要\s*求|"
    r"requirements?|spec(?:ification)?s?|standards?|limits?|criteria|criterion|target|"
    r"exigences?|sp[ée]cifications?|crit[èe]res?|normes?|المتطلبات|المواصفات|المعيار)$",
    re.IGNORECASE,
)
_RESULT_HEADER_RE = re.compile(
    r"^(?:检验结果|检测结果|测试结果|试验结果|测定结果|实测结果|实测值|检\s*验\s*结\s*果|结\s*果|"
    r"(?:test|inspection)\s*results?|measured(?:\s*values?)?|actual(?:\s*values?)?|results?|"
    r"r[ée]sultats?|valeur\s*mesur[ée]e|النتائج|نتيجة\s*الاختبار)$",
    re.IGNORECASE,
)
_SERIAL_CELL_RE = re.compile(r"^\s*(\d{1,3})\.?\s*$")
_THOUSANDS_COMMA_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_STANDALONE_SIGN_RE = re.compile(r"^\s*(>=|<=|[≥⩾≧≤⩽≦><±]|\+/-|\+-)\s*$")
_SIGNED_METRIC_RE = re.compile(
    r"(?:(?P<base>-?\d+(?:\.\d+)?)?\s*(?P<pm>±|\+/-|\+-)\s*(?P<tol>\d+(?:\.\d+)?)"
    r"|(?<![-=])(?P<cmp>>=|<=|[≥⩾≧≤⩽≦]|>(?!=)|<(?!-(?!\d))(?!=))\s*(?P<val>-?\d+(?:\.\d+)?))"
)
_COMPACT_COL_NUM_RE = re.compile(
    r"^\s*(?P<val>-?\d+(?:\.\d+)?)\s*"
    r"(?:%|°[CF]|℃|℉|mm|cm|m|km|g|kg|mg|t|N|kN|MPa|kPa|Pa|Hz|kHz|V|mV|A|mA|W|kW|Ω|s|min|h|dB|mol|L|mL|"
    r"N/\d*mm|k?g/m2|m2/(?:卷|roll)|张数|sheets?)?\s*$",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[^\w\u3400-\u9fff\u0600-\u06ff]+")
_PLAIN_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
_SIGN_CANON = {
    ">=": ">=", "≥": ">=", "⩾": ">=", "≧": ">=", "<=": "<=", "≤": "<=", "⩽": "<=", "≦": "<=",
    ">": ">", "<": "<", "±": "+-", "+/-": "+-", "+-": "+-",
}
_SIGN_DISPLAY = {">=": "≥", "<=": "≤", ">": ">", "<": "<", "+-": "±", "": ""}


@dataclass(frozen=True)
class MetricToken:
    sign: str
    value_key: str
    display: str
    column: str = ""


@dataclass(frozen=True)
class _MetricRow:
    box: tuple[float, float, float, float]
    ny: float
    tokens: tuple[MetricToken, ...]
    anchor_items: tuple[Any, ...]
    serial: str
    companion_nums: frozenset[str]


@dataclass(frozen=True)
class _FallbackSpot:
    source_value: str
    printed_value: str
    reason: str
    box_px: tuple[float, float, float, float] | None = None
    kind: str = METRIC_VALUE_MISMATCH_KIND
    index: int = 0
    severity: str = "error"
    src_box_px: tuple[float, float, float, float] | None = None
    src_uncertain: bool = False


def _canon_num(raw: str) -> str:
    try:
        dec = Decimal(raw).normalize()
    except InvalidOperation:
        return raw.strip()
    if dec == 0:
        return "0"
    s = format(dec, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def _norm_label(text: str) -> str:
    return _NON_ALNUM_RE.sub("", _PLAIN_NUM_RE.sub(" ", unicodedata.normalize("NFKC", str(text or "")).casefold())).strip()


def _fallback_group_rows(items: Sequence[Any], img_h: int) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for it in sorted(items, key=lambda x: ((x.box[1] + x.box[3]) * 0.5, x.box[0])):
        h, yc = max(4.0, float(it.box[3]) - float(it.box[1])), (float(it.box[1]) + float(it.box[3])) * 0.5
        if h > img_h * 0.08:
            continue
        hit = next((r for r in reversed(rows[-6:]) if abs(yc - (min(x.box[1] for x in r) + max(x.box[3] for x in r)) * 0.5) <= 0.75 * max(h, max(x.box[3] for x in r) - min(x.box[1] for x in r))), None)
        rows.append([it]) if hit is None else hit.append(it)
    return [sorted(r, key=lambda x: float(x.box[0])) for r in rows]


def _fallback_labels_match(src_item: Any, red_item: Any, translation_pairs: Sequence[tuple[str, str]]) -> bool:
    if src_item.label_key and red_item.label_key:
        return bool(src_item.label_key == red_item.label_key)
    sl, rl = _norm_label(src_item.label_text or src_item.text), _norm_label(red_item.label_text or red_item.text)
    if len(sl) < 2 or len(rl) < 2:
        return False
    return sl == rl or any((ps := _norm_label(a)) and (pd := _norm_label(b)) and (sl in ps or ps in sl) and (rl in pd or pd in rl) for a, b in translation_pairs)


def _detect_metric_tables(rows: Sequence[Sequence[Any]], img_w: int) -> list[tuple[float, list[tuple[str, float, float]]]]:
    tables: list[tuple[float, list[tuple[str, float, float]]]] = []
    for row in rows:
        hdr = [it for it in row if (t := unicodedata.normalize("NFKC", str(it.text or "")).strip()) and len(t) <= 28 and not _PLAIN_NUM_RE.search(t)]
        if len(hdr) < 2:
            continue
        kinds = [(i, "requirement" if _REQUIREMENT_HEADER_RE.match(t) else "result") for i, it in enumerate(hdr) if (t := unicodedata.normalize("NFKC", str(it.text or "")).strip()) and (_REQUIREMENT_HEADER_RE.match(t) or _RESULT_HEADER_RE.match(t))]
        if not kinds:
            continue
        bands = [
            (k, (float(hdr[i - 1].box[2]) + float(hdr[i].box[0])) * 0.5 if i > 0 else max(0.0, float(hdr[i].box[0]) - 0.08 * img_w),
             (float(hdr[i].box[2]) + float(hdr[i + 1].box[0])) * 0.5 if i + 1 < len(hdr) else min(float(img_w), float(hdr[i].box[2]) + 0.08 * img_w))
            for i, k in kinds
        ]
        tables.append((max(float(it.box[3]) for it in hdr), bands))
    return tables


def _column_for_item(item: Any, tables: Sequence[tuple[float, list[tuple[str, float, float]]]]) -> str:
    yc, xc = (float(item.box[1]) + float(item.box[3])) * 0.5, (float(item.box[0]) + float(item.box[2])) * 0.5
    active = next((bands for hdr_y1, bands in reversed(tables) if yc > hdr_y1), ())
    return next((k for k, x_lo, x_hi in active if x_lo <= xc <= x_hi), "")


def _extract_signed_tokens(text: str, column: str = "") -> list[MetricToken]:
    norm = _THOUSANDS_COMMA_RE.sub("", normalize_for_numbers(text))
    tokens: list[MetricToken] = []
    for m in _SIGNED_METRIC_RE.finditer(norm):
        if m.group("pm"):
            base_raw, tol_raw = (m.group("base") or "").strip(), m.group("tol").strip()
            key = f"{_canon_num(base_raw)}+-{_canon_num(tol_raw)}" if base_raw else _canon_num(tol_raw)
            tokens.append(MetricToken("+-", key, f"{base_raw}±{tol_raw}" if base_raw else f"±{tol_raw}", column))
        else:
            sign, val_raw = _SIGN_CANON.get(m.group("cmp"), m.group("cmp")), m.group("val").strip()
            tokens.append(MetricToken(sign, _canon_num(val_raw), f"{_SIGN_DISPLAY[sign]}{val_raw}", column))
    return tokens


def _extract_row_metrics(row: Sequence[Any], img_h: int, tables: Sequence[tuple[float, list[tuple[str, float, float]]]]) -> _MetricRow | None:
    tokens, anchors, companions, serial, i = [], [], set(), "", 0
    while i < len(row):
        it, text = row[i], str(row[i].text or "").strip()
        col = _column_for_item(it, tables)
        if _STANDALONE_SIGN_RE.match(normalize_for_numbers(text)) and i + 1 < len(row):
            nxt = row[i + 1]
            min_h = max(4.0, min(float(it.box[3]) - float(it.box[1]), float(nxt.box[3]) - float(nxt.box[1])))
            if float(nxt.box[0]) - float(it.box[2]) <= 2.0 * min_h and (signed := _extract_signed_tokens(f"{text}{str(nxt.text or '').strip()}", col or _column_for_item(nxt, tables))):
                tokens.extend(signed)
                i += 2
                continue
        if signed := _extract_signed_tokens(text, col):
            tokens.extend(signed)
            if _norm_label(text):
                anchors.append(it)
        elif col and (m_col := _COMPACT_COL_NUM_RE.match(_THOUSANDS_COMMA_RE.sub("", normalize_for_numbers(text)))):
            key = _canon_num(m_col.group("val"))
            tokens.append(MetricToken("", key, m_col.group("val"), col))
            companions.add(key)
        elif i == 0 and not col and (m_ser := _SERIAL_CELL_RE.match(normalize_for_numbers(text))):
            serial = str(int(m_ser.group(1)))
        else:
            if _norm_label(text):
                anchors.append(it)
            companions.update(_canon_num(n) for n in _PLAIN_NUM_RE.findall(_THOUSANDS_COMMA_RE.sub("", normalize_for_numbers(text))))
        i += 1
    if not tokens:
        return None
    box = (min(float(x.box[0]) for x in row), min(float(x.box[1]) for x in row), max(float(x.box[2]) for x in row), max(float(x.box[3]) for x in row))
    return _MetricRow(box, ((box[1] + box[3]) * 0.5) / float(img_h), tuple(tokens), tuple(anchors), serial, frozenset(companions))


def _pair_metric_rows(
    src_rows: Sequence[_MetricRow], dst_rows: Sequence[_MetricRow],
    translation_pairs: Sequence[tuple[str, str]], labels_match: Callable[[Any, Any, Sequence[tuple[str, str]]], bool],
) -> list[tuple[_MetricRow, _MetricRow]]:
    s_lf = Counter(_norm_label(it.text) for r in src_rows for it in r.anchor_items if _norm_label(it.text))
    d_lf = Counter(_norm_label(it.text) for r in dst_rows for it in r.anchor_items if _norm_label(it.text))
    s_sf, d_sf = Counter(r.serial for r in src_rows if r.serial), Counter(r.serial for r in dst_rows if r.serial)
    s_nf, d_nf = Counter(n for r in src_rows for n in r.companion_nums), Counter(n for r in dst_rows for n in r.companion_nums)
    s_ubiq, d_ubiq = (max(3, len(src_rows) // 2) if len(src_rows) >= 4 else 999), (max(3, len(dst_rows) // 2) if len(dst_rows) >= 4 else 999)
    cands: list[tuple[float, int, int]] = []
    for si, sr in enumerate(src_rows):
        s_rank = si / float(max(1, len(src_rows) - 1))
        for di, dr in enumerate(dst_rows):
            d_rank = di / float(max(1, len(dst_rows) - 1))
            best_lbl = max((4.0 / float(max(s_lf[sk], d_lf[dk])) for sit in sr.anchor_items if (sk := _norm_label(sit.text)) and s_lf[sk] < s_ubiq for dit in dr.anchor_items if (dk := _norm_label(dit.text)) and d_lf[dk] < d_ubiq and labels_match(sit, dit, translation_pairs)), default=0.0)
            anchor = best_lbl + (3.0 if sr.serial and sr.serial == dr.serial and s_sf[sr.serial] == 1 and d_sf[dr.serial] == 1 else 0.0)
            anchor += min(3.0, sum(2.5 / float(f) for n in sr.companion_nums & dr.companion_nums if (f := max(s_nf[n], d_nf[n])) <= 2))
            dy = abs(sr.ny - dr.ny)
            if anchor >= 2.0:
                cands.append((anchor + 0.2 * (1.0 - min(1.0, dy)) - 0.1 * abs(s_rank - d_rank), si, di))
            elif dy <= 0.15 and (score := anchor + 1.5 * (1.0 - dy / 0.15) - 0.15 * abs(s_rank - d_rank)) >= 0.45:
                cands.append((score, si, di))
    used_s, used_d, paired = set(), set(), []
    for _, si, di in sorted(cands, key=lambda item: (-item[0], item[1], item[2])):
        if si not in used_s and di not in used_d:
            used_s.add(si)
            used_d.add(di)
            paired.append((src_rows[si], dst_rows[di]))
    return paired


def _unmatched(tokens: Sequence[MetricToken], other: Sequence[MetricToken]) -> list[MetricToken]:
    counts = Counter((t.sign, t.value_key) for t in other)
    out: list[MetricToken] = []
    for tok in tokens:
        key = (tok.sign, tok.value_key)
        if counts[key] > 0:
            counts[key] -= 1
        else:
            out.append(tok)
    return out


def check_metric_lines(
    source_items: Sequence[OcrItem], redrawn_items: Sequence[OcrItem], *,
    source_size: tuple[int, int], redrawn_size: tuple[int, int],
    translation_pairs: Sequence[tuple[str, str]] = (),
    group_rows: Callable[[Sequence[Any], int], list[list[Any]]] | None = None,
    labels_match: Callable[[Any, Any, Sequence[tuple[str, str]]], bool] | None = None,
    spot_factory: Callable[..., Any] | None = None,
) -> list[Any]:
    """按行配对核对带比较符/公差符或指标/结果列内的数值，返回 ReviewSpot 列表。"""
    src_w, src_h, dst_w, dst_h = *source_size, *redrawn_size
    if src_w <= 0 or src_h <= 0 or dst_w <= 0 or dst_h <= 0:
        return []
    src_h_items = [it for it in source_items if not it.is_watermark and it.rotation % 180 == 0 and str(it.text or "").strip()]
    dst_h_items = [it for it in redrawn_items if not it.is_watermark and it.rotation % 180 == 0 and str(it.text or "").strip()]
    if not src_h_items or not dst_h_items:
        return []
    grouper, matcher, make_spot = group_rows or _fallback_group_rows, labels_match or _fallback_labels_match, spot_factory or _FallbackSpot
    src_raw, dst_raw = grouper(src_h_items, src_h), grouper(dst_h_items, dst_h)
    src_tables, dst_tables = _detect_metric_tables(src_raw, src_w), _detect_metric_tables(dst_raw, dst_w)
    shared_cols = {k for _, b in src_tables for k, _, _ in b} & {k for _, b in dst_tables for k, _, _ in b}
    src_rows = [mr for row in src_raw if (mr := _extract_row_metrics(row, src_h, src_tables)) is not None]
    dst_rows = [mr for row in dst_raw if (mr := _extract_row_metrics(row, dst_h, dst_tables)) is not None]
    spots: list[Any] = []
    for sr, dr in _pair_metric_rows(src_rows, dst_rows, translation_pairs, matcher):
        mismatches: list[tuple[MetricToken, MetricToken]] = []
        used_cols: set[str] = set()
        for col in ("requirement", "result"):
            if col in shared_cols:
                sc, dc = [t for t in sr.tokens if t.column == col], [t for t in dr.tokens if t.column == col]
                if sc and dc:
                    mismatches.extend(zip(_unmatched(sc, dc), _unmatched(dc, sc), strict=False))
                    used_cols.add(col)
        ss, ds = [t for t in sr.tokens if t.sign and t.column not in used_cols], [t for t in dr.tokens if t.sign and t.column not in used_cols]
        mismatches.extend(zip(_unmatched(ss, ds), _unmatched(ds, ss), strict=False))
        for st, dt in mismatches:
            spots.append(make_spot(source_value=st.display, printed_value=dt.display, reason=f"同行指标值不一致（原文 {st.display}，译图 {dt.display}）", box_px=dr.box, kind=METRIC_VALUE_MISMATCH_KIND, severity="error", src_box_px=sr.box, src_uncertain=False))
    return spots
