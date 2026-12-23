"""对照表重新写回时，说明块里「改了一行」和「合成的整句」怎么对上。

说明块跨两行的条款是合成整句翻的，图上印的是整句的译文；分图层时对照表里还有各行自己的译文。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from core.formats.cad.cad_bilingual_v3 import V3NoteBlockContext
from core.formats.cad.cad_translation import fold_cjk_spaces

LINE_EDITED_REVIEW = "这句里有一行改过译文，整句的译文没有跟着改，请核对"


def clause_key(clause: Any) -> str:
    """这一条送翻用的原文（和 ``detect_v3_note_blocks`` 同一个取法）。"""
    return str(clause.kv_key if clause.is_kv_dotted and clause.kv_key else clause.source_text)


class NoteEdits:
    """``mapping`` 是对照表的译文（原文 → 译文），``rows`` 是对照表的各行。流水线认出说明块、还没取译文时调用。"""

    def __init__(self, rows: Iterable[Mapping[str, Any]], mapping: dict[str, str]) -> None:
        self._mapping = mapping
        self._edits = {fold_cjk_spaces(str(row["source"])): str(row["translation"]) for row in rows if row["edited"]}
        self._stale: set[str] = set()

    def __call__(self, notes: V3NoteBlockContext) -> None:
        for clause in (clause for block in notes.blocks for clause in block.clauses):
            key = clause_key(clause)
            folded = fold_cjk_spaces(key)
            lines = [fold_cjk_spaces(notes.entity_texts.get(entity_no, "")) for entity_no in clause.entity_ids]
            edited = [line for line in lines if line in self._edits and line != folded]
            if not edited or folded in self._edits:
                continue
            if len(lines) == 1:
                # 「项目 ....... 值」写在一行里的，图上只印「项目」的译文：用户改的是整行，就照整行的写。
                self._mapping[key] = self._mapping[folded] = self._edits[lines[0]]
            else:
                self._stale.add(folded)

    def flag(self, units: Iterable[Any]) -> None:
        """其中一行改过、整句没跟着改的，在新的记录里标需复核。"""
        for unit in units:
            if not isinstance(unit, dict) or unit.get("status") != "translated":
                continue
            if fold_cjk_spaces(str(unit.get("source") or "")) in self._stale:
                unit["status"], unit["reason"] = "review", LINE_EDITED_REVIEW
