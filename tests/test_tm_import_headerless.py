"""没有表头的词表：前几行里以 fr、en 开头的词不能被当成列名，否则上面几行会丢、方向会反。"""

from __future__ import annotations

import pytest

from core.tm_import_parse import parse_import_file


def parse(text: str, pair: str) -> dict:
    return parse_import_file("glossary.csv", text.encode("utf-8"), pair)


def test_french_word_starting_with_fr_is_not_a_header():
    result = parse("混凝土,béton\n钢筋,acier\n梁,poutre\n制动器,Frein\n柱,poteau\n", "zh-fr")
    assert result["has_header"] is False
    assert [row[0] for row in result["rows"]] == ["混凝土", "钢筋", "梁", "制动器", "柱"]


def test_english_word_starting_with_fr_does_not_swap_the_columns():
    result = parse("Beam,Poutre\nFrame,Cadre\nColumn,Poteau\n", "en-fr")
    assert result["mapping"] == {"source": 0, "target": 1}
    assert len(result["rows"]) == 3


def test_ordinary_words_with_en_do_not_end_the_header_search():
    rooms = parse("客厅,Living room\n厨房,Kitchen\n入口,Entrance\n走廊,Corridor\n", "zh-en")
    assert (rooms["has_header"], len(rooms["rows"])) == (False, 4)
    walls = parse("VOILE EN BÉTON,CONCRETE WALL\nPORTE EN BOIS,WOODEN DOOR\n", "fr-en")
    assert (walls["has_header"], walls["mapping"]) == (False, {"source": 0, "target": 1})


@pytest.mark.parametrize("header", ["中文名称,法文译名", "zh,fr", "Texte ZH,Texte FR", "原文,译文", "Chinois,Français", "name_zh,name_fr", "原文ZH,译文 (FR)", "原文 (zh),译文 (fr)", "原文（zh）,译文（fr）", "Texte zh,Texte fr", "label.zh,label.fr", "name-zh,name-fr"])
def test_real_headers_are_still_recognised(header):
    result = parse(f"{header}\n混凝土,béton\n", "zh-fr")
    assert (result["has_header"], result["mapping"]) == (True, {"source": 0, "target": 1})


def test_a_translated_pair_further_down_is_not_a_header():
    result = parse("混凝土,concrete\n术语,term\n中文,Chinese\n柱,column\n", "zh-en")
    assert (result["has_header"], len(result["rows"]), result["skipped_above_header"]) == (False, 4, 0)


def test_a_real_header_below_a_title_is_still_found():
    result = parse("项目,晴川样例\n原文,译文\n混凝土,concrete\n", "zh-en")
    assert (result["has_header"], len(result["rows"])) == (True, 1)


@pytest.mark.parametrize("header", ["zh-CN,en-US", "zh (中),en (英)"])
def test_language_codes_with_a_region_are_still_headers(header):
    result = parse(f"{header}\n混凝土,concrete\n", "zh-en")
    assert (result["has_header"], result["mapping"]) == (True, {"source": 0, "target": 1})
