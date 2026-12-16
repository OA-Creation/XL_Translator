"""Normalise PDF text extracted via PyMuPDF across platform system fonts.

On Windows, system CJK TrueType fonts (such as SimHei / Microsoft YaHei) map
multiple Unicode codepoints to the same glyph ID (U+0020 and U+00A0 share the
space glyph; U+00B7 and U+2219 share the middle-dot glyph). When PyMuPDF
builds the PDF ``/ToUnicode`` CMap by inverting the font cmap, the higher
codepoint wins, so ``page.get_text()`` returns U+00A0 or U+2219 even though
the rendered PDF glyphs are identical.
"""

from __future__ import annotations

_PDF_TEXT_TRANS = str.maketrans({
    "\u00a0": " ",       # NO-BREAK SPACE -> ASCII space
    "\u202f": " ",       # NARROW NO-BREAK SPACE -> ASCII space
    "\u2219": "\u00b7",  # BULLET OPERATOR -> MIDDLE DOT
})


def normalise_pdf_text(text: object) -> str:
    """Normalise font-cmap-aliased characters in PyMuPDF-extracted text."""
    return str(text).translate(_PDF_TEXT_TRANS)
