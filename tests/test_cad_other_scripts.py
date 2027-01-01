"""俄文、阿拉伯文、韩文、泰文、希腊文、假名的图纸文字要送翻译，不能当成「纯数字和符号」跳过。"""
from __future__ import annotations

import pytest

from core.formats.cad.cad_control_codes import has_translatable_cad_content
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from tests.test_cad_text_coverage import _dxf

WORDS = [
    "План первого этажа", "مخطط الطابق الأرضي", "평면도", "エレベーター", "ｴﾚﾍﾞｰﾀｰ", "Κάτοψη ισογείου", "แปลนชั้นล่าง",
    "תוכנית קומה", "भूतल योजना", "შენობის გეგმა",
]
NOT_WORDS = [
    "12.5", "±0.000", "%%c8@200", "", "φ", "α", "Ω", "３００ｘ２００", "12・5", "١٢٣", "٣٫٥", "๑๒", "①", "—", "ー", "\u3164",
]


@pytest.mark.parametrize("text", WORDS)
def test_words_in_other_scripts_are_translatable(text):
    assert has_translatable_cad_content(text)


@pytest.mark.parametrize("text", NOT_WORDS)
def test_numbers_symbols_and_single_greek_letters_are_still_skipped(text):
    assert not has_translatable_cad_content(text)


@pytest.mark.parametrize("bilingual", [False, True])
@pytest.mark.parametrize("word", WORDS)
def test_drawing_text_reaches_the_model_and_is_written(tmp_path, word, bilingual):
    content = _dxf(
        (0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1027"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "TEXT"), (8, "0"), (10, "0"), (20, "0"), (40, "3"), (1, word),
        (0, "TEXT"), (8, "0"), (10, "0"), (20, "50"), (40, "3"), (1, "200"),
        (0, "ENDSEC"), (0, "EOF"),
    )
    source, output = tmp_path / "plan.dxf", tmp_path / "plan_en.dxf"
    source.write_text(content, encoding="utf-8")
    seen: list[str] = []

    def translate(texts, glossary):
        seen.extend(texts)
        return {text: "Ground floor" for text in texts}

    options = CadPipelineOptions(target_lang="en", display_mode="source_first" if bilingual else "translation", bilingual_v3=bilingual)
    result = CadTranslationPipeline(converter=None, translator=translate).translate_file(source, output, options=options)
    text = output.read_text(encoding="utf-8")
    assert seen == [word]
    assert result.stats.changed == 1
    assert "Ground floor" in text.replace("\\P", " ")
    assert (word in text) is bilingual
