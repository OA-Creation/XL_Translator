"""原位替换和段落重排共用的字面值照抄提示词。"""

# 模型最容易「顺手改」的字面值：ICAO 9303 实测页脚 14/6/24 被改成「2024年6月14日」，NLD 译成
# 「荷兰」，示例姓名被译成中文（2026-11-27 Mac 实测）。BabelDOC 提示词是英文的，这条也用英文。
LITERAL_RULES = (
    "Copy every number, date, time, code, identifier, unit, version, reference mark, country or language code, "
    "e-mail address, URL and quoted sample value exactly as written in the source, character for character. "
    "Never reformat a date or a date pattern (14/6/24 stays 14/6/24, yyyymmdd stays yyyymmdd), never translate "
    "a code (NLD stays NLD), and never translate names or values inside sample data, machine-readable lines or "
    "tables of example values: a sample person's name or place name there stays exactly as written, with no "
    "translation added beside it. Keep product and brand names as written."
)
