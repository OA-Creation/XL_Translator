"""汉字之间的空格去掉再去重、查记忆库、送模型（开关 cad_cjk_spaces，默认关），写回按各自原文。"""

from __future__ import annotations

import json

import pytest

from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline, fold_cjk_spaces


def _dxf(*pairs):
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def _drawing(*texts):
    body = []
    for number, (text, y) in enumerate(texts):
        body += [(0, "TEXT"), (5, f"A{number}"), (8, "0"), (10, 0), (20, y), (30, 0), (40, 2.5), (1, text)]
    return _dxf((0, "SECTION"), (2, "ENTITIES"), *body, (0, "ENDSEC"), (0, "EOF"))


_DRAWING = _drawing(("设 计", 100), ("设计", 80), ("图　　名", 60), ("Plan A", 40))


def _translate(tmp_path, translations, source_lang="zh"):
    source = tmp_path / "drawing.dxf"
    source.write_text(_DRAWING, encoding="utf-8")
    output = tmp_path / "drawing_fr.dxf"
    seen: list[str] = []

    def translate(texts, glossary):
        seen.extend(texts)
        return {text: translations[text] for text in texts if text in translations}

    options = CadPipelineOptions(target_lang="fr", source_lang=source_lang, fit_layout=False)
    result = CadTranslationPipeline(converter=None, translator=translate).translate_file(source, output, options=options)
    return output, seen, result


def test_fold_only_removes_spaces_between_two_chinese_characters():
    assert fold_cjk_spaces("设 计") == "设计"
    assert fold_cjk_spaces("图　　名") == "图名"
    assert fold_cjk_spaces("DN100 给水管 Plan A") == "DN100 给水管 Plan A"
    assert fold_cjk_spaces("说明： 1 混凝土") == "说明： 1 混凝土"


def test_spaced_chinese_is_asked_once_and_written_back_everywhere(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_CJK_SPACES", "1")
    output, seen, result = _translate(tmp_path, {"设计": "Conception", "图名": "Titre", "Plan A": "Plan A"})
    assert "设计" in seen and "图名" in seen
    assert "设 计" not in seen and "图　　名" not in seen
    text = output.read_text(encoding="utf-8")
    assert text.count("1\nConception\n") == 2
    assert "1\nTitre\n" in text
    # 「已翻译」仍按图上的每段文字算
    assert result.stats.changed == 3
    report = json.loads(output.with_suffix(".dxf.manifest.json").read_text(encoding="utf-8"))
    # 对照表按送去翻的那句列（改了译文再写图时按它找回各处原文）
    sources = [row["source"] for row in report["units"]]
    assert sources.count("设计") == 2 and "图名" in sources and "设 计" not in sources


def test_spaces_stay_while_switch_is_off(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_CJK_SPACES", "0")
    _, seen, _ = _translate(tmp_path, {})
    assert "设 计" in seen and "设计" in seen


@pytest.mark.parametrize("source_lang, folds", [("zh", True), ("zh-TW", True), ("auto", True), ("fr", False), ("en", False)])
def test_only_chinese_or_detected_sources_are_folded(source_lang, folds):
    from core.formats.cad.cad_translation import _folds_cjk_spaces

    assert _folds_cjk_spaces(source_lang) is folds


def test_legacy_gbk_spaced_chinese_dedups_with_normal_spaced_chinese(tmp_path, monkeypatch):
    """老编码 GBK 还原出的带空格中文应与普通带空格中文一起折叠去重，只送翻一次且写回同一译文。"""
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_CJK_SPACES", "1")
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "1")
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "1")
    spaced = "设 计 说 明 表"
    garbled = spaced.encode("gbk").decode("cp1252")
    source = tmp_path / "legacy_spaced.dxf"
    source.write_text(_drawing((spaced, 100), (garbled, 40)), encoding="utf-8")
    output = tmp_path / "legacy_spaced_fr.dxf"
    seen: list[str] = []

    def translate(texts, glossary):
        seen.extend(texts)
        return {text: f"TR_{idx}" for idx, text in enumerate(texts)}

    options = CadPipelineOptions(target_lang="fr", source_lang="zh", display_mode="source_first", bilingual_v3=True)
    CadTranslationPipeline(converter=None, translator=translate, trust_translations=True).translate_file(
        source, output, options=options
    )
    assert seen == ["设计说明表"]
    written = output.read_text(encoding="utf-8")
    assert written.count("TR_0") == 2
    assert "TR_1" not in written
