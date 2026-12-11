"""复核译文手改短词的确定性 diff、源词定位与本任务 0 模型批量替换（Item 103 · B-01）。

设计原则：
- 100% 确定性（不调用任何大模型，零费用、零延迟）；
- 只识别「长句中替换了 1 处连续短词/术语」的改动，严格排除整句重译、多处分散改动、
  以及中文单字助词（的/了/和……）或拉丁虚词误判；
- 批量替换时自动跳过不可写行、保留原文行，并保护 PDF 段落重排的公式占位符。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from loguru import logger

from core.review_edit.store import CONFIRMED, KEEP_SOURCE

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9À-ÖØ-öø-ÿ_-]")
_LATIN_TERM_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-z0-9À-ÖØ-öø-ÿ'_-]{2,39}")
_PUNCT_ONLY_RE = re.compile(r"^[\W_0-9]+$", re.UNICODE)
_CLAUSE_PUNCT_RE = re.compile(r"[。！？.!?\n；;，,]")

_LATIN_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "are", "was", "were",
    "have", "has", "had", "not", "but", "into", "onto", "over", "under", "shall",
    "must", "will", "should", "can", "may", "les", "des", "une", "pour", "par",
    "dans", "sur", "avec", "est", "sont", "aux", "qui", "que", "du", "au", "de",
    "la", "le", "un", "et", "ou", "en", "ce", "cette", "ces", "son", "ses",
    "leur", "leurs", "être", "avoir", "plus", "moins", "sans", "sous", "entre",
})

_CJK_PARTICLES = frozenset(
    "的了和与在及或对将把被由从向于为以而并但且若如则之其所着过得地吗呢吧啊"
)

_MAX_FRAG_LEN = 32
_MAX_LATIN_WORDS = 4


@dataclass(frozen=True)
class TermDiff:
    """单处连续短词替换的确定性提取结果。"""

    old_frag: str
    new_frag: str
    prefix: str
    suffix: str


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def _is_word_char(ch: str) -> bool:
    return bool(_WORD_CHAR_RE.match(ch))


def _has_shared_internal_span(old_frag: str, new_frag: str) -> bool:
    """若替换片段内部仍有明显的相同片段，说明用户改了不连续的两处，不是单个术语替换。"""
    if _has_cjk(old_frag) and _has_cjk(new_frag):
        if len(old_frag) >= 4 and len(new_frag) >= 4:
            # 检查中间是否存在长度 >= 2 的公共子串（首尾公共已剥离，故要求两侧各至少留 1 字差异）
            for i in range(1, len(old_frag) - 2):
                chunk = old_frag[i : i + 2]
                idx = new_frag.find(chunk, 1, len(new_frag) - 1)
                if idx >= 1:
                    return True
        return False
    old_words = [w.lower() for w in re.findall(r"[A-Za-z0-9À-ÖØ-öø-ÿ_-]+", old_frag)]
    new_words = [w.lower() for w in re.findall(r"[A-Za-z0-9À-ÖØ-öø-ÿ_-]+", new_frag)]
    if len(old_words) >= 3 and len(new_words) >= 3:
        middle_old = set(old_words[1:-1])
        middle_new = set(new_words[1:-1])
        if any(len(w) >= 3 for w in (middle_old & middle_new)):
            return True
    return False


def extract_single_term_edit(before: str, after: str) -> TermDiff | None:
    """识别「句中仅替换了 1 处连续短词/术语」的编辑；否则返回 None。"""
    b = str(before or "").strip()
    a = str(after or "").strip()
    if not b or not a or b == a:
        return None

    min_len = min(len(b), len(a))
    prefix_len = 0
    while prefix_len < min_len and b[prefix_len] == a[prefix_len]:
        prefix_len += 1

    suffix_len = 0
    max_suffix = min_len - prefix_len
    while suffix_len < max_suffix and b[len(b) - 1 - suffix_len] == a[len(a) - 1 - suffix_len]:
        suffix_len += 1

    # 拉丁/字母数字按词边界回退与外扩，避免把 handrail -> guardrail 截成 hand -> guard。
    while prefix_len > 0 and _is_word_char(b[prefix_len - 1]) and (
        (prefix_len < len(b) - suffix_len and _is_word_char(b[prefix_len]))
        or (prefix_len < len(a) - suffix_len and _is_word_char(a[prefix_len]))
    ):
        prefix_len -= 1

    while suffix_len > 0 and _is_word_char(b[len(b) - suffix_len]) and (
        (len(b) - suffix_len > prefix_len and _is_word_char(b[len(b) - suffix_len - 1]))
        or (len(a) - suffix_len > prefix_len and _is_word_char(a[len(a) - suffix_len - 1]))
    ):
        suffix_len -= 1

    prefix = b[:prefix_len]
    suffix = b[len(b) - suffix_len :] if suffix_len else ""
    old_frag = b[prefix_len : len(b) - suffix_len].strip()
    new_frag = a[prefix_len : len(a) - suffix_len].strip()

    if not old_frag or not new_frag or old_frag.casefold() == new_frag.casefold():
        return None
    if _PUNCT_ONLY_RE.match(old_frag) or _PUNCT_ONLY_RE.match(new_frag):
        return None
    if _CLAUSE_PUNCT_RE.search(old_frag) or _CLAUSE_PUNCT_RE.search(new_frag):
        return None
    if len(old_frag) > _MAX_FRAG_LEN or len(new_frag) > _MAX_FRAG_LEN:
        return None

    # 排除中文单字助词 / 拉丁过短词或虚词
    old_cjk = _has_cjk(old_frag)
    new_cjk = _has_cjk(new_frag)
    if old_cjk or new_cjk:
        if len(old_frag) < 2 or len(new_frag) < 2:
            return None
        if all(ch in _CJK_PARTICLES for ch in old_frag):
            return None
    else:
        if len(old_frag) < 3 or len(new_frag) < 3:
            return None
        if old_frag.casefold() in _LATIN_STOPWORDS or new_frag.casefold() in _LATIN_STOPWORDS:
            return None
        if len(old_frag.split()) > _MAX_LATIN_WORDS or len(new_frag.split()) > _MAX_LATIN_WORDS:
            return None

    # 排除整句重译：必须有足够未改动上下文，且替换段不占整句主体
    unchanged_len = len(prefix.strip()) + len(suffix.strip())
    min_unchanged = 4 if (old_cjk or new_cjk) else 6
    if unchanged_len < min_unchanged:
        return None
    if len(old_frag) / max(1, len(b)) > 0.6 or len(new_frag) / max(1, len(a)) > 0.65:
        return None

    if _has_shared_internal_span(old_frag, new_frag):
        return None

    return TermDiff(old_frag=old_frag, new_frag=new_frag, prefix=prefix, suffix=suffix)


def _match_case(matched: str, replacement: str) -> str:
    if not matched or not replacement or _has_cjk(replacement):
        return replacement
    if matched.isupper() and len(matched) > 1:
        return replacement.upper()
    if matched[0].isupper() and replacement[0].islower():
        return replacement[0].upper() + replacement[1:]
    return replacement


def replace_fragment_in_text(text: str, old_frag: str, new_frag: str) -> tuple[str, int]:
    """在译文文本中确定性替换 old_frag -> new_frag（0 模型），返回 (新文本, 替换次数)。"""
    raw = str(text or "")
    old = str(old_frag or "").strip()
    new = str(new_frag or "").strip()
    if not raw or not old or not new or old == new:
        return raw, 0
    if _has_cjk(old):
        count = raw.count(old)
        return (raw.replace(old, new), count) if count else (raw, 0)
    pattern = re.compile(
        r"(?<![A-Za-z0-9À-ÖØ-öø-ÿ_-])" + re.escape(old) + r"(?![A-Za-z0-9À-ÖØ-öø-ÿ_-])",
        re.IGNORECASE,
    )
    count = 0

    def _sub(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return _match_case(match.group(0), new)

    replaced = pattern.sub(_sub, raw)
    return replaced, count


def _protected_tokens_intact(before: str, after: str, tokens: Sequence[str] | None) -> bool:
    if not tokens:
        return True
    for tok in tokens:
        t = str(tok or "").strip()
        if t and before.count(t) != after.count(t):
            return False
    return True


def _effective_row_text(row: Mapping[str, Any], pending_map: Mapping[str, str]) -> tuple[str, bool]:
    """返回 (当前显示译文, 是否应跳过批量替换)。"""
    if row.get("writable") is False:
        return "", True
    key = str(row.get("key") or "")
    applied = row.get("applied")
    value = pending_map.get(key, applied if applied is not None else None)
    confirmed = value == CONFIRMED
    current = row.get("translation") if value is None or confirmed else value
    kept = current == KEEP_SOURCE or ((value is None or confirmed) and bool(row.get("kept")))
    if kept or current == KEEP_SOURCE:
        return "", True
    return str(current or ""), False


def find_task_matches(
    files: Sequence[Mapping[str, Any]],
    edits: Mapping[str, Mapping[str, str]],
    old_frag: str,
    new_frag: str,
    *,
    exclude_file: str = "",
    exclude_key: str = "",
) -> list[dict[str, Any]]:
    """找出本任务其余可编辑条目中含有 old_frag 的条目，并生成 0 模型替换预览。"""
    matches: list[dict[str, Any]] = []
    for entry in files:
        fkey = str(entry.get("key") or "")
        pending_map = edits.get(fkey) or {}
        for row in entry.get("rows") or []:
            rkey = str(row.get("key") or "")
            if fkey == exclude_file and rkey == exclude_key:
                continue
            current, skip = _effective_row_text(row, pending_map)
            if skip or not current:
                continue
            replaced, count = replace_fragment_in_text(current, old_frag, new_frag)
            if count <= 0 or replaced == current:
                continue
            if not _protected_tokens_intact(current, replaced, row.get("protected_tokens")):
                continue
            matches.append({
                "file": fkey,
                "key": rkey,
                "source": str(row.get("source") or ""),
                "before": current,
                "after": replaced,
                "count": count,
            })
    return matches


def _extract_source_candidates(text: str, max_len: int) -> list[str]:
    cleaned = str(text or "").strip()
    if not cleaned:
        return []
    candidates: list[str] = []
    if _has_cjk(cleaned):
        for seg in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]{2,12}", cleaned):
            seg_len = len(seg)
            upper = min(seg_len, max_len, 8)
            for size in range(upper, 1, -1):
                for start in range(seg_len - size + 1):
                    gram = seg[start : start + size]
                    if gram[0] in _CJK_PARTICLES or gram[-1] in _CJK_PARTICLES:
                        continue
                    candidates.append(gram)
    else:
        for match in _LATIN_TERM_RE.finditer(cleaned):
            word = match.group(0).strip("-_'")
            if len(word) >= 3 and len(word) <= max_len and word.casefold() not in _LATIN_STOPWORDS:
                candidates.append(word)
    # 保持顺序去重
    seen: set[str] = set()
    unique: list[str] = []
    for cand in candidates:
        k = cand.casefold()
        if k not in seen:
            seen.add(k)
            unique.append(cand)
    return unique


def _lookup_tm_source(source: str, old_frag: str, lang_pair: str) -> str:
    if not source or not old_frag or not lang_pair:
        return ""
    try:
        from core import tm_manager

        tm_manager.init_db()
        rows = tm_manager.query_entries(lang_pair=lang_pair, keyword=old_frag, page=1, page_size=20)
        entries = rows.get("entries") if isinstance(rows, Mapping) else rows
        if not isinstance(entries, Sequence):
            return ""
        for item in entries:
            if not isinstance(item, Mapping):
                continue
            src = str(item.get("source_text") or "").strip()
            tgt = str(item.get("target_text") or "").strip()
            if src and tgt.casefold() == old_frag.casefold() and src.casefold() in source.casefold():
                return src
    except Exception as exc:  # noqa: BLE001 - 查不到记忆库不影响复核保存
        logger.debug(f"[复核短词识别] 查记忆库反查源词失败：{exc!r}")
    return ""


def locate_source_term(
    source: str,
    old_frag: str,
    other_sources: Sequence[str],
    *,
    max_len: int = 25,
    lang_pair: str = "",
) -> str:
    """确定性反推 old_frag 对应的原文短词；无法高置信定位时返回空串。"""
    src = str(source or "").strip()
    old = str(old_frag or "").strip()
    if not src or not old:
        return ""
    # 1. old_frag 本身出现在原文（例如专有名词/未翻译词）
    idx = src.casefold().find(old.casefold())
    if idx >= 0 and len(old) <= max_len:
        return src[idx : idx + len(old)]
    # 2. 记忆库里已有「某源词 -> old_frag」
    tm_hit = _lookup_tm_source(src, old, lang_pair)
    if tm_hit and len(tm_hit) <= max_len:
        return tm_hit
    # 3. 跨条目共现交集：本句原文与本任务其余含 old_frag 的条目原文共享的最长实词/词组
    if other_sources:
        candidates = _extract_source_candidates(src, max_len)
        folded_others = [str(s or "").casefold() for s in other_sources if str(s or "").strip()]
        if candidates and folded_others:
            min_hits = max(1, (len(folded_others) + 1) // 2)
            scored: list[tuple[int, int, str]] = []
            for cand in candidates:
                c_low = cand.casefold()
                hits = sum(1 for other in folded_others if c_low in other)
                if hits >= min_hits:
                    scored.append((hits, len(cand), cand))
            if scored:
                scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
                return scored[0][2]
    # 4. 短句整条直接对应
    if len(src) <= max_len:
        return src
    return ""


def build_term_hint(
    *,
    before: str,
    after: str,
    source: str,
    file_path: str,
    files: Sequence[Mapping[str, Any]],
    edits: Mapping[str, Mapping[str, str]],
    exclude_file: str,
    exclude_key: str,
    source_lang: str,
    target_lang: str,
    max_len: int = 25,
) -> dict[str, Any] | None:
    """在保存手改译文后生成非阻塞短词提示载荷；未命中单处短词替换返回 None。"""
    diff = extract_single_term_edit(before, after)
    if diff is None:
        return None
    from core.review_edit.ask_terms import default_scope
    from core.review_edit.memory import memory_pair

    matches = find_task_matches(
        files,
        edits,
        diff.old_frag,
        diff.new_frag,
        exclude_file=exclude_file,
        exclude_key=exclude_key,
    )
    pair = memory_pair(source, source_lang, target_lang) or ""
    source_frag = locate_source_term(
        source,
        diff.old_frag,
        [m["source"] for m in matches],
        max_len=max_len,
        lang_pair=pair,
    )
    scope = default_scope(file_path) if file_path else None
    if not matches and not source_frag and not pair:
        return None
    return {
        "old_frag": diff.old_frag,
        "new_frag": diff.new_frag,
        "source_frag": source_frag,
        "lang_pair": pair,
        "scope": scope or "",
        "other_count": len(matches),
        "other_matches": [
            {"file": m["file"], "key": m["key"], "after": m["after"]}
            for m in matches
        ],
    }
