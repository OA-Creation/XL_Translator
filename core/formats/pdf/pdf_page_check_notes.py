"""这一页的核对有没有做成：没做成、没做全，或原文是本地识别读的，都记在页记录上，不让它看起来和核对通过的页一样。

只是说明，不是疑点：不标「待复核」，不进复核页，也不改变重画。只管整页图像翻译的页。
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from typing import Any

# 整页没有核对（复核窗口里显示成灰色的「没核对成」）
NO_READER = "no_reader"
SOURCE_UNREAD = "source_unread"
DRAWN_UNREAD = "drawn_unread"
# 有几行没有核对（「没核对全」）
ROWS_LEFT_OUT = "rows_left_out"
# 核对做了，但原文是本地识别读的，可能漏字
READ_LOCALLY = "read_locally"

_NOT_RUN = {NO_READER, SOURCE_UNREAD, DRAWN_UNREAD}
_UNIT_POWER_RE = re.compile(r"(?<![A-Za-z])(?:mm|cm|dm|km|m)[23]\b")   # m2、m3 不是数字
_TEXTS = {
    NO_READER: "没有安装本地文字识别，这页没有核对。请自己对照看一眼。",
    SOURCE_UNREAD: "原文里的字没读出来，这页没有核对。请自己对照看一眼。",
    DRAWN_UNREAD: "译文图没有核对成。请自己对照看一眼。",
    ROWS_LEFT_OUT: "原文有 {count} 行带数字的字没看清，这 {count} 行没有核对。",
    READ_LOCALLY: "看图模型没读成，这页的原文用的是文字识别的结果，可能有错漏。",
}


def start_notes(page: Any, check_ctx: Any, *, has_reader: bool, checks_off: bool) -> None:
    """开始画这一页时调用。先当作没核对，交付时 ``drawn_checked`` 说做成了才去掉。"""
    notes: list[dict[str, Any]] = []
    if not checks_off:
        if not has_reader:
            notes.append({"kind": NO_READER})
        elif check_ctx is None or not check_ctx.source_texts:
            notes.append({"kind": SOURCE_UNREAD})
        else:
            notes.append({"kind": DRAWN_UNREAD})
        if check_ctx is not None and check_ctx.rows_left_out:
            notes.append({"kind": ROWS_LEFT_OUT, "count": check_ctx.rows_left_out})
    if check_ctx is not None and check_ctx.read_locally:
        notes.append({"kind": READ_LOCALLY})
    page.check_notes = tuple(notes)


def saved_notes(value: Any) -> tuple[dict[str, Any], ...]:
    """上一次任务存下的说明；旧记录没有，写坏的不要。"""
    notes = value if isinstance(value, (list, tuple)) else ()
    return tuple({"kind": note["kind"], **({"count": note["count"]} if isinstance(note.get("count"), int) else {})}
                 for note in notes if isinstance(note, dict) and note.get("kind") in list(_TEXTS))


def drawn_checked(page: Any, done: bool) -> None:
    """交付的这张译文图读出来、核对做完了没有。"""
    if done:
        page.check_notes = tuple(note for note in page.check_notes if note["kind"] != DRAWN_UNREAD)


class ReadImages:
    """这次任务里读得出字、核对过的译文图。一页可能画几张，交付的不一定是最后画的那张，所以按图记。"""

    def __init__(self) -> None:
        self._digests: set[bytes] = set()

    def __contains__(self, image: bytes) -> bool:
        return hashlib.sha256(image).digest() in self._digests

    def add(self, image: bytes) -> None:
        self._digests.add(hashlib.sha256(image).digest())

    def discard(self, image: bytes) -> None:
        self._digests.discard(hashlib.sha256(image).digest())


def rows_left_out(rows: Sequence[dict[str, Any]], compared: set[int]) -> int:
    """带数字、却没进核对基线的原文行数。认得很差的碎片至少要有两位数字才算，免得把污点当成一行。"""
    count = 0
    for at, row in enumerate(rows):
        text = _UNIT_POWER_RE.sub("", str(row.get("source_text") or ""))
        digits = sum(char.isdecimal() for char in text)
        scrap = row.get("decision_reason") in {"ocr_garbage", "ocr_short_fragment"}
        count += at not in compared and digits >= (2 if scrap else 1)
    return count


def _notes(page: Any) -> tuple[dict[str, Any], ...] | list[dict[str, Any]]:
    """没有译文图的页（失败占位、保留原样）有自己的说法，不说核对。"""
    return () if page.placeholder or page.skipped_oversize or not page.translated_image_path else page.check_notes


def check_state(page: Any) -> str:
    """``not_run``、``partial`` 或空（核对做完了，或这一页不用这种核对）。"""
    kinds = {note.get("kind") for note in _notes(page)}
    return "not_run" if kinds & _NOT_RUN else "partial" if ROWS_LEFT_OUT in kinds else ""


def note_texts(page: Any) -> list[str]:
    """整页没核对时，不再说有几行没核对。"""
    hidden = {ROWS_LEFT_OUT} if check_state(page) == "not_run" else set()
    return [_TEXTS[note["kind"]].format(count=note.get("count", 0)) for note in _notes(page)
            if note.get("kind") in _TEXTS and note["kind"] not in hidden]
