"""PDF 图像重绘路线的确定性数字、单位与自造句把关（仅作用于图像重绘路线）。

解决两类问题：
1. 预翻译阶段（core/pdf_page_text_list.py）：
   - 双向核对原文与译文的数字（缺失、改位如 7027185045→702718504 / 22735→22738、凭空编造如 2616100006）；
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
from collections.abc import Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from core.formats.pdf.pdf_vector.common import _ARABIC_DIGITS, normalize_dates
from core.residual_classifier import missing_number_tokens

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


def normalize_for_numbers(text: str) -> str:
    """将全角/阿拉伯-印度数字与常见日期写法规整为便于比对的形式。"""
    normalized = unicodedata.normalize("NFKC", str(text or "")).translate(_ARABIC_DIGITS)
    normalized = _SPACED_DATE_SEP_RE.sub(r"\1", normalized)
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
    """消去仅因空格/连字符合并或拆分导致的假差异（如 `+966 565659839` vs `+966565659839`、`4.010` vs `4.0 10`）。"""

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
    """保留小数点语义的严格数字键：把千分位逗号（如 1,955.810 → 1955.810）归并，但绝不把 22.735 当成 22735。"""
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
    """补抓被 residual_classifier 当成欧洲千分位互相抵消的整数↔小数差异（如 22735 vs 22.735）。"""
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


def compare_numbers(
    source_text: str,
    target_text: str,
    *,
    page_level: bool = False,
) -> tuple[list[str], list[str]]:
    """双向比对原文与译文数字，返回 ``(missing_from_target, invented_in_target)``。

    - ``page_level=False``（单行预翻译把关）：任何原文数字丢失都拦截；译文凭空多出数字也拦截
      （原文含英文/法文/阿文数词时放行对应的合理整数转写，但多出小数或与原文数不符的长串数字仍拦截）。
    - ``page_level=True``（全页重绘 OCR 核对）：跳过孤立 1 位整数以防表格线/序号误报，
      对所有 >=2 位数字与小数严格双向把关（7027185045 vs 702718504、22735 vs 22738、2616100006 等必抓）。
    """
    src = normalize_for_numbers(source_text)
    dst = normalize_for_numbers(target_text)
    missing = missing_number_tokens(src, dst)
    extra = missing_number_tokens(dst, src)
    missing, extra = _append_strict_decimal_int_diffs(missing, extra, src, dst)
    missing, extra = _reconcile_concatenated_tokens(missing, extra, src, dst, page_level=page_level)
    missing, extra = _reconcile_comma_list_spacing(missing, extra, src, dst)

    if not page_level:
        # 译文侧凭空多出数字：忽略无缺失时的孤立 1 位整数（如「单一股东」译成「1人公司」或测试替身「译文1-…」），
        # 所有 >=2 位数字和小数（含 702718504、22738、2616100006 等）一律严格拦截。
        extra = _filter_page_significant_numbers(extra, min_digits=2)
        if not missing and extra and _SPELLED_NUMBER_RE.search(source_text):
            # 原文用词写数（如 "One Thousand Nine Hundred Fifty-Five" 或 "first floor"）且未丢任何原文数字时，
            # 放行 4 位以内的整数转写，仍拦截小数和 >=5 位编造编号（如 2616100006）。
            extra = [
                tok
                for tok in extra
                if _is_decimal_token(tok) or len(_digits_only(tok)) >= 5
            ]
        return missing, extra

    missing_sig = _filter_page_significant_numbers(missing, min_digits=2)
    extra_sig = _filter_page_significant_numbers(extra, min_digits=2)
    # 全页重绘 OCR 核对按「去重集合」比对：同一个原文数字在页中出现多次（如发票总价 1,955.810
    # 或数量 27 在表内表外各出现一次），即便扫描预读漏框了一次、重绘页画出了两次，也不算编造；
    # 用 strict_num_key 区分小数与整数（22.735 ≠ 22735），确保 22735→22738、7027185045→702718504 等必抓。
    src_keys = _strict_num_key_set(src)
    dst_keys = _strict_num_key_set(dst)
    missing_sig = [tok for tok in dict.fromkeys(missing_sig) if strict_num_key(tok) not in dst_keys]
    extra_sig = [tok for tok in dict.fromkeys(extra_sig) if strict_num_key(tok) not in src_keys]
    if not missing_sig and extra_sig and _SPELLED_NUMBER_RE.search(source_text):
        extra_sig = [
            tok
            for tok in extra_sig
            if _is_decimal_token(tok) or len(_digits_only(tok)) >= 5
        ]
    return missing_sig, extra_sig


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
# 单字母 t 仅在紧跟数字且后不接字母/数字时视作吨，避免普通字母或编号（如 2616101857T3）误判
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
            # 窄表格单元格常见换行拆写：前一行末尾是数值（如 "22735" 或 "22.735"），下一行是独立单位（如 "KG" 或 "طن"）
            trailing = _TRAILING_NUM_LINE_RE.search(line)
            if trailing:
                nxt = norm_lines[idx + 1]
                if STANDALONE_TON_LINE_RE.match(nxt):
                    found.append((_canonical_unit_number(trailing.group(1)), "ton"))
                elif STANDALONE_KG_LINE_RE.match(nxt):
                    found.append((_canonical_unit_number(trailing.group(1)), "kg"))
    return found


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
    """全页重量单位错换检查：即使同一页既有「22.735 吨」又有「22735 KG」，或源页 `طن` 被水印遮挡漏检，
    仍精准抓出 22.735 吨→公斤。"""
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

        # 数值同时改错 1 位且单位错换（如 22.735 吨 → 22.731 公斤）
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
    # 1) 同一个数值在译图中同时被标成「吨」和「公斤/kg」（例如一处 22.735 吨/طن、另一处误译成 22.735 公斤）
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

    # 2) 1000 倍吨↔公斤换算矛盾：同页既有「22.735 公斤」又有「22735 KG」（或 1 位错写如 22738 KG），
    #    且原文并未明确把 22.735 标成公斤/kg（至少 3 位有效数字，避免 0.5 kg 与 500 kg 正常清单误报）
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
        # 2b) 原文水印遮挡导致 KG/طن 单位均未被 OCR 读出，但原文同时存在 1000 倍整数与对应小数（如 22735 与 22.735）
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
    #    译图却丢失全部吨单位、反而出现了源页未标公斤的小数公斤值（如 22.735 公斤）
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

    # 2) 长定稿句在译图中被错误重复绘制（如「兹证明本发票所列货物原产于科威特。」原页 1 次、译图出现 2 次）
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

    # 2b) 原产地/证明类声明被换词重复绘制（如底部已有「兹证明本发票所载货物原产于科威特」，
    # 图像模型又在页中凭空加了一句「特此证明：上述货物在科威特境内生产。」）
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
        missing, extra = compare_numbers(source, target, page_level=False)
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
    missing, extra = compare_numbers(ocr_text, vision_text, page_level=True)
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
    translation_pairs: list[tuple[str, str]] = field(default_factory=list)
    source_boxes: list[dict[str, Any]] = field(default_factory=list)
    source_box_page_size: tuple[float, float] = (0.0, 0.0)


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

    至少 4 位数字才参与近似匹配，避免 3 位区号（如科威特 965 vs 沙特 966）误判为改位错数。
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
    """预读退回本地 OCR 时，过滤掉低把握 2–3 位短噪点（如 `127`），避免反馈喂给图像模型画进译图。"""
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
    # 重绘页认出 58 行）：此时多出的数字里混有原本就印在原页上的真实数字（如 22.735、22735、27），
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
