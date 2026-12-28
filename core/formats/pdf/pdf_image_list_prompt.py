"""整页图像翻译「照着清单画」的提示词（#277）。

这一页的字已经由文本翻译模型翻好（core/pdf_page_text_list.py），提示词里给「原文 => 译文」清单，
图像模型只负责照着画。没有清单的页仍用 core.image_generation 里原来的提示词。

措辞来自 2026-12-05/06 的四轮实验（分支 claude/project-thread-rqqh6s 的 exp277/，结论在
项目文件 prompt-277/实验结论.md）：
- 只改原提示词的措辞（分优先级、补完整性要求）不稳定：一次阿语整表镜像、一次整页没翻；
- 同一份措辞再加清单（实验里的 v3）：内容基本全对、繁体全转、阿语列不镜像，明显最好；
- 再加「先判断原文语言、按语言对加规则」没有更好；加「和原图对不上就别照抄」也没用
  （故意塞 30 处错，照抄 25 处，加了这句照抄 26 处），所以都不加。
"""

from __future__ import annotations

from collections.abc import Iterable

# 提示词里用英文语言名（实验就是这样测的）；别的语言用界面上的显示名，和原提示词一样。
LANGUAGE_NAMES = {
    "zh": "Simplified Chinese",
    "zh_hant": "Traditional Chinese",
    "en": "English",
    "fr": "French",
    "ar": "Arabic",
}

LIST_BASE_PROMPT = (
    "Edit this document page image: produce the same page with all of its text translated into {lang}. "
    "Return one complete full-page image.\n"
    "Follow these rules in priority order (an earlier rule wins over a later one):\n"
    "1. Fixed page geometry. Keep the orientation, aspect ratio, margins and scale. Every table, form field, row, "
    "column, cell border, line, drawing, symbol, image, logo, stamp, watermark, signature, header and footer stays in "
    "exactly the same place at the same size. Never mirror, reorder, crop, rotate, redesign, add or remove anything. "
    "The physical left-to-right order of columns and fields must stay exactly as in the source, even for right-to-left "
    "languages.\n"
    "2. Complete translation. Translate every piece of readable source-language text: titles, headings, paragraphs, "
    "labels, field names, table headers and cells, checkbox options, notes, footnotes, legends, drawing annotations, "
    "leader notes, title-block fields and small print. Translate each text from its own source text; never copy a "
    "neighbouring label, duplicate a sentence into another region, or repeat a cell. After translation no "
    "source-language text may remain except the items in rule 4 (including background or diagonal watermarks).\n"
    "3. Faithful meaning. Keep the full meaning, including leading qualifiers, negations, conditions, quantities "
    "and list numbering. Use the standard technical term a professional would use in this kind of document. Do "
    "not summarize, explain, add notes, disclaimers, captions, or invent any text not printed on the source page. "
    "Never convert or swap measurement units (for example, ton/طن must stay 吨/ton, never 公斤/kg; kg stays kg/公斤). "
    "If text or digits are blurred or covered by a watermark, stamp, or line, leave the watermark and obstructed "
    "digits as they are instead of guessing, completing, or borrowing digits from another field.\n"
    "4. Keep exactly as in the source: numbers, units, dates, codes, reference and document numbers, standard "
    "numbers (such as GB/T 50081), grid and axis labels, part and model numbers, email addresses, phone numbers, "
    "URLs, checkbox marks and their checked state, signatures, logos, stamps and seals, background or diagonal "
    "watermarks and security patterns (never translate, redraw, or turn watermarks into {lang} text; keep them in "
    "their original language, angle, and faint appearance), and any text already in "
    "{lang}. A cell that contains only such items stays unchanged. Keep names already written in Latin letters "
    "(companies, brands, people) unchanged. Names written in Chinese characters: for a Chinese target only convert "
    "the character form; for other targets write people's names in pinyin and translate company and project names. "
    "Keep units as written (kg stays kg, ton stays ton/吨).\n"
    "5. Fit and legibility. Put each translation inside its original text box or cell, in a similar font style, "
    "weight, colour and alignment. When the translation is longer, reduce the font size or wrap inside the same "
    "box rather than crossing borders or overlapping lines and other text. All text must be sharp, correctly "
    "spelled and made of complete, real characters; never draw garbled or made-up glyphs.\n"
    "Before returning the image, compare it with the source: same layout, every text translated once, nothing "
    "duplicated, every number identical."
)

LIST_GENERIC_LANGUAGE_RULE = (
    "Language: use natural, concise {lang} with short official document labels and compact noun phrases."
)

LIST_LANGUAGE_RULES = {
    "zh": (
        "Language: concise Simplified Chinese (简体中文) with standard mainland engineering and document "
        "terminology; short labels and field names, no Traditional characters, no verbose paraphrases."
    ),
    # 繁体：简体原文不算「已是目标语言」，逐字转繁体（反馈 #24 的修法，原提示词也有）。
    "zh_hant": (
        "Language: concise Traditional Chinese (繁體中文) with Taiwan standard characters and wording. Simplified "
        "Chinese source text is NOT already in the target language: convert every Chinese character on the page, "
        "including names, titles and short labels, to its Traditional form. Never output a Simplified character "
        "(for example write 這、們、說、國、體、會、檢測、報告、設計、層、門、電、圖, not 这、们、说、国、体、会、检测、报告、设计、层、门、电、图). "
        "Use Taiwan terms where they differ (for example 混凝土 stays 混凝土, 软件→軟體). Short engineering/document "
        "labels; no verbose paraphrases."
    ),
    "en": (
        "Language: concise professional English as used in engineering, administrative and document-control "
        "documents. Headings, field names, table headers and labels use compact official wording and short noun "
        "phrases, not explanatory sentences."
    ),
    "fr": (
        "Language: concise professional French as used in engineering, administrative and document-control "
        "documents. Use compact official French labels and standard short forms when space is tight; keep correct "
        "accents (é, è, à, ç) and French typography; avoid long clauses that would overflow the boxes."
    ),
    # 阿语：表格列不镜像（修 bug 时加的原话），只加一句字母连写。
    "ar": (
        "Language: use concise Modern Standard Arabic with correct right-to-left text flow inside each original text "
        "box or table cell, with correctly joined and shaped Arabic letters. Preserve the original physical table and "
        "form layout exactly: the source leftmost column must remain leftmost, the source rightmost column must remain "
        "rightmost, and columns must not be switched into right-to-left order. Do not mirror the page, table, column "
        "order, row order, coordinate system, numeric columns, stamps, logos, or signatures. Right-align Arabic text "
        "inside its existing cell when useful, but never move that cell. Keep Latin company names, project names, "
        "document numbers, dates, decimal separators, units, test codes, contacts, stamps, signatures, logos, and "
        "mixed-language identifiers stable and readable."
    ),
}

LIST_SECTION = (
    "Approved translations: the page text below was already translated by a professional translator and checked. "
    "For every listed source text, write exactly the given {lang} text in its place; do not translate it again, "
    "shorten it, or change its wording or numbers. Only text that is not listed is translated by you."
)

# 清单里有「原文 => 原文」（扫描页读出的编号、数字、名称）时才加这一句；文字层页的提示词不变。
LIST_LITERAL_NOTE = (
    "Lines whose two sides are identical are numbers, codes and names read from the page: write them exactly as listed, "
    "character for character, even where the page is hard to read."
)


def list_language_name(target_language: str, lang_code: str) -> str:
    """提示词里的目标语言名：实验测过的五种用英文名，其余用传进来的显示名。"""
    return LANGUAGE_NAMES.get(lang_code, "") or str(target_language or "").strip() or lang_code


def build_list_prompt(
    target_language: str,
    lang_code: str,
    pairs: Iterable[tuple[str, str]],
) -> str:
    """有清单时的整页提示词：规则 + 语言要求 + 「原文 => 译文」清单。``lang_code`` 已归一（繁体是 zh_hant）。"""
    lang = list_language_name(target_language, lang_code)
    rule = LIST_LANGUAGE_RULES.get(lang_code) or LIST_GENERIC_LANGUAGE_RULE.format(lang=lang)
    entries = [(one_line(source), one_line(target)) for source, target in pairs]
    entries = [(source, target) for source, target in entries if source and target]
    lines = "\n".join(f"{source} => {target}" for source, target in entries)
    section = LIST_SECTION.format(lang=lang)
    if any(source == target for source, target in entries):
        section += " " + LIST_LITERAL_NOTE
    return (
        LIST_BASE_PROMPT.format(lang=lang)
        + "\n" + rule
        + "\n" + section
        + "\n" + lines
    )


def one_line(text: str) -> str:
    """清单一行一条：段落里的换行并成一行，西文加空格，中日文之间不加。"""
    parts = [part.strip() for part in str(text or "").splitlines() if part.strip()]
    out = ""
    for part in parts:
        if out and not (_cjk(out[-1]) and _cjk(part[0])):
            out += " "
        out += part
    return out


def _cjk(ch: str) -> bool:
    return "　" <= ch <= "鿿" or "＀" <= ch <= "￯"
