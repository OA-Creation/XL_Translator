"""PDF 图像重绘后的双图 OCR 定位替换与原位「待复核」标注（仅作用于重绘重试后仍不一致的页）。

设计原则（maple 定稿）：
1. 只在重绘并重试一次后仍有数字/单位不一致的页上运行；干净页完全不进本模块（零开销、零误标）。
2. 同时对源页图与重绘译图做本地 OCR，按「内容」而不是坐标配对：
   - 近似数字（差 1–2 位或截断，如 36415 ↔ 36418、3916482057 ↔ 391648205）；
   - 单位错换（同数值不同单位，如 36.415 طن ↔ 36.415 公斤）；
   - 同标签字段值（多语标准标签或本页预翻标签对照，如发票编号、注册号、单价等）；
   - 缺失数字/编号（在译图找到对应标签后，按周围字高贴到标签右侧或下方）；
   - 译图里被重绘成乱码的水印区域（用源图水印切片替换，重叠深色正文时保留深色译文像素）。
3. 不设区域数量与面积上限：能配对的全部替换；不自动回退整页原图覆盖。
4. 替换后对译图再做一次 OCR 复检：
   - 全部数字、单位、编号与原文一致 → 正常输出，清除「需复核」标记；
   - 仍有无法配对、找不到标签或二次 OCR 仍不一致的条目 → 保留译图，在对应位置画可见
     「待复核」红框与标签，并在页面报告中逐项列出「原文 vs 译图」，同时标为「需复核」。

主进程打包排除了 NumPy/OpenCV，本模块仅用标准库 + Pillow，保证打包后可直接运行。
"""

from __future__ import annotations

import logging
import math
import re
import shutil
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path
from typing import Any, TypeGuard

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from core.formats.pdf.pdf_scan_numbers import remember_output
from core.formats.pdf.pdf_image_metric_check import check_metric_lines
from core.formats.pdf.pdf_number_forms import comma_page_readers, list_of_source, rows_as_printed, space_groups
from core.formats.pdf.pdf_repair_wording import carries_wording
from core.formats.pdf.pdf_image_number_guard import (
    COMMA_PAIR_RE,
    DIGITS_ONLY_RE,
    KG_RE,
    NUM_KG_RE,
    NUM_TON_RE,
    STANDALONE_KG_LINE_RE,
    STANDALONE_TON_LINE_RE,
    TON_RE,
    PageTextCheckContext,
    RedrawnPageVerdict,
    check_page_invented_sentences,
    compare_numbers,
    find_date_field_mismatches,
    find_missing_unit_and_cell_numbers,
    prints_with_unit,
    find_written_number_mismatches,
    merge_ocr_rows_to_lines,
    normalize_for_numbers,
    strict_num_key,
    verify_redrawn_page,
)
from core.internal_switches import PDF_IMAGE_METRIC_LINE_CHECK, is_enabled
from core.residual_classifier import (
    CATEGORY_CN_DATE_UNIT,
    CATEGORY_SENTENCE_BLOCK,
    CJK_SPAN_RE,
    chinese_numeral_values,
    classify_residual_spans,
    is_residual_exempt_target,
)
from core.text_language import FOREIGN, LATIN_TARGET_LANGS, NON_LATIN_SCRIPT_RE, TARGET, base_lang, classify_text_language, is_residual_foreign_text, latin_language_scores, target_script_pattern

logger = logging.getLogger(__name__)

OCR_TARGET_LONG_EDGE = 2200.0
MAX_IMAGE_REDRAW_ATTEMPTS = 3
FAINT_WATERMARK_PIXEL_RATIO = 0.14
WATERMARK_INK_LUMA_CUTOFF = 155
# 单次 OCR 局部贴回的尺寸安全上限：整块表格或大面积区域绝不盲贴，拒绝贴回并留在复核页。
MAX_PATCH_AREA_RATIO = 0.08
MAX_PATCH_SPAN_WIDTH_RATIO = 0.48
MAX_PATCH_SPAN_HEIGHT_RATIO = 0.08
MAX_PATCH_TALL_HEIGHT_RATIO = 0.22
MAX_VERTICAL_STRIP_WIDTH_RATIO = 0.12
MAX_PATCH_BODY_ITEMS_OVERLAP = 3
MAX_WATERMARK_SINGLE_LINE_WIDTH_RATIO = 0.45
MAX_WATERMARK_MATCH_DX = 0.08
MAX_WATERMARK_MATCH_DY = 0.06
MAX_WATERMARK_ASPECT_RATIO_DIFF = 1.8
OVERSIZED_PATCH_REASON = "替换区域过大，已拒绝自动贴回，请人工核对"
PRE_READ_REVIEW_DST_TEXT = "请对照原文核对"
RESIDUAL_SOURCE_SPOT_KIND = "residual_source_text"
RESIDUAL_SOURCE_REVIEW_SRC_TEXT = "残留原文未翻译"
RESIDUAL_SOURCE_REASON = "译图正文区域残留未译源语言文字，建议单页重译"

# ── 整页未翻译硬拦截常量（依据反馈 #43 复测与多语脚本密度） ──────────────────
# 原页有效可译文字量下限（CJK 计 2，其余字母计 1；约 ≥12 汉字或 ≥24 字母），纯数字/纯图/短代码页免误报。
UNTRANSLATED_MIN_SOURCE_TRANSLATABLE_UNITS = 24
# 源页目标语文字占比 ≥50% 时视作源/目标同语种页，豁免拦截。
UNTRANSLATED_SAME_LANG_SOURCE_RATIO = 0.50
# 非拉丁目标语译图占比下限：正常译页通常 ≥25%，未译原页为 0%（容忍个别 OCR 误认仍远低于 8%）。
UNTRANSLATED_TARGET_SCRIPT_RATIO_FLOOR = 0.08
# 像素灰度平均绝对差上限（0–255 刻度，256px 采样）：反馈 #43 未译原页实测约 5.2/255，取 10.0 兼容重压缩；
# 同步要求前景墨迹区（<220）平均差 ≤32.0，防止大片白底少字已译页误判。
UNTRANSLATED_PIXEL_MAD_THRESHOLD = 10.0
UNTRANSLATED_INK_MAD_THRESHOLD = 32.0
UNTRANSLATED_PIXEL_SAMPLE_EDGE = 256
# 拉丁语系跨语互译（如 en↔fr）文本归一化相似度 ≥0.85 且译文仍为外语时判未翻译。
UNTRANSLATED_TEXT_SIMILARITY_FLOOR = 0.85
UNTRANSLATED_PAGE_SPOT_KIND = "untranslated_page"
UNTRANSLATED_PAGE_REVIEW_SRC_TEXT = "整页未翻译"
UNTRANSLATED_PAGE_REVIEW_TEXT = "本页模型未完成翻译，请单页重译"
PDF_QC_UNTRANSLATED_PAGE = "untranslated_page"

_URL_EMAIL_STRIP_RE = re.compile(r"(?:https?://|www\.)\S+|\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b|\b[A-Za-z0-9-]+\.(?:com|org|net|gov|edu|io|kw|cn|fr|uk)\b(?:\.[A-Za-z]{2,})*", re.IGNORECASE)
_GLUED_ALNUM_CODE_RE = re.compile(r"[A-Za-zÀ-ÿ]+\d+[A-Za-zÀ-ÿ\d]*|\d+[A-Za-zÀ-ÿ]+[A-Za-zÀ-ÿ\d]*")
_CJK_UNIT_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_LATIN_WORD_TOKEN_RE = re.compile(r"[A-Za-zÀ-ÿ]+")
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:[.,/:]\d+)*")
_NON_ALNUM_RE = re.compile(r"[^\w\u3400-\u9fff\u0600-\u06ff]+")
_RTL_CHAR_RE = re.compile(r"[\u0590-\u05ff\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff]")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")

# 多语常见票据/技术文档字段标签族（中 / 英 / 阿 / 法），用于按同标签跨版面配对。
_LABEL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "invoice_no",
        re.compile(
            r"invoice\s*(?:no\.?|num(?:ber)?|#)|فاتور[ةه]\s*رقم|رقم\s*الفاتور[ةه]|发票(?:编?号|号)|n[°o]\s*de\s*facture|facture\s*n",
            re.IGNORECASE,
        ),
    ),
    (
        "ref_no",
        re.compile(
            r"ref(?:erence)?\s*(?:no\.?|#)?|رقم\s*المرجع|参考(?:编?号|号)|r[ée]f[ée]rence",
            re.IGNORECASE,
        ),
    ),
    (
        "reg_no",
        re.compile(
            r"reg(?:istration)?\s*(?:no\.?|#)|commercial\s*reg|رقم\s*التسجيل|سجل\s*تجاري|注册(?:编?号|号)|商业登记",
            re.IGNORECASE,
        ),
    ),
    (
        "civil_id",
        re.compile(
            r"civil\s*(?:id|no\.?|reg)|id\s*(?:no\.?|number)|السجل\s*المدني|الرقم\s*المدني|民事登记|证件号|居民证|身份(?:证|号)",
            re.IGNORECASE,
        ),
    ),
    (
        "hs_code",
        re.compile(
            r"h\.?\s*s\.?\s*code|tariff\s*code|harmonized|الرمز\s*الجمركي|بند\s*جمركي|海关编码|税则号|商品编码",
            re.IGNORECASE,
        ),
    ),
    (
        "date",
        re.compile(
            r"(?:^|\b)date(?:\b|$)|التاريخ|تاريخ|日期",
            re.IGNORECASE,
        ),
    ),
    (
        "qty",
        re.compile(
            r"(?:total\s*)?(?:qty|quantity)|إجمالي\s*الكمي[ةه]|الكمي[ةه]|总?数量|quantit[ée]",
            re.IGNORECASE,
        ),
    ),
    (
        "weight",
        re.compile(
            r"(?:gross|net|total)?\s*weight|الوزن(?:\s*الإجمالي|\s*الصافي)?|(?:毛|净|总)?重量?|poids",
            re.IGNORECASE,
        ),
    ),
    (
        "unit_price",
        re.compile(
            r"unit\s*price|سعر\s*الوحد[ةه]|السعر|单价|prix\s*unitaire",
            re.IGNORECASE,
        ),
    ),
    (
        "total",
        re.compile(
            r"(?:grand\s*|invoice\s*)?(?:total|amount)|الإجمالي|المجموع|المبلغ|总价|总金额|合计|金额|montant|total",
            re.IGNORECASE,
        ),
    ),
    (
        "phone",
        re.compile(
            r"\b(?:tel(?:ephone)?|phone|mob(?:ile)?)\b|هاتف|تلفون|电话|手机|t[ée]l",
            re.IGNORECASE,
        ),
    ),
    (
        "fax",
        re.compile(
            r"\bfax\b|فاكس|传真",
            re.IGNORECASE,
        ),
    ),
    (
        "po_box",
        re.compile(
            r"p\.?\s*o\.?\s*box|ص\.?\s*ب\.?|邮政信箱|信箱|b\.?\s*p\.?",
            re.IGNORECASE,
        ),
    ),
    (
        "tax_no",
        re.compile(
            r"(?:tax|vat|tin)\s*(?:no\.?|id|#)|الرقم\s*الضريبي|税号|纳税人",
            re.IGNORECASE,
        ),
    ),
    (
        "customer_id",
        re.compile(
            r"(?:customer|client|account|member)\s*(?:no\.?|id|#)|رقم\s*(?:العميل|العضو|الحساب)|客户(?:编?号|号)|会员(?:编?号|号)|账号",
            re.IGNORECASE,
        ),
    ),
    (
        "order_no",
        re.compile(
            r"(?:order|p\.?\s*o\.?)\s*(?:no\.?|#)|رقم\s*الطلب|订单(?:编?号|号)",
            re.IGNORECASE,
        ),
    ),
)

_WATERMARK_KEYWORD_RE = re.compile(
    r"watermark|confidential|draft|sample|copy\s+only|chamber\s+of\s+commerce|origina[l1]",
    re.IGNORECASE,
)
_RESIDUAL_DATE_FIELD_RE = re.compile(
    r"签发日期|批准日期|检测日期|检验日期|报告日期|发证日期|出报告日期|日期|date\s+of\s+issue|issue\s+date"
    r"|(?:二[〇零0O]|[一二三四五六七八九十〇零]{2,4})\s*年\s*[一二三四五六七八九十\d]{1,3}\s*月",
    re.IGNORECASE,
)
_SEAL_TEXT_RE = re.compile(
    r"专用章|公章|检测章|检验章|骑缝章|认证章|备案章|有效章|财务章|合同章|检定章|测试中心|CMA|CNAS|CAL|ILAC",
    re.IGNORECASE,
)
_SIGNATURE_LABEL_RE = re.compile(
    r"主检|审核|批准|签字|签名|签发人|校核|编制|检验员|approved|checked|reviewed|prepared|signed|signature|inspector|tester",
    re.IGNORECASE,
)
_NON_LATIN_NON_CJK_RUN_RE = re.compile(r"[\u0600-\u06ff\u0400-\u04ff\u0590-\u05ff\u0e00-\u0e7f\uac00-\ud7af\u0900-\u097f]+")
_SENTENCE_PUNCT_RE = re.compile(r"[，。；：！？,.;:!?]")


@dataclass
class OcrItem:
    """OCR 识别出的一条文字/数值记录（坐标均已折算回原图像素）。"""

    text: str
    box: tuple[float, float, float, float]
    rotation: int = 0
    numbers: tuple[str, ...] = ()
    unit_kind: str = ""
    label_text: str = ""
    label_key: str = ""
    value_box: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    parts: tuple[tuple[str, tuple[float, float, float, float]], ...] = ()
    origin: str = "ocr"
    unsure_numeric: bool = False
    ocr_vision_digit_conflict: bool = False
    is_watermark: bool = False
    vertical_unit_text: str = ""


@dataclass(frozen=True)
class PatchOp:
    """单次源图裁剪 → 译图缩放贴回操作。"""

    kind: str  # "number" | "unit" | "missing_value" | "watermark"
    source_value: str
    printed_value: str
    src_box: tuple[float, float, float, float]
    dst_box: tuple[float, float, float, float]
    label: str = ""
    preserve_dark_body: bool = False


@dataclass(frozen=True)
class ReviewSpot:
    """未能自动修好、记录进复核清单与页面报告的条目（不在译图上绘制任何框线或文字）。

    ``severity`` 区分两档：
    - ``"error"``：真实错误（错数、漏数、错单位、错编号、自造句），在复核页用红色标出并触发页面「需复核」；
    - ``"cosmetic"``：识别/排版轻度提示（可能存在识别/排版疑点），在复核页映射为浅蓝 ``"check"``。
    """

    source_value: str
    printed_value: str
    reason: str
    box_px: tuple[float, float, float, float] | None = None
    kind: str = "number"
    index: int = 0
    severity: str = "error"
    src_box_px: tuple[float, float, float, float] | None = None
    src_uncertain: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source_value": self.source_value,
            "printed_value": self.printed_value,
            "reason": self.reason,
            "kind": self.kind,
            "severity": self.severity,
        }
        if self.index > 0:
            out["index"] = self.index
        if self.box_px is not None:
            out["box_px"] = [round(float(v), 1) for v in self.box_px]
        if self.src_box_px is not None:
            out["src_box_px"] = [round(float(v), 1) for v in self.src_box_px]
        if self.src_uncertain:
            out["src_uncertain"] = True
        return out


@dataclass(frozen=True)
class LayoutIssue:
    """确定性版面结构完整度缺陷（缺列、重复表头、列内容错位、大段区域缺失、汇总行缺失）。"""

    kind: str  # "missing_table_column" | "extra_table_column" | "duplicate_table_header" | "misaligned_table_column" | "missing_page_region" | "missing_summary_row"
    source_label: str
    summary: str
    feedback: str
    src_box: tuple[float, float, float, float] | None = None
    dst_box: tuple[float, float, float, float] | None = None
    severe: bool = True


@dataclass(frozen=True)
class UntranslatedPageIssue:
    """整页未翻译硬拦截结论（译图目标语占比过低，或译图与原图几乎相同）。"""

    reason: str  # "low_target_language_ratio" | "near_identical_pixels" | "both"
    detail: str
    feedback: str
    target_ratio: float | None = None
    pixel_mad: float | None = None


@dataclass
class OcrPatchResult:
    """双图 OCR 定位替换 + 二次 OCR 复检的最终结论（译图保持干净，不画标注框）。"""

    applied: bool = False
    recheck_passed: bool = False
    replaced_count: int = 0
    watermark_replaced_count: int = 0
    patched_image_path: str = ""
    review_spots: list[ReviewSpot] = field(default_factory=list)
    review_issues: list[dict[str, Any]] = field(default_factory=list)
    page_review: dict[str, Any] | None = None
    replaced_details: list[str] = field(default_factory=list)
    retry_feedback: str = ""
    message: str = ""
    drawing_read: bool = False   # 译文图里读出了字；一个字都没读出来，不算核对过


@dataclass
class CleanPageResult:
    """单页图像重绘「贴回 + 核对 + 最多重绘 2 次择优」结果，供输出阶段获取干净页与可选 PageReview。"""

    clean_image_path: str
    page_review: dict[str, Any] | None = None
    attempts: int = 1
    patch_result: OcrPatchResult | None = None
    score: tuple[int, int] = (0, 0)


# ── 基础文本、数字与标签辅助 ──────────────────────────────────────────────────


def _digits_only(token: str) -> str:
    return "".join(DIGITS_ONLY_RE.findall(normalize_for_numbers(token)))


def _is_adjacent_space_split_in_text(tok: str, text: str) -> bool:
    """判断本地 OCR 粘连数字（>=3 位，含小数）是否已作为同行物理紧邻空格分隔的两段数字存在于 text 中。"""
    if not text:
        return False
    norm = strict_num_key(tok)
    if not norm or len(_digits_only(norm)) < 3 or not re.fullmatch(r"\d+(?:\.\d+)?", norm):
        return False
    for idx in range(1, len(norm)):
        left, right = norm[:idx], norm[idx:]
        if left[-1] == "." or right[0] == ".":
            continue
        pat = rf"(?<!\d)(?<!\d[.,]){re.escape(left)}[^\S\r\n]+{re.escape(right)}(?!\d)(?![.,]\d)"
        if re.search(pat, text):
            return True
    return False


def _extract_number_tokens(text: str) -> tuple[str, ...]:
    norm = normalize_for_numbers(text)
    out: list[str] = []
    for m in _NUMBER_TOKEN_RE.finditer(norm):
        tok = m.group(0).strip(".,:/")
        digits = _digits_only(tok)
        if not digits:
            continue
        if len(digits) >= 2 or "." in tok or "," in tok or "/" in tok or ":" in tok:
            out.append(tok)
    return tuple(out)


_SINGLE_DIGIT_TOKEN_RE = re.compile(r"(?<![\d.,:/-])(\d)(?![\d.,:/-])")
_STANDALONE_SINGLE_VALUE_RE = re.compile(
    r"^\s*(\d)\s*(?:(?:KD|USD|EUR|RMB|CNY|SAR|AED|GBP|JPY|KG|TON|T|MT|PCS|BAGS?|吨|公斤|千克|袋|件|箱|个|台|套|包|支|根|米|m|cm|mm|%)\.?)?\s*$",
    re.IGNORECASE,
)
_SERIAL_COL_HEADER_RE = re.compile(
    r"^(?:no\.?|#|s/?n|sr\.?(?:\s*no\.?)?|item(?:\s*no\.?)?|seq\.?|line|序号|序|编号|项次|项号|行号|م|الرقم)$",
    re.IGNORECASE,
)
_DATA_VALUE_LABEL_KEYS: frozenset[str] = frozenset(
    {
        "qty",
        "unit_price",
        "weight",
        "total",
        "invoice_no",
        "ref_no",
        "reg_no",
        "civil_id",
        "hs_code",
        "tax_no",
        "customer_id",
        "order_no",
    }
)
_PAGE_NUM_LINE_RE = re.compile(
    r"^\s*(?:[-–—]?\s*\d{1,4}\s*[-–—]?|page\s*\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?"
    r"|第\s*\d{1,4}\s*页(?:\s*[/／]?\s*共\s*\d{1,4}\s*页)?"
    r"|共\s*\d{1,4}\s*页\s*[/／]?\s*第\s*\d{1,4}\s*页"
    r"|\d{1,4}\s*/\s*\d{1,4})\s*$",
    re.IGNORECASE,
)
_EXPLICIT_PAGE_NUM_LINE_RE = re.compile(
    r"^\s*(?:page\s*\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?"
    r"|第\s*\d{1,4}\s*页(?:\s*[/／]?\s*共\s*\d{1,4}\s*页)?"
    r"|共\s*\d{1,4}\s*页\s*[/／]?\s*第\s*\d{1,4}\s*页)\s*$",
    re.IGNORECASE,
)
_DUPLICATE_SENT_WRAPPER_RE = re.compile(r"^重复出现「(.+?)」$")
_ADJACENT_NUM_PAIR_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)[^\S\r\n]+(\d+(?:\.\d+)?)(?!\d)")
_MATH_OR_CODE_CUE_RE = re.compile(
    r"[=←→≤≥<>+−∂∈⊆∉∪∩∀∃{}\^_∑∫λαβσψφντ∆·]|\b(?:def|return|for|while|if|range|pop|sin|cos|exp|tan|log|lim)\b"
)
_STRUCTURAL_SINGLE_PREFIX_RE = re.compile(
    r"(?:figure|fig\.?|table|tab\.?|algorithm|alg\.?|theorem|thm\.?|definition|def\.?|exercise|ex\.?|"
    r"section|sec\.?|chapter|ch\.?|paragraph|para\.?|step|part|item|page|p\.?|vol\.?|no\.?|"
    r"图|表|算法|定理|定义|例|练习|习题|第|节|章|段|段落|步|步骤|页|行|条|项|卷)\s*$",
    re.IGNORECASE,
)
_STRUCTURAL_SINGLE_SUFFIX_RE = re.compile(
    r"^\s*(?:st|nd|rd|th|[.):、]|区|号|楼|层|室|栋|幢|单元|节|章|段|步|页|行|条|项|版|类|级|等|代|期|次|倍|年|月|日|周|天|时|分|秒)",
    re.IGNORECASE,
)
_DATE_PARTS_RE = re.compile(
    r"(?:\b(\d{4})[./-](\d{1,2})[./-](\d{1,2})\b|\b(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b|(\d{4})\s*年\s*(\d{1,2})\s*月(?:\s*(\d{1,2})\s*日)?|(\d{1,2})\s*月\s*(\d{1,2})\s*日)"
)


def _extract_single_digit_tokens(text: str) -> tuple[str, ...]:
    norm = normalize_for_numbers(text)
    return tuple(m.group(1) for m in _SINGLE_DIGIT_TOKEN_RE.finditer(norm))


def _extract_all_number_tokens(text: str) -> tuple[str, ...]:
    """返回文本中所有数字 token（包含 2 位以上数字/小数，以及独立单位数字 0–9）。"""
    multi = list(_extract_number_tokens(text))
    for d in _extract_single_digit_tokens(text):
        if d not in multi:
            multi.append(d)
    return tuple(multi)


def _detect_unit_kind(text: str) -> str:
    norm = normalize_for_numbers(text)
    has_ton = bool(TON_RE.search(norm) or NUM_TON_RE.search(norm))
    has_kg = bool(KG_RE.search(norm) or NUM_KG_RE.search(norm))
    if has_ton and not has_kg:
        return "ton"
    if has_kg and not has_ton:
        return "kg"
    return ""


def _canonical_label_key(text: str) -> str:
    cleaned = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not cleaned:
        return ""
    for key, pattern in _LABEL_PATTERNS:
        if pattern.search(cleaned):
            return key
    return ""


def _norm_label_cmp(text: str) -> str:
    cleaned = unicodedata.normalize("NFKC", str(text or "")).casefold()
    cleaned = _NUMBER_TOKEN_RE.sub(" ", cleaned)
    cleaned = _NON_ALNUM_RE.sub("", cleaned)
    return cleaned.strip()


def _split_inline_label_and_value(text: str) -> tuple[str, str]:
    """把「标签：值」或 RTL「值 : 标签」拆成 (label, value)；无明显分隔时按去数字部分提取标签。"""
    raw = str(text or "").strip()
    if not raw:
        return "", ""
    # 优先按冒号/全角冒号切分
    for sep in ("：", ":"):
        if sep in raw:
            left, right = raw.split(sep, 1)
            left_s, right_s = left.strip(), right.strip()
            left_d = len(_digits_only(left_s))
            right_d = len(_digits_only(right_s))
            if right_d > left_d and left_s:
                return left_s, right_s
            if left_d > right_d and right_s:
                return right_s, left_s
    # 无冒号时把非数字文字作为标签候选
    nums = _extract_number_tokens(raw)
    if not nums:
        return raw, ""
    stripped = _NUMBER_TOKEN_RE.sub(" ", raw)
    stripped = re.sub(r"[\s:：\-–—/]+", " ", stripped).strip()
    if len(stripped) >= 2 and any(ch.isalpha() for ch in stripped):
        return stripped, " ".join(nums)
    return "", raw


def _edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur.append(min(cur[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = cur
    return prev[-1]


def number_pair_distance(src_tok: str, red_tok: str) -> int | None:
    """判断两个数字/编号串是否属于「差 1–2 位或截断」的近似配对；不匹配返回 None。

    整数与小数（如 36415 与 36.413）绝不互相配对。"""
    if ("." in normalize_for_numbers(src_tok)) != ("." in normalize_for_numbers(red_tok)):
        return None
    sd = _digits_only(src_tok)
    rd = _digits_only(red_tok)
    if not sd or not rd or sd == rd:
        return None
    min_len = min(len(sd), len(rd))
    max_len = max(len(sd), len(rd))
    if min_len < 3 or max_len < 4:
        return None
    dist = _edit_distance(sd, rd)
    if dist == 1 and max_len >= 4:
        return dist
    if dist == 2 and max_len >= 5 and (dist / max_len) <= 0.35:
        return dist
    if (sd in rd or rd in sd) and abs(len(sd) - len(rd)) <= 2 and min_len >= 4:
        return abs(len(sd) - len(rd))
    return None


def _box_valid(box: Any) -> TypeGuard[Sequence[float]]:
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return False
    x0, y0, x1, y1 = (float(v) for v in box)
    return x1 > x0 + 1.0 and y1 > y0 + 1.0


def _box_area(box: tuple[float, float, float, float]) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _box_intersection_area(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    return ix * iy


def _box_overlap_ratio(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> float:
    inter = _box_intersection_area(a, b)
    denom = min(_box_area(a), _box_area(b))
    return inter / denom if denom > 1.0 else 0.0


def _box_iou(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> float:
    inter = _box_intersection_area(a, b)
    union = _box_area(a) + _box_area(b) - inter
    return inter / union if union > 1.0 else 0.0


def _clamp_box(
    box: Sequence[float], width: int, height: int
) -> tuple[float, float, float, float]:
    x0 = max(0.0, min(float(width - 1), float(box[0])))
    y0 = max(0.0, min(float(height - 1), float(box[1])))
    x1 = max(x0 + 1.0, min(float(width), float(box[2])))
    y1 = max(y0 + 1.0, min(float(height), float(box[3])))
    return (x0, y0, x1, y1)


def _box_ink_luma_and_faint_share(gray: Image.Image, box: tuple[float, float, float, float]) -> tuple[float, float]:
    """估算框内非白纸背景（< 235）最暗 25% 墨迹均值及淡灰占比；仅 >200,000px 按原比例 NEAREST 抽样。"""
    w, h = gray.size
    x0, y0, x1, y1 = _clamp_box(box, w, h)
    crop = gray.crop((int(x0), int(y0), max(int(x0) + 1, int(x1)), max(int(y0) + 1, int(y1))))
    if (area := crop.width * crop.height) > 200_000:
        scale = math.sqrt(200_000.0 / float(area))
        crop = crop.resize((max(1, round(crop.width * scale)), max(1, round(crop.height * scale))), Image.Resampling.NEAREST)
    hist = crop.histogram()[:256]
    total = sum(hist)
    non_bg = sum(hist[:235])
    if total <= 0 or non_bg < max(1, int(total * 0.002)):
        return 255.0, 0.0
    dark_budget, acc_count, acc_sum = max(1, int(non_bg * 0.25)), 0, 0
    for level in range(235):
        if not (c := hist[level]):
            continue
        take = min(c, dark_budget - acc_count)
        acc_sum += take * level
        acc_count += take
        if acc_count >= dark_budget:
            break
    return acc_sum / max(1, acc_count), sum(hist[WATERMARK_INK_LUMA_CUTOFF:235]) / float(non_bg)


def _box_ink_luma(gray: Image.Image, box: tuple[float, float, float, float]) -> float:
    """估算框内非白纸背景墨迹（最暗 25%）平均灰度：深黑正文 20–70，淡灰水印 135–220。"""
    return _box_ink_luma_and_faint_share(gray, box)[0]


# ── 步骤 1：双图 OCR 收集数值、单位、编号、标签与框 ─────────────────────────────


def _run_ocr_on_image(
    image: Image.Image,
    ocr_reader: Callable[..., list[dict]],
    *,
    packs: tuple[str, ...] = (),
    own: str = "",
    force_long_edge: float = 0.0,
) -> list[dict[str, Any]]:
    """对 PIL 图像运行本地 ocr_reader，并把所有 display_box 折算回 image.size 像素坐标。"""
    gray = image.convert("L")
    orig_w, orig_h = gray.size
    if orig_w <= 0 or orig_h <= 0:
        return []
    long_edge = max(orig_w, orig_h)
    if force_long_edge > 0 and abs(long_edge - force_long_edge) > 64:
        scale = force_long_edge / long_edge
        work_gray = gray.resize(
            (max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale)))),
            Image.Resampling.LANCZOS if scale < 1.0 else Image.Resampling.BICUBIC,
        )
    elif 0 < long_edge < 2000:
        scale = OCR_TARGET_LONG_EDGE / long_edge
        work_gray = gray.resize(
            (max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale)))),
            Image.Resampling.BICUBIC,
        )
    else:
        work_gray = gray
    ocr_w, ocr_h = work_gray.size
    sx = orig_w / float(ocr_w)
    sy = orig_h / float(ocr_h)

    try:
        if packs:
            raw_rows = ocr_reader(work_gray, None, packs=packs, own=own)
        else:
            raw_rows = ocr_reader(work_gray)
    except TypeError as exc:
        logger.debug(f"[PDF 局部替换] ocr_reader 不接受语言包参数，回退单参数调用：{exc!r}")
        raw_rows = ocr_reader(work_gray)

    scaled: list[dict[str, Any]] = []
    for r in raw_rows or []:
        text = str(r.get("source_text") or "").strip()
        box = r.get("display_box")
        if not text or not _box_valid(box):
            continue
        bx = (float(box[0]) * sx, float(box[1]) * sy, float(box[2]) * sx, float(box[3]) * sy)
        item: dict[str, Any] = {
            "source_text": text,
            "display_box": _clamp_box(bx, orig_w, orig_h),
            "display_rotation": int(r.get("display_rotation") or 0),
            "origin": str(r.get("origin") or "ocr"),
            "unsure_numeric": bool(r.get("unsure_numeric")),
            "ocr_vision_digit_conflict": bool(r.get("ocr_vision_digit_conflict")),
        }
        words = r.get("words")
        if isinstance(words, list) and words:
            scaled_words: list[dict[str, Any]] = []
            for w in words:
                wb = w.get("box") if isinstance(w, dict) else None
                if isinstance(w, dict) and _box_valid(wb):
                    scaled_words.append(
                        {
                            "text": str(w.get("text") or ""),
                            "box": _clamp_box(
                                (
                                    float(wb[0]) * sx,
                                    float(wb[1]) * sy,
                                    float(wb[2]) * sx,
                                    float(wb[3]) * sy,
                                ),
                                orig_w,
                                orig_h,
                            ),
                        }
                    )
            if scaled_words:
                item["words"] = scaled_words
        scaled.append(item)
    return scaled


def _compute_value_box(
    text: str,
    full_box: tuple[float, float, float, float],
    parts: tuple[tuple[str, tuple[float, float, float, float]], ...],
    words: list[dict[str, Any]] | None,
    target_token: str = "",
) -> tuple[float, float, float, float]:
    """在「标签 + 值」同一行里尽量切出只覆盖数值/单位的子框，保留已译好的中文标签。"""
    x0, y0, x1, y1 = full_box
    width = x1 - x0
    if width <= 2.0:
        return full_box

    # 1. 若同行由多个紧邻子框合并而来，有指定 target_token 时只取命中该 token 的子框（及紧邻单位），
    #    避免表格同行里多个单元格合框时把整行全部圈进去。
    if len(parts) >= 2:
        t_digits = _digits_only(target_token) if target_token else ""
        t_key = strict_num_key(target_token) if target_token else ""
        t_is_dec = "." in t_key
        matched_boxes: list[tuple[float, float, float, float]] = []
        for idx, (ptxt, pbox) in enumerate(parts):
            if t_digits:
                p_nums = _extract_number_tokens(ptxt)
                p_raw_digits = DIGITS_ONLY_RE.findall(normalize_for_numbers(ptxt))
                has_tok = any(
                    strict_num_key(pn) == t_key
                    or (not t_is_dec and "." not in strict_num_key(pn) and _digits_only(pn) == t_digits)
                    for pn in p_nums
                ) or (not t_is_dec and t_digits in p_raw_digits)
            else:
                has_tok = bool(_extract_number_tokens(ptxt))
            if has_tok:
                matched_boxes.append(pbox)
                # 紧跟在数字后面的纯单位/货币碎块（如 "KG" / "طن" / "AED" / "公斤"）一并纳入
                if idx + 1 < len(parts):
                    ntxt, nbox = parts[idx + 1]
                    if _detect_unit_kind(ntxt) or re.fullmatch(
                        r"(?:KD|USD|EUR|RMB|CNY|SAR|AED|KG|TON|T|MT|PCS|BAGS?)", ntxt.strip(), re.I
                    ):
                        matched_boxes.append(nbox)
                if t_digits:
                    break
        if matched_boxes and (len(matched_boxes) < len(parts) or t_digits):
            return (
                min(b[0] for b in matched_boxes),
                min(b[1] for b in matched_boxes),
                max(b[2] for b in matched_boxes),
                max(b[3] for b in matched_boxes),
            )

    # 2. 若 PP-OCR 给了逐词框，优先取含数字与紧邻单位词的并集
    if words and len(words) >= 2:
        wboxes: list[tuple[float, float, float, float]] = []
        for idx, w in enumerate(words):
            wt = str(w.get("text") or "")
            wb = w.get("box")
            if not _box_valid(wb):
                continue
            has_tok = (
                bool(target_token and _digits_only(target_token) and _digits_only(target_token) in _digits_only(wt))
                or bool(_extract_number_tokens(wt))
            )
            if has_tok:
                wboxes.append((float(wb[0]), float(wb[1]), float(wb[2]), float(wb[3])))
                if idx + 1 < len(words):
                    nt = str(words[idx + 1].get("text") or "")
                    nb = words[idx + 1].get("box")
                    if _box_valid(nb) and (_detect_unit_kind(nt) or len(nt.strip()) <= 4 and nt.strip().isalpha()):
                        wboxes.append((float(nb[0]), float(nb[1]), float(nb[2]), float(nb[3])))
        if wboxes and len(wboxes) < len(words):
            return (
                min(b[0] for b in wboxes),
                min(b[1] for b in wboxes),
                max(b[2] for b in wboxes),
                max(b[3] for b in wboxes),
            )

    # 3. 含冒号分隔的「标签：值」或 RTL「值 : 标签」，按字符视觉权重切出值一侧
    for sep in ("：", ":"):
        if sep in text:
            left, right = text.split(sep, 1)
            left_s, right_s = left.strip(), right.strip()
            if not left_s or not right_s:
                continue
            left_d = len(_digits_only(left_s))
            right_d = len(_digits_only(right_s))

            def _vis_w(s: str) -> float:
                return sum(1.6 if _CJK_CHAR_RE.match(ch) else 1.0 for ch in s)

            lw = max(1.0, _vis_w(left_s) + 0.6)
            rw = max(1.0, _vis_w(right_s))
            total_w = lw + rw
            if right_d > left_d and left_d == 0:
                if _RTL_CHAR_RE.search(left_s):
                    # RTL 视觉顺序：标签在右，值在左
                    val_x1 = x0 + width * (rw / total_w)
                    return (x0, y0, max(x0 + 4.0, val_x1), y1)
                val_x0 = x0 + width * (lw / total_w)
                return (min(x1 - 4.0, val_x0), y0, x1, y1)
            if left_d > right_d and right_d == 0:
                val_x1 = x0 + width * (lw / total_w)
                return (x0, y0, max(x0 + 4.0, val_x1), y1)

    return full_box


def _matches_approved_target(norm_key: str, approved_norm_keys: set[str]) -> bool:
    """判断单行译文规范串是否命中已批准译文白名单（含折行子串与 2-gram 重叠 >= 0.70）。"""
    if not norm_key or not approved_norm_keys:
        return False
    if norm_key in approved_norm_keys:
        return True
    if len(norm_key) < 6:
        return False
    if any(norm_key in ak or (len(ak) >= 6 and ak in norm_key and len(ak) >= len(norm_key) * 0.70) for ak in approved_norm_keys):
        return True
    if len(norm_key) < 8:
        return False
    text_grams = Counter(norm_key[i : i + 2] for i in range(len(norm_key) - 1))
    total_grams = float(max(1, sum(text_grams.values())))
    for ak in approved_norm_keys:
        if len(ak) >= 6:
            ak_grams = Counter(ak[i : i + 2] for i in range(len(ak) - 1))
            if sum(min(cnt, ak_grams[bg]) for bg, cnt in text_grams.items()) / total_grams >= 0.70:
                return True
    return False


def _looks_like_horizontal_body_sentence(text: str, bh: float, img_h: float, rotation: int = 0) -> bool:
    """判断一个 OCR 框是否明显是正常水平多词正文句（而非背景水印）。"""
    if rotation % 180 != 0 or bh >= 0.045 * img_h or _WATERMARK_KEYWORD_RE.search(text):
        return False
    return len(_LATIN_WORD_TOKEN_RE.findall(text)) >= 4 or len(_CJK_CHAR_RE.findall(text)) >= 8


def _is_watermark_candidate(
    gray: Image.Image, text: str, box: tuple[float, float, float, float], *,
    approved_norm_keys: set[str], require_target_script: bool = False, is_redrawn: bool = False, rotation: int = 0,
) -> bool:
    """判断 OCR 框是否为低对比度水印（排除正文与已批准折行译文；译图侧严禁把多词正文或超宽单行标为水印）。"""
    compact = re.sub(r"\s+", "", text)
    if not compact or _matches_approved_target(_norm_label_cmp(text), approved_norm_keys) or _extract_number_tokens(text) or _detect_unit_kind(text) or _RESIDUAL_DATE_FIELD_RE.search(text):
        return False
    img_w, img_h = gray.size
    bw, bh = box[2] - box[0], box[3] - box[1]
    if _looks_like_horizontal_body_sentence(text, bh, float(img_h), rotation):
        return False
    ink_luma, faint_share = _box_ink_luma_and_faint_share(gray, box)
    giant_sparse = bh >= 0.045 * img_h and len(compact) <= 6
    if require_target_script:
        if not _CJK_CHAR_RE.search(compact):
            return False
        return (giant_sparse and (ink_luma >= 100.0 or faint_share >= 0.30)) or (135.0 <= ink_luma <= 240.0 and bw >= 24.0 and bh >= 16.0)
    if is_redrawn:
        if rotation % 180 == 0 and bw > MAX_WATERMARK_SINGLE_LINE_WIDTH_RATIO * img_w and bh < 0.045 * img_h and not _WATERMARK_KEYWORD_RE.search(text):
            return False
        return (
            (giant_sparse and (ink_luma >= 115.0 or faint_share >= 0.30))
            or bool(_WATERMARK_KEYWORD_RE.search(text) and 135.0 <= ink_luma <= 240.0)
            or (135.0 <= ink_luma <= 240.0 and bw >= 24.0 and bh >= 16.0 and (rotation % 180 != 0 or len(compact) <= 12))
        )
    return (
        bool(_WATERMARK_KEYWORD_RE.search(text) and ink_luma >= 115.0)
        or (giant_sparse and (ink_luma >= 100.0 or faint_share >= 0.30))
        or (135.0 <= ink_luma <= 240.0 and bw >= 24.0 and bh >= 14.0)
    )


def _faint_watermark_pixel_ratio(gray: Image.Image) -> float:
    """估算页面中淡灰水印/底纹像素（灰度 155..235）占比，供判断是否触发去水印深墨补检。"""
    w, h = gray.size
    if w <= 0 or h <= 0:
        return 0.0
    long_edge = max(w, h)
    sample = gray.resize((max(1, round(w * 600.0 / long_edge)), max(1, round(h * 600.0 / long_edge))), Image.Resampling.BILINEAR) if long_edge > 600 else gray
    hist = sample.histogram()[:256]
    total = sum(hist)
    return (sum(hist[WATERMARK_INK_LUMA_CUTOFF:236]) / float(total)) if total > 0 else 0.0


def _has_faint_watermark(gray: Image.Image, items: Sequence[OcrItem] = ()) -> bool:
    """只在检测到淡灰水印的页触发去水印深墨通道 OCR（无水印电子排版页零触发）。"""
    return any(it.is_watermark for it in items) or _faint_watermark_pixel_ratio(gray) >= FAINT_WATERMARK_PIXEL_RATIO


def _merge_missing_ocr_rows(base_rows: list[dict[str, Any]], extra_rows: Sequence[dict[str, Any]], *, origin_tag: str) -> None:
    """将去水印深墨通道新检出或补齐更长数字的文本框并入 raw_rows。"""
    for nr in extra_rows:
        ntxt = str(nr.get("source_text") or "").strip()
        nbox = nr.get("display_box")
        if not ntxt or not _box_valid(nbox):
            continue
        nbox_t = (float(nbox[0]), float(nbox[1]), float(nbox[2]), float(nbox[3]))
        n_nums = _extract_all_number_tokens(ntxt)
        matched = False
        for er in base_rows:
            er_box = er["display_box"]
            if _box_iou(er_box, nbox_t) >= 0.35 or _box_overlap_ratio(er_box, nbox_t) >= 0.50:
                er_nums = _extract_all_number_tokens(er["source_text"])
                if n_nums and er_nums and any(_is_truncated_token_of(et, nt) for et in er_nums for nt in n_nums):
                    er["source_text"] = ntxt
                matched = True
                break
        if not matched and (n_nums or _detect_unit_kind(ntxt) or len(_norm_label_cmp(ntxt)) >= 2):
            base_rows.append({**nr, "display_box": nbox_t, "origin": origin_tag})


def augment_watermark_ocr_rows(
    gray: Image.Image,
    rows: list[dict[str, Any]],
    ocr_reader: Callable[..., list[dict]],
    *,
    packs: tuple[str, ...] = (),
    own: str = "",
) -> list[dict[str, Any]]:
    """若检测到淡灰水印，补跑一次深墨通道 OCR 并合并新检出的文字框（无水印页零额外调用）。"""
    if not _has_faint_watermark(gray):
        return rows
    ink_gray = gray.point([255 if i >= WATERMARK_INK_LUMA_CUTOFF else i for i in range(256)])
    extra = ocr_reader(ink_gray, None, packs=packs, own=own) if packs else ocr_reader(ink_gray)
    base: list[dict[str, Any]] = [
        {**r, "source_text": str(r.get("source_text") or "").strip(), "display_box": tuple(float(v) for v in r["display_box"][:4])}
        for r in rows
        if isinstance(r, dict) and str(r.get("source_text") or "").strip() and _box_valid(r.get("display_box"))
    ]
    _merge_missing_ocr_rows(base, extra or (), origin_tag="ocr_watermark_ink")
    return base


def build_redrawn_verify_lines(rows: Sequence[dict[str, Any]], img_size: tuple[int, int]) -> list[str]:
    """在原有行合并结果上补充竖排单位归并（如 36.411 公斤）；不混入逻辑拼接行，避免自重复误报。"""
    lines = merge_ocr_rows_to_lines(rows)
    items = _build_items_from_ocr_rows(rows, img_size)
    for it in items:
        if not it.is_watermark and it.vertical_unit_text and it.vertical_unit_text not in lines:
            lines.append(it.vertical_unit_text)
    return lines


def extract_ocr_items(
    image: Image.Image,
    ocr_reader: Callable[..., list[dict]],
    *,
    packs: tuple[str, ...] = (),
    own: str = "",
    extra_rows: Sequence[dict[str, Any]] = (),
    extra_page_size: tuple[float, float] | None = None,
    approved_targets: Sequence[str] = (),
    also_default_digits: bool = False,
    watermark_require_target_script: bool = False,
    watermark_ink_hint: bool = False,
    watermark_is_redrawn: bool = False,
) -> list[OcrItem]:
    """对单张页面图像做 OCR 并聚合成行级 OcrItem（含紧贴子框、标签归属与水印识别）。"""
    gray = image.convert("L")
    img_w, img_h = image.size
    raw_rows = _run_ocr_on_image(image, ocr_reader, packs=packs, own=own)
    # 剔除扫描件上偶发吞并半页的 1–2 字巨型噪点框（如把整块表格/水印框成一个 1500×1500 的「二」），
    # 避免后续合并/去重误吞真正的小文本框。
    page_area = float(max(1, img_w * img_h))
    raw_rows = [
        r for r in raw_rows
        if not (
            len(re.sub(r"\s+", "", r["source_text"])) <= 2
            and not _extract_number_tokens(r["source_text"])
            and (
                (r["display_box"][3] - r["display_box"][1]) > img_h * 0.20
                or _box_area(r["display_box"]) > page_area * 0.12
            )
        )
    ]

    # 源页带非拉丁语言包时，再补一次默认西文/数字 OCR，把阿拉伯文包可能漏掉的纯数字补齐；
    # 若源页是高分辨率扫描图（长边 > 2300px，300 DPI 下切片接缝容易漏检小数字如 36415 与页脚号码），
    # 再在 2000px 尺度补读一次纯数字/西文，同时剔除落入已有长行内且只是截断前缀的噪点框（如 29384 / 36.41 / 58）
    # 以及纯零水印杂点（如 000）。
    if also_default_digits and packs:
        digit_passes: list[list[dict[str, Any]]] = [_run_ocr_on_image(image, ocr_reader, packs=(), own="")]
        if max(img_w, img_h) > 2300:
            digit_passes.append(_run_ocr_on_image(image, ocr_reader, packs=(), own="", force_long_edge=2000.0))
        for digit_rows in digit_passes:
            for dr in digit_rows:
                d_nums = _extract_all_number_tokens(dr["source_text"])
                if not d_nums:
                    continue
                if all(_is_pure_zero_token(t) for t in d_nums) and not _norm_label_cmp(dr["source_text"]):
                    continue
                dbox = dr["display_box"]
                matched_existing = False
                for er in raw_rows:
                    er_box = er["display_box"]
                    iou = _box_iou(er_box, dbox)
                    overlap = _box_overlap_ratio(er_box, dbox)
                    if iou >= 0.45:
                        er_toks = _extract_all_number_tokens(er["source_text"])
                        er_keys = {strict_num_key(t) for t in er_toks}
                        new_toks = [
                            t for t in d_nums
                            if strict_num_key(t) not in er_keys
                            and not _is_pure_zero_token(t)
                            and not any(_is_truncated_token_of(t, et) for et in er_toks)
                        ]
                        if new_toks:
                            er["source_text"] = f"{er['source_text']} {dr['source_text']}".strip()
                        matched_existing = True
                        break
                    if overlap >= 0.50:
                        er_toks = _extract_all_number_tokens(er["source_text"])
                        if er_toks and all(
                            any(
                                strict_num_key(t) == strict_num_key(et)
                                or _is_truncated_token_of(t, et)
                                or (len(_digits_only(t)) == 1 and _digits_only(t) in _digits_only(et))
                                for et in er_toks
                            )
                            for t in d_nums
                        ):
                            matched_existing = True
                            break
                if not matched_existing:
                    dr["origin"] = "ocr_digit_pass"
                    raw_rows.append(dr)

    # 仅在检测到淡灰水印的页补跑一次去水印深墨通道 OCR（淡灰 >=155 推白），捞回被斜水印压住的表格数字/单位
    approved_norm_keys_pre = {_norm_label_cmp(t) for t in approved_targets if _norm_label_cmp(t)}
    has_wm_box = any(
        _is_watermark_candidate(
            gray,
            str(r["source_text"]),
            r["display_box"],
            approved_norm_keys=approved_norm_keys_pre,
            require_target_script=watermark_require_target_script,
            is_redrawn=watermark_is_redrawn,
            rotation=int(r.get("display_rotation") or 0),
        )
        for r in raw_rows
    )
    if watermark_ink_hint or has_wm_box or _faint_watermark_pixel_ratio(gray) >= FAINT_WATERMARK_PIXEL_RATIO:
        ink_gray = gray.point([255 if i >= WATERMARK_INK_LUMA_CUTOFF else i for i in range(256)])
        ink_packs = () if (also_default_digits and packs) else packs
        ink_own = "" if not ink_packs else own
        _merge_missing_ocr_rows(raw_rows, _run_ocr_on_image(ink_gray, ocr_reader, packs=ink_packs, own=ink_own), origin_tag="ocr_watermark_ink")

    # 合并预读阶段留下的原生 PDF 文字层 / 视觉模型确认框（折算到 image.size）
    if extra_rows and extra_page_size and extra_page_size[0] > 0 and extra_page_size[1] > 0:
        sx = img_w / float(extra_page_size[0])
        sy = img_h / float(extra_page_size[1])
        for er in extra_rows:
            etxt = str(er.get("source_text") or "").strip()
            ebox_raw = er.get("display_box")
            if not etxt or not _box_valid(ebox_raw):
                continue
            ebox = _clamp_box(
                (
                    float(ebox_raw[0]) * sx,
                    float(ebox_raw[1]) * sy,
                    float(ebox_raw[2]) * sx,
                    float(ebox_raw[3]) * sy,
                ),
                img_w,
                img_h,
            )
            e_nums = _extract_number_tokens(etxt)
            e_rot = int(er.get("display_rotation") or 0)
            origin = str(er.get("origin") or "ocr")
            unsure_num = bool(er.get("unsure_numeric"))
            digit_conflict = bool(er.get("ocr_vision_digit_conflict"))
            trusted_extra = origin in {"native", "model_read"} and not unsure_num and not digit_conflict
            if trusted_extra:
                # 视觉预读/原生文字层无冲突时无条件优先于本地 OCR，并剔除已被合并框覆盖的局部 OCR 噪点框
                new_row: dict[str, Any] = {
                    "source_text": etxt,
                    "display_box": ebox,
                    "display_rotation": e_rot,
                    "origin": origin,
                    "unsure_numeric": False,
                    "ocr_vision_digit_conflict": False,
                }
                if isinstance(er.get("words"), list):
                    new_row["words"] = er["words"]
                kept_rows: list[dict[str, Any]] = []
                inserted = False
                for rr in raw_rows:
                    rr_origin = str(rr.get("origin") or "ocr")
                    rr_box = rr["display_box"]
                    same_orient = int(rr.get("display_rotation") or 0) % 180 == e_rot % 180
                    if rr_origin not in {"native", "model_read"} and same_orient:
                        covered_ratio = _box_intersection_area(ebox, rr_box) / max(1.0, _box_area(rr_box))
                        if _box_iou(rr_box, ebox) >= 0.50 or covered_ratio >= 0.65:
                            if not inserted:
                                kept_rows.append(new_row)
                                inserted = True
                            continue
                    kept_rows.append(rr)
                if not inserted:
                    kept_rows.append(new_row)
                raw_rows = kept_rows
            else:
                replaced = False
                for idx, rr in enumerate(raw_rows):
                    if _box_iou(rr["display_box"], ebox) >= 0.50:
                        # 存在 unsure / 冲突标记时维持保守策略：仅在数字不少于原 OCR 时覆盖
                        if origin in {"native", "model_read"} and len(_digits_only(etxt)) >= len(_digits_only(rr["source_text"])):
                            raw_rows[idx] = {
                                **rr,
                                "source_text": etxt,
                                "display_box": ebox,
                                "origin": origin,
                                "unsure_numeric": unsure_num,
                                "ocr_vision_digit_conflict": digit_conflict,
                            }
                        replaced = True
                        break
                if not replaced and (origin in {"native", "model_read"} or e_nums):
                    raw_rows.append(
                        {
                            "source_text": etxt,
                            "display_box": ebox,
                            "display_rotation": e_rot,
                            "origin": origin,
                            "unsure_numeric": unsure_num,
                            "ocr_vision_digit_conflict": digit_conflict,
                        }
                    )
            # 若高尺度补读框落在原生文字层/视觉确认框内且只是其数字截断前缀（如 36.41 ⊂ 36.415、29384 ⊂ 29384750），剔除该噪点框
            if e_nums:
                raw_rows = [
                    rr for rr in raw_rows
                    if not (
                        rr.get("origin") == "ocr_digit_pass"
                        and _box_overlap_ratio(ebox, rr["display_box"]) >= 0.50
                        and (r_nums := _extract_number_tokens(rr["source_text"]))
                        and all(
                            any(strict_num_key(rt) == strict_num_key(et) or _is_truncated_token_of(rt, et) for et in e_nums)
                            for rt in r_nums
                        )
                    )
                ]

    # 水平紧邻碎块按同行聚类：限制高度比 <= 2.0 且间距按较矮盒高算，
    # 防止一个高大杂框/跨行表格框把整片页面或整行多列吞并成一个巨框。
    horizontal = [r for r in raw_rows if int(r.get("display_rotation") or 0) % 180 == 0]
    rotated = [r for r in raw_rows if int(r.get("display_rotation") or 0) % 180 != 0]

    horizontal.sort(
        key=lambda r: ((r["display_box"][1] + r["display_box"][3]) * 0.5, r["display_box"][0])
    )
    lines: list[list[dict[str, Any]]] = []
    for r in horizontal:
        x0, y0, x1, y1 = r["display_box"]
        h = y1 - y0
        yc = (y0 + y1) * 0.5
        placed = False
        if h <= img_h * 0.08:
            for line in reversed(lines[-6:]):
                ly0 = min(item["display_box"][1] for item in line)
                ly1 = max(item["display_box"][3] for item in line)
                lh = ly1 - ly0
                if lh > img_h * 0.08 or max(h, lh) > 2.0 * max(1.0, min(h, lh)):
                    continue
                lyc = (ly0 + ly1) * 0.5
                overlap = min(y1, ly1) - max(y0, ly0)
                if overlap >= 0.55 * min(h, lh) and abs(yc - lyc) <= 0.45 * min(h, lh):
                    line.append(r)
                    placed = True
                    break
        if not placed:
            lines.append([r])

    merged_rows: list[dict[str, Any]] = []
    for line in lines:
        line.sort(key=lambda r: r["display_box"][0])
        group: list[dict[str, Any]] = [line[0]]
        for r in line[1:]:
            prev_x1 = max(item["display_box"][2] for item in group)
            prev_h = max(item["display_box"][3] - item["display_box"][1] for item in group)
            h = r["display_box"][3] - r["display_box"][1]
            gap = r["display_box"][0] - prev_x1
            if max(prev_h, h) <= 2.0 * max(1.0, min(prev_h, h)) and gap <= 0.65 * min(prev_h, h):
                group.append(r)
            else:
                merged_rows.append(_collapse_group(group))
                group = [r]
        merged_rows.append(_collapse_group(group))

    for r in rotated:
        merged_rows.append(_collapse_group([r]))

    approved_norm_keys = {_norm_label_cmp(t) for t in approved_targets if _norm_label_cmp(t)}
    items: list[OcrItem] = []
    for mr in merged_rows:
        text = str(mr["source_text"])
        box = mr["display_box"]
        parts = tuple(mr.get("parts") or ((text, box),))
        words = mr.get("words")
        nums = _extract_number_tokens(text)
        unit_kind = _detect_unit_kind(text)
        label_text, _ = _split_inline_label_and_value(text)
        label_key = _canonical_label_key(label_text) or _canonical_label_key(text)
        value_box = _compute_value_box(text, box, parts, words) if nums else box
        is_wm = _is_watermark_candidate(
            gray,
            text,
            box,
            approved_norm_keys=approved_norm_keys,
            require_target_script=watermark_require_target_script,
            is_redrawn=watermark_is_redrawn,
            rotation=int(mr.get("display_rotation") or 0),
        )
        items.append(
            OcrItem(
                text=text,
                box=box,
                rotation=int(mr.get("display_rotation") or 0),
                numbers=nums,
                unit_kind=unit_kind,
                label_text=label_text,
                label_key=label_key,
                value_box=value_box,
                parts=parts,
                origin=str(mr.get("origin") or "ocr"),
                unsure_numeric=bool(mr.get("unsure_numeric")),
                ocr_vision_digit_conflict=bool(mr.get("ocr_vision_digit_conflict")),
                is_watermark=is_wm,
            )
        )

    _attach_neighbor_labels(items)
    _attach_vertical_units(items)
    return items


def _collapse_group(group: list[dict[str, Any]]) -> dict[str, Any]:
    if len(group) == 1:
        r = group[0]
        return {
            **r,
            "parts": ((r["source_text"], r["display_box"]),),
        }
    parts = tuple((r["source_text"], r["display_box"]) for r in group)
    text_parts: list[str] = []
    for idx, (txt, _b) in enumerate(parts):
        if idx == 0:
            text_parts.append(txt)
            continue
        prev = text_parts[-1]
        no_space = bool(
            prev.endswith((":", "：", "/", "-", "("))
            or txt.startswith((":", "：", "/", "-", ")", ".", ","))
            or (_CJK_CHAR_RE.search(prev[-1:]) and _CJK_CHAR_RE.search(txt[:1]))
        )
        text_parts.append(txt if no_space else f" {txt}")
    box = (
        min(r["display_box"][0] for r in group),
        min(r["display_box"][1] for r in group),
        max(r["display_box"][2] for r in group),
        max(r["display_box"][3] for r in group),
    )
    words: list[dict[str, Any]] = []
    for r in group:
        if isinstance(r.get("words"), list):
            words.extend(r["words"])
    return {
        "source_text": "".join(text_parts).strip(),
        "display_box": box,
        "display_rotation": int(group[0].get("display_rotation") or 0),
        "origin": group[0].get("origin") or "ocr",
        "unsure_numeric": any(bool(r.get("unsure_numeric")) for r in group),
        "ocr_vision_digit_conflict": any(bool(r.get("ocr_vision_digit_conflict")) for r in group),
        "parts": parts,
        **({"words": words} if words else {}),
    }


def _attach_neighbor_labels(items: list[OcrItem]) -> None:
    """为纯数值框（含单元格内的单个数字如「1」）挂接同行紧邻或正上方表头标签（例如「数量」下方「1」、「单价」下方「13 AED」）。"""
    label_candidates = [
        it
        for it in items
        if not it.is_watermark
        and it.rotation % 180 == 0
        and not it.numbers
        and not _extract_single_digit_tokens(it.text)
        and (it.label_key or len(_norm_label_cmp(it.text)) >= 2 or _SERIAL_COL_HEADER_RE.match(it.text.strip()))
    ]
    if not label_candidates:
        return
    for it in items:
        has_any_num = bool(it.numbers or _extract_single_digit_tokens(it.text))
        if it.label_key or it.label_text or not has_any_num or it.rotation % 180 != 0:
            continue
        x0, y0, x1, y1 = it.box
        h = max(8.0, y1 - y0)
        yc = (y0 + y1) * 0.5
        best_score = float("inf")
        best_cand: OcrItem | None = None
        for cand in label_candidates:
            cx0, cy0, cx1, cy1 = cand.box
            ch = max(8.0, cy1 - cy0)
            cyc = (cy0 + cy1) * 0.5
            cand_is_known = bool(cand.label_key or _SERIAL_COL_HEADER_RE.match(cand.text.strip()))
            cand_has_colon = cand.text.rstrip().endswith((":", "："))
            # 同行左侧或右侧（兼顾 LTR 与 RTL）；无冒号且非标准标签的普通文字（如表格「描述」列内容）加惩罚，避免抢走正上方表头
            if abs(yc - cyc) <= 0.85 * max(h, ch):
                horiz_gap = x0 - cx1 if cx1 <= x0 + 6.0 else (cx0 - x1 if x1 <= cx0 + 6.0 else -1.0)
                if 0.0 <= horiz_gap <= 9.0 * max(h, ch):
                    penalty = 0.0 if (cand_is_known or cand_has_colon) else 5.0 * max(h, ch)
                    score = horiz_gap + penalty
                    if score < best_score:
                        best_score = score
                        best_cand = cand
            # 正上方（如表格表头或两行字段；兼容多行说明拉高的表格行）
            if cy1 <= y0 + 4.0:
                vgap = y0 - cy1
                h_overlap = min(x1, cx1) - max(x0, cx0)
                if 0.0 <= vgap <= 6.0 * max(h, ch) and h_overlap >= -0.6 * max(h, ch):
                    score = vgap + (1.0 if cand_is_known else 2.5) * max(h, ch)
                    if score < best_score:
                        best_score = score
                        best_cand = cand
        if best_cand is not None:
            it.label_text = best_cand.text
            it.label_key = best_cand.label_key or _canonical_label_key(best_cand.text)


def _attach_vertical_units(items: list[OcrItem]) -> None:
    """将多列表格中竖排拆成上下两行的独立重量单位（如 36.411 上 + 公斤 下、36415 上 + KG 下）按几何同列归并。"""
    for u_it in items:
        if u_it.is_watermark or u_it.rotation % 180 != 0 or u_it.numbers:
            continue
        norm = normalize_for_numbers(u_it.text).strip()
        u_kind = "ton" if STANDALONE_TON_LINE_RE.match(norm) else ("kg" if STANDALONE_KG_LINE_RE.match(norm) else "")
        if not u_kind:
            continue
        ux0, uy0, ux1, uy1 = u_it.box
        uw, uh, uxc = max(8.0, ux1 - ux0), max(8.0, uy1 - uy0), (ux0 + ux1) * 0.5
        best_vgap, best_num = float("inf"), None
        for n_it in items:
            if n_it is u_it or n_it.is_watermark or n_it.rotation % 180 != 0 or not n_it.numbers or n_it.unit_kind:
                continue
            nx0, ny0, nx1, ny1 = n_it.box
            nw, nh = max(8.0, nx1 - nx0), max(8.0, ny1 - ny0)
            vgap = uy0 - ny1
            if ny1 > uy0 + 4.0 or vgap > 1.8 * max(nh, uh):
                continue
            if min(nx1, ux1) - max(nx0, ux0) >= -0.35 * max(nw, uw) and abs((nx0 + nx1) * 0.5 - uxc) <= 0.65 * max(nw, uw):
                if vgap < best_vgap:
                    best_vgap, best_num = vgap, n_it
        if best_num is not None:
            best_num.unit_kind = u_kind
            best_num.vertical_unit_text = f"{best_num.text} {u_it.text.strip()}"


def _build_logical_sentence_lines(items: Sequence[OcrItem], img_w: int) -> list[tuple[str, tuple[float, float, float, float]]]:
    """把同一水平行上被破折号或较宽间隔拆散的短句段聚合成逻辑整行（仅用于自造句检测与定位）。"""
    horiz = [
        it for it in items
        if not it.is_watermark and it.rotation % 180 == 0 and it.text.strip()
        and not _STANDALONE_SINGLE_VALUE_RE.match(normalize_for_numbers(it.text).strip())
    ]
    if len(horiz) < 2:
        return []
    horiz.sort(key=lambda it: ((it.box[1] + it.box[3]) * 0.5, it.box[0]))
    rows: list[list[OcrItem]] = []
    for it in horiz:
        h, yc = max(4.0, it.box[3] - it.box[1]), (it.box[1] + it.box[3]) * 0.5
        placed = False
        for row in reversed(rows[-6:]):
            ry0, ry1 = min(x.box[1] for x in row), max(x.box[3] for x in row)
            rh = max(4.0, ry1 - ry0)
            if max(h, rh) <= 1.8 * min(h, rh) and abs(yc - (ry0 + ry1) * 0.5) <= 0.45 * min(h, rh):
                row.append(it)
                placed = True
                break
        if not placed:
            rows.append([it])

    logical: list[tuple[str, tuple[float, float, float, float]]] = []
    for row in rows:
        if not (2 <= len(row) <= 5):
            continue
        row.sort(key=lambda it: it.box[0])
        if (
            sum(1 for it in row if not it.numbers and (it.label_key or _SERIAL_COL_HEADER_RE.match(it.text.strip()))) >= 2
            or sum(1 for it in row if it.numbers and not _norm_label_cmp(it.text)) >= 2
        ):
            continue
        gap_limit = max(6.5 * max(max(8.0, it.box[3] - it.box[1]) for it in row), float(img_w) * 0.12)
        if any((row[i + 1].box[0] - row[i].box[2]) > gap_limit for i in range(len(row) - 1)):
            continue
        parts_joined: list[str] = [row[0].text.strip()]
        for i in range(len(row) - 1):
            nxt = row[i + 1].text.strip()
            pair_gap = row[i + 1].box[0] - row[i].box[2]
            pair_h = max(8.0, row[i].box[3] - row[i].box[1], row[i + 1].box[3] - row[i + 1].box[1])
            if pair_gap <= 2.5 * pair_h:
                prev_t = parts_joined[-1]
                tight = bool(
                    _CJK_CHAR_RE.search(prev_t[-1:])
                    or _CJK_CHAR_RE.search(nxt[:1])
                    or prev_t.endswith(("，", "、", "：", ":", "（", "("))
                    or nxt.startswith(("，", "、", "：", ":", "）", ")", "。", ".", "！", "？"))
                )
                parts_joined.append(nxt if tight else f" {nxt}")
            else:
                parts_joined.append(f" —— {nxt}")
        logical.append((
            "".join(parts_joined),
            (min(it.box[0] for it in row), min(it.box[1] for it in row), max(it.box[2] for it in row), max(it.box[3] for it in row)),
        ))
    return logical


def _locate_sentence_box(
    sent: str, items: Sequence[OcrItem], logical_lines: Sequence[tuple[str, tuple[float, float, float, float]]]
) -> tuple[float, float, float, float] | None:
    raw = str(sent or "").strip()
    m_dup = _DUPLICATE_SENT_WRAPPER_RE.match(raw)
    if m_dup:
        raw = m_dup.group(1)
    sent_key = _norm_label_cmp(raw)
    if not sent_key:
        return None
    if m_dup:
        dup_matches = [
            it.box
            for it in items
            if not it.is_watermark and len(ik := _norm_label_cmp(it.text)) >= 6 and (sent_key == ik or sent_key in ik or ik in sent_key)
        ]
        if dup_matches:
            return dup_matches[1] if len(dup_matches) >= 2 else dup_matches[0]
    for ltxt, lbox in logical_lines:
        if len(lk := _norm_label_cmp(ltxt)) >= 6 and sent_key == lk:
            return lbox
    for it in items:
        if not it.is_watermark and len(ik := _norm_label_cmp(it.text)) >= 6 and (sent_key == ik or sent_key in ik):
            return it.box
    for ltxt, lbox in logical_lines:
        if len(lk := _norm_label_cmp(ltxt)) >= 6 and (sent_key in lk or lk in sent_key):
            return lbox
    for it in items:
        if not it.is_watermark and len(ik := _norm_label_cmp(it.text)) >= 6 and ik in sent_key:
            return it.box
    return None


# ── 步骤 2：按内容与标签配对（不依赖坐标） ───────────────────────────────────


def _labels_match(
    src_item: OcrItem,
    red_item: OcrItem,
    translation_pairs: Sequence[tuple[str, str]],
) -> bool:
    if src_item.label_key and red_item.label_key:
        return src_item.label_key == red_item.label_key
    s_lbl = _norm_label_cmp(src_item.label_text or src_item.text)
    r_lbl = _norm_label_cmp(red_item.label_text or red_item.text)
    if not s_lbl or not r_lbl:
        return False
    if s_lbl == r_lbl and len(s_lbl) >= 2:
        return True
    if len(s_lbl) < 2 or len(r_lbl) < 2:
        return False
    for pair_src, pair_dst in translation_pairs:
        ps = _norm_label_cmp(pair_src)
        pd = _norm_label_cmp(pair_dst)
        if not ps or not pd:
            continue
        src_hit = (
            s_lbl == ps
            or (s_lbl in ps and len(s_lbl) / len(ps) >= 0.55)
            or (ps in s_lbl and len(ps) / len(s_lbl) >= 0.55)
        )
        dst_hit = (
            r_lbl == pd
            or (r_lbl in pd and len(r_lbl) / len(pd) >= 0.55)
            or (pd in r_lbl and len(pd) / len(r_lbl) >= 0.55)
        )
        if src_hit and dst_hit:
            return True
    return False


def _is_table_header_item(item: OcrItem, all_items: Sequence[OcrItem]) -> bool:
    """判断 OCR 框是否位于水平表格表头行（同一水平基线存在 >=2 个无数字无冒号的短列头）。"""
    if item.is_watermark or item.rotation % 180 != 0 or item.numbers or _extract_single_digit_tokens(item.text):
        return False
    txt = item.text.strip()
    if not txt or txt.endswith((":", "：")) or len(_norm_label_cmp(txt)) > 18:
        return False
    h = max(8.0, item.box[3] - item.box[1])
    yc = (item.box[1] + item.box[3]) * 0.5
    header_peers = 0
    known_headers = 1 if (item.label_key or _SERIAL_COL_HEADER_RE.match(txt)) else 0
    for other in all_items:
        if other is item or other.is_watermark or other.rotation % 180 != 0:
            continue
        if other.numbers or _extract_single_digit_tokens(other.text):
            continue
        otxt = other.text.strip()
        if not otxt or otxt.endswith((":", "：")) or len(_norm_label_cmp(otxt)) > 18:
            continue
        oh = max(8.0, other.box[3] - other.box[1])
        oyc = (other.box[1] + other.box[3]) * 0.5
        if abs(yc - oyc) <= 0.85 * max(h, oh):
            header_peers += 1
            if other.label_key or _SERIAL_COL_HEADER_RE.match(otxt):
                known_headers += 1
    return header_peers >= 2 or (header_peers >= 1 and known_headers >= 2)


def _is_table_column_data_item(item: OcrItem, all_items: Sequence[OcrItem]) -> bool:
    """判断数值项是否属于表格数据列单元格（标签来自正上方表头行，而非行内冒号键值对）。"""
    if item.is_watermark or item.rotation % 180 != 0:
        return False
    if ":" in item.text or "：" in item.text:
        inline_lbl, _ = _split_inline_label_and_value(item.text)
        if inline_lbl:
            return False
    x0, y0, x1, y1 = item.box
    h = max(8.0, y1 - y0)
    yc = (y0 + y1) * 0.5
    for other in all_items:
        if other is item or other.is_watermark or other.rotation % 180 != 0:
            continue
        if other.numbers or _extract_single_digit_tokens(other.text):
            continue
        if not other.text.rstrip().endswith((":", "：")):
            continue
        oh = max(8.0, other.box[3] - other.box[1])
        oyc = (other.box[1] + other.box[3]) * 0.5
        if abs(yc - oyc) <= 0.85 * max(h, oh):
            gap = x0 - other.box[2] if other.box[2] <= x0 + 6.0 else (other.box[0] - x1 if x1 <= other.box[0] + 6.0 else -1.0)
            if 0.0 <= gap <= 9.0 * max(h, oh):
                return False
    for cand in all_items:
        if cand is item or not _is_table_header_item(cand, all_items):
            continue
        cx0, cy0, cx1, cy1 = cand.box
        ch = max(8.0, cy1 - cy0)
        if cy1 > y0 + 4.0:
            continue
        vgap = y0 - cy1
        h_overlap = min(x1, cx1) - max(x0, cx0)
        if 0.0 <= vgap <= 6.0 * max(h, ch) and h_overlap >= -0.6 * max(h, ch):
            return True
    return False


def _item_has_token(item: OcrItem, token: str) -> bool:
    target_key = strict_num_key(token)
    target_digits = _digits_only(token)
    target_is_dec = "." in target_key
    for tok in item.numbers:
        tk = strict_num_key(tok)
        if tk == target_key:
            return True
        if not target_is_dec and "." not in tk and target_digits and _digits_only(tok) == target_digits:
            return True
    if target_digits and not target_is_dec:
        # 兼容斜杠/冒号复合串（如 518/34/09、11/10/2026、09:17:52）拆出的子数字段
        raw_parts = DIGITS_ONLY_RE.findall(normalize_for_numbers(item.text))
        if target_digits in raw_parts:
            return True
        if len(target_digits) >= 3 and any(p.lstrip("0") == target_digits.lstrip("0") for p in raw_parts):
            return True
    return False


def _is_pure_zero_token(token: str) -> bool:
    """判断是否为无小数点的纯零串（如水印/印章噪点 `00`、`000`）。"""
    raw = normalize_for_numbers(token).strip()
    if "." in raw:
        return False
    digits = _digits_only(raw)
    return len(digits) >= 2 and set(digits) == {"0"}


def _is_truncated_token_of(short_tok: str, full_tok: str) -> bool:
    """判断 short_tok 是否是同类型（同为小数或同为整数）更长数字 full_tok 的截断子串（如 36.41 ⊂ 36.415、29384 ⊂ 29384750）。"""
    sk = strict_num_key(short_tok)
    fk = strict_num_key(full_tok)
    if not sk or not fk or sk == fk:
        return False
    if ("." in sk) != ("." in fk):
        return False
    if "." in sk:
        return len(fk) > len(sk) and (fk.startswith(sk) or (len(_digits_only(sk)) >= 3 and sk in fk))
    sd = _digits_only(sk)
    fd = _digits_only(fk)
    return len(sd) >= 2 and len(fd) > len(sd) and (fd.startswith(sd) or fd.endswith(sd))


def _parse_unit_issue_target(issue_text: str) -> tuple[list[str], str]:
    """从 check_page_units 的中文原因中解析出涉事数值列表与译图上的错误单位（"kg" / "ton" / ""）。"""
    txt = str(issue_text or "")
    # 括号内常附带对照数值（如「（同页存在 36415 公斤/kg，疑似将吨误译为公斤）」），涉事数值位于括号前
    head = txt.split("（", 1)[0].split("(", 1)[0]
    nums = list(_extract_number_tokens(head))
    wrong_unit = ""
    if any(k in txt for k in ("写成了公斤", "多出公斤", "误译为公斤", "同时出现吨与公斤")):
        wrong_unit = "kg"
    elif any(k in txt for k in ("写成了吨", "多出吨", "误译为吨")):
        wrong_unit = "ton"
    return nums, wrong_unit


def _item_raw_number_tokens(item: OcrItem) -> list[str]:
    """返回条目的完整数字串及复合日期/编号里的子段（去重保序）。"""
    out = list(item.numbers)
    for sub in DIGITS_ONLY_RE.findall(normalize_for_numbers(item.text)):
        if len(sub) >= 2 and sub not in out:
            out.append(sub)
    return out


def _place_missing_value_near_label(
    label_item: OcrItem,
    src_box: tuple[float, float, float, float],
    redrawn_items: Sequence[OcrItem],
    img_w: int,
    img_h: int,
    *,
    redrawn_gray: Image.Image | None = None,
) -> tuple[float, float, float, float] | None:
    """在译图对应标签的右侧（优先）或正下方按周围字高找不碰撞且背景洁净的落点框；放不下返回 None。"""
    lx0, ly0, lx1, ly1 = label_item.box
    lh = max(10.0, ly1 - ly0)
    sw = max(1.0, src_box[2] - src_box[0])
    sh = max(1.0, src_box[3] - src_box[1])
    target_h = lh
    target_w = max(12.0, sw * (target_h / sh))
    gap = max(4.0, lh * 0.25)

    other_boxes = [
        it.box for it in redrawn_items if it is not label_item and not it.is_watermark
    ]

    candidates = [
        # 优先贴在标签右侧（LTR 中文译文习惯）
        (lx1 + gap, ly0, lx1 + gap + target_w, ly0 + target_h),
        # 放不下或有碰撞时贴在标签正下方
        (lx0, ly1 + gap, lx0 + target_w, ly1 + gap + target_h),
    ]
    for cand in candidates:
        cx0, cy0, cx1, cy1 = cand
        if cx0 < 0 or cy0 < 0 or cx1 > img_w or cy1 > img_h:
            continue
        if any(_box_overlap_ratio(cand, ob) >= 0.15 for ob in other_boxes):
            continue
        if redrawn_gray is not None and _box_ink_luma(redrawn_gray, cand) < 190.0:
            continue
        return cand
    return None


@dataclass(frozen=True)
class _CoordMapper:
    """源图与译图（含比例修正补白偏移与裁切/缩放）之间的双向坐标映射。"""

    src_size: tuple[int, int]
    dst_size: tuple[int, int]
    sx: float
    ox: float
    sy: float
    oy: float
    dst_content_rect: tuple[float, float, float, float]
    is_letterboxed: bool = False

    @property
    def content_size(self) -> tuple[float, float]:
        return (max(1.0, self.dst_content_rect[2] - self.dst_content_rect[0]), max(1.0, self.dst_content_rect[3] - self.dst_content_rect[1]))

    def src_to_dst(self, src_box: tuple[float, float, float, float]) -> tuple[float, float, float, float] | None:
        raw = (src_box[0] * self.sx + self.ox, src_box[1] * self.sy + self.oy, src_box[2] * self.sx + self.ox, src_box[3] * self.sy + self.oy)
        if not self.is_letterboxed:
            return _clamp_box(raw, self.dst_size[0], self.dst_size[1])
        area = _box_area(raw)
        if area <= 1.0 or (_box_intersection_area(raw, self.dst_content_rect) / area) < 0.25:
            return None
        cx0, cy0, cx1, cy1 = self.dst_content_rect
        x0, y0 = max(cx0, min(cx1 - 1.0, raw[0])), max(cy0, min(cy1 - 1.0, raw[1]))
        return (x0, y0, max(x0 + 1.0, min(cx1, raw[2])), max(y0 + 1.0, min(cy1, raw[3])))

    def dst_to_src(self, dst_box: tuple[float, float, float, float]) -> tuple[float, float, float, float] | None:
        if self.sx <= 1e-6 or self.sy <= 1e-6:
            return None
        raw = ((dst_box[0] - self.ox) / self.sx, (dst_box[1] - self.oy) / self.sy, (dst_box[2] - self.ox) / self.sx, (dst_box[3] - self.oy) / self.sy)
        area = _box_area(raw)
        if area <= 1.0 or (_box_intersection_area(raw, (0.0, 0.0, float(self.src_size[0]), float(self.src_size[1]))) / area) < 0.50:
            return None
        return _clamp_box(raw, self.src_size[0], self.src_size[1])

    def dst_point_to_src_norm(self, x: float, y: float) -> tuple[float, float]:
        return (((x - self.ox) / max(1e-6, self.sx)) / float(max(1, self.src_size[0])), ((y - self.oy) / max(1e-6, self.sy)) / float(max(1, self.src_size[1])))


def _fit_axis_from_anchors(
    pairs: Sequence[tuple[float, float]],
    src_dim: int,
    dst_dim: int,
    base_s: float,
    base_o: float,
    *,
    min_anchors: int = 2,
    scale_bounds: tuple[float, float] = (0.35, 2.5),
    max_shift_ratio: float | None = None,
    min_base_err_ratio: float = 0.0,
) -> tuple[float, float]:
    """用唯一数字锚点校正缩放与偏移（仅当拟合残差显著优于基础映射时采纳）。"""
    if len(pairs) < min_anchors or src_dim <= 0 or dst_dim <= 0:
        return base_s, base_o
    base_err = sorted(abs(d - (base_s * s + base_o)) for s, d in pairs)[len(pairs) // 2]
    if base_err < min_base_err_ratio * dst_dim:
        return base_s, base_o
    cands: list[tuple[float, float, float]] = []
    if max_shift_ratio is not None:
        trans_o = sorted(d - base_s * s for s, d in pairs)[len(pairs) // 2]
        if abs(trans_o - base_o) <= max_shift_ratio * dst_dim:
            trans_err = sorted(abs(d - (base_s * s + trans_o)) for s, d in pairs)[len(pairs) // 2]
            cands.append((trans_err, base_s, trans_o))
    if (max(p[0] for p in pairs) - min(p[0] for p in pairs)) >= 0.12 * src_dim:
        lo_s, hi_s, min_gap = base_s * scale_bounds[0], base_s * scale_bounds[1], 0.08 * src_dim
        slopes = sorted(
            (pairs[j][1] - pairs[i][1]) / (pairs[j][0] - pairs[i][0])
            for i in range(len(pairs)) for j in range(i + 1, len(pairs))
            if abs(pairs[j][0] - pairs[i][0]) >= min_gap and lo_s <= (pairs[j][1] - pairs[i][1]) / (pairs[j][0] - pairs[i][0]) <= hi_s
        )
        if slopes:
            est_s = slopes[len(slopes) // 2]
            est_o = sorted(d - est_s * s for s, d in pairs)[len(pairs) // 2]
            shift_ok = max_shift_ratio is None or (
                abs(est_o - base_o) <= max_shift_ratio * dst_dim
                and abs((est_s * 0.5 * src_dim + est_o) - (base_s * 0.5 * src_dim + base_o)) <= max_shift_ratio * dst_dim
            )
            if shift_ok:
                est_err = sorted(abs(d - (est_s * s + est_o)) for s, d in pairs)[len(pairs) // 2]
                cands.append((est_err, est_s, est_o))
    if not cands:
        return base_s, base_o
    best_err, best_s, best_o = min(cands, key=lambda c: c[0])
    return (best_s, best_o) if (best_err < 0.035 * dst_dim and best_err < base_err * 0.65) else (base_s, base_o)


def _build_coord_mapper(
    source_items: Sequence[OcrItem], redrawn_items: Sequence[OcrItem],
    source_size: tuple[int, int], dst_size: tuple[int, int],
    dst_content_rect: tuple[float, float, float, float] | None = None,
) -> _CoordMapper:
    sw, sh = max(1, int(source_size[0])), max(1, int(source_size[1]))
    dw, dh = max(1, int(dst_size[0])), max(1, int(dst_size[1]))
    full_rect = (0.0, 0.0, float(dw), float(dh))
    def _index_unique(items: Sequence[OcrItem]) -> dict[str, list[OcrItem]]:
        out: dict[str, list[OcrItem]] = {}
        for it in items:
            if not it.is_watermark and it.rotation % 180 == 0:
                for tok in it.numbers:
                    if len(_digits_only(tok)) >= 3 and (k := strict_num_key(tok)):
                        out.setdefault(k, []).append(it)
        return out
    src_by_key, dst_by_key = _index_unique(source_items), _index_unique(redrawn_items)
    anchors = [(s[0].box, d[0].box) for k, s in src_by_key.items() if (d := dst_by_key.get(k)) and len(s) == 1 and len(d) == 1]
    x_pairs = [((sb[0] + sb[2]) * 0.5, (db[0] + db[2]) * 0.5) for sb, db in anchors]
    y_pairs = [((sb[1] + sb[3]) * 0.5, (db[1] + db[3]) * 0.5) for sb, db in anchors]

    is_letterboxed = False
    rect = full_rect
    base_sx, base_ox, base_sy, base_oy = dw / float(sw), 0.0, dh / float(sh), 0.0
    if dst_content_rect is not None and _is_valid_rect(dst_content_rect):
        cand_rect = _clamp_box(dst_content_rect, dw, dh)
        cw, ch = cand_rect[2] - cand_rect[0], cand_rect[3] - cand_rect[1]
        if cw < dw * 0.98 or ch < dh * 0.98:
            is_letterboxed, rect = True, cand_rect
            base_sx, base_ox, base_sy, base_oy = cw / float(sw), cand_rect[0], ch / float(sh), cand_rect[1]

    if is_letterboxed:
        sx, ox = _fit_axis_from_anchors(x_pairs, sw, dw, base_sx, base_ox)
        sy, oy = _fit_axis_from_anchors(y_pairs, sh, dh, base_sy, base_oy)
    else:
        sx, ox = _fit_axis_from_anchors(x_pairs, sw, dw, base_sx, base_ox, min_anchors=3, scale_bounds=(0.92, 1.08), max_shift_ratio=0.05, min_base_err_ratio=0.004)
        sy, oy = _fit_axis_from_anchors(y_pairs, sh, dh, base_sy, base_oy, min_anchors=3, scale_bounds=(0.92, 1.08), max_shift_ratio=0.05, min_base_err_ratio=0.004)
    return _CoordMapper((sw, sh), (dw, dh), sx, ox, sy, oy, rect, is_letterboxed)


def _locate_missing_dst_box(
    src_item: OcrItem | None,
    src_crop: tuple[float, float, float, float] | None,
    *,
    redrawn_items: Sequence[OcrItem],
    mapper: _CoordMapper | None,
    source_size: tuple[int, int] = (0, 0),
    dst_size: tuple[int, int] = (0, 0),
    translation_pairs: Sequence[tuple[str, str]] = (),
) -> tuple[float, float, float, float] | None:
    """为缺失数字复核框优先定位译图实际单元格（同标签 / 同行邻近容器），找不到再退回校准投影。"""
    sw, sh = mapper.src_size if mapper is not None else source_size
    dw, dh = mapper.dst_size if mapper is not None else dst_size
    proj_crop = (
        mapper.src_to_dst(src_crop)
        if (mapper is not None and src_crop is not None)
        else (_proportional_box(src_crop, (sw, sh), (dw, dh)) if (src_crop is not None and sw > 0 and sh > 0 and dw > 0 and dh > 0) else None)
    )
    if src_item is None or not redrawn_items or sw <= 0 or sh <= 0 or dw <= 0 or dh <= 0:
        return proj_crop

    src_is_data = bool(src_item.numbers or _extract_single_digit_tokens(src_item.text))
    red_cands = [
        r for r in redrawn_items
        if not r.is_watermark and r.rotation % 180 == 0 and r.text.strip()
        and not (src_is_data and _is_table_header_item(r, redrawn_items))
    ]
    if not red_cands:
        return proj_crop

    sxc = (src_item.box[0] + src_item.box[2]) * 0.5 / float(sw)
    syc = (src_item.box[1] + src_item.box[3]) * 0.5 / float(sh)
    has_src_label = bool(src_item.label_key or src_item.label_text or ":" in src_item.text or "：" in src_item.text)
    if has_src_label:
        lbl_hits: list[tuple[float, OcrItem]] = []
        for r in red_cands:
            if not _labels_match(src_item, r, translation_pairs):
                continue
            rcx, rcy = (r.box[0] + r.box[2]) * 0.5, (r.box[1] + r.box[3]) * 0.5
            rxc, ryc = mapper.dst_point_to_src_norm(rcx, rcy) if mapper is not None else (rcx / float(dw), rcy / float(dh))
            dy, dx = abs(ryc - syc), abs(rxc - sxc)
            if dy <= 0.14 and dx <= 0.45:
                lbl_hits.append((dy * 2.0 + dx, r))
        if lbl_hits:
            best_lbl = min(lbl_hits, key=lambda p: p[0])[1]
            is_bare_lbl = (
                not best_lbl.numbers
                and (
                    best_lbl.text.rstrip().endswith((":", "："))
                    or (proj_crop is not None and best_lbl.box[2] <= proj_crop[0] + 0.03 * dw)
                )
            )
            if is_bare_lbl:
                adj = [
                    v for v in red_cands
                    if v is not best_lbl and _same_y_band(best_lbl.box, v.box)
                    and -0.01 * dw <= (v.box[0] - best_lbl.box[2]) <= 0.25 * dw
                ]
                if adj:
                    return min(adj, key=lambda v: max(0.0, v.box[0] - best_lbl.box[2])).box
            if best_lbl.label_text and _is_valid_rect(best_lbl.value_box):
                return best_lbl.value_box
            return best_lbl.box

    proj_item = (
        mapper.src_to_dst(src_item.box)
        if mapper is not None
        else _proportional_box(src_item.box, (sw, sh), (dw, dh))
    ) or proj_crop
    if proj_item is None:
        return proj_crop

    pcx, pcy = (proj_item[0] + proj_item[2]) * 0.5, (proj_item[1] + proj_item[3]) * 0.5
    pw = max(1.0, proj_item[2] - proj_item[0])
    src_toks = {t.upper() for t in re.findall(r"[A-Za-z]{2,}|\d{2,}", src_item.text)}
    row_hits: list[tuple[int, float, OcrItem]] = []
    for r in red_cands:
        rcx, rcy = (r.box[0] + r.box[2]) * 0.5, (r.box[1] + r.box[3]) * 0.5
        dy, dx = abs(rcy - pcy) / float(dh), abs(rcx - pcx) / float(dw)
        if dy > 0.06:
            continue
        rw = max(1.0, r.box[2] - r.box[0])
        x_ov = min(r.box[2], proj_item[2]) - max(r.box[0], proj_item[0])
        shared = bool(src_toks and (src_toks & {t.upper() for t in re.findall(r"[A-Za-z]{2,}|\d{2,}", r.text)}))
        if (shared and dx <= 0.35) or (x_ov >= 0.15 * min(rw, pw) and dx <= 0.20) or (x_ov >= -0.025 * dw and dx <= 0.10 and dy <= 0.04):
            row_hits.append((0 if shared else 1, dy * 2.0 + dx, r))
    if row_hits:
        return min(row_hits, key=lambda c: (c[0], c[1]))[2].box
    return proj_crop


def _box_exceeds_patch_limit(box: tuple[float, float, float, float], ref_w: float, ref_h: float, *, is_vertical_strip: bool = False) -> bool:
    bw, bh = max(0.0, box[2] - box[0]), max(0.0, box[3] - box[1])
    wr, hr = bw / max(1.0, ref_w), bh / max(1.0, ref_h)
    if (bw * bh) / max(1.0, ref_w * ref_h) > MAX_PATCH_AREA_RATIO or (wr > MAX_PATCH_SPAN_WIDTH_RATIO and hr > MAX_PATCH_SPAN_HEIGHT_RATIO):
        return True
    return wr > MAX_VERTICAL_STRIP_WIDTH_RATIO if is_vertical_strip else (wr > MAX_VERTICAL_STRIP_WIDTH_RATIO and hr > MAX_PATCH_TALL_HEIGHT_RATIO)


def _src_box_overlaps_body_block(
    src_box: tuple[float, float, float, float], source_items: Sequence[OcrItem], *,
    min_items: int = MAX_PATCH_BODY_ITEMS_OVERLAP, require_multi_row: bool = False,
    include_watermark_body_lines: bool = False, extra_body_boxes: Sequence[tuple[float, float, float, float]] = (),
    src_size: tuple[int, int] = (0, 0),
) -> bool:
    hit_boxes: list[tuple[float, float, float, float]] = []
    for it in source_items:
        if it.rotation % 180 != 0 or _box_overlap_ratio(src_box, it.box) < 0.35:
            continue
        if it.is_watermark:
            bh = max(1.0, it.box[3] - it.box[1])
            if not include_watermark_body_lines or not (
                it.numbers or it.origin in {"native", "model_read"}
                or _looks_like_horizontal_body_sentence(it.text, bh, float(src_size[1] or 1000), it.rotation)
            ):
                continue
        hit_boxes.append(it.box)
    for eb in extra_body_boxes:
        if _box_overlap_ratio(src_box, eb) >= 0.35 and not any(_box_overlap_ratio(eb, hb) >= 0.65 for hb in hit_boxes):
            hit_boxes.append(eb)
    if len(hit_boxes) < min_items:
        return False
    if not require_multi_row:
        return True
    ys = sorted((b[1] + b[3]) * 0.5 for b in hit_boxes)
    return (ys[-1] - ys[0]) >= (sum(max(8.0, b[3] - b[1]) for b in hit_boxes) / len(hit_boxes)) * 1.35


def _is_oversized_patch_op(
    op: PatchOp, *, source_items: Sequence[OcrItem], src_size: tuple[int, int], mapper: _CoordMapper,
    extra_body_boxes: Sequence[tuple[float, float, float, float]] = (), is_rotated: bool = False,
) -> bool:
    is_vstrip = op.label == "vertical_strip"
    cw, ch = mapper.content_size
    if op.kind == "watermark" and not is_rotated and (
        (op.src_box[2] - op.src_box[0]) / max(1.0, float(src_size[0])) > MAX_WATERMARK_SINGLE_LINE_WIDTH_RATIO
        or (op.dst_box[2] - op.dst_box[0]) / max(1.0, cw) > MAX_WATERMARK_SINGLE_LINE_WIDTH_RATIO
    ):
        return True
    return (
        _box_exceeds_patch_limit(op.src_box, float(src_size[0]), float(src_size[1]), is_vertical_strip=is_vstrip)
        or _box_exceeds_patch_limit(op.dst_box, cw, ch, is_vertical_strip=is_vstrip)
        or (not is_vstrip and _src_box_overlaps_body_block(op.src_box, source_items, min_items=MAX_PATCH_BODY_ITEMS_OVERLAP, require_multi_row=True))
        or (op.kind == "watermark" and _src_box_overlaps_body_block(op.src_box, source_items, min_items=1, require_multi_row=False, include_watermark_body_lines=True, extra_body_boxes=extra_body_boxes, src_size=src_size))
    )


def _extract_pre_read_issues(check_ctx: PageTextCheckContext | None) -> list[str]:
    raw = getattr(check_ctx, "pre_read_issues", ()) if check_ctx is not None else ()
    return list(dict.fromkeys(str(item).strip() for item in (raw or ()) if str(item).strip()))


def _pre_read_issue_spots(pre_issues: Sequence[str]) -> list[ReviewSpot]:
    return [ReviewSpot(issue, PRE_READ_REVIEW_DST_TEXT, issue, None, "pre_read_issue", 0, "error", None, True) for issue in pre_issues]


def _proportional_box(
    src_box: tuple[float, float, float, float],
    src_size: tuple[int, int],
    dst_size: tuple[int, int],
) -> tuple[float, float, float, float]:
    sx = dst_size[0] / float(max(1, src_size[0]))
    sy = dst_size[1] / float(max(1, src_size[1]))
    return _clamp_box(
        (src_box[0] * sx, src_box[1] * sy, src_box[2] * sx, src_box[3] * sy),
        dst_size[0],
        dst_size[1],
    )


def plan_ocr_replacements(
    source_items: Sequence[OcrItem],
    redrawn_items: Sequence[OcrItem],
    *,
    source_image: Image.Image,
    redrawn_image: Image.Image,
    verdict: RedrawnPageVerdict,
    translation_pairs: Sequence[tuple[str, str]] = (),
    dst_content_rect: tuple[float, float, float, float] | None = None,
    src_has_watermark: bool | None = None,
    extra_source_boxes: Sequence[tuple[float, float, float, float]] = (),
) -> tuple[list[PatchOp], list[ReviewSpot]]:
    """按内容与标签配对错数、错单位、缺失值与乱码水印；超大块（如整块表格）拒绝贴回并转入复核清单。"""
    src_w, src_h = source_image.size
    red_w, red_h = redrawn_image.size
    mapper = _build_coord_mapper(source_items, redrawn_items, (src_w, src_h), (red_w, red_h), dst_content_rect)
    ops: list[PatchOp] = []
    unfixed: list[ReviewSpot] = []

    def _try_accept_op(op: PatchOp, *, is_rotated: bool = False) -> bool:
        if _is_oversized_patch_op(
            op,
            source_items=source_items,
            src_size=(src_w, src_h),
            mapper=mapper,
            extra_body_boxes=extra_source_boxes,
            is_rotated=is_rotated,
        ):
            kind = "oversized_patch" if op.kind == "watermark" else ("missing_number" if op.kind == "missing_value" else ("unit_mismatch" if op.kind == "unit" else "extra_number"))
            unfixed.append(ReviewSpot(op.source_value, op.printed_value, OVERSIZED_PATCH_REASON, op.dst_box, kind, 0, "error", op.src_box, False))
            return False
        ops.append(op)
        return True

    used_src: set[int] = set()
    used_red: set[int] = set()
    resolved_missing: set[str] = set()
    resolved_extra: set[str] = set()

    # ── 2a. 单位错换（同数值不同重量单位，如 36.415 طن ↔ 36.415 公斤） ────────
    if verdict.unit_issues:
        issue_num_keys: set[str] = set()
        issue_wrong_units: set[str] = set()
        for u_issue in verdict.unit_issues:
            u_nums, u_wrong = _parse_unit_issue_target(u_issue)
            for n in u_nums:
                issue_num_keys.add(strict_num_key(n))
            if u_wrong:
                issue_wrong_units.add(u_wrong)
        for ri, r_item in enumerate(redrawn_items):
            if ri in used_red or r_item.is_watermark or not r_item.unit_kind:
                continue
            if issue_wrong_units and r_item.unit_kind not in issue_wrong_units:
                continue
            if issue_num_keys and r_item.numbers and not any(
                strict_num_key(tok) in issue_num_keys for tok in r_item.numbers
            ):
                continue
            opp = "ton" if r_item.unit_kind == "kg" else "kg"
            matched_si: int | None = None
            for si, s_item in enumerate(source_items):
                if si in used_src or s_item.is_watermark or s_item.unit_kind != opp:
                    continue
                if any(_item_has_token(s_item, tok) for tok in r_item.numbers):
                    matched_si = si
                    break
            if matched_si is None:
                for si, s_item in enumerate(source_items):
                    if si in used_src or s_item.is_watermark or s_item.unit_kind != opp:
                        continue
                    # 按标签兜底配对时，双方若都带数字则数字必须一致或近似（绝不拿 36.415 طن 覆盖 36415 KG）
                    if r_item.numbers and s_item.numbers and not any(
                        strict_num_key(rt) == strict_num_key(st) or number_pair_distance(st, rt) == 1
                        for rt in r_item.numbers
                        for st in s_item.numbers
                    ):
                        continue
                    if _labels_match(s_item, r_item, translation_pairs):
                        matched_si = si
                        break
            if matched_si is not None:
                s_item = source_items[matched_si]
                used_src.add(matched_si)
                used_red.add(ri)
                if _try_accept_op(
                    PatchOp(
                        kind="unit",
                        source_value=s_item.text,
                        printed_value=r_item.text,
                        src_box=s_item.value_box if s_item.label_text else s_item.box,
                        dst_box=r_item.value_box if r_item.label_text else r_item.box,
                        label=s_item.label_key or s_item.label_text,
                    )
                ):
                    for tok in s_item.numbers:
                        resolved_missing.add(strict_num_key(tok))
                    for tok in r_item.numbers:
                        resolved_extra.add(strict_num_key(tok))

    # 收集含缺失数字的源项与含错/多出数字的译图项
    missing_tokens = list(dict.fromkeys(verdict.missing_numbers))
    extra_tokens = list(dict.fromkeys(verdict.extra_numbers))

    # ── 2b-0. 竖排/旋转条带配对（如右侧 90° 认证条带里的多组编号整条乱码，用源图同向条带整条替换）
    rot_src = [
        (si, it) for si, it in enumerate(source_items)
        if si not in used_src
        and not it.is_watermark
        and it.rotation % 180 != 0
        and (it.box[3] - it.box[1]) > 2.5 * max(1.0, it.box[2] - it.box[0])
        and len(_item_raw_number_tokens(it)) >= 2
        and any(_item_has_token(it, m) for m in missing_tokens)
    ]
    rot_red = [
        (ri, it) for ri, it in enumerate(redrawn_items)
        if ri not in used_red
        and not it.is_watermark
        and it.rotation % 180 != 0
        and (it.box[3] - it.box[1]) > 2.5 * max(1.0, it.box[2] - it.box[0])
        and len(_item_raw_number_tokens(it)) >= 2
        and any(_item_has_token(it, e) for e in extra_tokens)
    ]
    if rot_src and rot_red:
        rot_src.sort(key=lambda pair: pair[1].box[0])
        rot_red.sort(key=lambda pair: pair[1].box[0])
        for (si, s_item), (ri, r_item) in zip(rot_src, rot_red):
            used_src.add(si)
            used_red.add(ri)
            if _try_accept_op(
                PatchOp(
                    kind="number",
                    source_value=s_item.text[:60],
                    printed_value=r_item.text[:60],
                    src_box=s_item.box,
                    dst_box=r_item.box,
                    label="vertical_strip",
                )
            ):
                for tok in _item_raw_number_tokens(s_item):
                    resolved_missing.add(strict_num_key(tok))
                for tok in _item_raw_number_tokens(r_item):
                    resolved_extra.add(strict_num_key(tok))

    # ── 2b. 近似数字配对（差 1–2 位或截断，如 36415 ↔ 36418、3916482057 ↔ 391648205）
    # 硬护栏：标签/单位互斥拦截；多源平局/歧义拒贴；禁止源项复用；源裁剪框含未识别超宽标签或 OCR 截断短串拒贴。
    redrawn_num_keys = {strict_num_key(t) for r in redrawn_items if not r.is_watermark for t in _item_raw_number_tokens(r)}
    source_num_keys = {strict_num_key(t) for s in source_items if not s.is_watermark for t in _item_raw_number_tokens(s)}
    cands_by_ri: dict[int, list[tuple[Any, ...]]] = {}
    for si, s_item in enumerate(source_items):
        if si in used_src or s_item.is_watermark or not s_item.numbers or s_item.rotation % 180 != 0:
            continue
        s_missing = [
            t for t in s_item.numbers
            if strict_num_key(t) not in redrawn_num_keys or any(strict_num_key(t) == strict_num_key(m) for m in missing_tokens)
        ]
        if not s_missing:
            continue
        s_lk = s_item.label_key or _canonical_label_key(_column_header_above(s_item, source_items))
        sxc, syc = (s_item.box[0] + s_item.box[2]) * 0.5 / max(1, src_w), (s_item.box[1] + s_item.box[3]) * 0.5 / max(1, src_h)
        for ri, r_item in enumerate(redrawn_items):
            if ri in used_red or r_item.is_watermark or not r_item.numbers or r_item.rotation % 180 != 0:
                continue
            r_lk = r_item.label_key or _canonical_label_key(_column_header_above(r_item, redrawn_items))
            if (s_lk and r_lk and s_lk != r_lk) or (s_item.unit_kind and r_item.unit_kind and s_item.unit_kind != r_item.unit_kind):
                continue
            rxc, ryc = mapper.dst_point_to_src_norm((r_item.box[0] + r_item.box[2]) * 0.5, (r_item.box[1] + r_item.box[3]) * 0.5)
            dy, rel_dist = abs(syc - ryc), math.hypot(sxc - rxc, syc - ryc)
            lbl_ok = _labels_match(s_item, r_item, translation_pairs) or bool(s_lk and s_lk == r_lk)
            for st in s_missing:
                sd_len = len(_digits_only(st))
                for rt in r_item.numbers:
                    if strict_num_key(rt) in source_num_keys:
                        continue
                    dist = number_pair_distance(st, rt)
                    if dist is None:
                        continue
                    src_crop = _compute_value_box(s_item.text, s_item.box, s_item.parts, None, st)
                    dst_crop = _compute_value_box(r_item.text, r_item.box, r_item.parts, None, rt)
                    src_aspect = max(1.0, src_crop[2] - src_crop[0]) / max(1.0, src_crop[3] - src_crop[1])
                    dst_aspect = max(1.0, dst_crop[2] - dst_crop[0]) / max(1.0, dst_crop[3] - dst_crop[1])
                    overwide = src_aspect > max(4.2, len(st) * 1.15) and (src_aspect > dst_aspect * 1.8 or src_aspect > 6.0)
                    far_unlabeled = (not lbl_ok) and sd_len <= 6 and (dy > 0.14 or (rel_dist > 0.30 and dy > 0.08))
                    unit_far = (bool(s_item.unit_kind) != bool(r_item.unit_kind)) and not lbl_ok and rel_dist > 0.12
                    ocr_truncated_src = s_item.origin != "native" and _is_truncated_token_of(st, rt)
                    cands_by_ri.setdefault(ri, []).append(
                        (0 if lbl_ok else 1, dist, rel_dist, -sd_len, si, ri, st, rt, src_crop, dst_crop, not (overwide or far_unlabeled or unit_far or ocr_truncated_src))
                    )

    chosen_near: list[tuple[Any, ...]] = []
    for r_cands in cands_by_ri.values():
        r_cands.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
        best = r_cands[0]
        if not best[10]:
            continue
        distinct_others = [c for c in r_cands[1:] if c[4] != best[4]]
        if distinct_others and best[0] != 0:
            second = distinct_others[0]
            if second[1] == best[1] or (second[1] == best[1] + 1 and len(_digits_only(best[7])) <= 6 and second[2] + 0.05 < best[2]):
                continue
        if distinct_others and best[0] == 0 and distinct_others[0][0] == 0 and distinct_others[0][1] == best[1]:
            continue
        chosen_near.append(best[:10])

    chosen_near.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    used_src_by_near: set[int] = set()
    for _lm, _dist, _rdist, _nlen, si, ri, st, rt, src_crop, dst_crop in chosen_near:
        if si in used_src_by_near or ri in used_red:
            continue
        s_item, r_item = source_items[si], redrawn_items[ri]
        used_src_by_near.add(si)
        used_red.add(ri)
        cand_op = PatchOp("number", st, rt, src_crop, dst_crop, s_item.label_key or r_item.label_key or s_item.label_text)
        if _try_accept_op(cand_op):
            resolved_missing.add(strict_num_key(st))
            resolved_extra.add(strict_num_key(rt))
    used_src.update(used_src_by_near)

    # ── 2c. 同标签字段配对（如「发票编号：9042700385」↔「90427003158 : فاتورة رقم」）
    # 要求配对双方均为单个明确字段值（至少 3 位数字），不把整行页脚传真/多号栏拿去和 2 位杂数配对。
    for ri, r_item in enumerate(redrawn_items):
        if ri in used_red or r_item.is_watermark or not r_item.numbers or len(r_item.numbers) > 2:
            continue
        r_bad_toks = [
            t for t in r_item.numbers
            if len(_digits_only(t)) >= 3
            and strict_num_key(t) not in resolved_extra
            and any(strict_num_key(t) == strict_num_key(e) for e in extra_tokens)
        ]
        if not r_bad_toks:
            continue
        matched_si: int | None = None
        matched_st = ""
        for si, s_item in enumerate(source_items):
            if si in used_src or s_item.is_watermark or len(s_item.numbers) > 2:
                continue
            if not _labels_match(s_item, r_item, translation_pairs):
                continue
            s_miss = [
                t for t in s_item.numbers
                if len(_digits_only(t)) >= 3
                and strict_num_key(t) not in resolved_missing
                and any(strict_num_key(t) == strict_num_key(m) for m in missing_tokens)
            ]
            if s_miss:
                if s_item.origin != "native" and _is_truncated_token_of(s_miss[0], r_bad_toks[0]):
                    continue
                matched_si = si
                matched_st = s_miss[0]
                break
            if s_item.unsure_numeric or s_item.ocr_vision_digit_conflict:
                matched_si = si
                matched_st = s_item.text
                break
        if matched_si is not None:
            s_item = source_items[matched_si]
            rt = r_bad_toks[0]
            used_src.add(matched_si)
            used_red.add(ri)
            if _try_accept_op(
                PatchOp(
                    kind="number",
                    source_value=matched_st,
                    printed_value=rt,
                    src_box=_compute_value_box(s_item.text, s_item.box, s_item.parts, None, matched_st),
                    dst_box=_compute_value_box(r_item.text, r_item.box, r_item.parts, None, rt),
                    label=s_item.label_key or r_item.label_key or s_item.label_text,
                )
            ):
                resolved_missing.add(strict_num_key(matched_st))
                resolved_extra.add(strict_num_key(rt))

    # ── 2d. 缺失值补回（如 3916482057）：在译图找到同标签并贴在右侧或下方；找不到则标「待复核」
    red_gray = redrawn_image.convert("L")
    for tok in missing_tokens:
        tkey = strict_num_key(tok)
        if tkey in resolved_missing:
            continue
        if _is_pure_zero_token(tok):
            continue
        # 若 tok 只是译图已完整存在数字的截断前缀（如 36.41 ⊂ 36.415、29384 ⊂ 29384750），绝不误贴源图切片
        if any(_is_truncated_token_of(tok, rk) for rk in redrawn_num_keys):
            continue
        src_idx = next(
            (
                si for si, s_item in enumerate(source_items)
                if si not in used_src and not s_item.is_watermark and _item_has_token(s_item, tok)
            ),
            None,
        )
        if src_idx is None:
            unfixed.append(
                ReviewSpot(
                    source_value=tok,
                    printed_value="（缺失）",
                    reason="译图缺失该数字且源图 OCR 未定位到其边界框",
                    box_px=None,
                    kind="missing_number",
                )
            )
            continue
        s_item = source_items[src_idx]
        src_crop = _compute_value_box(s_item.text, s_item.box, s_item.parts, None, tok)
        # 若译图已有未消费且仅差 1 位的近似错数（如缺列导致 2b 拦截），禁止另找空白硬贴，留复核页标红
        if any(
            strict_num_key(et) not in resolved_extra and number_pair_distance(tok, et) == 1
            for et in extra_tokens
        ):
            unfixed.append(
                ReviewSpot(
                    source_value=tok,
                    printed_value="（缺失）",
                    reason="译图已有近似错数，避免跨位错贴，请人工核对",
                    box_px=_locate_missing_dst_box(
                        s_item,
                        src_crop,
                        redrawn_items=redrawn_items,
                        mapper=mapper,
                        translation_pairs=translation_pairs,
                    ),
                    kind="missing_number",
                    src_box_px=src_crop,
                    src_uncertain=False,
                )
            )
            continue
        tok_digits = _digits_only(tok)
        s_lbl_norm = _norm_label_cmp(s_item.label_text)
        has_real_label = bool(s_item.label_key or (2 <= len(s_lbl_norm) <= 24))
        crop_w = src_crop[2] - src_crop[0]
        crop_h = max(8.0, src_crop[3] - src_crop[1])
        crop_reasonable = crop_w <= max(3.5 * max(4, len(tok)) * crop_h * 0.7, 260.0)
        is_table_cell = _is_table_column_data_item(s_item, source_items)
        can_place_by_label = (
            not is_table_cell
            and s_item.rotation % 180 == 0
            and (len(tok_digits) >= 4 or "." in tok)
            and has_real_label
            and crop_reasonable
        )
        label_match: OcrItem | None = None
        if can_place_by_label:
            sxc = (s_item.box[0] + s_item.box[2]) * 0.5 / max(1, src_w)
            syc = (s_item.box[1] + s_item.box[3]) * 0.5 / max(1, src_h)
            label_cands: list[tuple[float, float, OcrItem]] = []
            for ri, r_item in enumerate(redrawn_items):
                if (
                    ri in used_red
                    or r_item.is_watermark
                    or r_item.rotation % 180 != 0
                    or r_item.numbers
                    or _is_table_header_item(r_item, redrawn_items)
                    or not _labels_match(s_item, r_item, translation_pairs)
                    or _item_has_token(r_item, tok)
                ):
                    continue
                rxc, ryc = mapper.dst_point_to_src_norm((r_item.box[0] + r_item.box[2]) * 0.5, (r_item.box[1] + r_item.box[3]) * 0.5)
                dy = abs(syc - ryc)
                strong_inline_key = bool(
                    s_item.label_key
                    and r_item.label_key
                    and s_item.label_key == r_item.label_key
                    and r_item.text.rstrip().endswith((":", "："))
                )
                if dy > (0.35 if strong_inline_key else 0.18):
                    continue
                label_cands.append((dy, math.hypot(sxc - rxc, syc - ryc), r_item))
            # 多个同标签无值框存在歧义时拒贴；唯一命中时按空间最近落位
            if len(label_cands) == 1:
                label_match = label_cands[0][2]
        if label_match is None:
            unfixed.append(
                ReviewSpot(
                    source_value=tok,
                    printed_value="（缺失）",
                    reason="译图缺失该数字且未找到对应标签",
                    box_px=_locate_missing_dst_box(
                        s_item,
                        src_crop,
                        redrawn_items=redrawn_items,
                        mapper=mapper,
                        translation_pairs=translation_pairs,
                    ),
                    kind="missing_number",
                    src_box_px=src_crop,
                    src_uncertain=False,
                )
            )
            continue
        dst_box = _place_missing_value_near_label(
            label_match, src_crop, redrawn_items, red_w, red_h, redrawn_gray=red_gray
        )
        if dst_box is None:
            unfixed.append(
                ReviewSpot(
                    source_value=tok,
                    printed_value="（缺失）",
                    reason="译图找到标签但周围无足够空白放置缺失数字",
                    box_px=_locate_missing_dst_box(
                        s_item,
                        src_crop,
                        redrawn_items=redrawn_items,
                        mapper=mapper,
                        translation_pairs=translation_pairs,
                    ) or label_match.box,
                    kind="missing_number",
                    src_box_px=src_crop,
                    src_uncertain=False,
                )
            )
            continue
        used_src.add(src_idx)
        if _try_accept_op(
            PatchOp(
                kind="missing_value",
                source_value=tok,
                printed_value="（缺失）",
                src_box=src_crop,
                dst_box=dst_box,
                label=s_item.label_key or s_item.label_text,
            )
        ):
            resolved_missing.add(tkey)

    # ── 2e. 译图乱码水印替换（硬门控：无淡灰水印页零贴回；收紧匹配半径/长宽比并保护单行超宽正文）
    src_gray = source_image.convert("L")
    src_wm_items = [it for it in source_items if it.is_watermark]
    effective_src_has_wm = (
        src_has_watermark
        if src_has_watermark is not None
        else (_has_faint_watermark(src_gray, source_items) or (mapper.is_letterboxed and any(it.is_watermark for it in redrawn_items)))
    )
    dark_body_boxes = [
        it.box for it in redrawn_items if not it.is_watermark and (it.numbers or len(_norm_label_cmp(it.text)) >= 2)
    ]
    cw, ch = mapper.content_size
    for ri, r_item in enumerate(redrawn_items):
        if ri in used_red or not r_item.is_watermark:
            continue
        if _box_exceeds_patch_limit(r_item.box, cw, ch):
            used_red.add(ri)
            unfixed.append(ReviewSpot("（原图水印）", r_item.text, OVERSIZED_PATCH_REASON, r_item.box, "oversized_patch", 0, "error", None, True))
            continue
        if not effective_src_has_wm:
            continue
        is_rot = (r_item.rotation % 180) != 0
        r_bw = max(1.0, r_item.box[2] - r_item.box[0])
        r_bh = max(1.0, r_item.box[3] - r_item.box[1])
        if not is_rot and (r_bw / max(1.0, cw)) > MAX_WATERMARK_SINGLE_LINE_WIDTH_RATIO:
            continue
        r_ar = r_bw / r_bh
        overlaps_body = any(_box_overlap_ratio(r_item.box, bb) >= 0.05 for bb in dark_body_boxes)
        # 在源图定位对应水印框：优先已识别的源图水印框（收紧 dx/dy 半径与长宽比），否则按修正坐标换算（严禁落到源图正文/表格上）
        src_wm_box: tuple[float, float, float, float] | None = None
        rx_c, ry_c = mapper.dst_point_to_src_norm((r_item.box[0] + r_item.box[2]) * 0.5, (r_item.box[1] + r_item.box[3]) * 0.5)
        if src_wm_items:
            cands: list[tuple[float, OcrItem]] = []
            for s in src_wm_items:
                if (s.rotation % 180) != (r_item.rotation % 180):
                    continue
                sx_c = (s.box[0] + s.box[2]) * 0.5 / max(1, src_w)
                sy_c = (s.box[1] + s.box[3]) * 0.5 / max(1, src_h)
                dx, dy = abs(sx_c - rx_c), abs(sy_c - ry_c)
                if dx > MAX_WATERMARK_MATCH_DX or dy > MAX_WATERMARK_MATCH_DY:
                    continue
                s_ar = max(1.0, s.box[2] - s.box[0]) / max(1.0, s.box[3] - s.box[1])
                if max(s_ar / r_ar, r_ar / s_ar) > MAX_WATERMARK_ASPECT_RATIO_DIFF:
                    continue
                cands.append((dx * dx + dy * dy, s))
            if cands:
                src_wm_box = min(cands, key=lambda pair: pair[0])[1].box
        if src_wm_box is None:
            cand_src = mapper.dst_to_src(r_item.box)
            if (
                cand_src is not None
                and 105.0 <= _box_ink_luma(src_gray, cand_src) <= 242.0
                and not _src_box_overlaps_body_block(
                    cand_src,
                    source_items,
                    min_items=1,
                    require_multi_row=False,
                    include_watermark_body_lines=True,
                    extra_body_boxes=extra_source_boxes,
                    src_size=(src_w, src_h),
                )
            ):
                src_wm_box = cand_src
        if src_wm_box is not None:
            used_red.add(ri)
            _try_accept_op(
                PatchOp(
                    kind="watermark",
                    source_value="（原图水印）",
                    printed_value=r_item.text,
                    src_box=src_wm_box,
                    dst_box=r_item.box,
                    label="watermark",
                    preserve_dark_body=overlaps_body,
                ),
                is_rotated=is_rot,
            )

    # ── 2f. 仍未配对的错/多出数字、未解单位错换或自造句 → 直接记入待复核位置
    for ri, r_item in enumerate(redrawn_items):
        if ri in used_red or r_item.is_watermark:
            continue
        bad_extra = [
            t for t in _item_raw_number_tokens(r_item)
            if strict_num_key(t) not in resolved_extra
            and any(strict_num_key(t) == strict_num_key(e) for e in extra_tokens)
        ]
        if bad_extra:
            tok_box = _compute_value_box(r_item.text, r_item.box, r_item.parts, None, bad_extra[0])
            unfixed.append(
                ReviewSpot(
                    source_value="（原文无此数字或被水印遮挡）",
                    printed_value=bad_extra[0],
                    reason="译图数字在源图未找到可配对的原值",
                    box_px=tok_box,
                    kind="extra_number",
                )
            )

    logical_red_lines = _build_logical_sentence_lines(redrawn_items, red_w)
    for sent in verdict.invented_sentences:
        matched_box = _locate_sentence_box(sent, redrawn_items, logical_red_lines)
        unfixed.append(
            ReviewSpot(
                source_value="（原文无此句）",
                printed_value=sent[:40],
                reason="译图多出或重复原文没有的句子",
                box_px=matched_box,
                kind="invented_sentence",
            )
        )

    return ops, unfixed


# ── 步骤 3：裁剪、缩放并羽化贴回 ──────────────────────────────────────────────


def _border_bg_color(image: Image.Image, box: tuple[int, int, int, int]) -> tuple[int, int, int]:
    """采样框四边 2px 外沿的中位背景色，避免贴回切片时留硬白边。"""
    w, h = image.size
    x0, y0, x1, y1 = box
    rgb = image.convert("RGB")
    samples: list[tuple[int, int, int]] = []
    for x in range(max(0, x0 - 2), min(w, x1 + 2), max(1, (x1 - x0) // 12)):
        for y in (max(0, y0 - 2), min(h - 1, y1 + 1)):
            px = rgb.getpixel((x, y))
            if isinstance(px, tuple) and len(px) >= 3:
                samples.append((int(px[0]), int(px[1]), int(px[2])))
    for y in range(max(0, y0), min(h, y1), max(1, (y1 - y0) // 8)):
        for x in (max(0, x0 - 2), min(w - 1, x1 + 1)):
            px = rgb.getpixel((x, y))
            if isinstance(px, tuple) and len(px) >= 3:
                samples.append((int(px[0]), int(px[1]), int(px[2])))
    if not samples:
        return (255, 255, 255)
    # 取偏亮的一半像素的中位数（排除压边的边框线或邻字墨迹）
    samples.sort(key=lambda c: c[0] + c[1] + c[2])
    bright = samples[len(samples) // 2 :]
    mid = bright[len(bright) // 2]
    return mid


def paste_crop_soft_edge(
    target_im: Image.Image,
    source_im: Image.Image,
    op: PatchOp,
    *,
    margin_px: int = 3,
    feather_px: int = 4,
) -> None:
    """将源图裁剪区域缩放到译图目标框尺寸，并用柔化边缘掩码贴回 target_im。"""
    sw, sh = source_im.size
    tw, th = target_im.size
    sx0 = max(0, int(round(op.src_box[0])) - margin_px)
    sy0 = max(0, int(round(op.src_box[1])) - margin_px)
    sx1 = min(sw, int(round(op.src_box[2])) + margin_px)
    sy1 = min(sh, int(round(op.src_box[3])) + margin_px)
    if sx1 <= sx0 + 1 or sy1 <= sy0 + 1:
        return

    dx0 = max(0, int(round(op.dst_box[0])) - margin_px)
    dy0 = max(0, int(round(op.dst_box[1])) - margin_px)
    dx1 = min(tw, int(round(op.dst_box[2])) + margin_px)
    dy1 = min(th, int(round(op.dst_box[3])) + margin_px)
    dst_w = dx1 - dx0
    dst_h = dy1 - dy0
    if dst_w <= 2 or dst_h <= 2:
        return

    src_crop = source_im.convert("RGB").crop((sx0, sy0, sx1, sy1))
    cw, ch = src_crop.size

    if op.kind in {"watermark", "missing_value"} or dst_h > 2.5 * dst_w:
        patch = src_crop.resize((dst_w, dst_h), Image.Resampling.LANCZOS)
    else:
        # 优先按目标框高度等比缩放，放进目标框内并用源切片边沿底色补齐余宽，既完整盖住旧错数又不压扁字形
        scale_h = dst_h / float(max(1, ch))
        scaled_w = max(1, int(round(cw * scale_h)))
        if scaled_w <= dst_w * 1.15:
            fit_w = min(dst_w, scaled_w)
            scaled = src_crop.resize((fit_w, dst_h), Image.Resampling.LANCZOS)
            bg = _border_bg_color(source_im, (sx0, sy0, sx1, sy1))
            patch = Image.new("RGB", (dst_w, dst_h), bg)
            offset_x = max(0, (dst_w - fit_w) // 2)
            patch.paste(scaled, (offset_x, 0))
        else:
            patch = src_crop.resize((dst_w, dst_h), Image.Resampling.LANCZOS)

    # 生成外围羽化掩码：目标核心区域 100% 不透明（彻底盖住错数），外延 3–4px 柔和过渡
    feather = max(1, min(feather_px, dst_w // 6, dst_h // 6))
    ext_x0 = max(0, dx0 - feather)
    ext_y0 = max(0, dy0 - feather)
    ext_x1 = min(tw, dx1 + feather)
    ext_y1 = min(th, dy1 + feather)
    ext_w = ext_x1 - ext_x0
    ext_h = ext_y1 - ext_y0

    bg_fill = _border_bg_color(target_im, (dx0, dy0, dx1, dy1))
    padded_patch = Image.new("RGB", (ext_w, ext_h), bg_fill)
    padded_patch.paste(patch, (dx0 - ext_x0, dy0 - ext_y0))

    mask = Image.new("L", (ext_w, ext_h), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rectangle(
        [dx0 - ext_x0, dy0 - ext_y0, dx1 - ext_x0 - 1, dy1 - ext_y0 - 1],
        fill=255,
    )
    if feather >= 2:
        mask = mask.filter(ImageFilter.GaussianBlur(radius=max(1.0, feather * 0.55)))
        # 确保核心文字区域不因模糊变半透明而透出底下的错数
        core_draw = ImageDraw.Draw(mask)
        inset = max(1, feather // 2)
        core_draw.rectangle(
            [
                dx0 - ext_x0 + inset,
                dy0 - ext_y0 + inset,
                max(dx0 - ext_x0 + inset, dx1 - ext_x0 - 1 - inset),
                max(dy0 - ext_y0 + inset, dy1 - ext_y0 - 1 - inset),
            ],
            fill=255,
        )

    if op.preserve_dark_body:
        # 替换重叠正文的水印时：保留译图上原本的深黑正文像素，只替换浅灰/淡色水印区域
        existing_gray = target_im.crop((ext_x0, ext_y0, ext_x1, ext_y1)).convert("L")
        mask_bytes = bytearray(mask.tobytes())
        gray_bytes = existing_gray.tobytes()
        for idx, lum in enumerate(gray_bytes):
            if lum < 95:
                mask_bytes[idx] = 0
        mask = Image.frombytes("L", (ext_w, ext_h), bytes(mask_bytes))

    target_im.paste(padded_patch, (ext_x0, ext_y0), mask)


# ── 步骤 5：在未能自动修好的位置画可见「待复核」框与标签 ────────────────────────


def _load_marker_font(size: int):
    try:
        from core.formats.pdf.pdf_vector.fonts import find_cjk_font

        font_path = find_cjk_font()
        if font_path and Path(font_path).is_file():
            return ImageFont.truetype(str(font_path), size=size), True
    except Exception as exc:  # noqa: BLE001 - fallback cleanly to default bitmap font
        logger.debug(f"[PDF 局部替换] 加载待复核标注中文字体失败：{exc!r}")
    return ImageFont.load_default(size=size), False


ERROR_MARKER_ACCENT: tuple[int, int, int] = (216, 44, 32)
COSMETIC_MARKER_ACCENT: tuple[int, int, int] = (118, 154, 198)
_OCR_CONFUSABLE_TRANS = str.maketrans(
    {"S": "5", "s": "5", "O": "0", "o": "0", "I": "1", "l": "1", "B": "8", "Z": "2", "z": "2"}
)
_ALNUM_CONFUSABLE_RE = re.compile(r"[0-9SOoIlBZz]{2,}")


def render_review_comparison_image(
    source_im: Image.Image,
    output_im: Image.Image,
    spots: Sequence[ReviewSpot],
    dest_path: Path | str,
    *,
    title: str = "原图 vs 译图对比",
    max_panel_height: int = 1800,
) -> Path:
    """生成带图例的「原图 | 译图」双栏对比 PNG，红色「待复核」（真实错误）与浅蓝「核对提示」（识别/排版噪声）分开列出。"""
    src_rgb = source_im.convert("RGB")
    out_rgb = output_im.convert("RGB")
    target_h = min(max_panel_height, max(src_rgb.height, out_rgb.height))
    src_w = max(1, round(src_rgb.width * target_h / max(1, src_rgb.height)))
    out_w = max(1, round(out_rgb.width * target_h / max(1, out_rgb.height)))
    src_resized = src_rgb.resize((src_w, target_h), Image.Resampling.LANCZOS)
    out_resized = out_rgb.resize((out_w, target_h), Image.Resampling.LANCZOS)

    pad = 28
    gap = 24
    header_h = 64
    sub_h = 34
    canvas_w = pad * 2 + src_w + gap + out_w

    error_spots = [sp for sp in spots if sp.severity != "cosmetic"]
    cosmetic_spots = [sp for sp in spots if sp.severity == "cosmetic"]

    title_font, _ = _load_marker_font(28)
    sub_font, _ = _load_marker_font(22)
    legend_hdr_font, _ = _load_marker_font(22)
    legend_font, _ = _load_marker_font(18)

    def _clip(text: str, limit: int = 44) -> str:
        s = re.sub(r"\s+", " ", str(text or "")).strip()
        return s if len(s) <= limit else f"{s[:limit - 1]}…"

    err_lines = [
        f"#{sp.index or i}  原文「{_clip(sp.source_value, 28)}」 → 译图「{_clip(sp.printed_value, 28)}」  （{_clip(sp.reason, 28)}）"
        for i, sp in enumerate(error_spots, 1)
    ] or ["无（全部数字、单位、编号与句段核对一致）"]
    cos_lines = [
        f"#{sp.index or i}  原文「{_clip(sp.source_value, 28)}」 → 译图「{_clip(sp.printed_value, 28)}」  （{_clip(sp.reason, 28)}）"
        for i, sp in enumerate(cosmetic_spots, 1)
    ] or ["无（未检出额外识别/排版轻度噪声）"]

    line_h = 28
    legend_rows = max(len(err_lines), len(cos_lines))
    legend_h = 74 + legend_rows * line_h + 24
    canvas_h = header_h + sub_h + target_h + 24 + legend_h + pad

    canvas = Image.new("RGB", (canvas_w, canvas_h), (245, 246, 248))
    draw = ImageDraw.Draw(canvas)

    # 顶栏标题
    draw.rectangle([0, 0, canvas_w, header_h], fill=(30, 41, 59))
    draw.text((pad, 16), title, fill=(255, 255, 255), font=title_font)

    # 左右副标题
    draw.text((pad, header_h + 6), "原页（Source）", fill=(51, 65, 85), font=sub_font)
    draw.text(
        (pad + src_w + gap, header_h + 6),
        f"译页（Output · 红色待复核 {len(error_spots)} 处 / 浅蓝核对提示 {len(cosmetic_spots)} 处）",
        fill=(51, 65, 85),
        font=sub_font,
    )

    img_y = header_h + sub_h
    canvas.paste(src_resized, (pad, img_y))
    canvas.paste(out_resized, (pad + src_w + gap, img_y))
    draw.rectangle([pad - 1, img_y - 1, pad + src_w, img_y + target_h], outline=(203, 213, 225), width=2)
    draw.rectangle(
        [pad + src_w + gap - 1, img_y - 1, pad + src_w + gap + out_w, img_y + target_h],
        outline=(203, 213, 225),
        width=2,
    )

    # 底部双栏图例卡片
    ly0 = img_y + target_h + 20
    ly1 = ly0 + legend_h
    draw.rectangle([pad, ly0, canvas_w - pad, ly1], fill=(255, 255, 255), outline=(203, 213, 225), width=2)

    mid_x = canvas_w // 2
    draw.line([(mid_x, ly0 + 16), (mid_x, ly1 - 16)], fill=(226, 232, 240), width=2)

    # 左栏：红色待复核（真实错误）
    lx_err = pad + 22
    draw.rectangle([lx_err, ly0 + 22, lx_err + 22, ly0 + 44], fill=ERROR_MARKER_ACCENT)
    draw.text(
        (lx_err + 32, ly0 + 19),
        f"红色「待复核」— 真实错误（{len(error_spots)} 处：错/漏数字、错单位、错编号、自造句）",
        fill=(153, 27, 27),
        font=legend_hdr_font,
    )
    for row_idx, line in enumerate(err_lines):
        draw.text(
            (lx_err, ly0 + 62 + row_idx * line_h),
            line,
            fill=(30, 41, 59) if error_spots else (100, 116, 139),
            font=legend_font,
        )

    # 右栏：浅蓝核对提示（轻度/OCR 噪声）
    lx_cos = mid_x + 22
    draw.rectangle([lx_cos, ly0 + 22, lx_cos + 22, ly0 + 44], fill=COSMETIC_MARKER_ACCENT)
    draw.text(
        (lx_cos + 32, ly0 + 19),
        f"浅蓝「核对提示」— 排版/OCR 轻度噪声（{len(cosmetic_spots)} 处：译文内容本身正确）",
        fill=(51, 90, 138),
        font=legend_hdr_font,
    )
    for row_idx, line in enumerate(cos_lines):
        draw.text(
            (lx_cos, ly0 + 62 + row_idx * line_h),
            line,
            fill=(51, 65, 85) if cosmetic_spots else (100, 116, 139),
            font=legend_font,
        )

    out_dest = Path(dest_path)
    out_dest.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_dest, format="PNG")
    return out_dest


# ── 步骤 4 & 总入口：替换 + 二次 OCR 复检 + 分级待复核标注 ──────────────────────


def _locate_unit_mismatch_items(
    u_issue: str,
    recheck_items: Sequence[OcrItem],
) -> list[OcrItem]:
    """根据单位错换原因精准定位译图上出错的那一行/几行（绝不误框同页合法的 36415 KG）。"""
    u_nums, wrong_unit = _parse_unit_issue_target(u_issue)
    non_wm = [it for it in recheck_items if not it.is_watermark]

    # 1. 最精准：同时命中涉事数值（如 36.415）与错误单位（如 kg/公斤）
    if u_nums and wrong_unit:
        exact = [
            it for it in non_wm
            if it.unit_kind == wrong_unit and any(_item_has_token(it, n) for n in u_nums)
        ]
        if exact:
            return exact

    # 2. 窄表格竖排拆行：数值与单位分处相邻两框时，命中涉事数值框
    if u_nums:
        by_num = [
            it for it in non_wm
            if any(_item_has_token(it, n) for n in u_nums)
            and (not wrong_unit or it.unit_kind in ("", wrong_unit))
        ]
        if by_num:
            return by_num

    # 3. 兜底：至少按错误单位过滤，避免把合法 KG 框错标成吨错
    if wrong_unit:
        by_unit = [it for it in non_wm if it.unit_kind == wrong_unit]
        if by_unit:
            return [by_unit[0]]
    any_unit = next((it for it in non_wm if it.unit_kind in {"kg", "ton"}), None)
    return [any_unit] if any_unit is not None else []


def _classify_spot_severity(
    spot: ReviewSpot,
    *,
    source_num_keys: set[str],
    source_group_keys: set[str] | frozenset[str] = frozenset(),
    recheck_num_keys: set[str],
    recheck_items: Sequence[OcrItem],
) -> str:
    """区分真实错误（``"error"``）与识别/排版轻度提示（``"cosmetic"``）。

    硬底线：绝不把真实错数、漏数、错单位、错编号或自造句降级为 cosmetic；
    只有在译图实际内容已被确认正确（仅因 OCR 截断、字形误读如 98S↔985、或纯零水印杂点产生）时才标 cosmetic。
    """
    if spot.kind in {"unit_mismatch", "invented_sentence", "unverified_number", "missing_unit_value", "date_mismatch", RESIDUAL_SOURCE_SPOT_KIND}:
        return "error"

    if spot.kind == "missing_number":
        tok = spot.source_value
        if _is_pure_zero_token(tok):
            return "cosmetic"
        # 更长的数字本身就是原文里的另一个数（38 000 与 38 000 000）时，不是这个数的截断读法
        if any(_is_truncated_token_of(tok, rk) and rk not in source_num_keys and rk not in source_group_keys for rk in recheck_num_keys):
            return "cosmetic"
        # 译图对应行存在 OCR 易混字母（如 (+98S) 实为 (+985)），还原后正好命中缺失数字
        tok_key = strict_num_key(tok)
        if tok_key and "." not in tok_key:
            for it in recheck_items:
                if it.is_watermark:
                    continue
                for m in _ALNUM_CONFUSABLE_RE.finditer(normalize_for_numbers(it.text)):
                    chunk = m.group(0)
                    if any(ch.isalpha() for ch in chunk) and strict_num_key(chunk.translate(_OCR_CONFUSABLE_TRANS)) == tok_key:
                        return "cosmetic"
        return "error"

    if spot.kind == "extra_number":
        tok = spot.printed_value
        if _is_pure_zero_token(tok):
            return "cosmetic"
        td = _digits_only(tok)
        # 完整原文数字已在译图完好存在时，多出的只是它的截断子串（绝不误降级缺失的 391648205）
        if len(td) >= 4 and any(
            _is_truncated_token_of(tok, rk) and rk in source_num_keys
            for rk in recheck_num_keys
        ):
            return "cosmetic"
        # 2–3 位短数字紧邻 OCR 易混字母（如页脚 (+98S) 实为 (+985)），还原后命中原文合法数字
        if 2 <= len(td) <= 3 and spot.box_px is not None:
            for it in recheck_items:
                if it.is_watermark or _box_overlap_ratio(it.box, spot.box_px) < 0.30:
                    continue
                for m in _ALNUM_CONFUSABLE_RE.finditer(normalize_for_numbers(it.text)):
                    chunk = m.group(0)
                    if td in chunk and any(ch.isalpha() for ch in chunk):
                        repaired = chunk.translate(_OCR_CONFUSABLE_TRANS)
                        if strict_num_key(repaired) in source_num_keys:
                            return "cosmetic"
        # 未落框的空格拆分/重复识别噪点（如 "390 390"、"38 164"）
        if spot.box_px is None and " " in tok.strip():
            parts = [p for p in tok.strip().split() if _digits_only(p)]
            if len(parts) >= 2 and all(
                strict_num_key(p) in source_num_keys
                or any(
                    len(_digits_only(p)) >= 2
                    and _digits_only(sk) in _digits_only(p)
                    and len(_digits_only(p)) - len(_digits_only(sk)) <= 1
                    for sk in source_num_keys
                    if "." not in sk and len(_digits_only(sk)) >= 2
                )
                for p in parts
            ):
                return "cosmetic"
        return "error"

    return "error"


def _dedupe_spots(spots: Sequence[ReviewSpot]) -> list[ReviewSpot]:
    """去重同一位置的重复标注，但保留位于不同边界框的多处同类错误（如表格数量栏与单价栏各凭空印出 1 个「1」）。"""
    out: list[ReviewSpot] = []
    for sp in spots:
        s_src = sp.source_value.strip()
        s_prt = sp.printed_value.strip()
        is_dup = False
        for idx, ex in enumerate(out):
            same_pair = ex.source_value.strip() == s_src and ex.printed_value.strip() == s_prt
            if sp.box_px is None or ex.box_px is None:
                if same_pair:
                    is_dup = True
                    break
            else:
                ov = _box_overlap_ratio(sp.box_px, ex.box_px)
                if same_pair and ov >= 0.30:
                    is_dup = True
                    break
                if ov >= 0.70 and ex.printed_value.strip() == s_prt:
                    is_dup = True
                    break
                if ov >= 0.70 and sp.kind == "invented_sentence" and ex.kind == "invented_sentence":
                    if len(s_prt) > len(ex.printed_value.strip()):
                        out[idx] = sp
                    is_dup = True
                    break
        if not is_dup:
            out.append(sp)
    return out


# ── 步骤 4b：译图印出数字全量反查（含表格单元格内的单个数字如「1」，只加红框不改其他规则） ──


def _build_items_from_ocr_rows(
    raw_rows: Sequence[dict[str, Any]],
    img_size: tuple[int, int],
    *,
    approved_targets: Sequence[str] = (),
) -> list[OcrItem]:
    """把已有的 OCR 原始行列表组装成带邻居/表头标签的 OcrItem 列表（零额外 OCR 调用）。"""
    img_w, img_h = img_size
    cleaned: list[dict[str, Any]] = []
    for r in raw_rows:
        txt = str(r.get("source_text") or "").strip()
        box = r.get("display_box")
        if not txt or not _box_valid(box):
            continue
        cleaned.append(
            {
                "source_text": txt,
                "display_box": _clamp_box(box, img_w, img_h),
                "display_rotation": int(r.get("display_rotation") or 0),
                "origin": str(r.get("origin") or "ocr"),
                "unsure_numeric": bool(r.get("unsure_numeric")),
                "ocr_vision_digit_conflict": bool(r.get("ocr_vision_digit_conflict")),
                **({"words": r["words"]} if isinstance(r.get("words"), list) else {}),
            }
        )
    if not cleaned:
        return []

    horizontal = [r for r in cleaned if int(r.get("display_rotation") or 0) % 180 == 0]
    rotated = [r for r in cleaned if int(r.get("display_rotation") or 0) % 180 != 0]
    horizontal.sort(key=lambda r: ((r["display_box"][1] + r["display_box"][3]) * 0.5, r["display_box"][0]))

    lines: list[list[dict[str, Any]]] = []
    for r in horizontal:
        _x0, y0, _x1, y1 = r["display_box"]
        h = y1 - y0
        yc = (y0 + y1) * 0.5
        placed = False
        if h <= img_h * 0.08:
            for line in reversed(lines[-6:]):
                ly0 = min(item["display_box"][1] for item in line)
                ly1 = max(item["display_box"][3] for item in line)
                lh = ly1 - ly0
                if lh > img_h * 0.08 or max(h, lh) > 2.0 * max(1.0, min(h, lh)):
                    continue
                lyc = (ly0 + ly1) * 0.5
                overlap = min(y1, ly1) - max(y0, ly0)
                if overlap >= 0.55 * min(h, lh) and abs(yc - lyc) <= 0.45 * min(h, lh):
                    line.append(r)
                    placed = True
                    break
        if not placed:
            lines.append([r])

    merged_rows: list[dict[str, Any]] = []
    for line in lines:
        line.sort(key=lambda r: r["display_box"][0])
        group: list[dict[str, Any]] = [line[0]]
        for r in line[1:]:
            prev_x1 = max(item["display_box"][2] for item in group)
            prev_h = max(item["display_box"][3] - item["display_box"][1] for item in group)
            h = r["display_box"][3] - r["display_box"][1]
            gap = r["display_box"][0] - prev_x1
            if max(prev_h, h) <= 2.0 * max(1.0, min(prev_h, h)) and gap <= 0.65 * min(prev_h, h):
                group.append(r)
            else:
                merged_rows.append(_collapse_group(group))
                group = [r]
        merged_rows.append(_collapse_group(group))
    for r in rotated:
        merged_rows.append(_collapse_group([r]))

    items: list[OcrItem] = []
    for mr in merged_rows:
        text = str(mr["source_text"])
        box = mr["display_box"]
        parts = tuple(mr.get("parts") or ((text, box),))
        words = mr.get("words")
        nums = _extract_number_tokens(text)
        unit_kind = _detect_unit_kind(text)
        label_text, _ = _split_inline_label_and_value(text)
        label_key = _canonical_label_key(label_text) or _canonical_label_key(text)
        value_box = _compute_value_box(text, box, parts, words) if nums else box
        items.append(
            OcrItem(
                text=text,
                box=box,
                rotation=int(mr.get("display_rotation") or 0),
                numbers=nums,
                unit_kind=unit_kind,
                label_text=label_text,
                label_key=label_key,
                value_box=value_box,
                parts=parts,
                origin=str(mr.get("origin") or "ocr"),
                unsure_numeric=bool(mr.get("unsure_numeric")),
                ocr_vision_digit_conflict=bool(mr.get("ocr_vision_digit_conflict")),
                is_watermark=False,
            )
        )
    _attach_neighbor_labels(items)
    _attach_vertical_units(items)
    return items


def _collect_source_number_baseline(
    source_texts: Sequence[str],
    source_items: Sequence[OcrItem],
) -> tuple[set[str], set[str], Counter[str], set[tuple[str, str]], set[str], Counter[str]]:
    """从源页文本与源图 OCR 框构建核对基线。

    返回 ``(multi_keys, date_parts, single_counts, label_singles, label_has_multi, multi_counts)``：
    - ``multi_keys``：源页所有 >=2 位数字/小数严格键、斜杠/冒号子段及相邻拼接串（如电话号）；
    - ``date_parts``：源页日期里拆出的年/月/日数字（含去前导零，如 05→5）；
    - ``single_counts``：源页独立单位数字 0–9 的出现次数（取 source_texts 与 source_items 的逐数字最大值）；
    - ``label_singles``：源页明确在某标签下出现的 ``(label_key, digit)``；
    - ``label_has_multi``：源页某标签下存在多位数/小数的 ``label_key`` 集合；
    - ``multi_counts``：源页每个 >=4 位数字或小数的独立出现次数（防错贴/重复印错隐身）。
    """
    multi_keys: set[str] = set()
    date_parts: set[str] = set()
    text_single_counts: Counter[str] = Counter()
    item_single_counts: Counter[str] = Counter()
    text_multi_counts: Counter[str] = Counter()
    item_multi_counts: Counter[str] = Counter()
    seen_src_item_boxes: dict[str, list[tuple[float, float, float, float]]] = {}
    label_singles: set[tuple[str, str]] = set()
    label_has_multi: set[str] = set()

    def _ingest_text(
        raw: str,
        counter: Counter[str],
        multi_counter: Counter[str],
        label_key: str = "",
        item_box: tuple[float, float, float, float] | None = None,
    ) -> None:
        norm = normalize_for_numbers(raw)
        if not norm:
            return
        for tok in _extract_number_tokens(norm):
            tk = strict_num_key(tok)
            if tk:
                multi_keys.add(tk)
                if label_key:
                    label_has_multi.add(label_key)
                if len(_digits_only(tk)) >= 4 or "." in tk:
                    if item_box is not None:
                        prev_boxes = seen_src_item_boxes.setdefault(tk, [])
                        if any(_box_overlap_ratio(item_box, pb) >= 0.45 for pb in prev_boxes):
                            continue
                        prev_boxes.append(item_box)
                    multi_counter[tk] += 1
        raw_parts = DIGITS_ONLY_RE.findall(norm)
        for p in raw_parts:
            if len(p) >= 2:
                multi_keys.add(strict_num_key(p))
        # 相邻由空格或连字符隔开的整数拼接（如 +986 512340987 → 986512340987）
        for m in re.finditer(r"(?<!\d)(\d+)(?:[\s\-–—]+(\d+)){1,3}(?!\d)", norm):
            joined = "".join(DIGITS_ONLY_RE.findall(m.group(0)))
            if len(joined) >= 4:
                multi_keys.add(strict_num_key(joined))
        # 日期组件（兼容 11/10/2026 ↔ 2026年10月11日、05/03/2026 ↔ 5月3日、二〇二四年三月十四日 ↔ March 14, 2024）
        for dm in _DATE_PARTS_RE.finditer(norm):
            for grp in dm.groups():
                if grp:
                    stripped = grp.lstrip("0") or "0"
                    date_parts.add(grp)
                    date_parts.add(stripped)
                    if len(grp) >= 2:
                        multi_keys.add(strict_num_key(grp))
        # 吸纳中文汉字整数（与 compare_numbers / absorb_chinese_numerals 口径对齐）
        for cn_val in chinese_numeral_values(norm):
            if 10 <= cn_val <= 999_999_999:
                multi_keys.add(str(cn_val))
        # 独立单数字（含斜杠/集合里的孤立单数字如 23570948/9、{1, 2}、1/2，但不拆 90427003158）
        for m in _SINGLE_DIGIT_TOKEN_RE.finditer(norm):
            d = m.group(1)
            counter[d] += 1
            if label_key:
                label_singles.add((label_key, d))
        for m in re.finditer(r"(?:^|[/,{(\s])(\d)(?=[/,})\s]|$)", norm):
            d = m.group(1)
            # 避免与上面 _SINGLE_DIGIT_TOKEN_RE 重复计数：只补算紧挨 '/' 的斜杠子段（如 /6、1/2）
            s_idx, e_idx = m.start(1), m.end(1)
            prev_ch = norm[s_idx - 1] if s_idx > 0 else ""
            next_ch = norm[e_idx] if e_idx < len(norm) else ""
            if prev_ch == "/" or next_ch == "/":
                counter[d] += 1
                if label_key:
                    label_singles.add((label_key, d))

    for stxt in source_texts:
        lbl_txt, _ = _split_inline_label_and_value(stxt)
        lkey = _canonical_label_key(lbl_txt) or _canonical_label_key(stxt)
        _ingest_text(stxt, text_single_counts, text_multi_counts, lkey)

    for si in source_items:
        if si.is_watermark:
            continue
        _ingest_text(si.text, item_single_counts, item_multi_counts, si.label_key, si.box)

    single_counts: Counter[str] = Counter()
    for d in set(text_single_counts) | set(item_single_counts):
        single_counts[d] = max(text_single_counts[d], item_single_counts[d])
    multi_counts: Counter[str] = Counter()
    for k in set(text_multi_counts) | set(item_multi_counts):
        multi_counts[k] = max(text_multi_counts[k], item_multi_counts[k])
    return multi_keys, date_parts, single_counts, label_singles, label_has_multi, multi_counts


def _is_page_number_box(text: str, box: tuple[float, float, float, float], img_h: int) -> bool:
    if img_h <= 0:
        return False
    yc = (box[1] + box[3]) * 0.5
    norm = normalize_for_numbers(text)
    if yc < 0.08 * img_h or yc > 0.92 * img_h:
        return bool(_PAGE_NUM_LINE_RE.match(norm))
    if yc < 0.16 * img_h:
        return bool(_EXPLICIT_PAGE_NUM_LINE_RE.match(norm))
    return False


def _is_left_heading_or_list_digit(item: OcrItem, all_items: Sequence[OcrItem]) -> bool:
    """判断单个数字框是否像章节/列表编号（如左侧孤立的「1」紧邻右侧单个标题「Introduction」或「Sequences」）。"""
    if item.label_key in _DATA_VALUE_LABEL_KEYS:
        return False
    x0, y0, x1, y1 = item.box
    h = max(8.0, y1 - y0)
    yc = (y0 + y1) * 0.5
    has_left_sibling = False
    right_siblings = 0
    has_right_heading = False
    for other in all_items:
        if other is item or other.is_watermark or other.rotation % 180 != 0:
            continue
        ox0, oy0, ox1, oy1 = other.box
        oh = max(8.0, oy1 - oy0)
        oyc = (oy0 + oy1) * 0.5
        if abs(yc - oyc) > 0.70 * max(h, oh):
            continue
        if ox1 <= x0 + 4.0:
            has_left_sibling = True
        elif ox0 >= x1 - 4.0:
            right_siblings += 1
            if (ox0 - x1) <= 3.5 * max(h, oh) and not other.numbers and not _extract_single_digit_tokens(other.text) and len(_norm_label_cmp(other.text)) >= 2:
                has_right_heading = True
    # 多列表格行（右侧 >= 2 栏）绝不是章节标题
    return has_right_heading and not has_left_sibling and right_siblings == 1


def _is_near_math_or_code_item(item: OcrItem, all_items: Sequence[OcrItem]) -> bool:
    """判断孤立单数字框是否紧挨公式/代码行（如分式分子 1、积分上下限 0/1）。"""
    if _MATH_OR_CODE_CUE_RE.search(item.text):
        return True
    if item.label_key in _DATA_VALUE_LABEL_KEYS:
        return False
    x0, y0, x1, y1 = item.box
    h = max(8.0, y1 - y0)
    for other in all_items:
        if other is item or other.is_watermark or other.rotation % 180 != 0:
            continue
        if not _MATH_OR_CODE_CUE_RE.search(other.text):
            continue
        ox0, oy0, ox1, oy1 = other.box
        h_gap = max(0.0, max(x0 - ox1, ox0 - x1))
        v_gap = max(0.0, max(y0 - oy1, oy0 - y1))
        if h_gap <= 2.5 * h and v_gap <= 1.8 * h:
            return True
    return False


def _is_single_digit_ocr_split(
    digit: str,
    item: OcrItem,
    all_items: Sequence[OcrItem],
    source_multi_keys: set[str],
) -> bool:
    """判断孤立单数字是否是同行紧邻数字的 OCR 拆块（如 1 + 468.390 → 1468.390、23570948 + 9 → 23570948/9）。"""
    x0, y0, x1, y1 = item.box
    h = max(8.0, y1 - y0)
    yc = (y0 + y1) * 0.5
    for other in all_items:
        if other is item or other.is_watermark or other.rotation % 180 != 0:
            continue
        ox0, oy0, ox1, oy1 = other.box
        oh = max(8.0, oy1 - oy0)
        oyc = (oy0 + oy1) * 0.5
        if abs(yc - oyc) > 0.70 * max(h, oh):
            continue
        gap = ox0 - x1 if ox0 >= x1 - 4.0 else (x0 - ox1 if x0 >= ox1 - 4.0 else -1.0)
        if not (0.0 <= gap <= 2.0 * max(h, oh)):
            continue
        for otok in other.numbers:
            combined = f"{digit}{otok}" if ox0 >= x1 - 4.0 else f"{otok}{digit}"
            if strict_num_key(combined) in source_multi_keys:
                return True
    return False


def _is_structural_single_digit_in_text(norm_text: str, match: re.Match[str]) -> bool:
    """判断行内单数字是否属于列表项、公式编号、文献引用、图表编号、日期或地址序号。"""
    s_idx, e_idx = match.start(1), match.end(1)
    before = norm_text[:s_idx]
    after = norm_text[e_idx:]
    if before.rstrip().endswith(("(", "[")) and after.lstrip().startswith((")", "]")):
        return True
    if not before.strip() and re.match(r"^\s*[.):、]", after):
        return True
    if _STRUCTURAL_SINGLE_PREFIX_RE.search(before):
        return True
    if _STRUCTURAL_SINGLE_SUFFIX_RE.match(after):
        return True
    return False


def _column_header_above(item: OcrItem, all_items: Sequence[OcrItem]) -> str:
    """查找正上方表头文字（优先直接扫描正上方同列纯文字表头，其次退回行内「标签：值」标签）。"""
    inline_lbl, _ = _split_inline_label_and_value(item.text)
    if inline_lbl and (_canonical_label_key(inline_lbl) or _SERIAL_COL_HEADER_RE.match(inline_lbl.strip())):
        return inline_lbl.strip()
    x0, y0, x1, y1 = item.box
    h = max(8.0, y1 - y0)
    best_vgap = float("inf")
    best_txt = ""
    for cand in all_items:
        if cand is item or cand.is_watermark or cand.rotation % 180 != 0:
            continue
        if cand.numbers or _extract_single_digit_tokens(cand.text):
            continue
        cx0, cy0, cx1, cy1 = cand.box
        ch = max(8.0, cy1 - cy0)
        if cy1 > y0 + 4.0:
            continue
        vgap = y0 - cy1
        h_overlap = min(x1, cx1) - max(x0, cx0)
        if 0.0 <= vgap <= 6.0 * max(h, ch) and h_overlap >= -0.6 * max(h, ch):
            if vgap < best_vgap:
                best_vgap = vgap
                best_txt = cand.text.strip()
    if best_txt:
        return best_txt
    return item.label_text.strip() if item.label_text else ""


def _count_horizontal_row_siblings(item: OcrItem, all_items: Sequence[OcrItem]) -> int:
    """统计同一水平行上的其他非水印框数量（>=2 说明处于多列表格行内）。"""
    _x0, y0, _x1, y1 = item.box
    h = max(8.0, y1 - y0)
    yc = (y0 + y1) * 0.5
    count = 0
    for other in all_items:
        if other is item or other.is_watermark or other.rotation % 180 != 0:
            continue
        _ox0, oy0, _ox1, oy1 = other.box
        oh = max(8.0, oy1 - oy0)
        oyc = (oy0 + oy1) * 0.5
        if abs(yc - oyc) <= max(h, oh) * 1.1:
            count += 1
    return count


def _extract_inline_value_single_digit(item: OcrItem) -> str:
    """提取独立单数字单元格（如「1」「1 AED」「1 袋」）或带数据标签冒号的单数字值（如「数量：1」）。"""
    norm = normalize_for_numbers(item.text).strip()
    m = _STANDALONE_SINGLE_VALUE_RE.match(norm)
    if m:
        return m.group(1)
    if item.label_key in _DATA_VALUE_LABEL_KEYS:
        _lbl, val = _split_inline_label_and_value(norm)
        if val:
            vm = _STANDALONE_SINGLE_VALUE_RE.match(val.strip())
            if vm:
                return vm.group(1)
    return ""


def find_unverified_printed_numbers(
    *,
    source_texts: Sequence[str],
    redrawn_items: Sequence[OcrItem],
    img_size: tuple[int, int],
    source_items: Sequence[OcrItem] = (),
    existing_spots: Sequence[ReviewSpot] = (),
    page_number: int = 0,
    source_size: tuple[int, int] | None = None,
) -> list[ReviewSpot]:
    """反向核对译图印出的每一个数字（含表格单元格内的单个数字如「1」）是否都能在原文数字里找到。

    只产出标红「待复核」用的 ReviewSpot，不改写其他规则、不触发重绘或整页回退。
    排除页码、列表/章节/公式/图表编号、原文已有日期组件、数学/代码表达式与 OCR 拆块噪点。
    """
    if not source_texts and not source_items:
        return []
    non_wm = [it for it in redrawn_items if not it.is_watermark]
    if not non_wm:
        return []

    img_w, img_h = img_size
    (
        source_multi_keys,
        source_date_parts,
        source_single_counts,
        source_label_singles,
        source_label_has_multi,
        source_multi_counts,
    ) = _collect_source_number_baseline(source_texts, source_items)
    src_joined_norm = "\n".join(normalize_for_numbers(t) for t in source_texts if t)
    src_joined_raw = "\n".join(normalize_for_numbers(t, same_values=False) for t in source_texts if t)
    redrawn_multi_boxes: list[tuple[str, tuple[float, float, float, float]]] = [
        (strict_num_key(t), it.box)
        for it in non_wm
        for t in _item_raw_number_tokens(it)
        if len(_digits_only(t)) >= 2 or "." in t
    ]

    horiz_heights = sorted(
        max(6.0, it.box[3] - it.box[1])
        for it in non_wm
        if it.rotation % 180 == 0
    )
    median_h = horiz_heights[len(horiz_heights) // 2] if horiz_heights else 24.0

    def _already_covered(printed_val: str, box: tuple[float, float, float, float]) -> bool:
        pv_key = strict_num_key(printed_val)
        for sp in existing_spots:
            if sp.box_px is None:
                continue
            if _box_overlap_ratio(box, sp.box_px) >= 0.45 and (
                sp.printed_value.strip() == printed_val
                or (pv_key and strict_num_key(sp.printed_value) == pv_key)
            ):
                return True
        return False

    found_spots: list[ReviewSpot] = []
    dst_multi_occs: dict[str, list[tuple[str, tuple[float, float, float, float], OcrItem]]] = {}

    # 1. 多位数字与小数反查（兜底未被 compare_numbers 覆盖的译图凭空数字）
    for it in non_wm:
        if _is_page_number_box(it.text, it.box, img_h):
            continue
        norm = normalize_for_numbers(it.text)
        for tok in it.numbers:
            if _is_pure_zero_token(tok):
                continue
            tk = strict_num_key(tok)
            td = _digits_only(tok)
            if not tk or not td:
                continue
            tok_box = _compute_value_box(it.text, it.box, it.parts, None, tok)
            if tk in source_multi_keys or tok in source_date_parts or td in source_date_parts:
                if (len(td) >= 4 or "." in tk) and tk in source_multi_keys:
                    occs = dst_multi_occs.setdefault(tk, [])
                    if not any(_box_overlap_ratio(tok_box, ob) >= 0.45 for _, ob, _ in occs):
                        occs.append((tok, tok_box, it))
                continue
            cm = COMMA_PAIR_RE.match(tok)
            if cm and src_joined_norm and re.search(rf"(?<!\d){cm.group(1)}\s*,\s*{cm.group(2)}(?!\d)", src_joined_norm):
                continue
            if list_of_source(tok, normalize_for_numbers(it.text, same_values=False), src_joined_raw):
                continue
            if page_number > 0 and td == str(page_number) and _is_page_number_box(it.text, it.box, img_h):
                continue
            # 同行物理紧邻的两段空格数字拼回源图 OCR 粘连数字时放行（如译图「4.0 10」↔ 源 OCR「4.010」）
            if any(
                not ("." in pm.group(1) and "." in pm.group(2))
                and tk in {strict_num_key(pm.group(1)), strict_num_key(pm.group(2))}
                and strict_num_key(pm.group(1) + pm.group(2)) in source_multi_keys
                for pm in _ADJACENT_NUM_PAIR_RE.finditer(norm)
            ):
                continue
            # 复合串（如日期 11/10/2026、电话 23570948/9）的各段均在原文中出现则放行
            sub_parts = DIGITS_ONLY_RE.findall(tok)
            if len(sub_parts) >= 2 and all(
                (strict_num_key(p) in source_multi_keys if len(p) >= 2 else source_single_counts.get(p, 0) > 0)
                or p in source_date_parts
                or (p.lstrip("0") or "0") in source_date_parts
                for p in sub_parts
            ):
                continue
            # 仅当同一重叠位置存在更长原文数字时视作 OCR 拆块豁免；跨位置的残缺小数/编号绝不豁免
            if len(td) >= 4 and any(
                _is_truncated_token_of(tok, rk)
                and rk in source_multi_keys
                and _box_overlap_ratio(tok_box, rbox) >= 0.45
                for rk, rbox in redrawn_multi_boxes
            ):
                continue
            # 2–3 位紧邻 OCR 易混字母（如 (+98S) 实为 (+985)）属于 OCR 字形噪声，不判为凭空数字
            if 2 <= len(td) <= 3 and any(
                td in m.group(0)
                and any(ch.isalpha() for ch in m.group(0))
                and strict_num_key(m.group(0).translate(_OCR_CONFUSABLE_TRANS)) in source_multi_keys
                for m in _ALNUM_CONFUSABLE_RE.finditer(norm)
            ):
                continue
            if _already_covered(tok, tok_box):
                continue
            col_lbl = _column_header_above(it, non_wm)
            reason = f"译图「{col_lbl}」栏印出的数字在原文中未找到" if col_lbl and len(col_lbl) <= 12 else "译图印出的数字在原文中未找到"
            found_spots.append(
                ReviewSpot(
                    source_value="（原文无此数字）",
                    printed_value=tok,
                    reason=reason,
                    box_px=tok_box,
                    kind="unverified_number",
                    severity="error",
                )
            )

    # 1b. 方案 B 兜底：>=4 位非年份整数在译图出现次数多于原文，或原文仅 1 次的小数被跨标签重复印出时，标出多余位置
    src_boxes_by_key: dict[str, list[tuple[tuple[float, float, float, float], str]]] = {}
    src_max_x = max((si.box[2] for si in source_items if not si.is_watermark), default=float(max(1, img_w)))
    src_max_y = max((si.box[3] for si in source_items if not si.is_watermark), default=float(max(1, img_h)))
    for si in source_items:
        if si.is_watermark:
            continue
        s_lk = si.label_key or _canonical_label_key(_column_header_above(si, source_items))
        for st in si.numbers:
            stk = strict_num_key(st)
            if stk and (len(_digits_only(stk)) >= 4 or "." in stk):
                src_boxes_by_key.setdefault(stk, []).append((si.box, s_lk))
    for tk, occs in dst_multi_occs.items():
        src_cnt = source_multi_counts.get(tk, 0)
        if src_cnt <= 0 or len(occs) <= src_cnt:
            continue
        td = _digits_only(tk)
        if "." not in tk and (tk in source_date_parts or td in source_date_parts or (len(td) == 4 and 1900 <= int(td) <= 2100)):
            continue
        s_entries = src_boxes_by_key.get(tk, [])
        src_lks = {lk for _, lk in s_entries if lk}
        if "." in tk and (src_cnt > 1 or not src_lks):
            continue

        def _min_src_dist(occ: tuple[str, tuple[float, float, float, float], OcrItem]) -> float:
            if not s_entries or img_w <= 0 or img_h <= 0:
                return 0.0
            ob = occ[1]
            ox, oy = (ob[0] + ob[2]) * 0.5 / float(img_w), (ob[1] + ob[3]) * 0.5 / float(img_h)
            return min(
                math.hypot(ox - (sb[0] + sb[2]) * 0.5 / max(1.0, src_max_x), oy - (sb[1] + sb[3]) * 0.5 / max(1.0, src_max_y))
                for sb, _ in s_entries
            )

        for tok, occ_box, o_it in sorted(occs, key=_min_src_dist)[src_cnt:]:
            if "." in tk:
                r_lk = o_it.label_key or _canonical_label_key(_column_header_above(o_it, non_wm))
                if not r_lk or r_lk in src_lks:
                    continue
            if _already_covered(tok, occ_box):
                continue
            found_spots.append(
                ReviewSpot(
                    source_value="（原文无此多余重复）",
                    printed_value=tok,
                    reason=f"译图该数字出现 {len(occs)} 次，多于原文的 {src_cnt} 次",
                    box_px=occ_box,
                    kind="unverified_number",
                    severity="error",
                )
            )

    # 2. 独立单数字（0–9）反查：重点抓表格单元格内凭空冒出的「1」（如 v2 数量栏与单价栏的「1」），
    #    同时严格排除页码、序号列、列表/章节/公式/图表编号、日期、数学代码与表格竖线误认。
    serial_counts: Counter[str] = Counter()
    # 记录待裁决的非序号单数字候选：(item, digit, col_header, is_value_col, in_table_row)
    single_candidates: list[tuple[OcrItem, str, str, bool, bool]] = []

    for it in non_wm:
        if it.rotation % 180 != 0:
            continue
        if _is_page_number_box(it.text, it.box, img_h):
            continue
        digit = _extract_inline_value_single_digit(it)
        if not digit:
            continue
        norm = normalize_for_numbers(it.text).strip()
        # 过滤竖向表格边框线 `|` 被 OCR 误认成 `1` 或 `0`
        bw = max(1.0, it.box[2] - it.box[0])
        bh = max(1.0, it.box[3] - it.box[1])
        if norm in {"1", "0"} and (bh > 2.4 * median_h or bh / bw > 4.2):
            continue
        # 先识别表格「序号/No」列（计入 serial_counts 扣减原文单数字预算，绝不跳过计数）
        col_hdr = _column_header_above(it, non_wm)
        if col_hdr and _SERIAL_COL_HEADER_RE.match(col_hdr):
            serial_counts[digit] += 1
            continue
        # 过滤结构化编号、章节左数字、公式/代码附近与 OCR 拆块
        m_first = _SINGLE_DIGIT_TOKEN_RE.search(norm)
        if m_first is not None and _is_structural_single_digit_in_text(norm, m_first):
            continue
        if _is_left_heading_or_list_digit(it, non_wm):
            continue
        if _is_near_math_or_code_item(it, non_wm):
            continue
        if _is_single_digit_ocr_split(digit, it, non_wm, source_multi_keys):
            continue

        is_value_col = it.label_key in _DATA_VALUE_LABEL_KEYS or _canonical_label_key(col_hdr) in _DATA_VALUE_LABEL_KEYS
        in_table_row = _count_horizontal_row_siblings(it, non_wm) >= 2
        single_candidates.append((it, digit, col_hdr, is_value_col, in_table_row))

    # 按数字分组统计非序号候选次数，并与原文单数字预算对比
    cand_by_digit: dict[str, list[tuple[OcrItem, str, str, bool, bool]]] = {}
    for cand in single_candidates:
        cand_by_digit.setdefault(cand[1], []).append(cand)

    for digit, cands in cand_by_digit.items():
        src_cnt = source_single_counts.get(digit, 0)
        rem_budget = max(0, src_cnt - serial_counts.get(digit, 0))
        # 先区分明确异常的数据值栏与普通表格行；若超过剩余预算，优先标出数据值栏中的凭空数字
        flagged_items: list[tuple[OcrItem, str, str]] = []
        for it, d, col_hdr, is_value_col, in_table_row in cands:
            lkey = it.label_key or _canonical_label_key(col_hdr)
            if src_cnt == 0:
                # 原文完全没有该独立单数字（也不在原文日期组件里）
                if d in source_date_parts and not is_value_col and not in_table_row:
                    continue
                if is_value_col or in_table_row or len(normalize_for_numbers(it.text).strip()) >= 2:
                    flagged_items.append((it, d, col_hdr))
            elif is_value_col:
                # 位于数量/单价/重量/总计等数据值栏：原文同栏并未写该单数字，且超出剩余预算或原文该栏本是多数值
                if (lkey, d) not in source_label_singles and (
                    len(cands) > rem_budget or lkey in source_label_has_multi
                ):
                    flagged_items.append((it, d, col_hdr))
            elif in_table_row and len(cands) > rem_budget:
                # 多列表格行内出现次数超过原文非序号预算
                flagged_items.append((it, d, col_hdr))

        for it, d, col_hdr in flagged_items:
            use_val_box = bool(
                it.label_text
                and it.value_box[2] > it.value_box[0] + 1.0
                and it.value_box[3] > it.value_box[1] + 1.0
            )
            box: tuple[float, float, float, float] = it.value_box if use_val_box else it.box
            if _already_covered(d, box):
                continue
            reason = (
                f"译图「{col_hdr}」栏印出的数字在原文中未找到"
                if col_hdr and len(col_hdr) <= 12
                else "译图印出的数字在原文中未找到"
            )
            found_spots.append(
                ReviewSpot(
                    source_value="（原文无此数字）",
                    printed_value=d,
                    reason=reason,
                    box_px=box,
                    kind="unverified_number",
                    severity="error",
                )
            )

    # 3. 带单位数值/指标结果列重复值频次缺失 & 日期字段（含印章下签发日期与汉字日期）核对
    eff_src_size = source_size if (source_size and source_size[0] > 0 and source_size[1] > 0) else (
        (max(img_w, int(max((si.box[2] for si in source_items), default=float(img_w)))), max(img_h, int(max((si.box[3] for si in source_items), default=float(img_h)))))
        if source_items else img_size
    )
    for hit in (
        *find_missing_unit_and_cell_numbers(source_texts=source_texts, source_items=source_items, redrawn_items=redrawn_items, source_size=eff_src_size, redrawn_size=img_size, is_page_number_fn=_is_page_number_box),
        *find_date_field_mismatches(source_texts=source_texts, source_items=source_items, redrawn_items=redrawn_items, source_size=eff_src_size, redrawn_size=img_size),
        *find_written_number_mismatches(source_texts=source_texts, source_items=source_items, redrawn_items=redrawn_items),
    ):
        covered = hit.box_px is not None and (
            _already_covered(hit.printed_value, hit.box_px)
            or (hit.kind == "date_mismatch" and any(sp.box_px is not None and _box_overlap_ratio(hit.box_px, sp.box_px) >= 0.45 for sp in (*existing_spots, *found_spots)))
        )
        if not covered:
            found_spots.append(ReviewSpot(hit.source_value, hit.printed_value, hit.reason, hit.box_px, hit.kind, severity="error", src_box_px=hit.src_box_px, src_uncertain=hit.src_box_px is None))

    return found_spots


_PAGE_LABEL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("发票", re.compile(r"发票|invoice|فاتور[ةه]|facture", re.IGNORECASE)),
    ("装箱单", re.compile(r"装箱单|packing\s*list|قائمة\s*التعبئة|liste\s*de\s*colisage", re.IGNORECASE)),
    ("产地证", re.compile(r"原产地证|产地证|certificate\s+of\s+origin|شهادة\s*منشأ", re.IGNORECASE)),
    ("提单", re.compile(r"提单|bill\s+of\s+lading|بوليصة\s*شحن", re.IGNORECASE)),
    ("收据", re.compile(r"收据|receipt|إيصال|reçu", re.IGNORECASE)),
    ("合同", re.compile(r"合同|contract|عقد|contrat", re.IGNORECASE)),
    ("报价单", re.compile(r"报价单|quotation|عرض\s*سعر|devis", re.IGNORECASE)),
)


_LAYOUT_SEVERE_KINDS: frozenset[str] = frozenset({"missing_table_column", "extra_table_column", "duplicate_table_header", "misaligned_table_column", "missing_page_region"})
_STRUCTURAL_SPOT_KINDS: frozenset[str] = _LAYOUT_SEVERE_KINDS | {"missing_summary_row"}
_PATCH_FAILED_REASON = "局部替换后二次 OCR 复检仍未检出正确数字"
_CORE_HEADER_FAMILIES: frozenset[str] = frozenset({"qty", "unit", "weight", "unit_price", "total", "date", "hs_code", "test_item", "requirement", "test_result", "assessment"})
_UNIT_PRICE_STRIP_RE = re.compile(r"unit\s*price|prix\s*unitaire|سعر\s*ال?وحد[ةه]|单价", re.IGNORECASE)
_ORG_UNIT_STRIP_RE = re.compile(
    r"(?:受检|委托|生产|检[验测]|施工|建设|监理|送检|承建|使用|申请|制造|供货|收货|发货)单位"
    r"|\b(?:inspected|client|testing|test|inspection|commissioning|production|manufacturing|construction|supervision|applicant|submitting)\s+units?\b",
    re.IGNORECASE,
)
_TOTAL_COMPOUND_STRIP_RE = re.compile(r"(?:total|gross|net)\s*(?:weight|wt\.?|qty|quantity)|إجمالي\s*ال?(?:وزن|كمي[ةه])|总(?:数量|重量?)", re.IGNORECASE)
_EXTRA_HEADER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("total", re.compile(r"总计|小计|总额|总值|\bsubtotal\b|net\s*total|\bvalue\b|إجمالي|مجموع|القيمة|قيمة", re.IGNORECASE)),
    ("unit_price", re.compile(r"^\s*(?:price|价格|prix|السعر|سعر)(?:\s*[\(（/][^\)）]{1,12}[\)）]?)?\s*$|\bu\.?\s*price\b|\bprice\s*/\s*unit\b", re.IGNORECASE)),
    ("unit", re.compile(r"\b(?:units?|u\.?o\.?m\.?|u/m)\b|计量单位|单位|ال?وحد[ةه]|unit[ée]s?", re.IGNORECASE)),
    ("weight", re.compile(r"\b(?:wt\.?|g\.?w\.?|n\.?w\.?)\b|公斤|千克|\bmasse\b|وزن", re.IGNORECASE)),
    ("qty", re.compile(r"件数|\bcount\b|\bpcs\b|كمي[ةه]", re.IGNORECASE)),
    ("test_item", re.compile(r"[检檢][验驗测測]项目|试验项目|测试项目|项目名称|\b(?:test(?:ing)?|inspection)\s*items?\b|\btest\s*parameters?\b", re.IGNORECASE)),
    ("requirement", re.compile(r"标准要求|技术要求|技术指标|指标要求|标准指标|规定指标|标准值|指\s*标|\b(?:standard\s*)?requirements?\b|\bstandard\s*(?:value|index|criteria)\b|\btechnical\s*(?:requirements?|indicators?|index|spec(?:ification)?s?)\b|\bcriteria\b", re.IGNORECASE)),
    ("test_result", re.compile(r"[检檢][验驗测測]结果|试验结果|测试结果|实测值|实测结果|测定值|检测值|\b(?:test(?:ing)?|inspection|measured)\s*(?:results?|values?|data)\b|\bresults?\b", re.IGNORECASE)),
    ("assessment", re.compile(r"单项\s*(?:评定|结论|判定)|评定结果|判定结果|单项|评定|判定|\b(?:individual\s*|item\s*|single\s*)?(?:assessment|evaluation|judg(?:e)?ment|determination|verdict)\b|\bpass\s*/\s*fail\b|\bconformity\b", re.IGNORECASE)),
    ("origin", re.compile(r"\borigin\b|country\s+of\s+origin|原?产(?:地|国)|国别|来源地?|制造国|ال?منشأ|ال?مصدر|\borigine\b", re.IGNORECASE)),
    ("description", re.compile(r"\bdesc(?:ription)?\b|\bparticulars\b|\bgoods\b|\bproduct\b|\bcommodity\b|品名|货名|货品|商品名称|货物名称|描述|规格|البيان|الوصف|الصنف|البضاع[ةه]|d[ée]signation", re.IGNORECASE)),
    ("serial", re.compile(r"^\s*(?:no\.?|sr\.?\s*no\.?|s\s*/\s*n|item\s*no\.?|n[°o]\.?|#|序号|项号|编号|行号|م\.?)\s*$", re.IGNORECASE)),
)
_DISTINCT_QUALIFIER_RE = re.compile(r"毛|净|开票|到期|起|止|始|终|发|收|本币|外币|含税|不含税|税前|税后|美元|人民币|欧元|到样|抽样|生产|检[测验]|签发|报告|有效|gross|net|tare|issue|due|start|end|from|to|ship|order|tax|local|foreign|usd|eur|cny|kd|receipt|received|sample|sampling|inspection|test(?:ing|ed)?|production|delivery|expiry|report", re.IGNORECASE)
_CURRENCY_VALUE_RE = re.compile(r"(?:[$€£¥₹]|(?<![A-Za-z])(?:USD|EUR|GBP|CNY|RMB|JPY|KD|KWD|SAR|AED|QAR|BHD|OMR|CHF|CAD|AUD|HKD|SGD|INR|KRW|TRY|ZAR|EGP|JOD|MAD)(?![A-Za-z])|美元|欧元|英镑|日元|人民币|迪纳尔|第纳尔|里亚尔|迪拉姆|(?<=\d)\s*元(?![件年])|د\.?ك|ر\.?س|د\.?إ)", re.IGNORECASE)
_WEIGHT_UNIT_VALUE_RE = re.compile(r"(?<![A-Za-z])(?:kgs?|m\.?t\.?|tons?|tonnes?|lbs?)(?![A-Za-z])|公斤|千克|公吨|(?<!\S)吨|(?<=\d)\s*吨|طن|كجم|كيلو", re.IGNORECASE)
_PER_WEIGHT_RATE_RE = re.compile(r"(?:/|\bper\b|每)\s*(?:kgs?|m\.?t\.?|tons?|tonnes?|lbs?|公斤|千克|公吨|吨|طن|كجم)", re.IGNORECASE)
_NON_NUMERIC_CELL_OK_RE = re.compile(r"^(?:[-—–/._*]+|n/?a|none|nil|tbd|free|foc|f\.o\.c\.?|incl(?:uded)?|same|as\s+above|negotiable|无|略|免费|赠品|含|已含|同上|待定|面议|另议|不适用)$", re.IGNORECASE)
_TABLE_SUMMARY_CELL_RE = re.compile(r"^\s*(?:total|subtotal|grand\s*total|合计|总计|小计|总金额)\s*[:：]?\s*$", re.IGNORECASE)
_HEADER_FAMILY_DISPLAY: dict[str, tuple[str, str]] = {
    "qty": ("数量", "Quantity"), "unit": ("单位", "Unit"), "weight": ("重量", "Weight"),
    "unit_price": ("单价", "Unit Price"), "total": ("合计", "Total"), "date": ("日期", "Date"),
    "hs_code": ("海关编码", "HS Code"), "origin": ("产地", "Origin"), "description": ("品名", "Description"), "serial": ("序号", "No."),
    "test_item": ("检验项目", "Test Item"), "requirement": ("指标", "Requirement"),
    "test_result": ("检验结果", "Test Result"), "assessment": ("单项评定", "Assessment"),
}
_PAGE_BANDS: tuple[tuple[float, float, str, str], ...] = (
    (0.00, 0.20, "页头区域", "top header section"),
    (0.20, 0.40, "中上部区域（收件人/抬头明细）", "upper-middle section (consignee/recipient details)"),
    (0.40, 0.60, "中部区域", "middle section"),
    (0.60, 0.80, "中下部区域（汇总/说明段）", "lower-middle section (summary/totals)"),
    (0.80, 1.01, "页脚区域（联系地址/电话/传真）", "bottom footer section (address, telephone, fax)"),
)
_BLOCK_SEMANTIC_KEYS: frozenset[str] = frozenset({"civil_id", "phone", "fax", "po_box", "customer_id", "tax_no"})
_CONSIGNEE_BLOCK_RE = re.compile(
    r"\b(?:consignee|recipient|buyer|bill\s*to|ship\s*to|sold\s*to|customer|client|messrs)\b|^\s*to\s*[:：]|إلى\s*[:：]?|المشتري|المرسل\s*إليه|العميل|收件人|收货人|买方|客户|致\s*[:：]|destinataire|acheteur",
    re.IGNORECASE,
)
_DATE_TIME_STRIP_RE = re.compile(r"\b\d{1,4}[/-]\d{1,2}[/-]\d{1,4}\b|\b\d{1,2}:\d{2}(?::\d{2})?\b")
_LONG_DIGIT_RUN_RE = re.compile(r"\d{5,}")
_SUMMARY_KIND_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("weight", re.compile(r"(?:gross|net|total)\s*(?:weight|wt\.?)|الوزن\s*(?:الإجمالي|الصافي|الكلي)|إجمالي\s*الوزن|(?:毛|净|总)重量?", re.IGNORECASE)),
    ("qty", re.compile(r"total\s*(?:qty|quantity)|إجمالي\s*الكمي[ةه]|总数量", re.IGNORECASE)),
    ("amount", re.compile(r"(?:total|invoice|grand)\s*(?:amount|total)|إجمالي\s*المبلغ|总金额|发票金额|总计", re.IGNORECASE)),
)
_SUMMARY_ROW_LABEL_RE = re.compile(
    r"(?:gross|net|total)\s*(?:weight|wt|qty|quantity|amount)|الوزن\s*(?:الإجمالي|الصافي|الكلي)|إجمالي\s*(?:الوزن|الكمي[ةه]|المبلغ)|(?:毛|净|总)重量?|总数量|总金额|发票金额|总计",
    re.IGNORECASE,
)
_NON_SUMMARY_LABEL_KEYS: frozenset[str] = frozenset({"phone", "fax", "po_box", "civil_id", "reg_no", "invoice_no", "hs_code", "ref_no", "tax_no", "order_no"})
_EMPTY_FIELD_EXEMPT_LABEL_RE = re.compile(r"签[名宇字]|印[章素]|盖章|signature|signed|stamp|seal|توقيع|ختم", re.IGNORECASE)
_DANGLING_ORIGIN_TAIL_RE = re.compile(r"(?:原产地[为于是]|原产于|产地[为于是]|origin\s+(?:is|of))\s*$", re.IGNORECASE)


def _cell_header_family_positions(text: str) -> dict[str, int]:
    cleaned = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not cleaned:
        return {}
    no_up = _ORG_UNIT_STRIP_RE.sub(" ", _UNIT_PRICE_STRIP_RE.sub(" ", cleaned))
    no_tc = _TOTAL_COMPOUND_STRIP_RE.sub(" ", cleaned)
    pos: dict[str, int] = {}
    for k, pat in _LABEL_PATTERNS:
        if k in _CORE_HEADER_FAMILIES and (m := pat.search(no_tc if k == "total" else cleaned)):
            pos[k] = min(pos.get(k, m.start()), m.start())
    for k, pat in _EXTRA_HEADER_PATTERNS:
        target = no_up if k == "unit" else (no_tc if k == "total" else cleaned)
        if m := pat.search(target):
            pos[k] = min(pos.get(k, m.start()), m.start())
    return pos


def _cell_header_families(text: str) -> set[str]:
    return set(_cell_header_family_positions(text))


def _group_horizontal_rows(items: Sequence[OcrItem], img_h: int) -> list[list[OcrItem]]:
    rows: list[list[OcrItem]] = []
    for it in sorted(items, key=lambda x: ((x.box[1] + x.box[3]) * 0.5, x.box[0])):
        h = max(4.0, it.box[3] - it.box[1])
        if h > img_h * 0.08:
            continue
        yc = (it.box[1] + it.box[3]) * 0.5
        for row in reversed(rows[-6:]):
            ry0, ry1 = min(x.box[1] for x in row), max(x.box[3] for x in row)
            rh = max(4.0, ry1 - ry0)
            if max(h, rh) <= 2.2 * min(h, rh) and abs(yc - (ry0 + ry1) * 0.5) <= 0.75 * max(h, rh):
                row.append(it)
                break
        else:
            rows.append([it])
    return [sorted(row, key=lambda x: x.box[0]) for row in rows]


def _union_box(items: Sequence[OcrItem]) -> tuple[float, float, float, float] | None:
    return (min(x.box[0] for x in items), min(x.box[1] for x in items), max(x.box[2] for x in items), max(x.box[3] for x in items)) if items else None


def _is_header_cell(item: OcrItem, max_len: int = 32) -> bool:
    txt = item.text.strip()
    return bool(txt) and len(txt) <= max_len and not txt.endswith((":", "：")) and not item.numbers and not _extract_single_digit_tokens(txt)


def _header_cell_slots(cell: OcrItem) -> list[tuple[tuple[float, float, float, float], set[str], OcrItem]]:
    fam_pos = _cell_header_family_positions(cell.text)
    fams = set(fam_pos)
    if len(cell.parts) >= 2:
        non_empty = [(pb, pf) for pt, pb in cell.parts if (pf := _cell_header_families(pt))]
        if len(non_empty) >= 2 and len(set().union(*(pf for _, pf in non_empty))) >= 2:
            return [(pb, pf, cell) for pb, pf in non_empty]
    if len(fams) >= 2 and "/" not in cell.text:
        ordered = sorted(fam_pos, key=lambda f: (fam_pos[f], f))
        if _RTL_CHAR_RE.search(cell.text) and not re.search(r"[A-Za-z]", cell.text):
            ordered.reverse()
        x0, y0, x1, y1 = cell.box
        step = max(1.0, (x1 - x0) / float(len(ordered)))
        return [((x0 + i * step, y0, x0 + (i + 1) * step, y1), {f}, cell) for i, f in enumerate(ordered)]
    return [(cell.box, fams, cell)]


def _can_merge_header_slot(
    pbox: tuple[float, float, float, float], pf: set[str], sbox: tuple[float, float, float, float], sf: set[str], img_w: int
) -> bool:
    x_ov = min(sbox[2], pbox[2]) - max(sbox[0], pbox[0])
    y_ov = min(sbox[3], pbox[3]) - max(sbox[1], pbox[1])
    min_w = max(1.0, min(pbox[2] - pbox[0], sbox[2] - sbox[0]))
    min_h = max(1.0, min(pbox[3] - pbox[1], sbox[3] - sbox[1]))
    if y_ov >= 0.40 * min_h:
        return x_ov >= 0.50 * min_w
    if pf and sf and not (pf & sf):
        return x_ov >= 0.45 * min_w
    return x_ov >= 0.35 * min_w or abs((sbox[0] + sbox[2]) * 0.5 - (pbox[0] + pbox[2]) * 0.5) <= 0.02 * img_w


def _same_y_band(b1: tuple[float, float, float, float], b2: tuple[float, float, float, float]) -> bool:
    min_h = max(1.0, min(b1[3] - b1[1], b2[3] - b2[1]))
    return (min(b1[3], b2[3]) - max(b1[1], b2[1])) >= 0.40 * min_h


def _unpack_glued_body_parts(
    body: Sequence[OcrItem], slots: Sequence[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]], table_w: float, pad: float
) -> list[OcrItem]:
    """拆分被行合并按行距粘合的相邻表格单元（保留原始 OCR 子框）。"""
    out: list[OcrItem] = []
    for bi in body:
        if len(bi.parts) < 2:
            out.append(bi)
            continue
        chunks: list[list[tuple[str, tuple[float, float, float, float]]]] = [[bi.parts[0]]]
        for pt, pb in bi.parts[1:]:
            prev_t, prev_b = chunks[-1][-1]
            min_h = max(4.0, min(prev_b[3] - prev_b[1], pb[3] - pb[1]))
            p_si = next((si for si, s in enumerate(slots) if min(prev_b[2], s[0][2]) - max(prev_b[0], s[0][0]) >= -pad), -1)
            c_si = next((si for si, s in enumerate(slots) if min(pb[2], s[0][2]) - max(pb[0], s[0][0]) >= -pad), -1)
            prev_pure_num = bool(_extract_all_number_tokens(prev_t)) and not _norm_label_cmp(prev_t)
            cur_suffix = bool(_CURRENCY_VALUE_RE.search(f"1 {pt}") or _WEIGHT_UNIT_VALUE_RE.search(f"1 {pt}"))
            if (
                (pb[0] - prev_b[2]) >= 0.32 * min_h
                and not (prev_pure_num and cur_suffix)
                and (p_si != c_si or (p_si < 0 and abs((pb[0] + pb[2]) * 0.5 - (prev_b[0] + prev_b[2]) * 0.5) >= 0.045 * table_w))
            ):
                chunks.append([(pt, pb)])
            else:
                chunks[-1].append((pt, pb))
        if len(chunks) == 1:
            out.append(bi)
            continue
        for ch in chunks:
            ct = " ".join(t.strip() for t, _ in ch if t.strip())
            cb = (min(b[0] for _, b in ch), min(b[1] for _, b in ch), max(b[2] for _, b in ch), max(b[3] for _, b in ch))
            out.append(OcrItem(ct, cb, bi.rotation, _extract_number_tokens(ct), _detect_unit_kind(ct), parts=tuple(ch), origin=bi.origin))
    return out


def _analyze_table_body(
    slots: Sequence[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]], horiz_items: Sequence[OcrItem], img_w: int, img_h: int, *, unpack_glued: bool = True
) -> tuple[int, float, list[list[OcrItem]]]:
    """统计表头下方数据行在表头空隙中的未归列数，并按列槽返回非汇总正文单元格（不吞并紧邻未标头列）。"""
    hx0, hy0, hx1, hy1 = min(s[0][0] for s in slots), min(s[0][1] for s in slots), max(s[0][2] for s in slots), max(s[0][3] for s in slots)
    hh, table_w = max(10.0, hy1 - hy0), max(1.0, hx1 - hx0)
    hdr_boxes = [it.box for _, _, its in slots for it in its]
    max_y = hy1 + min(0.20 * img_h, max(7.0 * hh, 0.10 * img_h))
    raw_body = sorted(
        (it for it in horiz_items if it.box[1] >= hy1 - 0.25 * hh and (it.box[1] + it.box[3]) * 0.5 <= max_y and (it.box[2] - it.box[0]) <= 0.45 * table_w and hx0 - 0.14 * table_w <= it.box[0] and it.box[2] <= hx1 + 0.03 * img_w and all(_box_overlap_ratio(it.box, hb) < 0.30 for hb in hdr_boxes)),
        key=lambda it: ((it.box[1] + it.box[3]) * 0.5, it.box[0]),
    )
    body, last_y1 = [], hy1
    for row in _group_horizontal_rows(raw_body, img_h):
        ry0, ry1 = min(it.box[1] for it in row), max(it.box[3] for it in row)
        if body and ((ry0 - last_y1) > 3.0 * hh or any(_SUMMARY_ROW_LABEL_RE.search(it.text) or _TABLE_SUMMARY_CELL_RE.match(it.text) for it in row)):
            break
        body.extend(row)
        last_y1 = max(last_y1, ry1)
    slot_body: list[list[OcrItem]] = [[] for _ in slots]
    if not body:
        return 0, hy1 + hh, slot_body

    pad = 0.004 * img_w
    if unpack_glued:
        body = _unpack_glued_body_parts(body, slots, table_w, pad)
    slot_centers = [(s[0][0] + s[0][2]) * 0.5 for s in slots]
    assigned: set[int] = set()
    for idx, bi in enumerate(body):
        bx0, _, bx1, _ = bi.box
        if sum(1 for sc in slot_centers if bx0 <= sc <= bx1) >= 2:
            assigned.add(idx)
            continue
        bxc = (bx0 + bx1) * 0.5
        matches = [(min(bx1, s[0][2]) - max(bx0, s[0][0]), -abs(bxc - slot_centers[si]), si) for si, s in enumerate(slots) if min(bx1, s[0][2]) - max(bx0, s[0][0]) >= -pad]
        if matches:
            assigned.add(idx)
            slot_body[max(matches)[2]].append(bi)

    for _ in range(2):
        for idx, bi in enumerate(body):
            if idx in assigned:
                continue
            bx0, _, bx1, _ = bi.box
            bxc = (bx0 + bx1) * 0.5
            v_matches = [(min(bx1, ai.box[2]) - max(bx0, ai.box[0]), -abs(bxc - slot_centers[si]), si) for si, items_in_slot in enumerate(slot_body) for ai in items_in_slot if not _same_y_band(bi.box, ai.box) and (min(bx1, ai.box[2]) - max(bx0, ai.box[0])) >= -pad]
            if v_matches:
                assigned.add(idx)
                slot_body[max(v_matches)[2]].append(bi)

    # 相邻列槽中心线中点（Voronoi）归列：容忍窄表头下译文单元格轻微左右偏移，同时保留大空隙内的未标头列及其多行子项
    vor_bounds = [
        (
            (slot_centers[si - 1] + slot_centers[si]) * 0.5 if si > 0 else hx0 - 0.04 * table_w,
            (slot_centers[si] + slot_centers[si + 1]) * 0.5 if si + 1 < len(slots) else hx1 + 0.04 * table_w,
        )
        for si in range(len(slots))
    ]
    blocked_unheaded_boxes = [
        bi.box
        for idx, bi in enumerate(body)
        if idx not in assigned
        and (si := next((i for i, (lo, hi) in enumerate(vor_bounds) if lo <= (bi.box[0] + bi.box[2]) * 0.5 <= hi), -1)) >= 0
        and any(_same_y_band(bi.box, ai.box) for ai in slot_body[si])
    ]
    for idx, bi in enumerate(body):
        if idx in assigned:
            continue
        bx0, _, bx1, _ = bi.box
        if bx1 <= hx0 and "serial" not in slots[0][1] and bi.text.strip() in {"1", "01", "1."}:
            continue
        bxc = (bx0 + bx1) * 0.5
        si = next((i for i, (lo, hi) in enumerate(vor_bounds) if lo <= bxc <= hi), -1)
        if si < 0 or any(_same_y_band(bi.box, ai.box) for ai in slot_body[si]):
            continue
        if any(not _same_y_band(bi.box, ub) and (min(bx1, ub[2]) - max(bx0, ub[0])) >= -pad for ub in blocked_unheaded_boxes):
            continue
        sbox = slots[si][0]
        if bxc > sbox[2] and si + 1 < len(slots):
            side_gap, edge_dist = slots[si + 1][0][0] - sbox[2], max(0.0, bx0 - sbox[2])
        elif bxc < sbox[0] and si > 0:
            side_gap, edge_dist = sbox[0] - slots[si - 1][0][2], max(0.0, sbox[0] - bx1)
        else:
            side_gap, edge_dist = 0.0, 0.0
        has_row_disjoint_peer = edge_dist > 0.02 * table_w and any(
            (min(bi.box[3], ai.box[3]) - max(bi.box[1], ai.box[1])) >= -1.2 * hh
            and max(ai.box[0] - bx1, bx0 - ai.box[2]) > 0.02 * table_w
            for ai in slot_body[si]
        )
        sem_conflict = (
            (slots[si][1] == {"weight"} and _has_currency_value(bi.text))
            or (slots[si][1] == {"origin"} and _has_pure_weight_value(bi.text))
        )
        if has_row_disjoint_peer or sem_conflict or (side_gap >= 0.12 * table_w and (edge_dist > 0.03 * table_w or bool(slot_body[si]))):
            continue
        assigned.add(idx)
        slot_body[si].append(bi)

    for idx, bi in enumerate(body):
        if idx in assigned:
            continue
        bx0, _, bx1, _ = bi.box
        bxc = (bx0 + bx1) * 0.5
        v_matches = [(min(bx1, ai.box[2]) - max(bx0, ai.box[0]), -abs(bxc - slot_centers[si]), si) for si, items_in_slot in enumerate(slot_body) for ai in items_in_slot if not _same_y_band(bi.box, ai.box) and (min(bx1, ai.box[2]) - max(bx0, ai.box[0])) >= -pad]
        if v_matches:
            assigned.add(idx)
            slot_body[max(v_matches)[2]].append(bi)

    unassigned = sorted((body[i] for i in range(len(body)) if i not in assigned and (body[i].numbers or _extract_single_digit_tokens(body[i].text) or _norm_label_cmp(body[i].text))), key=lambda it: it.box[0])
    clusters: list[tuple[float, float, list[OcrItem]]] = []
    for bi in unassigned:
        merged_idx = next((ci for ci, (cx0, cx1, c_items) in enumerate(clusters) if (min(bi.box[2], cx1) - max(bi.box[0], cx0)) >= -pad or (not any(_same_y_band(bi.box, it.box) for it in c_items) and bi.box[0] <= cx1 + 0.012 * img_w and bi.box[2] >= cx0 - 0.012 * img_w)), -1)
        if merged_idx >= 0:
            cx0, cx1, c_items = clusters[merged_idx]
            clusters[merged_idx] = (min(cx0, bi.box[0]), max(cx1, bi.box[2]), [*c_items, bi])
        else:
            clusters.append((bi.box[0], bi.box[2], [bi]))

    extra_cols, prev_cxc = 0, -1e9
    gap_clusters: dict[int, list[tuple[float, float]]] = {}
    for cx0, cx1, c_items in clusters:
        cxc = (cx0 + cx1) * 0.5
        if cx1 <= hx0 and "serial" not in slots[0][1] and (hx0 - cx0) <= 0.14 * table_w:
            if any(it.text.strip() in {"1", "01", "1."} for it in c_items):
                extra_cols, prev_cxc = extra_cols + 1, cxc
            continue
        if cx0 < hx0 or cx1 > hx1:
            continue
        for si in range(len(slots) - 1):
            lbox, rbox = slots[si][0], slots[si + 1][0]
            if lbox[2] <= cxc <= rbox[0]:
                if (rbox[0] - lbox[2]) >= 0.045 * table_w and min(abs(cxc - slot_centers[si]), abs(cxc - slot_centers[si + 1])) >= 0.038 * table_w and abs(cxc - prev_cxc) >= 0.038 * table_w:
                    extra_cols, prev_cxc = extra_cols + 1, cxc
                    gap_clusters.setdefault(si, []).append((cx0, cx1))
                break

    # 水印整列完全遮挡补估：仅在已确认存在无表头数据列的大空隙内，若相邻两非品名列间留出 >=1.75 倍中位列距且 >=16% 表宽的纯空洞，补计 1 个被遮挡列
    if gap_clusters:
        slot_extents = [
            (min([slots[i][0][0], *(bi.box[0] for bi in slot_body[i])]), max([slots[i][0][2], *(bi.box[2] for bi in slot_body[i])]))
            for i in range(len(slots))
        ]
        all_cols = sorted(
            [
                *(
                    (ex0, ex1, bool(slots[i][1] & {"description", "test_item"}))
                    for i, (ex0, ex1) in enumerate(slot_extents)
                ),
                *((cx0, cx1, False) for cs in gap_clusters.values() for cx0, cx1 in cs),
            ],
            key=lambda c: (c[0] + c[1]) * 0.5,
        )
        pitches = sorted(
            ((all_cols[i + 1][0] + all_cols[i + 1][1]) - (all_cols[i][0] + all_cols[i][1])) * 0.5
            for i in range(len(all_cols) - 1)
            if not all_cols[i][2] and not all_cols[i + 1][2] and (all_cols[i + 1][0] - all_cols[i][1]) < 0.16 * table_w
        )
        med_pitch = pitches[len(pitches) // 2] if pitches else 0.11 * table_w
        for si, cs in gap_clusters.items():
            if (slots[si + 1][0][0] - slots[si][0][2]) < 0.25 * table_w:
                continue
            chain = [
                (slot_extents[si][0], slot_extents[si][1], bool(slots[si][1] & {"description", "test_item"})),
                *((cx0, cx1, False) for cx0, cx1 in sorted(cs, key=lambda c: c[0])),
                (slot_extents[si + 1][0], slot_extents[si + 1][1], bool(slots[si + 1][1] & {"description", "test_item"})),
            ]
            for j in range(len(chain) - 1):
                if chain[j][2]:
                    continue
                empty_gap = chain[j + 1][0] - chain[j][1]
                c_dist = ((chain[j + 1][0] + chain[j + 1][1]) - (chain[j][0] + chain[j][1])) * 0.5
                if empty_gap >= max(0.16 * table_w, 1.75 * med_pitch) and c_dist >= 2.2 * med_pitch:
                    # 空洞宽到可容纳多列（如「单位」「单价」两列同被水印遮挡）时按中位列距补计，最多 3 列
                    extra_cols += max(1, min(3, round(c_dist / med_pitch) - 1))
    return extra_cols, max(it.box[3] for it in body), slot_body


def _trim_stray_edge_slots(
    slots: list[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]], horiz_items: Sequence[OcrItem]
) -> list[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]]:
    """去掉表头行两端被同一 y 带误并入的表外单字杂讯（如侧栏竖排字识别出的「ま」）：无列族、不超过 2 个字且正下方没有任何正文，避免虚增列数掩盖缺列。"""
    while len(slots) >= 3:
        for edge in (len(slots) - 1, 0):
            (x0, _, x1, y1), sf, cells = slots[edge]
            hh = max(8.0, y1 - min(c.box[1] for c in cells))
            if not sf and len(_norm_label_cmp(" ".join(c.text for c in cells))) <= 2 and not any(
                it not in cells and y1 - 0.25 * hh <= it.box[1] <= y1 + 8.0 * hh and min(it.box[2], x1) - max(it.box[0], x0) > 0 for it in horiz_items
            ):
                slots = [s for i, s in enumerate(slots) if i != edge]
                break
        else:
            break
    return slots


def _extract_table_structures(
    all_items: Sequence[OcrItem], horiz_items: Sequence[OcrItem], img_w: int, img_h: int, *, unpack_glued: bool = True
) -> list[tuple[list[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]], set[str], float, int, int, float, float, list[list[OcrItem]]]]:
    """提取页面表格结构：(列槽列表, 列族集合, 归一化表头 y, 总列数, 补列数, 表头顶 y_norm, 表体底 y_norm, 各列正文格)。"""
    rec_wm = [it for it in all_items if it.is_watermark and it.rotation % 180 == 0 and (it.box[3] - it.box[1]) <= img_h * 0.045 and _is_header_cell(it, 48) and bool(_cell_header_families(it.text)) and not _WATERMARK_KEYWORD_RE.search(it.text)]
    cand_rows: list[tuple[float, float, list[OcrItem], bool, set[str]]] = []
    for row in _group_horizontal_rows([*horiz_items, *rec_wm], img_h):
        cells = [it for it in row if _is_header_cell(it, 48)]
        if len(cells) >= 2:
            has_nums = any(it.numbers or _extract_single_digit_tokens(it.text) for it in row)
            rfams = set().union(*(_cell_header_families(c.text) for c in cells))
            cand_rows.append((min(c.box[1] for c in cells), max(c.box[3] for c in cells), cells, has_nums, rfams))
    merged_bars: list[list[OcrItem]] = []
    i = 0
    while i < len(cand_rows):
        y0, y1, cells, has_nums, rfams = cand_rows[i]
        cur = list(cells)
        if not has_nums and i + 1 < len(cand_rows):
            ny0, ny1, ncells, nhas_nums, nfams = cand_rows[i + 1]
            has_num_between = any((it.numbers or _extract_single_digit_tokens(it.text)) and y1 < (it.box[1] + it.box[3]) * 0.5 < ny0 for it in horiz_items)
            if not nhas_nums and bool(nfams) and -0.35 * min(y1 - y0, ny1 - ny0) <= (ny0 - y1) <= 1.3 * max(y1 - y0, ny1 - ny0) and not has_num_between and ((rfams | nfams) & _CORE_HEADER_FAMILIES):
                cur.extend(ncells)
                i += 1
        merged_bars.append(cur)
        i += 1

    tables: list[tuple[list[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]], set[str], float, int, int, float, float, list[list[OcrItem]]]] = []
    for bar in merged_bars:
        slots: list[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]] = []
        for sbox, sf, scell in sorted((slot for c in bar for slot in _header_cell_slots(c)), key=lambda s: s[0][0]):
            if slots and _can_merge_header_slot(slots[-1][0], slots[-1][1], sbox, sf, img_w):
                pbox, pf, pcells = slots[-1]
                merged_fams = pf | sf
                if merged_fams == {"unit", "unit_price"} and len(pcells) == 1 and _cell_header_families(f"{pcells[0].text} {scell.text}") == {"unit_price"}:
                    merged_fams = {"unit_price"}
                slots[-1] = ((min(pbox[0], sbox[0]), min(pbox[1], sbox[1]), max(pbox[2], sbox[2]), max(pbox[3], sbox[3])), merged_fams, [*pcells, scell])
            else:
                slots.append((sbox, set(sf), [scell]))
        slots = _trim_stray_edge_slots(slots, horiz_items)
        if len(slots) < 2:
            continue
        fams = set().union(*(s[1] for s in slots))
        ny = sum((s[0][1] + s[0][3]) * 0.5 for s in slots) / (len(slots) * img_h)
        unheaded, body_y_max, slot_body = _analyze_table_body(slots, horiz_items, img_w, img_h, unpack_glued=unpack_glued)
        tables.append((slots, fams, ny, len(slots) + unheaded, unheaded, min(s[0][1] for s in slots) / img_h, body_y_max / img_h, slot_body))
    return tables


def _has_currency_value(text: str) -> bool:
    return bool(_extract_all_number_tokens(text)) and bool(_CURRENCY_VALUE_RE.search(text))


def _has_pure_weight_value(text: str) -> bool:
    return bool(_extract_all_number_tokens(text)) and bool(_WEIGHT_UNIT_VALUE_RE.search(text)) and not _CURRENCY_VALUE_RE.search(text) and not _PER_WEIGHT_RATE_RE.search(text)


def _find_duplicate_table_headers(
    sslots: Sequence[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]],
    dslots: Sequence[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]],
    s_cols: int,
    d_cols: int,
    missing_core: Sequence[str],
) -> list[tuple[str, str, list[OcrItem]]]:
    """检出译图表头中重复出现的列名或无区分修饰词的重复核心列族（如两列均为「数量」）。"""
    src_fam_counts: Counter[str] = Counter(f for _, sf, _ in sslots for f in sf)
    src_text_counts: Counter[str] = Counter(nt for _, _, cs in sslots if (nt := _norm_label_cmp(" ".join(c.text for c in cs))))
    src_max_repeat = max(src_text_counts.values(), default=1)
    by_text: dict[str, list[tuple[set[str], list[OcrItem]]]] = {}
    for _, df, cells in dslots:
        nt = _norm_label_cmp(" ".join(c.text for c in cells))
        if nt and (len(nt) >= 2 or df):
            by_text.setdefault(nt, []).append((df, cells))

    dups: list[tuple[str, str, list[OcrItem]]] = []
    seen_fams: set[str] = set()
    for nt, grp in by_text.items():
        if len(grp) < 2:
            continue
        grp_fams = set().union(*(df for df, _ in grp))
        grp_cells = [c for _, cs in grp for c in cs]
        if len(grp_fams) == 1:
            fam = next(iter(grp_fams))
            if src_fam_counts.get(fam, 0) < len(grp):
                zh, en = _HEADER_FAMILY_DISPLAY.get(fam, (grp_cells[0].text.strip(), nt))
                dups.append((zh, en, grp_cells))
                seen_fams.add(fam)
        elif not grp_fams and len(grp) > max(src_max_repeat, src_text_counts.get(nt, 0)) and (d_cols <= s_cols or bool(missing_core)):
            lbl = grp_cells[0].text.strip()
            dups.append((lbl, lbl, grp_cells))

    for fam in sorted(_CORE_HEADER_FAMILIES - seen_fams):
        f_slots = [cells for _, df, cells in dslots if df == {fam}]
        if len(f_slots) < 2 or len(f_slots) <= src_fam_counts.get(fam, 0):
            continue
        qual_sets = [{m.group(0).casefold() for m in _DISTINCT_QUALIFIER_RE.finditer(" ".join(c.text for c in cs))} for cs in f_slots]
        has_distinct_quals = all(qs for qs in qual_sets) and len({frozenset(qs) for qs in qual_sets}) == len(f_slots)
        if not has_distinct_quals and (d_cols < s_cols or bool(missing_core)):
            zh, en = _HEADER_FAMILY_DISPLAY.get(fam, (fam, fam))
            dups.append((zh, en, [c for cs in f_slots for c in cs]))
    return dups


def _find_misaligned_table_columns(
    sslots: Sequence[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]],
    s_slot_body: Sequence[Sequence[OcrItem]],
    sfams: set[str],
    dslots: Sequence[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]],
    d_slot_body: Sequence[Sequence[OcrItem]],
) -> list[tuple[str, str, list[OcrItem]]]:
    """检出译图表格列内容与表头语义明显矛盾的错列（如重量值落在产地列、产地文字落在单价/重量列、金额落在数量列）。"""
    src_fam_body: dict[str, list[OcrItem]] = {}
    for (_, sf, _), s_items in zip(sslots, s_slot_body, strict=True):
        if len(sf) == 1:
            src_fam_body.setdefault(next(iter(sf)), []).extend(s_items)
    weight_empty_neighbor = any(df2 == {"weight"} and not items2 for (_, df2, _), items2 in zip(dslots, d_slot_body, strict=True))

    mismatches: list[tuple[str, str, list[OcrItem]]] = []
    for (_, df, dcells), d_items in zip(dslots, d_slot_body, strict=True):
        if len(df) != 1 or not d_items:
            continue
        fam = next(iter(df))
        col_texts = [t for it in d_items if (t := (it.vertical_unit_text or it.text).strip())]
        if not col_texts:
            continue
        joined = " ".join(col_texts)
        has_digits = any(_extract_all_number_tokens(t) for t in col_texts)
        has_currency, has_weight = _has_currency_value(joined), _has_pure_weight_value(joined)
        has_real_text = any(len(_norm_label_cmp(t)) >= 2 and not _NON_NUMERIC_CELL_OK_RE.match(t) for t in col_texts)
        has_large_or_dec = any(len(_digits_only(tok)) >= 4 or "." in strict_num_key(tok) for t in col_texts for tok in _extract_number_tokens(t))
        s_items = src_fam_body.get(fam, [])
        s_joined = " ".join(it.vertical_unit_text or it.text for it in s_items)
        s_has_digits = any(_extract_all_number_tokens(it.text) for it in s_items)
        box_items = [*dcells, *d_items]
        if fam == "origin":
            if has_weight and not (s_joined and _has_pure_weight_value(s_joined)):
                mismatches.append(("「产地」列错印重量值", "Origin column contains weight value", box_items))
            elif has_currency and not (s_joined and _has_currency_value(s_joined)):
                mismatches.append(("「产地」列错印金额/价格", "Origin column contains currency/price value", box_items))
        elif fam == "qty" and has_currency and not (s_joined and _has_currency_value(s_joined)):
            mismatches.append(("「数量」列错印金额/价格", "Quantity column contains currency/price value", box_items))
        elif fam == "unit_price":
            if has_weight and not weight_empty_neighbor and not (s_joined and _has_pure_weight_value(s_joined)):
                mismatches.append(("「单价」列错印重量值", "Unit Price column contains weight value", box_items))
            elif not has_digits and has_real_text and s_has_digits:
                mismatches.append(("「单价」列错印非数字文字", "Unit Price column contains non-numeric text", box_items))
        elif fam == "weight":
            if has_currency and not (s_joined and _has_currency_value(s_joined)):
                mismatches.append(("「重量」列错印金额/价格", "Weight column contains currency/price value", box_items))
            elif not has_digits and has_real_text and s_has_digits:
                mismatches.append(("「重量」列错印非数字文字", "Weight column contains non-numeric text", box_items))
        elif fam == "total":
            if has_weight and "weight" in sfams and not (s_joined and _has_pure_weight_value(s_joined)):
                mismatches.append(("「合计」列错印重量值", "Total column contains weight value", box_items))
            elif not has_digits and has_real_text and s_has_digits:
                mismatches.append(("「合计」列错印非数字文字", "Total column contains non-numeric text", box_items))
        elif fam == "unit" and (has_currency or has_large_or_dec):
            s_has_large = bool(s_joined) and (_has_currency_value(s_joined) or any(len(_digits_only(tok)) >= 4 or "." in strict_num_key(tok) for tok in _extract_number_tokens(s_joined)))
            if not s_has_large:
                mismatches.append(("「单位」列错印数值/金额", "Unit column contains numeric/currency value", box_items))
    return mismatches


def _extract_identifying_num_keys(text: str, label_key: str = "") -> list[str]:
    cleaned = _DATE_TIME_STRIP_RE.sub(" ", normalize_for_numbers(text))
    found = [m for m in _LONG_DIGIT_RUN_RE.findall(cleaned) if set(m) != {"0"}]
    if not found and label_key in _BLOCK_SEMANTIC_KEYS:
        found = [m for m in _LONG_DIGIT_RUN_RE.findall(re.sub(r"(?<=\d)[\s-]+(?=\d)", "", cleaned)) if set(m) != {"0"}]
    return list(dict.fromkeys(found))


def _num_has_fuzzy_match(src_digits: str, dst_digit_pool: Sequence[str]) -> bool:
    for d in dst_digit_pool:
        if d == src_digits or (min(len(src_digits), len(d)) >= 4 and (src_digits in d or d in src_digits)) or number_pair_distance(src_digits, d) is not None or SequenceMatcher(None, src_digits, d).find_longest_match(0, len(src_digits), 0, len(d)).size >= max(5, min(len(src_digits), len(d)) - 2):
            return True
    return False


def _block_semantic_labels(item: OcrItem) -> set[str]:
    labels = {item.label_key} if item.label_key in _BLOCK_SEMANTIC_KEYS else set()
    labels |= {k for k, pat in _LABEL_PATTERNS if k in _BLOCK_SEMANTIC_KEYS and pat.search(item.text)}
    if _CONSIGNEE_BLOCK_RE.search(item.text):
        labels.add("consignee")
    return labels


def _summary_row_kind(text: str) -> str:
    return next((k for k, pat in _SUMMARY_KIND_RES if pat.search(text)), "")


def _has_non_summary_label(item: OcrItem) -> bool:
    if item.label_key in _NON_SUMMARY_LABEL_KEYS:
        return True
    return any(k in _NON_SUMMARY_LABEL_KEYS and pat.search(item.text) for k, pat in _LABEL_PATTERNS)


def _has_foreign_inline_label(text: str) -> bool:
    """金额前带非合计/金额类的行内标签（如「仅限：1,468.390 AED」「电话：+390」），说明该金额已不是原表底合计行。"""
    if ":" not in text and "：" not in text:
        return False
    lbl, val = _split_inline_label_and_value(text)
    return bool(lbl and val and _norm_label_cmp(lbl)) and not (_TABLE_SUMMARY_CELL_RE.match(lbl) or _summary_row_kind(lbl) or _SUMMARY_ROW_LABEL_RE.search(lbl))


def _find_missing_table_bottom_totals(
    sslots: Sequence[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]],
    sfams: set[str],
    s_top: float,
    s_bot: float,
    d_top: float,
    d_bot: float,
    src_horiz: Sequence[OcrItem],
    dst_horiz: Sequence[OcrItem],
    source_size: tuple[int, int],
    redrawn_size: tuple[int, int],
) -> list[LayoutIssue]:
    """检出表底合计行整行缺失（原文 total 列数据行与表底合计行重复出现同一金额小数，译图仅出现 1 次且无合计标签）。"""
    if "total" not in sfams:
        return []
    src_w, src_h = source_size
    _, dst_h = redrawn_size
    tot_slots = [sbox for sbox, sf, _ in sslots if "total" in sf]
    if not tot_slots:
        return []
    tx0, tx1 = min(b[0] for b in tot_slots), max(b[2] for b in tot_slots)
    col_decs: dict[str, list[tuple[float, str, OcrItem]]] = {}
    for it in src_horiz:
        ny = (it.box[1] + it.box[3]) * 0.5 / src_h
        if not (s_top + 0.01 <= ny <= s_bot + 0.08):
            continue
        if (min(it.box[2], tx1) - max(it.box[0], tx0)) < -0.04 * src_w:
            continue
        for tok in _item_raw_number_tokens(it):
            if "." in (tk := strict_num_key(tok)) and len(_digits_only(tk)) >= 3:
                col_decs.setdefault(tk, []).append((ny, tok, it))
    out: list[LayoutIssue] = []
    for tk, occs in col_decs.items():
        if len(occs) < 2 or max(o[0] for o in occs) - min(o[0] for o in occs) < 0.02:
            continue
        dst_nys = [
            (it.box[1] + it.box[3]) * 0.5 / dst_h
            for it in dst_horiz
            if not _has_non_summary_label(it)
            and not _has_foreign_inline_label(it.text)
            and d_top + 0.01 <= (it.box[1] + it.box[3]) * 0.5 / dst_h <= d_bot + 0.08
            and any(strict_num_key(t) == tk or _is_truncated_token_of(strict_num_key(t), tk) for t in _item_raw_number_tokens(it) if "." in strict_num_key(t))
        ]
        # 译图在同一范围内出现次数不少于原文（数据行 + 表底合计行 + 表下发票金额行）才算合计行仍在
        if len(dst_nys) >= max(2, len(occs)) and (max(dst_nys) - min(dst_nys)) >= 0.018:
            continue
        has_bot_lbl = any(
            # 合计标签须紧贴表体下沿（表下两三行处的「发票金额」不算表底合计行）
            d_top + 0.02 <= (it.box[1] + it.box[3]) * 0.5 / dst_h <= d_bot + 0.045
            and (bool(_TABLE_SUMMARY_CELL_RE.match(it.text)) or _summary_row_kind(it.text) == "amount")
            for it in dst_horiz
        )
        if not has_bot_lbl:
            _, sample_tok, bot_it = max(occs, key=lambda o: o[0])
            out.append(LayoutIssue("missing_summary_row", f"表格底部合计行（{sample_tok}）", f"译图缺少表格底部含 {sample_tok} 的合计行，建议单页重译", f"Restore the missing table-bottom Total row with {sample_tok} from the source page.", bot_it.box, _proportional_box(bot_it.box, source_size, redrawn_size), severe=False))
    return out


def _under_table_num_keys(text: str) -> list[str]:
    return [t for t in _extract_number_tokens(_DATE_TIME_STRIP_RE.sub(" ", text)) if len(_digits_only(t)) >= 4 and not _is_pure_zero_token(t)]


def _num_tok_match(a: str, b: str) -> bool:
    ka, kb = strict_num_key(a), strict_num_key(b)
    if ka == kb or _is_truncated_token_of(ka, kb) or _is_truncated_token_of(kb, ka) or number_pair_distance(a, b) is not None:
        return True
    # 阿拉伯文从右往左排的分数（1000/390）在译文里按从左往右写成 390/1000
    return "/" in ka and "/" in kb and sorted(ka.split("/")) == sorted(kb.split("/"))


def _find_missing_under_table_rows(
    sslots: Sequence[tuple[tuple[float, float, float, float], set[str], list[OcrItem]]],
    s_span: tuple[float, float],
    d_span: tuple[float, float],
    src_horiz: Sequence[OcrItem],
    dst_horiz: Sequence[OcrItem],
    source_size: tuple[int, int],
    redrawn_size: tuple[int, int],
    prior: Sequence[LayoutIssue],
) -> list[LayoutIssue]:
    """检出商业单据表格正下方汇总行（毛重、发票金额等）整行缺失：原文表下紧随各行里 >=4 位的数字，在译图表格及其下方出现次数少于原文即判该行缺失。"""
    (s_top, s_bot), (d_top, d_bot) = s_span, d_span
    if not any(sf & {"total", "unit_price", "weight"} for _, sf, _ in sslots):
        return []
    src_w, src_h = source_size
    dst_h = redrawn_size[1]

    def _ny(it: OcrItem, h: int) -> float:
        return (it.box[1] + it.box[3]) * 0.5 / h

    x0, x1 = min(s[0][0] for s in sslots) - 0.05 * src_w, max(s[0][2] for s in sslots) + 0.08 * src_w
    cands = [it for it in src_horiz if s_bot + 0.003 < _ny(it, src_h) <= s_bot + 0.15 and x0 <= (it.box[0] + it.box[2]) * 0.5 <= x1 and not _has_non_summary_label(it)]
    block: list[list[OcrItem]] = []
    last = s_bot
    for row in sorted(_group_horizontal_rows(cands, src_h), key=lambda r: min(_ny(it, src_h) for it in r)):
        if min(_ny(it, src_h) for it in row) - last > 0.045:
            break
        block.append(row)
        last = max(_ny(it, src_h) for it in row)
    if not block:
        return []
    shift = d_bot - s_bot
    src_pool = [t for it in src_horiz if s_top <= _ny(it, src_h) <= last + 0.005 and not _has_non_summary_label(it) for t in _under_table_num_keys(it.text)]
    dst_pool = [t for it in dst_horiz if d_top <= _ny(it, dst_h) <= last + shift + 0.10 and not _has_non_summary_label(it) for t in _under_table_num_keys(it.text)]
    flagged = {strict_num_key(t) for li in prior if li.kind == "missing_summary_row" for t in _extract_number_tokens(li.source_label)}
    rows_toks = [(row, list(dict.fromkeys(t for it in row for t in _under_table_num_keys(it.text)))) for row in block]
    deficit = {t: sum(_num_tok_match(t, s) for s in src_pool) - sum(_num_tok_match(t, d) for d in dst_pool) for _, toks in rows_toks for t in toks}
    missing: list[tuple[list[OcrItem], list[str]]] = []
    # 自下而上按缺口次数逐行认领：同一金额在合计行与发票金额行各出现一次、译图只少一次时只算一行缺失
    for row, toks in reversed(rows_toks):
        if toks and not any(strict_num_key(t) in flagged for t in toks) and all(deficit[t] > 0 for t in toks):
            for t in toks:
                deficit[t] -= 1
            # 显示该行最有辨识度的写法：原文同页出现最少的那个，识别截断（36.41）时换成同页更完整的写法（36.415）
            key = min(toks, key=lambda t: sum(_num_tok_match(t, s) for s in src_pool))
            missing.insert(0, (row, [max((s for s in src_pool if _num_tok_match(key, s)), key=len, default=key)]))
    if not missing:
        return []
    shown = "、".join(dict.fromkeys(t for _, ts in missing for t in ts[:1]))
    s_box = _union_box([it for row, _ in missing for it in row])
    return [LayoutIssue(
        "missing_summary_row",
        f"表格下方汇总行（{shown}）",
        f"译图表格下方缺少原文含 {shown} 的 {len(missing)} 行汇总行，建议单页重译",
        f"Restore the {len(missing)} missing line(s) below the table (with {shown}) from the source page, e.g. gross weight and invoice amount lines.",
        s_box,
        _proportional_box(s_box, source_size, redrawn_size) if s_box else None,
        severe=False,
    )]


def _top_left_row_count(items: Sequence[OcrItem], size: tuple[int, int], cap: float) -> int:
    """页头左上有几行字：两个字母或一个汉字起算，电话、编号行也算。"""
    w, h = size
    return len(_group_horizontal_rows([
        it for it in items
        if (it.box[1] + it.box[3]) * 0.5 / h < cap and (it.box[0] + it.box[2]) * 0.5 / w < 0.48 and it.box[0] / w < 0.40
        and re.search(r"[^\W\d_]{2}|[\u3400-\u9fff]", it.text)
    ], h))


def _find_missing_side_and_block_defects(
    src_horiz: Sequence[OcrItem],
    dst_horiz: Sequence[OcrItem],
    *,
    src_table_y_ranges: Sequence[tuple[float, float]],
    dst_all_nums: Sequence[str],
    flagged_region_spans: list[tuple[float, float, str]],
    source_size: tuple[int, int],
    redrawn_size: tuple[int, int],
) -> list[LayoutIssue]:
    """检出三类高置信局部结构缺失：表上左栏收件人/编号整块缺失、页头左上抬头缺失或重复副标题、底部空字段/缺国名。"""
    src_w, src_h = source_size
    dst_w, dst_h = redrawn_size
    src_norm = [it for it in src_horiz if (it.box[3] - it.box[1]) <= 0.08 * src_h]
    dst_norm = [it for it in dst_horiz if (it.box[3] - it.box[1]) <= 0.08 * dst_h]
    first_table_top = min((ty0 for ty0, _ in src_table_y_ranges), default=0.50)
    out: list[LayoutIssue] = []

    # A. 表上双栏区域左栏整块缺失（如收件人左栏「总部 + 统一国家号码 3916482057」整块留空，右栏仍在）
    above_src = [it for it in src_norm if 0.14 <= (it.box[1] + it.box[3]) * 0.5 / src_h < first_table_top - 0.01]
    side_checked_ys: list[float] = []
    for it in sorted(above_src, key=lambda x: ((x.box[1] + x.box[3]) * 0.5, x.box[0])):
        ny = (it.box[1] + it.box[3]) * 0.5 / src_h
        if any(abs(ny - py) <= 0.06 for py in side_checked_ys):
            continue
        if it.box[2] / src_w >= 0.48:
            continue
        id_keys = [k for k in _extract_identifying_num_keys(it.text, it.label_key) if len(k) >= 6]
        if not id_keys or any(_num_has_fuzzy_match(k, dst_all_nums) for k in id_keys):
            continue
        right_peers = [p for p in above_src if abs((p.box[1] + p.box[3]) * 0.5 / src_h - ny) <= 0.05 and p.box[0] >= it.box[2] + 0.08 * src_w]
        if not right_peers:
            continue
        split_x_norm = min(p.box[0] for p in right_peers) / src_w - 0.02
        left_block = [p for p in above_src if abs((p.box[1] + p.box[3]) * 0.5 / src_h - ny) <= 0.055 and (p.box[0] + p.box[2]) * 0.5 / src_w < split_x_norm]
        lb_y0 = min((p.box[1] + p.box[3]) * 0.5 / src_h for p in left_block)
        lb_y1 = max((p.box[1] + p.box[3]) * 0.5 / src_h for p in left_block)
        # 用右栏锚点（或同 y 带）对齐译图纵坐标，容忍轻微上下位移
        right_peer_keys = [k for p in right_peers for k in _extract_identifying_num_keys(p.text, p.label_key)]
        dst_right_anchors = [d for d in dst_norm if any(_num_has_fuzzy_match(k, _extract_identifying_num_keys(d.text, d.label_key)) for k in right_peer_keys)] if right_peer_keys else []
        y_shift = ((dst_right_anchors[0].box[1] + dst_right_anchors[0].box[3]) * 0.5 / dst_h - ny) if dst_right_anchors else 0.0
        if abs(y_shift) > 0.12:
            y_shift = 0.0
        dst_right_in_band = [d for d in dst_norm if (lb_y0 + y_shift - 0.04) <= (d.box[1] + d.box[3]) * 0.5 / dst_h <= (lb_y1 + y_shift + 0.04) and (d.box[0] + d.box[2]) * 0.5 / dst_w >= split_x_norm]
        dst_left_in_band = [d for d in dst_norm if (lb_y0 + y_shift - 0.035) <= (d.box[1] + d.box[3]) * 0.5 / dst_h <= (lb_y1 + y_shift + 0.035) and (d.box[0] + d.box[2]) * 0.5 / dst_w < split_x_norm]
        if dst_right_in_band and not dst_left_in_band:
            zh_band = "中上部区域（收件人/抬头明细）"
            mid_y = (lb_y0 + lb_y1) * 0.5
            if not any((s_lo - 0.05 <= mid_y <= s_hi + 0.05) and s_lbl == zh_band for s_lo, s_hi, s_lbl in flagged_region_spans):
                flagged_region_spans.append((lb_y0, lb_y1, zh_band))
                side_checked_ys.append(ny)
                s_box = _union_box(left_block)
                out.append(LayoutIssue("missing_page_region", f"中上部左栏区域（含 {id_keys[0]}）", "译图缺失收件人/抬头左栏区块，建议单页重译", f"Restore the missing left-column consignee/recipient block (including {id_keys[0]}) from the source page.", s_box, _proportional_box(s_box, source_size, redrawn_size) if s_box else None))

    # B. 页头左上抬头缺失或被重复副标题顶替（如公司名缺失、两行印出相同副标题）
    top_cap = min(0.15, first_table_top - 0.02)
    if top_cap >= 0.08:
        def _has_letter_text(s: str) -> bool:
            return len(_norm_label_cmp(s)) >= 4 and bool(re.search(r"[A-Za-z\u3400-\u9fff\u0600-\u06ff\u0400-\u04ff\u3040-\u30ff\uac00-\ud7af]", s))

        src_top_text = [it for it in src_norm if (it.box[1] + it.box[3]) * 0.5 / src_h < top_cap and _has_letter_text(it.text)]
        dst_top_text = [it for it in dst_norm if (it.box[1] + it.box[3]) * 0.5 / dst_h < top_cap + 0.02 and _has_letter_text(it.text)]
        src_top_dups = {
            _norm_label_cmp(a.text)
            for i, a in enumerate(src_top_text)
            for b in src_top_text[i + 1 :]
            if _norm_label_cmp(a.text) == _norm_label_cmp(b.text) and len(_norm_label_cmp(a.text)) >= 6
        }
        dup_pair: tuple[OcrItem, OcrItem] | None = None
        dst_top_sorted = sorted(dst_top_text, key=lambda x: x.box[1])
        for i, a in enumerate(dst_top_sorted):
            na = _norm_label_cmp(a.text)
            if len(na) < 6 or na in src_top_dups:
                continue
            for b in dst_top_sorted[i + 1 :]:
                if _norm_label_cmp(b.text) == na:
                    x_ov = min(a.box[2], b.box[2]) - max(a.box[0], b.box[0])
                    if x_ov >= 0.40 * min(max(1.0, a.box[2] - a.box[0]), max(1.0, b.box[2] - b.box[0])) and (b.box[1] - a.box[3]) <= 0.06 * dst_h:
                        dup_pair = (a, b)
                        break
            if dup_pair is not None:
                break
        if dup_pair is not None:
            src_tl = [it for it in src_top_text if (it.box[0] + it.box[2]) * 0.5 / src_w < 0.50]
            s_box = _union_box(src_tl) if src_tl else None
            d_box = _union_box(list(dup_pair))
            out.append(LayoutIssue("missing_page_region", "页头区域（抬头公司名/标题）", f"页头区域重复印出「{dup_pair[0].text.strip()[:20]}」，疑似缺失抬头标题，建议单页重译", "Restore the missing top-left letterhead/company name instead of duplicating the subtitle line.", s_box, d_box))
        else:
            src_tl = [it for it in src_top_text if (it.box[0] + it.box[2]) * 0.5 / src_w < 0.45 and it.box[2] / src_w <= 0.58 and not _extract_identifying_num_keys(it.text, it.label_key)]
            src_tr = [it for it in src_norm if (it.box[1] + it.box[3]) * 0.5 / src_h < top_cap + 0.05 and (it.box[0] + it.box[2]) * 0.5 / src_w >= 0.55]
            dst_tl = [it for it in dst_top_text if (it.box[0] + it.box[2]) * 0.5 / dst_w < 0.48 and it.box[0] / dst_w < 0.40]
            dst_same_cap = [it for it in dst_top_text if (it.box[1] + it.box[3]) * 0.5 / dst_h < top_cap]
            # 抬头行数变少（如公司名整行丢失、副标题顶到公司名位置）：原文左上 >=2 行文字，译图左上仍有字但行数更少
            # 译文比原文短（Tronçon → 管段），两边都按「有字的行」数，不然会凭空「少一行」
            s_tl_rows, d_tl_rows = _top_left_row_count(src_norm, source_size, top_cap), _top_left_row_count(dst_norm, redrawn_size, top_cap + 0.02)
            lost_line = len(_group_horizontal_rows(src_tl, src_h)) >= 2 and 0 < d_tl_rows < s_tl_rows
            if (
                src_tr
                and (
                    lost_line
                    or (
                        not dst_tl
                        and (len(src_tl) >= 2 or (len(src_tl) == 1 and len(re.sub(r"\s+", "", src_tl[0].text)) >= 14))
                        and len(dst_same_cap) <= len(src_top_text) - len(src_tl)
                    )
                )
                and not any(s_lo <= 0.10 <= s_hi for s_lo, s_hi, _ in flagged_region_spans)
            ):
                flagged_region_spans.append((0.0, top_cap, "页头区域"))
                s_box = _union_box(src_tl)
                summary = f"译图页头左上抬头少了一行（原文 {s_tl_rows} 行，译图 {d_tl_rows} 行），疑似缺失公司名，建议单页重译" if lost_line else "译图缺失页头左上角抬头区块，建议单页重译"
                out.append(LayoutIssue("missing_page_region", f"页头左上区域（原文 {len(src_tl)} 行抬头）", summary, "Restore the missing top-left letterhead/company block from the source page.", s_box, _proportional_box(s_box, source_size, redrawn_size) if s_box else None))

    # C. 底部/正文非签章字段内容留空或原产地证明缺国名
    for it in dst_norm:
        txt = it.text.strip()
        d_ny = (it.box[1] + it.box[3]) * 0.5 / dst_h
        ih = max(8.0, it.box[3] - it.box[1])
        it_yc = (it.box[1] + it.box[3]) * 0.5
        if txt.endswith((":", "：")) and len(txt) <= 20 and not _EMPTY_FIELD_EXEMPT_LABEL_RE.search(txt):
            has_right = any(o is not it and _same_y_band(it.box, o.box) and -0.01 * dst_w <= (o.box[0] - it.box[2]) <= 0.30 * dst_w for o in dst_norm)
            # 页脚的邮政信箱/电话/传真行是另一个字段，不能算作上方空字段的值
            has_below = any(o is not it and (o.box[1] + o.box[3]) * 0.5 > it_yc and (o.box[1] - it.box[3]) <= 2.8 * ih and (min(o.box[2], it.box[2] + 0.08 * dst_w) - max(o.box[0], it.box[0] - 0.18 * dst_w)) > 0 and not _has_non_summary_label(o) for o in dst_norm)
            if not has_right and not has_below:
                src_near = [s for s in src_norm if abs((s.box[1] + s.box[3]) * 0.5 / src_h - d_ny) <= 0.10 and (min(s.box[2] / src_w, it.box[2] / dst_w + 0.12) - max(s.box[0] / src_w, it.box[0] / dst_w - 0.18)) > 0]
                # 从右往左排的原文（阿拉伯文）标签在右侧：同高度附近有带值的原文冒号标签也算原文有内容
                src_lbl_val = [
                    (lb, v) for lb in src_norm
                    if abs((lb.box[1] + lb.box[3]) * 0.5 / src_h - d_ny) <= 0.05 and lb.text.strip().endswith((":", "：")) and len(lb.text.strip()) <= 24
                    for v in src_norm
                    if v is not lb and not v.text.strip().endswith((":", "：")) and (min(v.box[2], lb.box[2]) - max(v.box[0], lb.box[0])) > 0 and -0.5 * max(8.0, lb.box[3] - lb.box[1]) <= (v.box[1] - lb.box[3]) <= 1.5 * max(8.0, lb.box[3] - lb.box[1])
                ]
                if src_lbl_val:
                    src_near = [src_lbl_val[0][0], src_lbl_val[0][1]]
                if len(src_near) >= 2 and any((b.box[1] + b.box[3]) * 0.5 > (a.box[1] + a.box[3]) * 0.5 + 0.25 * max(8.0, a.box[3] - a.box[1]) for i, a in enumerate(src_near) for b in src_near[i + 1 :]):
                    s_box = _union_box(src_near[-2:])
                    out.append(LayoutIssue("missing_page_region", f"字段「{txt}」内容缺失", f"译图字段「{txt}」内容留空缺失，建议单页重译", f"Fill in the missing value for '{txt}' from the source page; do not leave the field blank.", s_box, it.box))
                    break
        elif _DANGLING_ORIGIN_TAIL_RE.search(txt):
            has_cont = any(
                o is not it
                and not o.text.strip().endswith((":", "："))
                and (
                    (_same_y_band(it.box, o.box) and -0.01 * dst_w <= (o.box[0] - it.box[2]) <= 0.20 * dst_w)
                    or (
                        (o.box[1] + o.box[3]) * 0.5 > it_yc
                        and (o.box[1] - it.box[3]) <= 1.4 * ih
                        and (min(o.box[2], it.box[2] + 0.12 * dst_w) - max(o.box[0], it.box[0] - 0.05 * dst_w)) > 0
                        and not any(
                            lbl is not it and lbl is not o and lbl.text.strip().endswith((":", "："))
                            and it_yc < (lbl.box[1] + lbl.box[3]) * 0.5 < (o.box[1] + o.box[3]) * 0.5
                            for lbl in dst_norm
                        )
                    )
                )
                for o in dst_norm
            )
            if not has_cont:
                src_near = [s for s in src_norm if abs((s.box[1] + s.box[3]) * 0.5 / src_h - d_ny) <= 0.08 and (min(s.box[2] / src_w, it.box[2] / dst_w + 0.15) - max(s.box[0] / src_w, it.box[0] / dst_w - 0.10)) > 0]
                if len(src_near) >= 2:
                    s_box = _union_box(src_near[:2])
                    out.append(LayoutIssue("missing_page_region", "原产地证明（缺失国名/产地）", "译图原产地声明缺少国名/产地内容，建议单页重译", "Restore the missing origin country/location after the origin certification statement from the source page.", s_box, it.box))
                    break

    # D. 页头以下表格外相邻两行印出完全相同的文字（如印章处原文阿拉伯文、英文两行公司名都译成同一行再印两遍）
    if (dup := _find_duplicated_body_line(src_norm, dst_norm, src_table_y_ranges, source_size, redrawn_size, min_ny=min(0.15, first_table_top - 0.02) + 0.02)) is not None:
        out.append(dup)
    return out


def _find_duplicated_body_line(
    src_norm: Sequence[OcrItem],
    dst_norm: Sequence[OcrItem],
    src_table_y_ranges: Sequence[tuple[float, float]],
    source_size: tuple[int, int],
    redrawn_size: tuple[int, int],
    *,
    min_ny: float,
) -> LayoutIssue | None:
    src_h, dst_h = source_size[1], redrawn_size[1]
    rows = _group_horizontal_rows(dst_norm, dst_h)
    cand = [
        it for row in rows if len(row) <= 2 for it in row
        if (it.box[1] + it.box[3]) * 0.5 / dst_h >= min_ny
        and len(_norm_label_cmp(it.text)) >= 8 and not _extract_all_number_tokens(it.text)
        and not any(ty0 - 0.01 <= (it.box[1] + it.box[3]) * 0.5 / dst_h <= ty1 + 0.01 for ty0, ty1 in src_table_y_ranges)
    ]
    src_dups = {_norm_label_cmp(a.text) for i, a in enumerate(src_norm) for b in src_norm[i + 1:] if _norm_label_cmp(a.text) == _norm_label_cmp(b.text)}
    for a in sorted(cand, key=lambda x: x.box[1]):
        na = _norm_label_cmp(a.text)
        ah = max(8.0, a.box[3] - a.box[1])
        for b in cand:
            if b is a or b.box[1] <= a.box[1] or _norm_label_cmp(b.text) != na or na in src_dups:
                continue
            x_ov = min(a.box[2], b.box[2]) - max(a.box[0], b.box[0])
            if x_ov >= 0.60 * min(a.box[2] - a.box[0], b.box[2] - b.box[0]) and (b.box[1] - a.box[3]) <= 1.2 * ah:
                ny = (a.box[1] + b.box[3]) * 0.5 / dst_h
                src_near = [s for s in src_norm if abs((s.box[1] + s.box[3]) * 0.5 / src_h - ny) <= 0.05]
                s_box = _union_box(src_near) if src_near else None
                txt = a.text.strip()[:24]
                return LayoutIssue("missing_page_region", f"重复行「{txt}」", f"译图相邻两行重复印出「{txt}」，原文此处两行内容不同，建议单页重译", f"Do not print '{txt}' twice; restore the two different source lines at this position.", s_box, _union_box([a, b]))
    return None


def check_layout_completeness(
    source_items: Sequence[OcrItem], redrawn_items: Sequence[OcrItem], *, source_size: tuple[int, int], redrawn_size: tuple[int, int]
) -> list[LayoutIssue]:
    """确定性版面结构完整度检测（零模型调用）：检出表格缺列、页面垂向条带/语义区块大段缺失与重要重复汇总行缺失。"""
    src_w, src_h = source_size
    dst_w, dst_h = redrawn_size
    if src_w <= 0 or src_h <= 0 or dst_w <= 0 or dst_h <= 0:
        return []
    src_horiz = [it for it in source_items if not it.is_watermark and it.rotation % 180 == 0 and it.text.strip()]
    dst_horiz = [it for it in redrawn_items if not it.is_watermark and it.rotation % 180 == 0 and it.text.strip()]
    if len(src_horiz) < 3:
        return []
    issues: list[LayoutIssue] = []

    # 1. 表格缺列、重复表头与列内容错位检测（含水印遮挡表头的数据行补列、双语两行表头归并、合并多列表头拆分）
    src_tables = _extract_table_structures(source_items, src_horiz, src_w, src_h, unpack_glued=True)
    dst_tables = _extract_table_structures(redrawn_items, dst_horiz, dst_w, dst_h, unpack_glued=False)
    src_table_y_ranges: list[tuple[float, float]] = []
    for sslots, sfams, sny, s_cols, s_unh, s_top, s_bot, s_slot_body in src_tables:
        if s_cols < 4 or len(sslots) < 3 or len(sfams & _CORE_HEADER_FAMILIES) < 2:
            continue
        src_table_y_ranges.append((s_top, s_bot))
        s_row_box = _union_box([it for _, _, its in sslots for it in its])
        near_dst = [t for t in dst_tables if abs(t[2] - sny) <= 0.35]
        if not near_dst:
            issues.append(LayoutIssue("missing_table_column", f"表格表头（原文 {s_cols} 列）", f"译图缺少整行表格表头（原文 {s_cols} 列），建议单页重译", f"Preserve the full {s_cols}-column table header and every column from the source page.", s_row_box, _proportional_box(s_row_box, source_size, redrawn_size) if s_row_box else None))
            continue
        dslots, dfams, _, d_cols, d_unh, d_top, d_bot, d_slot_body = max(near_dst, key=lambda t: (len(sfams & t[1]), t[3], -abs(t[2] - sny)))
        missing_core = sorted((sfams & _CORE_HEADER_FAMILIES) - dfams)
        missing_all = sorted(sfams - dfams)
        unclassified_d = sum(1 for _, df, _ in dslots if not df)
        d_row_box = _union_box([it for _, _, its in dslots for it in its])
        # 非核心列（如「序号」）整列消失：原文该列表头下有数据，译图少一列且无可顶替的未识别列
        lost_noncore = d_cols < s_cols and len(missing_all) > (unclassified_d + d_unh) and any(body for (_, sf, _), body in zip(sslots, s_slot_body, strict=True) if sf & set(missing_all))
        if (d_cols < s_cols and (missing_core or d_cols <= s_cols - 2 or (s_unh > 0 and d_unh == 0) or lost_noncore)) or (missing_core and len(missing_core) > (unclassified_d + d_unh)):
            shown = missing_core or missing_all
            zh_n = "、".join(_HEADER_FAMILY_DISPLAY.get(k, (k, k))[0] for k in shown)
            en_n = ", ".join(_HEADER_FAMILY_DISPLAY.get(k, (k, k))[1] for k in shown)
            s_box = _union_box([it for _, f, its in sslots if f & set(shown) for it in its]) or s_row_box
            if d_cols < s_cols:
                src_lbl = f"表格结构（原文 {s_cols} 列，含「{zh_n}」列）" if zh_n else f"表格结构（原文 {s_cols} 列）"
                summary = f"表格缺少「{zh_n}」列（原文 {s_cols} 列，译图仅 {d_cols} 列），建议单页重译" if zh_n else f"表格列数残缺（原文 {s_cols} 列，译图仅 {d_cols} 列），建议单页重译"
                fb = f"Preserve all {s_cols} table columns from the source page; restore the missing {en_n} column (currently only {d_cols} columns)." if en_n else f"Preserve all {s_cols} table columns from the source page (currently only {d_cols} columns)."
            else:
                src_lbl, summary, fb = f"表格结构（含「{zh_n}」列）", f"表格缺少「{zh_n}」列，建议单页重译", f"Restore the missing {en_n} column in the table from the source page."
            issues.append(LayoutIssue("missing_table_column", src_lbl, summary, fb, s_box, d_row_box))

        dups = _find_duplicate_table_headers(sslots, dslots, s_cols, d_cols, missing_core)
        if dups:
            dup_zh, dup_en = "、".join(dict.fromkeys(z for z, _, _ in dups)), ", ".join(dict.fromkeys(e for _, e, _ in dups))
            dup_box = _union_box([c for _, _, cs in dups for c in cs]) or d_row_box
            issues.append(LayoutIssue("duplicate_table_header", f"表格表头（重复「{dup_zh}」列）", f"表格表头重复出现「{dup_zh}」列，建议单页重译", f"Remove the duplicate '{dup_en}' table column header and restore all {s_cols} distinct columns from the source page.", s_row_box, dup_box))

        dst_tw = max(1.0, max(s[0][2] for s in dslots) - min(s[0][0] for s in dslots))
        split_merges = sum(
            1
            for di in range(len(dslots) - 1)
            if (dslots[di + 1][0][0] - dslots[di][0][2]) < min(0.015 * dst_tw, 1.2 * max(8.0, min(dslots[di][0][3] - dslots[di][0][1], dslots[di + 1][0][3] - dslots[di + 1][0][1])))
            and (
                not d_slot_body[di]
                or not d_slot_body[di + 1]
                or len(_cell_header_families(f"{' '.join(c.text for c in dslots[di][2])} {' '.join(c.text for c in dslots[di + 1][2])}")) == 1
            )
        )
        eff_d_hdr_cols = len(dslots) - split_merges
        if not dups and s_unh == 0 and any(s_slot_body) and eff_d_hdr_cols > s_cols:
            src_fam_cnt = Counter(f for _, sf, _ in sslots for f in sf)
            dst_fam_cnt = Counter(f for _, df, _ in dslots for f in df)
            extra_slots = (
                [cs for _, df, cs in dslots if not df or any(dst_fam_cnt[f] >= 2 and dst_fam_cnt[f] > src_fam_cnt.get(f, 0) for f in df)]
                or [cs for _, df, cs in dslots if any(dst_fam_cnt[f] > src_fam_cnt.get(f, 0) for f in df)]
                or [cs for _, _, cs in dslots]
            )
            extra_lbl = "、".join(dict.fromkeys(" ".join(c.text.strip() for c in cs) for cs in extra_slots[:2] if cs))
            extra_box = _union_box([c for cs in extra_slots for c in cs]) or d_row_box
            issues.append(LayoutIssue(
                "extra_table_column",
                f"表格结构（原文 {s_cols} 列）",
                f"表格多拆出「{extra_lbl}」列（原文 {s_cols} 列，译图 {eff_d_hdr_cols} 列），建议单页重译" if extra_lbl else f"表格多拆出额外列（原文 {s_cols} 列，译图 {eff_d_hdr_cols} 列），建议单页重译",
                f"Preserve the exact {s_cols}-column table structure from the source page; remove the extra split column '{extra_lbl}' (currently {eff_d_hdr_cols} columns)." if extra_lbl else f"Preserve the exact {s_cols}-column table structure from the source page (currently {eff_d_hdr_cols} columns).",
                s_row_box,
                extra_box,
            ))

        if mismatches := _find_misaligned_table_columns(sslots, s_slot_body, sfams, dslots, d_slot_body):
            zh_m, en_m = "；".join(dict.fromkeys(z for z, _, _ in mismatches[:3])), "; ".join(dict.fromkeys(e for _, e, _ in mismatches[:3]))
            mis_box = _union_box([it for _, _, its in mismatches for it in its]) or d_row_box
            issues.append(LayoutIssue("misaligned_table_column", "表格列内容错位", f"表格列内容与表头不符（{zh_m}），建议单页重译", f"Fix misaligned table columns ({en_m}) so every value sits directly under its matching column header.", s_row_box, mis_box))

        issues.extend(_find_missing_table_bottom_totals(sslots, sfams, s_top, s_bot, d_top, d_bot, src_horiz, dst_horiz, source_size, redrawn_size))
        issues.extend(_find_missing_under_table_rows(sslots, (s_top, s_bot), (d_top, d_bot), src_horiz, dst_horiz, source_size, redrawn_size, issues))

    # 2. 页面 5 等高垂向条带大段缺失检测
    flagged_bands: set[int] = set()
    flagged_region_spans: list[tuple[float, float, str]] = []
    d_all_long_keys = {strict_num_key(t) for it in dst_horiz for t in _item_raw_number_tokens(it) if len(_digits_only(t)) >= 4 or "." in strict_num_key(t)}
    for b_idx, (lo, hi, zh_band, en_band) in enumerate(_PAGE_BANDS):
        s_band = [it for it in src_horiz if lo <= (it.box[1] + it.box[3]) * 0.5 / src_h < hi]
        if len(s_band) < 2:
            continue
        s_long = {strict_num_key(t) for it in s_band for t in _item_raw_number_tokens(it) if len(_digits_only(t)) >= 4 or "." in strict_num_key(t)}
        if len(s_long) < 2 and sum(len(re.sub(r"\s+", "", it.text)) for it in s_band) < 20:
            continue
        d_band = [it for it in dst_horiz if lo <= (it.box[1] + it.box[3]) * 0.5 / dst_h < hi]
        if len(s_long) >= 2:
            missing_reg = (len(d_band) == 0 or len(d_band) < len(s_band) * 0.25) and (not (s_long & d_all_long_keys) or (len(d_band) == 0 and len(s_long - d_all_long_keys) >= 2))
        else:
            s_lo = min((it.box[1] + it.box[3]) * 0.5 / src_h for it in s_band)
            s_hi = max((it.box[1] + it.box[3]) * 0.5 / src_h for it in s_band)
            d_close = [it for it in dst_horiz if (s_lo - 0.08) <= (it.box[1] + it.box[3]) * 0.5 / dst_h <= (s_hi + 0.08)]
            missing_reg = len(d_band) == 0 and len(d_close) < len(s_band) * 0.25 and not (s_long & d_all_long_keys) and len(dst_horiz) <= len(src_horiz) - max(2, len(s_band) - 1)
        if missing_reg:
            flagged_bands.add(b_idx)
            flagged_region_spans.append((lo, hi, zh_band))
            s_box = _union_box(s_band)
            issues.append(LayoutIssue("missing_page_region", f"{zh_band}（原文 {len(s_band)} 处正文）", f"译图大段缺失{zh_band}，建议单页重译", f"Restore the missing {en_band} from the source page; do not omit any block, consignee details, or footer.", s_box, _proportional_box(s_box, source_size, redrawn_size) if s_box else None))

    # 2b. 细粒度空间/语义子区块缺失检测（收件人段被删且原位被侧栏顶替，或页脚联系栏落在 band 3 被印章/认证框掩盖）
    non_table_src = [it for it in src_horiz if not any(ty0 - 0.01 <= (it.box[1] + it.box[3]) * 0.5 / src_h <= ty1 + 0.01 for ty0, ty1 in src_table_y_ranges)]
    dst_all_nums = [k for it in dst_horiz for k in _extract_identifying_num_keys(it.text, it.label_key)]
    sub_clusters: list[list[tuple[float, OcrItem, list[str]]]] = []
    for it in sorted(non_table_src, key=lambda x: ((x.box[1] + x.box[3]) * 0.5, x.box[0])):
        if not (keys := _extract_identifying_num_keys(it.text, it.label_key)):
            continue
        ny = (it.box[1] + it.box[3]) * 0.5 / src_h
        if sub_clusters and not any(sub_clusters[-1][-1][0] < ty0 and ny > ty1 for ty0, ty1 in src_table_y_ranges) and (ny - sub_clusters[-1][-1][0]) <= 0.04 and (ny - sub_clusters[-1][0][0]) <= 0.12:
            sub_clusters[-1].append((ny, it, keys))
        else:
            sub_clusters.append([(ny, it, keys)])
    for cluster in sub_clusters:
        cluster_nums = list(dict.fromkeys(k for _, _, ks in cluster for k in ks))
        if len(cluster_nums) < 2 or len(cluster) < 2:
            continue
        missing_nums = [k for k in cluster_nums if not _num_has_fuzzy_match(k, dst_all_nums)]
        missing_entries = [e for e in cluster if all(k in missing_nums for k in e[2])]
        if len(missing_nums) < 2 or len(missing_entries) < 2:
            continue
        m_y0, m_y1, m_items = missing_entries[0][0], missing_entries[-1][0], [e[1] for e in missing_entries]
        m_labels = set().union(*(_block_semantic_labels(it) for it in m_items), *(_block_semantic_labels(adj) for adj in non_table_src if (m_y0 - 0.04) <= (adj.box[1] + adj.box[3]) * 0.5 / src_h <= (m_y1 + 0.04) and not _extract_identifying_num_keys(adj.text, adj.label_key)))
        dst_band_labels = set().union(*(_block_semantic_labels(it) for it in dst_horiz if (m_y0 - 0.18) <= (it.box[1] + it.box[3]) * 0.5 / dst_h <= (m_y1 + 0.18)), set())
        if m_labels:
            if (len(missing_nums) / float(len(cluster_nums))) < 0.60 or (m_labels & dst_band_labels):
                continue
        elif len(missing_nums) < len(cluster_nums) or sum(1 for it in dst_horiz if (m_y0 - 0.06) <= (it.box[1] + it.box[3]) * 0.5 / dst_h <= (m_y1 + 0.06)) >= len(missing_entries) * 0.5:
            continue
        mid_y = (m_y0 + m_y1) * 0.5
        if m_labels & {"consignee", "civil_id"} or ("phone" in m_labels and mid_y < 0.45):
            zh_band, en_band = "中上部区域（收件人/抬头明细）", "upper-middle section (consignee/recipient details)"
        elif m_labels & {"po_box", "fax"} or ("phone" in m_labels and mid_y >= 0.65):
            zh_band, en_band = "页脚区域（联系地址/电话/传真）", "bottom footer section (address, telephone, fax)"
        else:
            _, _, zh_band, en_band = _PAGE_BANDS[int(min(4, max(0, mid_y // 0.20)))]
        if any((s_lo - 0.05 <= mid_y <= s_hi + 0.05) and (s_lbl == zh_band or (s_lo <= mid_y <= s_hi)) for s_lo, s_hi, s_lbl in flagged_region_spans):
            continue
        flagged_region_spans.append((m_y0, m_y1, zh_band))
        s_box = _union_box(m_items)
        issues.append(LayoutIssue("missing_page_region", f"{zh_band}（原文 {len(m_items)} 处正文）", f"译图大段缺失{zh_band}，建议单页重译", f"Restore the missing {en_band} from the source page; do not omit any block, consignee details, or footer.", s_box, _proportional_box(s_box, source_size, redrawn_size) if s_box else None))

    issues.extend(_find_missing_side_and_block_defects(src_horiz, dst_horiz, src_table_y_ranges=src_table_y_ranges, dst_all_nums=dst_all_nums, flagged_region_spans=flagged_region_spans, source_size=source_size, redrawn_size=redrawn_size))

    # 3. 重要小数重复频次骤降检测（表内 + 表下毛重/总重汇总行）
    src_dec: dict[str, list[tuple[float, str, OcrItem]]] = {}
    dst_dec: dict[str, list[float]] = {}
    for it in src_horiz:
        ny = (it.box[1] + it.box[3]) * 0.5 / src_h
        for tok in _item_raw_number_tokens(it):
            if "." in (tk := strict_num_key(tok)) and len(_digits_only(tk)) >= 3:
                src_dec.setdefault(tk, []).append((ny, tok, it))
    for short_tk in list(src_dec):
        if len(src_dec[short_tk]) != 1:
            continue
        s_ny0, s_tok0, s_it0 = src_dec[short_tk][0]
        if not any(s_ny0 > ty1 for _, ty1 in src_table_y_ranges):
            continue
        for full_tk, f_occs in src_dec.items():
            if full_tk != short_tk and _is_truncated_token_of(short_tk, full_tk) and any((s_ny0 - fy) >= 0.04 for fy, _, _ in f_occs):
                f_occs.append((s_ny0, s_tok0, s_it0))
                break
    for it in dst_horiz:
        if _has_non_summary_label(it):
            continue
        ny = (it.box[1] + it.box[3]) * 0.5 / dst_h
        for tok in _item_raw_number_tokens(it):
            if "." in (tk := strict_num_key(tok)) and len(_digits_only(tk)) >= 3:
                dst_dec.setdefault(tk, []).append(ny)
    already_summary_toks = {strict_num_key(t) for li in issues if li.kind == "missing_summary_row" for t in _extract_number_tokens(li.source_label)}
    for tk, occs in src_dec.items():
        if tk in already_summary_toks or len(occs) < 2 or max(o[0] for o in occs) - min(o[0] for o in occs) < 0.04:
            continue
        sum_occs = [
            o for o in occs
            if _SUMMARY_ROW_LABEL_RE.search(o[2].text)
            or _SUMMARY_ROW_LABEL_RE.search(o[2].label_text)
            or any(x is not o[2] and abs((x.box[1] + x.box[3]) * 0.5 / src_h - o[0]) <= 0.025 and _SUMMARY_ROW_LABEL_RE.search(x.text) for x in src_horiz)
            or (any(o[0] > ty1 for _, ty1 in src_table_y_ranges) and any(x is not o[2] and 0.0 < (o[0] - (x.box[1] + x.box[3]) * 0.5 / src_h) <= 0.035 and _SUMMARY_ROW_LABEL_RE.search(x.text) for x in src_horiz))
        ]
        dst_nys = [
            ny
            for dtk, nys in dst_dec.items()
            if dtk == tk or _is_truncated_token_of(dtk, tk)
            for ny in nys
        ]
        if not sum_occs or (len(dst_nys) >= 2 and max(dst_nys) - min(dst_nys) >= 0.04):
            continue
        s_ny, sample_tok, s_it = max(sum_occs, key=lambda o: o[0])
        sample_disp = next((o[1] for o in occs if strict_num_key(o[1]) == tk), sample_tok)
        src_sum_kind = _summary_row_kind(s_it.text) or next(
            (k for x in src_horiz if x is not s_it and abs((x.box[1] + x.box[3]) * 0.5 / src_h - s_ny) <= 0.012 and (k := _summary_row_kind(x.text))),
            "",
        )
        if not src_sum_kind and s_it.label_text:
            above_is_other_sum = any(x is not s_it and 0.008 < (s_ny - (x.box[1] + x.box[3]) * 0.5 / src_h) <= 0.035 and _summary_row_kind(x.text) == _summary_row_kind(s_it.label_text) for x in src_horiz)
            if not above_is_other_sum:
                src_sum_kind = _summary_row_kind(s_it.label_text)
        has_matching_sum_lbl = any(
            abs((it.box[1] + it.box[3]) * 0.5 / dst_h - s_ny) <= 0.18
            and (
                _summary_row_kind(it.text) == src_sum_kind
                if src_sum_kind
                else (_summary_row_kind(it.text) in {"weight", "amount"} if any(s_ny > ty1 for _, ty1 in src_table_y_ranges) else bool(_SUMMARY_ROW_LABEL_RE.search(it.text)))
            )
            for it in dst_horiz
        )
        if int(min(4, max(0, s_ny // 0.20))) not in flagged_bands and not has_matching_sum_lbl:
            issues.append(LayoutIssue("missing_summary_row", f"汇总行（{sample_disp}）", f"译图疑似缺少含 {sample_disp} 的汇总行（毛重/总重），请核对", f"Restore the missing summary row (e.g. Gross Weight / Total with {sample_disp}) below the table.", s_it.box, _proportional_box(s_it.box, source_size, redrawn_size), severe=False))
    return issues


def has_layout_completeness_issues(
    ocr_rows: Sequence[dict[str, Any]], ocr_size: tuple[int, int], check_ctx: PageTextCheckContext | None, source_image_path: Path | str = ""
) -> bool:
    """用已缓存的重绘 OCR 框快速判定是否存在缺列/大段缺失/汇总行缺失（零额外 OCR）。"""
    if check_ctx is None or not ocr_rows:
        return False
    src_items, src_sz = _source_items_from_ctx(check_ctx, source_image_path)
    if not src_items:
        return False
    red_items = _build_items_from_ocr_rows(ocr_rows, ocr_size, approved_targets=list(getattr(check_ctx, "approved_targets", ()) or ()))
    return bool(check_layout_completeness(src_items, red_items, source_size=src_sz, redrawn_size=ocr_size))


def _translatable_text_stats(texts: Sequence[str]) -> tuple[str, int, int, int]:
    """提取可译文本并统计：(清洗后文本, CJK 单位数, 其他非拉丁字母数, 有效拉丁字母数)。"""
    cleaned = _GLUED_ALNUM_CODE_RE.sub(" ", _URL_EMAIL_STRIP_RE.sub(" ", " ".join(str(t or "") for t in texts)))
    cjk_units = 2 * len(_CJK_UNIT_RE.findall(cleaned))
    latin_units = sum(len(w) for w in _LATIN_WORD_TOKEN_RE.findall(cleaned) if len(w) >= 2 and not (w.isupper() and len(w) <= 3))
    other_non_latin = sum(1 for ch in _LATIN_WORD_TOKEN_RE.sub(" ", _CJK_UNIT_RE.sub(" ", cleaned)) if ch.isalpha())
    return cleaned, cjk_units, other_non_latin, latin_units


def _open_image_mode(image_or_path: Image.Image | Path | str | bytes | None, mode: str) -> Image.Image | None:
    if image_or_path is None:
        return None
    try:
        if isinstance(image_or_path, Image.Image):
            return image_or_path.convert(mode)
        src: Any = BytesIO(image_or_path) if isinstance(image_or_path, (bytes, bytearray)) else Path(image_or_path)
        if isinstance(src, Path) and not src.is_file():
            return None
        with Image.open(src) as im:
            return im.convert(mode)
    except Exception as exc:  # noqa: BLE001 - unreadable image skips pixel/seal check
        logger.debug(f"[PDF 像素检测] 读取 {mode} 图像失败：{exc!r}")
        return None


def _open_grayscale_image(image_or_path: Image.Image | Path | str | bytes | None) -> Image.Image | None:
    return _open_image_mode(image_or_path, "L")


def _compute_image_pixel_diff(
    source_image: Image.Image | Path | str | bytes | None, redrawn_image: Image.Image | Path | str | bytes | None,
    *, sample_edge: int = UNTRANSLATED_PIXEL_SAMPLE_EDGE,
) -> tuple[float, float | None] | None:
    """计算源图与译图缩放至同尺寸后的全图灰度平均差与前景墨迹区（<220）平均差（0–255 刻度）。"""
    src_gray, red_gray = _open_grayscale_image(source_image), _open_grayscale_image(redrawn_image)
    if src_gray is None or red_gray is None:
        return None
    sw, sh = src_gray.size
    if sw <= 0 or sh <= 0 or red_gray.size[0] <= 0 or red_gray.size[1] <= 0:
        return None
    scale = min(1.0, float(sample_edge) / float(max(sw, sh)))
    tw, th = max(1, round(sw * scale)), max(1, round(sh * scale))
    s_small, r_small = src_gray.resize((tw, th), Image.Resampling.BILINEAR), red_gray.resize((tw, th), Image.Resampling.BILINEAR)
    diff_im = ImageChops.difference(s_small, r_small)
    hist = diff_im.histogram()[:256]
    total_px = sum(hist)
    if total_px <= 0:
        return None
    whole_mad = sum(val * cnt for val, cnt in enumerate(hist)) / float(total_px)
    ink_vals = [dv for sv, rv, dv in zip(s_small.tobytes(), r_small.tobytes(), diff_im.tobytes(), strict=True) if sv < 220 or rv < 220]
    return whole_mad, (sum(ink_vals) / float(len(ink_vals)) if len(ink_vals) >= 32 else None)


def detect_untranslated_page(
    *, source_texts: Sequence[str], approved_targets: Sequence[str] = (), redrawn_texts: Sequence[str] | None = None,
    target_lang: str = "zh", source_lang: str = "",
    source_image: Image.Image | Path | str | bytes | None = None, redrawn_image: Image.Image | Path | str | bytes | None = None,
) -> UntranslatedPageIssue | None:
    """硬拦截「整页未翻译」：目标语言文字占比过低或译图与原图几乎相同；纯数字/纯图/同语种页免误报。"""
    target_code = base_lang(target_lang or "zh")
    if source_lang and base_lang(source_lang) == target_code:
        return None
    src_cleaned, src_cjk, src_other, src_latin = _translatable_text_stats(source_texts)
    src_total = src_cjk + src_other + src_latin
    if src_total < UNTRANSLATED_MIN_SOURCE_TRANSLATABLE_UNITS:
        return None

    target_pat = target_script_pattern(target_lang or "zh")
    target_re = re.compile(target_pat) if target_pat else None
    if approved_targets and target_re is not None:
        app_cleaned = _translatable_text_stats(approved_targets)[0]
        if not target_re.search(app_cleaned):
            s_cmp, a_cmp = re.sub(r"\s+", " ", src_cleaned).strip().casefold(), re.sub(r"\s+", " ", app_cleaned).strip().casefold()
            if s_cmp and a_cmp and SequenceMatcher(None, s_cmp, a_cmp).ratio() >= UNTRANSLATED_TEXT_SIMILARITY_FLOOR:
                return None

    has_dst_text = redrawn_texts is not None and any(str(t or "").strip() for t in redrawn_texts)
    dst_cleaned, dst_cjk, dst_other, dst_latin = _translatable_text_stats(redrawn_texts or ()) if has_dst_text else ("", 0, 0, 0)
    dst_total = dst_cjk + dst_other + dst_latin
    target_ratio: float | None = None
    low_target_ratio, ocr_confirms_translated = False, False

    if target_re is not None:
        t_weight = 2 if target_code in {"zh", "ja", "ko"} else 1
        src_target_units = len(target_re.findall(src_cleaned)) * t_weight
        src_foreign_units = max(0, src_total - src_target_units)
        if src_foreign_units < UNTRANSLATED_MIN_SOURCE_TRANSLATABLE_UNITS or (src_target_units / float(src_total)) >= UNTRANSLATED_SAME_LANG_SOURCE_RATIO:
            return None
        if has_dst_text:
            target_ratio = (len(target_re.findall(dst_cleaned)) * t_weight) / float(max(src_foreign_units, dst_total))
            low_target_ratio = target_ratio < UNTRANSLATED_TARGET_SCRIPT_RATIO_FLOOR
            ocr_confirms_translated = not low_target_ratio
    elif target_code in LATIN_TARGET_LANGS:
        src_non_latin = src_cjk + src_other
        if src_non_latin < src_total * 0.20:
            scores = latin_language_scores(src_cleaned)
            t_score, other_best = scores.get(target_code, 0), max((v for k, v in scores.items() if k != target_code), default=0)
            if classify_text_language(src_cleaned, target_lang) == TARGET or (t_score >= 2 and t_score >= other_best):
                return None
        if has_dst_text:
            if src_non_latin >= UNTRANSLATED_MIN_SOURCE_TRANSLATABLE_UNITS:
                target_ratio = dst_latin / float(max(src_non_latin, dst_total))
                low_target_ratio = target_ratio < UNTRANSLATED_TARGET_SCRIPT_RATIO_FLOOR
                ocr_confirms_translated = not low_target_ratio
            else:
                s_w, d_w = " ".join(_LATIN_WORD_TOKEN_RE.findall(src_cleaned.casefold())), " ".join(_LATIN_WORD_TOKEN_RE.findall(dst_cleaned.casefold()))
                sim = SequenceMatcher(None, s_w, d_w).ratio() if (len(s_w) >= 20 and len(d_w) >= 20) else 0.0
                low_target_ratio = sim >= UNTRANSLATED_TEXT_SIMILARITY_FLOOR and classify_text_language(dst_cleaned, target_lang) == FOREIGN
                ocr_confirms_translated = (sim < UNTRANSLATED_TEXT_SIMILARITY_FLOOR) or (classify_text_language(dst_cleaned, target_lang) == TARGET)
    else:
        return None

    pixel_mad: float | None = None
    near_identical = False
    if not ocr_confirms_translated and source_image is not None and redrawn_image is not None:
        if (pix := _compute_image_pixel_diff(source_image, redrawn_image)) is not None:
            pixel_mad = pix[0]
            near_identical = pix[0] <= UNTRANSLATED_PIXEL_MAD_THRESHOLD and (pix[1] is None or pix[1] <= UNTRANSLATED_INK_MAD_THRESHOLD)
    if not low_target_ratio and not near_identical:
        return None

    reason = "both" if (low_target_ratio and near_identical) else ("low_target_language_ratio" if low_target_ratio else "near_identical_pixels")
    parts: list[str] = []
    if low_target_ratio:
        parts.append(f"目标语言文字占比 {target_ratio:.1%}（低于 {UNTRANSLATED_TARGET_SCRIPT_RATIO_FLOOR:.0%}）" if target_ratio is not None else "译图正文几乎与原文一致且未译成目标语言")
    if near_identical and pixel_mad is not None:
        parts.append(f"译图与原图几乎相同（像素平均差 {pixel_mad:.1f}/255）")
    t_lbl = str(target_lang or "target language").strip()
    fb = (
        f"CRITICAL: The previous output was NOT translated into {t_lbl} (it kept the source language or copied the source image). "
        f"Translate ALL visible text on the page into {t_lbl} while preserving all original numbers, columns, and layout."
    )
    return UntranslatedPageIssue(reason, "，且".join(parts), fb, target_ratio, pixel_mad)


def _is_red_seal_crop(rgb_im: Image.Image, box: tuple[float, float, float, float]) -> bool:
    """判断裁剪框内是否为红色印章墨迹主导（豁免公章外圈环字，不豁免签发日期等受保护字段）。"""
    x0, y0, x1, y1 = _clamp_box(box, *rgb_im.size)
    crop = rgb_im.crop((int(x0), int(y0), max(int(x0) + 1, int(x1)), max(int(y0) + 1, int(y1))))
    if (area := crop.width * crop.height) > 40_000:
        scale = math.sqrt(40_000.0 / float(area))
        crop = crop.resize((max(1, round(crop.width * scale)), max(1, round(crop.height * scale))), Image.Resampling.NEAREST)
    raw = crop.tobytes()
    non_white = red_px = 0
    for i in range(0, len(raw), 3):
        r, g, b = raw[i], raw[i + 1], raw[i + 2]
        if r >= 230 and g >= 230 and b >= 230:
            continue
        non_white += 1
        if r >= 120 and (r - max(g, b)) >= 45:
            red_px += 1
    return red_px >= 12 and non_white > 0 and (red_px / float(non_white)) >= 0.35


def _is_exempt_seal_or_signature(
    item: OcrItem, all_items: Sequence[OcrItem], img_size: tuple[int, int], *,
    cjk_chars: int, is_date_field: bool, rgb_im: Image.Image | None,
) -> bool:
    """豁免印章外圈环字、页边骑缝章残字与手写签名；正文宽行与签发日期字段绝不豁免。"""
    if is_date_field:
        return False
    img_w, img_h = max(1, img_size[0]), max(1, img_size[1])
    x0, y0, x1, y1 = item.box
    bw, bh, xc, yc = max(1.0, x1 - x0), max(1.0, y1 - y0), (x0 + x1) * 0.5, (y0 + y1) * 0.5
    is_rot = (item.rotation % 180) != 0
    if not is_rot and bw >= 0.35 * img_w and cjk_chars >= 12:
        return False
    near_edge = xc <= 0.12 * img_w or xc >= 0.88 * img_w or x0 <= 0.05 * img_w or x1 >= 0.95 * img_w
    if near_edge and (is_rot or bh > bw * 1.15 or (cjk_chars <= 8 and bw <= 0.16 * img_w)):
        return True
    if (_SEAL_TEXT_RE.search(item.text) and cjk_chars <= 14) or (is_rot and cjk_chars <= 10) or (rgb_im is not None and cjk_chars <= 14 and _is_red_seal_crop(rgb_im, item.box)):
        return True
    if 0 < cjk_chars <= 4 and not _SENTENCE_PUNCT_RE.search(item.text):
        for other in all_items:
            if other is item or not _SIGNATURE_LABEL_RE.search(other.text):
                continue
            obh = max(8.0, other.box[3] - other.box[1])
            h_gap = min(abs(x0 - other.box[2]), abs(other.box[0] - x1), abs(xc - (other.box[0] + other.box[2]) * 0.5))
            if abs(yc - (other.box[1] + other.box[3]) * 0.5) <= max(bh, obh) * 1.6 and h_gap <= 0.22 * img_w:
                return True
        if yc >= 0.70 * img_h and bw <= 0.18 * img_w:
            return True
    return False


def detect_residual_source_blocks(
    redrawn_items: Sequence[OcrItem], *, img_size: tuple[int, int], target_lang: str = "zh",
    source_texts: Sequence[str] = (), approved_targets: Sequence[str] = (), source_lang: str = "",
    redrawn_image: Image.Image | Path | str | bytes | None = None,
) -> list[ReviewSpot]:
    """贴回后扫描拉丁目标语译图正文区局部源语言残留（不因 is_watermark 跳过正文行；豁免印章/骑缝章/签名，签发日期照查）。"""
    target_code = base_lang(target_lang or "zh")
    if (source_lang and base_lang(source_lang) == target_code) or target_code not in LATIN_TARGET_LANGS:
        return []
    if source_texts and not any(NON_LATIN_SCRIPT_RE.search(str(s or "")) for s in source_texts):
        return []
    approved_keys = {_norm_label_cmp(t) for t in approved_targets if _norm_label_cmp(t)}
    rgb_im = _open_image_mode(redrawn_image, "RGB")
    spots: list[ReviewSpot] = []
    for it in redrawn_items:
        text = str(it.text or "").strip()
        if not text or (it.is_watermark and (_WATERMARK_KEYWORD_RE.search(text) or ((it.rotation % 180) != 0 and len(re.sub(r"\s+", "", text)) <= 6))):
            continue
        nk = _norm_label_cmp(text)
        if _matches_approved_target(nk, approved_keys) and any(NON_LATIN_SCRIPT_RE.search(ak) for ak in approved_keys if nk in ak or ak in nk):
            continue
        if not is_residual_foreign_text(text, target_lang):
            continue
        cjk_runs = CJK_SPAN_RE.findall(text)
        cjk_chars, max_cjk = sum(len(r) for r in cjk_runs), max((len(r) for r in cjk_runs), default=0)
        spans = classify_residual_spans(text, target_lang=target_lang) if not is_residual_exempt_target(target_lang, text) else []
        has_sent = any(sp.category == CATEGORY_SENTENCE_BLOCK for sp in spans)
        has_date_u = any(sp.category == CATEGORY_CN_DATE_UNIT for sp in spans)
        is_date = bool(_RESIDUAL_DATE_FIELD_RE.search(text) or has_date_u)
        max_other = max((len(r) for r in _NON_LATIN_NON_CJK_RUN_RE.findall(text)), default=0)
        flagged = (is_date and (cjk_chars >= 2 or has_date_u)) or (has_sent and (max_cjk >= 4 or cjk_chars >= 5)) or max_other >= 4
        if flagged and not _is_exempt_seal_or_signature(it, redrawn_items, img_size, cjk_chars=cjk_chars, is_date_field=is_date, rgb_im=rgb_im):
            spots.append(ReviewSpot(RESIDUAL_SOURCE_REVIEW_SRC_TEXT, text[:40], RESIDUAL_SOURCE_REASON, it.box, RESIDUAL_SOURCE_SPOT_KIND, severity="error"))
    return spots


def has_residual_source_blocks(
    ocr_rows: Sequence[dict[str, Any]], ocr_size: tuple[int, int], check_ctx: PageTextCheckContext | None,
    *, target_lang: str = "zh", redrawn_image: Image.Image | Path | str | bytes | None = None,
) -> bool:
    """用已缓存的重绘 OCR 框快速判定是否存在正文局部源语言残留（零额外 OCR）。"""
    if check_ctx is None or not ocr_rows:
        return False
    red_items = _build_items_from_ocr_rows(ocr_rows, ocr_size, approved_targets=list(getattr(check_ctx, "approved_targets", ()) or ()))
    return bool(detect_residual_source_blocks(
        red_items, img_size=ocr_size, target_lang=target_lang,
        source_texts=list(getattr(check_ctx, "source_texts", ()) or ()),
        approved_targets=list(getattr(check_ctx, "approved_targets", ()) or ()),
        redrawn_image=redrawn_image,
    ))


def build_untranslated_patch_result(
    issue: UntranslatedPageIssue, *, pre_read_issues: Sequence[str] = (), page_number: int = 0,
    page_label: str = "", source_image_path: Path | str = "", output_path: Path | str = "",
    attempts: int = 1, applied: bool = True,
) -> OcrPatchResult:
    """为「整页未翻译」候选构造置顶红标复核结论与重试指令。"""
    top_spot = ReviewSpot(
        UNTRANSLATED_PAGE_REVIEW_SRC_TEXT, UNTRANSLATED_PAGE_REVIEW_TEXT, issue.detail or UNTRANSLATED_PAGE_REVIEW_TEXT,
        None, UNTRANSLATED_PAGE_SPOT_KIND, 0, "error", None, True,
    )
    numbered_spots, review_issues = _build_review_issues(
        [top_spot, *_pre_read_issue_spots(pre_read_issues)],
        source_items=(), redrawn_items=(), ops=(), source_size=(0, 0), dst_size=(0, 0),
    )
    page_review = build_page_review(
        source_page=page_number, label=page_label, src_image=source_image_path,
        dst_image=output_path, issues=review_issues, attempts=attempts,
    )
    msg = f"{UNTRANSLATED_PAGE_REVIEW_TEXT}（{issue.detail}）" if issue.detail else UNTRANSLATED_PAGE_REVIEW_TEXT
    return OcrPatchResult(
        applied=applied, recheck_passed=False, patched_image_path=str(output_path) if output_path else "",
        review_spots=numbered_spots, review_issues=review_issues, page_review=page_review,
        retry_feedback=issue.feedback, message=msg,
    )


def review_issue_score(issues: Sequence[dict[str, Any]]) -> tuple[int, int]:
    """按严重度计分：(红色 error 条数, 浅蓝 check 条数)，越小越好。"""
    red = sum(1 for item in issues if str(item.get("severity") or "error") == "error")
    return (red, len(issues) - red)


def candidate_rank_score(
    patch_res_or_spots: OcrPatchResult | Sequence[ReviewSpot] | None, issues: Sequence[dict[str, Any]] | None = None
) -> tuple[int, int, int, int, int]:
    """重绘选版五维分层打分（越小越好）：(整页未翻译标记, 严重结构缺陷数, 关键缺失权重, 红标数, 浅蓝核对数)。"""
    if isinstance(patch_res_or_spots, OcrPatchResult):
        spots: Sequence[ReviewSpot] = patch_res_or_spots.review_spots
        raw_issues = issues if issues is not None else (patch_res_or_spots.review_issues or (list(patch_res_or_spots.page_review.get("issues", ())) if patch_res_or_spots.page_review else []))
    else:
        spots, raw_issues = patch_res_or_spots or (), issues or ()
    red_cnt, check_cnt = review_issue_score(raw_issues) if raw_issues else (sum(1 for sp in spots if sp.severity != "cosmetic"), sum(1 for sp in spots if sp.severity == "cosmetic"))
    untranslated_flag, severe_cnt, crit_weight = 0, 0, 0
    if spots:
        for sp in spots:
            if sp.severity == "cosmetic":
                continue
            if sp.kind == UNTRANSLATED_PAGE_SPOT_KIND:
                untranslated_flag = 1
                crit_weight += 3
            elif sp.kind in _LAYOUT_SEVERE_KINDS or sp.kind in {"invented_sentence", RESIDUAL_SOURCE_SPOT_KIND}:
                severe_cnt += 1
                crit_weight += 3
            elif sp.kind in {"missing_number", "number"}:
                severe_cnt += 1 if sp.reason == _PATCH_FAILED_REASON else 0
                crit_weight += 3 if (len(_digits_only(sp.source_value)) >= 5 or "." in strict_num_key(sp.source_value)) else 1
            else:
                crit_weight += 3 if sp.kind in {"unit_mismatch", "missing_summary_row", "missing_unit_value", "date_mismatch"} else 1
    else:
        for item in raw_issues:
            if str(item.get("severity") or "error") != "error":
                continue
            stxt, dtxt = str(item.get("src_text") or ""), str(item.get("dst_text") or "")
            if stxt == UNTRANSLATED_PAGE_REVIEW_SRC_TEXT or UNTRANSLATED_PAGE_REVIEW_TEXT in dtxt:
                untranslated_flag = 1
                crit_weight += 3
            elif stxt in {"（原文无此句）", RESIDUAL_SOURCE_REVIEW_SRC_TEXT} or "建议单页重译" in dtxt or "残留未译" in dtxt:
                severe_cnt += 1
                crit_weight += 3
            else:
                crit_weight += 3 if (dtxt == "（缺失）" and (len(_digits_only(stxt)) >= 5 or "." in strict_num_key(stxt))) else 1
    return (untranslated_flag, severe_cnt, crit_weight, red_cnt, check_cnt)


def _infer_page_label(check_ctx: PageTextCheckContext | None, redrawn_items: Sequence[OcrItem] = ()) -> str:
    pool = [
        *(str(t) for t in (getattr(check_ctx, "approved_targets", ()) or ())[:12] if t),
        *(str(t) for t in (getattr(check_ctx, "source_texts", ()) or ())[:12] if t),
        *(it.text for it in redrawn_items[:12] if not it.is_watermark and it.text),
    ]
    for text in pool:
        for label, pattern in _PAGE_LABEL_PATTERNS:
            if pattern.search(text):
                return label
    return ""


def _round_bbox(box: Sequence[float], size: tuple[int, int]) -> list[float]:
    clamped = _clamp_box(box, size[0], size[1]) if (size[0] > 0 and size[1] > 0) else tuple(float(v) for v in box[:4])
    return [round(float(v), 1) for v in clamped]


def _is_valid_rect(box: tuple[float, float, float, float] | None) -> TypeGuard[tuple[float, float, float, float]]:
    return box is not None and box[2] > box[0] + 1.0 and box[3] > box[1] + 1.0


def _resolve_source_region(
    spot: ReviewSpot,
    *,
    source_items: Sequence[OcrItem],
    redrawn_items: Sequence[OcrItem],
    ops: Sequence[PatchOp],
    source_size: tuple[int, int],
    dst_size: tuple[int, int],
    translation_pairs: Sequence[tuple[str, str]] = (),
    recheck_num_keys: set[str] | None = None,
    coord_mapper: _CoordMapper | None = None,
) -> tuple[tuple[float, float, float, float] | None, bool, str]:
    """定位源图位置：已有 OCR 配对 src_uncertain=False；否则按同标签/同行/相近文字猜测（True）；无匹配则 None。"""
    if spot.kind in {"invented_sentence", "pre_read_issue", UNTRANSLATED_PAGE_SPOT_KIND}:
        return (None, True, "")
    if spot.kind == "oversized_patch":
        return (spot.src_box_px, False, "") if (_is_valid_rect(spot.src_box_px) and not spot.src_uncertain) else (None, True, "")
    src_items = [it for it in source_items if not it.is_watermark]
    red_items = [it for it in redrawn_items if not it.is_watermark]
    recheck_keys = recheck_num_keys or set()
    spot_box = spot.box_px if _is_valid_rect(spot.box_px) else None

    # A. 直接 OCR 配对
    if _is_valid_rect(spot.src_box_px) and not spot.src_uncertain:
        return (spot.src_box_px, False, "")
    for op in ops:
        if not _is_valid_rect(op.src_box):
            continue
        if (spot_box is not None and _box_overlap_ratio(spot_box, op.dst_box) >= 0.45) or (
            _extract_number_tokens(spot.source_value) and strict_num_key(spot.source_value) == strict_num_key(op.source_value)
            and _extract_number_tokens(spot.printed_value) and strict_num_key(spot.printed_value) == strict_num_key(op.printed_value)
        ):
            return (op.src_box, False, op.source_value)
    if spot.kind == "missing_number":
        for si in src_items:
            if _item_has_token(si, spot.source_value):
                return (_compute_value_box(si.text, si.box, si.parts, None, spot.source_value), False, si.text)
    elif spot.kind == "unit_mismatch":
        u_nums, wrong_u = _parse_unit_issue_target(spot.source_value)
        u_nums = u_nums or list(_extract_number_tokens(spot.printed_value))
        opp = "ton" if wrong_u == "kg" else ("kg" if wrong_u == "ton" else "")
        for req_opp in (True, False):
            for si in src_items:
                if (not req_opp or (opp and si.unit_kind == opp)) and any(_item_has_token(si, n) for n in u_nums):
                    return (si.value_box if si.label_text else si.box, False, si.text)
    elif spot.kind in {"extra_number", "unverified_number"}:
        if not spot.source_value.startswith("（原文"):
            for tok in _extract_number_tokens(spot.source_value):
                for si in src_items:
                    if _item_has_token(si, tok):
                        return (_compute_value_box(si.text, si.box, si.parts, None, tok), False, si.text)
        near = [
            (d, si, st) for si in src_items for st in si.numbers
            if strict_num_key(st) not in recheck_keys and (d := number_pair_distance(st, spot.printed_value)) is not None
        ]
        if near:
            _, si, st = min(near, key=lambda x: x[0])
            return (_compute_value_box(si.text, si.box, si.parts, None, st), False, si.text)

    if not src_items:
        return (None, True, "")

    # B. 无直接配对：同标签 / 同行 / 相近文字猜测（src_uncertain=True）
    dst_item: OcrItem | None = None
    if spot_box is not None and red_items:
        best_ov, best_ri = max(((_box_overlap_ratio(spot_box, ri.box), ri) for ri in red_items), key=lambda c: c[0])
        if best_ov >= 0.30:
            dst_item = best_ri

    sw, sh = source_size
    dw, dh = dst_size
    has_sz = sw > 0 and sh > 0 and dw > 0 and dh > 0
    rtl = any(bool(_RTL_CHAR_RE.search(si.text)) for si in src_items)
    if not has_sz or spot_box is None:
        dxc, dyc = 0.5, 0.5
    elif coord_mapper is not None:
        dxc, dyc = coord_mapper.dst_point_to_src_norm((spot_box[0] + spot_box[2]) * 0.5, (spot_box[1] + spot_box[3]) * 0.5)
    else:
        dxc, dyc = (spot_box[0] + spot_box[2]) * 0.5 / dw, (spot_box[1] + spot_box[3]) * 0.5 / dh

    def _dist(si: OcrItem) -> float:
        if not has_sz or spot_box is None:
            return 0.0
        sxc, syc = (si.box[0] + si.box[2]) * 0.5 / sw, (si.box[1] + si.box[3]) * 0.5 / sh
        return (min(abs(sxc - dxc), abs(1.0 - sxc - dxc)) if rtl else abs(sxc - dxc)) + abs(syc - dyc) * 1.5

    if dst_item is not None:
        dlk = dst_item.label_key or _canonical_label_key(_column_header_above(dst_item, red_items))
        lbl_cands = [
            si for si in src_items
            if (dlk and (si.label_key or _canonical_label_key(_column_header_above(si, src_items))) == dlk)
            or _labels_match(si, dst_item, translation_pairs)
        ]
        if lbl_cands:
            c = min(lbl_cands, key=lambda si: (0 if (si.numbers or _extract_single_digit_tokens(si.text)) else 1, _dist(si)))
            return (c.value_box if (c.numbers and c.label_text) else c.box, True, c.text)

    if has_sz and spot_box is not None and spot.kind != "invented_sentence":
        is_num = spot.kind in {"number", "missing_number", "extra_number", "unverified_number", "unit_mismatch"}
        row_cands = []
        for si in src_items:
            dy = abs((si.box[1] + si.box[3]) * 0.5 / sh - dyc)
            if dy > 0.045:
                continue
            sxc = (si.box[0] + si.box[2]) * 0.5 / sw
            dx = min(abs(sxc - dxc), abs(1.0 - sxc - dxc)) if rtl else abs(sxc - dxc)
            has_n = bool(si.numbers or _extract_single_digit_tokens(si.text))
            if dx <= (0.55 if (is_num and has_n) else 0.35):
                row_cands.append(((0 if (is_num and has_n) else 1, dx + dy * 2.0), si))
        if row_cands:
            c = min(row_cands, key=lambda p: p[0])[1]
            return (c.box, True, c.text)

    queries = [q for q in (dst_item.text if dst_item else "", "" if spot.printed_value.startswith("（") else spot.printed_value, "" if spot.source_value.startswith("（原文") else spot.source_value) if q]
    for q in queries:
        qn = _norm_label_cmp(q)
        if len(qn) >= 3:
            for ps, pd in translation_pairs:
                pns, pnd = _norm_label_cmp(ps), _norm_label_cmp(pd)
                if pns and pnd and (qn in pnd or pnd in qn or SequenceMatcher(None, qn, pnd).ratio() >= 0.65):
                    hit = next((si for si in src_items if (sn := _norm_label_cmp(si.text)) and (pns in sn or sn in pns or SequenceMatcher(None, pns, sn).ratio() >= 0.65)), None)
                    if hit is not None:
                        return (hit.box, True, hit.text)
    sim_cands = []
    for q in queries:
        qn, qd = _norm_label_cmp(q), _digits_only(q)
        for si in src_items:
            sn, sd = _norm_label_cmp(si.text), _digits_only(si.text)
            sim = max(
                SequenceMatcher(None, qn, sn).ratio() if (len(qn) >= 4 and len(sn) >= 4) else 0.0,
                SequenceMatcher(None, qd, sd).ratio() if (len(qd) >= 4 and len(sd) >= 4) else 0.0,
            )
            if sim >= 0.55:
                sim_cands.append((-sim, _dist(si), si))
    if sim_cands:
        c = min(sim_cands, key=lambda x: (x[0], x[1]))[2]
        return (c.box, True, c.text)
    return (None, True, "")


def _build_review_issues(
    spots: Sequence[ReviewSpot],
    *,
    source_items: Sequence[OcrItem],
    redrawn_items: Sequence[OcrItem],
    ops: Sequence[PatchOp],
    source_size: tuple[int, int],
    dst_size: tuple[int, int],
    translation_pairs: Sequence[tuple[str, str]] = (),
    recheck_num_keys: set[str] | None = None,
    coord_mapper: _CoordMapper | None = None,
) -> tuple[list[ReviewSpot], list[dict[str, Any]]]:
    numbered: list[ReviewSpot] = []
    issues: list[dict[str, Any]] = []
    for idx, sp in enumerate(spots, 1):
        sev_spot = "cosmetic" if sp.severity == "cosmetic" else "error"
        sbox, sunc, matched_src = _resolve_source_region(
            sp, source_items=source_items, redrawn_items=redrawn_items, ops=ops,
            source_size=source_size, dst_size=dst_size, translation_pairs=translation_pairs,
            recheck_num_keys=recheck_num_keys, coord_mapper=coord_mapper,
        )
        if _is_valid_rect(sp.box_px):
            dbox: tuple[float, float, float, float] | None = _clamp_box(sp.box_px, dst_size[0], dst_size[1]) if (dst_size[0] > 0 and dst_size[1] > 0) else sp.box_px
        elif sbox is not None and source_size[0] > 0 and source_size[1] > 0 and dst_size[0] > 0 and dst_size[1] > 0:
            if sp.kind == "missing_number":
                matched_src_it = next((si for si in source_items if not si.is_watermark and _item_has_token(si, sp.source_value)), None)
                dbox = _locate_missing_dst_box(
                    matched_src_it,
                    sbox,
                    redrawn_items=redrawn_items,
                    mapper=coord_mapper,
                    source_size=source_size,
                    dst_size=dst_size,
                    translation_pairs=translation_pairs,
                )
            else:
                dbox = coord_mapper.src_to_dst(sbox) if coord_mapper is not None else _proportional_box(sbox, source_size, dst_size)
        else:
            dbox = None
        src_bbox = _round_bbox(sbox, source_size) if sbox is not None else None
        sunc = True if src_bbox is None else bool(sunc)
        src_text = matched_src if (sp.source_value.startswith("（原文") and matched_src) else sp.source_value
        numbered.append(ReviewSpot(sp.source_value, sp.printed_value, sp.reason, dbox, sp.kind, idx, sev_spot, sbox, sunc))
        issues.append({
            "id": idx, "severity": "check" if sev_spot == "cosmetic" else "error",
            "src_bbox": src_bbox, "src_uncertain": sunc,
            "dst_bbox": _round_bbox(dbox, dst_size) if dbox is not None else (None if sp.kind in {"pre_read_issue", UNTRANSLATED_PAGE_SPOT_KIND} else [0.0, 0.0, 0.0, 0.0]),
            "src_text": str(src_text), "dst_text": str(sp.printed_value),
        })
    return numbered, issues


def build_page_review(
    *, source_page: int, label: str, src_image: Path | str, dst_image: Path | str,
    issues: Sequence[dict[str, Any]], attempts: int,
) -> dict[str, Any] | None:
    if not issues:
        return None
    return {
        "source_page": int(source_page), "label": str(label or ""),
        "src_image": str(src_image), "dst_image": str(dst_image),
        "issues": [dict(item) for item in issues], "attempts": max(1, int(attempts)),
    }


def _source_items_from_ctx(check_ctx: PageTextCheckContext | None, source_image_path: Path | str = "") -> tuple[list[OcrItem], tuple[int, int]]:
    src_boxes = list(getattr(check_ctx, "source_boxes", ()) or ()) if check_ctx is not None else []
    box_sz = getattr(check_ctx, "source_box_page_size", (0.0, 0.0)) if check_ctx is not None else (0.0, 0.0)
    if not (src_boxes and box_sz and box_sz[0] > 0 and box_sz[1] > 0):
        return [], (0, 0)
    img_sz = (int(round(box_sz[0])), int(round(box_sz[1])))
    if source_image_path and Path(source_image_path).is_file():
        with Image.open(source_image_path) as s_im:
            img_sz = s_im.size
    sx, sy = img_sz[0] / float(box_sz[0]), img_sz[1] / float(box_sz[1])
    rows = [
        {**sb, "display_box": (float(sb["display_box"][0]) * sx, float(sb["display_box"][1]) * sy, float(sb["display_box"][2]) * sx, float(sb["display_box"][3]) * sy)}
        for sb in src_boxes if _box_valid(sb.get("display_box"))
    ]
    return _build_items_from_ocr_rows(rows, img_sz), img_sz


def _has_unverified_ocr_numbers(
    ocr_rows: Sequence[dict[str, Any]], ocr_size: tuple[int, int], check_ctx: PageTextCheckContext | None, page_number: int = 0
) -> bool:
    if check_ctx is None or not ocr_rows:
        return False
    red_items = _build_items_from_ocr_rows(ocr_rows, ocr_size, approved_targets=list(getattr(check_ctx, "approved_targets", ()) or ()))
    src_items, src_img_size = _source_items_from_ctx(check_ctx)
    return bool(find_unverified_printed_numbers(
        source_texts=list(check_ctx.source_texts or ()), source_items=src_items,
        redrawn_items=red_items, img_size=ocr_size, page_number=page_number, source_size=src_img_size,
    ))


def mark_unverified_numbers_on_page(
    translated_image_path: Path | str,
    output_path: Path | str,
    *,
    ocr_rows: Sequence[dict[str, Any]],
    ocr_image_size: tuple[int, int],
    check_ctx: PageTextCheckContext | None,
    page_number: int = 0,
    source_image_path: Path | str = "",
    page_label: str = "",
    attempts: int = 1,
) -> OcrPatchResult:
    """对已缓存 OCR 结果的干净重绘页做「印出数字反查」（零额外 OCR、零改图、不在译图画任何框）。"""
    _ = output_path
    if check_ctx is None or not ocr_rows:
        return OcrPatchResult(applied=False, recheck_passed=True)
    red_path = Path(translated_image_path)
    if not red_path.is_file():
        return OcrPatchResult(applied=False, recheck_passed=True)

    with Image.open(red_path) as im:
        img_w, img_h = im.size
        sx = img_w / float(max(1, ocr_image_size[0]))
        sy = img_h / float(max(1, ocr_image_size[1]))
        scaled_rows: list[dict[str, Any]] = []
        for r in ocr_rows:
            b = r.get("display_box")
            if not _box_valid(b):
                continue
            scaled_rows.append(
                {
                    **r,
                    "display_box": (
                        float(b[0]) * sx,
                        float(b[1]) * sy,
                        float(b[2]) * sx,
                        float(b[3]) * sy,
                    ),
                }
            )
        redrawn_items = _build_items_from_ocr_rows(
            scaled_rows,
            (img_w, img_h),
            approved_targets=list(getattr(check_ctx, "approved_targets", ()) or ()),
        )
        source_items, src_img_size = _source_items_from_ctx(check_ctx, source_image_path)

        spots = find_unverified_printed_numbers(
            source_texts=list(check_ctx.source_texts or ()),
            source_items=source_items,
            redrawn_items=redrawn_items,
            img_size=(img_w, img_h),
            page_number=page_number,
            source_size=src_img_size,
        )
        pre_issues = _extract_pre_read_issues(check_ctx)
        if pre_issues:
            spots = [*_pre_read_issue_spots(pre_issues), *spots]
        spots = _dedupe_spots(spots)
        if not spots:
            return OcrPatchResult(applied=False, recheck_passed=True)

        numbered, review_issues = _build_review_issues(
            spots,
            source_items=source_items,
            redrawn_items=redrawn_items,
            ops=(),
            source_size=src_img_size,
            dst_size=(img_w, img_h),
            translation_pairs=list(getattr(check_ctx, "translation_pairs", ()) or ()),
        )
        page_review = build_page_review(
            source_page=page_number,
            label=page_label or _infer_page_label(check_ctx, redrawn_items),
            src_image=str(source_image_path or ""),
            dst_image=str(red_path),
            issues=review_issues,
            attempts=attempts,
        )

    bad_nums = list(dict.fromkeys(sp.printed_value for sp in numbered if sp.kind != "pre_read_issue"))[:6]
    retry_fb = f"Remove or correct numbers not found in the source page: {', '.join(bad_nums)}." if bad_nums else ""
    summary_pairs = "；".join(f"译图「{sp.printed_value}」" for sp in numbered[:4])
    if len(numbered) > 4:
        summary_pairs += f" 等共 {len(numbered)} 处"
    return OcrPatchResult(
        applied=True,
        recheck_passed=False,
        replaced_count=0,
        watermark_replaced_count=0,
        patched_image_path=str(red_path),
        review_spots=numbered,
        review_issues=review_issues,
        page_review=page_review,
        retry_feedback=retry_fb,
        message=f"译图发现 {len(numbered)} 处原文未找到的数字（{summary_pairs}），已记入复核清单，请核对数字",
    )


def replace_mismatched_regions_by_ocr(
    source_image_path: Path | str,
    redrawn_image_path: Path | str,
    output_path: Path | str,
    *,
    ocr_reader: Callable[..., list[dict]] | None,
    check_ctx: PageTextCheckContext | None,
    target_lang: str = "zh",
    document_context: str = "",
    page_number: int = 0,
    page_label: str = "",
    attempts: int = 1,
    dst_content_rect: tuple[float, float, float, float] | None = None,
) -> OcrPatchResult:
    """对重绘译图执行双图 OCR 定位贴回与二次 OCR 复检，输出干净译图与复核问题清单（不画标注框）。

    - 若二次 OCR 复检 0 条问题：`recheck_passed=True`、`review_spots=[]`、`page_review=None`；
    - 若仍有问题：保留干净译图原样输出，返回 `review_spots`、`review_issues` 与 `page_review`。
    """
    if ocr_reader is None:
        return OcrPatchResult(applied=False, recheck_passed=False, message="未安装本地文字识别组件，跳过局部定位替换")

    src_path = Path(source_image_path)
    red_path = Path(redrawn_image_path)
    out_path = Path(output_path)
    if not src_path.is_file() or not red_path.is_file():
        return OcrPatchResult(applied=False, recheck_passed=False, message="源页或译图文件缺失，跳过局部定位替换")

    from core.formats.pdf.ppocr_component_install import PACK_FOR_LANG

    available_packs = frozenset(getattr(ocr_reader, "packs", None) or ())
    target_code = str(target_lang or "zh").split("-")[0].casefold()
    t_pack = PACK_FOR_LANG.get(target_code)
    red_packs = (t_pack,) if t_pack and t_pack in available_packs else ()
    src_packs = tuple(sorted(available_packs))

    with Image.open(src_path) as s_im:
        source_im = s_im.convert("RGB")
    with Image.open(red_path) as r_im:
        redrawn_im = r_im.convert("RGB")

    # 1. 双图 OCR（源页同步融合预读文字层/视觉框，不遗漏 PDF 矢量竖栏与视觉确认框）
    extra_rows = list(getattr(check_ctx, "source_boxes", ()) or ()) if check_ctx is not None else []
    extra_page_size = getattr(check_ctx, "source_box_page_size", (0.0, 0.0)) if check_ctx is not None else (0.0, 0.0)
    approved_targets = list(getattr(check_ctx, "approved_targets", ()) or ()) if check_ctx is not None else []
    translation_pairs = list(getattr(check_ctx, "translation_pairs", ()) or ()) if check_ctx is not None else []

    printed_decimals: dict[str, str] = {}
    source_reader, drawn_reader = comma_page_readers(ocr_reader, check_ctx, printed_decimals)
    source_items = extract_ocr_items(
        source_im,
        source_reader,
        packs=src_packs,
        own="",
        extra_rows=extra_rows,
        extra_page_size=extra_page_size,
        approved_targets=(),
        also_default_digits=True,
    )
    src_has_watermark = _has_faint_watermark(source_im.convert("L"), source_items)
    redrawn_items = extract_ocr_items(
        redrawn_im,
        drawn_reader,
        packs=red_packs,
        own=red_packs[0] if red_packs else "",
        approved_targets=approved_targets,
        watermark_require_target_script=(target_code in {"zh", "ja", "ko"}),
        watermark_ink_hint=src_has_watermark,
        watermark_is_redrawn=True,
    )

    source_texts = list(check_ctx.source_texts) if (check_ctx is not None and check_ctx.source_texts) else []
    # 把直接从源图 OCR 新检出的更完整数字/单位补入核对基线；若源图默认数字 OCR 读出了更长完整串
    # （如 3916482057），同时替换掉预读里被语言包截断的短串（如 391648205），避免截断串被当成合法原值；
    # 同时绝不把纯零水印杂点（000）或已有小数的截断前缀（如 36.41 ⊂ 36.415）混入核对基线。
    existing_src_keys = {
        strict_num_key(t) for stxt in source_texts for t in _extract_number_tokens(stxt)
    }
    existing_src_joined = "\n".join(source_texts)
    for si in source_items:
        if si.is_watermark:
            continue
        for tok in si.numbers:
            td = _digits_only(tok)
            if len(td) >= 6:
                for idx, stxt in enumerate(source_texts):
                    sd = _digits_only(stxt)
                    if sd and len(sd) >= 5 and sd != td and (sd in td) and (len(td) - len(sd)) <= 2 and stxt.strip().isdigit():
                        source_texts[idx] = tok
                        existing_src_joined = "\n".join(source_texts)
                        existing_src_keys.add(strict_num_key(tok))
        novel_nums = [
            t for t in si.numbers
            if strict_num_key(t) not in existing_src_keys
            and not _is_pure_zero_token(t)
            and not any(_is_truncated_token_of(t, ek) for ek in existing_src_keys if "." in ek or len(_digits_only(t)) >= 4)
            and not (
                si.origin not in {"native", "model_read"}
                and _is_adjacent_space_split_in_text(t, existing_src_joined)
            )
        ]
        src_line_txt = si.vertical_unit_text or si.text
        if novel_nums:
            source_texts.append(src_line_txt)
            existing_src_joined = f"{existing_src_joined}\n{src_line_txt}"
            for t in novel_nums:
                existing_src_keys.add(strict_num_key(t))
        elif si.unit_kind and src_line_txt not in existing_src_joined:
            source_texts.append(src_line_txt)
            existing_src_joined = f"{existing_src_joined}\n{src_line_txt}"

    pre_read_issues = _extract_pre_read_issues(check_ctx)
    unlisted_prose_count = int(getattr(check_ctx, "unlisted_prose_count", 0) or 0) if check_ctx is not None else 0
    redrawn_logical = _build_logical_sentence_lines(redrawn_items, redrawn_im.size[0])
    redrawn_lines = [it.vertical_unit_text or it.text for it in redrawn_items if not it.is_watermark]

    # 1b. 整页未翻译硬拦截：目标语文字占比过低或译图与原图几乎相同 -> 跳过无效贴回，置顶红标并要求重绘
    untrans_src = list(dict.fromkeys([*source_texts, *(it.text for it in source_items if not it.is_watermark and it.text.strip())]))
    if (untrans_issue := detect_untranslated_page(
        source_texts=untrans_src, approved_targets=approved_targets, redrawn_texts=redrawn_lines,
        target_lang=target_lang, source_image=source_im, redrawn_image=redrawn_im,
    )) is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        redrawn_im.save(out_path, format="PNG")
        return replace(build_untranslated_patch_result(
            untrans_issue, pre_read_issues=pre_read_issues, page_number=page_number,
            page_label=page_label or _infer_page_label(check_ctx, source_items),
            source_image_path=src_path, output_path=out_path, attempts=attempts, applied=True,
        ), drawing_read=bool(redrawn_lines))

    initial_verdict = verify_redrawn_page(
        source_texts=source_texts,
        approved_targets=approved_targets,
        output_texts=redrawn_lines,
        document_context=document_context,
        unlisted_prose_count=unlisted_prose_count,
        pre_read_issues=pre_read_issues,
        has_ocr_source=bool(getattr(check_ctx, "has_ocr_source", False)) if check_ctx is not None else True,
        source_boxes=extra_rows,
    )
    if redrawn_logical:
        initial_logical_invented = check_page_invented_sentences(
            source_texts,
            approved_targets,
            (),
            logical_lines=[ltxt for ltxt, _ in redrawn_logical],
            document_context=document_context,
            unlisted_prose_count=unlisted_prose_count,
        )
        extra_init_inv = [s for s in initial_logical_invented if s not in initial_verdict.invented_sentences]
        if extra_init_inv:
            initial_verdict = replace(
                initial_verdict,
                invented_sentences=[*initial_verdict.invented_sentences, *extra_init_inv],
            )

    # 2. 按内容与标签配对差异；比例兜底路径按补白/缩放换算坐标，超大区域拒绝贴回并留复核页
    scaled_extra_body_boxes: list[tuple[float, float, float, float]] = []
    if extra_rows and extra_page_size and extra_page_size[0] > 0 and extra_page_size[1] > 0:
        esx = source_im.size[0] / float(extra_page_size[0])
        esy = source_im.size[1] / float(extra_page_size[1])
        for er in extra_rows:
            etxt = str(er.get("source_text") or "").strip()
            ebox = er.get("display_box")
            if not etxt or not _box_valid(ebox) or int(er.get("display_rotation") or 0) % 180 != 0 or _WATERMARK_KEYWORD_RE.search(etxt):
                continue
            scaled_extra_body_boxes.append(
                _clamp_box(
                    (float(ebox[0]) * esx, float(ebox[1]) * esy, float(ebox[2]) * esx, float(ebox[3]) * esy),
                    source_im.size[0],
                    source_im.size[1],
                )
            )
    coord_mapper = _build_coord_mapper(source_items, redrawn_items, source_im.size, redrawn_im.size, dst_content_rect)
    ops, planned_unfixed = plan_ocr_replacements(
        source_items,
        redrawn_items,
        source_image=source_im,
        redrawn_image=redrawn_im,
        verdict=initial_verdict,
        translation_pairs=translation_pairs,
        dst_content_rect=dst_content_rect,
        src_has_watermark=src_has_watermark,
        extra_source_boxes=scaled_extra_body_boxes,
    )

    refused = [op for op in ops if op.kind in {"number", "unit"}
               and carries_wording(source_items, op.src_box, redrawn_items, op.dst_box)]
    ops = [op for op in ops if op not in refused]

    # 3. 裁剪、缩放并柔化边缘贴回（先贴水印再贴数字/单位/缺失值，避免水印贴片盖掉刚修好的数字）
    ordered_ops = sorted(ops, key=lambda item: 0 if item.kind == "watermark" else 1)
    patched_im = redrawn_im.copy()
    replaced_details: list[str] = []
    wm_count = 0
    for op in ordered_ops:
        paste_crop_soft_edge(patched_im, source_im, op)
        if op.kind == "watermark":
            wm_count += 1
        replaced_details.append(f"{op.kind}:{op.source_value}->{op.printed_value}")

    # 4. 替换后二次 OCR 复检（兼顾源语言包以便识别贴回的原文单位如 طن）
    recheck_packs = tuple(sorted(set(red_packs) | set(src_packs))) if ops else red_packs
    recheck_items = extract_ocr_items(
        patched_im,
        drawn_reader,
        packs=recheck_packs,
        own=red_packs[0] if red_packs else "",
        approved_targets=approved_targets,
        also_default_digits=bool(recheck_packs),
        watermark_require_target_script=(target_code in {"zh", "ja", "ko"}),
        watermark_ink_hint=src_has_watermark,
        watermark_is_redrawn=True,
    )
    recheck_raw_rows = [
        {"source_text": it.vertical_unit_text or it.text, "display_box": list(it.box), "display_rotation": it.rotation}
        for it in recheck_items
        if not it.is_watermark
    ]
    remember_output(check_ctx, patched_im, rows_as_printed(recheck_raw_rows, printed_decimals))
    recheck_logical = _build_logical_sentence_lines(recheck_items, patched_im.size[0])
    recheck_lines = merge_ocr_rows_to_lines(recheck_raw_rows)
    recheck_verdict = verify_redrawn_page(
        source_texts=source_texts,
        approved_targets=approved_targets,
        output_texts=recheck_lines,
        document_context=document_context,
        unlisted_prose_count=unlisted_prose_count,
        pre_read_issues=pre_read_issues,
        has_ocr_source=bool(getattr(check_ctx, "has_ocr_source", False)) if check_ctx is not None else True,
        source_boxes=extra_rows,
    )
    recheck_logical_extra_invented: list[str] = []
    if recheck_logical:
        recheck_logical_extra_invented = [
            s
            for s in check_page_invented_sentences(
                source_texts,
                approved_targets,
                (),
                logical_lines=[ltxt for ltxt, _ in recheck_logical],
                document_context=document_context,
                unlisted_prose_count=unlisted_prose_count,
            )
            if s not in recheck_verdict.invented_sentences
        ]

    # 额外严格比对全部源图 OCR 数值与复检 OCR 数值
    src_joined = "\n".join(source_texts)
    rec_joined = "\n".join(recheck_lines)
    strict_missing, strict_extra = compare_numbers(src_joined, rec_joined, page_level=True) if src_joined else ([], [])

    remaining_missing = list(dict.fromkeys(list(recheck_verdict.missing_numbers) + strict_missing))
    remaining_extra = list(dict.fromkeys(list(recheck_verdict.extra_numbers) + strict_extra))

    final_spots: list[ReviewSpot] = []
    # 规划阶段就未能配对或找不到标签的条目，若二次复检依然存在，保留其精确标注位置
    for sp in planned_unfixed:
        if sp.kind == "missing_number" and not any(
            strict_num_key(m) == strict_num_key(sp.source_value) for m in remaining_missing
        ):
            continue
        if sp.kind == "extra_number" and not any(
            strict_num_key(e) == strict_num_key(sp.printed_value) for e in remaining_extra
        ):
            continue
        final_spots.append(sp)

    # 没有贴回的每一处都标出来，不靠复检：同一个数在页上别处也有时，复检看不出这一处还是错的
    for op in refused:
        if not any(sp.box_px is not None and _box_overlap_ratio(sp.box_px, op.dst_box) >= 0.45
                   and (sp.source_value, sp.printed_value) == (op.source_value, op.printed_value) for sp in final_spots):
            final_spots.append(ReviewSpot(op.source_value, op.printed_value, "数字或单位和整句原文连在一起，没有自动改，请核对",
                                          op.dst_box, "unit_mismatch" if op.kind == "unit" else "number", src_box_px=op.src_box))
    refused_numbers, refused_units = ([op for op in refused if op.kind == kind] for kind in ("number", "unit"))
    refused_src = {op.src_box for op in refused_numbers}
    told_missing, told_extra = ({strict_num_key(tok) for value in values for tok in _extract_number_tokens(normalize_for_numbers(value))}
                                for values in ([op.source_value for op in refused_numbers], [op.printed_value for op in refused_numbers]))

    # 二次复检新发现或替换后仍不一致的缺失数字
    for tok in remaining_missing:
        if strict_num_key(tok) in told_missing:
            continue
        if any(strict_num_key(sp.source_value) == strict_num_key(tok) for sp in final_spots):
            continue
        op_match = next((op for op in ops if strict_num_key(op.source_value) == strict_num_key(tok)), None)
        if op_match is not None:
            box = op_match.dst_box
            src_box: tuple[float, float, float, float] | None = op_match.src_box
            reason = "局部替换后二次 OCR 复检仍未检出正确数字"
            printed = op_match.printed_value
        else:
            src_item = next((it for it in source_items if not it.is_watermark and _item_has_token(it, tok)), None)
            src_box = (
                _compute_value_box(src_item.text, src_item.box, src_item.parts, None, tok)
                if src_item is not None
                else None
            )
            box = _locate_missing_dst_box(
                src_item,
                src_box,
                redrawn_items=recheck_items,
                mapper=coord_mapper,
                translation_pairs=translation_pairs,
            )
            reason = "二次 OCR 复检仍缺失该原文数字"
            printed = "（缺失）"
        final_spots.append(
            ReviewSpot(
                source_value=tok,
                printed_value=printed,
                reason=reason,
                box_px=box,
                kind="missing_number",
                src_box_px=src_box,
                src_uncertain=src_box is None,
            )
        )

    # 二次复检仍存在的错/多出数字
    for tok in remaining_extra:
        if any(strict_num_key(sp.printed_value) == strict_num_key(tok) for sp in final_spots if sp.src_box_px not in refused_src):
            continue
        rec_item = next((it for it in recheck_items if not it.is_watermark and _item_has_token(it, tok)
                         and not (strict_num_key(tok) in told_extra and any(_box_overlap_ratio(it.box, op.dst_box) >= 0.45 for op in refused_numbers))), None)
        if rec_item is None and strict_num_key(tok) in told_extra:
            continue
        op_match = next((op for op in ops if strict_num_key(op.printed_value) == strict_num_key(tok)), None)
        box = (
            _compute_value_box(rec_item.text, rec_item.box, rec_item.parts, None, tok)
            if rec_item is not None
            else (op_match.dst_box if op_match is not None else None)
        )
        src_val = op_match.source_value if op_match is not None else "（原文无此数字或被遮挡）"
        final_spots.append(
            ReviewSpot(
                source_value=src_val,
                printed_value=tok,
                reason="二次 OCR 复检数字与原文仍不一致",
                box_px=box,
                kind="extra_number",
                src_box_px=op_match.src_box if op_match is not None else None,
                src_uncertain=op_match is None,
            )
        )

    # 二次复检仍存在的单位错换（精准匹配涉事数值与错误单位，绝不误框同页合法 36415 KG）
    for u_issue in recheck_verdict.unit_issues:
        matched_u_items = _locate_unit_mismatch_items(u_issue, recheck_items)
        if refused_units:
            # 已经单独标过的那一处不再说一遍；别处还有同一个数的，绝不跟着省掉
            u_nums, wrong_unit = _parse_unit_issue_target(u_issue)
            elsewhere = [it for it in recheck_items if not it.is_watermark
                         and not any(_box_overlap_ratio(it.box, op.dst_box) >= 0.45 for op in refused_units)]
            told_here = prints_with_unit([it.vertical_unit_text or it.text for it in matched_u_items if it not in elsewhere], u_nums, wrong_unit)
            matched_u_items = [it for it in elsewhere
                               if it in matched_u_items or prints_with_unit([it.vertical_unit_text or it.text], u_nums, wrong_unit)]
            right_unit = "kg" if wrong_unit == "ton" else "ton"
            if not matched_u_items and told_here and not any(
                    _item_has_token(it, num) and not prints_with_unit([it.text], [num], right_unit) for it in elsewhere for num in u_nums):
                continue
        if not matched_u_items:
            final_spots.append(
                ReviewSpot(
                    source_value=u_issue,
                    printed_value="（单位不一致）",
                    reason="二次 OCR 复检重量单位与原文仍不一致",
                    box_px=None,
                    kind="unit_mismatch",
                )
            )
        else:
            for rec_u in matched_u_items:
                final_spots.append(
                    ReviewSpot(
                        source_value=u_issue,
                        printed_value=rec_u.vertical_unit_text or rec_u.text,
                        reason="二次 OCR 复检重量单位与原文仍不一致",
                        box_px=rec_u.box,
                        kind="unit_mismatch",
                    )
                )

    # 二次复检仍存在的自造句（物理行重复句 + 逻辑拼接行自造声明/文档说明串入）
    for sent in (*recheck_verdict.invented_sentences, *recheck_logical_extra_invented):
        if any(sp.kind == "invented_sentence" and sp.printed_value == sent[:40] for sp in final_spots):
            continue
        rec_box = _locate_sentence_box(sent, recheck_items, recheck_logical)
        final_spots.append(
            ReviewSpot(
                source_value="（原文无此句）",
                printed_value=sent[:40],
                reason="译图多出或重复原文没有的句子",
                box_px=rec_box,
                kind="invented_sentence",
            )
        )

    # 反向全量核对译图印出的每一个数字（含表格单元格内的单个数字如「1」）是否能在原文找到
    unverified_spots = find_unverified_printed_numbers(
        source_texts=source_texts,
        source_items=source_items,
        redrawn_items=recheck_items,
        img_size=patched_im.size,
        existing_spots=final_spots,
        page_number=page_number,
        source_size=source_im.size,
    )
    final_spots.extend(sp for sp in unverified_spots if sp.kind != "missing_unit_value" or sp.src_box_px is None
                       or not any(_box_overlap_ratio(sp.src_box_px, box) >= 0.45 for box in refused_src)
                       or not {strict_num_key(tok) for tok in _extract_number_tokens(normalize_for_numbers(sp.source_value))} <= told_missing)

    # 版面结构完整度检测（缺列、大段区域缺失、汇总行缺失）与贴回后局部源语言残留拦截：置顶写入复核清单与重绘纠偏反馈
    layout_issues = check_layout_completeness(
        source_items, recheck_items, source_size=source_im.size, redrawn_size=patched_im.size
    )
    residual_spots = detect_residual_source_blocks(
        recheck_items,
        img_size=patched_im.size,
        target_lang=target_lang,
        source_texts=source_texts,
        approved_targets=approved_targets,
        redrawn_image=patched_im,
    )
    if layout_issues or residual_spots:
        final_spots = [
            *(ReviewSpot(li.source_label, li.summary, li.summary, li.dst_box, li.kind, severity="error", src_box_px=li.src_box, src_uncertain=li.src_box is None) for li in layout_issues),
            *residual_spots,
            *final_spots,
        ]
    if is_enabled(PDF_IMAGE_METRIC_LINE_CHECK):
        final_spots.extend(
            check_metric_lines(
                source_items,
                recheck_items,
                source_size=source_im.size,
                redrawn_size=patched_im.size,
                translation_pairs=translation_pairs,
                group_rows=_group_horizontal_rows,
                labels_match=_labels_match,
                spot_factory=ReviewSpot,
            )
        )
    if recheck_verdict.pre_read_issues:
        final_spots.extend(_pre_read_issue_spots(recheck_verdict.pre_read_issues))

    final_spots = _dedupe_spots(final_spots)

    # 区分真实错误（红色 error）与识别/排版轻度提示（浅蓝 check / cosmetic）
    source_num_keys_all = {
        strict_num_key(t)
        for stxt in source_texts
        for t in _extract_number_tokens(stxt)
    } | {
        strict_num_key(t)
        for s in source_items
        if not s.is_watermark
        for t in _item_raw_number_tokens(s)
    }
    source_group_keys = {re.sub(r"\D", "", g) for stxt in source_texts for g in space_groups(normalize_for_numbers(stxt))}
    recheck_num_keys_all = {
        strict_num_key(t)
        for r in recheck_items
        if not r.is_watermark
        for t in _item_raw_number_tokens(r)
    } | {
        strict_num_key(t)
        for line in recheck_lines
        for t in _extract_number_tokens(line)
    }
    classified_spots = [
        ReviewSpot(
            source_value=sp.source_value,
            printed_value=sp.printed_value,
            reason=sp.reason,
            box_px=sp.box_px,
            kind=sp.kind,
            index=sp.index,
            severity=_classify_spot_severity(
                sp,
                source_num_keys=source_num_keys_all,
                source_group_keys=source_group_keys,
                recheck_num_keys=recheck_num_keys_all,
                recheck_items=recheck_items,
            ),
            src_box_px=sp.src_box_px,
            src_uncertain=sp.src_uncertain,
        )
        for sp in final_spots
    ]
    # 结构残缺与局部源语言残留置顶，其次预读存疑提醒，再次其余真实错误，最后轻度提示
    classified_spots.sort(
        key=lambda sp: 0
        if (sp.kind in _STRUCTURAL_SPOT_KINDS or sp.kind == RESIDUAL_SOURCE_SPOT_KIND)
        else (1 if sp.kind == "pre_read_issue" else (2 if sp.severity != "cosmetic" else 3))
    )

    # 5. 保存干净译图（绝不在译图上绘制任何框、标签或提示文字）
    out_path.parent.mkdir(parents=True, exist_ok=True)
    patched_im.save(out_path, format="PNG")

    if not classified_spots:
        msg = (
            f"已按 OCR 定位用原图替换 {len(ops)} 处（含 {wm_count} 处水印）并二次复检全部一致"
            if ops
            else "二次 OCR 复检全部数字与单位一致"
        )
        return OcrPatchResult(
            applied=True,
            recheck_passed=True,
            drawing_read=bool(redrawn_lines),
            replaced_count=len(ops),
            watermark_replaced_count=wm_count,
            patched_image_path=str(out_path),
            review_spots=[],
            review_issues=[],
            page_review=None,
            replaced_details=replaced_details,
            message=msg,
        )

    numbered_spots, review_issues = _build_review_issues(
        classified_spots,
        source_items=source_items,
        redrawn_items=recheck_items,
        ops=ops,
        source_size=source_im.size,
        dst_size=patched_im.size,
        translation_pairs=translation_pairs,
        recheck_num_keys=recheck_num_keys_all,
        coord_mapper=coord_mapper,
    )
    resolved_label = page_label or _infer_page_label(check_ctx, recheck_items)
    page_review = build_page_review(
        source_page=page_number,
        label=resolved_label,
        src_image=src_path,
        dst_image=out_path,
        issues=review_issues,
        attempts=attempts,
    )

    feedback_parts: list[str] = []
    layout_fbs = list(dict.fromkeys(li.feedback for li in layout_issues if li.feedback))
    if layout_fbs:
        feedback_parts.append("Fix page layout structure first: " + " ".join(layout_fbs))
    if recheck_verdict.retry_feedback:
        feedback_parts.append(recheck_verdict.retry_feedback)
    if recheck_logical_extra_invented:
        feedback_parts.append(
            "Remove any added notes, captions, or duplicated sentences not present in the source at that location: "
            + "; ".join(recheck_logical_extra_invented[:3])
            + "."
        )
    unverified_vals = list(
        dict.fromkeys(sp.printed_value for sp in numbered_spots if sp.kind == "unverified_number")
    )
    if unverified_vals:
        feedback_parts.append(
            f"Remove or correct numbers not found in the source page: {', '.join(unverified_vals[:6])}."
        )
    if missing_unit_vals := list(dict.fromkeys(sp.source_value for sp in numbered_spots if sp.kind == "missing_unit_value")):
        feedback_parts.append(f"Restore all dropped measurement/requirement values from the source page (keep repeated values verbatim): {', '.join(missing_unit_vals[:6])}.")
    if date_mismatch_vals := list(dict.fromkeys(f"{sp.source_value} (got {sp.printed_value})" for sp in numbered_spots if sp.kind == "date_mismatch")):
        feedback_parts.append(f"Fix incomplete or altered dates (including issue dates near seals) to preserve exact year, month, and day: {'; '.join(date_mismatch_vals[:4])}.")
    residual_vals = list(
        dict.fromkeys(sp.printed_value for sp in numbered_spots if sp.kind == RESIDUAL_SOURCE_SPOT_KIND)
    )
    if residual_vals:
        t_lbl = str(target_lang or "target language").strip()
        feedback_parts.append(
            f"Translate remaining untranslated source-language text into {t_lbl} (do not leave source-language body sentences or dates untranslated): {'; '.join(residual_vals[:4])}."
        )
    retry_fb = " ".join(feedback_parts).strip()

    numbered_errors = [sp for sp in numbered_spots if sp.severity != "cosmetic"]
    numbered_cosmetic = [sp for sp in numbered_spots if sp.severity == "cosmetic"]
    shown_spots = numbered_errors or numbered_cosmetic
    summary_pairs = "；".join(
        sp.printed_value
        if sp.kind in _STRUCTURAL_SPOT_KINDS
        else (
            f"残留未译原文「{sp.printed_value}」"
            if sp.kind == RESIDUAL_SOURCE_SPOT_KIND
            else (sp.source_value if sp.kind == "pre_read_issue" else f"原文「{sp.source_value}」vs 译图「{sp.printed_value}」")
        )
        for sp in shown_spots[:4]
    )
    if len(shown_spots) > 4:
        summary_pairs += f" 等共 {len(shown_spots)} 处"
    cos_suffix = f"（另有 {len(numbered_cosmetic)} 处轻度核对提示）" if (numbered_errors and numbered_cosmetic) else ""
    if numbered_errors:
        prefix = (
            f"已用原图替换 {len(ops)} 处，仍有 {len(numbered_errors)} 处待复核{cos_suffix}"
            if ops
            else f"有 {len(numbered_errors)} 处数字/单位待复核{cos_suffix}"
        )
    else:
        prefix = f"有 {len(numbered_cosmetic)} 处轻度核对提示"
    return OcrPatchResult(
        applied=True,
        recheck_passed=False,
        drawing_read=bool(redrawn_lines),
        replaced_count=len(ops),
        watermark_replaced_count=wm_count,
        patched_image_path=str(out_path),
        review_spots=numbered_spots,
        review_issues=review_issues,
        page_review=page_review,
        replaced_details=replaced_details,
        retry_feedback=retry_fb,
        message=f"{prefix}（{summary_pairs}），请核对数字",
    )


def process_image_page_with_retries(
    source_image_path: Path | str,
    initial_redrawn_path: Path | str,
    output_path: Path | str,
    *,
    source_page: int,
    ocr_reader: Callable[..., list[dict]] | None = None,
    check_ctx: PageTextCheckContext | None = None,
    redraw_fn: Callable[[int, str], Path | str | bytes | None] | None = None,
    evaluate_fn: Callable[[Path | str, Path | str, int], OcrPatchResult] | None = None,
    max_attempts: int = MAX_IMAGE_REDRAW_ATTEMPTS,
    target_lang: str = "zh",
    document_context: str = "",
    page_label: str = "",
    initial_attempts: int = 1,
) -> CleanPageResult:
    """单页「贴回 + 核对 + 最多重绘 2 次择优」，返回干净页路径与可选 PageReview（0 问题早停且不返 PageReview）。"""
    src_path, out_path = Path(source_image_path), Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    best: tuple[tuple[int, int, int, int, int], tuple[int, int], Path, OcrPatchResult] | None = None
    temp_files: list[Path] = []
    attempts_run, last_feedback = 0, ""

    for attempt_idx in range(1, max(1, int(max_attempts)) + 1):
        if attempt_idx == 1:
            candidate_path = Path(initial_redrawn_path)
        else:
            if redraw_fn is None:
                break
            try:
                redrawn = redraw_fn(attempt_idx, last_feedback)
            except Exception as exc:  # noqa: BLE001 - redraw failure keeps best prior attempt
                logger.debug(f"[PDF 重绘重试] 第 {source_page} 页第 {attempt_idx} 次重绘失败：{exc!r}")
                break
            if redrawn is None:
                break
            if isinstance(redrawn, (bytes, bytearray)):
                candidate_path = out_path.with_name(f".{out_path.stem}_raw_try{attempt_idx}.png")
                candidate_path.write_bytes(bytes(redrawn))
                temp_files.append(candidate_path)
            else:
                candidate_path = Path(redrawn)
            if not candidate_path.is_file():
                break

        attempts_run = attempt_idx
        attempt_out = out_path.with_name(f".{out_path.stem}_clean_try{attempt_idx}.png")
        temp_files.append(attempt_out)
        patch_res = (
            evaluate_fn(src_path, candidate_path, attempt_idx)
            if evaluate_fn is not None
            else replace_mismatched_regions_by_ocr(
                src_path, candidate_path, attempt_out,
                ocr_reader=ocr_reader, check_ctx=check_ctx, target_lang=target_lang,
                document_context=document_context, page_number=source_page,
                page_label=page_label, attempts=attempt_idx,
            )
        )
        produced = Path(patch_res.patched_image_path) if patch_res.patched_image_path else candidate_path
        rank_score = candidate_rank_score(patch_res)
        simple_score = (rank_score[3], rank_score[4])
        if best is None or rank_score < best[0]:
            best = (rank_score, simple_score, produced, patch_res)
        last_feedback = patch_res.retry_feedback or patch_res.message
        only_pre_read = bool(patch_res.review_spots) and all(sp.kind == "pre_read_issue" for sp in patch_res.review_spots)
        if rank_score == (0, 0, 0, 0, 0) or (not patch_res.retry_feedback and only_pre_read):
            break

    if best is not None and best[0][0] > 0:
        logger.warning(f"[PDF 重绘重试] 第 {source_page} 页连续 {attempts_run} 次重绘均未完成翻译：{UNTRANSLATED_PAGE_REVIEW_TEXT}")

    total_attempts = max(attempts_run, int(initial_attempts) - 1 + attempts_run) if attempts_run else max(1, int(initial_attempts))
    winner_src = best[2] if (best is not None and best[2].is_file()) else Path(initial_redrawn_path)
    if winner_src.is_file() and winner_src.resolve() != out_path.resolve():
        shutil.copyfile(winner_src, out_path)
    for tmp in temp_files:
        try:
            if tmp.is_file() and tmp.resolve() != out_path.resolve():
                tmp.unlink()
        except OSError as exc:
            logger.debug(f"[PDF 重绘重试] 清理临时文件 {tmp} 失败：{exc!r}")

    final_score = best[1] if best is not None else (0, 0)
    best_patch = best[3] if best is not None else None
    final_page_review: dict[str, Any] | None = None
    if best_patch is not None:
        best_patch.patched_image_path = str(out_path)
        if final_score != (0, 0):
            raw_issues = best_patch.review_issues or (list(best_patch.page_review.get("issues", ())) if best_patch.page_review else [])
            if not raw_issues and best_patch.review_spots:
                _, raw_issues = _build_review_issues(
                    best_patch.review_spots, source_items=(), redrawn_items=(), ops=(), source_size=(0, 0), dst_size=(0, 0),
                )
            resolved_label = page_label or (str(best_patch.page_review.get("label") or "") if best_patch.page_review else "") or _infer_page_label(check_ctx)
            final_page_review = build_page_review(
                source_page=source_page, label=resolved_label, src_image=src_path,
                dst_image=out_path, issues=raw_issues, attempts=total_attempts,
            )
        best_patch.page_review = final_page_review
    return CleanPageResult(str(out_path), final_page_review, total_attempts, best_patch, final_score)
