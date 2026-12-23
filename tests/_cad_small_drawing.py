"""图纸测试共用：手写的小 DXF（带句柄、样式表、应用名表）和跑一遍翻译。"""

from __future__ import annotations

from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline, _parse_dxf

ENGLISH = {"会议室": "Meeting room", "注意事项：防火门常闭": "Note: keep fire door closed", "设备基坑": "Equipment pit"}


def dxf(*pairs):
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def drawing(*entities, blocks=()):
    return dxf(
        (0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1032"), (9, "$HANDSEED"), (5, "FF"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "STYLE"), (5, "3"), (70, 1),
        (0, "STYLE"), (5, "11"), (100, "AcDbTextStyleTableRecord"), (2, "STANDARD"), (70, 0), (3, "txt"), (4, ""),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "APPID"), (5, "9"), (70, 1), (0, "APPID"), (5, "12"), (2, "ACAD"), (70, 0), (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "BLOCKS"),
        (0, "BLOCK"), (5, "20"), (8, "0"), (2, "TB"), (70, 2), *blocks, (0, "ENDBLK"), (5, "21"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"), *entities, (0, "ENDSEC"), (0, "EOF"),
    )


def text_entity(value, handle="40"):
    return [(0, "TEXT"), (5, handle), (8, "0"), (10, 0), (20, -20), (40, 2.5), (1, value), (7, "STANDARD")]


def run_translation(tmp_path, content, replies=ENGLISH, name="out", target_lang="en", **options):
    source = tmp_path / "in.dxf"
    source.write_text(content, encoding="utf-8")
    sent: list[str] = []

    def translator(texts, _glossary):
        sent.extend(texts)
        return {text: replies[text] for text in texts if text in replies}

    result = CadTranslationPipeline(converter=None, translator=translator).translate_file(
        source, tmp_path / f"{name}.dxf", options=CadPipelineOptions(source_lang="zh", target_lang=target_lang, **options),
    )
    return result, _parse_dxf(result.output.read_text(encoding="utf-8")), sent
