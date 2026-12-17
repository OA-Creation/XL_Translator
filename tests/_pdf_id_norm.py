"""Normalise random PDF trailer ``/ID`` entries for byte-identical test comparisons.

PyMuPDF writes each 16-byte half of the trailer ``/ID`` array as either a hex
string (``<HEX>``) or, when enough bytes are printable, a PDF literal string
(``(...)`` with backslash escapes such as ``\\(``, ``\\)``, and ``\\\\``).
"""

from __future__ import annotations

import re

_ID_PART = rb"(?:<[0-9A-Fa-f]*>|\((?:\\.|[^\\)])*\))"
_PDF_ID_RE = re.compile(
    rb"/ID\s*\[\s*" + _ID_PART + rb"\s*" + _ID_PART + rb"\s*\]",
    re.DOTALL,
)


def strip_pdf_id(data: bytes) -> bytes:
    """Replace trailer ``/ID [...]`` (hex or escaped literal strings) with ``/ID[]``."""
    return _PDF_ID_RE.sub(b"/ID[]", data)
