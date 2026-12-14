"""PDF 译成中日韩文后，译文行里夹着没翻的原文虚词（「UNE 大 部分 DE SE 课程 EST 插座」）。

原位替换把两端对齐、一个词一截存的行拆成一个词一条去翻时（rtcm-bee 第 2 页，12-07），「une」「de」「se」「est」
这类短词被当成代号原样留着，旁边的实词各翻各的；整句看不出没翻（不是成句的原文行原样留着），数字也没少，
以前的逐页检查（core/pdf_babeldoc_check.check_pages）都过了。

查法：译文页上同一行（中心高度差不到半个字高）既有中日韩文字、又有拉丁字母的词时，把挨着的拉丁词连成一串；
一串里全是法文、英文虚词（冠词、介词、系词，原文里也有）的，这几个词就是夹在译文里没翻的。机构名、术语里也会带
虚词（「Régie des eaux」「Banque de France」），但那一串里有别的词，不算。一页有 3 个以上才算有毛病。
和逐条检查里「译文照抄原文的词」（core.translation_filter._untranslated_source_words）是同一件事。
"""
from __future__ import annotations

import re

#: 一页夹着这么多个没翻的虚词才算毛病
LEFTOVER_MIN = 3

#: 法文、英文虚词：中文译文里不会特意留着它们，只在名字里出现
FUNCTION_WORDS = frozenset({
    # 法文
    "le", "la", "les", "l", "un", "une", "des", "du", "de", "d", "au", "aux", "à", "a", "et", "ou", "en", "dans",
    "par", "pour", "sur", "avec", "sans", "sous", "chez", "est", "sont", "se", "ce", "ces", "cet", "cette",
    "qui", "que", "qu", "il", "ils", "elle", "elles", "on", "ne", "pas", "son", "sa", "ses", "leur", "leurs",
    "nous", "vous", "y", "été", "être", "ont",
    # 英文
    "the", "an", "of", "and", "or", "to", "in", "for", "with", "by", "is", "are", "was", "were", "be", "been",
    "this", "that", "these", "those", "it", "its", "as", "at", "from", "which",
})

_CJK = re.compile(r"[぀-ヿ㐀-鿿豈-﫿가-힯]")
_LATIN = re.compile(r"^[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’-]*$")
_WORD = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+")


def _rows(words: list[tuple]) -> list[list[tuple]]:
    """``page.get_text("words")`` 的词按行分好（中心高度差不到半个字高算同一行），每行从左到右。"""
    rows: list[list[tuple]] = []
    for word in sorted(words, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
        middle, height = (word[1] + word[3]) / 2, max(word[3] - word[1], 1.0)
        for row in rows:
            first = row[0]
            if abs((first[1] + first[3]) / 2 - middle) <= 0.5 * min(height, max(first[3] - first[1], 1.0)):
                row.append(word)
                break
        else:
            rows.append([word])
    return [sorted(row, key=lambda w: w[0]) for row in rows]


def leftover_function_words(source_text: str, words: list[tuple]) -> list[str]:
    """译文页（``words`` 是它的 ``get_text("words")``）里夹在中日韩译文行里、没翻的原文虚词。"""
    source = {word.casefold() for word in _WORD.findall(source_text)}
    found: list[str] = []
    for row in _rows(words):
        texts = [str(word[4]) for word in row]
        if not any(_CJK.search(text) for text in texts):
            continue
        run: list[str] = []
        for text in texts + [""]:  # 末尾空串收尾
            bare = text.strip(".,;:!?()[]«»\"'“”")
            if bare and _LATIN.match(bare) and not _CJK.search(bare):
                run.append(bare)
                continue
            words_in_run = [word.casefold().replace("’", "'") for word in run]
            if words_in_run and all(word in FUNCTION_WORDS and word in source for word in words_in_run):
                found.extend(run)
            run = []
    return found
