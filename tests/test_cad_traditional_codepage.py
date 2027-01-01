"""繁体老图纸（ANSI_950）里有「墻」「裏」这类字时也能读、能翻，原文按原编码写回。"""
from __future__ import annotations

from pathlib import Path

from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline


def test_traditional_chinese_code_page_with_extension_characters(tmp_path: Path):
    source = tmp_path / "plan.dxf"
    source.write_bytes(
        "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1015\n9\n$DWGCODEPAGE\n3\nANSI_950\n0\nENDSEC\n"
        "0\nSECTION\n2\nENTITIES\n0\nTEXT\n8\n0\n1\n磚墻厚度\n0\nTEXT\n8\n0\n1\n地板裏側\n0\nENDSEC\n0\nEOF\n".encode("cp950")
    )
    sent: list[str] = []

    def translator(texts, glossary):
        sent.extend(texts)
        return {"磚墻厚度": "Epaisseur du mur"}

    result = CadTranslationPipeline(converter=None, translator=translator).translate_file(
        source, tmp_path / "out.dxf", options=CadPipelineOptions(target_lang="fr"),
    )
    assert sent == ["磚墻厚度", "地板裏側"]
    written = result.output.read_bytes()
    assert b"Epaisseur du mur" in written and "地板裏側".encode("cp950") in written
