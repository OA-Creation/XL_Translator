"""译文 PDF 的书签标题：翻成目标语言。

先沿用正文：标题和页面上翻好的一处文字相同，就用那处的译文，不问模型。剩下的整份一批交给统一核心
（``PdfBabelDocPagesMixin._translate_titles``），术语、「我的规则」、记忆库和续译记账与页面文字相同。

标题前面的编号（1.2、A.3、IV.）不送模型，原样放回。译文丢了数字或代号、复查没过、请求失败的，保留原标题：
书签没有地方标「待复核」。结果记在 ``PdfFileRecord.bookmark_titles``，单页重新生成、重开软件和续译都接着用。
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pypdfium2 as pdfium
from docx import Document
from loguru import logger

from core.formats.pdf.pdf_bilingual import split_number
from core.formats.pdf.pdf_models import SOURCE_TYPE_IMAGE, PdfFileRecord
from core.formats.pdf.pdf_navigation import read_bookmark_pages

if TYPE_CHECKING:
    from core.formats.pdf.pdf_models import _PreparedPdfFile

#: 单独一个整数也可能是数量（「3 Pumps」），不能拆开翻。
_COUNT = re.compile(r"\d+\s+")
_STYLE = re.compile(r"<\s*/?\s*style\b[^>]*>")   # 段落重排带的样式标记
_CHINESE_DIGITS = "零一二三四五六七八九"
_CODE = re.compile(r"\b[A-Z]+[-./]?\d[\w./-]*\b")


def _clean(text: Any) -> str:
    return " ".join(str(text or "").split())


def _keeps_codes(source: str, translation: str) -> bool:
    """数字和代号都还在。「Chapter 3」译成「第三章」也算在。"""
    written = {int(number) for number in re.findall(r"\d+", translation)}
    for number in re.findall(r"第([一二三四五六七八九十]+)", translation):
        tens, ten, ones = number.rpartition("十")
        written.add((_CHINESE_DIGITS.find(tens) or 1) * 10 * bool(ten) + _CHINESE_DIGITS.find(ones))
    return (all(int(number) in written for number in re.findall(r"\d+", source))
            and all(code in translation for code in _CODE.findall(source)))


def reuse_headings(titles: Mapping[str, int], pages: Mapping[int, Sequence[tuple[str, str]]]) -> dict[str, str]:
    """标题和页面上翻好的文字相同的，用那处的译文。``titles``：标题 → 跳去第几页（从 1 数，没有是 0）；
    ``pages``：第几页 → (原文, 译文)。同一句几处译法不同时，先用书签跳去的那一页的。
    数字或代号对不上的不用；去掉编号才相同的，排在整句相同的后面。"""
    whole: dict[int, dict[str, str]] = {0: {}}   # 0：整份文件里第一次出现的译法
    unnumbered: dict[int, dict[str, str]] = {0: {}}
    for number, pairs in sorted(pages.items()):
        for source, translation in pairs:
            source, translation = _clean(source), _clean(translation)
            if not translation or translation == source or not _keeps_codes(source, translation):
                continue
            for page in (number, 0):
                whole.setdefault(page, {}).setdefault(source, translation)
            prefix, rest = split_number(source)
            # 「1.2 Scope」也能给没写编号的书签「Scope」用；「3 Pumps」→「3 台水泵」拆开就不通了
            if prefix and not _COUNT.fullmatch(prefix) and translation.startswith(prefix):
                for page in (number, 0):
                    unnumbered.setdefault(page, {}).setdefault(rest, translation[len(prefix):])
    reused = {}
    for title, page in titles.items():
        prefix, rest = split_number(_clean(title))
        for before, text in (("", _clean(title)), (prefix, rest)):
            tables = (whole.get(page, {}), whole[0], unnumbered.get(page, {}), unnumbered[0])
            answer = next((table[text] for table in tables if text in table), "")
            if answer:
                reused[title] = before + answer
                break
    return reused


class PdfBookmarkTitlesMixin:
    # PdfImageTranslationRunner 提供（这里只写给类型检查看）
    _page_text_cache: dict[tuple[str, int], list[tuple[str, str]]]
    _page_text_contexts: dict[tuple[str, int], Any]
    _babeldoc_batches: dict[str, dict[str, dict[str, Any]]]
    _stop_event: Any
    _log: Any
    _translate_titles: Any
    _worth_translating_titles: Any
    _pdf_component_ready: Any

    def _translate_bookmark_titles(self, prepared_files: list[_PreparedPdfFile]) -> None:
        """页都翻完以后、生成文件以前。翻不成的保留原标题，文件照常生成。"""
        for prepared in prepared_files:
            record = prepared.record
            self._reuse_heading_titles(prepared)
            wanted = [title for title in self._bookmark_pages(record) if title not in record.bookmark_titles]
            wanted = [title for title in wanted if any(char.isalpha() for char in split_number(_clean(title))[1])]
            if wanted and not self._stop_event.is_set() and self._worth_translating_titles(record) and self._pdf_component_ready():
                try:
                    self._ask_for_titles(prepared, wanted)
                except Exception as exc:  # noqa: BLE001 - 书签标题翻不成不影响译文
                    logger.opt(exception=exc).warning("[PDF] 书签标题没能翻译")
                    self._log("WARN", f"[{record.name}] 书签标题没能翻译，保留原文，译文内容不受影响。")

    def _reuse_heading_titles(self, prepared: _PreparedPdfFile) -> None:
        """不问模型。单页重新生成以后也调用：标题跟着那一页的新译法走。"""
        record = prepared.record
        try:
            titles = self._bookmark_pages(record)
            if titles:
                # 换一份新的，不改原来那份：重新生成没成功时要退回去
                record.bookmark_titles = {**record.bookmark_titles,
                                          **reuse_headings(titles, self._translated_texts(prepared))}
        except Exception as exc:  # noqa: BLE001 - 同上
            logger.opt(exception=exc).warning("[PDF] 书签标题没能沿用正文的译法")

    def _bookmark_pages(self, record: PdfFileRecord) -> dict[str, int]:
        path = Path(record.source_copy_path or record.source_path)
        if record.source_type == SOURCE_TYPE_IMAGE or not path.is_file():
            return {}
        try:
            with closing(pdfium.PdfDocument(str(path))) as document:
                return read_bookmark_pages(document)
        except Exception as exc:  # noqa: BLE001 - 装配时读不出来会提示用户
            logger.debug(f"[PDF] 读不出书签标题：{exc!r}")
            return {}

    def _translated_texts(self, prepared: _PreparedPdfFile) -> dict[int, list[tuple[str, str]]]:
        """每页翻好、不用复核的（原文, 译文）。"""
        record, found = prepared.record, {}
        key = str(prepared.item.path)
        for page in record.pages:
            number = int(page.page_number)
            pairs = list(_manifest_pairs(page.inplace_pdf_path)) if page.inplace_status == "done" else []
            if not pairs:
                review = set(getattr(self._page_text_contexts.get((key, number)), "review_sources", ()))
                pairs = [pair for pair in self._page_text_cache.get((key, number), ()) if pair[0] not in review]
            found[number] = pairs
        for batch in self._babeldoc_batches.get(key, {}).values():
            review, answers = batch["review_by_source"], batch["answers"]
            for item in batch["collected_items"]:
                if item.text in answers and item.text not in review:
                    found.setdefault(int(item.page), []).append(
                        (_STYLE.sub("", item.text), _STYLE.sub("", answers[item.text])))
        for segment in record.word_segments:
            # 不知道要复核的是哪一段：有一条就都不沿用，改问核心。拆开拼入的（没有 whole）只记了自己那几页的条数，也不用
            if segment.get("status") == "done" and segment.get("whole") and not segment.get("issue_count"):
                found.setdefault(int(segment["first_page"]), []).extend(_word_pairs(Path(segment["docx_path"])))
        return found

    def _ask_for_titles(self, prepared: _PreparedPdfFile, titles: list[str]) -> None:
        record = prepared.record
        parts: dict[str, tuple[str, str]] = {}
        for title in titles:
            prefix, rest = split_number(_clean(title))
            parts[title] = ("", _clean(title)) if _COUNT.fullmatch(prefix) else (prefix, rest)
        outcome = self._translate_titles(prepared, list(dict.fromkeys(rest for _prefix, rest in parts.values())))
        if outcome is None:
            return
        kept = 0
        for title, (prefix, rest) in parts.items():
            answer = _clean(outcome.answers.get(rest))
            if answer and rest not in outcome.review_by_source and _keeps_codes(rest, answer):
                record.bookmark_titles[title] = prefix + answer
            else:
                kept += 1
                if answer:   # 问到了、不能用：重跑这一步时不再问一次
                    record.bookmark_titles[title] = title
        if kept:
            self._log("WARN", f"[{record.name}] {kept} 个书签标题没有得到可靠的译文，保留原文，译文内容不受影响。")


def _manifest_pairs(page_pdf: str) -> Iterator[tuple[str, str]]:
    """原位替换的一页：旁边的 ``manifest.json`` 里定下来写进去、没有复核标记的。"""
    path = Path(page_pdf).parent / "manifest.json"
    if not page_pdf or not path.is_file():
        return
    for row in json.loads(path.read_text(encoding="utf-8")).get("rows") or ():
        if (row.get("decision") == "write" and row.get("decision_reason") != "model_review_draft"
                and not row.get("key_info_review") and not row.get("term_review")):
            yield str(row.get("source_text") or ""), str(row.get("translation") or "")


def _word_pairs(translated: Path) -> list[tuple[str, str]]:
    """转 Word 的一段：转出来的 Word 和译好的那份，段落一一对应；数目对不上就不用。"""
    source = translated.with_name(translated.name.replace("_translated.docx", ".docx"))
    if source == translated or not source.is_file() or not translated.is_file():
        return []
    texts = [["".join(node.text or "" for node in paragraph.iter() if str(node.tag).endswith("}t"))
              for paragraph in Document(str(path)).element.body.iter() if str(paragraph.tag).endswith("}p")]
             for path in (source, translated)]
    return list(zip(*texts, strict=True)) if len(texts[0]) == len(texts[1]) else []
