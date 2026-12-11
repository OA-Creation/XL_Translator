"""Decide per row whether to translate, keep, or send to review; translate the
rest through a caller-supplied engine; record where every final string came from.

decision        meaning
--------------  -------------------------------------------------------------
write           translated text will replace the source
keep_source     source stays (numbers, codes, already in the target language,
                model returned it unchanged)
review          source stays and a human should look (bad OCR, model issue)

The target language is any language whose text is written letter after letter
(core/pdf_vector/fonts.py); whether a line is already in the target language
follows CAD (core.text_language.classify_text_language).  The source may be any
language the PDF text layer holds, Chinese included.  Outline lettering is read
by Tesseract (Latin script, checked against word lists) or by the PP-OCR models
of the text recognition component (Chinese, Japanese and Latin script, with language
packs Korean, Cyrillic and Arabic; lines in those scripts other than Latin are checked
on the model's own character probabilities).

translation_source: model | memory | glossary | retained_identifier | retained_numeric | retained_formula
                    | retained_by_model | none

With a ``memory`` (core.term_session.DocumentTermMemory) the page follows the
same translation-memory rules as Excel / Word: whole labels found in the
memory are reused, set translations are attached to each batch and checked,
and rows whose translation still misses a set translation are written but
listed for review (``term_review``).
"""
from __future__ import annotations

import gzip
import inspect
import io
import re
import subprocess
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from core.text_language import (
    NON_LATIN_SCRIPT_RE,
    TARGET,
    classify_text_language,
    is_residual_foreign_text,
    target_script_pattern,
)

from .common import norm_text, numbers


# ── A-04：PDF 伪乱码文本层探针 & 旋转扫描页扶正/还原 ──────────────────────────

_CID_TOKEN_RE = re.compile(r"\(cid:\d+\)", re.IGNORECASE)
_VALID_ROTATIONS = frozenset({0, 90, 180, 270})
_ALLOWED_CONTROL_CHARS = frozenset({"\t", "\n", "\r", "\f", "\v"})


@dataclass(frozen=True)
class TextLayerHealth:
    """PDF 页面提取文本层的健康度评估结果（纯本地零开销启发式）。"""

    is_garbled: bool = False
    reason: str = ""
    pua_ratio: float = 0.0
    control_ratio: float = 0.0
    unmapped_ratio: float = 0.0
    cid_count: int = 0


def _is_pua_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0xE000 <= cp <= 0xF8FF
        or 0xF0000 <= cp <= 0xFFFFD
        or 0x100000 <= cp <= 0x10FFFD
    )


def _is_bad_control_char(ch: str) -> bool:
    if ch in _ALLOWED_CONTROL_CHARS:
        return False
    cp = ord(ch)
    if cp < 0x20 or 0x7F <= cp <= 0x9F:
        return True
    return unicodedata.category(ch) in {"Cc", "Cn", "Cs"}


def assess_text_layer_health(
    text: str,
    *,
    unmapped_glyph_ratio: float = 0.0,
) -> TextLayerHealth:
    """检测 PDF 伪乱码文本层（PUA 私用区占比异常、控制字符乱码、缺失 ToUnicode / CID 映射）。

    命中伪文本层时返回 ``is_garbled=True``，供路由层静默切入图像/OCR 翻译管线。
    """
    raw = str(text or "")
    unmapped = max(0.0, min(1.0, float(unmapped_glyph_ratio or 0.0)))
    cid_matches = _CID_TOKEN_RE.findall(raw)
    cid_count = len(cid_matches)
    stripped = _CID_TOKEN_RE.sub("", raw)
    non_ws = [ch for ch in stripped if not ch.isspace()]
    total = len(non_ws)

    if unmapped >= 0.20 and (total >= 10 or cid_count >= 3):
        return TextLayerHealth(
            is_garbled=True,
            reason="missing_tounicode",
            unmapped_ratio=unmapped,
            cid_count=cid_count,
        )

    if cid_count >= 3 and (total < 10 or cid_count * 6 >= total):
        return TextLayerHealth(
            is_garbled=True,
            reason="cid_unmapped",
            unmapped_ratio=unmapped,
            cid_count=cid_count,
        )

    if total < 10:
        return TextLayerHealth(
            is_garbled=False,
            unmapped_ratio=unmapped,
            cid_count=cid_count,
        )

    pua_or_repl = sum(1 for ch in non_ws if _is_pua_char(ch) or ch == "\ufffd")
    ctrl = sum(1 for ch in non_ws if _is_bad_control_char(ch))
    pua_ratio = pua_or_repl / total
    control_ratio = ctrl / total

    if pua_ratio >= 0.20 or (pua_or_repl >= 5 and pua_ratio >= 0.15):
        return TextLayerHealth(
            is_garbled=True,
            reason="pua_overflow",
            pua_ratio=pua_ratio,
            control_ratio=control_ratio,
            unmapped_ratio=unmapped,
            cid_count=cid_count,
        )

    if control_ratio >= 0.15 or (ctrl >= 5 and (pua_or_repl + ctrl) / total >= 0.15):
        return TextLayerHealth(
            is_garbled=True,
            reason="control_garbage",
            pua_ratio=pua_ratio,
            control_ratio=control_ratio,
            unmapped_ratio=unmapped,
            cid_count=cid_count,
        )

    # 编码偏移型乱码（缺 ToUnicode 时整页映射成 ASCII 标点/符号杂串，如 `#$%&'()*` 混字母）。
    if total >= 30 and not NON_LATIN_SCRIPT_RE.search(stripped):
        ascii_non_ws = [ch for ch in non_ws if ch.isascii()]
        if len(ascii_non_ws) >= 0.9 * total:
            non_alnum = sum(1 for ch in ascii_non_ws if not ch.isalnum())
            alpha_words = [w for w in WORD_RE.findall(stripped) if len(w) >= 3 and not garbage_word(w)]
            word_chars = sum(len(w) for w in alpha_words)
            if non_alnum / len(ascii_non_ws) > 0.45 and word_chars / len(ascii_non_ws) < 0.15:
                return TextLayerHealth(
                    is_garbled=True,
                    reason="encoding_gibberish",
                    pua_ratio=pua_ratio,
                    control_ratio=control_ratio,
                    unmapped_ratio=unmapped,
                    cid_count=cid_count,
                )

    return TextLayerHealth(
        is_garbled=False,
        pua_ratio=pua_ratio,
        control_ratio=control_ratio,
        unmapped_ratio=unmapped,
        cid_count=cid_count,
    )


def is_garbled_text_layer(text: str, *, unmapped_glyph_ratio: float = 0.0) -> bool:
    """便捷判断：文本层是否为缺失 ToUnicode / PUA / 控制符导致的假文本层。"""
    return assess_text_layer_health(text, unmapped_glyph_ratio=unmapped_glyph_ratio).is_garbled


def normalize_rotation_angle(angle: int) -> int:
    """将任意整数角度归一为顺时针 0/90/180/270。"""
    normalized = int(angle or 0) % 360
    return normalized if normalized in _VALID_ROTATIONS else 0


def straighten_scan_image(image, rotation_cw: int):
    """将顺时针歪斜 ``rotation_cw`` 度（90/180/270）的扫描页图逆时针扶正至 0°。"""
    angle = normalize_rotation_angle(rotation_cw)
    if angle == 0:
        return image
    # Pillow.Image.rotate 为逆时针角度：内容顺时针偏 90° 时逆时针转 90° 即扶正。
    return image.rotate(angle, expand=True)


def restore_scan_image(image, rotation_cw: int):
    """将扶正后翻译完成的页图还原回原始 ``rotation_cw`` 几何方向。"""
    angle = normalize_rotation_angle(rotation_cw)
    if angle == 0:
        return image
    return image.rotate(-angle, expand=True)


def _tesseract_osd_rotation(image, tesseract: str) -> int:
    """调用本地 Tesseract OSD (`--psm 0`) 检测扫描页顺时针旋转角，失败或低置信度返回 0。"""
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="PNG")
    try:
        proc = subprocess.run(
            [tesseract, "stdin", "stdout", "--psm", "0"],
            input=buf.getvalue(),
            capture_output=True,
            timeout=10,
            check=False,
        )
    except Exception as exc:  # noqa: BLE001 - optional local probe
        logger.debug(f"[PDF] Tesseract OSD 方向检测失败：{exc!r}")
        return 0
    output = (proc.stdout or b"").decode("utf-8", errors="ignore") + "\n" + (proc.stderr or b"").decode("utf-8", errors="ignore")
    rot_match = re.search(r"Rotate:\s*(\d+)", output)
    conf_match = re.search(r"Orientation confidence:\s*([0-9.]+)", output)
    if not rot_match:
        return 0
    rotate_to_upright = normalize_rotation_angle(int(rot_match.group(1)))
    confidence = float(conf_match.group(1)) if conf_match else 0.0
    if rotate_to_upright == 0 or confidence < 1.5:
        return 0
    # Tesseract `Rotate` 表示顺时针旋转多少度才能扶正；换算成内容当前的顺时针偏角：
    # Rotate=90 (需顺时针转 90° 扶正) => 内容当前是顺时针偏 270° (即逆时针偏 90°)。
    return normalize_rotation_angle(360 - rotate_to_upright)


def _ocr_orientation_score(rows: list[dict]) -> tuple[float, int, int]:
    """评估一次 OCR 读出结果作为「正向水平排布文字」的得分：(总分, 水平行数, 竖直行数)。"""
    total = 0.0
    horiz = 0
    vert = 0
    for row in rows:
        text = str(row.get("source_text") or "").strip()
        if not text:
            continue
        letters = sum(1 for ch in text if ch.isalpha())
        if letters < 2:
            continue
        score = float(row.get("ocr_score") or 0.0)
        box = row.get("display_box") or [0, 0, 0, 0]
        if len(box) == 4:
            bw = abs(float(box[2]) - float(box[0]))
            bh = abs(float(box[3]) - float(box[1]))
            if bh > bw * 1.35 and letters >= 3:
                vert += 1
                total += score * letters * 0.25
                continue
        horiz += 1
        total += score * letters
    return total, horiz, vert


def detect_scan_image_rotation(
    image,
    *,
    ocr_reader: Callable[..., list[dict]] | None = None,
    tesseract: str | None = None,
) -> int:
    """纯本地检测扫描页图像的顺时针旋转角度（0 / 90 / 180 / 270）。

    优先使用 Tesseract OSD；若有本地 ``ocr_reader``（PP-OCR），在 0° 识别质量偏低或
    行框呈竖排时对比 90°/180°/270° 置信度，择优返回顺时针偏角（供 ``straighten_scan_image`` 扶正）。
    """
    if image is None:
        return 0
    if tesseract:
        angle = _tesseract_osd_rotation(image, tesseract)
        if angle in {90, 180, 270}:
            return angle
    if ocr_reader is None:
        return 0
    try:
        thumb = image.convert("L")
        long_edge = max(thumb.size)
        if long_edge > 1200:
            ratio = 1200.0 / long_edge
            thumb = thumb.resize((max(1, int(thumb.width * ratio)), max(1, int(thumb.height * ratio))))
        rows0 = ocr_reader(thumb) or []
        score0, horiz0, vert0 = _ocr_orientation_score(rows0)
        mean0 = (
            sum(float(r.get("ocr_score") or 0.0) for r in rows0) / len(rows0)
            if rows0
            else 0.0
        )
        # 0° 已清晰可读且以水平行为主时直接跳过旋转探测，零额外耗时。
        if horiz0 >= 3 and mean0 >= 0.80 and vert0 <= horiz0:
            return 0
        best_angle = 0
        best_score = score0
        for candidate in (90, 270, 180):
            rotated = straighten_scan_image(thumb, candidate)
            cand_rows = ocr_reader(rotated) or []
            cand_score, cand_horiz, _cand_vert = _ocr_orientation_score(cand_rows)
            if cand_horiz >= 2 and cand_score > best_score * 1.25 and cand_score >= 6.0:
                best_score = cand_score
                best_angle = candidate
        return best_angle
    except Exception as exc:  # noqa: BLE001 - orientation probe never breaks rendering
        logger.debug(f"[PDF] 本地扫描页方向探测失败，保持 0°：{exc!r}")
        return 0

PROMPT = (
    "你在翻译工程图纸（建筑、结构、机电、消防）上的标注。把每条{src}原文逐条翻译成{dst}工程术语。"
    "保留所有数字、单位、钢筋符号、字母代号、构件编号、比较符号、邮箱、电话、地址和公司名。"
    "缩写和代号（如 HA12、PCF、BAES）原样保留。"
    "如果某条原文是 OCR 识别错误产生的无意义字符，原样返回，不要猜测。"
    "只返回与输入一一对应的译文，不添加解释。"
)
CODE_MIN_SCORE = 0.85
WORD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+")
VOWELS = set("aeiouyàâäéèêëîïôöùûüÿAEIOUYÀÂÄÉÈÊËÎÏÔÖÙÛÜŸ")


def wordlike(tok: str) -> bool:
    return len(tok) >= 4 or (len(tok) == 3 and any(c.islower() for c in tok))


def garbage_word(tok: str) -> bool:
    if not any(c in VOWELS for c in tok):
        return True
    if re.search(r"(.)\1\1", tok.casefold()):
        return True
    if re.search(r"[^aeiouyàâäéèêëîïôöùûüÿ\W\d]{5,}", tok.casefold()):
        return True
    # mixed case inside a word (eEeS) is typical OCR noise
    inner = tok[1:]
    return any(c.isupper() for c in inner) and any(c.islower() for c in inner)


LEX_DIR = Path(__file__).resolve().parent / "lexicon"
_LEX: dict = {}


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def lexicon(lang: str) -> set:
    """Word list exported from Tesseract's own language dictionary."""
    if lang not in _LEX:
        f = LEX_DIR / f"{ {'fr': 'fra', 'en': 'eng'}.get(lang, lang) }.words.txt.gz"
        words = set()
        if f.exists():
            with gzip.open(f, "rt", encoding="utf-8") as fh:
                for w in fh.read().split():
                    words.add(strip_accents(w.casefold()))
        _LEX[lang] = words
    return _LEX[lang]


def in_lexicon(tok: str, lang: str) -> bool:
    return strip_accents(tok.casefold()) in lexicon(lang)


# PP-OCR reads (core.pdf_vector.cjk_ocr) of Chinese / Japanese lines: the model's
# own character probabilities stand in for the word lists used on Latin script.
CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")
# 语言包读出的韩文、西里尔文、阿拉伯文（core.ppocr_engine.PACK_SCRIPTS）也一样：
# 查不了词表，看模型自己的把握。
SCRIPT_READ_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff"
                            r"\uac00-\ud7af\u1100-\u11ff\u3130-\u318f\u0400-\u04ff\u0600-\u06ff\u0750-\u077f]")
# Measured on real drawings with a text layer as the answer (2026-10): of the lines
# that would be translated, those under 0.9 were mostly misread (5 of 8), and a
# character under 0.6 marks a likely look-alike (「压」 read as 「分」).
CJK_MIN_SCORE = 0.9         # whole line
CJK_MIN_CHAR = 0.6          # any one character
CJK_SINGLE_MIN = 0.95       # a lone character: as often a symbol read as one
OPERATOR_MIN = 0.9
# a lone character that is as likely a drawing symbol (a square, a cross, a bar, an arrow)
SYMBOL_LIKE = set("口囗回田日目一二三十丁丨工土士王干川人八入乙了卜冂凵匚亅中个丫")


def _classify_cjk_read(row: dict, t: str) -> tuple[str, str]:
    words = row.get("words") or []
    score = row.get("ocr_score") or 0.0
    probs = [w["score"] for w in words if SCRIPT_READ_RE.search(w["text"])]
    if score < CJK_MIN_SCORE or (probs and min(probs) < CJK_MIN_CHAR):
        return "review", "low_ocr_confidence"
    letters = [c for c in t if c.isalpha()]
    if len(letters) == 1:
        if letters[0] in SYMBOL_LIKE:
            return "keep_source", "retained_identifier"
        if score < CJK_SINGLE_MIN:
            return "review", "ocr_short_fragment"
    if re.search(r"[<>≤≥]", t):
        signs = [w["score"] for w in words if re.search(r"[<>≤≥]", w["text"])]
        if not signs or min(signs) < OPERATOR_MIN:
            return "review", "ocr_operator_uncertain"
    for w in words:
        tok = w["text"]
        if any(c.isdigit() for c in tok) and any(c.isalpha() or c in "x×%*" for c in tok) and w["score"] < CODE_MIN_SCORE:
            return "review", "ocr_code_uncertain"
    return "translate", "candidate"


#: 夹在数字、编号之间、本身要译的短词（「20 à 25%」「CL08. à CL11.」「5 to 10 mm」）：只有这几个字母，
#: 按「三个字母以上才算词」会把整行当成代号原样留下，译文里留着法文「à」。按原文语言取；认不出语言时用全部。
RANGE_WORDS = {
    "fr": {"à", "au", "et", "ou"},
    "en": {"to", "or"},
    "es": {"a", "al", "y", "o"},
    "pt": {"a", "e", "ou"},
    "it": {"a", "e", "o"},
}


def _range_word(tokens: list[str], lang: str) -> bool:
    """这一行里有一个夹在数字或编号之间的连接短词（不在行首行尾、两边都有数字）。"""
    from core.internal_switches import PDF_INPLACE_RANGE_WORDS, is_enabled

    if not is_enabled(PDF_INPLACE_RANGE_WORDS):
        return False
    words = RANGE_WORDS.get(str(lang or "").split("-")[0].casefold())
    if words is None:
        words = set().union(*RANGE_WORDS.values())
    for k, tok in enumerate(tokens):
        if 0 < k < len(tokens) - 1 and tok in words:
            if any(c.isdigit() for c in tokens[k - 1]) and any(c.isdigit() for c in tokens[k + 1]):
                return True
    return False


def classify(row: dict, min_ocr: float, lang: str = "fr", strong_texts: set | None = None,
             target_lang: str = "zh") -> tuple[str, str]:
    t = row["source_text"]
    if not any(c.isalpha() for c in t):
        return "keep_source", "retained_numeric"
    if row.get("formula"):
        # 整截都是公式（core.pdf_vector.extract._formula_only）：照原样留着
        return "keep_source", "retained_formula"
    words = [w for w in WORD_RE.findall(t) if wordlike(w)]
    if not words and not NON_LATIN_SCRIPT_RE.search(t):
        if row.get("origin") != "ocr" and _range_word(t.split(), lang):
            return "translate", "candidate"
        return "keep_source", "retained_identifier"
    if classify_text_language(t, target_lang) == TARGET:
        # 已是目标语言（中文图纸译成中文时的中文标注、法文图纸里的法文）；拿不准的照常翻译
        return "keep_source", "already_target"
    if row.get("origin") == "ocr" and row.get("engine") == "ppocr" and SCRIPT_READ_RE.search(t):
        return _classify_cjk_read(row, t)
    if row.get("origin") == "ocr":
        score = row.get("ocr_score") or 0.0
        bad = sum(garbage_word(w) for w in words)
        if bad * 2 >= len(words) + 1 or (bad and len(words) <= 1):
            return "review", "ocr_garbage"
        if score < min_ocr:
            return "review", "low_ocr_confidence"
        # OCR cannot tell '<' from '≤' reliably on drawings; a wrong comparison
        # sign changes the engineering meaning, so these lines stay as drawn
        if re.search(r"[<>≤≥]", t):
            return "review", "ocr_operator_uncertain"
        # codes and numbers are copied into the translation verbatim, so an
        # OCR misread (BYC -> BYZ, x -> %) would become a new error on the sheet
        for w in row.get("words") or []:
            tok = w["text"]
            if any(c.isdigit() for c in tok) and any(c.isalpha() or c in "x×%*" for c in tok) and w["score"] < CODE_MIN_SCORE:
                return "review", "ocr_code_uncertain"
        long_words = [w for w in words if len(w) >= 4]
        if not long_words:
            if re.search(r"[\d=@#/]", t) and score >= 0.6:
                return "keep_source", "retained_identifier"
            return "review", "ocr_short_fragment"
        hits = sum(in_lexicon(w, lang) for w in long_words)
        lex_ok = hits * 2 >= len(long_words)
        repeated = strong_texts is not None and norm_text(t).casefold() in strong_texts
        if int(row.get("display_rotation", 0)) % 180 != 0:
            # sideways reads of horizontal text give confident junk
            if not lex_ok or score < 0.6:
                return "review", "ocr_rotated_unverified"
        elif not (lex_ok or score >= 0.9 or repeated or (score >= 0.8 and max(map(len, long_words)) >= 7)):
            return "review", "ocr_not_in_lexicon"
    return "translate", "candidate"


def harmonize(rows: list[dict], lang: str = "fr") -> int:
    """Repeated labels: a one-off read that is one edit away from a label read
    the same way at least twice elsewhere (same type size) takes that text.
    Catches real-word OCR swaps ('Haut' -> 'faut', 'Fosse' -> 'Fusse')."""
    from collections import Counter
    from difflib import SequenceMatcher

    ocr = [r for r in rows if r.get("origin") == "ocr"]
    cnt = Counter(norm_text(r["source_text"]) for r in ocr)
    common = [t for t, n in cnt.items() if n >= 2 and len(t) >= 4]
    changed = 0
    for r in ocr:
        t = norm_text(r["source_text"])
        if cnt[t] != 1 or len(t) < 4:
            continue
        best = None
        digits = re.sub(r"\D", "", t)
        tl = [w for w in WORD_RE.findall(t) if len(w) >= 4]
        t_hits = sum(in_lexicon(w, lang) for w in tl)
        for c in common:
            # letters only: never let a neighbour change a number or symbol
            # never adopt a shorter (truncated) read
            if not (len(t) <= len(c) <= len(t) + 2) or re.sub(r"\D", "", c) != digits:
                continue
            if re.sub(r"[A-Za-zÀ-ÿ\s]", "", c) != re.sub(r"[A-Za-zÀ-ÿ\s]", "", t):
                continue
            cl = [w for w in WORD_RE.findall(c) if len(w) >= 4]
            if sum(in_lexicon(w, lang) for w in cl) < max(1, t_hits):
                continue
            ratio = SequenceMatcher(None, t.casefold(), c.casefold()).ratio()
            if ratio >= 0.8 and (best is None or ratio > best[0]):
                best = (ratio, c)
        if best:
            r["ocr_text_original"] = r["source_text"]
            r["source_text"] = best[1]
            r["harmonized"] = True
            changed += 1
    return changed


def _sig(t: str) -> tuple:
    """What two reads must share to be the same label: digits and signs."""
    return (re.sub(r"\D", "", t), "".join(sorted(re.findall(r"[<>≤≥=±%/×x*+-]", t))))


def _letters_key(t: str) -> str:
    # letters of every script count (Chinese labels differ only in their characters)
    return "".join(c for c in strip_accents(t.casefold()) if c.isalnum())


def canonicalize(rows: list[dict]) -> dict[str, str]:
    """Group reads of the same label and pick one text per group.

    OCR returns the same label in slightly different spellings ('200de haut'
    / '200de hau', 'Réservation' / 'Reservation').  Each group is sent to the
    model once and every member gets the same translation.  Reads merge only
    when their digits and signs are identical and their letters are nearly
    identical (short labels must match exactly apart from accents/case), so
    'Coupe A-A' and 'Coupe B-B' or 'Type 1' and 'Type 2' stay separate.
    Near-identical merging is for OCR reads only: text read from the PDF itself
    is exact, and two such labels that differ by one character ('一层平面图（东区）'
    / '一层平面图（西区）') are two labels.
    """
    from collections import Counter
    from difflib import SequenceMatcher

    texts = Counter(norm_text(r["source_text"]) for r in rows)
    score: dict = {}
    exact: set[str] = set()
    for r in rows:
        score.setdefault(norm_text(r["source_text"]), []).append(r.get("ocr_score") or 1.0)
        if r.get("origin") != "ocr":
            exact.add(norm_text(r["source_text"]))
    uniq = sorted(texts, key=lambda t: (-texts[t], -sum(score[t]) / len(score[t]), -len(t)))
    canon_of: dict[str, str] = {}
    heads: list[str] = []
    for t in uniq:
        kt, st = _letters_key(t), _sig(t)
        hit = None
        for h in heads:
            if _sig(h) != st:
                continue
            kh = _letters_key(h)
            if kt == kh:
                hit = h
                break
            short = min(len(kt), len(kh))
            if short < 10 or t in exact or h in exact:
                continue  # short labels: one letter can change the meaning
            ratio = SequenceMatcher(None, kt, kh).ratio()
            truncated = (kh.startswith(kt) or kt.startswith(kh)) and abs(len(kt) - len(kh)) <= 3
            if ratio >= 0.9 or truncated:
                hit = h
                break
        if hit is None:
            heads.append(t)
            canon_of[t] = t
        else:
            canon_of[t] = hit
    # the head of a group is its most frequent read; prefer the longer one on ties
    return canon_of


TranslateFn = Callable[[list[str], str], dict]
ProfileFn = Callable[[list[str]], str]
SOURCE_LANG_NAMES = {"fr": "法语", "en": "英语", "es": "西班牙语", "de": "德语", "it": "意大利语", "pt": "葡萄牙语",
                     "zh": "中文", "ja": "日语", "ko": "韩语", "ru": "俄语", "uk": "乌克兰语", "bg": "保加利亚语",
                     "sr": "塞尔维亚语", "kk": "哈萨克语", "mn": "蒙古语", "ar": "阿拉伯语", "fa": "波斯语", "ur": "乌尔都语"}


def target_language_name(target_lang: str) -> str:
    """提示词里的目标语言：中文按「简体中文」（与以前一样），繁体写明用字，其余按语言列表里的名称。"""
    code = str(target_lang or "").strip()
    if code.lower() in ("", "zh", "zh-cn", "zh-hans"):
        return "简体中文"
    from core.language_registry import get_target_lang_prompt_name

    return get_target_lang_prompt_name(code)


_OPEN, _CLOSE = "(（[［", ")）]］"


def glosses_source(source: str, translation: str) -> bool:
    """译文是「译名(整条原文)」或「整条原文(译名)」：整条原文一字不差地留着，旁边括号里加注。"""
    src = norm_text(source).casefold()
    dst = norm_text(translation).casefold()
    if not src or not any(ch.isalpha() for ch in src) or src == dst:
        return False
    quoted = re.escape(src)
    wrapped = rf"[{re.escape(_OPEN)}]\s*{quoted}\s*[{re.escape(_CLOSE)}]"
    if re.search(rf"^.*\S.*?\s*{wrapped}\s*$", dst):
        return True
    return bool(re.search(rf"^{quoted}\s*[{re.escape(_OPEN)}].*\S.*[{re.escape(_CLOSE)}]$", dst))


def translation_problem(source: str, translation: str, target_lang: str) -> str:
    """译文能不能写回：空串可以；``retained_by_model`` 是模型原样退回或没译成目标语言的
    文字（保留原文），``residual_source`` 是译文里还夹着原文的文字（列进复核）。"""
    if norm_text(translation).casefold() == norm_text(source).casefold():
        return "retained_by_model"
    if glosses_source(source, translation):
        # 「玛丽安娜·路易丝(MARIANNE LOUISE)」：模型自己也觉得这是要原样留下的名字、代码，
        # 只是旁边加了个译名。示例数据里的人名照规矩不译，按原文保留（ICAO 第 87 页）。
        return "retained_by_model"
    pattern = target_script_pattern(target_lang)
    if pattern is not None:
        # 中文、日文、韩文、俄文等：译文里要有目标语言自己的文字（与以前「须含汉字」一样）
        return "" if re.search(pattern, translation) else "retained_by_model"
    if is_residual_foreign_text(translation, target_lang):
        # 译成西文，译文里还留着汉字等原文文字：半截没译
        return "residual_source"
    return ""


def page_rule_problem(source: str, translation: str, target_lang: str) -> str:
    """原位替换在公共规则之外多查的几条：译文里夹着原文、数字、比较符号。

    没过的不再直接列进复核，而是和公共规则没过的一起交给模型复查（core/translation_review）；
    这里返回给模型看的一句话，通过时为空串。"""
    dst = norm_text(translation)
    if not dst or translation_problem(source, dst, target_lang) == "retained_by_model":
        # 模型原样退回、没译成目标语言：页面自己的「再问一次、仍原样就保留」管
        return ""
    if translation_problem(source, dst, target_lang) == "residual_source":
        return "译文里还夹着没翻译的原文文字"
    lost = [n for n in numbers(source, dates=True) if n not in numbers(dst, dates=True)]
    if lost:
        return "原文中的数字在译文里没找到：" + "、".join(dict.fromkeys(lost))
    if sorted(re.findall(r"[<>≤≥=±]", source)) != sorted(re.findall(r"[<>≤≥=±]", dst)):
        return "译文里的比较符号（< > ≤ ≥ = ±）和原文不一致"
    return ""


def takes_extra_check(fn) -> bool:
    """The translate hook takes ``extra_check`` (this page's own rules, reviewed by the
    model together with the shared ones); a wrapper says so with an attribute."""
    if fn is None:
        return False
    if getattr(fn, "takes_extra_check", False):
        return True
    try:
        return "extra_check" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _collect_review(result, accepted: dict | None, rejected: dict | None, drafts: dict | None = None) -> None:
    """The app's service hands back what the model review decided (TranslationResults)."""
    if accepted is not None:
        accepted.update(getattr(result, "review_accepted", None) or {})
    if rejected is not None:
        rejected.update(getattr(result, "rejected", None) or {})
    if drafts is not None:
        drafts.update(getattr(result, "drafts", None) or {})


def supports_resend_unchanged(fn) -> bool:
    """The translate hook takes ``resend_unchanged`` (see _translate_with_retry); a
    wrapper that passes it through says so with a ``resends_unchanged`` attribute."""
    if fn is None:
        return False
    if getattr(fn, "resends_unchanged", False):
        return True
    try:
        return "resend_unchanged" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def takes_source_lang(fn) -> bool:
    """The translate hook takes ``source_lang`` (the page's own source language, so the
    engine's request says "from Chinese" rather than "from auto"); a wrapper that
    passes it through says so with a ``takes_source_lang`` attribute."""
    if fn is None:
        return False
    if getattr(fn, "takes_source_lang", False):
        return True
    try:
        return "source_lang" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _reason(exc: BaseException) -> str:
    """The sentence the run log shows for a failed request (「原位替换：…」).

    It used to read 「ApiKeyTemporarilyUnavailableError: 模型服务持续提示繁忙…」: the
    class name means nothing to the user.  Same rule as the batch notices
    (core.engine_dispatcher.user_facing_batch_reason); the raw error goes to the
    debug log there.
    """
    from core.engine_dispatcher import user_facing_batch_reason
    from core.raw_error_digest import with_raw_digest

    # 这些句子只进运行日志（「原位替换：…」）和这一页的 manifest，括号里带上接口的原话
    # （HTTP 状态码 + 正文开头，已脱敏），反馈 #39 那样的 503 才看得出中转站说了什么。
    return with_raw_digest(user_facing_batch_reason(exc), exc)


def _translate_with_retry(texts: list[str], prompt: str, translate: TranslateFn, errors: list[str],
                          accepted: dict | None = None, rejected: dict | None = None,
                          drafts: dict | None = None, **extra) -> tuple[dict, int]:
    """Texts the service gave up on are left out of the result (the app's
    translate hook drops them, see core/text_translation_service.py); words that
    came back untouched may be a model keeping a name.  Both get one more try
    before we believe it: still missing means "no translation" (review), still
    untouched means the model meant to keep it (company names and addresses
    really do stay)."""
    def needs_another_try(text: str, translated: str | None) -> bool:
        has_words = bool(WORD_RE.search(text)) or bool(NON_LATIN_SCRIPT_RE.search(text))
        return has_words and (not translated or norm_text(translated) == norm_text(text))

    if supports_resend_unchanged(translate):
        # The app's service resends a batch's untouched words as soon as that batch
        # returns, instead of waiting here for the slowest batch first.
        picked: set[str] = set()
        lock = threading.Lock()

        def pick(text: str, translated: str | None) -> bool:
            if not needs_another_try(text, translated):
                return False
            with lock:
                picked.add(text)
            return True

        try:
            raw = translate(texts, prompt, resend_unchanged=pick, **extra) or {}
            _collect_review(raw, accepted, rejected, drafts)
            res = dict(raw)
        except Exception as exc:  # noqa: BLE001 - rows stay in review, the page keeps its source
            errors.append(_reason(exc))
            return {}, 0
        return res, len(picked)
    try:
        raw = translate(texts, prompt, **extra) or {}
        _collect_review(raw, accepted, rejected, drafts)
        res = dict(raw)
    except Exception as exc:  # noqa: BLE001 - rows stay in review, the page keeps its source
        errors.append(_reason(exc))
        return {}, 0
    # 规则没过、复查也没确认的不再问第二次：那不是「没拿到译文」。
    again = [t for t in texts if needs_another_try(t, res.get(t)) and t not in (rejected or {})]
    if again:
        try:
            raw = translate(again, prompt, **extra) or {}
            got = {k: v for k, v in raw.items() if v}
            res.update(got)
            if accepted is not None:
                accepted.update({k: v for k, v in (getattr(raw, "review_accepted", None) or {}).items()})
            if drafts is not None:
                drafts.update(getattr(raw, "drafts", None) or {})
            if rejected is not None:
                for k in got:
                    rejected.pop(k, None)
        except Exception as exc:  # noqa: BLE001
            errors.append(_reason(exc))
    return res, len(again)



def classify_and_translate(rows: list[dict], *, translate: TranslateFn | None, profile: ProfileFn | None = None,
                           source_lang: str = "fr", min_ocr: float = 0.45, glossary: dict | None = None,
                           memory=None, memory_file=None, memory_location: str = "", log=None,
                           target_lang: str = "zh", resume_writer=None, resume_replay=None) -> dict:
    """Fill ``decision``, ``decision_reason``, ``translation`` and
    ``translation_source`` on every row; return a summary.

    ``translate(texts, system_prompt) -> {text: translation}`` and
    ``profile(texts) -> description`` are supplied by the caller (the app's
    configured translation engine), so this module has no engine knowledge.
    """
    gl = {norm_text(k).casefold(): v for k, v in (glossary or {}).items()}
    harmonize(rows, source_lang)
    to_model = []
    strong = {norm_text(r["source_text"]).casefold() for r in rows
              if r.get("origin") == "ocr" and (r.get("ocr_score") or 0) >= 0.9 and int(r.get("display_rotation", 0)) == 0}
    for r in rows:
        dec, why = classify(r, min_ocr, source_lang, strong, target_lang)
        r["classification"] = why
        r["decision"], r["decision_reason"] = dec, why
        r["translation"], r["translation_source"] = r["source_text"], "none"
        if dec == "keep_source":
            r["translation_source"] = why
        elif dec == "translate":
            hit = gl.get(norm_text(r["source_text"]).casefold())
            if hit is not None:
                r.update(translation=hit, translation_source="glossary", decision="write", decision_reason="glossary")
            else:
                to_model.append(r)
    canon = canonicalize(to_model)
    for r in to_model:
        c = canon[norm_text(r["source_text"])]
        r["model_input"] = c
        if c != norm_text(r["source_text"]):
            r["same_label_as"] = c
    from core.translation_core.page_flow import PageCoreFlow
    from core.translation_core.page_job import PageJob

    job = PageJob(rows, to_model, translate, profile, source_lang, target_lang, memory=memory,
                  memory_file=memory_file, memory_location=memory_location, log=log,
                  resume_writer=resume_writer, resume_replay=resume_replay,
                  resume_file=str(memory_file or ""))
    PageCoreFlow().translate(job)
    outcome = {"errors": job.errors, "scene": job.scene, "retried": job.retried, "from_memory": job.from_memory}
    errors, scene, retried, from_memory = (outcome["errors"], outcome["scene"], outcome["retried"],
                                           outcome["from_memory"])

    def count(key):
        c: dict = {}
        for r in rows:
            c[r[key]] = c.get(r[key], 0) + 1
        return dict(sorted(c.items(), key=lambda kv: -kv[1]))

    return {"decision": count("decision"), "decision_reason": count("decision_reason"),
            "translation_source": count("translation_source"), "candidate_rows": len(to_model),
            "unique_requests": len({r["model_input"] for r in to_model}),
            "merged_variants": sum(1 for r in to_model if r.get("same_label_as")),
            "scene_profile": scene, "retried_unchanged": retried, "errors": errors[:5],
            "memory_hits": len(from_memory), "term_review": sum(1 for r in rows if r.get("term_review")),
            "review_accepted": sum(1 for r in to_model if r["decision_reason"] == "model_review_accepted"),
            "review_draft": sum(1 for r in to_model if r["decision_reason"] == "model_review_draft")}
