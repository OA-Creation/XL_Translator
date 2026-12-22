"""Shared batch-format exceptions, independent of parsing and translation flows."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from core.call_ledger import REASON_BAD_FORMAT, REASON_COUNT_MISMATCH


class NumberedParseError(ValueError):
    """回答里一条带编号的译文都认不出来。``ledger_reason`` 给账本分类。"""

    def __init__(self, message: str, *, ledger_reason: str = REASON_BAD_FORMAT) -> None:
        super().__init__(message)
        self.ledger_reason = ledger_reason


class PartialBatchError(ValueError):
    """一批里有几条再问之后仍没拿到译文。

    ``partial``：拿到的，原文 → 译文（带语种的那条路是 ``TranslationLanguageResult``）；
    ``missing``：没拿到的原文，按输入的先后。
    """

    # 账本：这一批不是整批作废，拿到的那几条用上了。
    partial_adopted = True
    ledger_reason = REASON_COUNT_MISMATCH

    def __init__(self, message: str, *, partial: dict[str, Any], missing: Sequence[str]) -> None:
        super().__init__(message)
        self.partial = dict(partial)
        self.missing = list(missing)


class ResponseParseError(ValueError):
    """回答解析不出来。``ledger_reason`` 给账本（core.call_ledger）分「格式不对」和「条数不对」。"""

    def __init__(self, message: str, *, ledger_reason: str = REASON_BAD_FORMAT) -> None:
        super().__init__(message)
        self.ledger_reason = ledger_reason
