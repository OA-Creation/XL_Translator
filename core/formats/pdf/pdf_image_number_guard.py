"""PDF 图像重绘路线的确定性数字、单位与自造句把关（仅作用于图像重绘路线）。

解决两类问题：
1. 预翻译阶段（core/pdf_page_text_list.py）：
   - 双向核对原文与译文的数字（缺失、改位如 3916482057→391648205 / 36415→36418、凭空编造如 9042700385）；
   - 拦截重量单位错换（吨 / طن / ton ↔ 公斤 / kg / 千克）；
   - 拦截译文凭空添加原文没有的说明/注释句（如「（注：此发票仅用于海关目的）」）。
2. 重绘后阶段（core/pdf_image_generation.py）：
   - 用本地文字识别（ocr_reader）读出重绘页图中的文字，与预读出的原文数字、单位、定稿句子比对；
   - 发现错数、编造数字、单位错换、多出或重复原文没有的句子时，最多给出精准纠错意见重绘一次；
   - 重绘后仍有问题或存在水印遮挡导致识别存疑的数字时，保留译页（绝不丢页或留白），标记需复核并给出「请核对数字」提示。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from core.formats.pdf.pdf_number_forms import drop_list_pairs, join_space_groups, same_value_form
from core.formats.pdf.pdf_vector.common import MONTHS, _ARABIC_DIGITS, normalize_cn_dates, normalize_dates
from core.residual_classifier import chinese_numeral_values, missing_number_tokens

PDF_QC_NUMBER_MISMATCH = "number_mismatch"
PDF_QC_UNIT_MISMATCH = "unit_mismatch"
PDF_QC_INVENTED_TEXT = "invented_text"

# ── 数字规整与双向比对 ────────────────────────────────────────────────────────

_SPACED_DATE_SEP_RE = re.compile(r"(?<=\d)\s*([/:])\s*(?=\d)")
DIGITS_ONLY_RE = re.compile(r"\d+")
_SPELLED_NUMBER_RE = re.compile(
    r"(?<![A-Za-z])(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|"
    r"first|second|third|fourth|fifth|"
    r"un|une|deux|trois|quatre|cinq|six|sept|huit|neuf|dix|cent|mille|"
    r"واحد|اثنان|اثنين|ثلاثة|أربعة|خمسة|ستة|سبعة|ثمانية|تسعة|عشرة|مائة|مئة|ألف|الف)(?![A-Za-z])",
    re.IGNORECASE,
)


# 中文大写金额字（壹贰叁…拾佰仟萬）→ 小写汉字数字，交给 residual_classifier.chinese_numeral_values 解析
_CN_CAPITAL_NUM_TABLE = str.maketrans("壹贰貳叁參肆伍陆陸柒捌玖拾佰仟萬億", "一二二三三四五六六七八九十百千万亿")
_CN_AMOUNT_RUN_RE = re.compile(
    r"[零〇一二两三四五六七八九十壹贰貳叁參肆伍陆陸柒捌玖拾]"
    r"[零〇一二两三四五六七八九十百千万亿壹贰貳叁參肆伍陆陸柒捌玖拾佰仟萬億]*"
)
_CN_AMOUNT_UNIT_CHARS = frozenset("十百千万亿拾佰仟萬億")
# 金额小数部分的分式写法（如 "390/1000 Fils"、"45/100 dollars"）：分母只是辅币进位，不是独立数字
_SUBUNIT_FRACTION_RE = re.compile(r"(?<![\d.,])(\d{1,4})\s*/\s*(\d{1,4})(?![\d.,])")


def cn_amount_values(text: str) -> list[int]:
    """译文里用汉字小写或中文大写金额（如「壹仟肆佰陆拾捌」「一千四百六十八」）写的整数。"""
    return chinese_numeral_values(str(text or "").translate(_CN_CAPITAL_NUM_TABLE))


def normalize_for_numbers(text: str, *, same_values: bool = True) -> str:
    """将全角/阿拉伯-印度数字与常见日期写法规整为便于比对的形式；``same_values`` 时同一数值的不同写法也统一。"""
    normalized = unicodedata.normalize("NFKC", str(text or "")).translate(_ARABIC_DIGITS)
    normalized = _SPACED_DATE_SEP_RE.sub(r"\1", normalized)
    if same_values:
        normalized = same_value_form(normalized)
    return normalize_dates(normalized)


def _digits_only(token: str) -> str:
    return "".join(DIGITS_ONLY_RE.findall(str(token or "")))


def _is_decimal_token(token: str) -> bool:
    return bool(re.search(r"\d[.,]\d", str(token or "")))


def _find_adjacent_space_split(tok: str, text: str) -> tuple[str, str] | None:
    """若粘连数字 tok（>=3 位，允许小数）在 text 同一行内以物理紧邻空格拆成两段同序数字，返回 (left, right)。"""
    if not text:
        return None
    norm = strict_num_key(tok)
    if not norm or len(_digits_only(norm)) < 3 or not re.fullmatch(r"\d+(?:\.\d+)?", norm):
        return None
    for idx in range(1, len(norm)):
        left, right = norm[:idx], norm[idx:]
        if left[-1] == "." or right[0] == ".":
            continue
        pat = rf"(?<!\d)(?<!\d[.,]){re.escape(left)}[^\S\r\n]+{re.escape(right)}(?!\d)(?![.,]\d)"
        if re.search(pat, text):
            return left, right
    return None


def _reconcile_concatenated_tokens(
    missing: list[str],
    extra: list[str],
    src: str = "",
    dst: str = "",
    *,
    page_level: bool = False,
) -> tuple[list[str], list[str]]:
    """消去仅因空格/连字符合并或拆分导致的假差异（如 `+986 512340987` vs `+986512340987`、`4.010` vs `4.0 10`）。"""

    def _collapse(small: list[str], big: list[str]) -> tuple[list[str], list[str]]:
        used_small: set[int] = set()
        used_big: set[int] = set()
        small_digits = [_digits_only(tok) for tok in small]
        for bi, btok in enumerate(big):
            if _is_decimal_token(btok):
                continue
            bd = _digits_only(btok)
            if len(bd) < 5:
                continue
            for start in range(len(small)):
                if start in used_small or _is_decimal_token(small[start]):
                    continue
                acc = ""
                matched: list[int] = []
                for idx in range(start, len(small)):
                    if idx in used_small or _is_decimal_token(small[idx]):
                        break
                    sd = small_digits[idx]
                    if not sd:
                        break
                    acc += sd
                    matched.append(idx)
                    if len(acc) >= len(bd):
                        break
                if len(matched) >= 2 and acc == bd:
                    used_big.add(bi)
                    used_small.update(matched)
                    break
        return (
            [tok for i, tok in enumerate(small) if i not in used_small],
            [tok for i, tok in enumerate(big) if i not in used_big],
        )

    def _reconcile_space_splits(
        primary: list[str], counterpart: list[str], counterpart_text: str
    ) -> tuple[list[str], list[str]]:
        if not primary or not counterpart_text:
            return primary, counterpart
        kept_primary: list[str] = []
        remaining_counter = list(counterpart)
        for tok in primary:
            split = _find_adjacent_space_split(tok, counterpart_text)
            if split is None:
                kept_primary.append(tok)
                continue
            for part_key in (strict_num_key(split[0]), strict_num_key(split[1])):
                if page_level:
                    remaining_counter = [c for c in remaining_counter if strict_num_key(c) != part_key]
                else:
                    for c_idx, c_tok in enumerate(remaining_counter):
                        if strict_num_key(c_tok) == part_key:
                            remaining_counter.pop(c_idx)
                            break
        return kept_primary, remaining_counter

    if missing and extra:
        missing, extra = _collapse(missing, extra)
        extra, missing = _collapse(extra, missing)
    missing, extra = _reconcile_space_splits(missing, extra, dst)
    extra, missing = _reconcile_space_splits(extra, missing, src)
    return missing, extra


def _filter_page_significant_numbers(tokens: list[str], *, min_digits: int) -> list[str]:
    """全页重绘 OCR 比对时忽略孤立单个数字（如表格行号 1 或杂点），保留所有 >=min_digits 位整数和小数。"""
    kept: list[str] = []
    for tok in tokens:
        if _is_decimal_token(tok) or len(_digits_only(tok)) >= min_digits:
            kept.append(tok)
    return kept


_RAW_NUM_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)*")


def strict_num_key(token: str) -> str:
    """保留小数点语义的严格数字键：把千分位逗号（如 1,468.390 → 1468.390）归并，但绝不把 36.415 当成 36415。"""
    raw = str(token or "").strip()
    if not raw:
        return ""
    if "," in raw and "." in raw:
        if raw.rfind(".") > raw.rfind(","):
            raw = raw.replace(",", "")
        else:
            raw = raw.replace(".", "").replace(",", ".")
    elif "," in raw and re.fullmatch(r"\d{1,3}(?:,\d{3})+", raw):
        raw = raw.replace(",", "")
    if "." in raw:
        head, tail = raw.split(".", 1)
        head = head.lstrip("0") or "0"
        return f"{head}.{tail}"
    return raw.lstrip("0") or "0"


def _strict_num_key_set(text: str) -> set[str]:
    return {strict_num_key(m.group(0)) for m in _RAW_NUM_TOKEN_RE.finditer(text)}


def _append_strict_decimal_int_diffs(
    missing: list[str], extra: list[str], src: str, dst: str
) -> tuple[list[str], list[str]]:
    """补抓被 residual_classifier 当成欧洲千分位互相抵消的整数↔小数差异（如 36415 vs 36.415）。"""
    src_toks = [m.group(0) for m in _RAW_NUM_TOKEN_RE.finditer(src)]
    dst_toks = [m.group(0) for m in _RAW_NUM_TOKEN_RE.finditer(dst)]
    if not src_toks or not dst_toks:
        return missing, extra

    def _extend(base: list[str], mine: list[str], other: list[str]) -> list[str]:
        other_keys = {strict_num_key(t) for t in other}
        other_by_d: dict[str, set[bool]] = {}
        for ok in other_keys:
            if ok:
                other_by_d.setdefault(_digits_only(ok), set()).add("." in ok)
        seen = {strict_num_key(t) for t in base}
        out = list(base)
        for tok in mine:
            tk = strict_num_key(tok)
            if tk and len(_digits_only(tk)) >= 2 and tk not in other_keys and tk not in seen and ("." not in tk) in other_by_d.get(_digits_only(tk), set()):
                out.append(tok)
                seen.add(tk)
        return out

    return _extend(missing, src_toks, dst_toks), _extend(extra, dst_toks, src_toks)


COMMA_PAIR_RE = re.compile(r"^(\d+),(\d+)$")


def _reconcile_comma_list_spacing(
    missing: list[str], extra: list[str], src: str, dst: str
) -> tuple[list[str], list[str]]:
    """消去集合/坐标里逗号后有无空格导致的假差异（如原文 `{1, 2}`、译图 `{1,2}`）。"""
    if extra:
        kept_extra: list[str] = []
        for tok in extra:
            m = COMMA_PAIR_RE.match(tok)
            if m and re.search(rf"(?<!\d){m.group(1)}\s*,\s*{m.group(2)}(?!\d)", src):
                continue
            kept_extra.append(tok)
        extra = kept_extra
    if missing:
        kept_missing: list[str] = []
        for tok in missing:
            m = COMMA_PAIR_RE.match(tok)
            if m and re.search(rf"(?<!\d){m.group(1)}\s*,\s*{m.group(2)}(?!\d)", dst):
                continue
            kept_missing.append(tok)
        missing = kept_missing
    return missing, extra


def _drop_spelled_subunit_fractions(missing: list[str], src: str, dst: str, dst_keys: set[str]) -> list[str]:
    """原文金额尾数写成分式（390/1000 Fils，阿拉伯文行里也可能是 1000/390），译图把分子写成数字、
    汉字/大写金额（三百九十 / 叁佰玖拾）或小数位（1,468.390）时，分子和分母（100/1000）都不算缺失。"""
    if not missing:
        return missing
    cn_vals = set(cn_amount_values(dst))
    drop: set[str] = set()
    for m in _SUBUNIT_FRACTION_RE.finditer(src):
        a, b = m.group(1), m.group(2)
        num, den = (b, a) if a in {"100", "1000"} and int(b) < int(a) else (a, b)
        if den not in {"100", "1000"}:
            continue
        nk = num.lstrip("0") or "0"
        if nk in dst_keys or int(num) in cn_vals or re.search(rf"\d\.{re.escape(num)}(?!\d)", dst):
            drop.update({nk, den})
    return [tok for tok in missing if strict_num_key(tok) not in drop]


def compare_numbers(
    source_text: str,
    target_text: str,
    *,
    page_level: bool = False,
    same_values: bool = True,
) -> tuple[list[str], list[str]]:
    """双向比对原文与译文数字，返回 ``(missing_from_target, invented_in_target)``。

    - ``page_level=False``（单行预翻译把关）：任何原文数字丢失都拦截；译文凭空多出数字也拦截
      （原文含英文/法文/阿文数词时放行对应的合理整数转写，但多出小数或与原文数不符的长串数字仍拦截）。
    - ``page_level=True``（全页重绘 OCR 核对）：跳过孤立 1 位整数以防表格线/序号误报，
      对所有 >=2 位数字与小数严格双向把关（3916482057 vs 391648205、36415 vs 36418、9042700385 等必抓）。
    """
    src = normalize_for_numbers(source_text, same_values=same_values)
    dst = normalize_for_numbers(target_text, same_values=same_values)
    src_forms: dict[str, str] = {}
    dst_forms: dict[str, str] = {}
    if page_level and same_values:
        (src, src_forms), (dst, dst_forms) = join_space_groups(src, dst), join_space_groups(dst, src)
    # 全页核对时译图的中文大写金额（叁佰玖拾）与汉字小写数（三百九十）一样抵掉同值原文数字
    missing = missing_number_tokens(src, dst.translate(_CN_CAPITAL_NUM_TABLE) if page_level else dst)
    extra = missing_number_tokens(dst, src)
    missing, extra = _append_strict_decimal_int_diffs(missing, extra, src, dst)
    missing, extra = _reconcile_concatenated_tokens(missing, extra, src, dst, page_level=page_level)
    missing, extra = _reconcile_comma_list_spacing(missing, extra, src, dst)

    if not page_level:
        # 译文侧凭空多出数字：忽略无缺失时的孤立 1 位整数（如「单一股东」译成「1人公司」或测试替身「译文1-…」），
        # 所有 >=2 位数字和小数（含 391648205、36418、9042700385 等）一律严格拦截。
        extra = _filter_page_significant_numbers(extra, min_digits=2)
        if not missing and extra and _SPELLED_NUMBER_RE.search(source_text):
            # 原文用词写数（如 "One Thousand Four Hundred Sixty-Eight" 或 "first floor"）且未丢任何原文数字时，
            # 放行 4 位以内的整数转写，仍拦截小数和 >=5 位编造编号（如 9042700385）。
            extra = [
                tok
                for tok in extra
                if _is_decimal_token(tok) or len(_digits_only(tok)) >= 5
            ]
        return missing, extra

    if same_values:
        src_raw = normalize_for_numbers(source_text, same_values=False)
        dst_raw = normalize_for_numbers(target_text, same_values=False)
        missing = drop_list_pairs(missing, src_raw, dst_raw)
        extra = drop_list_pairs(extra, dst_raw, src_raw)
    missing_sig = _filter_page_significant_numbers(missing, min_digits=2)
    extra_sig = _filter_page_significant_numbers(extra, min_digits=2)
    # 全页重绘 OCR 核对按「去重集合」比对：同一个原文数字在页中出现多次（如发票总价 1,468.390
    # 或数量 38 在表内表外各出现一次），即便扫描预读漏框了一次、重绘页画出了两次，也不算编造；
    # 用 strict_num_key 区分小数与整数（36.415 ≠ 36415），确保 36415→36418、3916482057→391648205 等必抓。
    src_keys = _strict_num_key_set(src)
    dst_keys = _strict_num_key_set(dst)
    missing_sig = _drop_spelled_subunit_fractions(
        [tok for tok in dict.fromkeys(missing_sig) if strict_num_key(tok) not in dst_keys], src, dst, dst_keys
    )
    extra_sig = [tok for tok in dict.fromkeys(extra_sig) if strict_num_key(tok) not in src_keys]
    if not missing_sig and extra_sig and _SPELLED_NUMBER_RE.search(source_text):
        extra_sig = [
            tok
            for tok in extra_sig
            if _is_decimal_token(tok) or len(_digits_only(tok)) >= 5
        ]
    return [src_forms.get(tok, tok) for tok in missing_sig], [dst_forms.get(tok, tok) for tok in extra_sig]


# ── 重量单位把关（吨 / طن / ton ↔ 公斤 / kg / 千克）─────────────────────────────

# 阿拉伯文字母边界：前后不能紧连其它阿拉伯字母
_AR_BOUND_L = r"(?<![\u0600-\u06ff])"
_AR_BOUND_R = r"(?![\u0600-\u06ff])"
_LATIN_BOUND_L = r"(?<![A-Za-z])"
_LATIN_BOUND_R = r"(?![A-Za-z])"

_TON_UNIT_PAT = (
    rf"(?:{_AR_BOUND_L}(?:طن(?:\s+متري)?|أطنان|اطنان){_AR_BOUND_R}"
    rf"|公?[吨噸]"
    rf"|{_LATIN_BOUND_L}(?:metric\s+tons?|tonnes?|tons?){_LATIN_BOUND_R})"
)
# 单字母 t 仅在紧跟数字且后不接字母/数字时视作吨，避免普通字母或编号（如 9042701926T3）误判
_TON_AFTER_NUM_PAT = (
    rf"(?:{_AR_BOUND_L}(?:طن(?:\s+متري)?|أطنان|اطنان){_AR_BOUND_R}"
    rf"|公?[吨噸]"
    rf"|{_LATIN_BOUND_L}(?:metric\s+tons?|tonnes?|tons?){_LATIN_BOUND_R}"
    rf"|{_LATIN_BOUND_L}t(?![A-Za-z0-9]))"
)
_KG_UNIT_PAT = (
    rf"(?:{_AR_BOUND_L}(?:كيلوغرام(?:ات)?|كيلوجرام(?:ات)?|كجم|كغم|كغ|كيلو){_AR_BOUND_R}"
    rf"|公斤|千克|仟克"
    rf"|{_LATIN_BOUND_L}(?:kilogrammes?|kilograms?|kgs?){_LATIN_BOUND_R})"
)

TON_RE = re.compile(_TON_UNIT_PAT, re.IGNORECASE)
KG_RE = re.compile(_KG_UNIT_PAT, re.IGNORECASE)

_NUM_PAT = r"(\d+(?:[.,]\d+)?)"
NUM_TON_RE = re.compile(
    rf"(?<!\d){_NUM_PAT}\s*{_TON_AFTER_NUM_PAT}|{_TON_UNIT_PAT}\s*{_NUM_PAT}(?!\d)",
    re.IGNORECASE,
)
NUM_KG_RE = re.compile(
    rf"(?<!\d){_NUM_PAT}\s*{_KG_UNIT_PAT}|{_KG_UNIT_PAT}\s*{_NUM_PAT}(?!\d)",
    re.IGNORECASE,
)


_UNAMBIGUOUS_TON_CUE_RE = re.compile(
    rf"(?:{_AR_BOUND_L}(?:طن(?:\s+متري)?|أطنان|اطنان){_AR_BOUND_R}"
    rf"|公?[吨噸]"
    rf"|{_LATIN_BOUND_L}(?:metric\s+tons?|tonnes?){_LATIN_BOUND_R})",
    re.IGNORECASE,
)
_TRAILING_NUM_LINE_RE = re.compile(rf"(?<!\d){_NUM_PAT}\s*$")
STANDALONE_TON_LINE_RE = re.compile(rf"^\s*{_TON_UNIT_PAT}\s*$", re.IGNORECASE)
STANDALONE_KG_LINE_RE = re.compile(rf"^\s*{_KG_UNIT_PAT}\s*$", re.IGNORECASE)


def _canonical_unit_number(raw: str) -> str:
    text = unicodedata.normalize("NFKC", str(raw or "")).translate(_ARABIC_DIGITS).replace(",", ".")
    if "." in text:
        head, tail = text.split(".", 1)
        head = head.lstrip("0") or "0"
        tail = tail.rstrip("0")
        return f"{head}.{tail}" if tail else head
    return text.lstrip("0") or "0"


def _sig_digit_count(canonical_num: str) -> int:
    return len(canonical_num.replace(".", "").lstrip("0"))


def _is_one_digit_mutation(a: str, b: str) -> bool:
    if not a or not b or a == b or len(a) != len(b) or len(a) < 4:
        return False
    return sum(1 for ca, cb in zip(a, b) if ca != cb) == 1


def _extract_number_unit_pairs(texts: Sequence[str]) -> list[tuple[str, str]]:
    """提取每行（及表格竖排拆成相邻两行）里的 ``(规范化数值, "ton"|"kg")`` 配对。"""
    norm_lines = [unicodedata.normalize("NFKC", str(raw or "")).translate(_ARABIC_DIGITS) for raw in texts]
    found: list[tuple[str, str]] = []
    for idx, line in enumerate(norm_lines):
        line_hit = False
        for match in NUM_TON_RE.finditer(line):
            num = match.group(1) or match.group(2)
            if num:
                found.append((_canonical_unit_number(num), "ton"))
                line_hit = True
        for match in NUM_KG_RE.finditer(line):
            num = match.group(1) or match.group(2)
            if num:
                found.append((_canonical_unit_number(num), "kg"))
                line_hit = True
        if not line_hit and idx + 1 < len(norm_lines):
            # 窄表格单元格常见换行拆写：前一行末尾是数值（如 "36415" 或 "36.415"），下一行是独立单位（如 "KG" 或 "طن"）
            trailing = _TRAILING_NUM_LINE_RE.search(line)
            if trailing:
                nxt = norm_lines[idx + 1]
                if STANDALONE_TON_LINE_RE.match(nxt):
                    found.append((_canonical_unit_number(trailing.group(1)), "ton"))
                elif STANDALONE_KG_LINE_RE.match(nxt):
                    found.append((_canonical_unit_number(trailing.group(1)), "kg"))
    return found


def prints_with_unit(texts: Sequence[str], numbers: Sequence[str], unit: str) -> bool:
    """这几行里有没有哪个数正好带着这个单位（``"ton"|"kg"``）。"""
    pairs = _extract_number_unit_pairs(texts)
    return any((_canonical_unit_number(number), unit) in pairs for number in numbers)


def check_row_unit_swap(source: str, target: str) -> str:
    """单行重量单位错换检查：吨↔公斤/kg 互换时返回中文原因，无误返回空串。"""
    src = unicodedata.normalize("NFKC", str(source or "")).translate(_ARABIC_DIGITS)
    dst = unicodedata.normalize("NFKC", str(target or "")).translate(_ARABIC_DIGITS)
    src_has_ton = bool(TON_RE.search(src) or NUM_TON_RE.search(src))
    src_has_kg = bool(KG_RE.search(src) or NUM_KG_RE.search(src))
    dst_has_ton = bool(TON_RE.search(dst) or NUM_TON_RE.search(dst))
    dst_has_kg = bool(KG_RE.search(dst) or NUM_KG_RE.search(dst))

    if src_has_ton and not src_has_kg and dst_has_kg and not dst_has_ton:
        return "原文单位为吨（ton/طن），译文误译为公斤/kg"
    if src_has_kg and not src_has_ton and dst_has_ton and not dst_has_kg:
        return "原文单位为公斤/kg，译文误译为吨"
    # 同一行里同时有吨和公斤时，逐数值配对核对
    if src_has_ton and src_has_kg:
        src_pairs = _extract_number_unit_pairs([src])
        dst_pairs = set(_extract_number_unit_pairs([dst]))
        for num, unit in src_pairs:
            opposite = "kg" if unit == "ton" else "ton"
            if (num, opposite) in dst_pairs and (num, unit) not in dst_pairs:
                return f"数值 {num} 的单位与原文不一致（{'吨误译为公斤/kg' if unit == 'ton' else '公斤/kg 误译为吨'}）"
    return ""


def check_page_units(source_texts: Sequence[str], output_texts: Sequence[str]) -> list[str]:
    """全页重量单位错换检查：即使同一页既有「36.415 吨」又有「36415 KG」，或源页 `طن` 被水印遮挡漏检，
    仍精准抓出 36.415 吨→公斤。"""
    src_pairs = _extract_number_unit_pairs(source_texts)
    out_pairs = _extract_number_unit_pairs(output_texts)
    if not out_pairs:
        return []
    src_set = set(src_pairs)
    out_set = set(out_pairs)
    issues: list[str] = []

    if src_pairs:
        seen_nums: set[tuple[str, str]] = set()
        for num, unit in src_pairs:
            opposite = "kg" if unit == "ton" else "ton"
            if (num, unit) not in out_set and (num, opposite) in out_set and (num, unit) not in seen_nums:
                seen_nums.add((num, unit))
                if unit == "ton":
                    issues.append(f"{num} 原文为吨，译图写成了公斤/kg")
                else:
                    issues.append(f"{num} 原文为公斤/kg，译图写成了吨")
        if issues:
            return issues

        # 数值同时改错 1 位且单位错换（如 36.415 吨 → 36.411 公斤）
        for num, unit in src_pairs:
            if "." not in num or _sig_digit_count(num) < 4:
                continue
            opposite = "kg" if unit == "ton" else "ton"
            if (num, unit) in out_set:
                continue
            for out_num, out_unit in out_pairs:
                if (
                    out_unit == opposite
                    and "." in out_num
                    and (out_num, opposite) not in src_set
                    and _is_one_digit_mutation(num, out_num)
                    and (out_num, unit) not in seen_nums
                ):
                    seen_nums.add((out_num, unit))
                    if unit == "ton":
                        issues.append(f"{out_num} 译图写成了公斤/kg（原文对应 {num} 为吨）")
                    else:
                        issues.append(f"{out_num} 译图写成了吨（原文对应 {num} 为公斤/kg）")
                    break
        if issues:
            return issues

        # 兜底：原文明确有「数值 + 吨」，但译图里一个「吨」都没有且多出了公斤/kg
        src_ton = sum(1 for _n, u in src_pairs if u == "ton")
        src_kg = sum(1 for _n, u in src_pairs if u == "kg")
        out_ton = sum(1 for _n, u in out_pairs if u == "ton")
        out_kg = sum(1 for _n, u in out_pairs if u == "kg")
        if src_ton > 0 and out_ton == 0 and out_kg > src_kg:
            nums = "、".join(list(dict.fromkeys(n for n, u in src_pairs if u == "ton"))[:3])
            issues.append(f"{nums} 原文为吨，译图未保留吨且多出公斤/kg")
        elif src_kg > 0 and out_kg == 0 and out_ton > src_ton:
            nums = "、".join(list(dict.fromkeys(n for n, u in src_pairs if u == "kg"))[:3])
            issues.append(f"{nums} 原文为公斤/kg，译图未保留公斤/kg 且多出吨")
        if issues:
            return issues

    # 无论源页 OCR 是否抓全「数值+单位」配对，均继续检查以下三种确定性单位自相矛盾：
    # 1) 同一个数值在译图中同时被标成「吨」和「公斤/kg」（例如一处 36.415 吨/طن、另一处误译成 36.415 公斤）
    out_by_num: dict[str, set[str]] = {}
    for num, unit in out_pairs:
        out_by_num.setdefault(num, set()).add(unit)
    src_by_num: dict[str, set[str]] = {}
    for num, unit in src_pairs:
        src_by_num.setdefault(num, set()).add(unit)
    for num, units in out_by_num.items():
        if {"ton", "kg"}.issubset(units) and not {"ton", "kg"}.issubset(src_by_num.get(num, set())):
            issues.append(f"{num} 在译图中同时出现吨与公斤/kg，单位不一致")
    if issues:
        return issues

    # 2) 1000 倍吨↔公斤换算矛盾：同页既有「36.415 公斤」又有「36415 KG」（或 1 位错写如 36418 KG），
    #    且原文并未明确把 36.415 标成公斤/kg（至少 3 位有效数字，避免 0.5 kg 与 500 kg 正常清单误报）
    kg_nums_all = list(dict.fromkeys(n for n, u in (*out_pairs, *src_pairs) if u == "kg"))
    kg_vals: list[tuple[str, float]] = []
    for knum in kg_nums_all:
        try:
            kv = float(knum)
        except ValueError:
            continue
        if kv > 0:
            kg_vals.append((knum, kv))
    src_norm_joined = "\n".join(
        unicodedata.normalize("NFKC", str(raw or "")).translate(_ARABIC_DIGITS) for raw in source_texts
    )
    src_ints_4 = {
        _canonical_unit_number(m.group(0))
        for m in _RAW_NUM_TOKEN_RE.finditer(src_norm_joined)
        if "." not in m.group(0) and "," not in m.group(0) and len(m.group(0)) >= 4
    }
    src_decs_4 = {
        _canonical_unit_number(m.group(0))
        for m in _RAW_NUM_TOKEN_RE.finditer(src_norm_joined)
        if ("." in m.group(0) or "," in m.group(0)) and "." in _canonical_unit_number(m.group(0))
        and _sig_digit_count(_canonical_unit_number(m.group(0))) >= 4
    }
    reported_1000x: set[str] = set()
    for num, unit in out_pairs:
        if unit != "kg" or "." not in num or num in reported_1000x:
            continue
        if (num, "kg") in src_set:
            continue
        sig_cnt = _sig_digit_count(num)
        if sig_cnt < 3:
            continue
        try:
            x_val = float(num)
        except ValueError:
            continue
        if x_val <= 0:
            continue
        expected_kg = x_val * 1000.0
        expected_int_str = str(round(expected_kg))
        matched_y = ""
        for other_num, other_val in kg_vals:
            if other_num == num:
                continue
            if abs(expected_kg - other_val) < 1e-3:
                matched_y = other_num
                break
            if sig_cnt >= 4 and "." not in other_num and _is_one_digit_mutation(expected_int_str, other_num):
                matched_y = other_num
                break
        if matched_y:
            reported_1000x.add(num)
            issues.append(f"{num} 译图写成了公斤/kg（同页存在 {matched_y} 公斤/kg，疑似将吨误译为公斤）")
            continue
        # 2b) 原文水印遮挡导致 KG/طن 单位均未被 OCR 读出，但原文同时存在 1000 倍整数与对应小数（如 36415 与 36.415）
        if sig_cnt >= 4 and src_ints_4 and src_decs_4:
            for s_dec in src_decs_4:
                if s_dec != num and not _is_one_digit_mutation(num, s_dec):
                    continue
                try:
                    s_int = str(round(float(s_dec) * 1000.0))
                except ValueError:
                    continue
                if s_int in src_ints_4 and (s_int == expected_int_str or _is_one_digit_mutation(expected_int_str, s_int)):
                    reported_1000x.add(num)
                    issues.append(f"{num} 译图写成了公斤/kg（原文同页含 {s_int} 与 {s_dec}，疑似将吨误译为公斤）")
                    break
    if issues:
        return issues

    # 3) 源页明确出现无歧义吨词（طن / 吨 / tonne / metric ton），但因遮挡未与数字同行配对，
    #    译图却丢失全部吨单位、反而出现了源页未标公斤的小数公斤值（如 36.415 公斤）
    out_ton_cnt = sum(1 for _n, u in out_pairs if u == "ton")
    if out_ton_cnt == 0 and source_texts:
        src_joined = "\n".join(unicodedata.normalize("NFKC", str(raw or "")).translate(_ARABIC_DIGITS) for raw in source_texts)
        if _UNAMBIGUOUS_TON_CUE_RE.search(src_joined):
            for num, unit in out_pairs:
                if unit == "kg" and "." in num and (num, "kg") not in src_set and _sig_digit_count(num) >= 3:
                    issues.append(f"{num} 原文含吨单位，译图未保留吨且写成了公斤/kg")
                    break
    return issues


# ── 自造句 / 重复句 / 文档说明串入把关 ────────────────────────────────────────

# 图像/文本模型常凭空捏造的注释与免责条款
_INVENTED_NOTE_PATTERNS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (
        re.compile(r"[（(]\s*(?:注|备注|说明|附注)\s*[：:]|(?:^|\s)(?:注|备注|附注)\s*[：:]", re.IGNORECASE),
        re.compile(r"note|remark|remarque|nota|ملاحظ|ملحوظ|注|备注|说明|附注", re.IGNORECASE),
    ),
    (
        re.compile(r"\(\s*(?:note|remark|disclaimer)\s*:", re.IGNORECASE),
        re.compile(r"note|remark|remarque|disclaimer|ملاحظ|ملحوظ|注|备注", re.IGNORECASE),
    ),
    (
        re.compile(r"(?:此发票|本发票|本单据)?\s*仅用于海关目的|for\s+customs\s+purposes?\s+only|仅供参[考阅]", re.IGNORECASE),
        re.compile(r"customs|douane|جمرك|جمارك|海关|reference\s+only|参考", re.IGNORECASE),
    ),
    (
        re.compile(r"兹证明.*原产|原产于|hereby\s+certif(?:y|ies).*origin", re.IGNORECASE),
        re.compile(r"منشأ|منشا|تشهد|origin|certif|origine|certifie|原产|证明", re.IGNORECASE),
    ),
    (
        re.compile(
            r"(?:仅供|仅限|只供|只限).{0,10}(?:用途|使用|出口|进口|工业|报关|清关)|for\s+(?:industrial|export)\s+use\s+only",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:for\s+\w+\s+)?use\s+only|for\s+(?:export|import|industrial|customs)\s+only"
            r"|solely\s+for|exclusively\s+for|restricted\s+to|pour\s+usage\s+\w+\s+uniquement"
            r"|للاستخدام\s+الصناعي|للأغراض\s+الصناعية|للتصدير\s+فقط|للاستعمال.{0,12}فقط"
            r"|仅供|仅限|只供|只限|专用",
            re.IGNORECASE,
        ),
    ),
    (
        re.compile(
            r"(?:根|棍|货根)据?(?:海关|法律|有关)?规?定"
            r"|(?:根|棍|货根)据?.{0,4}第\s*[（(]?\s*\d{2,5}\s*[）)]?\s*号"
            r"|(?:第\s*)?[（(]\s*\d+\s*[）)]\s*号\s*(?:法令|条例|法规|法律)"
            r"|第\s*[（(]?\s*\d{2,5}\s*[）)]?\s*号\s*(?:法令|条例|法规|法律|行政|决定|令|公告|.{0,4}(?:决|令|规))",
            re.IGNORECASE,
        ),
        re.compile(r"customs|douane|decree|law|regulation|statute|ordinance|جمرك|جمارك|مرسوم|قانون|لائح|قرار\s*رقم|海关|法令|条例|法规", re.IGNORECASE),
    ),
    (
        re.compile(
            r"有效期.{0,12}\d+\s*(?:天|日|月|年)|valid(?:ity)?\s*(?:for|of)\s*\d+\s*(?:days?|months?|years?)",
            re.IGNORECASE,
        ),
        re.compile(r"valid|expir|صلاحي|ساري|有效|失效|到期", re.IGNORECASE),
    ),
)

_ORIGIN_ATTESTATION_RE = re.compile(
    r"(?:兹|特此|谨此)?证明.{0,24}(?:原产|生产|产地)|(?:货物|产品|商品).{0,12}原产于"
    r"|hereby\s+certif(?:y|ies).{0,32}(?:origin|produced)",
    re.IGNORECASE,
)
_ORIGIN_SRC_CUE_RE = re.compile(r"منشأ|منشا|تشهد|origin|certif|origine|certifie|原产|证明", re.IGNORECASE)

_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_WORD_RE = re.compile(r"[A-Za-z\u00c0-\u024f\u0400-\u04ff\u0600-\u06ff]{2,}")
_COLON_KV_LINE_RE = re.compile(r"^[^，,；;。！？!?]{1,12}[：:]\s*[^，,；;。！？!?]+$")
_CLAUSE_LIMIT_OR_LEGAL_RE = re.compile(
    r"仅限|仅供|只限|只供|专供|专用|法令|条例|法规|决定|有效期|海关|用途|条款|声明|证明|须于|须按|抽检|复核|核验|凭证|备注|附注"
)
_ADDRESS_OR_ENTITY_RE = re.compile(
    r"有限公司|股份公司|贸易公司|物流公司|实业公司|大街|路\s*\d+|号地块|工业园|大厦|信箱|p\.?\s*o\.?\s*box"
    r"|\b(?:co\.?|ltd\.?|llc|street|road|block|plot)\b",
    re.IGNORECASE,
)


def _longest_unseen_cjk_run(candidate: str, reference_pool: str) -> int:
    """计算 candidate 中连续未在 reference_pool 出现（按 2-gram 判定）的最长汉字片段长度。"""
    cjk_chars = "".join(_CJK_CHAR_RE.findall(candidate))
    if not cjk_chars:
        return 0
    ref = _sentence_norm_key(reference_pool)
    if not ref:
        return len(cjk_chars)
    best = 0
    cur = 0
    n = len(cjk_chars)
    for i in range(n):
        seen_left = i > 0 and cjk_chars[i - 1 : i + 1] in ref
        seen_right = i + 1 < n and cjk_chars[i : i + 2] in ref
        if seen_left or seen_right:
            cur = 0
        else:
            cur += 1
            if cur > best:
                best = cur
    return best


def _clean_sentence(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(text or ""))).strip()


def _sentence_norm_key(text: str) -> str:
    """去掉空白和标点，保留汉字/字母/数字，供相似度与重复句检测。"""
    cleaned = _clean_sentence(text).casefold()
    return "".join(ch for ch in cleaned if ch.isalnum())


def _is_substantial_sentence(text: str) -> bool:
    """够得上一句完整话（>=10 个汉字或 >=25 个西文/阿文字母），排除短标签和表头。"""
    cjk = len(_CJK_CHAR_RE.findall(text))
    if cjk >= 10:
        return True
    letters = sum(1 for ch in text if ch.isalpha() and not _CJK_CHAR_RE.match(ch))
    return letters >= 25


def _ngram_overlap(candidate: str, reference_pool: str) -> float:
    """candidate 的字符 2-gram 在 reference_pool 中的覆盖率（0..1）。"""
    cand = _sentence_norm_key(candidate)
    ref = _sentence_norm_key(reference_pool)
    if len(cand) < 2 or not ref:
        return 0.0
    grams = [cand[i : i + 2] for i in range(len(cand) - 1)]
    hits = sum(1 for g in grams if g in ref)
    return hits / len(grams)


def check_row_invented_note(source: str, target: str) -> str:
    """单行译文是否凭空添加了原文没有的注释/声明句。"""
    src = _clean_sentence(source)
    dst = _clean_sentence(target)
    if not dst:
        return ""
    for dst_re, src_cue_re in _INVENTED_NOTE_PATTERNS:
        if dst_re.search(dst) and not src_cue_re.search(src):
            return f"译文多出原文没有的注释或声明（{dst[:40]}）"
    return ""


def check_page_invented_sentences(
    source_texts: Sequence[str],
    approved_targets: Sequence[str],
    output_texts: Sequence[str],
    *,
    logical_lines: Sequence[str] = (),
    document_context: str = "",
    unlisted_prose_count: int = 0,
) -> list[str]:
    """检测重绘页中原文不存在的自造句、重复句和文档说明串入。返回可疑句子列表（去重）。"""
    if not output_texts and not logical_lines:
        return []
    src_joined = "\n".join(_clean_sentence(t) for t in source_texts if t)
    tgt_list = [_clean_sentence(t) for t in approved_targets if _clean_sentence(t)]
    tgt_joined = "\n".join(tgt_list)
    out_list = [_clean_sentence(t) for t in output_texts if _clean_sentence(t)]
    logical_list = [_clean_sentence(t) for t in logical_lines if _clean_sentence(t)]
    check_lines = [*out_list, *(ln for ln in logical_list if ln not in out_list)]
    ctx_clean = _clean_sentence(document_context)

    flagged: list[str] = []

    def _add(label: str) -> None:
        if label and label not in flagged:
            flagged.append(label)

    # 1) 凭空捏造的注释/免责声明句（如「（注：此发票仅用于海关目的）」）
    for line in check_lines:
        for dst_re, src_cue_re in _INVENTED_NOTE_PATTERNS:
            if dst_re.search(line) and not src_cue_re.search(src_joined) and not dst_re.search(tgt_joined):
                _add(line)
                break

    # 2) 长定稿句在译图中被错误重复绘制（如「兹证明本单据所列产品原产于阿联酋。」原页 1 次、译图出现 2 次）
    # 仅统计物理行 out_list（绝不把逻辑拼接行计入重复次数），并把长短语作为完整子串出现在其他定稿段落中的次数计入预期。
    def _same_sentence(a: str, b: str) -> bool:
        if not a or not b or _digits_only(a) != _digits_only(b):
            return False
        if a == b:
            return True
        if len(a) >= 10 and len(b) >= 10:
            if a in b or b in a:
                shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
                if len(shorter) >= 0.75 * len(longer):
                    return True
            return SequenceMatcher(None, a, b).ratio() >= 0.90
        return False

    all_tgt_norm_keys = [_sentence_norm_key(t) for t in tgt_list if _sentence_norm_key(t)]
    tgt_keys: list[tuple[str, str]] = []
    for tgt in tgt_list:
        # 重复句检测只针对完整长句（>=15 汉字或 >=40 西文字母），不误伤公司全称、栏目标题、页眉页脚
        cjk_n = len(_CJK_CHAR_RE.findall(tgt))
        latin_n = sum(1 for ch in tgt if ch.isalpha() and not _CJK_CHAR_RE.match(ch))
        if cjk_n < 15 and latin_n < 40:
            continue
        key = _sentence_norm_key(tgt)
        if len(key) >= 15:
            tgt_keys.append((key, tgt))

    if tgt_keys and out_list:
        out_keys = [_sentence_norm_key(line) for line in out_list]
        checked_keys: set[str] = set()
        for key, rep in tgt_keys:
            if key in checked_keys:
                continue
            checked_keys.add(key)
            expected = 0
            for tk in all_tgt_norm_keys:
                if _same_sentence(key, tk):
                    expected += 1
                elif key in tk:
                    expected += tk.count(key)
            expected = max(1, expected)
            matched_lines = sum(1 for ok in out_keys if _same_sentence(key, ok))
            if matched_lines > expected:
                _add(f"重复出现「{rep[:30]}」")

    # 2b) 原产地/证明类声明被换词重复绘制（如底部已有「兹证明本单据所载产品原产于阿联酋」，
    # 图像模型又在页中凭空加了一句「特此证明：上述产品在阿联酋境内生产。」）
    out_attestations = [line for line in out_list if _ORIGIN_ATTESTATION_RE.search(line)]
    if out_attestations:
        expected_attestations = sum(1 for tgt in tgt_list if _ORIGIN_ATTESTATION_RE.search(tgt))
        if len(out_attestations) > expected_attestations:
            if expected_attestations > 0 or not _ORIGIN_SRC_CUE_RE.search(src_joined):
                ranked = sorted(
                    out_attestations,
                    key=lambda line: _ngram_overlap(line, tgt_joined),
                    reverse=True,
                )
                for extra_att in ranked[expected_attestations:]:
                    _add(extra_att)

    # 3) 文档说明（document_context）内容被图像模型直接画到了页面上
    if ctx_clean and tgt_joined:
        for line in check_lines:
            if not _is_substantial_sentence(line):
                continue
            if _ngram_overlap(line, tgt_joined) < 0.35 and _ngram_overlap(line, ctx_clean) >= 0.55:
                _add(line)

    # 4) 定稿清单较完整时，译图凭空多出与任何定稿及原文都对不上的完整长句（不因少量存疑行完全关闭）
    allow_unknown_sentence = bool(
        tgt_list
        and (
            unlisted_prose_count == 0
            or (len(tgt_list) >= 4 and unlisted_prose_count <= max(3, len(tgt_list) // 4))
        )
    )
    if allow_unknown_sentence:
        strict_unlisted = unlisted_prose_count > 0
        overlap_limit = 0.20 if strict_unlisted else 0.30
        for line in check_lines:
            if not _is_substantial_sentence(line):
                continue
            # 含句末标点、或含句内分句标点/足够长且非简单键值行（兼容水印截断尾巴），进入重叠度判断
            cjk_len = len(_CJK_CHAR_RE.findall(line))
            latin_len = sum(1 for ch in line if ch.isalpha() and not _CJK_CHAR_RE.match(ch))
            has_end_punct = line.endswith(("。", "！", "？", ".", "!", "?", "）", ")"))
            has_clause_punct = any(ch in line for ch in ("，", "；", "、", ",", ";"))
            is_colon_kv = bool(_COLON_KV_LINE_RE.match(line))
            truncated_sentence = not is_colon_kv and (
                (has_clause_punct and cjk_len >= 10) or cjk_len >= 14 or latin_len >= 42
            )
            looks_full_sentence = (
                (((cjk_len >= 12 or latin_len >= 35) and has_end_punct) or truncated_sentence)
                if strict_unlisted
                else (cjk_len >= 12 or latin_len >= 35 or has_end_punct)
            )
            if not looks_full_sentence:
                continue
            has_clause_cue = bool(_CLAUSE_LIMIT_OR_LEGAL_RE.search(line))
            is_pure_addr_or_entity = bool(_ADDRESS_OR_ENTITY_RE.search(line)) and not has_clause_cue
            overlap_tgt = _ngram_overlap(line, tgt_joined)
            overlap_src = _ngram_overlap(line, src_joined)
            if overlap_tgt < overlap_limit and overlap_src < overlap_limit:
                if not (strict_unlisted and is_pure_addr_or_entity):
                    _add(line)
                continue
            # 防整页拼盘击穿：借用页内地名/常用词拉高整页重叠时，检查单行最大重叠与连续未见汉字新片段
            if is_pure_addr_or_entity or overlap_src >= 0.20:
                continue
            best_single_tgt = max(tgt_list, key=lambda t: _ngram_overlap(line, t))
            max_single_tgt_overlap = _ngram_overlap(line, best_single_tgt)
            if (
                max_single_tgt_overlap < 0.25
                and _longest_unseen_cjk_run(line, tgt_joined) >= 5
            ) or (
                max_single_tgt_overlap < 0.45
                and has_clause_cue
                and _longest_unseen_cjk_run(line, best_single_tgt) >= 5
            ):
                _add(line)

    return flagged


# ── 单行预翻译把关入口 ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RowGuardIssue:
    """单行翻译把关发现的问题。"""

    reason: str  # "numeric_mismatch" | "unit_mismatch" | "invented_text"
    detail: str


def check_translation_row(
    source: str,
    target: str,
    *,
    allow_review_accepted_digits: bool = False,
) -> RowGuardIssue | None:
    """预翻译清单单行把关：数字双向守恒、重量单位禁错换、禁止凭空加注释句。"""
    unit_err = check_row_unit_swap(source, target)
    if unit_err:
        return RowGuardIssue(reason="unit_mismatch", detail=unit_err)

    note_err = check_row_invented_note(source, target)
    if note_err:
        return RowGuardIssue(reason="invented_text", detail=note_err)

    if not allow_review_accepted_digits:
        # 能不能进清单决定图像模型照不照这句画，会改变译文：这里按字面；写法不同、数值相同的由调用方先判
        missing, extra = compare_numbers(source, target, page_level=False, same_values=False)
        if missing or extra:
            parts: list[str] = []
            if missing:
                parts.append("缺少 " + "、".join(dict.fromkeys(missing[:4])))
            if extra:
                parts.append("多出或改动 " + "、".join(dict.fromkeys(extra[:4])))
            return RowGuardIssue(reason="numeric_mismatch", detail="；".join(parts))

    return None


def has_ocr_vision_digit_conflict(ocr_text: str, vision_text: str, *, ocr_score: float, unsure: bool) -> bool:
    """本地高置信度 OCR 与看图模型在长数字串上冲突，或看图模型标 unsure 却改出/编出不同数字。

    注意：阿文 RTL 混排等场景下，本地 PP-OCR 经常只认出阿文标签、漏掉同行数字（ocr_text 无数字或
    只含部分数字），看图模型清晰读出（unsure=False）属于正常补全而非冲突；只有当本地高置信度
    OCR 已经明确读出的 >=4 位数字或小数在看图模型结果里消失或被改动时，才判定为冲突。
    """
    missing, extra = compare_numbers(ocr_text, vision_text, page_level=True, same_values=False)
    if not (missing or extra):
        return False
    if unsure:
        return True
    if ocr_score >= 0.85 and missing:
        lost_significant = [t for t in missing if len(_digits_only(t)) >= 4 or _is_decimal_token(t)]
        return bool(lost_significant)
    return False


_JOIN_NO_SPACE_LEFT_RE = re.compile(r"[.,:/%(\[-]$")
_JOIN_NO_SPACE_RIGHT_RE = re.compile(r"^[.,:/%)\]-]")


def merge_ocr_rows_to_lines(rows: Sequence[Any]) -> list[str]:
    """把本地 OCR 拆成相邻碎块的同行文字（如 ``'3'`` + ``'.1'`` → ``'3.1'``）重新拼回完整行。

    仅合并水平方向紧挨且纵向高度重合的同向碎块，绝不把相距较远的表格列拼成一行。
    """
    dict_rows = [r for r in rows if isinstance(r, dict) and str(r.get("source_text") or "").strip()]
    if not dict_rows:
        return []
    if not any(isinstance(r.get("display_box"), (list, tuple)) and len(r["display_box"]) == 4 for r in dict_rows):
        return [str(r.get("source_text") or "").strip() for r in dict_rows]

    horizontal: list[tuple[float, float, float, float, str]] = []
    other: list[str] = []
    for row in dict_rows:
        text = str(row.get("source_text") or "").strip()
        box = row.get("display_box")
        rot = int(row.get("display_rotation") or 0) % 360
        if (
            rot in (0, 180)
            and isinstance(box, (list, tuple))
            and len(box) == 4
        ):
            x0, y0, x1, y1 = (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
            if x1 > x0 and y1 > y0:
                horizontal.append((x0, y0, x1, y1, text))
                continue
        other.append(text)

    if not horizontal:
        return other

    # 按纵向中心聚成行，行内按 x0 从左到右合并间距 <= 0.6 * 行高的紧邻碎块
    horizontal.sort(key=lambda item: ((item[1] + item[3]) * 0.5, item[0]))
    lines: list[list[tuple[float, float, float, float, str]]] = []
    for item in horizontal:
        x0, y0, x1, y1, _txt = item
        h = y1 - y0
        yc = (y0 + y1) * 0.5
        placed = False
        for line in reversed(lines[-6:]):
            ly0 = min(b[1] for b in line)
            ly1 = max(b[3] for b in line)
            lh = ly1 - ly0
            lyc = (ly0 + ly1) * 0.5
            overlap = min(y1, ly1) - max(y0, ly0)
            if overlap >= 0.5 * min(h, lh) and abs(yc - lyc) <= 0.5 * max(h, lh):
                line.append(item)
                placed = True
                break
        if not placed:
            lines.append([item])

    merged: list[str] = []
    for line in lines:
        line.sort(key=lambda b: b[0])
        cur_x1 = line[0][2]
        cur_h = line[0][3] - line[0][1]
        cur_txt = line[0][4]
        for x0, y0, x1, y1, txt in line[1:]:
            h = y1 - y0
            gap = x0 - cur_x1
            if gap <= 0.6 * max(cur_h, h):
                no_space = bool(
                    _JOIN_NO_SPACE_LEFT_RE.search(cur_txt)
                    or _JOIN_NO_SPACE_RIGHT_RE.search(txt)
                    or (_CJK_CHAR_RE.search(cur_txt[-1:]) and _CJK_CHAR_RE.search(txt[:1]))
                )
                cur_txt = f"{cur_txt}{txt}" if no_space else f"{cur_txt} {txt}"
                cur_x1 = max(cur_x1, x1)
                cur_h = max(cur_h, h)
            else:
                merged.append(cur_txt)
                cur_x1 = x1
                cur_h = h
                cur_txt = txt
        merged.append(cur_txt)

    merged.extend(other)
    return merged


# ── 全页重绘把关上下文与结论 ──────────────────────────────────────────────────


@dataclass
class PageTextCheckContext:
    """预读字阶段为这一页留下的核对基线（供重绘后确定性校验与双图 OCR 定位替换使用）。"""

    source_texts: list[str] = field(default_factory=list)
    approved_targets: list[str] = field(default_factory=list)
    pre_read_issues: list[str] = field(default_factory=list)
    unlisted_prose_count: int = 0
    has_ocr_source: bool = False
    # 原文页的小数用逗号写（31,64）：source_texts 与 source_boxes 里已换成小数点
    decimal_comma: bool = False
    translation_pairs: list[tuple[str, str]] = field(default_factory=list)
    source_boxes: list[dict[str, Any]] = field(default_factory=list)
    source_box_page_size: tuple[float, float] = (0.0, 0.0)
    number_readings: dict[str, tuple[list[dict], tuple[int, int]]] = field(default_factory=dict, repr=False)
    review_sources: list[str] = field(default_factory=list)   # 写进了清单、但要人复核的原文
    read_locally: bool = False    # 看图模型没读成，原文是本地识别读的
    rows_left_out: int = 0        # 带数字、却没进 source_texts 的行


@dataclass(frozen=True)
class RedrawnPageVerdict:
    """整页图像重绘后的确定性核对结果。"""

    flags: list[str] = field(default_factory=list)
    message: str = ""
    retry_feedback: str = ""
    missing_numbers: list[str] = field(default_factory=list)
    extra_numbers: list[str] = field(default_factory=list)
    unit_issues: list[str] = field(default_factory=list)
    invented_sentences: list[str] = field(default_factory=list)
    pre_read_issues: list[str] = field(default_factory=list)
    retryable: bool = False

    @property
    def has_issues(self) -> bool:
        return bool(self.flags)


def _format_sample(items: Sequence[str], limit: int = 4) -> str:
    unique = list(dict.fromkeys(str(item).strip() for item in items if str(item).strip()))
    shown = "、".join(unique[:limit])
    return f"{shown}等" if len(unique) > limit else shown


def _is_near_number_mutation(candidate: str, references: Sequence[str]) -> bool:
    """判断 candidate 是否像 references 中某个数字串被改位、截断或拼接污染出的错数。

    至少 4 位数字才参与近似匹配，避免 3 位国家区号（如 985 vs 986）误判为改位错数。
    """
    cd = _digits_only(candidate)
    if len(cd) < 4:
        return False
    for ref in references:
        rd = _digits_only(ref)
        if len(rd) < 4 or cd == rd:
            continue
        if cd in rd or rd in cd:
            return True
        if len(cd) >= 5 and len(rd) >= 5 and abs(len(cd) - len(rd)) <= 2 and SequenceMatcher(None, cd, rd).ratio() >= 0.72:
            return True
    return False


def _filter_feedback_missing_numbers(
    missing_nums: Sequence[str], *, has_ocr_source: bool, source_boxes: Sequence[dict[str, Any]]
) -> list[str]:
    """预读退回本地 OCR 时，过滤掉低把握 2–3 位短噪点（如 `164`），避免反馈喂给图像模型画进译图。"""
    if not has_ocr_source or not missing_nums:
        return list(missing_nums)
    trusted: set[str] = set()
    unsure: set[str] = set()
    has_local_ocr = not source_boxes
    for box in source_boxes:
        if not isinstance(box, dict):
            continue
        origin = str(box.get("origin") or "ocr")
        has_local_ocr = has_local_ocr or origin == "ocr"
        keys = {k for m in _RAW_NUM_TOKEN_RE.finditer(normalize_for_numbers(str(box.get("source_text") or ""))) if (k := strict_num_key(m.group(0)))}
        if box.get("unsure_numeric") or box.get("ocr_vision_digit_conflict"):
            unsure.update(keys)
        elif origin in {"native", "model_read"} or (origin == "ocr" and float(box.get("ocr_score") or 0.0) >= 0.90):
            trusted.update(keys)
    if not has_local_ocr:
        return [t for t in missing_nums if not (strict_num_key(t) in unsure and max((len(p) for p in DIGITS_ONLY_RE.findall(t)), default=0) < 4 and not _is_decimal_token(t))]
    return [t for t in missing_nums if max((len(p) for p in DIGITS_ONLY_RE.findall(t)), default=0) >= 4 or _is_decimal_token(t) or strict_num_key(t) in trusted]


def verify_redrawn_page(
    *,
    source_texts: Sequence[str],
    approved_targets: Sequence[str],
    output_texts: Sequence[str] | None,
    document_context: str = "",
    unlisted_prose_count: int = 0,
    pre_read_issues: Sequence[str] = (),
    has_ocr_source: bool = False,
    source_boxes: Sequence[dict[str, Any]] = (),
) -> RedrawnPageVerdict:
    """对比源页预读文字与重绘页 OCR 文字，给出质检标记、提示文案与精准重绘意见。

    ``output_texts`` 为 ``None`` 表示未跑重绘后 OCR（例如未安装本地文字识别组件）：
    此时仅保留 ``pre_read_issues``（预读/预翻阶段已发现的数字/单位/水印存疑问题），
    不对干净页产生误报，也不触发无效重绘。
    """
    pre_issues = list(dict.fromkeys(str(x).strip() for x in pre_read_issues if str(x).strip()))
    missing_nums: list[str] = []
    extra_nums: list[str] = []
    unit_issues: list[str] = []
    invented: list[str] = []

    if output_texts is not None:
        src_joined = "\n".join(str(t) for t in source_texts if t)
        out_joined = "\n".join(str(t) for t in output_texts if t)
        if src_joined:
            missing_nums, extra_nums = compare_numbers(src_joined, out_joined, page_level=True)
            unit_issues = check_page_units(source_texts, output_texts)
        if out_joined:
            invented = check_page_invented_sentences(
                source_texts,
                approved_targets,
                output_texts,
                document_context=document_context,
                unlisted_prose_count=unlisted_prose_count,
            )

    # 重度水印扫描页上，本地 OCR 预检可能漏掉一大批被水印盖住的文本框（例如原页只检出 34 框，
    # 重绘页认出 58 行）：此时多出的数字里混有原本就印在原页上的数字（如 36.415、36415、38），
    # 重绘纠错指令绝不能让图像模型把它们删掉，只针对明确缺失的原文数字和疑似改位错数给纠错意见，
    # 同时依然标记本页需复核并提示「请核对数字」。
    source_ocr_incomplete = bool(
        has_ocr_source
        and output_texts is not None
        and len(output_texts) > max(int(len(source_texts) * 1.25), len(source_texts) + 8)
    )
    src_num_pool: list[str] = []
    if source_ocr_incomplete and extra_nums:
        src_num_pool = list(missing_nums) + DIGITS_ONLY_RE.findall(
            normalize_for_numbers("\n".join(str(t) for t in source_texts if t))
        )
    feedback_missing_nums = _filter_feedback_missing_numbers(
        missing_nums, has_ocr_source=has_ocr_source, source_boxes=source_boxes
    )
    feedback_extra_nums = (
        [tok for tok in extra_nums if _is_near_number_mutation(tok, src_num_pool)]
        if source_ocr_incomplete
        else list(extra_nums)
    )

    flags: list[str] = []
    msg_parts: list[str] = []
    feedback_parts: list[str] = []

    if missing_nums or extra_nums:
        flags.append(PDF_QC_NUMBER_MISMATCH)
        sub: list[str] = []
        if missing_nums:
            sub.append(f"缺失 {_format_sample(missing_nums)}")
        if feedback_extra_nums:
            sub.append(f"多出或改动 {_format_sample(feedback_extra_nums)}")
        elif extra_nums and source_ocr_incomplete:
            sub.append("另有部分遮挡/漏检区域数字未自动核对")
        msg_parts.append("译图数字与原文不一致（" + "；".join(sub) + "）")
        if feedback_missing_nums or feedback_extra_nums:
            fb = "Fix numbers so every digit matches the source page exactly."
            if feedback_missing_nums:
                fb += f" Keep these source numbers verbatim: {', '.join(dict.fromkeys(feedback_missing_nums[:6]))}."
            if feedback_extra_nums:
                fb += f" Remove or correct these altered/invented numbers: {', '.join(dict.fromkeys(feedback_extra_nums[:6]))}."
            if source_ocr_incomplete:
                fb += " Keep all other legitimate source numbers (including quantities, weights, and totals) intact; never guess digits hidden by watermarks."
            feedback_parts.append(fb)

    if unit_issues:
        flags.append(PDF_QC_UNIT_MISMATCH)
        msg_parts.append("单位与原文不一致（" + "；".join(unit_issues[:3]) + "）")
        feedback_parts.append(
            "Fix weight/mass units to match the source exactly (never translate ton/طن into kg/公斤 or vice versa): "
            + "; ".join(unit_issues[:3])
            + "."
        )

    if invented:
        flags.append(PDF_QC_INVENTED_TEXT)
        short_samples = [s if len(s) <= 24 else f"{s[:23]}…" for s in invented[:2]]
        msg_parts.append("译图疑似多出或重复原文没有的句子（" + "、".join(short_samples) + "）")
        feedback_parts.append(
            "Remove any added notes, captions, or duplicated sentences not present in the source at that location: "
            + "; ".join(invented[:3])
            + ". Do not render document context text onto the page."
        )

    if pre_issues:
        if PDF_QC_NUMBER_MISMATCH not in flags:
            flags.append(PDF_QC_NUMBER_MISMATCH)
        msg_parts.append("；".join(pre_issues[:2]))

    if not flags:
        return RedrawnPageVerdict()

    notice = "请核对数字" if (PDF_QC_NUMBER_MISMATCH in flags or PDF_QC_UNIT_MISMATCH in flags) else "请核对数字与译文"
    message = "；".join(msg_parts)
    if "请核对数字" not in message:
        message = f"{message}，{notice}"

    retryable = bool(feedback_missing_nums or feedback_extra_nums or unit_issues or invented)
    retry_feedback = " ".join(feedback_parts).strip()
    return RedrawnPageVerdict(
        flags=flags,
        message=message,
        retry_feedback=retry_feedback,
        missing_numbers=missing_nums,
        extra_numbers=extra_nums,
        unit_issues=unit_issues,
        invented_sentences=invented,
        pre_read_issues=pre_issues,
        retryable=retryable,
    )


# ── 带单位数值频次、指标/结果列频次与日期字段核对 ────────────────────────────
_Box4 = tuple[float, float, float, float]


@dataclass(frozen=True)
class UnitOrDateMismatch:
    kind: str  # "missing_unit_value" | "date_mismatch" | "unverified_number"（汉字金额错数）
    source_value: str
    printed_value: str
    reason: str
    box_px: _Box4 | None = None
    src_box_px: _Box4 | None = None


@dataclass(frozen=True)
class ParsedDate:
    year: int | None
    month: int | None
    day: int | None
    raw: str
    alt_md: tuple[int, int] | None = None
    incomplete: bool = False
    partial_issue: bool = False

    def is_full(self) -> bool:
        return self.year is not None and self.month is not None and self.day is not None and not self.incomplete

    def canonical_display(self) -> str:
        return f"{self.year:04d}-{self.month:02d}-{self.day:02d}" if self.is_full() else self.raw.strip()

    def matches(self, other: ParsedDate) -> bool:
        return self.is_full() and other.is_full() and self.year == other.year and bool(({(self.month, self.day)} | ({self.alt_md} if self.alt_md else set())) & ({(other.month, other.day)} | ({other.alt_md} if other.alt_md else set())))


_OCR_ZERO_DEC_SPACE_RE = re.compile(r"(?<!\d)0\.\s+(?=\d)")
_UNIT_VAL_CI_PAT = r"kg/m[²2]|g/m[²2]|m[²2]|cm[²2]|mm[²2]|mm|millimet(?:er|re)s?|cm|centimet(?:er|re)s?|km|kilomet(?:er|re)s?|μm|µm|um|met(?:er|re)s?|mpa|kpa|pa|kn|newtons?|°\s*[cf]|℃|℉|min(?:s|utes?)?|hrs?|hours?|sec(?:s|onds?)?|mhz|khz|hz|kv|mv|ma|kw|mw|db|mol|ml|mg|kgs?|kilograms?|grams?|percent|%|‰|㎡|毫米|厘米|千米|公里|微米|米|兆帕|千帕|帕|牛顿|摄氏度|华氏度|分钟|小时|秒|毫克|千克|公斤|克|百分比"
_UNIT_NUM_CI_RE = re.compile(rf"(?<![A-Za-z0-9/.])(?:(?<![\d)])(?P<neg>[-−]))?(?P<num>\d+(?:,\d{{3}})*(?:\.\d+)?)\s*(?P<unit>{_UNIT_VAL_CI_PAT})(?![A-Za-z0-9])", re.IGNORECASE)
_UNIT_NUM_CS_RE = re.compile(r"(?<![A-Za-z0-9/.])(?:(?<![\d)])(?P<neg>[-−]))?(?P<num>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<unit>N(?![A-Za-z0-9/])|m(?![A-Za-z0-9/²³])|g(?![A-Za-z0-9/])|Ω)")
_UNIT_FAMILY_MAP: dict[str, str] = {k: fam for fam, ks in (("mm", ("mm", "millimeter", "millimeters", "millimetre", "millimetres", "毫米")), ("cm", ("cm", "centimeter", "centimeters", "centimetre", "centimetres", "厘米")), ("km", ("km", "kilometer", "kilometers", "kilometre", "kilometres", "千米", "公里")), ("um", ("μm", "µm", "um", "微米")), ("m", ("m", "meter", "meters", "metre", "metres", "米")), ("kg/m2", ("kg/m2", "kg/m²")), ("g/m2", ("g/m2", "g/m²")), ("m2", ("m2", "m²", "㎡")), ("cm2", ("cm2", "cm²")), ("mm2", ("mm2", "mm²")), ("%", ("%", "percent", "百分比")), ("‰", ("‰",)), ("mpa", ("mpa", "兆帕")), ("kpa", ("kpa", "千帕")), ("pa", ("pa", "帕")), ("kn", ("kn", "千牛")), ("n", ("n", "newton", "newtons", "牛顿")), ("c", ("°c", "℃", "摄氏度")), ("f", ("°f", "℉", "华氏度")), ("min", ("min", "mins", "minute", "minutes", "分钟")), ("h", ("hr", "hrs", "hour", "hours", "小时")), ("s", ("sec", "secs", "second", "seconds", "秒")), ("mg", ("mg", "毫克")), ("kg", ("kg", "kgs", "kilogram", "kilograms", "千克", "公斤")), ("g", ("g", "gram", "grams", "克"))) for k in ks}
_REQ_COL_HDR_RE = re.compile(r"^(?:标准要求|技术要求|标准指标|技术指标|指标要求|规定值|标准值|指\s*标|要\s*求|requirements?|spec(?:ification)?s?|standards?|limits?|criteria|criterion|index|target)$", re.IGNORECASE)
_RES_COL_HDR_RE = re.compile(r"^(?:检验结果|检测结果|测试结果|试验结果|测定结果|实测结果|实测值|检\s*验\s*结\s*果|结\s*果|(?:test|inspection)\s*results?|measured(?:\s*values?)?|actual(?:\s*values?)?|results?)$", re.IGNORECASE)
_CELL_SIGNED_RE = re.compile(r"(?:(?P<base>-?\d+(?:\.\d+)?)?\s*(?P<pm>±|\+/-|\+-)\s*(?P<tol>\d+(?:\.\d+)?)|(?<![-=])(?P<cmp>>=|<=|[≥⩾≧≤⩽≦]|>(?!=)|<(?!-(?!\d))(?!=))\s*(?P<val>-?\d+(?:\.\d+)?))")
_CELL_SIGN_CANON = {">=": ">=", "≥": ">=", "⩾": ">=", "≧": ">=", "<=": "<=", "≤": "<=", "⩽": "<=", "≦": "<=", ">": ">", "<": "<", "±": "+-", "+/-": "+-", "+-": "+-"}
_PURE_SHORT_INT_RE = re.compile(r"^\s*\d{1,2}\.?\s*$")


def _ov4(a: _Box4, b: _Box4) -> float:
    ix0, iy0, ix1, iy1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return 0.0 if (ix1 <= ix0 or iy1 <= iy0) else ((ix1 - ix0) * (iy1 - iy0)) / min(max(1.0, (a[2] - a[0]) * (a[3] - a[1])), max(1.0, (b[2] - b[0]) * (b[3] - b[1])))


def _prop_box(box: _Box4 | None, src_size: tuple[int, int], dst_size: tuple[int, int]) -> _Box4 | None:
    if box is None or min(*src_size, *dst_size) <= 0:
        return None
    sx, sy = dst_size[0] / float(src_size[0]), dst_size[1] / float(src_size[1])
    return (box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy)


def _group_horiz_lines(items: Sequence[Any], img_h: int, max_h_ratio: float = 0.08) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for it in sorted(items, key=lambda x: ((x.box[1] + x.box[3]) * 0.5, x.box[0])):
        h, yc = max(4.0, float(it.box[3]) - float(it.box[1])), (float(it.box[1]) + float(it.box[3])) * 0.5
        if h <= img_h * max_h_ratio:
            hit = next((r for r in reversed(rows[-6:]) if abs(yc - (min(x.box[1] for x in r) + max(x.box[3] for x in r)) * 0.5) <= 0.75 * max(h, max(x.box[3] for x in r) - min(x.box[1] for x in r))), None)
            rows.append([it]) if hit is None else hit.append(it)
    return rows


def extract_unit_number_tokens(text: str) -> list[tuple[str, str, str]]:
    """提取文本中所有带物理单位的数值 ``(num_key, unit_family, display)``。"""
    norm = same_value_form(unicodedata.normalize("NFKC", str(text or "")).translate(_ARABIC_DIGITS))
    norm = _OCR_ZERO_DEC_SPACE_RE.sub("0.", norm)
    found: list[tuple[int, str, str, str]] = []
    used: list[tuple[int, int]] = []
    for pat in (_UNIT_NUM_CI_RE, _UNIT_NUM_CS_RE):
        for m in pat.finditer(norm):
            if not any(not (m.end() <= u0 or m.start() >= u1) for u0, u1 in used):
                nk, uk = strict_num_key(m.group("num")), re.sub(r"\s+", "", m.group("unit")).casefold()
                if nk and (uf := _UNIT_FAMILY_MAP.get(uk, uk)):
                    used.append((m.start(), m.end()))
                    found.append((m.start(), f"-{nk}" if m.group("neg") else nk, uf, m.group(0).strip()))
    return [(nk, uf, dp) for _, nk, uf, dp in sorted(found)]


def _detect_req_res_columns(items: Sequence[Any], img_w: int, img_h: int) -> tuple[float, list[tuple[str, float, float]]]:
    for row in _group_horiz_lines(items, img_h, 0.08):
        hdr = [it for it in sorted(row, key=lambda x: float(x.box[0])) if (t := unicodedata.normalize("NFKC", str(it.text or "")).strip()) and len(t) <= 28 and not DIGITS_ONLY_RE.search(t)]
        if len(hdr) >= 2 and (kinds := [(i, "requirement" if _REQ_COL_HDR_RE.match(t) else "result") for i, it in enumerate(hdr) if (t := unicodedata.normalize("NFKC", str(it.text or "")).strip()) and (_REQ_COL_HDR_RE.match(t) or _RES_COL_HDR_RE.match(t))]):
            return max(float(it.box[3]) for it in hdr), [(k, (float(hdr[i - 1].box[2]) + float(hdr[i].box[0])) * 0.5 if i > 0 else max(0.0, float(hdr[i].box[0]) - 0.08 * img_w), (float(hdr[i].box[2]) + float(hdr[i + 1].box[0])) * 0.5 if i + 1 < len(hdr) else min(float(img_w), float(hdr[i].box[2]) + 0.08 * img_w)) for i, k in kinds]
    return 0.0, []


def _unmatched_and_rescue(s_list: Sequence[tuple[str, _Box4 | None]], d_list: Sequence[tuple[str, _Box4]], bare_key: str, dst_valid: Sequence[Any], src_size: tuple[int, int], dst_size: tuple[int, int], flagged_boxes: list[_Box4]) -> list[tuple[str, _Box4 | None]]:
    sw, sh, dw, dh = max(1.0, float(src_size[0])), max(1.0, float(src_size[1])), max(1.0, float(dst_size[0])), max(1.0, float(dst_size[1]))
    used_s: set[int] = set()
    used_d: set[int] = set()
    for _, si, di in sorted(((((2.0 * abs(((sb[1] + sb[3]) * 0.5 / sh) - ((db[1] + db[3]) * 0.5 / dh)) + abs(((sb[0] + sb[2]) * 0.5 / sw) - ((db[0] + db[2]) * 0.5 / dw))) if sb else abs(si - di) * 0.01), si, di) for si, (_, sb) in enumerate(s_list) for di, (_, db) in enumerate(d_list))):
        if si not in used_s and di not in used_d:
            used_s.add(si)
            used_d.add(di)
    used_boxes = [d_list[i][1] for i in used_d]
    out: list[tuple[str, _Box4 | None]] = []
    for si, (disp, sbox) in enumerate(s_list):
        if si in used_s or (sbox is not None and any(_ov4(sbox, fb) >= 0.45 for fb in flagged_boxes)):
            continue
        if sbox is not None and bare_key and min(*src_size, *dst_size) > 0 and (hit := next((dit.box for dit in dst_valid if not any(_ov4(dit.box, ub) >= 0.45 for ub in used_boxes) and abs((sbox[1] + sbox[3]) * 0.5 / sh - (dit.box[1] + dit.box[3]) * 0.5 / dh) <= 0.08 and abs((sbox[0] + sbox[2]) * 0.5 / sw - (dit.box[0] + dit.box[2]) * 0.5 / dw) <= 0.25 and not ((dit.box[0] + dit.box[2]) * 0.5 / dw < 0.18 and _PURE_SHORT_INT_RE.match(normalize_for_numbers(dit.text))) and bare_key in {strict_num_key(m.group(0)) for m in _RAW_NUM_TOKEN_RE.finditer(normalize_for_numbers(dit.text))}), None)) is not None:
            used_boxes.append(hit)
            continue
        out.append((disp, sbox))
    return out


def find_missing_unit_and_cell_numbers(*, source_texts: Sequence[str], source_items: Sequence[Any], redrawn_items: Sequence[Any], source_size: tuple[int, int], redrawn_size: tuple[int, int], is_page_number_fn: Callable[[str, _Box4, int], bool] | None = None) -> list[UnitOrDateMismatch]:
    """按带单位数值频次与指标/结果列频次补抓全页去重漏掉的重复数值缺失（如漏掉重复的 10mm / 1000mm）。"""
    sw, sh, dw, dh = *source_size, *redrawn_size
    dst_valid = [it for it in redrawn_items if not getattr(it, "is_watermark", False) and int(getattr(it, "rotation", 0)) % 180 == 0 and str(getattr(it, "text", "") or "").strip() and not (is_page_number_fn and dh > 0 and is_page_number_fn(it.text, it.box, dh))]
    if not dst_valid:
        return []
    dst_joined_norm = "\n".join(normalize_for_numbers(it.text) for it in dst_valid)
    src_valid = [it for it in source_items if not getattr(it, "is_watermark", False) and int(getattr(it, "rotation", 0)) % 180 == 0 and str(getattr(it, "text", "") or "").strip() and not (is_page_number_fn and sh > 0 and is_page_number_fn(it.text, it.box, sh))]

    def _add(mp: dict[Any, list[Any]], key: Any, disp: str, box: _Box4 | None) -> None:
        bkt = mp.setdefault(key, [])
        if box is None or not any(eb is not None and _ov4(box, eb) >= 0.45 for _, eb in bkt):
            bkt.append((disp, box))

    def _trusted(it: Any, bare: str) -> bool:
        return not getattr(it, "unsure_numeric", False) and not getattr(it, "ocr_vision_digit_conflict", False) and (str(getattr(it, "origin", "ocr") or "ocr") in {"native", "model_read"} or _find_adjacent_space_split(bare, dst_joined_norm) is None)

    src_u: dict[tuple[str, str], list[tuple[str, _Box4 | None]]] = {}
    for it in src_valid:
        for nk, uf, dp in extract_unit_number_tokens(it.text):
            if _trusted(it, nk.lstrip("-")):
                _add(src_u, (nk, uf), dp, it.box)
    if not src_valid:
        for stxt in source_texts:
            for nk, uf, dp in extract_unit_number_tokens(stxt):
                _add(src_u, (nk, uf), dp, None)
    dst_u: dict[tuple[str, str], list[tuple[str, _Box4]]] = {}
    for it in dst_valid:
        for nk, uf, dp in extract_unit_number_tokens(it.text):
            _add(dst_u, (nk, uf), dp, it.box)
    dst_all_keys = {strict_num_key(m.group(0)) for m in _RAW_NUM_TOKEN_RE.finditer(dst_joined_norm)}
    mismatches: list[UnitOrDateMismatch] = []
    flagged: list[_Box4] = []
    for (nk, uf), s_list in src_u.items():
        bare_nk = nk.lstrip("-")
        # 仅补抓全页去重会掩盖的缺失：原文重复出现(>=2)的带单位数值，或该数字在译图别处出现过(compare_numbers 会漏掉)
        if len(d_list := dst_u.get((nk, uf), [])) < len(s_list) and (len(s_list) >= 2 or bare_nk in dst_all_keys):
            for disp, sbox in _unmatched_and_rescue(s_list, d_list, bare_nk, dst_valid, source_size, redrawn_size, flagged):
                mismatches.append(UnitOrDateMismatch("missing_unit_value", disp, "（缺失）", f"译图缺失原文带单位数值「{disp}」（原文 {len(s_list)} 处，译图仅 {len(d_list)} 处）" if len(s_list) >= 2 else f"译图缺失原文带单位数值「{disp}」", _prop_box(sbox, source_size, redrawn_size), sbox))
                if sbox is not None:
                    flagged.append(sbox)
    if src_valid and min(sw, sh, dw, dh) > 0:
        s_hy, s_bands = _detect_req_res_columns(src_valid, sw, sh)
        d_hy, d_bands = _detect_req_res_columns(dst_valid, dw, dh)
        if shared := ({k for k, _, _ in s_bands} & {k for k, _, _ in d_bands}):
            def _col_toks(items: Sequence[Any], hy: float, bands: Sequence[tuple[str, float, float]], is_src: bool) -> dict[tuple[str, str, str], list[tuple[str, _Box4]]]:
                out: dict[tuple[str, str, str], list[tuple[str, _Box4]]] = {}
                for it in items:
                    if (col := next((k for k, lo, hi in bands if (it.box[1] + it.box[3]) * 0.5 > hy and lo <= (it.box[0] + it.box[2]) * 0.5 <= hi), "")) not in shared:
                        continue
                    norm = normalize_for_numbers(it.text)
                    if shits := list(_CELL_SIGNED_RE.finditer(norm)):
                        if not (is_src and (getattr(it, "unsure_numeric", False) or getattr(it, "ocr_vision_digit_conflict", False))):
                            for sm in shits:
                                key = (col, "+-", f"{strict_num_key((sm.group('base') or '').strip())}+-{strict_num_key(sm.group('tol').strip())}" if (sm.group("base") or "").strip() else strict_num_key(sm.group("tol").strip())) if sm.group("pm") else (col, _CELL_SIGN_CANON.get(sm.group("cmp"), sm.group("cmp")), f"-{strict_num_key(sm.group('val').strip()[1:])}" if sm.group("val").strip().startswith("-") else strict_num_key(sm.group("val").strip()))
                                _add(out, key, sm.group(0).strip(), it.box)
                    elif not extract_unit_number_tokens(it.text) and 0 < len(rtoks := [m.group(0) for m in _RAW_NUM_TOKEN_RE.finditer(norm)]) <= 2:
                        for tok in rtoks:
                            if (tk := strict_num_key(tok)) and (len(_digits_only(tk)) >= 2 or "." in tk) and (not is_src or _trusted(it, tk)):
                                _add(out, (col, "", tk), tok, it.box)
                return out

            sc_map, dc_map = _col_toks(src_valid, s_hy, s_bands, True), _col_toks(dst_valid, d_hy, d_bands, False)
            for (col, sgn, vkey), s_list in sc_map.items():
                if len(d_list := dc_map.get((col, sgn, vkey), [])) < len(s_list) and (sgn or len(s_list) >= 2):
                    for disp, sbox in _unmatched_and_rescue(s_list, d_list, vkey.split("+-", 1)[0].lstrip("-"), dst_valid, source_size, redrawn_size, flagged):
                        mismatches.append(UnitOrDateMismatch("missing_unit_value", disp, "（缺失）", f"译图「{'指标' if col == 'requirement' else '结果'}」列缺失原文数值「{disp}」（原文 {len(s_list)} 处，译图仅 {len(d_list)} 处）", _prop_box(sbox, source_size, redrawn_size), sbox))
                        if sbox is not None:
                            flagged.append(sbox)
    return mismatches


_CN_UNIT_WORD_AFTER = "克米瓦伏帕牛焦卡赫分"
_CN_CAPITAL_GARBLED_RE = re.compile(r"[零壹贰貳叁參肆伍陆陸柒捌玖拾佰仟萬]*[壹贰貳叁參肆伍陆陸柒捌玖][仟佰拾萬]([^\s\d零壹贰貳叁參肆伍陆陸柒捌玖拾佰仟萬億])[仟佰拾][零壹贰貳叁參肆伍陆陸柒捌玖拾佰仟萬]*")
_RTL_LETTER_RE = re.compile(r"[\u0590-\u05ff\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff\ufb1d-\ufdff\ufe70-\ufeff]")
_LEADING_PLUS_PHONE_RE = re.compile(r"\+\s*(\d[\d \-]{5,}\d)(?!\d)")
_TRAILING_PLUS_PHONE_RE = re.compile(r"(?<![\d+])(\d[\d \-]{5,}\d)\s*\+(?![\s\-]*\d)")


def find_written_number_mismatches(*, source_texts: Sequence[str], source_items: Sequence[Any], redrawn_items: Sequence[Any]) -> list[UnitOrDateMismatch]:
    """译图写法层面的数字错：汉字/大写金额与原文数值不符，电话号码的「+」号挪到末尾。

    汉字小写或中文大写写出的金额（>=100）逐个与原文数值核对：

    原文没有这个值、却有位数相近且前两位相同的数时判为错数（如原文 1,468.390，译图「壹仟肆佰陆」=1406、
    「一千四百六十」=1460，即漏写了「拾捌」「八」）；与原文数值毫不相干的汉字数不报，避免误报。
    """
    src_vals: dict[int, _Box4 | None] = {}
    for txt, box in (*((t, None) for t in source_texts), *((str(getattr(it, "text", "") or ""), it.box) for it in source_items if not getattr(it, "is_watermark", False))):
        norm = normalize_for_numbers(txt)
        vals = [*cn_amount_values(norm), *(int(p) for m in _RAW_NUM_TOKEN_RE.finditer(norm) for p in strict_num_key(m.group(0)).split(".") if p.isdigit())]
        for v in vals:
            if src_vals.get(v) is None:
                src_vals[v] = box
    refs = sorted((str(v) for v in src_vals if v >= 100), key=len, reverse=True)
    out: list[UnitOrDateMismatch] = []
    for it in redrawn_items:
        text = str(getattr(it, "text", "") or "")
        if getattr(it, "is_watermark", False) or not text:
            continue
        for m in _CN_AMOUNT_RUN_RE.finditer(text):
            run = m.group(0)
            if not (_CN_AMOUNT_UNIT_CHARS & set(run)) or (run[-1] in "千百" and text[m.end():m.end() + 1] in _CN_UNIT_WORD_AFTER):
                continue
            if len(vals := cn_amount_values(run)) != 1 or (v := vals[0]) < 100 or v in src_vals:
                continue
            vs = str(v)
            if (near := next((r for r in refs if abs(len(r) - len(vs)) <= 1 and r[:2] == vs[:2]), None)) is not None and not any(o.printed_value == run for o in out):
                out.append(UnitOrDateMismatch("unverified_number", near, run, f"译图汉字/大写金额「{run}」（= {v}）与原文数值 {near} 不一致，疑似漏写或改动数位", it.box, src_vals.get(int(near))))
        # 大写金额里一个数位被写成别的字（壹仟钦佰陆拾捌）：译图读不出金额
        for m in _CN_CAPITAL_GARBLED_RE.finditer(text):
            fixed = next((v for d in "壹贰叁肆伍陆柒捌玖" for v in cn_amount_values(m.group(0).replace(m.group(1), d)) if v in src_vals and v >= 100), None)
            out.append(UnitOrDateMismatch("unverified_number", str(fixed) if fixed is not None else "（原文金额）", m.group(0), f"译图大写金额「{m.group(0)}」里的「{m.group(1)}」不是数字，金额无法读出" + (f"（原文 {fixed}）" if fixed is not None else ""), it.box, src_vals.get(fixed) if fixed is not None else None))
    # 国际电话的「+」跑到号码末尾（原文 +986 512340987 → 译图 986 512340987+）：数字都对，号码却拨不通。
    # 阿文等从右往左的原文行里，看图读字常把号码记成「986 512340987+」，那是书写方向造成的，仍算原文带前置「+」；
    # 只有从左往右的原文行本身写成末尾「+」时才不报。
    src_lines = [normalize_for_numbers(t) for t in (*source_texts, *(str(getattr(it, "text", "") or "") for it in source_items))]
    lead_plus = {_digits_only(sm.group(1)) for ln in src_lines for sm in _LEADING_PLUS_PHONE_RE.finditer(ln)}
    lead_plus |= {_digits_only(sm.group(1)) for ln in src_lines if _RTL_LETTER_RE.search(ln) for sm in _TRAILING_PLUS_PHONE_RE.finditer(ln)}
    lead_plus -= {_digits_only(sm.group(1)) for ln in src_lines if not _RTL_LETTER_RE.search(ln) for sm in _TRAILING_PLUS_PHONE_RE.finditer(ln)}
    for it in redrawn_items:
        text = normalize_for_numbers(str(getattr(it, "text", "") or ""))
        for m in () if _RTL_LETTER_RE.search(text) else _TRAILING_PLUS_PHONE_RE.finditer(text):
            if _digits_only(m.group(1)) in lead_plus:
                out.append(UnitOrDateMismatch("unverified_number", f"+{m.group(1).strip()}", m.group(0).strip(), f"译图电话号码的「+」号位置与原文不同（原文 +{m.group(1).strip()}，译图 {m.group(0).strip()}）", it.box, None))
    # 辅币分式分子分母颠倒（原文 1,468.390 → 390/1000 fils，译图写成 1000/390）：阿文原文行从右往左读，看着是
    # 1000/390，照抄进从左往右的译文就颠倒了。以原文金额的小数位或原文里正序的分式为准，阿文译文行不查
    src_join = "\n".join(src_lines)
    for it in redrawn_items:
        text = normalize_for_numbers(str(getattr(it, "text", "") or ""))
        if _RTL_LETTER_RE.search(text):
            continue
        for m in _SUBUNIT_FRACTION_RE.finditer(text):
            den, num = m.group(1), m.group(2)
            if den not in {"100", "1000"} or len(num) != len(den) - 1 or int(num) >= int(den):
                continue
            if re.search(rf"\d\.{num}(?!\d)|(?<![\d.,]){num}\s*/\s*{den}(?![\d.,])", src_join):
                out.append(UnitOrDateMismatch("unverified_number", f"{num}/{den}", m.group(0), f"译图辅币分式「{m.group(0)}」分子分母颠倒（原文金额尾数为 {num}，应为 {num}/{den}）", it.box, None))
    return out


# ── 日期字段完整性与组件核对（印章下日期照查，印章环字豁免） ───────────────────
_MONTH_ALT = "|".join(sorted(map(re.escape, MONTHS), key=len, reverse=True))
_DATE_LABEL_RE = re.compile(r"签发日期|批准日期|检测日期|检验日期|报告日期|发证日期|出报告日期|到样日期|抽样日期|生产日期|检验开始日期|检验结束日期|签发日|日期|date\s+of\s+issue|issue\s+date|date\s+issued|report\s+date|test\s+date|inspection\s+(?:start|end)?\s*date|sample\s+receipt\s+date|production\s+date|invoice\s+date|\bdate\b|date\s+d['’]?[ée]mission|تاريخ", re.IGNORECASE)
_ISSUE_DATE_LABEL_RE = re.compile(r"签发日期|批准日期|发证日期|报告日期|签发日|date\s+of\s+issue|issue\s+date|date\s+issued|report\s+date", re.IGNORECASE)
_SEAL_RING_ONLY_RE = re.compile(r"专用章|公章|检测章|检验章|骑缝章|认证章|备案章|special\s+seal|testing\s+seal|inspection\s+seal", re.IGNORECASE)
_WM_SKIP_RE = re.compile(r"watermark|confidential|draft|sample|copy\s+only|chamber\s+of\s+commerce", re.IGNORECASE)
_CJK_FULL_DATE_RE = re.compile(r"(?<!\d)(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_ISO_YMD_DATE_RE = re.compile(r"(?<!\d)(?<!\d[.,])((?:19|20|21)\d{2})([./-])(\d{1,2})\2(\d{1,2})(?!\d)(?![.,]\d)")
_DMY_DATE_RE = re.compile(r"(?<!\d)(?<!\d[.,])(\d{1,2})([./-])(\d{1,2})\2((?:19|20|21)\d{2})(?!\d)(?![.,]\d)")
_MDY_WORD_DATE_RE = re.compile(rf"(?<![A-Za-z])({_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th|er)?\s*,?\s*((?:19|20|21)\d{{2}})(?!\d)", re.IGNORECASE)
_DMY_WORD_DATE_RE = re.compile(rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th|er)?\s+({_MONTH_ALT})\.?\s*,?\s*((?:19|20|21)\d{{2}})(?!\d)", re.IGNORECASE)
_YMD_WORD_DATE_RE = re.compile(rf"(?<!\d)((?:19|20|21)\d{{2}})\s*(?:year|yeal|yr\.?|年)?\s*,?\s*({_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th|er)?(?:\s*(?:day|日))?(?!\d)", re.IGNORECASE)
_INCOMPLETE_EN_DATE_RE = re.compile(rf"(?<!\d)((?:19|20|21)\d{{2}})\s*(?:year|yeal|yr\.?|年)\s*(?:({_MONTH_ALT})\.?)?\s*(?:month|月)?\s*(?:day|日)\b|(?<!\d)((?:19|20|21)\d{{2}})\s*(?:year|yeal|yr\.?)\s+({_MONTH_ALT})\.?(?!\s*,?\s*\d{{1,2}}\b)|(?<![A-Za-z])({_MONTH_ALT})\.?\s*,?\s*(?:day|日)\b", re.IGNORECASE)
_INCOMPLETE_CJK_DATE_RE = re.compile(r"(?<!\d)((?:19|20|21)\d{2})\s*年\s*(\d{1,2})\s*月\s*日|(?<!\d)((?:19|20|21)\d{2})\s*年\s*月\s*(?:(\d{1,2})\s*)?日")
_INCOMPLETE_SEP_DATE_RE = re.compile(r"(?<!\d)((?:19|20|21)\d{2})([./-])(\d{1,2})\2(?=\s|$|[^\d])")
_MD_SHORT_RE = re.compile(rf"(?<!\d)(\d{{1,2}})\s*月\s*(\d{{1,2}})\s*日|(?<![A-Za-z])({_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th|er)?(?!\s*,?\s*(?:19|20|21)\d{{2}})(?!\d)|(?<!\d)(\d{{1,2}})(?:st|nd|rd|th|er)?\s+({_MONTH_ALT})\.?(?!\s*,?\s*(?:19|20|21)\d{{2}})", re.IGNORECASE)
_YEAR_4_RE = re.compile(r"(?<!\d)((?:19|20|21)\d{2})(?!\d)")
_MONTH_WORD_ALONE_RE = re.compile(rf"(?<![A-Za-z])({_MONTH_ALT})\.?(?![A-Za-z])", re.IGNORECASE)


def parse_dates_from_text(text: str) -> list[ParsedDate]:
    """从文本中解析完整年月日日期及残缺/占位日期（自动归一中文汉字日期含 二〇二五年 / 二O二五年）。"""
    if not (raw := unicodedata.normalize("NFKC", str(text or "")).translate(_ARABIC_DIGITS)).strip():
        return []
    cn = normalize_cn_dates(raw)
    has_lbl, has_iss = bool(_DATE_LABEL_RE.search(cn)), bool(_ISSUE_DATE_LABEL_RE.search(cn))
    found: list[ParsedDate] = []
    used: list[tuple[int, int]] = []

    def _free(m: re.Match[str]) -> bool:
        return not any(not (m.end() <= u0 or m.start() >= u1) for u0, u1 in used)

    def _take(m: re.Match[str], pd: ParsedDate) -> None:
        used.append((m.start(), m.end()))
        found.append(pd)

    for pat, ygi, mgi, dgi, is_word in ((_CJK_FULL_DATE_RE, 1, 2, 3, False), (_ISO_YMD_DATE_RE, 1, 3, 4, False), (_MDY_WORD_DATE_RE, 3, 1, 2, True), (_DMY_WORD_DATE_RE, 3, 2, 1, True), (_YMD_WORD_DATE_RE, 1, 2, 3, True)):
        for m in pat.finditer(cn):
            y, mo, d = int(m.group(ygi)), (MONTHS.get(m.group(mgi).lower(), 0) if is_word else int(m.group(mgi))), int(m.group(dgi))
            if _free(m) and 1900 <= y <= 2199 and 1 <= mo <= 12 and 1 <= d <= 31:
                _take(m, ParsedDate(y, mo, d, m.group(0).strip()))
    for m in _DMY_DATE_RE.finditer(cn):
        if _free(m):
            a, b, y = int(m.group(1)), int(m.group(3)), int(m.group(4))
            mo, d, alt = (b, a, None) if a > 12 else ((a, b, None) if b > 12 else (b, a, (a, b) if a != b else None))
            if 1900 <= y <= 2199 and 1 <= mo <= 12 and 1 <= d <= 31:
                _take(m, ParsedDate(y, mo, d, m.group(0).strip(), alt_md=alt))
    for m in _INCOMPLETE_EN_DATE_RE.finditer(cn):
        if _free(m):
            y_s, mo_w = m.group(1) or m.group(3), m.group(2) or m.group(4) or m.group(5)
            if y_s or has_lbl or (ym_n := _YEAR_4_RE.search(cn)):
                y_s = y_s or (ym_n.group(1) if (ym_n := _YEAR_4_RE.search(cn)) else None)
                _take(m, ParsedDate(int(y_s) if y_s else None, MONTHS.get(mo_w.lower()) if mo_w else None, None, m.group(0).strip(), incomplete=True))
    for m in _INCOMPLETE_CJK_DATE_RE.finditer(cn):
        if _free(m):
            _take(m, ParsedDate(int(m.group(1) or m.group(3)), int(m.group(2)) if m.group(2) else None, int(m.group(4)) if m.group(4) else None, m.group(0).strip(), incomplete=True))
    if has_lbl:
        for m in _INCOMPLETE_SEP_DATE_RE.finditer(cn):
            if _free(m):
                _take(m, ParsedDate(int(m.group(1)), int(m.group(3)), None, m.group(0).strip(), incomplete=True))
    if has_iss and not found and (ym := _YEAR_4_RE.search(cn)) is not None:
        mm = _MONTH_WORD_ALONE_RE.search(cn)
        found.append(ParsedDate(int(ym.group(1)), MONTHS.get(mm.group(1).lower()) if mm else None, None, cn.strip()[:48], partial_issue=True))
    return found


def _cluster_date_rows(items: Sequence[Any], img_size: tuple[int, int]) -> list[tuple[str, _Box4]]:
    img_w, img_h = max(1, img_size[0]), max(1, img_size[1])
    cands: list[Any] = []
    out: list[tuple[str, _Box4]] = []
    for it in items:
        if not (txt := str(getattr(it, "text", "") or "").strip()) or _WM_SKIP_RE.search(txt):
            continue
        has_date = bool(parse_dates_from_text(txt))
        if int(getattr(it, "rotation", 0)) % 180 != 0 or max(1.0, float(it.box[3]) - float(it.box[1])) > img_h * 0.06:
            if has_date:
                out.append((txt, it.box))
        elif not (_SEAL_RING_ONLY_RE.search(txt) and not _DATE_LABEL_RE.search(txt) and not has_date):
            cands.append(it)
    for ln in _group_horiz_lines(cands, img_h, 0.06):
        ln.sort(key=lambda x: float(x.box[0]))
        grp = [ln[0]]
        for it in ln[1:]:
            if float(it.box[0]) - max(float(x.box[2]) for x in grp) <= max(4.0 * max(max(float(x.box[3]) - float(x.box[1]) for x in grp), max(4.0, float(it.box[3]) - float(it.box[1]))), 0.08 * img_w):
                grp.append(it)
            else:
                out.append((" ".join(str(x.text).strip() for x in grp), (min(float(x.box[0]) for x in grp), min(float(x.box[1]) for x in grp), max(float(x.box[2]) for x in grp), max(float(x.box[3]) for x in grp))))
                grp = [it]
        out.append((" ".join(str(x.text).strip() for x in grp), (min(float(x.box[0]) for x in grp), min(float(x.box[1]) for x in grp), max(float(x.box[2]) for x in grp), max(float(x.box[3]) for x in grp))))
    return out


def find_date_field_mismatches(*, source_texts: Sequence[str], source_items: Sequence[Any], redrawn_items: Sequence[Any], source_size: tuple[int, int], redrawn_size: tuple[int, int]) -> list[UnitOrDateMismatch]:
    """核对源页与译图的所有日期字段（含公章压住的签发日期与汉字日期），标出缺失或被改动的年/月/日；印章环字保持豁免。"""
    src_rows, dst_rows = _cluster_date_rows(source_items, source_size), _cluster_date_rows(redrawn_items, redrawn_size)
    if not dst_rows:
        return []
    src_item_dates: list[tuple[ParsedDate, _Box4]] = []
    src_occ_rows: list[tuple[str, _Box4]] = []
    for rtxt, rbox in src_rows:
        if pds := [pd for pd in parse_dates_from_text(rtxt) if pd.is_full()]:
            for pd in pds:
                if not any(epd.matches(pd) and _ov4(rbox, eb) >= 0.45 for epd, eb in src_item_dates):
                    src_item_dates.append((pd, rbox))
        elif _ISSUE_DATE_LABEL_RE.search(rtxt) and ("年" in rtxt or "日" in rtxt):
            src_occ_rows.append((rtxt, rbox))
    src_full: list[tuple[ParsedDate, _Box4 | None]] = [(pd, bx) for pd, bx in src_item_dates]
    used_si: set[int] = set()
    for tpd in (pd for st in source_texts for pd in parse_dates_from_text(st) if pd.is_full()):
        if (hit := next((i for i, (ipd, _) in enumerate(src_item_dates) if i not in used_si and ipd.matches(tpd)), None)) is not None:
            used_si.add(hit)
        else:
            src_full.append((tpd, src_occ_rows[0][1] if src_occ_rows else None))
    dst_full: list[tuple[ParsedDate, _Box4, str]] = []
    dst_inc: list[tuple[ParsedDate, _Box4, str]] = []
    dst_part: list[tuple[ParsedDate, _Box4, str]] = []
    for rtxt, rbox in dst_rows:
        for pd in parse_dates_from_text(rtxt):
            (dst_full if pd.is_full() else (dst_inc if pd.incomplete else dst_part)).append((pd, rbox, rtxt))
    matched_s, matched_d = set(), set()
    for si, (spd, _) in enumerate(src_full):
        if (di := next((i for i, (dpd, _, _) in enumerate(dst_full) if i not in matched_d and spd.matches(dpd)), None)) is not None:
            matched_s.add(si)
            matched_d.add(di)
    # 译图同页已有该年份的完整日期且此处缩写为「M月D日 / May 3」（如 05/03/2026 → 5月3日）时放行
    dst_matched_years = {dst_full[di][0].year for di in matched_d}
    dst_md_pairs: set[tuple[int, int]] = set()
    for rtxt, _ in dst_rows:
        for mm in _MD_SHORT_RE.finditer(normalize_cn_dates(unicodedata.normalize("NFKC", rtxt).translate(_ARABIC_DIGITS))):
            if mm.group(1) and mm.group(2):
                dst_md_pairs.add((int(mm.group(1)), int(mm.group(2))))
            elif mm.group(3) and mm.group(4):
                dst_md_pairs.add((MONTHS.get(mm.group(3).lower(), 0), int(mm.group(4))))
            elif mm.group(5) and mm.group(6):
                dst_md_pairs.add((MONTHS.get(mm.group(6).lower(), 0), int(mm.group(5))))
    for si, (spd, _) in enumerate(src_full):
        if si not in matched_s and spd.year in dst_matched_years and (({(spd.month, spd.day)} | ({spd.alt_md} if spd.alt_md else set())) & dst_md_pairs):
            matched_s.add(si)
    mismatches: list[UnitOrDateMismatch] = []
    consumed_s, used_alt_d, used_part = set(), set(), set()
    sh, dh = max(1.0, float(source_size[1])), max(1.0, float(redrawn_size[1]))

    def _ny(b: _Box4, h: float) -> float:
        return (b[1] + b[3]) * 0.5 / h

    for dpd, dbox, rtxt in dst_inc:
        best_si = next((si for si, (spd, _) in enumerate(src_full) if si not in matched_s | consumed_s and (dpd.year is None or spd.year == dpd.year) and (dpd.month is None or spd.month == dpd.month)), None)
        best_si = best_si if best_si is not None else next((si for si in range(len(src_full)) if si not in matched_s | consumed_s), None)
        if best_si is not None:
            consumed_s.add(best_si)
            spd, sbox = src_full[best_si]
            src_disp, reason = spd.canonical_display(), f"译图日期不完整或缺失日/月/年（原文 {spd.canonical_display()}，译图 {dpd.raw}）"
        else:
            sbox = next((ob for _, ob in src_occ_rows if abs(_ny(ob, sh) - _ny(dbox, dh)) <= 0.18), src_occ_rows[0][1] if src_occ_rows else None)
            src_disp, reason = "（日期字段）", f"译图日期不完整或缺失日/月/年（译图 {dpd.raw}）"
        mismatches.append(UnitOrDateMismatch("date_mismatch", src_disp, dpd.raw[:48] or rtxt[:48], reason, dbox, sbox))
    unmatched_d = [(di, dpd, dbox) for di, (dpd, dbox, _) in enumerate(dst_full) if di not in matched_d]
    for si, (spd, sbox) in enumerate(src_full):
        if si in matched_s | consumed_s:
            continue
        src_disp, s_ny = spd.canonical_display(), (_ny(sbox, sh) if sbox is not None else -1.0)
        if (cd := next(((di, dpd, db) for di, dpd, db in unmatched_d if di not in used_alt_d and (s_ny < 0 or abs(_ny(db, dh) - s_ny) <= 0.15)), None)) is not None:
            used_alt_d.add(cd[0])
            mismatches.append(UnitOrDateMismatch("date_mismatch", src_disp, cd[1].canonical_display(), f"译图日期与原文不一致（原文 {src_disp}，译图 {cd[1].canonical_display()}）", cd[2], sbox))
        elif (cp := next(((pi, dpd, db) for pi, (dpd, db, _) in enumerate(dst_part) if pi not in used_part and (s_ny < 0 or abs(_ny(db, dh) - s_ny) <= 0.15)), None)) is not None:
            used_part.add(cp[0])
            mismatches.append(UnitOrDateMismatch("date_mismatch", src_disp, cp[1].raw[:48], f"译图日期不完整或缺失日/月/年（原文 {src_disp}，译图 {cp[1].raw[:32]}）", cp[2], sbox))
        else:
            mismatches.append(UnitOrDateMismatch("date_mismatch", src_disp, "（缺失或已改动）", f"译图缺失或改动了原文日期「{src_disp}」", _prop_box(sbox, source_size, redrawn_size), sbox))
    for pi, (dpd, dbox, _) in enumerate(dst_part):
        if pi not in used_part and (occ := next((ob for _, ob in src_occ_rows if abs(_ny(ob, sh) - _ny(dbox, dh)) <= 0.18), None)) is not None:
            mismatches.append(UnitOrDateMismatch("date_mismatch", "（签发日期）", dpd.raw[:48], f"译图签发日期不完整，缺少月或日（译图 {dpd.raw[:32]}）", dbox, occ))
    # 公章压住的签发日期：原文常被印章盖得预读和本地识别都读不出，只能按译图核：
    # 签发日期抄成了本页别的字段的日期（译图比原文多一处同一日期），或只剩零散数字、没有完整日期
    src_rows_by_date = [(spd, rt) for rt, _ in src_rows for spd in parse_dates_from_text(rt) if spd.is_full()]
    for value, ibox in _issue_date_value_rows(redrawn_items, redrawn_size) if src_full else ():
        if any(m.box_px is not None and _ov4(ibox, m.box_px) >= 0.45 for m in mismatches):
            continue
        if pds := [pd for pd in parse_dates_from_text(value) if pd.is_full()]:
            dpd = pds[0]
            n_src, n_dst = sum(1 for spd, _ in src_full if spd.matches(dpd)), sum(1 for d, _, _ in dst_full if d.matches(dpd))
            if 0 < n_src < n_dst and not any(spd.matches(dpd) and _ISSUE_DATE_LABEL_RE.search(rt) for spd, rt in src_rows_by_date):
                disp = dpd.canonical_display()
                mismatches.append(UnitOrDateMismatch("date_mismatch", "（签发日期，原文被印章遮挡）", disp, f"译图签发日期 {disp} 与本页其它字段的日期相同（原文该日期只出现 {n_src} 处，译图 {n_dst} 处），疑似抄错，请对照原文核对签发日期", ibox, None))
        elif not parse_dates_from_text(value) and DIGITS_ONLY_RE.search(normalize_for_numbers(value)):
            shown = " ".join(DIGITS_ONLY_RE.findall(normalize_for_numbers(value)))[:24]
            mismatches.append(UnitOrDateMismatch("date_mismatch", "（签发日期，原文被印章遮挡）", shown, f"译图签发日期不完整（译图只印出「{shown}」），请对照原文核对年、月、日", ibox, None))
    return mismatches


def _issue_date_value_rows(items: Sequence[Any], img_size: tuple[int, int]) -> list[tuple[str, _Box4]]:
    """译图每个「签发日期 / Date of Issue」标签与其同一行右侧文字（印章常把标签和日期隔开成几个框）。"""
    img_w = max(1, img_size[0])
    flat = [it for it in items if not getattr(it, "is_watermark", False) and int(getattr(it, "rotation", 0)) % 180 == 0 and str(getattr(it, "text", "") or "").strip()]
    out: list[tuple[str, _Box4]] = []
    for it in flat:
        if (m := _ISSUE_DATE_LABEL_RE.search(txt := str(it.text))) is None:
            continue
        h, yc = max(4.0, float(it.box[3]) - float(it.box[1])), (float(it.box[1]) + float(it.box[3])) * 0.5
        right = sorted((o for o in flat if o is not it and abs((float(o.box[1]) + float(o.box[3])) * 0.5 - yc) <= 0.6 * h and float(it.box[2]) - h <= float(o.box[0]) <= float(it.box[2]) + 0.4 * img_w), key=lambda o: float(o.box[0]))
        boxes = [it.box, *(o.box for o in right)]
        out.append((" ".join([txt[m.end():], *(str(o.text) for o in right)]), (min(float(b[0]) for b in boxes), min(float(b[1]) for b in boxes), max(float(b[2]) for b in boxes), max(float(b[3]) for b in boxes))))
    return out
