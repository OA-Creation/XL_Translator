"""超过每批字数的单元格会切成几块翻：正好在两段之间切开时，拼回来要保住那个换行。"""

from settings import WordBatchSettings

from core.word_batching import _join_translated_parts, translate_word_texts
from core.word_inline_marks import InlineMarkEngine, strip_marks


class _Engine:
    engine_name = "mock"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):  # noqa: ARG002
        return {text: "\n".join(line[0] * 3 for line in text.split("\n")) for text in texts}


def _translate(source: str, target_lang: str, budget: int) -> str:
    settings = WordBatchSettings(max_chars_per_batch=budget)
    return translate_word_texts([source], _Engine(), target_lang, "system", settings, 1)[source]


def test_every_paragraph_of_a_long_cell_keeps_its_own_line():
    source = "\n".join(letter * 99 + "." for letter in "abcdefghijkl")
    expected = "\n".join(letter * 3 for letter in "abcdefghijkl")
    assert _translate(source, "fr", 5000) == expected  # 对照：不切块
    assert _translate(source, "fr", 800) == expected
    assert _translate(source, "zh", 800) == expected


def test_seams_inside_a_line_are_joined_as_before():
    assert _join_translated_parts(["A.", "B."], target_lang="fr", source="甲。乙。", source_parts=["甲。", "乙。"]) == "A. B."
    assert _join_translated_parts(["甲。", "乙。"], target_lang="zh", source="A. B.", source_parts=["A.", "B."]) == "甲。乙。"
    assert _join_translated_parts(["A.", "", "C."], target_lang="fr") == "A. C."


def test_a_lost_part_does_not_swallow_the_line_break():
    parts = ["A.", "", "C."]
    assert _join_translated_parts(parts, target_lang="fr", source="甲\n乙。丙", source_parts=["甲", "乙。", "丙"]) == "A.\nC."


def test_formats_and_formula_flags_follow_their_line():
    """第二块在第二行：拼回后标记、标黄范围都算在第二行，第二行里后一块接着前一块往后数。"""
    marked = "第一行<g1>甲</g1>。\n第二行<x2/>乙。尾句<x3/>丙。"
    plain = strip_marks(marked)
    pieces = ["第一行甲。", "第二行乙。", "尾句丙。"]
    answers = {
        "第一行<g1>甲</g1>。": "Row one <g1>A</g1>.", "第二行<x2/>乙。": "Row two <x2/>B.", "尾句<x3/>丙。": "Tail <x3/>C.",
    }

    class Engine:
        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):  # noqa: ARG002
            return {text: answers[text] for text in texts}

    engine = InlineMarkEngine(Engine(), {plain: marked})
    engine.split_long_sources(lambda _text: pieces)
    engine.translate_batch(pieces, "en", "SYS")
    flags = {"第二行乙。": [(0, 8, 10)], "尾句丙。": [(0, 0, 7)]}
    joined = engine.assemble_parts(
        plain, lambda parts: _join_translated_parts(parts, target_lang="en", source=plain, source_parts=pieces), flags=flags
    )
    assert joined == (marked, "Row one <g1>A</g1>.\nRow two <x2/>B. Tail <x3/>C.")
    assert flags[plain] == [(1, 8, 10), (1, 11, 18)]
