"""译文是不是目标语言（R6.10 用，各格式通用）：中译法却译成英文这类明显的错。"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from decimal import Decimal, InvalidOperation
from itertools import takewhile
from typing import Any, NamedTuple

from loguru import logger

from core.language_registry import get_target_lang_display
from core.text_language import (
    FOREIGN,
    LATIN_TARGET_LANGS,
    TARGET,
    base_lang,
    classify_text_language,
    has_latin_words,
    latin_language_scores,
    target_script_pattern,
)
from core.user_rules.session import TOKEN_FORMAT, RuleSession

_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_WORD_RE = re.compile(r"[^\W\d_]{2,}")
# 格式标记的编号不是数量。汉字数字只放过这几个不表示数量的词，前后可能断成别的词（第一定位销、前进一步）的
# 不放过，有歧义的（统一、十分）不列。没放过的按数量处理，只会多标一条复核。
_NOT_A_QUANTITY = re.compile(
    r"⟦R?\d+⟧|</?g\d+>|<x\d+\s*/>|"
    r"唯一|(?<![第任每单某同统另逐前后])一(?:般|致(?!动)|定(?=要|会|能|不|的|程度|条件|范围)|旦|律)|零部?件"
)


def has_quantity(*texts: str) -> bool:
    """任何一段文字里有数字就算（各种数字写法、分数、上标、汉字数字），格式标记的编号不算。

    程序核对不了数字旁边的上下限、单位和数量级，所以带数字的错语句不自动重译（maple 2026-12-22）。
    """
    return any(
        char.isnumeric() or char in "两半俩"
        for text in texts for char in _NOT_A_QUANTITY.sub(" ", str(text or ""))
    )


# 不靠空格分词的文字（泰、老、藏、缅、高棉、中日韩）本来就和名称连写，不算粘连。
_NO_SPACE_SCRIPT = re.compile(
    "[\u0e00-\u0fff\u1000-\u11ff\u1780-\u17ff\u3005-\u3007\u3040-\u30ff\u3130-\u318f"
    "\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff\uff66-\uff9f\U00020000-\U0003ffff]"
)


def _joins(char: str) -> bool:
    return char == "_" or unicodedata.category(char)[0] in "LMN" and not _NO_SPACE_SCRIPT.match(char)


def _attached(text: str, fragment: str) -> Counter[tuple[str, str]]:
    """片段每一处左右两侧直接连着的字母、数字。阿拉伯文的单字母前缀也算，留给人工复核。"""
    found: Counter[tuple[str, str]] = Counter()
    for match in re.finditer(re.escape(fragment), text):
        for side, edge, rest in (
            ("left", fragment[0], reversed(text[:match.start()])), ("right", fragment[-1], text[match.end():]),
        ):
            run = "".join(takewhile(_joins, rest)) if edge in "⟦⟧" or _joins(edge) else ""
            if run:
                found[side, run] += 1
    return found


# Use only unambiguous character substitutions. NFKC would flatten 10⁻³ to
# subtraction, and case folding would equate megawatts with milliwatts.
_SYMBOLS = str.maketrans({
    "−": "-", "٪": "%", "٬": "'", "’": "'", "⋅": "×", "·": "×", "*": "×",
    "⁄": "/", "∕": "/", "∶": ":", "≤": "<=", "≥": ">=",
    " ": " ", " ": " ", " ": " ",
})
_MARK = re.compile(r"⟦[^⟧]*⟧|</?g\d+>|<x\d+\s*/>")
_NUMBER = re.compile(r"(?:\d+(?:[.,٫' ]\d+)*|[.,٫]\d+)(?:[eE][+-]?\d+)?")
_GROUPED = re.compile(r"\d{1,3}(?P<group>[.,' ])\d{3}(?:(?P=group)\d{3})*(?:[.,٫]\d+)?")
# A small, case-sensitive grammar. Unknown units and any gaps in the
# expression cause review instead of starting a new independent expression.
_UNIT = r"(?:[YZEPTGMkhdcmµμunpf]?(?:Wh|Hz|Pa|mol|cd|[mgsAKVWLJNΩFTCH])|ft|in|°C)"
# Preserve ISO-shaped codes literally, including unfamiliar currencies. Other
# symbols are rejected by the complete-tail check. Do not fold unit case.
_CURRENCY = r"(?:[A-Z]{3}|[$€£¥₹₩₽₺₫₪₱฿₦₴₡₲₵₸₭₮₨₼₾¢])"
_PREFIX = re.compile(rf"(?<![a-zA-Z])(?:{_CURRENCY}|{_UNIT}|(?i:max|min)\.?)\s*(?=[+±∓-]?\s*$)")
_MIXED = re.compile(r"(\d+) +(\d+)\s*/\s*(\d+)")
_VULGAR = re.compile("[¼½¾⅐-⅞]")
_OPERAND = re.compile(
    rf"(?P<factorial>!?)\s*(?P<scale>[%‰‱]?)\s*"
    rf"(?P<unit>{_CURRENCY}|{_UNIT}(?:/{_UNIT})*)?(?P<close>(?:\s*\))*)"
)
_LINK = re.compile(r"\s*(<=|>=|[×xX÷/+±∓=<>≠:–—~^-])\s*")
_BEFORE = re.compile(r"(?P<limit><=|>=|[=<>≠])?\s*(?P<open>(?:\(\s*)*)(?P<sign>[+±∓-]?)\s*")


def _retry_value(raw: str) -> Decimal:
    """Read a single value only when the separator roles are unambiguous."""
    mantissa, _, exponent = raw.lower().partition("e")
    separators = re.findall(r"[^0-9]", mantissa)
    if len(separators) > 1 or any(c in " '" for c in separators):
        grouped = _GROUPED.fullmatch(mantissa)
        if not grouped:
            raise InvalidOperation
        group = grouped["group"]
        if separators[-1] == group and len(mantissa.rsplit(group, 1)[1]) != 3:
            raise InvalidOperation
        mantissa = mantissa.replace(group, "")
    elif re.fullmatch(r"\d{1,3}[.,]\d{3}", mantissa) and int(mantissa[:-4]):
        # Without locale information 1,500 could be either 1500 or 1.5.
        raise InvalidOperation
    mantissa = mantissa.replace(",", ".").replace("٫", ".")
    return Decimal(mantissa + ("e" + exponent if exponent else ""))


class _Quantity(NamedTuple):
    operator: str
    limit: str
    opening: int
    sign: str
    prefix: str
    value: Decimal
    fraction: tuple[int, int] | None
    factorial: str
    scale: str
    unit: str
    closing: int


def _retry_tokens(text: str) -> list[_Quantity] | None:
    """Parse the entire numeric tail in order. Never skip an unknown gap."""
    text = _MARK.sub(" ", text)
    # Expand only vulgar fractions. Separating the whole part first prevents
    # NFKC from turning 1½ into 11/2. Never normalize superscripts here.
    text = _VULGAR.sub(lambda m: " " + unicodedata.normalize("NFKC", m[0]), text)
    if any(c.isnumeric() and not c.isdecimal() and not _CJK_RE.fullmatch(c) for c in text):
        return None
    text = "".join(
        str(unicodedata.decimal(c)) if c.isdecimal() else
        chr(ord(c) - 0xFEE0) if "！" <= c <= "～" else c
        for c in text
    ).translate(_SYMBOLS).strip()
    first = _NUMBER.search(text)
    if not first:
        return []
    # Only discard introductory prose. A symbol before the first value may
    # be a limit, sign, currency, or other meaningful part of the quantity.
    prefix = _PREFIX.search(text[:first.start()])
    prefix_text = prefix[0].strip() if prefix else ""
    head = text[:prefix.start() if prefix else first.start()]
    prose = re.match(r"[\w\s'’.,。]*", head)
    pos = prose.end() if prose else 0
    if pos and text[pos - 1] in ".,_":
        return None
    # Do not swallow a second qualifier as prose (USD $50, USD ≤50).
    if _PREFIX.search(head[:pos]) or (prefix and pos != len(head)):
        return None
    if prefix:
        pos = prefix.end()
    tokens: list[_Quantity] = []
    depth = 0
    while pos < len(text):
        operator = ""
        if tokens:
            link = _LINK.match(text, pos)
            if not link:
                return None
            operator = "×" if link[1] in ("x", "X") else link[1]
            pos = link.end()
        before = _BEFORE.match(text, pos)
        if not before:
            return None
        mixed = _MIXED.match(text, before.end())
        fraction = None
        if mixed:
            # A three-digit numerator could instead be a thousands group.
            if len(mixed[2]) >= 3 or len(mixed[3]) > 9:
                return None
            fraction = (int(mixed[2]), int(mixed[3]))
            if not 0 < fraction[0] < fraction[1]:
                return None
            value = Decimal(mixed[1])
            end = mixed.end()
        else:
            number = _NUMBER.match(text, before.end())
            if not number:
                return None
            if " " in number[0] and text[number.end():].lstrip().startswith("/"):
                return None
            value = _retry_value(number[0])
            end = number.end()
        after = _OPERAND.match(text, end)
        if not after:
            return None
        opening = before["open"].count("(")
        closing = after["close"].count(")")
        depth += opening - closing
        if depth < 0:
            return None
        tokens.append(_Quantity(
            operator, before["limit"] or "", opening, before["sign"],
            prefix_text if not tokens else "", value, fraction, after["factorial"],
            after["scale"], after["unit"] or "", closing,
        ))
        pos = after.end()
        if text[pos:] in (".", "。", "?"):
            break
    return tokens if depth == 0 else None


def retry_quantities_match(source: str, translation: str) -> bool:
    """Only accept complete, equal token lists. Two failed parses never match."""
    try:
        original = _retry_tokens(source)
        return original is not None and original == _retry_tokens(translation)
    except InvalidOperation:
        logger.debug("错语重译的数字分组或指数无法确认，保留初稿复核")
        return False


# Protect complete calculations, including unfamiliar notation. Never use the
# numeric parser to decide whether a span deserves protection.
_RETRY_MARK = re.compile(r"(⟦R?[0-9]+⟧|</?g\d+>|<x\d+\s*/>)")
_RETRY_PREFIX = re.compile(r"[A-Za-z]*[A-Z][A-Za-z]*|[a-z]{1,4}|gross|[µμΩ]\w*")
# A written qualifier can be separated from its number by prose or a line
# break. Preserve the complete tail from the first such word, on both sides.
_QUALIFIER = re.compile(
    r"(?<![A-Za-z])[A-Z]{2,}(?![A-Za-z])|"
    r"(?i:\b(?:minus|moins|plus|negative|négati(?:f|ve)|negativ|menos|meno|"
    r"minimum|maximum|at least|at most|less than|more than|au moins|au plus|"
    r"inférieur|supérieur|mindestens|höchstens|"
    r"(?:milli|micro|kilo|mega|méga|giga)?(?:watts?|volts?|amp[eè]res?|"
    r"joules?|grams?|grammes?|metres?|mètres?|meters?|litres?|liters?|hertz)|"
    r"dollars?|euros?|pounds?|livres?|yen|yuan|francs?|pesos?|rupees?)\b)|"
    r"负|負|正|零下|不超过|不低于|不少于|至多|至少|大于|小于|以上|以下|"
    r"美元|美金|港元|港币|人民币|欧元|日元|英镑|加元|澳元|元|千瓦|瓦特?|伏特?|安培|千克|公斤|毫米|厘米|米"
)
_QUANTITY_MARK = re.compile(r"⟦Q[0-9]+⟧")
_RETRY_TOKENS = re.compile(rf"⟦Q[0-9]+⟧|{_RETRY_MARK.pattern}")
_QUANTITY_HINT = "Copy every ⟦Qn⟧ placeholder exactly once, unchanged and in order. Do not add quantities."


def _quantity_start(part: str) -> int | None:
    first = next((i for i, c in enumerate(part) if c.isnumeric() and not _CJK_RE.match(c)), None)
    if first is None:
        return None
    # Walk back over signs, limits, country codes, currency and scale/unit
    # words. Keep ordinary introductory prose available for translation.
    start = first
    # A Latin unit can be joined directly to its Chinese label.
    head = _CJK_RE.sub(" ", part[:first])
    # Currency and unit codes can precede intervening prose (USD before tax 50).
    qualifier = _QUALIFIER.search(part, 0, first)
    if qualifier:
        start = qualifier.start()
        head = head[:start]
    for word in reversed(list(re.finditer(r"[^\W\d_]+|[\W_]+", head))):
        piece = word[0]
        if piece.isalpha():
            if (
                piece in {"de", "la", "le", "du", "is", "of", "cost", "the"}
                or not _RETRY_PREFIX.fullmatch(piece)
                or piece.istitle() and len(piece) > 4
            ):
                break
            start = word.start()
        else:
            symbols = piece.lstrip()
            if symbols:
                start = word.end() - len(symbols)
    return start


class QuantityRetryEngine:
    """Innermost one-item retry adapter, after user masks and inline styling.

    Reuse the user-rule mask format and restoration with a separate Q namespace
    so that neither user-rule nor file-format placeholders can be renumbered.
    """

    def __init__(self, engine: Any, on_send: Callable[[], None] | None = None):
        self.engine = engine
        self.on_send = on_send

    def _protect(self, text: str) -> tuple[str, list[str]]:
        clauses = re.split(r"([;；])", text)
        spans: list[str] = []
        for i in range(0, len(clauses), 2):
            # Ignore marker IDs when locating numbers, but leave marker
            # positions intact even if styling splits a unit or expression.
            plain = _RETRY_MARK.sub(lambda m: " " * len(m[0]), clauses[i])
            start = _quantity_start(plain)
            if start is None:
                continue
            parts = _RETRY_MARK.split(clauses[i][start:])
            for j in range(0, len(parts), 2):
                span = parts[j].strip()
                if not span:
                    continue
                if "⟦" in span or "⟧" in span:
                    return "", []
                spans.append(span)
                parts[j] = parts[j].replace(span, f"⟦Q{len(spans)}⟧", 1)
            clauses[i] = clauses[i][:start] + "".join(parts)
        return "".join(clauses), spans

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        (source,) = texts
        if "⟦Q" in source:
            return {}
        sent, spans = self._protect(source)
        if not sent:
            return {}
        if spans:
            prompt_parts = _RETRY_MARK.split(system_prompt)
            for i in range(0, len(prompt_parts), 2):
                for span in spans:
                    prompt_parts[i] = prompt_parts[i].replace(span, "…")
            system_prompt = "".join(prompt_parts)
            system_prompt += "\n" + _QUANTITY_HINT
        if self.on_send:
            self.on_send()
        answers = self.engine.translate_batch([sent], target_lang, system_prompt, source_lang=source_lang)
        value = (answers or {}).get(sent)
        if not isinstance(value, str):
            return {}
        if value.count("⟦Q") != len(spans):
            return {}
        if spans:
            expected = [m[0] for m in _RETRY_TOKENS.finditer(sent)]
            if [m[0] for m in _RETRY_TOKENS.finditer(value)] != expected:
                return {}
            # Never let prose turn a standalone amount into a word or ID.
            for marker in _QUANTITY_MARK.finditer(value):
                before = value[max(0, marker.start() - 1):marker.start()]
                after = value[marker.end():marker.end() + 1]
                if any(c.isalnum() or c == "_" for c in before + after):
                    return {}
            # Map both namespaces to the helper's positional tokens in one
            # pass. Existing format markers must reach their own layer intact.
            fragments: list[str] = []

            def positional(match: re.Match[str]) -> str:
                fragments.append(spans[int(match[1]) - 1] if match[1] else match[0])
                return TOKEN_FORMAT.format(len(fragments))

            numbered = re.sub(r"⟦Q([0-9]+)⟧|⟦R[0-9]+⟧", positional, value)
            value = RuleSession.unmask(numbered, fragments)
            if value is None:
                return {}
            # A copied Chinese sign or currency is not a verified translation
            # of that qualifier into another script. Keep it for human review.
            if not is_cjk_lang(target_lang) and any(_CJK_RE.search(span) for span in spans):
                return {}
            # Reject inserted amounts and qualifiers even next to intact
            # placeholders. Only a final sentence stop may be added.
            actual = self._protect(value)[1]
            if actual != spans and not (value.endswith(".") and self._protect(value[:-1])[1] == spans):
                return {}
        return {source: value}


def is_cjk_lang(lang: str) -> bool:
    return str(lang or "").lower().startswith(("zh", "ja", "ko"))


def wrong_target_language(source: str, translation: str, target_lang: str) -> bool:
    """译文明显不是目标语言：中译法译成了英文、中译英还夹着整句中文、译成中文却是一句西文。

    只认有把握的：和原文一样（编号、型号原样保留）的、只有数字和代号的、程序拿不准语种的都不算。
    """
    value = str(translation or "").strip()
    if not value or value == str(source or "").strip():
        return False
    if is_cjk_lang(target_lang):
        # 译成中文：译文里一个汉字都没有，却有成词的西文。
        return not _CJK_RE.search(value) and has_latin_words(value) and len(_WORD_RE.findall(value)) >= 2
    if _CJK_RE.search(value):
        # 译成西文：译文里还有汉字，而且汉字比西文词还多（整句没翻）。
        return len(_CJK_RE.findall(value)) >= 2 * max(1, len(_WORD_RE.findall(value)))
    if classify_text_language(value, target_lang) != FOREIGN or not has_latin_words(value):
        return False
    scores = latin_language_scores(value)
    code = str(target_lang or "").lower().split("-")[0].split("_")[0]
    target_score = scores.get(code, 0)
    other_best = max((score for lang, score in scores.items() if lang != code), default=0)
    return other_best >= 2 and other_best > target_score


# 只向有判定依据的目标语发请求。未收录的拉丁语种无法核实第二版的语言。
_SCORED_LANGUAGES = frozenset(latin_language_scores(""))


def obvious_wrong_sentence(source: str, translation: str, target_lang: str) -> bool:
    """比图纸判定更保守。跳过短码、品牌、混语及缺乏语言证据的片段。"""
    code = base_lang(target_lang)
    script = target_script_pattern(code)
    if script and re.search(script, translation):
        return False
    if not script and code not in _SCORED_LANGUAGES:
        return False
    if not wrong_target_language(source, translation, target_lang):
        return False
    if _CJK_RE.search(translation):
        # 汉字也可能是机构名。只认带句末标点和常见谓语的完整句。
        return (
            len(_CJK_RE.findall(translation)) >= 8
            and not has_latin_words(translation)
            and bool(re.search(r"(?:需要|必须|应当|不得|禁止|可以|请|已经|正在|将会).+[。！？!?]$", translation.strip()))
        )
    # 不把网址、路径或标识符拆成单词。名称里的 of the 等连接词不算句子证据。
    if re.search(r"[_/@\\]|[^\W\d_]\.[^\W\d_]", translation):
        return False
    # 只按空白分词，避免把 water-supply-and-drainage 等型号当成四个词。
    words = [word.strip(".,!?;:()") for word in translation.split()]
    words = [word for word in words if word.isalpha()]
    scores = latin_language_scores(translation)
    return (
        len(words) >= 4
        and sum(word.islower() and len(word) >= 4 for word in words) >= 2
        and not scores.get(code)
        and max(scores.values(), default=0) >= 4
    )


def retry_target_language(
    source: str,
    target_lang: str,
    *,
    translate: Callable[[str, str], str | None],
    validate: Callable[[str], bool],
    protected: Iterable[str] = (),
) -> str | None:
    """对已判错语的句子只问一次。translate(原文, 追加提示) 由各路负责请求与计数。

    protected 是送出前遮住的片段。带数字的句子、整句都被遮住的句子不发请求。
    只返回有目标语言证据且通过本路 validate 的新译文。返回 None 时调用方保留原译文、
    标复核并排除复用。停止、额度等异常由调用方按本路约定处理。
    """
    if has_quantity(source):
        return None
    fragments = {*protected, *re.findall(r"⟦[^⟧]*⟧", source)}
    prose = source
    for fragment in sorted(fragments, key=len, reverse=True):
        prose = prose.replace(fragment, " ")
    if not any(char.isalpha() for char in _MARK.sub(" ", prose)):
        return None
    language = get_target_lang_display(target_lang)
    hint = f"The previous answer was in the wrong language. Translate only into {language} ({target_lang})."
    value = (translate(source, hint) or "").strip()
    if not value or value.casefold() == source.strip().casefold():
        return None
    # 只放过原文里同一侧原有的连写（ACMEnet）。
    if has_quantity(value) or any(_attached(value, part) - _attached(source, part) for part in fragments if part):
        return None
    if classify_text_language(value, target_lang) != TARGET or not _WORD_RE.search(value):
        return None
    code = base_lang(target_lang)
    if code in LATIN_TARGET_LANGS and not latin_language_scores(value).get(code):
        return None
    return value if validate(value) else None
