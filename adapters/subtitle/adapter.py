"""Translator's built-in 「字幕」 type: subtitle files (.srt, .vtt, .ass, .ssa).

Standard library and ``translator_adapter`` only, like any other adapter.

Only the words change.  Numbers, timings, cue settings, styles, comments and
the formatting codes inside a line (``<i>``, ``{\\an8}``, ``{\\i1}``) come back
exactly as written, so a file written back with every translation equal to its
source is byte-for-byte the original.

A sentence is often cut across two or three subtitles.  Translated one by one,
each half reads stiffly and the word order of the target language cannot
follow.  Consecutive subtitles up to the end of a sentence (at most
``MAX_GROUP_CUES``) are therefore sent as one unit, each subtitle wrapped in a
``<gN>…</gN>`` mark; the model puts each subtitle's share of the translation in
its mark.  When the marks do not come back whole, the translation is split by
the length of the source pieces at a word or punctuation boundary and the
subtitles are listed for review.

A line of two speakers (``- …`` / ``- …``) keeps one unit per speaker line.
Text pieces of one subtitle with an empty line between them are translated one
by one; the empty line stays.

The translation of a subtitle is wrapped onto at most two lines.  Timings are
never changed: a translation too long to read in its subtitle's time is written
anyway and listed for review.  In bilingual mode the source lines stay and the
translation follows on the next lines of the same subtitle.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from translator_adapter import (
    MODE_BILINGUAL,
    READ_BACK_OPTION,
    OutputFile,
    ReviewItem,
    ScanItem,
    TextUnit,
    TranslatedUnit,
    labels,
)
from translator_adapter.text_file import TextSource, read_text_file

#: At most this many subtitles make one unit.
MAX_GROUP_CUES = 4
#: A unit grows no longer than this many characters.
MAX_GROUP_CHARS = 240
#: Subtitles further apart than this are never joined.
MAX_GROUP_GAP_MS = 1500
#: Width of one subtitle line, in half-width characters (a CJK character counts 2).
LINE_WIDTH = {"latin": 42, "cjk": 36}
#: Reading speed above which a subtitle is listed for review, in characters a second.
READING_SPEED = {"latin": 17.0, "cjk": 9.0}

_CJK_TARGETS = ("zh", "ja", "ko")

_NEWLINE = re.compile(r"\r\n|\r|\n")
_TIME = r"(?:\d+:)?\d{1,2}:\d{2}[,.]\d{1,3}"
_TIMING = re.compile(rf"^\s*({_TIME})\s*-->\s*({_TIME})")
#: Pieces of a timing line written wrongly, looked for after NFKC (full-width signs become plain ones):
#: ``00:05``, ``00.00.05,000``, ``00h00m05s`` and an arrow (``->``, ``-- >``, ``=>``, ``→`` …).
_TIME_LIKE = re.compile(
    r"\d+(?:\s*[:.,;'’`·。、∶/_-]\s*\d+){2,3}|\d+\s*[:;∶]\s*\d+|\d+(?:[hms时時分秒]\s*\d+)+", re.IGNORECASE
)
_ARROW_LIKE = re.compile(r"[-‐-―−─=~]\s*(?:>|&gt;)|[←-⇿➔-➾⟰-⟿⤀-⥿]")
_NUMBER_LINE = re.compile(r"^\W*\d+\W*$")
_ASS_SECTION = re.compile(r"^\s*\[([^\]]+)\]\s*$")
_ASS_BREAK = re.compile(r"\\[Nn]")
_ASS_DRAWING = re.compile(r"\{[^{}]*\\p[1-9][^{}]*\}")
#: Formatting codes at the start of a line: ``<i>``, ``<v Bob>``, ``{\an8}``.
_LEAD = re.compile(r"^(?:\s*(?:<[^<>\n]*>|\{[^{}\n]*\}))*\s*")
#: Closing codes at the end of a line: ``</i>``, ``{\i0}``.
_TRAIL = re.compile(r"(?:\s*(?:</[^<>\n]*>|\{[^{}\n]*\}))*\s*$")
_DASH = re.compile(r"^[-‐–—]\s*")
_PROTECTED = re.compile(r"<[^<>\n]*>|\{[^{}\n]*\}|\\h|&(?:[A-Za-z]+|#\d+|#x[0-9A-Fa-f]+);")
_VOICE = re.compile(r"<v(?:\.[^\s>]*)?\s+([^>]*)>")
_MARK = re.compile(r"<\s*(/?)\s*g\s*(\d+)\s*>", re.IGNORECASE)
#: A subtitle ending with one of these ends its sentence (a trailing quote or bracket may follow).
_SENTENCE_END = re.compile(r"(?:[。！？!?；;]|(?<!\.)\.)[\"'”’」』）)\]]*$")
_BREAK_AFTER = frozenset("，,、；;：:。.！!？?…）)」』”’")
#: French and other languages put a space before these; never start a line with one.
_NO_LINE_START = frozenset("?!:;»%)]}”’")


# ── characters ──────────────────────────────────────────────────────────────


def _wide(char: str) -> bool:
    return unicodedata.east_asian_width(char) in ("W", "F")


def _width(text: str) -> int:
    return sum(2 if _wide(char) else 1 for char in text)


def _visible(text: str) -> str:
    return _PROTECTED.sub("", text)


def _has_letters(text: str) -> bool:
    return any(char.isalpha() for char in _visible(text))


def _joiner(left: str, right: str) -> str:
    """What goes between two pieces of one sentence: nothing between CJK, a space elsewhere."""
    left, right = _visible(left).rstrip(), _visible(right).lstrip()
    if left and right and _wide(left[-1]) and _wide(right[0]):
        return ""
    return " "


def _script(target_lang: str) -> str:
    code = str(target_lang or "").lower()
    return "cjk" if code.startswith(_CJK_TARGETS) else "latin"


def _parse_time(value: str) -> int:
    """``00:01:05,200`` / ``01:05.200`` / ``0:01:05.20`` → milliseconds."""
    clock, _, fraction = value.replace(",", ".").partition(".")
    seconds = 0
    for piece in clock.split(":"):
        seconds = seconds * 60 + int(piece)
    return seconds * 1000 + int((fraction + "000")[:3])


def _clock(ms: int) -> str:
    seconds = ms // 1000
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


# ── the file ────────────────────────────────────────────────────────────────


@dataclass
class _Line:
    body: str
    ending: str


@dataclass
class _Part:
    """One piece of a subtitle that is translated as a whole: the subtitle, or one speaker line."""

    #: Dash and formatting codes before the words, kept as written.
    lead: str
    #: Closing codes after the words, kept as written.
    trail: str
    #: The words, the subtitle's lines joined into one.
    text: str
    #: A ``- …`` line of a subtitle with two speakers: never wrapped, never joined.
    dialogue: bool = False
    #: Which text line of the subtitle it starts on, from 1.
    line: int = 1
    unit_id: str = ""


@dataclass
class _Paragraph:
    """Text lines of one subtitle with no empty line between them."""

    lines: list[str]
    #: .srt / .vtt: the lines are ``document.lines[start:end]``; .ass: the characters of the line's body.
    start: int
    end: int
    parts: list[_Part]


@dataclass
class _Cue:
    number: int
    start: int
    end: int
    #: Subtitles of different styles or speakers are never joined.
    key: str
    #: The text lines as written (for .ass, the pieces between ``\\N``), each with its start
    #: and end (see ``_Paragraph``).
    lines: list[tuple[str, int, int]]
    paragraphs: list[_Paragraph] = field(default_factory=list)
    #: .ass: the line index.
    line: int = 0

    @property
    def parts(self) -> list[_Part]:
        return [part for paragraph in self.paragraphs for part in paragraph.parts]


@dataclass
class _Group:
    unit: TextUnit
    #: (cue, part) in order; the n-th is wrapped in ``<g{n}>``.
    members: list[tuple[_Cue, _Part]]


@dataclass
class _Document:
    source: TextSource
    kind: str
    lines: list[_Line]
    newline: str
    cues: list[_Cue] = field(default_factory=list)
    groups: list[_Group] = field(default_factory=list)


def _split_lines(text: str) -> list[_Line]:
    lines: list[_Line] = []
    start = 0
    for match in _NEWLINE.finditer(text):
        lines.append(_Line(text[start:match.start()], match.group(0)))
        start = match.end()
    if start < len(text):
        lines.append(_Line(text[start:], ""))
    return lines


def _newline(lines: list[_Line]) -> str:
    endings = [line.ending for line in lines if line.ending]
    return max(set(endings), key=endings.count) if endings else "\n"


def _kind(path: str | Path) -> str:
    suffix = Path(path).suffix.lower()
    return {".ass": "ass", ".ssa": "ass", ".vtt": "vtt"}.get(suffix, "srt")


def _may_be_timing(body: str, *, numbered: bool) -> bool:
    """Whether a line may be a timing line, however it is written.  ``numbered``: a number stands before it.

    In doubt the answer is yes: what follows is then left as it is instead of being translated as text.
    """
    text = unicodedata.normalize("NFKC", body)
    digits = len(re.findall(r"\d+", text))
    times = len(_TIME_LIKE.findall(text))
    bare = numbered or not _has_letters(text)
    if _ARROW_LIKE.search(text):
        return bare or digits > 0
    return times >= 2 or (bare and (times == 1 or digits >= 4))


def _starts_next_cue(lines: list[_Line], index: int) -> bool:
    """Whether ``lines[index]`` is the number or the timing line of another subtitle, or may be."""
    body = lines[index].body
    if _may_be_timing(body, numbered=False):
        return True
    if not _NUMBER_LINE.match(body):
        return False
    if index + 1 < len(lines) and lines[index + 1].body.strip() and not lines[index - 1].body.strip():
        return True  # it stands where a number does, whatever became of its timing line
    following = next((line.body for line in lines[index + 1 :] if line.body.strip()), "")
    return _may_be_timing(following, numbered=True)


def _text_after_blank(lines: list[_Line], last: int) -> int:
    """Where the text of an .srt subtitle ends when it goes on after the blank line ``last``.

    It goes on up to the next subtitle, even one whose timing line cannot be read, less that
    subtitle's number (or other label) and blank lines.  A number standing alone has nothing to
    translate and is left out as well.
    """
    end = last
    while end < len(lines) and not _starts_next_cue(lines, end):
        end += 1
    if end < len(lines) and not _NUMBER_LINE.match(lines[end].body):
        label = end - 1
        while label > last and not lines[label].body.strip():
            label -= 1
        if label > last and (
            lines[label].body.strip().isdigit() or (label == end - 1 and not lines[label - 1].body.strip())
        ):
            end = label
    while end > last:
        body = lines[end - 1].body.strip()
        if body and not (body.isdigit() and not lines[end - 2].body.strip()):
            return end
        end -= 1
    return last


def _parse_timed_blocks(document: _Document) -> None:
    """.srt and .vtt: a timing line, then the text lines up to a blank line.

    In .srt a blank line followed by more text (not a number and a timing line) is inside the subtitle.
    """
    lines = document.lines
    blank_inside = document.kind == "srt" and not (lines and lines[0].body.startswith("WEBVTT"))
    index = 0
    while index < len(lines):
        match = _TIMING.match(lines[index].body)
        if not match:
            index += 1
            continue
        first = index + 1
        last = first
        while last < len(lines) and lines[last].body.strip():
            # .srt files sometimes miss the blank line before the next number.
            if (
                document.kind == "srt"
                and lines[last].body.strip().isdigit()
                and last + 1 < len(lines)
                and _TIMING.match(lines[last + 1].body)
            ):
                break
            if _TIMING.match(lines[last].body):
                break
            last += 1
        if blank_inside and last < len(lines) and not lines[last].body.strip():
            last = _text_after_blank(lines, last)
        texts = [line.body for line in lines[first:last]]
        voice = _VOICE.search(texts[0]) if texts else None
        cue = _Cue(
            number=len(document.cues) + 1,
            start=_parse_time(match.group(1)),
            end=_parse_time(match.group(2)),
            key=voice.group(1).strip() if voice else "",
            lines=[(text, number, number + 1) for number, text in enumerate(texts, start=first)],
        )
        document.cues.append(cue)
        index = max(last, index + 1)


def _ass_lines(body: str, offset: int) -> list[tuple[str, int, int]]:
    lines = []
    for match in _ASS_BREAK.finditer(body, offset):
        lines.append((body[offset:match.start()], offset, match.start()))
        offset = match.end()
    lines.append((body[offset:], offset, len(body)))
    return lines


def _parse_ass(document: _Document) -> None:
    """.ass / .ssa: the text field of each ``Dialogue:`` line in ``[Events]``."""
    section = ""
    fields: list[str] = []
    for index, line in enumerate(document.lines):
        heading = _ASS_SECTION.match(line.body)
        if heading:
            section = heading.group(1).strip().lower()
            continue
        if section != "events":
            continue
        name, colon, rest = line.body.partition(":")
        if not colon:
            continue
        name = name.strip().lower()
        if name == "format":
            fields = [item.strip().lower() for item in rest.split(",")]
            continue
        if name != "dialogue" or not fields or "text" not in fields or fields[-1] != "text":
            continue
        values = rest.split(",", len(fields) - 1)
        if len(values) != len(fields):
            continue
        offset = len(line.body) - len(values[-1])
        text = values[-1]
        if _ASS_DRAWING.search(text):
            continue
        record = dict(zip(fields, (value.strip() for value in values[:-1])))
        try:
            start, end = _parse_time(record.get("start", "")), _parse_time(record.get("end", ""))
        except ValueError:
            continue
        document.cues.append(
            _Cue(
                number=len(document.cues) + 1,
                start=start,
                end=end,
                key=f"{record.get('style', '')}|{record.get('name', '')}",
                lines=_ass_lines(line.body, offset),
                line=index,
            )
        )


_OPEN_TAG = re.compile(r"<([A-Za-z][\w-]*)[^<>\n]*>")
_CLOSE_TAG = re.compile(r"</([A-Za-z][\w-]*)\s*>")


def _unclosed(text: str, name: str) -> int:
    """How many more ``</name>`` than ``<name …>`` ``text`` holds (negative: more openings)."""
    name = name.lower()
    opened = sum(1 for match in _OPEN_TAG.finditer(text) if match.group(1).lower() == name)
    closed = sum(1 for match in _CLOSE_TAG.finditer(text) if match.group(1).lower() == name)
    return closed - opened


def _balance(lead: str, text: str, trail: str) -> tuple[str, str, str]:
    """Keep a tag with the words when its partner is among them.

    ``<i>注意：</i>每个分区`` leaves ``<i>`` out of ``lead`` (its ``</i>`` is in the
    words), so the words read as written in the review list and the model places
    both tags.
    """
    for match in _OPEN_TAG.finditer(lead):
        if _unclosed(text, match.group(1)) > 0:
            lead, text = lead[: match.start()], lead[match.start():] + text
            break
    for match in reversed(list(_CLOSE_TAG.finditer(trail))):
        if _unclosed(text, match.group(1)) < 0:
            text, trail = text + trail[: match.end()], trail[match.end():]
            break
    return lead, text, trail


def _split_part(text: str, *, dialogue: bool) -> _Part:
    lead = _LEAD.match(text).group(0)
    rest = text[len(lead):]
    if dialogue:
        dash = _DASH.match(rest)
        if dash:
            lead += dash.group(0)
            rest = rest[dash.end():]
    trail = _TRAIL.search(rest).group(0)
    lead, words, trail = _balance(lead, rest[: len(rest) - len(trail)], trail)
    return _Part(lead=lead, trail=trail, text=words, dialogue=dialogue)


def _starts_with_dash(line: str) -> bool:
    return bool(_DASH.match(_LEAD.sub("", line, count=1)))


def _paragraphs(cue: _Cue) -> list[_Paragraph]:
    """The subtitle's text, cut at its empty lines (``a\\N\\Nb`` in .ass)."""
    runs: list[list[int]] = []
    for index, (text, _start, _end) in enumerate(cue.lines):
        if not text.strip():
            continue
        if runs and runs[-1][-1] == index - 1:
            runs[-1].append(index)
        else:
            runs.append([index])
    speakers = any(_starts_with_dash(cue.lines[index][0]) for index in [index for run in runs for index in run][1:])
    paragraphs = []
    for run in runs:
        lines = [cue.lines[index][0] for index in run]
        parts = _parts(lines, dialogue=speakers and any(_starts_with_dash(line) for line in lines))
        for number, part in enumerate(parts, start=run[0] + 1):
            part.line = number
        paragraphs.append(_Paragraph(lines, cue.lines[run[0]][1], cue.lines[run[-1]][2], parts))
    return paragraphs


def _parts(lines: list[str], *, dialogue: bool) -> list[_Part]:
    if dialogue:
        return [_split_part(line, dialogue=True) for line in lines]
    first = _LEAD.match(lines[0]).group(0)
    last_trail = _TRAIL.search(lines[-1]).group(0)
    if len(lines) == 1:
        inner = [lines[0][len(first): len(lines[0]) - len(last_trail)]]
    else:
        inner = [lines[0][len(first):], *lines[1:-1], lines[-1][: len(lines[-1]) - len(last_trail)]]
    inner = [piece.strip() for piece in inner]
    text = inner[0]
    for piece in inner[1:]:
        text += _joiner(text, piece) + piece
    first, text, last_trail = _balance(first, text, last_trail)
    return [_Part(lead=first, trail=last_trail, text=text)]


def _ends_sentence(text: str) -> bool:
    return bool(_SENTENCE_END.search(_visible(text).rstrip()))


def _where(first: _Cue, last: _Cue, part: _Part | None = None) -> str:
    if part is not None:
        return f"第 {first.number} 条第 {part.line} 行 · {_clock(first.start)}"
    if first is last:
        return f"第 {first.number} 条 · {_clock(first.start)}"
    return f"第 {first.number}–{last.number} 条 · {_clock(first.start)}"


def _group(document: _Document) -> None:
    pending: list[tuple[_Cue, _Part]] = []

    def flush() -> None:
        if not pending:
            return
        first, last = pending[0][0], pending[-1][0]
        unit_id = f"c{first.number}" if first is last else f"c{first.number}-{last.number}"
        texts = [part.text for _cue, part in pending]
        text, marked = texts[0], ""
        if len(pending) > 1:
            marked = f"<g1>{texts[0]}</g1>"
            for number, piece in enumerate(texts[1:], start=2):
                gap = _joiner(text, piece)
                text += gap + piece
                marked += f"{gap}<g{number}>{piece}</g{number}>"
        protected = list(dict.fromkeys(_PROTECTED.findall(text)))
        unit = TextUnit(
            id=unit_id,
            text=text,
            context=_where(first, last),
            kind=labels.SUBTITLE,
            protected=protected,
            marked=marked,
        )
        for _cue, part in pending:
            part.unit_id = unit_id
        document.groups.append(_Group(unit, list(pending)))
        pending.clear()

    for cue in document.cues:
        cue.paragraphs = _paragraphs(cue)
        parts = cue.parts
        joinable = len(parts) == 1 and not parts[0].dialogue and _has_letters(parts[0].text)
        if not joinable:
            flush()
            for number, part in enumerate(parts, start=1):
                if len(parts) == 1 and not part.dialogue or not _has_letters(part.text):
                    continue
                unit_id = f"c{cue.number}.{number}"
                part.unit_id = unit_id
                unit = TextUnit(
                    id=unit_id,
                    text=part.text,
                    context=_where(cue, cue, part),
                    kind=labels.SUBTITLE,
                    protected=list(dict.fromkeys(_PROTECTED.findall(part.text))),
                )
                document.groups.append(_Group(unit, [(cue, part)]))
            continue
        part = parts[0]
        if pending:
            previous_cue, previous_part = pending[-1]
            size = sum(len(member.text) for _c, member in pending) + len(part.text)
            if (
                _ends_sentence(previous_part.text)
                or len(pending) >= MAX_GROUP_CUES
                or size > MAX_GROUP_CHARS
                or cue.key != previous_cue.key
                or cue.start < previous_cue.start
                or cue.start - previous_cue.end > MAX_GROUP_GAP_MS
            ):
                flush()
        pending.append((cue, part))
    flush()


def _parse(path: str | Path) -> _Document:
    source = read_text_file(path)
    lines = _split_lines(source.text)
    document = _Document(source=source, kind=_kind(path), lines=lines, newline=_newline(lines))
    if document.kind == "ass":
        _parse_ass(document)
    else:
        _parse_timed_blocks(document)
    _group(document)
    return document


def extract(path: str, options: dict | None = None) -> list[TextUnit]:
    document = _parse(path)
    if (options or {}).get(READ_BACK_OPTION):
        return _read_back(document)
    return [group.unit for group in document.groups]


def _read_back(document: _Document) -> list[TextUnit]:
    """The units, with each subtitle (or speaker line) that has no letters as a locked unit in its place.

    Only for the app's check of a written file (``READ_BACK_OPTION``): a sentence's
    translation split over its subtitles by length can leave one subtitle only a number
    or punctuation, which is not a unit; the check still needs to see it in its place.
    """
    units = {group.unit.id: group.unit for group in document.groups}
    result: list[TextUnit] = []
    for cue in document.cues:
        for number, part in enumerate(cue.parts, start=1):
            if part.unit_id:
                unit = units.pop(part.unit_id, None)
                if unit is not None:
                    result.append(unit)
            elif part.text.strip():
                result.append(
                    TextUnit(
                        id=f"k{cue.number}.{number}",
                        text=part.text,
                        context=_where(cue, cue, part if len(cue.parts) > 1 else None),
                        kind=labels.SUBTITLE,
                        locked=True,
                    )
                )
    return result


def scan(path: str) -> ScanItem:
    document = _parse(path)
    warnings = [] if document.cues else ["没有找到字幕内容，可能不是字幕文件。"]
    return ScanItem(unit_count=len(document.groups), warnings=warnings)


# ── splitting a sentence back over its subtitles ────────────────────────────


def _from_marks(marked: str, count: int) -> list[str] | None:
    """The text of each ``<gN>`` in ``marked``.

    Words before the first mark join the first mark; words after a mark join it.
    ``None`` when a mark is missing, repeated, nested or left empty.
    """
    if not marked:
        return None
    pieces: dict[int, str] = {}
    order: list[int] = []
    leading = ""
    position = 0
    current: int | None = None
    for match in _MARK.finditer(marked):
        closing, number = match.group(1) == "/", int(match.group(2))
        chunk = marked[position:match.start()]
        position = match.end()
        if current is not None:
            if not closing or number != current:
                return None
            pieces[number] += chunk
            current = None
            continue
        if order:
            pieces[order[-1]] += chunk
        else:
            leading = chunk
        if closing or number in pieces or not 1 <= number <= count:
            return None
        current = number
        pieces[number] = ""
        order.append(number)
    if current is not None or len(pieces) != count:
        return None
    pieces[order[-1]] += marked[position:]
    pieces[order[0]] = leading + pieces[order[0]]
    result = [" ".join(pieces[number].split()) if not any(_wide(c) for c in pieces[number]) else pieces[number].strip() for number in range(1, count + 1)]
    return result if all(result) else None


def _boundaries(text: str) -> list[int]:
    """Places ``text`` may be cut: after a space, next to a CJK character, never inside a code."""
    inside = set()
    for match in _PROTECTED.finditer(text):
        inside.update(range(match.start() + 1, match.end()))
    spots = []
    for index in range(1, len(text)):
        left, right = text[index - 1], text[index]
        if index in inside or right.isspace() or right in _NO_LINE_START:
            continue
        if left.isspace() or _wide(left) or _wide(right):
            spots.append(index)
    return spots


def _after_punctuation(text: str, spot: int) -> bool:
    before = text[:spot].rstrip()
    return bool(before) and before[-1] in _BREAK_AFTER


def _split_by_length(text: str, weights: list[int]) -> list[str]:
    """Cut ``text`` into ``len(weights)`` pieces in proportion, at the nearest boundary."""
    spots = _boundaries(text)
    total = sum(weights) or 1
    cuts: list[int] = []
    running = 0
    for weight in weights[:-1]:
        running += weight
        goal = len(text) * running / total
        options = [spot for spot in spots if not cuts or spot > cuts[-1]]
        if not options:
            break
        # Prefer a cut after punctuation when it is nearly as close.
        cuts.append(min(options, key=lambda spot: abs(spot - goal) - (3 if _after_punctuation(text, spot) else 0)))
    pieces, start = [], 0
    for cut in cuts:
        pieces.append(text[start:cut].strip())
        start = cut
    pieces.append(text[start:].strip())
    while len(pieces) < len(weights):
        pieces.append("")
    return pieces


# ── wrapping a subtitle ─────────────────────────────────────────────────────


def _wrap(text: str, limit: int) -> tuple[list[str], bool]:
    """At most two lines; the second value says whether two lines of ``limit`` were not enough."""
    text = " ".join(text.split()) if not any(_wide(char) for char in text) else text.strip()
    if _width(_visible(text)) <= limit:
        return [text], False
    best: tuple[float, int] | None = None
    for spot in _boundaries(text):
        left, right = text[:spot].rstrip(), text[spot:].lstrip()
        if not _visible(left).strip() or not _visible(right).strip():
            continue
        widths = (_width(_visible(left)), _width(_visible(right)))
        # Balanced lines, slightly preferring a cut after punctuation.
        score = max(widths) - (2 if _after_punctuation(text, spot) else 0)
        if best is None or score < best[0]:
            best = (score, spot)
    if best is None:
        return [text], True
    spot = best[1]
    lines = [text[:spot].rstrip(), text[spot:].lstrip()]
    return lines, max(_width(_visible(line)) for line in lines) > limit


# ── writing ─────────────────────────────────────────────────────────────────


_LINE_BREAK = re.compile(r"\s*[\r\n]\s*")


def _hangul(char: str) -> bool:
    return unicodedata.name(char, "").startswith("HANGUL")


def _one_line(text: str) -> str:
    """``text`` without the line breaks a model put in: they would cut an .ass line or an .srt subtitle in two."""
    pieces = [piece for piece in _LINE_BREAK.split(text.strip()) if piece]
    result = pieces[0] if pieces else ""
    for piece in pieces[1:]:
        # Korean is written with spaces between words.
        gap = " " if _hangul(result[-1]) or _hangul(piece[0]) else _joiner(result, piece)
        result += gap + piece
    return result


def _distribute(document: _Document, units: list[TranslatedUnit]) -> tuple[dict[int, str], list[ReviewItem]]:
    """The translated words of every part (keyed by ``id(part)``) and review items for split sentences."""
    by_id = {unit.id: unit for unit in units}
    words: dict[int, str] = {}
    review: list[ReviewItem] = []
    for group in document.groups:
        translated = by_id.get(group.unit.id)
        if (
            translated is None
            or not translated.changed
            or translated.text != group.unit.text
            or not translated.translation.strip()
        ):
            continue
        parts = [part for _cue, part in group.members]
        if len(parts) == 1:
            words[id(parts[0])] = _one_line(translated.translation)
            continue
        pieces = _from_marks(translated.marked_translation, len(parts))
        if pieces is None:
            pieces = _split_by_length(_one_line(translated.translation), [max(1, _width(_visible(part.text))) for part in parts])
            first, last = group.members[0][0], group.members[-1][0]
            review.append(
                ReviewItem(
                    reason="一句话分在几条字幕里，译文是按长短比例分开的，请检查断开的位置",
                    id=group.unit.id,
                    context=_where(first, last),
                    note=True,
                )
            )
        for part, piece in zip(parts, pieces):
            words[id(part)] = _one_line(piece)
    return words, review


_ASS_CODES = re.compile(r"\{[^{}\n]*\}")


def _part_lines(part: _Part, words: str, limit: int, *, after_source: bool) -> tuple[list[str], bool]:
    lead, trail = part.lead, part.trail
    if after_source:
        # .ass codes ({\an8}, colours) hold on after a \N: not repeated under the source.
        lead, trail = _ASS_CODES.sub("", lead), _ASS_CODES.sub("", trail)
    if part.dialogue:
        return [f"{lead}{words}{trail}"], _width(_visible(words)) > limit
    lines, too_long = _wrap(words, limit)
    lines[0] = lead + lines[0]
    lines[-1] = lines[-1] + trail
    return lines, too_long


def write(path: str, units: list[TranslatedUnit], mode: str, out_path: str, options: dict) -> OutputFile:
    document = _parse(path)
    words, review = _distribute(document, units)
    script = _script(str((options or {}).get("target_lang") or ""))
    limit, speed = LINE_WIDTH[script], READING_SPEED[script]
    bilingual = mode == MODE_BILINGUAL
    replaced: dict[int, tuple[_Paragraph, list[str]]] = {}  # first text line → new text lines (.srt / .vtt)
    ass_body: dict[int, str] = {}  # line → new body (.ass)
    for cue in document.cues:
        if not any(id(part) in words for part in cue.parts):
            continue
        too_long = False
        shown = ""
        changed: list[tuple[_Paragraph, list[str]]] = []
        for paragraph in cue.paragraphs:
            if not any(id(part) in words for part in paragraph.parts):
                continue
            new_lines: list[str] = []
            for part in paragraph.parts:
                if id(part) in words:
                    lines, long = _part_lines(part, words[id(part)], limit, after_source=bilingual and document.kind == "ass")
                    too_long = too_long or long
                    shown += words[id(part)]
                else:
                    lines = [f"{part.lead}{part.text}{part.trail}"]
                new_lines.extend(lines)
            changed.append((paragraph, new_lines))
        seconds = max(0.001, (cue.end - cue.start) / 1000)
        rate = len("".join(_visible(shown).split())) / seconds
        if too_long or (cue.end > cue.start and rate > speed):
            review.append(
                ReviewItem(
                    reason=f"译文较长，按正常语速可能读不完（每秒约 {math.ceil(rate)} 字）"
                    if rate > speed
                    else "译文较长，两行放不下",
                    id=next((part.unit_id for part in cue.parts if part.unit_id), ""),
                    context=f"第 {cue.number} 条 · {_clock(cue.start)}",
                    note=rate > speed,
                )
            )
        if document.kind == "ass":
            body = document.lines[cue.line].body
            for paragraph, new_lines in reversed(changed):
                original = body[paragraph.start : paragraph.end]
                text = (original + "\\N" if bilingual else "") + "\\N".join(new_lines)
                body = body[: paragraph.start] + text + body[paragraph.end :]
            ass_body[cue.line] = body
        else:
            for paragraph, new_lines in changed:
                replaced[paragraph.start] = (paragraph, (paragraph.lines + new_lines) if bilingual else new_lines)

    parts: list[str] = []
    skip_until = -1
    for index, line in enumerate(document.lines):
        if index < skip_until:
            continue
        if index in ass_body:
            parts.append(ass_body[index] + line.ending)
        elif index in replaced:
            paragraph, texts = replaced[index]
            # The last text line keeps its own ending (none at the end of the file).
            parts.append(document.newline.join(texts) + document.lines[paragraph.end - 1].ending)
            skip_until = paragraph.end
        else:
            parts.append(line.body + line.ending)
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(document.source.encode("".join(parts)))
    return OutputFile(path=str(target), review_items=review)
