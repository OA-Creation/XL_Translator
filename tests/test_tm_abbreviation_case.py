"""短的全大写缩写只在原文也是大写时才算出现：「IT」不能命中英文句子里的 it。"""

from __future__ import annotations

import pytest

from core.term_engine import TermAwareEngine
from core.tm_terms import TermEntry, TermIndex


def index(*pairs: tuple[str, str]) -> TermIndex:
    return TermIndex(
        TermEntry(id=n, source=source, target=target, lang_pair="en-zh", usage="always", origin="manual")
        for n, (source, target) in enumerate(pairs, start=1)
    )


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("It shall be installed as shown.", []),
        ("Contact us or the architect.", []),
        ("The IT room is on level 2.", ["IT"]),
        ("CONTACT THE IT DEPARTMENT", ["IT"]),
    ],
)
def test_abbreviation_needs_capitals(text, found):
    terms = index(("IT", "信息技术"), ("US", "美国"), ("OR", "手术室"))
    assert [hit.source for hit in terms.scan(text)] == found


def test_ordinary_words_still_ignore_case():
    assert [hit.source for hit in index(("Rebar", "钢筋"), ("beam", "梁")).scan("REBAR in the Beam")] == ["Rebar", "beam"]


def test_right_translation_is_not_sent_back_for_the_wrong_term():
    calls = []

    class Model:
        engine_name = "fake"

        def translate_batch(self, texts, target_lang, system_prompt, source_lang="en"):
            calls.append(system_prompt)
            return {text: "信息技术由承包商安装。" if "上次译文" in system_prompt else "由承包商安装。" for text in texts}

    text = "It shall be installed by the contractor."
    engine = TermAwareEngine(Model(), index(("IT", "信息技术")), target_lang="zh")
    assert engine.translate_batch([text], "zh", "SYSTEM", "en") == {text: "由承包商安装。"}
    assert len(calls) == 1
