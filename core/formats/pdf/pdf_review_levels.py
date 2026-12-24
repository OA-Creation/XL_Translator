"""「审核档位」四档，只管图像翻译的页（maple 2026-12-24）。

关闭：画完直接用，只看图能不能打开、长宽比对不对；不核对数字，也不请模型审核。
简略：在本机核对数字、单位和漏译（pdf_image_number_guard 等），不请模型审核。
标准、严格：本机核对之后再请模型看一遍，两档的区别：

严格：审核模型自己判过不过，要求见 pdf_review.PDF_PAGE_REVIEW_PROMPT，和以前一样。
标准：审核模型只给每个问题标影响，过不过由这里决定——
    meaning   意思错了、数字变了、内容缺了：不通过，重画；
    label     名称、标题认不出，但不影响正文和数字：不重画，标「待复核」；
    cosmetic  字形略歪、位置略偏，仍看得懂：放过，只记一笔。
没标影响或标了不认识的值，一律按 meaning 处理：宁可多画一次，不放过译错。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

LEVEL_OFF = "off"
LEVEL_BRIEF = "brief"
LEVEL_STANDARD = "standard"
LEVEL_STRICT = "strict"
REVIEW_LEVEL_LABELS = {LEVEL_OFF: "关闭", LEVEL_BRIEF: "简略", LEVEL_STANDARD: "标准", LEVEL_STRICT: "严格"}

EFFECT_MEANING = "meaning"
EFFECT_LABEL = "label"
EFFECT_COSMETIC = "cosmetic"

# 「标准」档放行、但有名称或标题认不出的页带这个质检标记，走「建议复核」那一套显示。
PDF_QC_REVIEW_LABEL_UNCLEAR = "review_label_unclear"

# 复核框按这几个字段在页面上找位置（pdf_review_locate）。
ISSUE_TEXT_KEYS = (
    "Use one object for each place. source_text is the text or number concerned, copied character by "
    "character from the source image, at most one line; empty if the source has nothing there. translated_text is "
    "the same place copied from the translated image; empty if it is missing there. row_label is only for "
    "tables: the first cell of that row, copied from the source image. "
    "Inside a string, quote words with single quotes, never with double quotes."
)

PDF_PAGE_REVIEW_STANDARD_PROMPT = (
    "You are auditing a PDF page image translation. Compare the source page image and "
    "the translated page image. The page was drawn by an image model, so small drawing flaws are "
    "expected; what matters is whether a reader gets the right information. "
    "List every real problem and label each one with its effect. "
    'effect "meaning": a reader would get wrong information or miss information. This covers '
    "mistranslation, reversed meaning or lost negation; any changed, missing or invented number, "
    "date, unit, reference code or contact; a changed material, quantity or condition; a body "
    "sentence that cannot be understood; missing text, untranslated source-language sentences, or "
    "source and target text printed over each other; missing, added or misaligned table rows, "
    "columns or blocks; and a cropped page or a summary replacing the full text. "
    'effect "label": a name, place name, title or header is so garbled or cut off that it cannot be '
    "recognised, but no body statement and no number is affected. "
    'effect "cosmetic": the text can still be read and understood without doubt. This covers '
    "slightly distorted characters, one dropped character whose meaning stays clear, small position "
    "shifts, and uneven font size. "
    "If you are unsure between two effects, choose the more serious one. "
    "Do not list these at all: localized date formats with the same calendar date, page-number word "
    "order, natural synonyms, accepted spellings or transliterations of a name, line wraps, taller "
    "rows, and seals, watermarks, standard numbers or signatures left unchanged. "
    "Translation accuracy comes first: never ask to shorten, summarize, or drop translated text "
    "to fit layout. "
    "Return strict JSON only with keys: issues (array of objects with keys effect, type, location, "
    "source_text, translated_text, row_label, problem, suggestion; empty when there is no problem), summary (string). "
    + ISSUE_TEXT_KEYS
)


def issue_effect(item: Any) -> str:
    effect = str(item.get("effect") or "").strip().lower() if isinstance(item, dict) else ""
    return effect if effect in {EFFECT_LABEL, EFFECT_COSMETIC} else EFFECT_MEANING


def label_notice(details: str) -> str:
    return f"审核发现有名称或标题认不出（{details}），请对照原文"


_LABEL_NOTICE_RE = re.compile(r"审核发现有名称或标题认不出（.*），请对照原文", re.DOTALL)


def with_label_notice(old_message: str, new_message: str) -> str:
    """数字复检改写页面提示时，留住「名称或标题认不出」那一句。"""
    kept = _LABEL_NOTICE_RE.search(str(old_message or ""))
    return "；".join(filter(None, (new_message, kept.group(0) if kept else "")))


def model_review_items(review_issues: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """交付页上审核模型留下的问题，写成复核页的条目。"""
    return [
        {
            "id": 0, "severity": "error", "src_bbox": None, "src_uncertain": True, "dst_bbox": None, "from_model": True,
            "src_text": str(issue.get("location") or "").strip() or "（整页）",
            "dst_text": str(issue.get("problem") or "").strip() or "审核未通过",
        }
        for issue in review_issues
    ]


def with_model_items(old_review: dict[str, Any] | None, new_review: dict[str, Any] | None) -> dict[str, Any] | None:
    """数字复检改写复核页时，留住审核模型列的问题（``from_model``）。"""
    kept = [item for item in (old_review or {}).get("issues", ()) if item.get("from_model")]
    if not kept:
        return new_review
    base = new_review or {**(old_review or {}), "issues": []}
    issues = [*base["issues"], *kept]
    return {**base, "issues": [{**item, "id": number} for number, item in enumerate(issues, 1)]}


def review_level_label(level: str) -> str:
    return REVIEW_LEVEL_LABELS.get(level, REVIEW_LEVEL_LABELS[LEVEL_STANDARD])
