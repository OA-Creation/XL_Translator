"""「原位替换文字（保留矢量）」Beta：把 PDF 的一页在原位换成译文。

一页的流程：取出这一页 → 读文字（文字层 + 可选的 Tesseract 识别画成线条的
字）→ 分类、去重、写图纸说明、翻译 → 删掉原文字形、按原字号和颜色写译文 →
自检。自检不过的页不交付，调用方保留原页。

译成哪种语言都行，只要那种文字是一个字一个字从左往右写的（fonts.target_supported）；
放不下时按图纸共用的那套比例缩小、再换行（core.drawing.FitSettings）。原文能从文字层
读到的，中文也照样翻。画成线条的字：文字识别组件装的是 PP-OCR 时中文、日文和西文都认
（core.ppocr_component）；只有 Tesseract 时只认拉丁字母（只带了西文的识别数据）。
原文是认不了的文字（只有 Tesseract 时的中日文，韩文、俄文、阿拉伯文等）时不跑识别。

PDF 的读写用 PyMuPDF（AGPL-3.0，沿用其原许可，见 THIRD_PARTY_NOTICES.md），它属于「PDF 处理组件」，不随安装包分发。
"""
from __future__ import annotations

import os
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from loguru import logger

from core.key_info_check import REVIEW_PROBLEM
from core.drawing import FitSettings, default_fit_settings
from core.formats.pdf.pdf_layers import copy_page
from core.formats.pdf.pdf_parse_cache import get_or_build_pdf_page_extract
from core.formats.pdf.ppocr_component_install import PACK_FOR_LANG
from core.text_language import NON_LATIN_LANGS

from . import extract, qa, writeback
from .classify import ProfileFn, TranslateFn, classify_and_translate
from .common import fitz, write_json
from .fonts import SANS, FontSet
from .hidden_text import drop_hidden_text
from .form_fields import has_form_fields, without_form_fields
from .user_unit import put_user_unit, take_user_unit, working_dpi

LogFn = Callable[[str, str], None]
# report(step, done, total, **info): where the page is, for the task's progress
# bar and run log.  Steps: "ocr" (tiles read, done/total), "read" (text read:
# rows, native, ocr, seconds), "write" (translations in: written back, then checked).
ReportFn = Callable[..., None]

# Which Tesseract languages to read with, by document language.
_OCR_LANGS = {"fr": "fra+eng", "en": "eng", "es": "spa+eng", "de": "deu+eng", "it": "ita+eng", "pt": "por+eng"}

# 识别画成线条的字：Tesseract 只带了西文的识别数据，文字识别组件（PP-OCR）认中文、日文
# 和拉丁字母。原文是别的文字（韩文、俄文、阿拉伯文……）时，读出来的是长得像的拉丁字母
# （ОХРАНА 读成 OXPAHA，把握还是满分），拿去翻只会翻错：这些字不读，保留原样。
_READER_SCRIPTS = frozenset({"zh", "ja"})
# 装了语言包时这些文字也能读
_PACKS = PACK_FOR_LANG


def ocr_languages(source_lang: str, installed: list[str] | None) -> str:
    wanted = _OCR_LANGS.get(source_lang, "eng+fra")
    if installed is None:
        return wanted
    have = [lang for lang in wanted.split("+") if lang in installed]
    return "+".join(have) or ("eng" if "eng" in installed else "")


@dataclass
class InplaceHooks:
    """What the PDF task hands to the in-place pages: the app's translation
    engine (as plain callables), and the OCR component if the user has it."""
    translate: TranslateFn | None
    profile: ProfileFn | None = None
    tesseract: str | None = None
    tesseract_languages: list[str] | None = None
    source_lang: str = "auto"
    ocr_wanted: bool = True
    # 文字识别组件里的 PP-OCR（中文、日文和西文）：``reader(gray, progress) -> rows``，
    # 见 core.ppocr_component。有它时不用 Tesseract。
    ocr_reader: Callable[..., list[dict]] | None = None
    # 记忆库（core.term_session.DocumentTermMemory）：与 Excel / Word 同一套规则。
    memory: object | None = None
    # 最近一次请求失败的原因（一句人话，core.nothing_translated.failed_request_reason）：
    # 送去翻译的全部失败时，文件的失败提示写这个原因，与 Word、PPT 相同。
    last_failure_reason: Callable[[], str] | None = None
    # 段落重排（BabelDOC，core/pdf_babeldoc_pages.py）用的：``chat(system, user)`` 向文本翻译模型
    # 发一次请求；``chat_supported()`` 说引擎能不能这样问（机器翻译接口不能，可提取文字的页改走
    # 转 Word；用到时才建引擎）；``chat_system_prompt`` 是内置规则 + 补充要求 + 目标语言说明；
    # ``fixed_terms(source_path)`` 给出记忆库里对这份文件「始终采用」的词条 (原文, 译文)；
    # 并发和重试取「翻译参数 → PDF → 文字翻译」。
    chat: Callable[[str, str], str] | None = None
    chat_supported: Callable[[], bool] | None = None
    chat_system_prompt: str = ""
    fixed_terms: Callable[[str], list[tuple[str, str]]] | None = None
    #: 译这份文件的文字时照什么要求：模型、提示词、用户定下的词条。有一样改了，结果就不同，
    #: 单页重新生成据此判断留着的页图还能不能用。
    text_requirements: Callable[[str], object] | None = None
    chat_concurrency: int = 1
    chat_retries: int = 2
    #: 文本翻译服务（core.text_translation_service.TextTranslationService）：段落重排接统一核心时用
    #: （core/pdf_reflow_core.py）。没有时段落重排由 BabelDOC 自己整批问模型。
    text_service: object | None = None


_STOPWORDS = {
    "fr": {"de", "la", "le", "les", "des", "du", "et", "en", "à", "au", "pour", "sur", "par"},
    "en": {"the", "of", "and", "to", "in", "for", "on", "with", "by", "is"},
    "es": {"de", "la", "el", "los", "las", "del", "y", "en", "para", "con", "por"},
    "de": {"der", "die", "das", "und", "für", "mit", "von", "zu", "im", "den"},
}


def guess_language(texts: list[str], fallback: str = "fr") -> str:
    """Pick the source language: Chinese, Japanese or Korean by their characters (one
    such character carries about as much as three Latin letters), Russian or Arabic by
    their letters, else from common short words (enough for drawings)."""
    import re

    joined = "".join(texts)
    latin = len(re.findall(r"[A-Za-zÀ-ÿ]", joined))
    for lang, pattern in (("ko", r"[\uac00-\ud7af]"), ("ja", r"[\u3040-\u30ff]"), ("zh", r"[\u3400-\u9fff]")):
        count = len(re.findall(pattern, joined))
        if count >= 2 and count * 3 >= latin:
            return lang
    # 俄文、阿拉伯文一个字母顶一个拉丁字母
    for lang, pattern in (("ru", r"[\u0400-\u04ff]"), ("ar", r"[\u0600-\u06ff]")):
        count = len(re.findall(pattern, joined))
        if count >= 4 and count >= latin:
            return lang
    words = [w.casefold() for t in texts for w in re.findall(r"[^\W\d_]+", t)]
    scores = {lang: sum(1 for w in words if w in stop) for lang, stop in _STOPWORDS.items()}
    best = max(scores, key=scores.get) if scores else fallback
    return best if scores.get(best, 0) >= 3 else fallback


@dataclass
class InplaceResult:
    ok: bool
    output_pdf: str = ""
    written: int = 0            # lines replaced by the translation
    kept: int = 0               # numbers, codes, names: nothing to translate
    review: int = 0             # unsure: source kept, listed for the user
    untranslated: int = 0       # the service gave up on it: source kept, listed for review
    answered: int = 0           # got a translation (model, memory or glossary), written or not
    term_review: int = 0        # written, but a set translation from the memory was not used
    review_draft: int = 0       # written: the last draft after the review kept objecting, listed for review
    not_written: int = 0        # translated but could not be placed safely
    overflow_written: int = 0    # written despite insufficient verified space
    busy_background: int = 0    # scan page: line on a photo, stamp or handwriting, not covered, listed for review
    ocr_used: bool = False
    # 原文不是拉丁字母（中日韩、俄文、阿拉伯文……），画成线条的字没有去识别：
    # 只有西文的识别数据，或文字识别组件不认这种文字
    ocr_skipped_cjk: bool = False
    # 原文语言为「自动识别」，画成线条的字只交给了旧的 Tesseract（只认西文）：
    # 页面是画成线条的中文、日文时一处都读不对，要提示更新文字识别组件
    ocr_latin_only: bool = False
    source_lang: str = ""
    unrecognized_regions: int = 0
    error: str = ""
    scene_profile: str = ""
    review_items: list[dict] = field(default_factory=list)

    qa_warning = ""

    def to_dict(self) -> dict:
        return asdict(self)


_REASON_TEXT = {
    "key_info": REVIEW_PROBLEM,
    "low_ocr_confidence": "识别把握不大",
    "ocr_garbage": "识别结果像乱码",
    "ocr_short_fragment": "只认出零碎几个字母",
    "ocr_not_in_lexicon": "识别出的词查不到",
    "ocr_rotated_unverified": "旋转的文字未能确认",
    "ocr_code_uncertain": "编号或数字可能认错",
    "ocr_operator_uncertain": "比较符号（≤ ≥ < >）可能认错",
    "model_missing": "未获得译文",
    "check_failed": "译文未通过自动检查，复查也未确认",
    "numeric_mismatch": "译文里的数字和原文不一致",
    "operator_mismatch": "译文里的比较符号和原文不一致",
    "qa_mismatch": "数字、单位、括号或条款编号与原文不一致",
    "source_not_removable": "原文删不干净（可能在图片里）",
    "graphics_nearby": "擦掉原文会连带擦掉旁边的图形",
    "no_fit": "空间不够，放不下译文",
    "overflow": "空间不够，仍写入译文，需复核",
    "term_not_applied": "未采用记忆库中的设定译法",
    "model_review_draft": "复查未通过，已写入最后一版译文",
    "residual_source": "译文中仍有原文",
    "font_missing_glyph": "本机字体缺少译文中的字",
    "unsupported_script": "译文需要连写排版，暂不支持原位替换",
    "busy_background": "压在图片、印章、手写或色块边上，没有盖住原文",
    "form_field": "表单里填的内容没有翻译",
    "unsure_numeric": "水印遮挡或识别存疑，保留原文数字像素",
    "unit_mismatch": "重量单位与原文不一致，保留原文像素",
    "invented_text": "译文多出原文没有的说明句，保留原文像素",
}


# 阿拉伯文 / 希伯来文等从右到左文字：PP-OCR 的 RTL 识别模型会漏读行内/行侧嵌入的西文数字，
# 若未经看图模型逐框确认（origin 仍为 ocr），扫描原图覆盖不得涂白盖住原行，以免抹掉原始数字。
_RTL_SCRIPT_RE = re.compile(r"[\u0590-\u05ff\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff]")


def _render_gray_page(page_pdf: Path, dpi: float):
    from PIL import Image

    with fitz.open(page_pdf) as doc:
        pix = doc[0].get_pixmap(matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), alpha=False)
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L")


def _box_unread_digits(
    gray,
    display_box: list[float] | tuple[float, ...],
    translation: str,
    ocr_reader: Callable[..., list[dict]],
) -> list[str]:
    """用默认西文/数字 OCR 复检单个扫描行框，找出被语言包 OCR 漏读而未出现在译文里的数字。"""
    from PIL import Image

    from core.residual_classifier import missing_number_tokens

    if gray is None or len(display_box) != 4:
        return []
    width, height = gray.size
    x0, y0, x1, y1 = (float(v) for v in display_box)
    pad = 6
    left = max(0, int(x0) - pad)
    top = max(0, int(y0) - pad)
    right = min(width, int(x1) + pad)
    bottom = min(height, int(y1) + pad)
    if right <= left or bottom <= top:
        return []
    crop = gray.crop((left, top, right, bottom))
    canvas = Image.new("L", (crop.width + 64, crop.height + 64), 255)
    canvas.paste(crop, (32, 32))
    try:
        sub_rows = ocr_reader(canvas, None, packs=(), own="")
    except TypeError as exc:
        logger.debug(f"[原位替换] 扫描框默认数字复检：ocr_reader 不接受 packs 参数，跳过：{exc!r}")
        return []
    except Exception as exc:  # noqa: BLE001 - supplementary digit guard must not break overlay
        logger.debug(f"[原位替换] 扫描框默认数字复检失败：{exc!r}")
        return []
    sub_text = " ".join(str(item.get("source_text") or "") for item in (sub_rows or []))
    if not sub_text.strip():
        return []
    return list(missing_number_tokens(sub_text, translation))


def key_info_item(row: dict) -> dict:
    return {
        "text": row.get("ocr_text_original") or row["source_text"],
        "reason": str(row.get("key_info_problem") or REVIEW_PROBLEM), "detail": row["key_info_review"],
        "kind": "key_info", "box_px": row.get("review_box", row.get("display_box")), "row_id": str(row.get("id") or ""),
    }


def reason_text(reason: str) -> str:
    return _REASON_TEXT.get(reason, reason)


def row_review_items(row: dict, *, fit: str | None, skip_reason: str = "") -> list[dict]:
    """写回以后这一行要列给用户复核的提示，一种一条；``fit`` 是写回结果里的放字情况，没写进去是 None。

    「更新译文」重画的页、任务结束时存进台账的都用这一份：台账存原样，以后直接读，不从台账倒推。
    内容和 write_page 列的一样，那边按种类排，这里按行。
    """
    base = {"text": row.get("source_text", ""), "box_px": row.get("display_box")}
    decision, why = row.get("decision"), str(row.get("decision_reason") or "")
    if fit is None:
        if decision not in ("review", "write") and why != "graphics_nearby":
            return []
        code = skip_reason if decision == "write" else why
        item = {**base, "reason": reason_text(code)}
        if decision == "review" and why == "model_missing":
            item["kind"] = "untranslated"
        elif code in ("busy_background", "form_field"):
            item["kind"] = code
        if decision == "review" and row.get("review_note"):
            item["detail"] = row["review_note"]
        return [item]
    items = [key_info_item(row)] if row.get("key_info_review") else []
    if row.get("term_review"):
        items.append({**base, "reason": reason_text("term_not_applied"), "detail": row["term_review"], "kind": "term"})
    if why == "model_review_draft":
        items.append({**base, "reason": reason_text(why), "detail": row.get("review_note", ""), "kind": "review_draft"})
    if fit == "overflow":
        items.append({**base, "reason": reason_text("overflow"), "kind": "overflow"})
    return items


@dataclass
class PageWrite:
    """Only page-local values cross the process boundary. No document, font or model handles."""

    work_dir: Path
    page_index: int
    info: dict
    summary: dict
    target_lang: str
    font_style: str
    font_path: Path | None
    fit: FitSettings
    overflow_policy: str
    paint_raster: bool
    scan_page: bool
    ocr_used: bool
    ocr_skipped_cjk: bool
    ocr_latin_only: bool
    source_lang: str

    def __call__(self) -> InplaceResult:
        return write_page(self)


def translate_page_inplace(source_pdf: Path, page_index: int, work_dir: Path, **kwargs) -> InplaceResult:
    job = prepare_page_write(source_pdf, page_index, work_dir, **kwargs)
    return write_page(job, report=kwargs.get("report"), log=kwargs.get("log"))


def prepare_page_write(
    source_pdf: Path,
    page_index: int,
    work_dir: Path,
    *,
    translate: TranslateFn | None,
    profile: ProfileFn | None = None,
    tesseract: str | None = None,
    tesseract_languages: list[str] | None = None,
    source_lang: str = "fr",
    font_path: Path | None = None,
    log: LogFn | None = None,
    native_only: bool = False,
    memory=None,
    memory_file: Path | str | None = None,
    memory_location: str = "",
    report: ReportFn | None = None,
    target_lang: str = "zh",
    font_style: str = SANS,
    fit: FitSettings | None = None,
    fallback_lang: str = "fr",
    ocr_reader: Callable[..., list[dict]] | None = None,
    overflow_policy: str = "write_translation",
    paint_raster: bool = False,
    ocr_rotations: tuple[int, ...] = (0, 90, 270),
    resume_writer=None,
    resume_replay=None,
    scan_page: bool = False,
    reread: Callable[[list[dict], Path, Path], object] | None = None,
) -> PageWrite:
    """Translate one page in place; the result PDF holds that single page.

    ``font_style`` and ``fit`` are the page's 「译文字体」 and shrink scales (defaults:
    sans, and CAD's scales for ``target_lang``); ``font_path`` forces one font.
    ``fallback_lang`` is the source language when the page itself has no text to
    tell (the rest of the document's language).  ``ocr_reader`` reads outline
    lettering of any script the component knows (Chinese, Japanese, Latin) and is
    used instead of ``tesseract``; with it an automatic source language is decided
    from what the page says, text layer and lettering together.  ``paint_raster``: the
    page is one picture (a screenshot, core/pdf_screenshot.py); the lines read from it
    are covered with the colour around them before the translation is written.
    ``ocr_rotations``: the turns Tesseract reads the page at (a screenshot only needs 0).
    ``scan_page``: the page is a scan (one picture, no image model to redraw it): its hidden text layer
    (a searchable scan's) is dropped, the lines read from the picture are painted over as with
    ``paint_raster``, and lines on a busy ground (a photo, a stamp, handwriting) keep their source and are
    listed for review instead of being smudged.  ``reread(rows, page_pdf, work_dir)`` may read the OCR rows
    again (a vision model, box by box) before they are translated."""
    def say(level: str, message: str) -> None:
        if log:
            log(level, message)

    def tell(step: str, done: int = 0, total: int = 0, **info) -> None:
        if report:
            report(step, done, total, **info)

    work_dir.mkdir(parents=True, exist_ok=True)
    fit = fit or default_fit_settings(target_lang)
    page_pdf = work_dir / "page.pdf"
    with fitz.open(source_pdf) as src:
        one = fitz.open()
        copy_page(src, page_index, one)
        if scan_page:
            _drop_text_layer(one[0])
        one.save(page_pdf)
        one.close()
    user_unit = take_user_unit(page_pdf)
    dpi = working_dpi(page_pdf, user_unit, 200)
    paint_raster = paint_raster or scan_page

    auto_source = source_lang in ("", "auto", None)
    page_lang = ""
    if auto_source:
        with fitz.open(page_pdf) as one_doc:
            page_lang = guess_language([one_doc[0].get_text()], fallback="")
        source_lang = page_lang or fallback_lang or "fr"
    available = frozenset(getattr(ocr_reader, "packs", None) or ())
    own = ""
    if auto_source and not page_lang:
        # 这一页的文字层看不出原文语言：画成线条的字是什么文字都可能，装了的语言包都读
        packs = tuple(sorted(available))
    else:
        packs = (_PACKS[source_lang],) if _PACKS.get(source_lang) in available else ()
        own = packs[0] if packs else ""
    latin_source = source_lang not in NON_LATIN_LANGS
    use_reader = (ocr_reader is not None and not native_only
                  and (latin_source or source_lang in _READER_SCRIPTS or bool(packs)))
    reader: Callable[..., list[dict]] | None = ocr_reader if use_reader else None
    if reader is not None and packs:
        read_page = reader

        def read_with_packs(gray, progress=None):
            return read_page(gray, progress, packs=packs, own=own)

        reader = read_with_packs
    langs = ""
    if tesseract and not native_only and latin_source and not use_reader:
        langs = ocr_languages(source_lang, tesseract_languages)
    exe = tesseract if langs else None
    form_fields = has_form_fields(page_pdf)
    bare_pdf = page_pdf
    if form_fields:  # 看图模型读字、数字复检看的页：没有表单里填的内容
        bare_pdf = work_dir / "page_bare.pdf"
        with without_form_fields(page_pdf) as bare:
            bare.save(bare_pdf)
    started = time.monotonic()
    info = get_or_build_pdf_page_extract(
        source_pdf,
        page_index=page_index,
        page_pdf=page_pdf,
        dpi=dpi,
        ocr_reader=ocr_reader if use_reader else None,
        tesseract=exe,
        ocr_packs=packs,
        ocr_own=own,
        ocr_langs=langs or "eng",
        rotations=ocr_rotations,
        scan_page=scan_page,
        form_fields_apart=form_fields,
        builder=lambda: extract.run(
            page_pdf,
            work_dir / "extract",
            dpi,
            langs or "eng",
            ocr_rotations,
            max(2, (os.cpu_count() or 4) - 2),
            exe,
            progress=lambda done, total: tell("ocr", done, total),
            reader=reader,
            ocr_dpi=extract.OCR_DPI * user_unit,
            form_fields_apart=form_fields,
        ),
    )
    if user_unit != 1.0:
        info["user_unit"] = user_unit
    rows = info["rows"]
    if reread is not None and rows:
        try:
            seen_pdf = bare_pdf
            if user_unit != 1.0:  # 看图读字按 200 dpi 对框：给它放大到框对得上的那一页
                seen_pdf = Path(shutil.copyfile(bare_pdf, work_dir / "page_seen.pdf"))
                put_user_unit(seen_pdf, dpi / 200)
            reread(rows, seen_pdf, work_dir / "reread")
        except Exception as exc:  # noqa: BLE001 - the local reading stays
            say("INFO", f"原位替换：看图模型逐框读字没成功，用本地文字识别的结果（{exc}）")
    if scan_page:
        for r in rows:
            if r.get("origin") != "native":
                r["scan_line"] = True  # 写回时按扫描件清理、取字色（core/pdf_vector/writeback.py RUN_SAME_SCAN）
    if use_reader and auto_source:
        # 画成线条的字也读出来了：原文语言按整页（文字层 + 识别结果）定，文字层只有
        # 编号、或只有图框里几行英文的中文图纸不再按西文翻
        source_lang = guess_language([r["source_text"] for r in rows], fallback=source_lang)
    tell("read", 1, 1, rows=len(rows), native=sum(1 for r in rows if r.get("origin") == "native"),
         ocr=bool(exe) or use_reader, seconds=time.monotonic() - started)
    prefix = f"{memory_location}：" if memory_location else ""
    summary = classify_and_translate(
        rows, translate=translate, profile=profile, source_lang=source_lang,
        memory=memory, memory_file=memory_file or source_pdf, memory_location=memory_location,
        log=lambda level, message: say(level, f"{prefix}{message}"), target_lang=target_lang,
        resume_writer=resume_writer, resume_replay=resume_replay,
    )
    if scan_page:
        from core.formats.pdf.pdf_image_number_guard import check_translation_row

        gray_for_digit_check = None
        for r in rows:
            src_txt = str(r.get("source_text") or "")
            if r.get("unsure_numeric") or r.get("ocr_vision_digit_conflict"):
                if r.get("decision") == "write" or any(ch.isdigit() for ch in src_txt):
                    r.update(
                        translation=src_txt,
                        translation_source="none",
                        decision="review",
                        decision_reason="unsure_numeric",
                    )
                continue
            if r.get("decision") == "write":
                if r.get("origin") == "ocr" and _RTL_SCRIPT_RE.search(src_txt):
                    r.update(
                        translation=src_txt,
                        translation_source="none",
                        decision="review",
                        decision_reason="unsure_numeric",
                        review_note="未获看图模型逐框确认的从右到左扫描行，可能含未读出的数字，已保留原图像素",
                    )
                    continue
                guard_issue = check_translation_row(
                    src_txt,
                    str(r.get("translation") or ""),
                    allow_review_accepted_digits=(r.get("decision_reason") == "model_review_accepted"),
                )
                if guard_issue is not None:
                    r.update(
                        translation=src_txt,
                        translation_source="none",
                        decision="review",
                        decision_reason=guard_issue.reason,
                        review_note=guard_issue.detail,
                    )
                    continue
                if (
                    r.get("origin") == "ocr"
                    and packs
                    and ocr_reader is not None
                    and r.get("display_box")
                ):
                    if gray_for_digit_check is None:
                        try:
                            gray_for_digit_check = _render_gray_page(bare_pdf, float(info.get("dpi", 200)))
                        except Exception as exc:  # noqa: BLE001 - fallback cleanly if render fails
                            logger.debug(f"[原位替换] 渲染灰度页用于数字复检失败：{exc!r}")
                            gray_for_digit_check = False
                    if gray_for_digit_check:
                        missing_digits = _box_unread_digits(
                            gray_for_digit_check,
                            r["display_box"],
                            str(r.get("translation") or ""),
                            ocr_reader,
                        )
                        if missing_digits:
                            r.update(
                                translation=src_txt,
                                translation_source="none",
                                decision="review",
                                decision_reason="unsure_numeric",
                                review_note=f"扫描框内检测到未读出数字（{'、'.join(missing_digits[:4])}），已保留原图像素",
                            )
    for err in summary.get("errors") or []:
        say("WARN", f"原位替换：{err}")
    if summary.get("review_accepted"):
        say("INFO", f"原位替换：{summary['review_accepted']} 处未通过自动检查，经复查意思一致，已采用")
    tell("write", 0, 2)
    return PageWrite(
        work_dir, page_index, info, summary, target_lang, font_style, font_path, fit,
        overflow_policy, paint_raster, scan_page, bool(exe) or use_reader,
        bool(not latin_source and not native_only and not use_reader),
        bool(auto_source and exe and not use_reader), source_lang,
    )


def write_page(job: PageWrite, *, report: ReportFn | None = None, log: LogFn | None = None) -> InplaceResult:
    work_dir, info, summary = job.work_dir, job.info, job.summary
    rows = info["rows"]
    page_pdf = work_dir / "page.pdf"
    fonts = FontSet(job.target_lang, job.font_style, forced=job.font_path)
    fit, overflow_policy = job.fit, job.overflow_policy
    paint_raster, scan_page = job.paint_raster, job.scan_page
    manifest = work_dir / "manifest.json"
    write_json(manifest, {**info, "rows": rows, "summary": summary})

    out_pdf = work_dir / "page_inplace.pdf"
    dpi = info.get("dpi", 200)
    report_path = work_dir / "writeback.json"
    rep = writeback.run(
        page_pdf, manifest, out_pdf, work_dir / "preview.png", report_path,
        fonts=fonts, fit=fit, overflow_policy=overflow_policy, paint_raster=paint_raster, keep_busy=scan_page,
    )
    if report:
        report("write", 1, 2)
    check = qa.run(page_pdf, out_pdf, manifest, report_path, work_dir / "qa.json", work_dir / "ledger.csv", dpi)
    harmful = _rows_that_removed_graphics(page_pdf, rows, rep, check, dpi)
    if harmful:
        # 擦线条字时连带擦掉了旁边的图形（封面徽标上一圈弯着的字）：这几处保留原文、重写一遍，
        # 不为一两处让整页退回原文。
        for r in rows:
            if r["id"] in harmful:
                r.update(decision="keep_source", decision_reason="graphics_nearby", translation=r["source_text"])
        write_json(manifest, {**info, "rows": rows, "summary": summary})
        rep = writeback.run(
            page_pdf, manifest, out_pdf, work_dir / "preview.png", report_path,
            fonts=fonts, fit=fit, overflow_policy=overflow_policy, paint_raster=paint_raster, keep_busy=scan_page,
        )
        check = qa.run(page_pdf, out_pdf, manifest, report_path, work_dir / "qa.json", work_dir / "ledger.csv", dpi)
    put_user_unit(out_pdf, float(info.get("user_unit", 1.0)))
    if report:
        report("write", 2, 2)

    decided_write = {r["id"] for r in rows if r["decision"] == "write"}
    written_ids = {w["id"] for w in rep["written"]}
    skipped = {s["id"]: s["reason"] for s in rep["skipped"]}
    missing = {r["id"] for r in rows if r["decision"] == "review" and r["decision_reason"] == "model_missing"}
    review_items = [
        {"text": r["source_text"], "reason": reason_text(r["decision_reason"] if r["decision"] == "review"
                                                         else skipped.get(r["id"], "")),
         "box_px": r["display_box"], **({"kind": "untranslated"} if r["id"] in missing else {}),
         **({"kind": "form_field"} if r["decision_reason"] == "form_field" else {}),
         **({"kind": "busy_background"} if skipped.get(r["id"]) == "busy_background" else {}),
         **({"detail": r["review_note"]} if r["decision"] == "review" and r.get("review_note") else {})}
        for r in rows
        if r["decision"] == "review" or (r["id"] in decided_write and r["id"] not in written_ids)
        or r["id"] in harmful
    ]
    # 译文已写入、但没用上记忆库里设定的译法（重译后仍不符）：同样列给用户复核。
    review_items += [
        {"text": r["source_text"], "reason": reason_text("term_not_applied"), "detail": r["term_review"],
         "kind": "term", "box_px": r["display_box"]}
        for r in rows
        if r.get("term_review") and r["id"] in written_ids
    ]
    review_items += [
        key_info_item(r) for r in rows if r.get("key_info_review") and r["id"] in written_ids
    ]
    # 复查几轮仍没通过、写入了最后一版译文：列给用户复核，带复查意见和修改建议。
    review_items += [
        {"text": r["source_text"], "reason": reason_text("model_review_draft"), "detail": r.get("review_note", ""),
         "kind": "review_draft", "box_px": r["display_box"]}
        for r in rows
        if r.get("decision_reason") == "model_review_draft" and r["id"] in written_ids
    ]
    overflow_written = sum(1 for item in rep["written"] if item.get("fit") == "overflow")
    review_items += [
        {"text": r["source_text"], "reason": reason_text("overflow"),
         "kind": "overflow", "box_px": r["display_box"]}
        for r in rows
        if r["id"] in written_ids and next(
            (item.get("fit") == "overflow" for item in rep["written"] if item["id"] == r["id"]),
            False,
        )
    ]
    result = InplaceResult(
        ok=check.get("status") == "pass",
        output_pdf=str(out_pdf),
        written=len(written_ids),
        kept=sum(1 for r in rows if r["decision"] == "keep_source"),
        # 接口放弃、没拿到译文的（与 CAD 的「未获得译文」同一类）单独计数，不算「认不准」。
        review=sum(1 for r in rows if r["decision"] == "review") - len(missing),
        untranslated=len(missing),
        answered=sum(1 for r in rows if r.get("model_output") or r.get("translation_source") == "glossary"),
        not_written=len(decided_write - written_ids),
        overflow_written=overflow_written,
        busy_background=sum(1 for r in rows if r["id"] in decided_write and skipped.get(r["id"]) == "busy_background"),
        term_review=sum(1 for r in rows if r.get("term_review") and r["id"] in written_ids),
        review_draft=sum(
            1 for r in rows if r.get("decision_reason") == "model_review_draft" and r["id"] in written_ids
        ),
        ocr_used=job.ocr_used,
        ocr_skipped_cjk=job.ocr_skipped_cjk,
        ocr_latin_only=job.ocr_latin_only,
        source_lang=job.source_lang,
        unrecognized_regions=int((check.get("unrecognized_text") or {}).get("candidates") or 0),
        scene_profile=summary.get("scene_profile", ""),
        review_items=review_items,
    )
    if not result.ok:
        result.error = "自检没有通过，这一页保留原样"
        result.qa_warning = f"原位替换：第 {job.page_index + 1} 页自检没有通过（{_qa_reason(check)}），保留原页。"
        if log:
            log("WARN", result.qa_warning)
    return result


def _drop_text_layer(page) -> None:
    """扫描页上叠着的文字层（扫描仪识别的、看不见的字）拿掉：看得见的字在图里，由文字识别重新读；
    留着它会把同一行读两遍，译文盖上去后它也和页面对不上。

    开关 pdf_scan_hidden_text 或 pdf_scan_mixed_page 开着时只拿看不见的那层（也认被扫描图盖住的字，
    core/pdf_vector/hidden_text.py），扫描后另加的、看得见的字（页脚、编号、认证文字）留着照常翻；
    两开关都关着时和以前一样整页的字都拿掉。"""
    if not page.get_text("text").strip():
        return
    from core.internal_switches import PDF_SCAN_HIDDEN_TEXT, PDF_SCAN_MIXED_PAGE, is_enabled

    if is_enabled(PDF_SCAN_HIDDEN_TEXT) or is_enabled(PDF_SCAN_MIXED_PAGE):
        drop_hidden_text(page, check_cover=True)
        return
    page.add_redact_annot(page.rect, fill=False)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                          text=fitz.PDF_REDACT_TEXT_REMOVE)


def _rows_that_removed_graphics(page_pdf: Path, rows: list[dict], rep: dict, check: dict, dpi: float) -> set[str]:
    """自检只因「删掉了文字以外的线条」没过时，是哪几处画成线条的字擦的：被擦掉的图形落在它
    擦除范围外一个字高以内。别的检查也没过、或找不到是哪处时返回空集（整页照旧退回）。"""
    vector = check.get("vector_paths") or {}
    if (check.get("status") == "pass" or not vector.get("removed_outside_written_rects")
            or not check.get("page", {}).get("same", True) or not check.get("images", {}).get("identical", True)
            or (check.get("numbers") or {}).get("failures") or check.get("unexpected_written_collisions")):
        return set()
    written = {w["id"] for w in rep.get("written") or []}
    damaged = [fitz.Rect(example["rect"]) for example in vector.get("examples") or []]
    found: set[str] = set()
    with fitz.open(page_pdf) as doc:
        page = doc[0]
        for r in rows:
            if r["id"] not in written or r.get("origin") != "ocr":
                continue  # 文字层的字只删文字，不碰图形
            for box in r.get("line_boxes") or [r["display_box"]]:
                area = writeback.redaction_rect(dict(r, display_box=box), page, dpi)[1]
                reach = min(area.width, area.height)  # 一个字高（竖排的行就是宽）
                near = fitz.Rect(area.x0 - reach, area.y0 - reach, area.x1 + reach, area.y1 + reach)
                if any(near.intersects(rect) for rect in damaged):
                    found.add(r["id"])
                    break
    return found


def _qa_reason(check: dict) -> str:
    if not check.get("page", {}).get("same", True):
        return "页面尺寸或方向变了"
    if not check.get("images", {}).get("identical", True):
        return "图片有变化"
    if (check.get("vector_paths") or {}).get("removed_outside_written_rects"):
        return "删掉了文字以外的线条"
    if (check.get("numbers") or {}).get("failures"):
        return "数字不一致"
    if check.get("unexpected_written_collisions", check.get("written_collisions")):
        return "译文互相重叠"
    return "检查未通过"


def cleanup(work_dir: Path) -> None:
    shutil.rmtree(work_dir, ignore_errors=True)


def straighten_page_pdf(source_pdf: Path, rotation_cw: int, dest_pdf: Path) -> Path:
    """将顺时针歪斜 ``rotation_cw`` 度（90/180/270）的单页 PDF 扶正供 OCR/原位流程读取。"""
    from .classify import normalize_rotation_angle

    angle = normalize_rotation_angle(rotation_cw)
    dest_pdf.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open(source_pdf) as doc:
        if angle and len(doc) > 0:
            page = doc[0]
            page.set_rotation((int(page.rotation or 0) - angle) % 360)
        doc.save(dest_pdf)
    return dest_pdf


def restore_page_pdf_rotation(pdf_path: Path, rotation_cw: int) -> Path:
    """将扶正处理后的单页 PDF 还原回原始 ``rotation_cw`` 几何旋转角度。"""
    from .classify import normalize_rotation_angle

    angle = normalize_rotation_angle(rotation_cw)
    if angle == 0:
        return pdf_path
    tmp = pdf_path.with_name(f".{pdf_path.name}.rot")
    with fitz.open(pdf_path) as doc:
        if len(doc) > 0:
            page = doc[0]
            page.set_rotation((int(page.rotation or 0) + angle) % 360)
        doc.save(tmp)
    os.replace(tmp, pdf_path)
    return pdf_path
