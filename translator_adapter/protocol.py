"""The data a format adapter exchanges with the app.

Every type converts to and from plain JSON values (``to_dict`` / ``from_dict``):
a bundled adapter runs inside the app, a third-party one will run in a child
process that only passes JSON, and both see the same types.

Standard library only.  Types only ever gain fields with defaults, so an
adapter written against an older ``ADAPTER_API_VERSION`` keeps working.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from translator_adapter.labels import normalize_label

#: The protocol version this package describes.  An adapter's manifest names
#: the version it was written for; the app accepts the versions it supports.
#:
#: Version 2 (2026-12, design doc 10.3 step 5.4) adds ``TextUnit.block`` and
#: ``TextUnit.parent`` and makes ``translator_adapter.labels`` the vocabulary of
#: ``TextUnit.kind``.  Nothing was removed or renamed: a version 1 adapter runs
#: unchanged, its units simply have no block.
ADAPTER_API_VERSION = 2

#: ``write`` modes: only the translation, or the source followed by the translation.
MODE_TRANSLATION_ONLY = "translation_only"
MODE_BILINGUAL = "bilingual"
MODES = (MODE_TRANSLATION_ONLY, MODE_BILINGUAL)

#: Set (``True``) in ``extract``'s ``options`` only when the app reads a file it has
#: just written back, to check that every translation is in it.  An adapter may then
#: also return, as ``locked`` units in their place, the words it otherwise leaves out
#: of the units (a subtitle that is only a number), so the check sees all the text a
#: translation may have been written into.  Never set when extracting the text to
#: translate.  No manifest option can have this name (option keys start with a letter).
READ_BACK_OPTION = "_read_back"

#: ``TranslatedUnit.status``.  ``translation`` always holds the text to write:
#: for ``locked`` and ``untranslated`` units it is the source text itself.
STATUS_TRANSLATED = "translated"  # translated by the model
STATUS_MEMORY = "memory"  # taken whole from the translation memory
STATUS_LOCKED = "locked"  # marked ``locked`` by the adapter, never sent
STATUS_UNTRANSLATED = "untranslated"  # no usable translation: source kept, listed for review
STATUS_NEEDS_REVIEW = "needs_review"  # translated, but listed for review
STATUSES = (STATUS_TRANSLATED, STATUS_MEMORY, STATUS_LOCKED, STATUS_UNTRANSLATED, STATUS_NEEDS_REVIEW)


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _texts(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [_text(item) for item in value]


def _localized(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): _text(item) for key, item in value.items()}


def _mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a JSON object, got {type(value).__name__}")
    return value


@dataclass
class ScanItem:
    """What ``scan(path)`` reports about one file before the task starts."""

    #: Translatable units in the file (shown in the file list).
    unit_count: int
    #: Short notes about the file for the user (e.g. "binary content skipped").
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"unit_count": int(self.unit_count), "warnings": list(self.warnings)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ScanItem:
        data = _mapping(data, "ScanItem")
        return cls(unit_count=int(data.get("unit_count") or 0), warnings=_texts(data.get("warnings")))


@dataclass
class TextUnit:
    """One piece of text ``extract(path)`` found: a paragraph, a heading, a cell…"""

    #: Unique within the file; ``write`` gets it back to put the translation in place.
    id: str
    text: str
    #: Where the text sits, as the user reads it in the review list
    #: ("line 12", "table B3"); left empty, the review list shows ``id``.
    context: str = ""
    #: What the text is: a label from ``translator_adapter.labels`` ("paragraph",
    #: "heading", "list_item", "table_cell" …).  Older spellings ("cell") are accepted.
    kind: str = "paragraph"
    #: Never translated: written back as is (code blocks, front matter).
    locked: bool = False
    #: Substrings of ``text`` that must come back unchanged (inline code, link
    #: addresses).  The app hides them from the model and puts them back.
    protected: list[str] = field(default_factory=list)
    #: ``text`` with the stretches whose formatting differs from the rest of the
    #: unit wrapped in paired marks, ``<g1>…</g1>``, ``<g2>…</g2>`` (bold, italic,
    #: a link …); empty when the unit has one look.  Removing the marks must give
    #: ``text`` exactly, otherwise the app ignores it.  The model places the marks
    #: in its translation and ``write`` gets it back as
    #: ``TranslatedUnit.marked_translation``.  Same marks as the app's Word pages.
    marked: str = ""
    #: Version 2: the part of the file the unit belongs to — a slide, a section,
    #: a sheet's table, a drawing's title block — as an id of the adapter's
    #: choosing, the same for every unit of that part.  Units of one block are
    #: read together: when the app asks the model to review a unit, the lines
    #: shown around it come from its own block.  Empty: the whole file is one block.
    block: str = ""
    #: Version 2: the ``block`` this unit's block sits in (a section's chapter,
    #: the slide a table is on); empty for a top-level block.  Recorded for
    #: grouping; leaving it empty changes nothing.
    parent: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "context": self.context,
            "kind": self.kind,
            "locked": bool(self.locked),
            "protected": list(self.protected),
            "marked": self.marked,
            "block": self.block,
            "parent": self.parent,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TextUnit:
        data = _mapping(data, "TextUnit")
        return cls(
            id=_text(data.get("id")),
            text=_text(data.get("text")),
            context=_text(data.get("context")),
            kind=normalize_label(_text(data.get("kind"))),
            locked=bool(data.get("locked", False)),
            protected=_texts(data.get("protected")),
            marked=_text(data.get("marked")),
            block=_text(data.get("block")),
            parent=_text(data.get("parent")),
        )


@dataclass
class TranslatedUnit:
    """A ``TextUnit`` with its result, handed back to ``write``."""

    id: str
    #: The source text, as ``extract`` returned it.
    text: str
    #: The text to write in its place (the source itself when not translated).
    translation: str
    #: One of ``STATUSES``.
    status: str = STATUS_TRANSLATED
    #: ``translation`` with the marks of ``TextUnit.marked`` in place, every pair
    #: present exactly once; removing them gives ``translation``.  Empty when the
    #: unit had no marks or they did not come back whole: write ``translation``
    #: in the unit's main formatting then.
    marked_translation: str = ""

    @property
    def changed(self) -> bool:
        """The written text differs from the source (worth a second line in bilingual mode)."""
        return self.translation != self.text

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "translation": self.translation,
            "status": self.status,
            "marked_translation": self.marked_translation,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TranslatedUnit:
        data = _mapping(data, "TranslatedUnit")
        text = _text(data.get("text"))
        translation = data.get("translation")
        return cls(
            id=_text(data.get("id")),
            text=text,
            translation=text if translation is None else _text(translation),
            status=_text(data.get("status")) or STATUS_TRANSLATED,
            marked_translation=_text(data.get("marked_translation")),
        )


@dataclass
class ReviewItem:
    """One place ``write`` wants a person to look at, listed in the task's review list."""

    #: Why, in a sentence a user understands (「竖排文本框中放入了西文」).
    reason: str
    #: The ``TextUnit.id`` it concerns; its source text is shown next to the reason.
    id: str = ""
    #: Where, for a person (「第 3 页 · 标题」); the unit's ``context`` when empty.
    context: str = ""
    #: True when the output is usable as it is: listed as a plain note, not counted as 「需复核」.
    note: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"reason": self.reason, "id": self.id, "context": self.context, "note": self.note}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReviewItem:
        data = _mapping(data, "ReviewItem")
        return cls(
            reason=_text(data.get("reason")), id=_text(data.get("id")), context=_text(data.get("context")),
            note=data.get("note") is True,
        )


@dataclass
class OutputFile:
    """What ``write`` produced."""

    path: str
    #: Units the adapter itself marked for review while writing (usually 0).
    #: With ``review_items`` the larger of the two counts.
    review_count: int = 0
    #: What to review and why, one entry per place (``ReviewItem`` or a dict
    #: with the same keys).  An entry without a reason is dropped.
    review_items: list[ReviewItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "review_count": int(self.review_count),
            "review_items": [
                (item if isinstance(item, ReviewItem) else ReviewItem.from_dict(item)).to_dict()
                for item in self.review_items
            ],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OutputFile:
        data = _mapping(data, "OutputFile")
        items = [ReviewItem.from_dict(item) for item in data.get("review_items") or []]
        return cls(
            path=_text(data.get("path")),
            review_count=int(data.get("review_count") or 0),
            review_items=[item for item in items if item.reason.strip()],
        )


@dataclass
class OptionSpec:
    """A switch the page shows under 运行设置; same fields as the app's descriptor."""

    key: str
    label: dict[str, str]
    default: bool = False
    help: dict[str, str] = field(default_factory=dict)
    #: Only ``"toggle"`` for now.
    kind: str = "toggle"

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "label": dict(self.label),
            "help": dict(self.help),
            "default": self.default,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OptionSpec:
        data = _mapping(data, "OptionSpec")
        return cls(
            key=_text(data.get("key")),
            label=_localized(data.get("label")),
            default=bool(data.get("default", False)),
            help=_localized(data.get("help")),
            kind=_text(data.get("kind")) or "toggle",
        )
