"""记忆库相似句当参考例子（细则第十一节 Q8，内部开关 ``tm_fuzzy_examples``，默认关）。

记忆库原来只在整句相同或词条命中时起作用。这里给记忆库加一个相似检索：翻每批之前，给批里每句找
记忆库里最相似的一两条旧译文（整句不同、但字面很接近：改了日期、数量、名称或一两个词），当「参考例子」
随批附上，用户改过的（手动维护）优先。只作参考，不直接套用：模型照本句原文翻，只借用法和说法。

检索办法故意简单：字符二元组倒排找候选，再用逐字比对（``difflib``）算相似度，过阈值的才用。
阈值、每句几条、每批几条都是参数（环境变量，给尺子调参用）。

这是一个实验（maple 2026-12-05「先测试看看效果」）：开关关着时这个模块不会被用到，输出逐字节不变。
"""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from loguru import logger

#: 相似度（0–1，逐字比对）不低于这个值才当参考。
DEFAULT_MIN_SIMILARITY = 0.6
#: 每句最多附几条参考。
DEFAULT_PER_TEXT = 2
#: 每批最多附几条参考（批大时只给最相似的）。
DEFAULT_PER_BATCH = 12
#: 太短的句子不找参考（短的走词条），太长的不比（比对慢、也很少有用）。
MIN_SOURCE_CHARS = 8
MAX_SOURCE_CHARS = 400
#: 读进内存的记忆库行数上限（实验用；超过时只读最近更新的）。
MAX_ROWS = 200_000
#: 一个二元组在这么多行里都出现时不拿它找候选（「的」「。」这类），只在复核相似度时算。
_COMMON_GRAM_ROWS = 2_000
_CANDIDATES = 24
_EXAMPLE_CHARS = 220

_TAG_RE = re.compile(r"</?g\d+>|⟦\d+⟧")
_SPACE_RE = re.compile(r"\s+")

MIN_SIMILARITY_ENV = "TRANSLATOR_TM_FUZZY_MIN"
PER_TEXT_ENV = "TRANSLATOR_TM_FUZZY_PER_TEXT"
PER_BATCH_ENV = "TRANSLATOR_TM_FUZZY_PER_BATCH"


def _env_number(name: str, default: float, low: float, high: float) -> float:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return min(high, max(low, value))


def min_similarity() -> float:
    return _env_number(MIN_SIMILARITY_ENV, DEFAULT_MIN_SIMILARITY, 0.3, 0.99)


def per_text() -> int:
    return int(_env_number(PER_TEXT_ENV, DEFAULT_PER_TEXT, 1, 5))


def per_batch() -> int:
    return int(_env_number(PER_BATCH_ENV, DEFAULT_PER_BATCH, 1, 40))


def normalize(text: object) -> str:
    """比对用的写法：去掉段内格式标记、合并空白、拉丁字母小写。"""
    value = _TAG_RE.sub("", str(text or ""))
    return _SPACE_RE.sub(" ", value).strip().casefold()


def _grams(text: str) -> set[str]:
    return {text[i : i + 2] for i in range(len(text) - 1)}


def similarity(a: str, b: str) -> float:
    """两句（已 :func:`normalize`）逐字比对的相似度。"""
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


@dataclass(frozen=True)
class FuzzyRow:
    source: str
    target: str
    lang_pair: str
    manual: bool  # 手动维护（用户录入、导入、在「复核译文」里改过的）
    key: str  # normalize(source)


@dataclass(frozen=True)
class FuzzyExample:
    text: str  # 本批里的哪一句（原样）
    row: FuzzyRow
    score: float


class FuzzyMemory:
    """一个任务用到的几个语言对里，可以当参考的整句译文和它们的二元组倒排。"""

    def __init__(self, rows: Iterable[FuzzyRow]) -> None:
        self.rows: list[FuzzyRow] = []
        self._by_gram: dict[str, list[int]] = defaultdict(list)
        self._by_key: dict[str, list[int]] = defaultdict(list)
        for row in rows:
            if not (MIN_SOURCE_CHARS <= len(row.key) <= MAX_SOURCE_CHARS):
                continue
            index = len(self.rows)
            self.rows.append(row)
            self._by_key[row.key].append(index)
            for gram in _grams(row.key):
                self._by_gram[gram].append(index)

    def __len__(self) -> int:
        return len(self.rows)

    @classmethod
    def load(cls, lang_pairs: Iterable[str]) -> FuzzyMemory:
        """从记忆库读这些语言对里的整句译文。读不了时返回空的（不影响翻译）。"""
        pairs = sorted({str(p) for p in lang_pairs if p})
        if not pairs:
            return cls(())
        from core import tm_manager

        try:
            tm_manager.init_db()
            marks = ",".join("?" for _ in pairs)
            with tm_manager._get_conn() as conn:  # noqa: SLF001 - 同一个库，只读
                raw = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT source_text, target_text, lang_pair, word_type, pinned, usage, note FROM tm_entries NOT INDEXED "
                        f"WHERE lang_pair IN ({marks}) AND length(source_text) >= ? AND length(source_text) <= ? "
                        "ORDER BY updated_at DESC, id ASC LIMIT ?",
                        (*pairs, MIN_SOURCE_CHARS, MAX_SOURCE_CHARS, MAX_ROWS),
                    )
                ]
        except Exception as exc:  # noqa: BLE001 - 参考例子读不出来不能让翻译失败
            logger.warning(f"记忆库相似句读取失败，本次不附参考例子：{exc!r}")
            return cls(())
        rows = []
        for record in raw:
            source = str(record.get("source_text") or "").strip()
            target = str(record.get("target_text") or "").strip()
            if not source or not target or source == target:
                continue
            # 写了备注（只在某种场景这么译）的不拿来当通用例子。
            if str(record.get("note") or "").strip():
                continue
            manual = tm_manager.entry_origin(record) == tm_manager.ORIGIN_MANUAL
            rows.append(FuzzyRow(source, target, str(record.get("lang_pair") or ""), manual, normalize(source)))
        return cls(rows)

    def find(self, text: str, pairs: Iterable[str], *, limit: int, threshold: float) -> list[tuple[FuzzyRow, float]]:
        """``text`` 最相似的几条（同一语言对、整句不同、相似度过阈值），用户改过的排在前面。"""
        key = normalize(text)
        if len(key) < MIN_SOURCE_CHARS or not self.rows:
            return []
        wanted = set(pairs)
        grams = _grams(key)
        counts: Counter[int] = Counter()
        for gram in grams:
            postings = self._by_gram.get(gram)
            if not postings or len(postings) > _COMMON_GRAM_ROWS:
                continue
            counts.update(postings)
        if not counts:
            return []
        # 二元组的戴斯系数先粗筛，再逐字比对。
        scored: list[tuple[float, int]] = []
        for index, shared in counts.items():
            row = self.rows[index]
            if wanted and row.lang_pair not in wanted:
                continue
            if row.key == key:
                continue  # 整句相同由原来的整句复用处理
            dice = 2 * shared / (len(grams) + max(1, len(row.key) - 1))
            if dice >= threshold * 0.6:
                scored.append((dice, index))
        scored.sort(reverse=True)
        found: list[tuple[FuzzyRow, float]] = []
        seen_sources: set[str] = set()
        for _dice, index in scored[:_CANDIDATES]:
            row = self.rows[index]
            score = similarity(key, row.key)
            if score >= threshold and row.key not in seen_sources:
                seen_sources.add(row.key)
                found.append((row, score))
        found.sort(key=lambda item: (not item[0].manual, -item[1]))
        return found[:limit]


def pick_examples(
    memory: FuzzyMemory,
    texts: Sequence[str],
    pairs_of: Mapping[str, Iterable[str]],
    *,
    threshold: float | None = None,
    limit_text: int | None = None,
    limit_batch: int | None = None,
) -> list[FuzzyExample]:
    """给一批原文挑参考例子：每句最多 ``limit_text`` 条，整批最多 ``limit_batch`` 条（相似度高的、用户改过的优先）。"""
    threshold = min_similarity() if threshold is None else threshold
    limit_text = per_text() if limit_text is None else limit_text
    limit_batch = per_batch() if limit_batch is None else limit_batch
    picked: list[FuzzyExample] = []
    used: set[tuple[str, str]] = set()
    for text in texts:
        for row, score in memory.find(text, pairs_of.get(text, ()), limit=limit_text, threshold=threshold):
            mark = (row.key, row.target)
            if mark in used:
                continue
            used.add(mark)
            picked.append(FuzzyExample(text, row, score))
    if len(picked) > limit_batch:
        best = sorted(picked, key=lambda ex: (not ex.row.manual, -ex.score))[:limit_batch]
        keep = {id(ex) for ex in best}
        picked = [ex for ex in picked if id(ex) in keep]
    return picked


def _clip(text: str) -> str:
    value = _SPACE_RE.sub(" ", str(text or "")).strip()
    return value if len(value) <= _EXAMPLE_CHARS else value[: _EXAMPLE_CHARS - 1] + "…"


def build_block(examples: Sequence[FuzzyExample]) -> str:
    """随批附上的一段。不写「第几条」：批会被拆开重发，编号对不上；模型自己看哪句和哪条像。"""
    if not examples:
        return ""
    lines = [
        "【记忆库里的相似译文（仅供参考）】下面是以前翻过的、和本批某些句子相似但不相同的原文和译文。"
        "可以参考其中的用词和说法；原文不同的地方（数字、日期、名称、用词）一律按本批原文翻译，不要照抄；"
        "和本批原文意思不一样时忽略这条。标「用户改过」的是用户亲自核定的译文，用词优先参考。"
    ]
    for example in examples:
        flag = "（用户改过）" if example.row.manual else ""
        lines.append(f"- 原文：{_clip(example.row.source)}\n  译文{flag}：{_clip(example.row.target)}")
    return "\n".join(lines)


class FuzzyExampleEngine:
    """包住翻译引擎：每个请求附上本请求里各句的相似旧译文。放在记忆库词条包装的里面，拆批重发时按实际发的句子重挑。"""

    _delegates_capabilities = True

    def __init__(self, inner, memory: FuzzyMemory, pairs_of: Mapping[str, Iterable[str]], stats: dict | None = None):
        self.inner = inner
        self.memory = memory
        self._pairs_of = {text: tuple(pairs) for text, pairs in pairs_of.items()}
        self._pairs_by_key = {normalize(text): pairs for text, pairs in self._pairs_of.items()}
        self.stats = stats if stats is not None else {"requests": 0, "with_examples": 0, "examples": 0, "manual": 0}

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def _pairs(self, text: str) -> tuple[str, ...]:
        return self._pairs_of.get(text) or self._pairs_by_key.get(normalize(text), ())

    def _prompt(self, texts: Sequence[str], system_prompt: str) -> str:
        from core.prompt_cache import append_batch_block

        self.stats["requests"] += 1
        pairs_of = {text: self._pairs(text) for text in texts}
        examples = pick_examples(self.memory, list(texts), pairs_of)
        if not examples:
            return system_prompt
        self.stats["with_examples"] += 1
        self.stats["examples"] += len(examples)
        self.stats["manual"] += sum(1 for ex in examples if ex.row.manual)
        return append_batch_block(system_prompt, build_block(examples))

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return self.inner.translate_batch(texts, target_lang, self._prompt(texts, system_prompt), source_lang=source_lang)

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        return self.inner.translate_batch_with_sources(
            texts, target_lang, self._prompt(texts, system_prompt), source_lang=source_lang
        )
