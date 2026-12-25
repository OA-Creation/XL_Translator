"""图像翻译的页上，审核模型说的问题怎样变成复核标记。

标不标由审核模型决定；本地文字识别只按它抄下的字去找位置（pdf_review_locate），找不到就不给框，标记照样留着。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from core.formats.pdf.pdf_review_locate import PageText

INVALID_REVIEW_REPLY = "invalid_review_response"


class ReviewReplyUnreadableError(RuntimeError):
    """同一张译图问了两次，审核模型的回复都读不懂：这一页算没核对，不算没通过。"""


def reply_unreadable(result: Any) -> bool:
    return any(issue.type == INVALID_REVIEW_REPLY for issue in result.blocking_issues)


def with_boxes(
    issues: Sequence[dict[str, Any]], read_source: Callable[[], Sequence[dict[str, Any]]],
    read_drawn: Callable[[], Sequence[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """给每个问题补上两张页图上的框（像素）。模型没抄下字的那一边不读图。"""
    pages: dict[str, PageText] = {}

    def box(name: str, read: Callable[[], Sequence[dict[str, Any]]], text: str, label: str = "") -> list[float] | None:
        if not text.strip():
            return None
        if name not in pages:
            pages[name] = PageText(read())
        found = pages[name].find_box(text, row_label=label)
        return list(found) if found else None

    return [
        {
            **issue,
            "source_box": box("source", read_source, str(issue.get("source_text") or ""), str(issue.get("row_label") or "")),
            # 译文页的第一格是译过的，模型抄的是原文那一格，对不上，所以这边不用它
            "box": box("drawn", read_drawn, str(issue.get("translated_text") or "")),
        }
        for issue in issues
    ]


def review_page_items(issues: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """交付页上审核模型留下的问题，写成复核页的条目。"""
    return [
        {
            "id": 0, "severity": "error", "src_bbox": issue.get("source_box"), "src_uncertain": not issue.get("source_box"),
            "dst_bbox": issue.get("box"), "from_model": True,
            "src_text": str(issue.get("location") or "").strip() or "（整页）",
            "dst_text": str(issue.get("problem") or "").strip() or "审核未通过",
        }
        for issue in issues
    ]
