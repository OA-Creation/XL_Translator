"""段落重排（BabelDOC）的页接进统一翻译核心（报告第 1 条，2026-12-05）。

以前 BabelDOC 自己拼提示词、直接问模型（core/pdf_babeldoc_pages.py 的 ``_babeldoc_translate_fn``），只带了
补充要求、「始终采用」词条和照抄规则；我的规则、记忆库整句复用、统一用词、前后文复查、残留修复、
排印规则、关键信息核对、存记忆库都没有。现在分三步：

1. **取段**：BabelDOC 跑到「翻译段落」这一步为止，整批要译文时我们不问模型，只从提示词末尾取出段落表
   一段一段交来（``plain_only``，core/babeldoc_component.py ``batch_items``；不改用 BabelDOC 的逐段翻译，
   那条路给的原文丢了段内样式，上标编号会排成正文大小），我们原样还回去、记下每段原文，这一步走完它就停（``collect_only``），不排版、不写 PDF、不问模型。
2. **翻译**：这些段落当成一个「文件」，走和 PPT、文本、字幕同一条「按文件」的统一核心
   （``core.translation_core.pipeline.CoreFlow``）。BabelDOC 的占位符：公式 ``{v1}`` 当受保护片段，
   段内样式 ``<style id='1'>…</style>`` 换成段内格式标记 ``<g1>…</g1>``，翻完再换回去。
3. **排版**：BabelDOC 再跑一遍，一段一段要译文时直接从定稿表里查（不再问模型），排回原 PDF。
   查不到定稿的段交给 ``fallback``，日志里记数：有「我的规则」时走 ``RuledFallback``，没有时照旧直接问模型。

核心和 BabelDOC 之间只交换文字；页面检查、退到转 Word 都还在 core/pdf_babeldoc_pages.py。
"""
from __future__ import annotations

import json
import re
import threading
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from core.language_preflight import AUTO_SOURCE_LANG
from core.request_progress import BATCH_EVENT_DONE
from translator_adapter import MODE_TRANSLATION_ONLY, STATUS_UNTRANSLATED, OutputFile, TextUnit

#: 日志、工序单里这条路的名字。
LABEL = "PDF 段落重排"

_FORMULA_RE = re.compile(r"\{\s*v\s*\d+\s*\}")
_FORMULA_TOKEN_RE = re.compile(r"\{\s*v\s*(\d+)\s*\}", re.IGNORECASE)
_BROKEN_FORMULA_OPEN_RE = re.compile(r"\{\s*v\s*\d+", re.IGNORECASE)
_BROKEN_FORMULA_CLOSE_RE = re.compile(r"(?<![A-Za-z0-9_])v\s*\d+\s*\}", re.IGNORECASE)
_STYLE_OPEN_RE = re.compile(r"<\s*style\s+id\s*=\s*'\s*(\d+)\s*'\s*>")
_STYLE_CLOSE_RE = re.compile(r"<\s*/\s*style\s*>")
_STYLE_ANY_RE = re.compile(f"{_STYLE_OPEN_RE.pattern}|{_STYLE_CLOSE_RE.pattern}")
_STYLE_FRAGMENT_RE = re.compile(r"<\s*/?\s*style\b[^>]*>?", re.IGNORECASE)
_STYLE_PAIR_RE = re.compile(r"<\s*style\s+id\s*=\s*'\s*(\d+)\s*'\s*>(.*?)<\s*/\s*style\s*>", re.DOTALL)
_MARK_OPEN_RE = re.compile(r"<g(\d+)>")
_MARK_CLOSE_RE = re.compile(r"</g(\d+)>")
# 数字后面紧跟着另一种样式的一两位数字：注号、次方。去掉样式就和前面的数连成一个（48¹ → 481）。
_RAISED_RE = re.compile(r"(?<=\d)(<g(\d+)>)(\d{1,2})(</g\2>)(?!\d)")
_RAISED_BACK_RE = re.compile(r"(<g(\d+)>)([⁰¹²³⁴⁵⁶⁷⁸⁹]+)(</g\2>)")
_RAISE = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_LOWER = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")


# ── 段落 ↔ 翻译单元 ───────────────────────────────────────────────────────────


def _styles_to_marks(text: str) -> str:
    """``<style id='1'>…</style>`` → ``<g1>…</g1>``；配不成对（嵌套、少一半）时返回空串（不带标记）。"""
    out: list[str] = []
    open_id: str | None = None
    pos = 0
    for match in _STYLE_ANY_RE.finditer(text):
        out.append(text[pos:match.start()])
        pos = match.end()
        if match.group(1) is not None:
            if open_id is not None:
                return ""
            open_id = match.group(1)
            out.append(f"<g{open_id}>")
        else:
            if open_id is None:
                return ""
            out.append(f"</g{open_id}>")
            open_id = None
    if open_id is not None:
        return ""
    out.append(text[pos:])
    return "".join(out)


def _marks_to_styles(text: str) -> str:
    return _MARK_CLOSE_RE.sub("</style>", _MARK_OPEN_RE.sub(lambda m: f"<style id='{m.group(1)}'>", text))


def _strip_styles(text: str) -> str:
    return _STYLE_CLOSE_RE.sub("", _STYLE_OPEN_RE.sub("", text))


def strip_babeldoc_styles(text: str) -> str:
    """剥离 BabelDOC 行内 ``<style id='...'>`` 标记，保留公式占位符 ``{v1}`` 可见。"""
    return _strip_styles(str(text or ""))


def extract_formula_tokens(text: str) -> list[str]:
    """按出现顺序提取规整后的公式占位符列表（去重，如 ``['{v1}', '{v2}']``）。"""
    seen: list[str] = []
    for match in _FORMULA_TOKEN_RE.finditer(str(text or "")):
        token = f"{{v{match.group(1)}}}"
        if token not in seen:
            seen.append(token)
    return seen


def extract_style_ids(text: str) -> list[str]:
    """按出现顺序提取 ``<style id='N'>`` 的编号列表（去重）。"""
    seen: list[str] = []
    for match in _STYLE_OPEN_RE.finditer(str(text or "")):
        sid = match.group(1)
        if sid not in seen:
            seen.append(sid)
    return seen


def normalize_babeldoc_formulas(text: str) -> str:
    """将用户手打带空格或大写的 ``{ v1 }`` / ``{V1}`` 统一规整回 ``{v1}``。"""
    return _FORMULA_TOKEN_RE.sub(lambda m: f"{{v{m.group(1)}}}", str(text or ""))


def _broken_formula_fragments(text: str) -> list[str]:
    masked = _FORMULA_TOKEN_RE.sub("\x00", str(text or ""))
    found = [m.group(0) for m in _BROKEN_FORMULA_OPEN_RE.finditer(masked)]
    found.extend(m.group(0) for m in _BROKEN_FORMULA_CLOSE_RE.finditer(masked))
    return found


def validate_babeldoc_edit(
    babeldoc_source: str,
    new_value: str,
    *,
    allowed_style_ids: Collection[str] | None = None,
) -> str | None:
    """校验用户对 BabelDOC 段落的手动编辑（保存期与写回期双层共用）。

    返回 ``None`` 表示合法；返回非空中文提示字符串时拒绝保存或中止写回。
    """
    src = str(babeldoc_source or "")
    val = str(new_value or "")

    # 1) 残损公式括号（例如 {v1、{v1>、v1}）
    src_broken = Counter(_broken_formula_fragments(src))
    val_broken = Counter(_broken_formula_fragments(val))
    if val_broken - src_broken:
        return "公式占位符格式不完整（例如缺少右花括号 }），请保持 {v1} 这样的完整写法。"

    # 2) 手写或残缺的 <style> 排版标记
    style_fragments = list(_STYLE_FRAGMENT_RE.finditer(val))
    if style_fragments:
        valid_tags = list(_STYLE_ANY_RE.finditer(val))
        if len(valid_tags) != len(style_fragments) or not _styles_to_marks(val):
            return "请不要手动添加或只删一半 <style> 排版标记，直接修改普通文字即可。"
        allowed = (
            {str(s) for s in allowed_style_ids}
            if allowed_style_ids is not None
            else set(extract_style_ids(src))
        )
        used_ids = set(extract_style_ids(val))
        if used_ids - allowed:
            return "请不要手动添加或只删一半 <style> 排版标记，直接修改普通文字即可。"

    # 3) 多出 / 篡改公式占位符
    expected_all = [f"{{v{m.group(1)}}}" for m in _FORMULA_TOKEN_RE.finditer(src)]
    actual_all = [f"{{v{m.group(1)}}}" for m in _FORMULA_TOKEN_RE.finditer(val)]
    expected_unique = list(dict.fromkeys(expected_all))
    actual_unique = list(dict.fromkeys(actual_all))
    expected_set = set(expected_unique)
    actual_set = set(actual_unique)

    extra = [tok for tok in actual_unique if tok not in expected_set]
    if extra:
        extra_str = "、".join(extra)
        if expected_unique:
            exp_str = "、".join(expected_unique)
            return f"这一段出现了原文里没有的公式占位符（{extra_str}），请恢复为原文中的占位符（{exp_str}）。"
        return f"这一段出现了原文里没有的公式占位符（{extra_str}），请删除它。"

    # 4) 缺失公式占位符
    missing = [tok for tok in expected_unique if tok not in actual_set]
    if missing:
        missing_str = "、".join(missing)
        return f"这一段包含原 PDF 的公式占位符（{missing_str}），请保留它们不要删除或改动。"

    # 5) 重复或少写同一公式占位符
    exp_counts = Counter(expected_all)
    act_counts = Counter(actual_all)
    for tok in expected_unique:
        if act_counts[tok] > exp_counts[tok]:
            return f"公式占位符（{tok}）重复出现了，原文中只出现 {exp_counts[tok]} 次，请去掉多余的。"
        if act_counts[tok] < exp_counts[tok]:
            return f"公式占位符（{tok}）数量不足，原文中出现 {exp_counts[tok]} 次，请保留完整。"

    return None


def reapply_babeldoc_styles(styled_translation: str, new_plain_text: str) -> str:
    """保守样式回贴：仅对新译文中唯一确定且不截断公式占位符的原样式片段包回 ``<style id='k'>``。"""
    normalized = normalize_babeldoc_formulas(new_plain_text)
    if _STYLE_ANY_RE.search(normalized):
        return normalized
    orig_styled = str(styled_translation or "")
    if not _STYLE_OPEN_RE.search(orig_styled) or not _styles_to_marks(orig_styled):
        return normalized

    # 提取原带样式译文中的样式片段及其前后 2 字符纯文本上下文
    plain_pieces: list[str] = []
    span_specs: list[tuple[str, str, int, int]] = []
    cursor = 0
    plain_len = 0
    for match in _STYLE_PAIR_RE.finditer(orig_styled):
        before = orig_styled[cursor:match.start()]
        plain_pieces.append(before)
        plain_len += len(before)
        inner = match.group(2)
        start_in_plain = plain_len
        plain_pieces.append(inner)
        plain_len += len(inner)
        span_specs.append((match.group(1), inner, start_in_plain, plain_len))
        cursor = match.end()
    plain_pieces.append(orig_styled[cursor:])
    orig_plain = "".join(plain_pieces)

    formula_ranges = [(m.start(), m.end()) for m in _FORMULA_TOKEN_RE.finditer(normalized)]

    def _splits_formula(start: int, end: int) -> bool:
        for fs, fe in formula_ranges:
            if (fs < start < fe) or (fs < end < fe):
                return True
        return False

    # 找出新译文中唯一安全可回贴的区间
    placements: list[tuple[int, int, str]] = []
    for style_id, inner, orig_start, orig_end in span_specs:
        if not inner or not inner.strip():
            continue
        if normalized.count(inner) != 1:
            continue
        idx = normalized.find(inner)
        end = idx + len(inner)
        if _splits_formula(idx, end):
            continue
        # 短数字/单字母上标需两侧 2 字符上下文一致，防止误贴到正文普通数字上
        stripped = inner.strip()
        if len(stripped) <= 2 and stripped.isalnum():
            left_ctx = orig_plain[max(0, orig_start - 2):orig_start]
            right_ctx = orig_plain[orig_end:orig_end + 2]
            new_left = normalized[max(0, idx - len(left_ctx)):idx] if left_ctx else ""
            new_right = normalized[end:end + len(right_ctx)] if right_ctx else ""
            if left_ctx and new_left != left_ctx:
                continue
            if right_ctx and new_right != right_ctx:
                continue
        if any(not (end <= ps or idx >= pe) for ps, pe, _ in placements):
            continue
        placements.append((idx, end, style_id))

    if not placements:
        return normalized
    placements.sort(key=lambda item: item[0])
    out: list[str] = []
    pos = 0
    for start, end, style_id in placements:
        out.append(normalized[pos:start])
        out.append(f"<style id='{style_id}'>{normalized[start:end]}</style>")
        pos = end
    out.append(normalized[pos:])
    return "".join(out)


@dataclass
class CollectedParagraph:
    """BabelDOC ``collect_only`` 阶段提取的逐页逐段实例记录。"""

    seq: int
    page: int
    pages: list[int]
    para_index: int
    text: str
    layout_label: str = ""
    local_title: str = ""
    batch_kind: str = "page"
    batch_inputs: list[str] = field(default_factory=list)
    batch_pos: int = 0
    fallback_input: str = ""
    bbox: list[float] = field(default_factory=list)


def load_collected_paragraphs(path: Path | str | None) -> list[CollectedParagraph]:
    """从子进程落盘的 ``collected_paragraphs.json`` 读取精确页码段落表；缺失或损坏返回空列表。"""
    if not path:
        return []
    target = Path(path)
    if not target.is_file():
        return []
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning(f"[{LABEL}] 读取 collected_paragraphs.json 失败，退回启发式页码：{exc!r}")
        return []
    raw_items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw_items, list):
        return []
    result: list[CollectedParagraph] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text") or "")
        page = int(raw.get("page") or 0)
        if not text or page <= 0:
            continue
        raw_pages = raw.get("pages")
        pages_list = [int(p) for p in raw_pages if isinstance(p, int) and p > 0] if isinstance(raw_pages, list) else []
        if page not in pages_list:
            pages_list = [page, *pages_list]
        raw_inputs = raw.get("batch_inputs")
        batch_inputs = [str(x) for x in raw_inputs] if isinstance(raw_inputs, list) else []
        raw_bbox = raw.get("bbox")
        bbox = [float(v) for v in raw_bbox] if isinstance(raw_bbox, list) and len(raw_bbox) == 4 else []
        result.append(
            CollectedParagraph(
                seq=int(raw.get("seq") or 0),
                page=page,
                pages=pages_list,
                para_index=max(0, int(raw.get("para_index") or 0)),
                text=text,
                layout_label=str(raw.get("layout_label") or ""),
                local_title=str(raw.get("local_title") or ""),
                batch_kind=str(raw.get("batch_kind") or "page"),
                batch_inputs=batch_inputs,
                batch_pos=max(0, int(raw.get("batch_pos") or 0)),
                fallback_input=str(raw.get("fallback_input") or ""),
                bbox=bbox,
            )
        )
    result.sort(key=lambda item: (item.page, item.para_index, item.seq))
    return result


def paragraph_unit(index: int, paragraph: str, page: int = 0) -> TextUnit:
    """BabelDOC 的一段 → 翻译单元：公式占位符受保护，样式占位符换成段内格式标记。"""
    marked = _styles_to_marks(paragraph) if _STYLE_OPEN_RE.search(paragraph) else ""
    marked = _RAISED_RE.sub(lambda m: m.group(1) + m.group(3).translate(_RAISE) + m.group(4), marked)
    text = _MARK_CLOSE_RE.sub("", _MARK_OPEN_RE.sub("", marked)) if marked else paragraph
    # 配不成对的样式占位符换不成标记：原样当受保护片段，模型动不了它们。
    styles = [] if marked else [match.group(0) for match in _STYLE_ANY_RE.finditer(text)]
    where = f"第 {page} 页第 {index + 1} 段" if page else f"第 {index + 1} 段"
    return TextUnit(
        id=f"p{index}",
        text=text,
        context=where,
        kind="paragraph",
        protected=list(dict.fromkeys([*_FORMULA_RE.findall(text), *styles])),
        marked=marked if marked and marked != text else "",
        block=f"page-{page}" if page else "",
    )


def babeldoc_answer(unit: TextUnit, written: Any, source: str = "") -> str:
    """定稿 → 交给 BabelDOC 的写法：段内格式标记换回它的样式占位符；标记没完整回来时不带样式。
    ``source``：BabelDOC 给的原文，哪几处数字是 ``paragraph_unit`` 改成上标写法的由它认。"""
    marked = str(getattr(written, "marked_translation", "") or "")
    if unit.marked and marked:
        # 样式里原来是缩小抬高的普通数字，照原样写回去；原文自己就写着 ¹ 的不动。
        raised = {match.group(2) for match in _RAISED_RE.finditer(_styles_to_marks(source))}
        marked = _RAISED_BACK_RE.sub(
            lambda m: m.group(1) + m.group(3).translate(_LOWER) + m.group(4) if m.group(2) in raised else m.group(0), marked
        )
        return _marks_to_styles(marked)
    return str(written.translation)


def _plain(text: str) -> str:
    text = _strip_styles(_FORMULA_RE.sub(" ", text))
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", "", text)


def locate_pages(source: Path, pages: list[int], paragraphs: list[str]) -> list[int]:
    """每段在第几页（从 1 数）：拿段落开头一截在这几页的文字里找；找不到记 0（只影响复核表里写的位置）。"""
    try:
        from core.formats.pdf.pdf_component import require_fitz

        fitz = require_fitz()
        with fitz.open(str(source)) as doc:
            texts = {number: _plain(doc[number - 1].get_text()) for number in pages if 0 < number <= doc.page_count}
    except Exception as exc:  # noqa: BLE001 - the position is a convenience
        logger.debug(f"[{LABEL}] 读不了原文页的文字，复核表里不写页码：{exc!r}")
        return [0] * len(paragraphs)
    found: list[int] = []
    last = pages[0] if pages else 0
    order = sorted(texts)
    for paragraph in paragraphs:
        # 取不带公式、样式占位符的最长一截：公式在页面文字里是别的字形，跨着它就对不上。
        pieces = _STYLE_ANY_RE.sub("\0", _FORMULA_RE.sub("\0", paragraph)).split("\0")
        key = max((_plain(piece) for piece in pieces), key=len, default="")[:24]
        page = 0
        if key:
            # 先从上一段的页往后找，段落大体按页序来
            for number in [*[n for n in order if n >= last], *[n for n in order if n < last]]:
                if key in texts[number]:
                    page = number
                    break
        if page:
            last = page
        found.append(page)
    return found


# ── 统一核心眼里的「文件」和执行器 ──────────────────────────────────────────


class _ReflowHost:
    """格式插件的样子：取文字给出 BabelDOC 的段落；写回只把定稿记下来（真正排版是 BabelDOC 第二遍）。"""

    def __init__(self, units: list[TextUnit]) -> None:
        self.units = units
        self.written: list[Any] = []
        self._output: Path | None = None

    def extract(self, path: Path, options: dict[str, Any]) -> list[TextUnit]:
        if self._output is not None and Path(path) == self._output:
            # 成品体检（R5.15）重新读「写好的文件」：就是刚写下的定稿。
            return [TextUnit(id=unit.id, text=unit.translation) for unit in self.written]
        return list(self.units)

    def write(self, path: Path, written: list[Any], mode: str, out_path: Path, options: dict[str, Any]) -> OutputFile:
        self.written = list(written)
        self._output = Path(out_path)
        # 定稿另存一份在过程文件夹里，查问题用。
        rows = [{"id": unit.id, "source": unit.text, "translation": unit.translation, "status": unit.status}
                for unit in written]
        Path(out_path).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        return OutputFile(path=str(out_path))


class _ReflowService:
    """文本翻译服务原样转过去，只在提示词后面加上段落重排一直带的照抄规则（数字、日期、代码……）。"""

    def __init__(self, service: Any, extra_rules: str, document_profile: str | None = None) -> None:
        self._service = service
        self._extra = extra_rules
        self._profile = document_profile

    def document_profile(self, texts: list[str], **kwargs: Any) -> str:
        """任务开始时已经为整份 PDF 写过文档说明、这些页就是整份文件时直接用，不再请模型读一遍。"""
        if self._profile is not None:
            return self._profile
        return self._service.document_profile(texts, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._service, name)

    def system_prompt(self, *args: Any, **kwargs: Any) -> str:
        base = str(self._service.system_prompt(*args, **kwargs) or "")
        return f"{base}\n{self._extra}" if self._extra else base


@dataclass
class ReflowOutcome:
    """一份文件交给核心翻完的结果。"""

    #: BabelDOC 给的段落原文 → 交还给它的译文（带它的占位符）。
    answers: dict[str, str] = field(default_factory=dict)
    #: 需复核：(第几页, 位置, 原文, 原因)。
    review: list[tuple[int, str, str, str]] = field(default_factory=list)
    #: BabelDOC 原始带样式原文 → 核心标出的复核原因列表（供复核台账精准标记 review=True）。
    review_by_source: dict[str, list[str]] = field(default_factory=dict)
    #: 核心返回 STATUS_UNTRANSLATED、交由排版阶段 fallback 处理的原始段落集合。
    untranslated_sources: set[str] = field(default_factory=set)
    tm_hits: int = 0
    stopped: bool = False


class _Shell:
    """``core.translation_core.job.TaskShell``：日志、进度、计数接到 PDF 任务上。"""

    def __init__(self, *, service: Any, host: _ReflowHost, term_memory: Any, target_lang: str, source_lang: str,
                 stop_event: threading.Event, log: Callable[[str, str], None],
                 progress: Callable[[float], None], wait_if_paused: Callable[[], Any],
                 add_api_calls: Callable[[int], None], outcome: ReflowOutcome, pages: dict[str, int],
                 raw_by_where: dict[str, str] | None = None) -> None:
        self.service = service
        self.host = host
        self.term_memory = term_memory
        self.target_lang = target_lang
        self.source_lang = source_lang or AUTO_SOURCE_LANG
        self.mode = MODE_TRANSLATION_ONLY
        self.options: dict[str, Any] = {}
        self.stop_event = stop_event
        self.label = LABEL
        self.languages: dict[str, list[str]] = {}
        self._log = log
        self._progress = progress
        self._wait = wait_if_paused
        self._add_api_calls = add_api_calls
        self._outcome = outcome
        self._pages = pages
        self._raw_by_where = raw_by_where or {}

    def log(self, level: str, message: str) -> None:
        self._log(level, message)

    def progress(self, index: int, fraction: float, stage: str, activity: str) -> None:
        self._progress(max(0.0, min(1.0, float(fraction))))

    def file_progress(self, path: Path, status: str, phase: str, **extra: Any) -> None:
        return None

    def wait_if_paused(self) -> None:
        self._wait()

    def add_api_calls(self, count: int) -> None:
        self._add_api_calls(count)

    def count_request(self, event: Any) -> None:
        if getattr(event, "kind", "") == BATCH_EVENT_DONE:
            self._add_api_calls(1)

    def add_tm_hits(self, count: int) -> None:
        self._outcome.tm_hits += count

    def add_review(self, path: Path, where: str, source: str, reason: str, *, kept_source: bool) -> None:
        self._outcome.review.append((self._pages.get(where, 0), where, source, reason))
        raw_source = self._raw_by_where.get(where, source)
        reasons = self._outcome.review_by_source.setdefault(raw_source, [])
        cleaned = str(reason or "").strip()
        if cleaned and cleaned not in reasons:
            reasons.append(cleaned)

    def add_review_note(self, path: Path, where: str, source: str, reason: str, *, kept_source: bool) -> None:
        return None

    def add_review_accepted(self, path: Path, where: str, source: str, reason: str) -> None:
        return None

    def forget_review(self, path: Path) -> None:
        self._outcome.review = []
        self._outcome.review_by_source.clear()

    def translation_metadata(self, path: Path) -> dict[str, Any]:
        return {}


def translate_paragraphs(
    paragraphs: list[str],
    *,
    name: str,
    source_path: Path,
    work_dir: Path,
    service: Any,
    term_memory: Any,
    target_lang: str,
    source_lang: str,
    extra_rules: str,
    stop_event: threading.Event,
    log: Callable[[str, str], None],
    progress: Callable[[float], None],
    wait_if_paused: Callable[[], Any],
    add_api_calls: Callable[[int], None],
    page_numbers: list[int] | None = None,
    document_profile: str | None = None,
    resume_writer: Any = None,
    resume_replay: Any = None,
) -> ReflowOutcome:
    """BabelDOC 取出的段落走一遍统一核心，返回每段交还给 BabelDOC 的译文。

    ``document_profile``：已经写好的文档说明（None 时「自动识别场景」照常请模型读这些段落写一段）。
    失败（读不了、整份请求都失败）抛 ``core.translation_core.pipeline.Failure``；停止时 ``stopped``。"""
    from core.translation_core.pipeline import CoreFlow, Stopped

    pages = page_numbers or [0] * len(paragraphs)
    units = [paragraph_unit(index, text, pages[index]) for index, text in enumerate(paragraphs)]
    host = _ReflowHost(units)
    outcome = ReflowOutcome()
    shell = _Shell(
        service=_ReflowService(service, extra_rules, document_profile), host=host, term_memory=term_memory, target_lang=target_lang,
        source_lang=source_lang, stop_event=stop_event, log=log, progress=progress, wait_if_paused=wait_if_paused,
        add_api_calls=add_api_calls, outcome=outcome, pages={unit.context: pages[i] for i, unit in enumerate(units)},
        raw_by_where={unit.context: paragraphs[i] for i, unit in enumerate(units)},
    )
    item = type("ReflowItem", (), {"path": source_path})()
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        # 文件名用源文件的：日志、记忆库「出自哪个文件」都写它。
        CoreFlow(shell, resume_writer=resume_writer, resume_replay=resume_replay).process_file(
            0, item, work_dir / f"{Path(name).stem}_paragraphs.json"
        )
    except Stopped:
        outcome.stopped = True
        return outcome
    by_id = {unit.id: unit for unit in units}
    for written in host.written:
        unit = by_id[written.id]
        paragraph = paragraphs[int(unit.id[1:])]
        if written.status == STATUS_UNTRANSLATED:
            # 核心没拿到译文（请求失败、复查没过、停止）：不交原文，排版时这段照旧直接问模型。
            outcome.untranslated_sources.add(paragraph)
            continue
        outcome.answers.setdefault(paragraph, babeldoc_answer(unit, written, paragraph))
    return outcome


# ── 和 BabelDOC 之间的两个回调 ────────────────────────────────────────────────


class ParagraphCollector:
    """第一遍：BabelDOC 每要一段译文就记下原文、原样还回去（不问模型）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.paragraphs: list[str] = []

    def __call__(self, kind: str, text: str) -> str:
        if kind != "plain":
            return text  # 取不出段落表的整批提示词（core/babeldoc_component.py batch_items）：不是段落
        with self._lock:
            self.paragraphs.append(text)
        return text


class AnswerLookup:
    """第二遍：从定稿表里查；查不到的交给 ``fallback``（以前直接问模型的写法），并记数。"""

    def __init__(self, answers: dict[str, str], fallback: Callable[[str, str], str]) -> None:
        self._answers = answers
        self.fallback = fallback
        self._lock = threading.Lock()
        self.missed = 0
        #: 记录排版阶段经 fallback 获得的真实译文，供复核台账持久化避免写回 miss。
        self.resolved: dict[str, str] = {}

    def __call__(self, kind: str, text: str) -> str:
        if kind != "plain":
            return self.fallback(kind, text)  # 取不出段落表的整批提示词：照以前问模型
        answer = self._answers.get(text)
        if answer is not None:
            return answer
        with self._lock:
            self.missed += 1
        reply = self.fallback(kind, text)
        with self._lock:
            self.resolved[text] = reply
        return reply


class RuledFallback:
    """有「我的规则」时 ``AnswerLookup`` 的 ``fallback``：走统一翻译入口，遮盖、附加要求、核对都有。几条线程同时调用。

    两遍取出的段落平时对得上，会走到这里的是核心没拿到合格译文的段（``untranslated_sources``）：请求失败、检查
    没过、模型弄丢了保护标记。最后一种正是带受保护名称的段，不能接着就把原文明文发出去。
    """

    def __init__(self, runner: Any, translate: Callable[..., Any], *, service: Any, rules: Any, extra_rules: str) -> None:
        self._translate = translate  # core.translation_core.pipeline.translate_late_unit
        self._runner = runner
        self._stopped = runner._stop_event.is_set
        self._options = {
            "service": service, "rules": rules, "prompt": f"{service.system_prompt()}\n{extra_rules}",
            "should_stop": self._stopped, "request_callback": self._count,
            "resume_writer": getattr(runner, "_resume_writer", None),
            "resume_replay": getattr(runner, "_resume_replay", None),
        }
        self._lock = threading.Lock()
        self._kept: set[str] = set()
        self.notes: dict[str, str] = {}  # 需复核、还没列出来的段落 → 原因
        self.listed: dict[str, list[str]] = {}  # 已经列过的：和复核台账用的是同一张表

    def _count(self, event: Any) -> None:
        if getattr(event, "kind", "") == BATCH_EVENT_DONE:
            self._runner._record_api_call()

    def __call__(self, kind: str, text: str) -> str:
        if self._stopped():
            raise RuntimeError("任务已停止")
        if kind != "plain":
            # 取不出段落表的整批提示词：正文混在里面，没法按段遮盖。不发，BabelDOC 会改成一段一段问。
            raise RuntimeError("整批提示词没有按「我的规则」处理，不发送")
        with self._lock:
            if text in self._kept:
                return text  # BabelDOC 见译文和原文一样会再问一次：不重复付费
        unit = paragraph_unit(0, text)
        written, reason = self._translate(unit, **self._options)
        if written is None and self._stopped():
            raise RuntimeError("任务已停止")
        with self._lock:
            if reason:
                self.notes[text] = reason
            if written is None:
                self._kept.add(text)
        return text if written is None else babeldoc_answer(unit, written, text)

    def list_reviews(self, name: str, key: str, source: Path, pages: list[int]) -> None:
        """排完一遍后：仍需复核的段写进日志、计入那一页、记进复核台账；取段时列过的不重复列。"""
        with self._lock:
            notes, self.notes = self.notes, {}
            self._kept.clear()  # 没过检查的页再排一次时重新请求：断网、丢标记多半是一时的
        new = [text for text in notes if text not in self.listed]
        for text, page in zip(new, locate_pages(source, pages, new) if new else [], strict=True):
            where = f"第 {page} 页一段" if page else "一段"
            self._runner._log("WARN", f"[{name}] {where}需复核：「{text[:60]}」{notes[text]}")
            self.listed[text] = [notes[text]]
            if page:
                counts = self._runner._reflow_review
                counts[(key, page)] = counts.get((key, page), 0) + 1


class StrictLookupMissError(RuntimeError):
    """无模型复核写回查表未命中（严禁回退调用 LLM）。"""


class AmbiguousLookupError(StrictLookupMissError):
    """同原文在脏页存在多处互异编辑且缺少批指纹无法消歧。"""


class StrictAnswerLookup:
    """复核无模型写回专用查表器：零 LLM 回退，支持批指纹实例匹配与非脏邻页外边界容错。"""

    def __init__(
        self,
        *,
        items: list[Mapping[str, Any]],
        answers_by_row_key: Mapping[str, str],
        dirty_pages: Collection[int],
        window_pages: Collection[int],
        batch_pages: Collection[int],
        fallback_answers: Mapping[str, str] | None = None,
    ) -> None:
        self._dirty_pages = {int(p) for p in dirty_pages}
        self._window_pages = {int(p) for p in window_pages}
        self._batch_pages = {int(p) for p in batch_pages}
        self._is_subwindow = self._window_pages != self._batch_pages
        self._answers_by_row_key = dict(answers_by_row_key)
        self._fallback_answers = dict(fallback_answers or {})
        self._lock = threading.Lock()
        self.calls = 0
        self.hits = 0
        self.neighbor_tolerated = 0

        self._items_by_key: dict[str, Mapping[str, Any]] = {}
        self._by_fingerprint: dict[tuple[tuple[str, ...], int, str], str] = {}
        self._by_context: dict[tuple[str, str, str], list[str]] = {}
        self._by_source: dict[str, list[str]] = {}
        self._dirty_plain: set[str] = set()
        self._neighbor_boundary_plain: set[str] = set()

        items_by_page: dict[int, list[Mapping[str, Any]]] = {}
        for item in items:
            rk = str(item.get("row_key") or "")
            if not rk:
                continue
            self._items_by_key[rk] = item
            page = int(item.get("page") or 0)
            if page > 0:
                items_by_page.setdefault(page, []).append(item)

            src = str(item.get("babeldoc_source") or "")
            fb_src = str(item.get("fallback_source") or "")
            label = str(item.get("layout_label") or "")
            title = str(item.get("local_title") or "")
            raw_inputs = item.get("batch_inputs")
            batch_inputs = tuple(str(x) for x in raw_inputs) if isinstance(raw_inputs, list) else ()
            batch_pos = int(item.get("batch_pos") or 0)

            for candidate_src in (src, fb_src):
                if not candidate_src:
                    continue
                if batch_inputs:
                    self._by_fingerprint.setdefault((batch_inputs, batch_pos, candidate_src), rk)
                self._by_context.setdefault((candidate_src, label, title), []).append(rk)
                self._by_source.setdefault(candidate_src, []).append(rk)

            if self._item_in_pages(item, self._dirty_pages):
                plain = _plain(src)
                if plain:
                    self._dirty_plain.add(plain)

        if self._is_subwindow:
            neighbor_pages = self._window_pages - self._dirty_pages
            for pnum in neighbor_pages:
                page_items = sorted(
                    items_by_page.get(pnum, ()),
                    key=lambda it: (int(it.get("para_index") or 0), int(it.get("seq") or 0)),
                )
                if not page_items:
                    continue
                # 仅允许非脏邻页的首段与末段（即 CrossPage 外边界）在缺少 B[i-2]/B[i+2] 时容错回传原文
                for edge_item in (page_items[0], page_items[-1]):
                    plain = _plain(str(edge_item.get("babeldoc_source") or ""))
                    if plain and plain not in self._dirty_plain:
                        self._neighbor_boundary_plain.add(plain)

    @staticmethod
    def _item_in_pages(item: Mapping[str, Any], pages: set[int]) -> bool:
        raw_pages = item.get("pages")
        if isinstance(raw_pages, list) and raw_pages:
            return any(int(p) in pages for p in raw_pages)
        return int(item.get("page") or 0) in pages

    def _effective_answer(self, row_key: str) -> str:
        if row_key in self._answers_by_row_key:
            return self._answers_by_row_key[row_key]
        item = self._items_by_key.get(row_key) or {}
        return str(item.get("styled_translation") or "")

    def _filter_window(self, row_keys: list[str]) -> list[str]:
        in_win = [
            rk for rk in row_keys
            if rk in self._items_by_key and self._item_in_pages(self._items_by_key[rk], self._window_pages)
        ]
        return in_win or row_keys

    def __call__(self, kind: str, text: str, meta: Mapping[str, Any] | None = None) -> str:
        with self._lock:
            self.calls += 1
        if kind != "plain":
            raise StrictLookupMissError(f"unexpected_{kind}_call")

        mode = str((meta or {}).get("mode") or "")
        # 第 1 级：批指纹精确命中（覆盖同页/跨页同文异译）
        if mode == "batch" and meta is not None:
            raw_inputs = meta.get("batch_inputs")
            if isinstance(raw_inputs, list) and raw_inputs:
                fp = (tuple(str(x) for x in raw_inputs), int(meta.get("batch_pos") or 0), text)
                rk = self._by_fingerprint.get(fp)
                if rk is not None:
                    with self._lock:
                        self.hits += 1
                    return self._effective_answer(rk)

        # 第 2 级：上下文属性命中（text + layout_label + local_title）
        if meta is not None and (meta.get("layout_label") or meta.get("local_title")):
            ctx_key = (text, str(meta.get("layout_label") or ""), str(meta.get("local_title") or ""))
            ctx_cands = self._filter_window(self._by_context.get(ctx_key, []))
            if ctx_cands:
                unique = {self._effective_answer(rk) for rk in ctx_cands}
                if len(unique) == 1:
                    with self._lock:
                        self.hits += 1
                    return next(iter(unique))

        # 第 3 级：原文 / fallback_source 精确命中
        cands = self._filter_window(self._by_source.get(text, []))
        if cands:
            unique = {self._effective_answer(rk) for rk in cands}
            if len(unique) == 1:
                with self._lock:
                    self.hits += 1
                return next(iter(unique))
            dirty_cands = [
                rk for rk in cands
                if rk in self._items_by_key and self._item_in_pages(self._items_by_key[rk], self._dirty_pages)
            ]
            dirty_unique = {self._effective_answer(rk) for rk in dirty_cands}
            # Wave B single_item 回退（如用户点 KEEP_SOURCE 触发单段重问）：无批指纹，
            # 若脏页中仅存在一种有效译文且与原文相同（或明显偏离），可确定性命中脏页译文。
            if mode == "single" and len(dirty_unique) == 1:
                with self._lock:
                    self.hits += 1
                return next(iter(dirty_unique))
            if dirty_cands:
                raise AmbiguousLookupError(f"ambiguous_lookup: {text[:80]!r}")
            # 仅属于非脏邻居页的重复句：该页会被丢弃，取首项安全通过
            with self._lock:
                self.hits += 1
            return self._effective_answer(cands[0])

        # 初始排版阶段曾走过 fallback 的段落译文
        if text in self._fallback_answers:
            with self._lock:
                self.hits += 1
            return self._fallback_answers[text]

        # 第 4 级：非脏邻居页外边界样式漂移容错（该页写回后丢弃，绝不进入输出 PDF）
        if self._is_subwindow:
            plain = _plain(text)
            if plain and plain in self._neighbor_boundary_plain and plain not in self._dirty_plain:
                with self._lock:
                    self.neighbor_tolerated += 1
                return text

        raise StrictLookupMissError(f"strict_lookup_miss: {text[:80]!r}")
