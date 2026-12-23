"""Per-file automatic source-language preflight contracts.

The preflight is intentionally independent from document readers.  Excel,
Word and future inputs provide representative text candidates, while the
translation engine is supplied as a single ``request`` callback.  This keeps
the one-request-per-file rule testable and prevents the detector from reading
or sending an entire document.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from config import SUPPORTED_SOURCE_LANGS
from core.language_registry import resolve_language_code

AUTO_SOURCE_LANG = "auto"
UNKNOWN_SOURCE_LANG = "und"
MIXED_SOURCE_LANG = "mixed"

DEFAULT_MAX_SAMPLES = 12
DEFAULT_SAMPLE_MAX_CHARS = 240
DEFAULT_TOTAL_MAX_CHARS = 2400
# 第一次没认出语言时再问一次用的样本：句子多一些、挑最能看出语言的（#283）。
RETRY_MAX_SAMPLES = 40
RETRY_TOTAL_MAX_CHARS = 8000

_FORMULA_RE = re.compile(r"^\s*=")
_NUMBER_ONLY_RE = re.compile(r"^[\s\d\W_]+$", re.UNICODE)
_NUMBERING_ONLY_RE = re.compile(
    r"^\s*(?:\d+(?:[.．]\d+)*|[A-Za-z]|[IVXLCDM]+)[.)、．]\s*$",
    re.IGNORECASE,
)
_MARKDOWN_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)

LANGUAGE_PREFLIGHT_SYSTEM_PROMPT = (
    "Identify the actual source language(s) in the supplied document samples. "
    "Return JSON only in the form {\"source_langs\":[\"<ISO-639-1>\"]}. "
    "Return one code for a single language, or at most two codes ordered by "
    "estimated proportion for substantial bilingual content. Ignore isolated "
    "brand names, model numbers, units, abbreviations and short foreign terms. "
    "Use only ISO codes from the supported catalog; never return auto."
)


@dataclass(frozen=True)
class LanguagePreflightResult:
    """Result for exactly one file-level source-language preflight."""

    source_langs: tuple[str, ...] = ()
    candidates: tuple[str, ...] = ()
    requested: bool = False
    uncertain: bool = False
    error: str = ""
    #: 第一次没认出、换了更大的样本又问了一次（见 preflight_files）。
    retried: bool = False

    @property
    def primary_source_lang(self) -> str | None:
        return self.source_langs[0] if self.source_langs else None

    @property
    def request_count(self) -> int:
        if not self.requested:
            return 0
        return 2 if self.retried else 1

    def tm_lang_pairs(
        self,
        target_lang: str,
        *,
        custom_target_langs: Iterable[object] | None = None,
    ) -> tuple[str, ...]:
        """Return only real source-language TM pairs for this result."""
        from core.language_registry import build_lang_pair

        pairs: list[str] = []
        for source_lang in self.source_langs:
            try:
                pair = build_lang_pair(
                    target_lang,
                    source_lang=source_lang,
                )
            except ValueError:
                continue
            if pair not in pairs:
                pairs.append(pair)
        return tuple(pairs)

    def to_dict(self, target_lang: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source_langs": list(self.source_langs),
            "candidates": list(self.candidates),
            "requested": self.requested,
            "request_count": self.request_count,
            "uncertain": self.uncertain,
        }
        if self.retried:
            payload["retried"] = True
        if self.error:
            payload["error"] = self.error
        if target_lang:
            payload["tm_lang_pairs"] = list(self.tm_lang_pairs(target_lang))
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> LanguagePreflightResult:
        """``to_dict`` 的反向：「复核译文」写回时用任务当时记下的识别结果，不再识别一次。"""
        return cls(
            source_langs=tuple(str(code) for code in payload.get("source_langs") or ()),
            candidates=tuple(str(text) for text in payload.get("candidates") or ()),
            requested=bool(payload.get("requested")),
            uncertain=bool(payload.get("uncertain")),
            error=str(payload.get("error") or ""),
            retried=bool(payload.get("retried")),
        )


@dataclass(frozen=True)
class TranslationLanguageResult:
    """One translated item with the model-reported actual source language."""

    source_text: str
    translation: str
    source_lang: str = UNKNOWN_SOURCE_LANG
    target_lang: str = ""
    tm_eligible: bool = False

    def to_dict(self) -> dict[str, str | bool]:
        return {
            "source_text": self.source_text,
            "translation": self.translation,
            "source_lang": self.source_lang,
            "target_lang": self.target_lang,
            "tm_eligible": self.tm_eligible,
        }


def stable_sample_order(texts: Iterable[object]) -> list[str]:
    """把集合里的文字排成每次启动都一样的顺序，再从中取样。

    集合的顺序每次启动软件都不同，同一份文件每次问的样本也就不同。按摘要排仍是打散的，和以前一样
    随机取样；不按字面排，否则排在前面的全是「A1」「DN50」这类代号，会把中文文件认成英文。
    """
    return sorted(map(str, texts), key=lambda text: hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest())


def _normalize_candidate(text: object) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _is_representative_candidate(text: str) -> bool:
    if not text or _FORMULA_RE.match(text):
        return False
    if _NUMBER_ONLY_RE.fullmatch(text) or _NUMBERING_ONLY_RE.fullmatch(text):
        return False
    # A candidate must contain at least one letter or CJK/other-script
    # character.  This filters dates, dimensions, model numbers and
    # punctuation-only cells.  The ranges below cover, in order: Latin
    # (incl. extended), Greek/Cyrillic, Hebrew, Arabic (+ Supplement +
    # Extended-A), Devanagari..Sinhala, Thai+Lao, Myanmar, Hangul Jamo,
    # Ethiopic (+ Supplement), Khmer, Hiragana/Katakana, Hangul Compat
    # Jamo, CJK Unified Ideographs, Hangul Syllables.  Without these, a
    # whole-file source language of Arabic/Hebrew/Thai/Lao/Myanmar/Khmer/
    # Ethiopic/Korean never produces a candidate, "auto" detection never
    # fires a request, and the file falls back to the zh default untranslated.
    return bool(
        re.search(
            r"[A-Za-z\u00c0-\u024f\u0370-\u052f\u0590-\u05ff\u0600-\u06ff"
            r"\u0750-\u077f\u08a0-\u08ff\u0900-\u0dff\u0e00-\u0eff\u1000-\u109f"
            r"\u1100-\u11ff\u1200-\u139f\u1780-\u17ff\u3040-\u30ff\u3130-\u318f"
            r"\u3400-\u9fff\uac00-\ud7a3]",
            text,
        )
    )


def extract_preflight_candidates(
    texts: Iterable[object],
    *,
    max_samples: int = DEFAULT_MAX_SAMPLES,
    max_sample_chars: int = DEFAULT_SAMPLE_MAX_CHARS,
    max_total_chars: int = DEFAULT_TOTAL_MAX_CHARS,
) -> list[str]:
    """Select a bounded, de-duplicated sample without sending full input."""
    if max_samples <= 0 or max_sample_chars <= 0 or max_total_chars <= 0:
        return []

    candidates: list[str] = []
    seen: set[str] = set()
    total_chars = 0
    for raw in texts:
        candidate = _normalize_candidate(raw)
        if not _is_representative_candidate(candidate):
            continue
        key = candidate.casefold()
        if key in seen:
            continue
        remaining = max_total_chars - total_chars
        if remaining <= 0:
            break
        candidate = candidate[: min(max_sample_chars, remaining)]
        if not candidate:
            continue
        seen.add(key)
        candidates.append(candidate)
        total_chars += len(candidate)
        if len(candidates) >= max_samples:
            break
    return candidates


def build_preflight_prompt(
    candidates: Iterable[str],
    *,
    target_lang: str = "",
) -> tuple[str, str]:
    """Build a strict detector prompt and bounded JSON user payload."""
    sample_list = list(candidates)
    system = LANGUAGE_PREFLIGHT_SYSTEM_PROMPT
    user = json.dumps(
        {"target_lang": str(target_lang or "").strip(), "samples": sample_list},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return system, user


def _response_payload(raw_response: object) -> object:
    if isinstance(raw_response, (dict, list)):
        return raw_response
    text = str(raw_response or "").strip()
    fenced = _MARKDOWN_FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # A strict JSON response is required, but accepting a plain code list
        # makes a transient provider formatting error non-fatal and still keeps
        # invalid values out of TM.
        return [item.strip() for item in text.split(",") if item.strip()]


def parse_preflight_response(raw_response: object) -> tuple[tuple[str, ...], bool, str]:
    """Parse one/two actual source ISO codes from a model response.

    Returns ``(codes, uncertain, error)``. Unknown/mixed/und responses never
    become TM language codes; they produce an empty code tuple with
    ``uncertain=True``.
    """
    payload = _response_payload(raw_response)
    if isinstance(payload, Mapping):
        values = payload.get("source_langs")
        if values is None:
            values = payload.get("source_languages")
        if values is None:
            values = payload.get("languages")
    else:
        values = payload
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return (), True, "预检响应缺少 source_langs 数组。"

    aliases = dict(SUPPORTED_SOURCE_LANGS)
    codes: list[str] = []
    uncertain = False
    for value in values:
        candidate = str(value or "").strip().lower()
        if candidate in {AUTO_SOURCE_LANG, UNKNOWN_SOURCE_LANG, MIXED_SOURCE_LANG}:
            uncertain = True
            continue
        resolved = resolve_language_code(candidate, aliases)
        if resolved is None:
            uncertain = True
            continue
        resolved = str(resolved).strip().lower()
        if resolved not in SUPPORTED_SOURCE_LANGS.values():
            uncertain = True
            continue
        if resolved not in codes:
            if len(codes) >= 2:
                uncertain = True
                continue
            codes.append(resolved)
    if not codes:
        uncertain = True
    return tuple(codes[:2]), uncertain, "" if codes else "未能确定实际源语言。"


def parse_preflight_languages(raw_response: object) -> list[str]:
    """Compatibility helper returning only detected actual source codes."""
    codes, _uncertain, _error = parse_preflight_response(raw_response)
    return list(codes)


def normalize_translation_language_result(
    source_text: str,
    raw_item: object,
    *,
    target_lang: str | None = None,
    allowed_source_langs: Iterable[str] | None = None,
    manual_source_lang: str | None = None,
) -> TranslationLanguageResult:
    """Normalize a model item and gate TM eligibility on actual source_lang.

    Raises ``ValueError`` when the item's translation is missing or is
    itself a non-string container (dict/list) — a protocol violation the
    caller's batch retry/split fallback must handle, not something to
    silently swallow into "" or serialize with ``str()``.
    """
    source = str(source_text or "")
    if isinstance(raw_item, Mapping):
        translation = raw_item.get("translation")
        if translation is None:
            translation = raw_item.get("target_text")
        if translation is None:
            translation = raw_item.get("translated")
        reported_source = raw_item.get("source_lang")
    else:
        translation = raw_item
        reported_source = None

    # TASK_INSTRUCTION_WITH_SOURCE only ever specifies a string translation
    # inside the per-item object; null, or a translation field that is
    # itself a dict/list, is a protocol violation — not a value to
    # str()-serialize into the output and TM. Give one nested dict a second
    # chance (some providers double-wrap the field), then reject so the
    # caller's batch retry/split fallback runs instead of a cell ending up
    # with something like "{'translation': 'Valve'}".
    if isinstance(translation, Mapping):
        nested = translation.get("translation")
        if nested is None:
            nested = translation.get("target_text")
        if nested is None:
            nested = translation.get("translated")
        translation = nested
    if translation is None or isinstance(translation, (Mapping, list)):
        raise ValueError(
            f"响应解析失败：译文缺失或不是字符串（{type(translation).__name__}），违反协议约定"
        )

    candidate = str(reported_source or "").strip().lower()
    resolved = resolve_language_code(candidate, dict(SUPPORTED_SOURCE_LANGS)) if candidate else None
    actual_source = str(resolved or "").strip().lower()
    if actual_source not in {str(code).lower() for code in SUPPORTED_SOURCE_LANGS.values()}:
        actual_source = UNKNOWN_SOURCE_LANG

    eligible = actual_source not in {UNKNOWN_SOURCE_LANG, AUTO_SOURCE_LANG, MIXED_SOURCE_LANG}
    if allowed_source_langs is not None:
        allowed = {str(item or "").strip().lower() for item in allowed_source_langs}
        eligible = eligible and actual_source in allowed
    if manual_source_lang:
        eligible = eligible and actual_source == str(manual_source_lang).strip().lower()

    return TranslationLanguageResult(
        source_text=source,
        translation=str(translation),
        source_lang=actual_source,
        target_lang=str(target_lang or "").strip(),
        tm_eligible=eligible,
    )


_LANGUAGE_EVIDENCE_RE = re.compile(
    r"[\u3041-\u309f\u30a1-\u30ff\uac00-\ud7a3]"  # 假名、谚文：一眼看出是日文、韩文
)


def _evidence_score(text: str) -> tuple[int, int, int]:
    """越能看出是哪门语言的句子越靠前：带假名/谚文的、字母多的、长的。"""
    letters = sum(1 for char in text if char.isalpha())
    return (1 if _LANGUAGE_EVIDENCE_RE.search(text) else 0, min(letters, 200), len(text))


def extract_retry_candidates(texts: Iterable[object], first: Iterable[str]) -> list[str]:
    """第二次问用的样本：更大，先挑第一次没用过、最能看出语言的句子。

    整份文件可用的句子不多时，第一次用过的也补进来，凑够数再问。
    """
    used = {str(text).casefold() for text in first}
    pool: list[str] = []
    seen: set[str] = set()
    for raw in texts:
        candidate = _normalize_candidate(raw)
        key = candidate.casefold()
        if key in seen or not _is_representative_candidate(candidate):
            continue
        seen.add(key)
        pool.append(candidate)
    pool.sort(key=lambda text: (text.casefold() not in used, _evidence_score(text)), reverse=True)
    return extract_preflight_candidates(
        pool,
        max_samples=RETRY_MAX_SAMPLES,
        max_total_chars=RETRY_TOTAL_MAX_CHARS,
    )


def _ask(candidates, ask) -> tuple[tuple[str, ...], bool, str]:
    try:
        return parse_preflight_response(ask(candidates))
    except Exception as exc:  # noqa: BLE001 - a failed detector must not fail translation
        return (), True, f"预检请求失败：{exc}"


def _preflight_one(texts: Iterable[object], ask, *, retry: bool = True) -> LanguagePreflightResult:
    """一个文件：先用常规样本问一次；没认出（含请求失败）时换更大的样本再问一次。

    两次都没认出才交给「原文语言未知」的兜底（#283）。一句能判断语言的话都挑不出
    （全是数字、编号）时不发请求。
    """
    texts = list(texts)
    candidates = tuple(extract_preflight_candidates(texts))
    if not candidates:
        return LanguagePreflightResult(candidates=())
    source_langs, uncertain, error = _ask(candidates, ask)
    if source_langs or not retry:
        return LanguagePreflightResult(
            source_langs=source_langs,
            candidates=candidates,
            requested=True,
            uncertain=uncertain,
            error=error,
        )
    retry_candidates = tuple(extract_retry_candidates(texts, candidates))
    retry_langs, retry_uncertain, retry_error = _ask(retry_candidates, ask)
    return LanguagePreflightResult(
        source_langs=retry_langs,
        candidates=retry_candidates,
        requested=True,
        uncertain=retry_uncertain,
        error=retry_error,
        retried=True,
    )


def preflight_file_source_languages(
    texts: Iterable[object],
    *,
    target_lang: str,
    request: Callable[[str, str], object],
) -> LanguagePreflightResult:
    """One file: one request, plus one larger retry only when the first finds no language."""

    def ask(candidates):
        system, user = build_preflight_prompt(candidates, target_lang=target_lang)
        return request(system, user)

    return _preflight_one(texts, ask)


# Names used by the API layer and older Phase 1 fixtures.  Keeping these thin
# wrappers makes the request-count and candidate bounds semantics identical.
extract_language_probe_texts = extract_preflight_candidates


def build_language_preflight_prompt(
    candidates: Iterable[str],
    *,
    target_lang: str = "",
) -> str:
    """Return the bounded user JSON payload for ``engine.chat`` callers."""
    _system, user = build_preflight_prompt(candidates, target_lang=target_lang)
    return user


def preflight_files(
    files: Mapping[str, Iterable[object]],
    detector: Callable[[list[str], str], object],
    *,
    target_lang: str,
    retry: bool = True,
) -> dict[str, LanguagePreflightResult]:
    """Detect each file with ``detector(samples, target_lang)``.

    One request per file; a file whose first answer names no language (or whose
    request fails) is asked once more with a larger sample. ``retry=False``
    keeps it to exactly one request (the post-failure diagnosis probe).
    """
    return {
        str(file_id): _preflight_one(
            texts,
            lambda candidates: detector(list(candidates), target_lang),
            retry=retry,
        )
        for file_id, texts in files.items()
    }
