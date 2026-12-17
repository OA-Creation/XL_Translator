"""图层名作翻译上下文（开关 cad_layer_context，默认关）。"""

from __future__ import annotations

from core.formats.cad.cad_layer_context import LAYER_HEADING, layer_context_block
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline


def _dxf(*pairs):
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def _drawing(*texts):
    body = []
    for number, (layer, text, y) in enumerate(texts):
        body += [(0, "TEXT"), (5, f"A{number}"), (8, layer), (10, 0), (20, y), (30, 0), (40, 2.5), (1, text)]
    return _dxf((0, "SECTION"), (2, "ENTITIES"), *body, (0, "ENDSEC"), (0, "EOF"))


_DRAWING = _drawing(
    ("PLB-EAUX-USEES", "Regard", 100),
    ("PLB-EAUX-USEES", "Siphon", 90),
    ("ELEC-HT", "Poste", 80),
    ("ELEC-HT", "Regard", 50),
    ("0", "Porte", 70),
    ("DEFPOINTS", "Cote", 65),
    ("A-NOTE", "Le béton de propreté sera coulé avant la pose des armatures.", 60),
)


def _translate(tmp_path):
    source = tmp_path / "drawing.dxf"
    source.write_text(_DRAWING, encoding="utf-8")
    output = tmp_path / "drawing_zh.dxf"
    contexts: list[str] = []

    def translate(texts, glossary, layout_context=""):
        contexts.append(layout_context)
        return {text: f"ZH {text}" for text in texts}

    options = CadPipelineOptions(target_lang="zh", source_lang="fr", fit_layout=False)
    CadTranslationPipeline(converter=None, translator=translate).translate_file(source, output, options=options)
    return contexts


def test_short_labels_are_listed_under_their_layers(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYER_CONTEXT", "1")
    contexts = _translate(tmp_path)
    block = next(context for context in contexts if LAYER_HEADING in context)
    lines = block.split("\n")
    assert "PLB-EAUX-USEES：Regard、Siphon" in lines
    assert "ELEC-HT：Poste、Regard" in lines
    # 图层 0、DEFPOINTS 不说明专业；长句自己带着上下文
    assert "Porte" not in block and "Cote" not in block
    assert "béton" not in block


def test_nothing_is_attached_while_switch_is_off(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYER_CONTEXT", "0")
    contexts = _translate(tmp_path)
    assert not any(LAYER_HEADING in context for context in contexts)


def test_drawing_with_only_plain_layers_gets_no_block():
    from core.formats.cad.cad_translation import _parse_dxf, extract_cad_text_units

    records = _parse_dxf(_drawing(("0", "Porte", 10), ("1", "Fenêtre", 5)))
    units = extract_cad_text_units(records)
    assert layer_context_block(records, units, ["Porte", "Fenêtre"]) == ""
