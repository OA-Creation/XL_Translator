"""单行文字的「%%U」下划线开关写进多行文字时换成「\\L…\\l」：多行文字不认「%%U」，会照字面显示。"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from core.formats.cad.cad_control_codes import close_line_toggles, line_toggles_for_mtext
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline

WORDS = {
    "%%U标准段剖面": "%%UCoupe type courante",
    "%%U设计说明": "%%UNotes générales",
    "1. 所有外露铁件均应刷防锈漆两道。": "1. Pièces apparentes : deux couches antirouille.",
    "2. 砌体采用加气混凝土砌块。": "2. Maçonnerie en blocs.",
    "3. 未注明尺寸以毫米计。": "3. Dimensions en mm.",
    "%%U4. 施工前应核对现场尺寸。": "%%U4. Vérifier les dimensions sur site.",
}


def _drawing(path: Path, texts: list[str]) -> Path:
    body = "".join(f"0\nTEXT\n5\n{100 + i:X}\n8\n0\n10\n0\n20\n{-6 * i}\n40\n3\n1\n{text}\n" for i, text in enumerate(texts))
    path.write_text(
        "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1032\n9\n$HANDSEED\n5\nFFFF\n0\nENDSEC\n"
        f"0\nSECTION\n2\nENTITIES\n{body}0\nENDSEC\n0\nEOF\n", encoding="utf-8")
    return path


def _mtexts(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").split("\n")
    pairs = list(zip((code.strip() for code in lines[::2]), lines[1::2]))
    found: list[str] = []
    inside = False
    for code, value in pairs:
        if code == "0":
            inside = value.strip() == "MTEXT"
            found += [""] if inside else []
        elif inside and code in {"1", "3"}:
            found[-1] += value
    return found


@pytest.mark.parametrize("mode", ["source_first", "translation_first", "layered"])
@pytest.mark.parametrize("texts", [["%%U标准段剖面"], list(WORDS)[1:]], ids=["title", "notes"])
def test_underline_is_drawn_and_not_spelled_out(tmp_path: Path, mode: str, texts: list[str]) -> None:
    def translate(items, _glossary, **_kwargs):  # 送出去的字里控制码换成了占位符
        plain = {source.removeprefix("%%U"): text.removeprefix("%%U") for source, text in WORDS.items()}
        answers = {}
        for item in items:
            answers[item] = item
            for source, text in plain.items():
                answers[item] = answers[item].replace(source, text)
        return answers

    result = CadTranslationPipeline(
        converter=None, translator=translate,
    ).translate_file(
        _drawing(tmp_path / "a.dxf", texts), tmp_path / "b.dxf",
        options=CadPipelineOptions(target_lang="fr", display_mode=mode, bilingual_v3=True),
    )
    written = "\n".join(_mtexts(Path(result.output)))
    assert written and "%%" not in written
    underlined = [re.sub(r"\s*\\P\s*", " ", part) for part in re.findall(r"\\L(.*?)\\l", written)]
    wanted = [WORDS[text].removeprefix("%%U") for text in texts if text.startswith("%%U")]
    assert sorted(set(underlined)) == sorted(wanted)


def test_toggles() -> None:
    assert close_line_toggles("%%uA%%U b %%oC") == "%%uA%%U b %%oC%%o"
    assert line_toggles_for_mtext("%%uA%%U %%c20 50%%% %%KB%%k") == r"\LA\l %%c20 50%%% \KB\k"
