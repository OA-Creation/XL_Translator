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
# 审核模型没看过这一页：没连上，或回复读不懂
NOT_REVIEWED = "not_reviewed"
# 这次任务没有能用的审核模型。整个任务只提示一次，这里只给这一页的详情用
NO_REVIEW_MODEL = "no_review_model"
# 有几行没有核对（「没核对全」）
ROWS_LEFT_OUT = "rows_left_out"
# 核对做了，但原文是本地识别读的，可能漏字
READ_LOCALLY = "read_locally"
# 用户改正过的页：译图上的字没读出来，不知道改正印上去没有
CORRECTIONS_UNREAD = "corrections_unread"

_PARTIAL = {ROWS_LEFT_OUT, CORRECTIONS_UNREAD}
_NOT_RUN = {NOT_REVIEWED, NO_REVIEW_MODEL, NO_READER, SOURCE_UNREAD, DRAWN_UNREAD}
_UNIT_POWER_RE = re.compile(r"(?<![A-Za-z])(?:mm|cm|dm|km|m)[23]\b")   # m2、m3 不是数字
_TEXTS = {
    NOT_REVIEWED: "没能请模型审核这一页。请自己对照看一眼。",
    NO_REVIEW_MODEL: "这次没有能用的审核模型，这一页没有审核。",
    NO_READER: "没有安装本地文字识别，这页没有核对。请自己对照看一眼。",
    SOURCE_UNREAD: "原文里的字没读出来，这页没有核对。请自己对照看一眼。",
    DRAWN_UNREAD: "译文图没有核对成。请自己对照看一眼。",
    CORRECTIONS_UNREAD: "没能读出译图上的字，不知道你的改正有没有写上，请对照看一眼。",
    ROWS_LEFT_OUT: "原文有 {count} 行带数字的字没看清，这 {count} 行没有核对。",
    READ_LOCALLY: "看图模型没读成，这页的原文用的是文字识别的结果，可能有错漏。",
}


def start_notes(page: Any, check_ctx: Any, *, has_reader: bool, checks_off: bool, by_model: bool) -> None:
    """开始画这一页时调用。先当作没核对，交付时 ``model_checked``（``by_model``，由审核模型核对）
    或 ``drawn_checked``（本地核对，只有按确认过的数字重画时才做）说做成了才去掉。"""
    notes: list[dict[str, Any]] = []
    if by_model and not checks_off:
        notes.append({"kind": NOT_REVIEWED})
    elif not checks_off:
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


def model_checked(page: Any) -> None:
    """审核模型看过交付的这张译文图了。"""
    page.check_notes = model_notes_dropped(page.check_notes)


def reused_notes(page: Any, *, review_enabled: bool) -> tuple[tuple[dict[str, Any], ...], bool]:
    """接着翻时沿用的页（``page`` 是上次存下的）：（说明, 是不是真的审核过）。

    没审核过的页，这次开着审核就写明，不能算通过；这次关着就不提，但记住没审过，下次再开时还会写。
    截图原位替换的页（``inplace_written``）从来不送审，不说。"""
    notes = saved_notes(page.get("check_notes"))
    known = bool({note["kind"] for note in notes} & _NOT_RUN)
    reviewed = (page.get("review_status") in ("passed", "failed") or page.get("reviewed") is True) and not known
    if not review_enabled:
        return model_notes_dropped(notes), reviewed
    if known or reviewed or page.get("inplace_written"):
        return notes, reviewed
    return ({"kind": NOT_REVIEWED}, *notes), reviewed


def no_review_model(page: Any) -> None:
    """这次任务没有能用的审核模型：这一页没核对的原因改写成这个。"""
    page.check_notes = tuple({"kind": NO_REVIEW_MODEL} if note["kind"] == NOT_REVIEWED else note for note in page.check_notes)


def unchecked_pages(pages: Sequence[Any]) -> list[Any]:
    """没核对过、也还没有别的说法的页。审核通过的、已经算作有疑点的、用户点过「没问题」的不算，一页只说一次。"""
    return [page for page in pages if check_state(page) in {"no_model", "not_run"} and not page.checked
            and page.review_status not in {"passed", "failed"} and not page.quality_flags and not page.emergency_ratio_normalized]


def model_notes_dropped(notes: Sequence[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """审核档位「关闭」：沿用上次的页时，不再提那次没审核。"""
    return tuple(note for note in notes if note["kind"] not in {NOT_REVIEWED, NO_REVIEW_MODEL})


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
    """``no_model``、``not_run``、``partial`` 或空（核对做完了，或这一页不用这种核对）。"""
    kinds = {note.get("kind") for note in _notes(page)}
    return "no_model" if NO_REVIEW_MODEL in kinds else "not_run" if kinds & _NOT_RUN else "partial" if kinds & _PARTIAL else ""


def note_texts(page: Any) -> list[str]:
    """整页没核对时，不再说有几行没核对。"""
    hidden = {ROWS_LEFT_OUT} if check_state(page) in {"no_model", "not_run"} else set()
    return [_TEXTS[note["kind"]].format(count=note.get("count", 0)) for note in _notes(page)
            if note.get("kind") in _TEXTS and note["kind"] not in hidden]
