"""旧任务的译文记录里没有说明块合成的整句（跨两行的条款）：重新写回前从上次译好的图纸里把它们找回来。

说明块的译文整块写成一个多行文字，按栏宽折过行。用记录里有的标题、单行条款和各条的编号把它切开，切法只有
一种才算数；切不准的不猜，那一句照常列进「未译出」。连着几句没编号的分不开，译文整段算在第一句上，图上一字不少。
"""
from __future__ import annotations

import re
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.cad.cad_bilingual_v3 import V3NoteBlockContext, numbered_clause
from core.formats.cad.cad_control_codes import has_translatable_cad_content
from core.formats.cad.cad_text_merge import join_lines
from core.formats.cad.cad_translation import (
    AddedText,
    CadPipelineError,
    CadStopRequested,
    fold_cjk_spaces,
    printed_text,
    read_added_texts,
)

LINE_EDITED_REVIEW = "这句里有一行改过译文，整句的译文没有跟着改，请核对"
JOINED_WITH_NEXT = "旧记录里没有这句，译文从上次译好的图纸里取回；它和后面 {} 句的译文连在一起分不开，请核对"
JOINED_TO_PREVIOUS = "译文和前一句的连在一起，见前一句"

#: 给转换工具的方法接上「停止」（``CadTranslationPipeline._stoppable``）。
Stoppable = Callable[[Callable[..., Path]], Callable[..., Path]]


def clause_key(clause: Any) -> str:
    """这一条送翻用的原文（和 ``detect_v3_note_blocks`` 同一个取法）。"""
    return str(clause.kv_key if clause.is_kv_dotted and clause.kv_key else clause.source_text)


def _known_pattern(text: str) -> re.Pattern[str]:
    # 每一句都从新的一行开始；折行的地方空格有无说不准，比对时不看空白。
    return re.compile(r"^" + r"\s*".join(re.escape(char) for char in text if not char.isspace()) + r"\s*?$", re.MULTILINE)


def _label_pattern(clause: Any) -> re.Pattern[str] | None:
    """编号印在译文开头的样子：西文「1.」、中日文「1、」。"""
    if clause.clause_number is None or not clause.marker:
        return None
    labels = {numbered_clause(clause, sample)[:-1].strip() for sample in ("x", "字")}
    return re.compile("^(?:" + "|".join(re.escape(label) for label in sorted(labels)) + ")", re.MULTILINE)


#: 一份：已知的译文，或（译文未知时）编号的写法；都没有的是没编号的未知句。
Part = tuple[str | None, re.Pattern[str] | None]


def split_note(text: str, parts: Sequence[Part]) -> list[str] | None:
    """把整块译文（折行留着）切成 ``parts`` 那么多份。没编号的未知句只能放在第一份，或紧跟在已知的后面。

    从前往后取最早的切法、从后往前取最晚的切法，两种一样才是唯一的切法；否则返回 ``None``。
    """
    patterns = [_known_pattern(known) if known is not None else label for known, label in parts]
    spans: list[list[tuple[int, int]]] = []
    for index, pattern in enumerate(patterns):
        if pattern is not None:
            options = [match.span() for match in pattern.finditer(text)]
        else:
            options = [(at, at) for at in range(len(text)) if at == 0 or text[at - 1] == "\n"]
        if index == 0:
            options = [item for item in options if item[0] == 0]
        elif parts[index - 1][0] is not None:
            # 前一份已知：这一份就从它的下一行开始。
            nexts = {end + 1 for _start, end in spans[-1]}
            options = [item for item in options if item[0] in nexts]
        spans.append(options)
    first: list[tuple[int, int]] = []
    position = 0
    for options in spans:
        span = next((item for item in options if item[0] >= position), None)
        if span is None:
            return None
        first.append(span)
        position = span[1]
    last: list[tuple[int, int]] = []
    limit = len(text)
    for options in reversed(spans):
        span = next((item for item in reversed(options) if item[1] <= limit), None)
        if span is None:
            return None
        last.append(span)
        limit = span[0]
    if first != last[::-1]:
        return None
    starts = [start for start, _end in first]
    pieces = [text[start:end].strip() for start, end in zip(starts, [*starts[1:], len(text)], strict=True)]
    for piece, pattern, (known, _label) in zip(pieces, patterns, parts, strict=True):
        if known is not None:
            if pattern is None or pattern.fullmatch(piece) is None:
                return None
        elif not (pattern.sub("", piece, count=1) if pattern is not None else piece).strip():
            return None
    return pieces


class NoteRecall:
    """一张图纸重新写回时，把记录里没有的整句补进对照表的译文（``mapping``）。

    ``rows`` 是对照表的各行，``units`` 是记录里的各条，``failed`` 是上次就没译出来的原文。流水线认出说明块、还没取译文时
    调用这个对象。
    """

    def __init__(
        self, rows: Iterable[Mapping[str, Any]], mapping: dict[str, str], *,
        units: Iterable[Any], failed: Iterable[str], output: Path, converter: Any,
    ) -> None:
        self._mapping = mapping
        # 原文 → 上次印在图上的译文；没译出、保留原文、译文和原文一样的，图上没有译文，记空串。
        self._printed = {fold_cjk_spaces(source): "" for source in failed}
        self._edits: dict[str, str] = {}
        for row in rows:
            source, original = str(row["source"]), str(row["original"])
            self._printed[fold_cjk_spaces(source)] = "" if original.strip() == source.strip() else original
            if row["edited"]:
                self._edits[fold_cjk_spaces(source)] = str(row["translation"])
        self._output = output
        self._converter = converter
        self._reasons: dict[str, str] = {}
        # 译文连在前一句里的：自己没有译文，写回时也不能拿各行的译文来凑，不然图上重复。
        self._joined = {
            fold_cjk_spaces(str(unit.get("source") or ""))
            for unit in units if isinstance(unit, dict) and unit.get("reason") == JOINED_TO_PREVIOUS
        }

    def __call__(self, notes: V3NoteBlockContext, stoppable: Stoppable) -> None:
        recalled = self._recall(notes, stoppable)
        for source, translation in recalled.items():
            for key in (source, fold_cjk_spaces(source)):
                self._mapping.setdefault(key, translation)
        for clause in (clause for block in notes.blocks for clause in block.clauses):
            key = clause_key(clause)
            if fold_cjk_spaces(key) in self._joined:
                notes.joined_texts.add(key)
            lines = [fold_cjk_spaces(notes.entity_texts.get(entity_no, "")) for entity_no in clause.entity_ids]
            edited = [line for line in lines if line in self._edits and line != fold_cjk_spaces(key)]
            if not edited or fold_cjk_spaces(key) in self._edits:
                continue
            if len(lines) == 1:
                # 「项目 ....... 值」写在一行里的，图上只印「项目」的译文：用户改的是整行，就照整行的写。
                self._mapping[key] = self._mapping[fold_cjk_spaces(key)] = self._edits[lines[0]]
            else:
                self._reasons[fold_cjk_spaces(key)] = LINE_EDITED_REVIEW

    def flag(self, units: Iterable[Any]) -> None:
        """其中一行改过、整句没跟着改的，和译文连在一起分不开的，在新的记录里写明。"""
        for unit in units:
            source = fold_cjk_spaces(str(unit.get("source") or "")) if isinstance(unit, dict) else ""
            if source in self._joined and unit.get("status") == "unresolved":
                unit["status"], unit["reason"] = "review", JOINED_TO_PREVIOUS
            elif unit.get("status") == "translated" and source in self._reasons:
                unit["status"], unit["reason"] = "review", self._reasons[source]

    def _parts(self, block: Any) -> tuple[list[list[str]], list[Part]]:
        """整块译文该有的各份，和每一份是哪几句原文的（连着几句没编号的未知句分不开，算一份）。"""
        keys: list[list[str]] = []
        parts: list[Part] = []
        for key, clause in [(block.title_text, None), *((clause_key(clause), clause) for clause in block.clauses)]:
            printed = self._printed.get(fold_cjk_spaces(key))
            if not key or printed == "" or not has_translatable_cad_content(key):
                continue
            if printed is not None:
                numbered = numbered_clause(clause, printed) if clause is not None else printed
                part: Part = (printed_text(numbered), None)
            else:
                part = (None, _label_pattern(clause) if clause is not None else None)
                if part[1] is None and parts and parts[-1][0] is None:
                    keys[-1].append(key)
                    continue
            keys.append([key])
            parts.append(part)
        return keys, parts

    def _recall(self, notes: V3NoteBlockContext, stoppable: Stoppable) -> dict[str, str]:
        """记录里没有的整句 → 上次印在图上的译文；同一句对出两种译文的不用。"""
        found: dict[str, set[tuple[str, tuple[str, ...]]]] = {}
        added: list[AddedText] | None = None
        for block in notes.blocks:
            keys, parts = self._parts(block)
            if all(known is not None for known, _label in parts):
                continue
            if added is None:
                added = self._read_output(stoppable)
            anchored = any(known is not None for known, _label in parts)
            lines = {notes.entity_texts.get(entity_no) for entity_no in block.entity_ids}
            # 得认得出是这一块的译文：就插在这一块的原文后面的优先；没有的话，要有一句记录里有的译文对得上。
            own = [text for text, after in added if after in lines]
            for texts in (own, [text for text, _after in added] if anchored else []):
                splits = [pieces for text in texts if (pieces := split_note(text, parts))]
                for group, (known, _label), *pieces in zip(keys, parts, *splits, strict=True):
                    if known is None and pieces:
                        # 分不开的几句照原来的折行留着，图上和原来一样。
                        found.setdefault(group[0], set()).update(
                            (piece if len(group) > 1 else join_lines(piece.split("\n")), tuple(group[1:])) for piece in pieces
                        )
                if splits:
                    break
        recalled: dict[str, str] = {}
        for key, values in found.items():
            if len(values) == 1:
                recalled[key], followers = values.pop()
                if followers:
                    self._reasons[fold_cjk_spaces(key)] = JOINED_WITH_NEXT.format(len(followers))
                    self._joined.update(map(fold_cjk_spaces, followers))
        return recalled

    def _read_output(self, stoppable: Stoppable) -> list[AddedText]:
        try:
            if self._output.suffix.lower() != ".dwg":
                return read_added_texts(self._output)
            with tempfile.TemporaryDirectory(prefix="xl-cad-recall-") as folder:
                converted = Path(folder) / f"{self._output.stem}.dxf"
                stoppable(self._converter.dwg_to_dxf)(self._output, converted)
                return read_added_texts(converted)
        except CadStopRequested:
            raise
        except (CadPipelineError, OSError, UnicodeError, ValueError) as exc:
            logger.warning(f"[CAD] 上次译好的图纸读不了，说明块整句的译文找不回来，将列为未译出：{exc!r}")
            return []
