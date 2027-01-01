"""没空格、带数字的标题不是型号代码：以前整条不译，也不进复核清单。"""

import pytest

from core.translation_filter import should_translate


@pytest.mark.parametrize(
    ("text", "source_lang", "target_lang"),
    [
        ("1.Introduction", "fr", "zh"),
        ("2.Définitions", "fr", "zh"),
        ("1.Objet", "fr", "zh"),
        ("2.Scope", "en", "fr"),
        ("2.1.Общие", "ru", "zh"),
        ("Article3:Garanties", "fr", "zh"),
        ("제1조(목적)", "ko", "zh"),
        ("제1조(목적)", "ko", "en"),
        ("3단계공사", "ko", "zh"),
        ("ステップ3", "ja", "en"),
        ("ステップ3", "ja", "zh"),
        ("บทที่3", "th", "en"),
        ("1.목적", "ko", "en"),
        ("1.But", "fr", "zh"),
        ("Article1", "fr", "zh"),
        ("(3)Scope", "en", "zh"),
        ("1.Introduction\n2.Scope", "en", "zh"),
        ("1.Introduction\n2.Scope", "en", "fr"),
    ],
)
def test_headings_with_a_digit_are_translated(text, source_lang, target_lang):
    assert should_translate(text, target_lang=target_lang, source_lang=source_lang)


@pytest.mark.parametrize("target_lang", ["zh", "fr", "en"])
@pytest.mark.parametrize(
    "text",
    ["A3B12", "DN100", "HRB400", "1.5kg", "1.A3B12", "12.dwg", "1.docx", "M12x1.5", "220V/50Hz", "3.2", "report1.xlsx",
     "https://example.com/a1", "user1@example.com", "GB/T 700-2006", "(ii)", "2)",
     "user1@example.com\nuser2@example.com", "report1.xlsx\nreport2.xlsx",
     "1.dwg\nplan.dwg", "1.user@example.com\ninfo@example.com", "3.kg", "12.a", "2)kg", "1.ABC"],
)
def test_codes_and_file_names_stay_skipped(text, target_lang):
    assert not should_translate(text, target_lang=target_lang, source_lang="en")


@pytest.mark.parametrize("text", ["example.com/page1", "src/module1/config", "main_pump1", "1.example.com/page", "(1)example.com/page",
                                  "example.com?id=1", "localhost:8080"])
def test_paths_without_an_extension_stay_skipped_for_chinese(text):
    assert not should_translate(text, target_lang="zh", source_lang="en")


@pytest.mark.parametrize("target_lang", ["zh", "en"])
@pytest.mark.parametrize(
    ("text", "source_lang"),
    [("도면1.dwg", "ko"), ("보고서1.xlsx", "ko"), ("ステップ3.pdf", "ja"), ("แบบ1.dwg", "th"),
     ("https://example.com/문서자료안내목록모음집상세페이지설명1", "ko"),
     ("abc.kr/문서1", "ko")],
)
def test_file_names_and_links_in_other_scripts_stay_skipped(text, source_lang, target_lang):
    assert not should_translate(text, target_lang=target_lang, source_lang=source_lang)


@pytest.mark.parametrize("text", ["12.sldprt", "1.drawio", "1.geojson"])
def test_long_file_extensions_stay_skipped_for_chinese(text):
    assert not should_translate(text, target_lang="zh", source_lang="en")


@pytest.mark.parametrize(
    ("text", "source_lang", "target_lang"),
    [("1.Introduction\n1.引言", "en", "zh"), ("1.Objet\n1.目的", "fr", "zh"), ("1.Introduction\n2.範圍", "en", "zh_hant"),
     ("Article1\n第1条", "fr", "zh")],
)
def test_a_cell_that_already_holds_its_translation_is_not_sent_again(text, source_lang, target_lang):
    assert not should_translate(text, target_lang=target_lang, source_lang=source_lang)
