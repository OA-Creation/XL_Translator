"""Fixes required before file_adapter_blocks / file_context_pack can be turned on (flow 11b)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.context_pack import CONTEXT_NOTE
from core.internal_switches import FILE_ADAPTER_BLOCKS, FILE_CONTEXT_PACK, env_name
from core.prompt_cache import split_system
from core.translation_core.rules_text import file_context_pack, review_neighbours
from core.user_rules.model import KIND_KEEP, KIND_PROTECT, MODE_CONTAINS, MODE_PATTERN, MODE_REGEX, Match, Rule
from core.user_rules.session import RuleSession, _Live, compile_match
from tests.test_file_adapter_blocks import OPTION, _host, _job
from translator_adapter import TextUnit

GRAPHICS = Path(__file__).parent / "fixtures" / "pptx" / "graphics.pptx"


def _run(job, *, blocks: bool = True, pack: bool = True):
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): str(int(blocks)),
                                   env_name(FILE_CONTEXT_PACK): str(int(pack))}):
        review_neighbours(job)
        file_context_pack(job)
    return job


@pytest.mark.parametrize("name,body", [
    ("sample.md", "# Heading\n\nCheck the anchors.\n\n- Check the beams.\n\nRead the drawing.\n"),
    ("sample.txt", "Check the anchors.\n\nCheck the beams.\n\nRead the drawing.\n"),
])
@pytest.mark.parametrize("pack", [False, True])
def test_text_files_keep_their_review_neighbours(tmp_path: Path, name: str, body: str, pack: bool) -> None:
    path = tmp_path / name
    path.write_text(body)
    host = _host("text")
    off = _run(_job(host.extract(path)), blocks=False, pack=False)
    on = _run(_job(host.extract(path, {OPTION: True})), pack=pack)
    assert off.review_contexts
    assert on.review_contexts == off.review_contexts


def test_charts_and_smartart_do_not_borrow_text_from_other_slides() -> None:
    units = _host("pptx").extract(GRAPHICS, {OPTION: True})
    assert all(unit.block for unit in units)
    job = _run(_job(units))
    blocks = {unit.text: unit.block for unit in units}
    assert job.context_pack is not None
    for text, context in job.review_contexts.items():
        for other, block in blocks.items():
            if block != blocks[text] and other not in text:
                assert f"「{other}」" not in context


def _rules(kind: str, mode: str, value: str) -> RuleSession:
    rule = Rule(kind=kind, match=Match(mode=mode, value=value))
    return RuleSession([_Live(rule, "test", compile_match(rule.match))])


@pytest.mark.parametrize("kind", [KIND_PROTECT, KIND_KEEP])
@pytest.mark.parametrize("mode,value,written", [
    (MODE_CONTAINS, "Acme", "Ac\u034fme"),
    (MODE_CONTAINS, "Acme", "Acme\ufe0f".replace("cm", "c\U000e0100m")),
    (MODE_CONTAINS, "Société", "Socie\u0301te\u0301"),
    (MODE_CONTAINS, "Socie\u0301te\u0301", "Société"),
    (MODE_CONTAINS, "Ａｃｍｅ", "Acme"),
    (MODE_REGEX, "Soci[ée]t[ée]", "Socie\u0301te\u0301"),
    (MODE_REGEX, "Ａｃｍｅ", "Acme"),
    (MODE_REGEX, r"Soci\u00e9t\u00e9", "Socie\u0301te\u0301"),
    (MODE_REGEX, "[삼사]성전자", "\u1109\u1161\u11b7\u1109\u1165\u11bc\u110c\u1165\u11ab\u110c\u1161"),
    (MODE_PATTERN, "@@전자", "\u1109\u1161\u11b7\u1109\u1165\u11bc\u110c\u1165\u11ab\u110c\u1161"),
    (MODE_CONTAINS, "Globex Corp", "Globex\nCorp"),
    (MODE_CONTAINS, "L'Oréal", "L\u2019Oréal"),
])
def test_protected_words_in_another_unicode_spelling_stay_out_of_context(kind, mode, value, written) -> None:
    # A pattern or regex keep rule only applies to a whole segment.
    unit = written if kind == KIND_KEEP and mode != MODE_CONTAINS else f"Ask {written} today"
    job = _job([TextUnit("a", unit, block="b"),
                TextUnit("b", "Target paragraph", block="b"),
                TextUnit("c", "Near paragraph", block="b")])
    with patch("core.translation_core.rules_text.current_rules", return_value=_rules(kind, mode, value)):
        _run(job)
    target = job.review_contexts["Target paragraph"] + job.context_pack.block(["Target paragraph"])
    assert "Near paragraph" in target
    assert written not in target
    assert " ".join(written.split()) not in target


@pytest.mark.parametrize("awkward", [
    (MODE_REGEX, "Projet [A-Za-zÀ-ÖØ-öø-ÿ]+"), (MODE_REGEX, "[가-힣]+사"), (MODE_CONTAINS, "\u200b"),
])
def test_a_rule_that_cannot_be_respelled_does_not_switch_filtering_off(awkward) -> None:
    rules = _rules(KIND_PROTECT, MODE_CONTAINS, "Acme")
    rules.rules += _rules(KIND_PROTECT, *awkward).rules
    job = _job([TextUnit("a", "Ask Acme today", block="b"),
                TextUnit("b", "Target paragraph", block="b"),
                TextUnit("c", "Near paragraph", block="b")])
    with patch("core.translation_core.rules_text.current_rules", return_value=rules):
        _run(job)
    target = job.review_contexts["Target paragraph"] + job.context_pack.block(["Target paragraph"])
    assert "Near paragraph" in target and "Acme" not in target


#: Whitespace and invisible characters that can end up inside a word.
_SPLITTERS = [
    " ", "\u3000", "\t", "\n", "\r\n", "\v", "\f", "\u2028", "\u2029", "\u0085", "\u00a0", "\u2009", "\u202f",
    "\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad", "\u180e", "\u034f", "\ufe0f", "\U000e0100",
    "\u115f", "\u3164", "\uffa0", "\u180b", "\u17b4", "\u2800", " \n ",
]


_WORDS = [
    (KIND_PROTECT, MODE_CONTAINS, "腾讯科技", "腾讯", "科技"),
    (KIND_PROTECT, MODE_REGEX, "腾讯科技", "腾讯", "科技"),
    (KIND_KEEP, MODE_CONTAINS, "株式会社東芝", "株式会社", "東芝"),
    (KIND_PROTECT, MODE_PATTERN, "腾讯##", "腾讯", "42"),
    (KIND_PROTECT, MODE_CONTAINS, "Globex", "Glo", "bex"),
    (KIND_PROTECT, MODE_CONTAINS, "ABC公司", "ABC", "公司"),
]
#: A rule written with a space only has to match text that has whitespace there.
_SPACED = (KIND_PROTECT, MODE_REGEX, "腾讯 科技", "腾讯", "科技")


@pytest.mark.parametrize("split,kind,mode,value,head,tail", [
    pytest.param(split, *word, id=f"{ascii(split)}-{word[1]}-{ascii(word[2])}")
    for split in _SPLITTERS for word in [*_WORDS, *([_SPACED] if split.isspace() else [])]
])
def test_a_protected_word_split_by_blank_characters_stays_out(split, kind, mode, value, head, tail) -> None:
    job = _job([TextUnit("a", f"请联系{head}{split}{tail}处理", block="b"),
                TextUnit("b", "Target paragraph", block="b"),
                TextUnit("c", "Near paragraph", block="b")])
    with patch("core.translation_core.rules_text.current_rules", return_value=_rules(kind, mode, value)):
        _run(job)
    target = job.review_contexts["Target paragraph"] + job.context_pack.block(["Target paragraph"])
    assert "Near paragraph" in target
    assert "请联系" not in target


def test_context_note_only_travels_with_requests_that_have_context() -> None:
    job = _run(_job([TextUnit("a", "Check the anchors.", block="a"),
                     TextUnit("b", "Check the beams.", block="a"),
                     TextUnit("c", "Other chapter.", block="b")]))
    sent: list[str] = []
    engine = job.context_pack.wrap(SimpleNamespace(
        translate_batch=lambda texts, target, prompt, source_lang: sent.append(prompt)))
    engine.translate_batch(["Other chapter."], "fr", job.prompt)
    engine.translate_batch(["Check the beams.", "Other chapter."], "fr", job.prompt)
    engine.translate_batch(["Check the beams."], "fr", job.prompt)
    assert sent[0] == sent[1] == job.prompt
    assert CONTEXT_NOTE not in job.prompt
    stable, volatile = split_system(sent[2])
    assert stable == split_system(job.prompt)[0]
    assert CONTEXT_NOTE in volatile and "Check the anchors." in volatile
