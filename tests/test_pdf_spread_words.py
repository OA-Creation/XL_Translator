"""PDF 原位替换：两端对齐、一个词一截存的行接回整行，和译文里夹着没翻的原文虚词（rtcm-bee 12-07）。"""
import fitz

from core.pdf_leftover_words import leftover_function_words
from core.pdf_vector.extract import _join_spread_lines


def _pieces(words, y, size=12.0, width=6.0):
    """[(字, 外框, span)] 一截一个词，词的位置照 words 里的 (x0, 词)。"""
    span = {"font": "Helvetica", "size": size, "color": 0}
    out = []
    for x0, word in words:
        piece = [(ch, fitz.Rect(x0 + width * n, y, x0 + width * (n + 1), y + size), span) for n, ch in enumerate(word)]
        out.append((piece, 0, 1.0, 0.0))
    return out


def _texts(pieces):
    return ["".join(c for c, _b, _s in piece) for piece, *_ in pieces]


def _justified(word_list, x0, x1):
    """把词两端对齐排在 x0–x1 之间。"""
    widths = [6.0 * len(word) for word in word_list]
    gap = (x1 - x0 - sum(widths)) / (len(word_list) - 1)
    words, x = [], x0
    for word, width in zip(word_list, widths):
        words.append((x, word))
        x += width + gap
    return words


def test_justified_capitals_line_joins_when_ends_differ_under_a_point(monkeypatch):
    # rtcm-bee 第 2 页：这一行右边 459.9，另两行 460.6、459.8；以前取整成 460、461 差了 1.1，一个词一截分开翻
    full = _pieces([(133.9, "X" * 54)], 158) + _pieces([(133.9, "Y" * 54)], 201)
    full[0][0][-1] = (full[0][0][-1][0], fitz.Rect(454.0, 158, 460.6, 170), full[0][0][-1][2])
    full[1][0][-1] = (full[1][0][-1][0], fitz.Rect(454.0, 201, 459.8, 213), full[1][0][-1][2])
    spread = _pieces(_justified(["UNE", "GRANDE", "PARTIE", "DE", "SE", "COURS", "EST", "PRISE"], 133.9, 459.9), 137)
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_SPREAD_JOIN", "0")
    assert len(_join_spread_lines(full + spread, drawings=[])) == 2 + 8  # 开关关着：照旧
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_SPREAD_JOIN", "1")
    assert "UNE GRANDE PARTIE DE SE COURS EST PRISE" in _texts(_join_spread_lines(full + spread, drawings=[]))


def test_narrow_column_with_wide_gaps_joins_when_switched_on(monkeypatch):
    # rtcm-bee 第 4 页：窄栏两端对齐，词距拉到三四个字高，整栏的行都是一个词一截
    size = 9.0
    lines = [["Opportunités", "d'investis"], ["dans", "de", "nouvelles"],
             ["infras", "relatives", "aux"]]
    pieces = []
    for n, words in enumerate(lines):
        pieces += _pieces(_justified(words, 327.0, 461.0), 668 + 11 * n, size=size)
    pieces += _pieces([(327.0, "x" * 22 + "y")], 701, size=size)  # 最后一行：一截排满
    pieces[-1][0][-1] = (pieces[-1][0][-1][0], fitz.Rect(455.0, 701, 461.0, 710), pieces[-1][0][-1][2])
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_SPREAD_JOIN", "1")
    texts = _texts(_join_spread_lines(pieces, drawings=[]))
    assert "dans de nouvelles" in texts and "infras relatives aux" in texts and "Opportunités d'investis" in texts, texts


def test_table_cells_stay_apart_when_switched_on(monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_SPREAD_JOIN", "1")
    # 两格一行（名称、数值），每行两头一样：数值不接
    rows = [p for y in (100, 114, 128) for p in _pieces([(54, "Prix"), (250, "1200")], y)]
    assert len(_join_spread_lines(rows, drawings=[])) == 6
    # 隔开很远的三格：词距超过 4 个字高，不接
    cells = [p for y in (100, 114, 128) for p in _pieces([(54, "Cement"), (200, "content"), (350, "kgs")], y)]
    assert len(_join_spread_lines(cells, drawings=[])) == 9


def _word(x0, y, text, h=12.0):
    return (x0, y, x0 + 6 * len(text), y + h, text, 0, 0, 0)


def test_leftover_function_words_between_chinese():
    source = "UNE GRANDE PARTIE DE SE COURS EST PRISE"
    bad = [_word(134, 137, "UNE"), _word(170, 137, "大"), _word(231, 137, "部分"), _word(284, 137, "DE"),
           _word(311, 137, "SE"), _word(337, 137, "课程"), _word(391, 137, "EST"), _word(424, 137, "插座")]
    assert leftover_function_words(source, bad) == ["UNE", "DE", "SE", "EST"]
    # 名字里的虚词（一串里有别的词）、整行没有中文的、原文里没有的，都不算
    ok = [_word(10, 10, "由"), _word(20, 10, "Régie"), _word(60, 10, "des"), _word(80, 10, "eaux"), _word(110, 10, "负责"),
          _word(10, 40, "AVEC"), _word(50, 40, "LE"), _word(10, 70, "在"), _word(30, 70, "the"), _word(60, 70, "里")]
    assert leftover_function_words("Régie des eaux AVEC LE", ok) == []


def test_capital_sentence_left_in_chinese_fails_when_switched_on(monkeypatch):
    from core.translation_filter import validate_translation

    source = "UNE GRANDE PARTIE DE SE COURS EST PRISE INTÉGRALEMENT DU DISPOSITIF DE FORMATION"
    bad = "UNE GRANDE PARTIE DE SE 课程 EST PRISE"
    monkeypatch.setenv("TRANSLATOR_SWITCH_UNTRANSLATED_SOURCE_WORDS", "0")
    assert validate_translation(source, bad, target_lang="zh", source_lang="fr").is_pass
    monkeypatch.setenv("TRANSLATOR_SWITCH_UNTRANSLATED_SOURCE_WORDS", "1")
    assert validate_translation(source, bad, target_lang="zh", source_lang="fr").is_fail
    for src, ok in (("ADEREE – ADEME AVEC LE SOUTIEN DU FFEM", "在 ADEREE – ADEME 合作下、FFEM 支持下"),
                    (source, "本课程的大部分内容完整取自培训体系")):
        assert validate_translation(src, ok, target_lang="zh", source_lang="fr").is_pass, ok


def test_filled_paragraph_stops_at_its_column_on_a_single_column_page(monkeypatch):
    # rtcm-bee 第 2 页：单栏幻灯片上排满的一段，以前译文一行写到页边（右上角的日期把整页墨迹框撑宽）
    from core.pdf_vector.writeback import _column_end_along

    geo = [(134.0, 326.0, 143.0, 12.0), (134.0, 326.5, 164.0, 12.0), (134.0, 270.0, 229.0, 12.0)]
    row = {"display_box": [134, 137, 460, 235], "display_rotation": 0}
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_COLUMN_EDGE", "0")
    assert _column_end_along(geo, 0, [], [row], row) is None
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_COLUMN_EDGE", "1")
    assert _column_end_along(geo, 0, [], [row], row) == 460.5
    # 右边参差不齐的段落照旧不限
    ragged = [(134.0, 300.0, 143.0, 12.0), (134.0, 200.0, 164.0, 12.0)]
    assert _column_end_along(ragged, 0, [], [row], row) is None
