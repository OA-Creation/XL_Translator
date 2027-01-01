"""Reading and writing back a text file in the encoding it came in.

Shared by the bundled text-based adapters (「文本」, 「字幕」).  Standard library only.

``read_text_file`` recognises UTF-8 (with or without a byte-order mark),
UTF-16 with a byte-order mark and GB18030 (which covers GBK and GB2312).  A
GB18030 file is written back as UTF-8 with a byte-order mark: translations
often hold characters a GBK editor cannot show (French accents and the like),
and every editor recognises UTF-8 with a byte-order mark.

Almost any pair of bytes is *some* GB18030 character, so text saved as Big5,
Shift-JIS, EUC-KR, UTF-16 without a mark or a Western code page often decodes as
GB18030 without an error, into nonsense.  ``_reads_as_chinese`` tells the two
apart; nonsense is refused like any other unknown encoding, never translated.
"""

from __future__ import annotations

import codecs
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path


@dataclass
class TextSource:
    text: str
    #: The encoding ``encode`` writes with.
    encoding: str
    #: The byte-order mark ``encode`` puts in front (empty for none).
    bom: bytes

    def encode(self, text: str) -> bytes:
        return self.bom + text.encode(self.encoding)


#: Control characters no text file holds (tab, line ends, form feed, end-of-file and escape are fine).
_CONTROL = re.compile("[\x00-\x08\x0e-\x19\x1c-\x1f]")
_HANZI = "\u4e00-\u9fff\ue000-\uf8ff"
_HANZI_RUN = re.compile(f"[{_HANZI}]+")
_BESIDE_A_LETTER = re.compile(f"(?<=[A-Za-z])[{_HANZI}]|[{_HANZI}](?=[A-Za-z])")
_BETWEEN_LETTERS = re.compile(f"(?<=[A-Za-z])[{_HANZI}](?=[A-Za-z])")
_LATIN = re.compile("[A-Za-z]")
_HIRAGANA = re.compile("[\u3041-\u3093]")
#: The syllables Korean uses most, and the characters Chinese uses most (both scripts).
_COMMON_HANGUL = frozenset("이다는을의에가고하로지한를사기은도시자니인정수어대서리해스나일")
_COMMON_HANZI = frozenset(
    "的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会可主发年动同工也能下过子说产种面而方后多定行学法所经"
    "這為個國時來們對會發動過說產種後學經请須须全使输入輸選选擇择值文件名字系统數据数安"
)


def _gb2312_lead(char: str) -> int:
    """First byte of the character in GB2312 (up to 0xD7: the everyday ones), 0 if it has none."""
    try:
        return char.encode("gb2312")[0]
    except UnicodeEncodeError:
        return 0


def _everyday_traditional(char: str) -> bool:
    try:
        return char.encode("big5")[0] <= 0xC6
    except UnicodeEncodeError:
        return False


def _reads_as_korean(raw: bytes, hanzi: Counter[str]) -> bool:
    """Every Hangul syllable has the two bytes of an everyday hanzi: compare how usual each reading is."""
    try:
        letters = [char for char in raw.decode("euc_kr") if not char.isascii() and char.isalpha()]
    except UnicodeDecodeError:
        return False
    if len(letters) != sum(hanzi.values()) or not all("\uac00" <= char <= "\ud7a3" for char in letters):
        return False
    # "档案盒、档案柜" is all Hangul too: a few characters prove nothing, nor does one repeated word.
    syllables = set(letters)
    korean = len(syllables & _COMMON_HANGUL)
    return korean >= 3 and 6 * korean >= len(syllables) and korean > len(_COMMON_HANZI & hanzi.keys())


def _reads_as_chinese(raw: bytes, text: str) -> bool:
    """Whether ``text``, ``raw`` decoded as GB18030, is Chinese and not another encoding read wrongly.

    Only clear cases are turned away; a few characters can be anything and pass.
    """
    if _CONTROL.search(text):  # UTF-16 without its mark
        return False
    runs = _HANZI_RUN.findall(text)
    hanzi = Counter("".join(runs))
    total = sum(hanzi.values())
    if not total:
        return True
    leads = {char: _gb2312_lead(char) for char in hanzi}
    usual = sum(count for char, count in hanzi.items() if leads[char] or _everyday_traditional(char))
    if 2 * usual < total:  # Big5, Shift-JIS, most Western text: rare and private-use characters
        return False
    everyday = sum(
        count
        for char, count in hanzi.items()
        if 0 < leads[char] <= 0xD7 or (not leads[char] and _everyday_traditional(char))
    )
    if total >= 4 and 4 * everyday < total:  # Cyrillic, Greek
        return False
    if 3 * len(_HIRAGANA.findall(text)) > total:  # EUC-JP keeps its kana when read as GB18030
        return False
    if all(len(run) == 1 for run in runs) and len(_LATIN.findall(text)) >= 4 * total:
        # "pr\xe9sent" in a Western code page: lone hanzi stuck to Latin letters, mostly in
        # the middle of a word ("Excel表" and "PDF版" are ordinary Chinese).
        if len(_BESIDE_A_LETTER.findall(text)) == total and 2 * len(_BETWEEN_LETTERS.findall(text)) >= total:
            return False
    return not _reads_as_korean(raw, hanzi)


def read_text_file(path: str | Path) -> TextSource:
    raw = Path(path).read_bytes()
    if raw.startswith(codecs.BOM_UTF8):
        return TextSource(raw[len(codecs.BOM_UTF8):].decode("utf-8"), "utf-8", codecs.BOM_UTF8)
    for bom, encoding in ((codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")):
        if raw.startswith(bom):
            return TextSource(raw[len(bom):].decode(encoding), encoding, bom)
    if 4 * raw.count(0) <= len(raw):  # more zero bytes than that: UTF-16 without its mark
        try:
            return TextSource(raw.decode("utf-8"), "utf-8", b"")
        except UnicodeDecodeError:
            pass
    try:
        text = raw.decode("gb18030")
    except UnicodeDecodeError:
        text = None
    if text is None or not _reads_as_chinese(raw, text):
        raise ValueError("无法识别文件编码，请将文件另存为 UTF-8 后再试。")
    return TextSource(text, "utf-8", codecs.BOM_UTF8)
