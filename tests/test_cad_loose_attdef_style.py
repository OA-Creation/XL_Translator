"""直接放在图上、没写文字样式的属性定义：换兼容字体后也要改成一行普通文字，译文不能留在标记里。"""
from __future__ import annotations

from pathlib import Path

from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline

DXF = (
    "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1032\n9\n$HANDSEED\n5\nFFFF\n0\nENDSEC\n"
    "0\nSECTION\n2\nTABLES\n0\nTABLE\n2\nSTYLE\n5\n3\n100\nAcDbSymbolTable\n70\n1\n0\nSTYLE\n5\n11\n"
    "100\nAcDbSymbolTableRecord\n100\nAcDbTextStyleTableRecord\n2\nStandard\n70\n0\n40\n0\n41\n1\n50\n0\n71\n0\n"
    "42\n2.5\n3\ntxt\n4\n\n0\nENDTAB\n0\nENDSEC\n"
    "0\nSECTION\n2\nENTITIES\n0\nATTDEF\n5\n100\n100\nAcDbEntity\n8\n0\n100\nAcDbText\n10\n0\n20\n0\n30\n0\n40\n3\n1\n\n"
    "100\nAcDbAttributeDefinition\n3\n\n2\n标准段剖面\n70\n0\n0\nENDSEC\n0\nEOF\n"
)


def test_view_title_without_a_text_style_becomes_plain_text(tmp_path: Path) -> None:
    source = tmp_path / "view.dxf"
    source.write_text(DXF, encoding="utf-8")
    result = CadTranslationPipeline(
        converter=None, translator=lambda texts, glossary: {text: "Coupe type courante" for text in texts},
    ).translate_file(source, tmp_path / "out.dxf", options=CadPipelineOptions(target_lang="fr", translation_font="compatible"))
    entities = Path(result.output).read_text(encoding="utf-8").split("ENTITIES\n")[1]
    assert "ATTDEF" not in entities
    assert "\nTEXT\n" in entities and "\n1\nCoupe type courante\n" in entities.replace("  1\n", "1\n")
