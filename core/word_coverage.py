"""Word coverage detection and position-based untranslated-only writing."""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from docx import Document

from core.language_registry import get_target_lang_display
from core.mixed_language import (
    MIXED_MARK_FOREIGN_NOISE,
    MIXED_MARK_UNRESOLVED,
)
from core.translation_coverage import (
    ALREADY_WRITTEN,
    COVERAGE_AMBIGUOUS,
    COVERAGE_COVERED,
    COVERAGE_IGNORED,
    COVERAGE_SOURCE_ONLY,
    TRANSLATION_LABELS,
    CoverageUnit,
    clean_coverage_text,
    is_same_number,
    is_unrelated_number,
    coverage_summary,
    has_incidental_cjk,
    join_lines,
    looks_like_source_text,
    looks_like_target_text,
    looks_like_translation_of,
    non_empty_lines,
    residual_cjk_fragments,
    split_existing_bilingual_text,
)
from core.bilingual_writer import bilingual_output_name
from core.word_code import code_only_texts
from core.word_layout_fixes import apply_east_asian_language, loosen_row_height
from core.word_revisions import (
    REVISION_MODE_SKIP,
    REVISION_MODE_TRANSLATE,
    normalize_revision_mode,
    paragraph_coverage_text,
    paragraph_has_revisions,
    renumber_duplicate_revision_ids,
)
from core.word_document import (
    EXISTING_HIGHLIGHT_POLICY_SKIP,
    MarkedWriter,
    WordFrontMatterBoundary,
    _append_translation_to_cell,
    _apply_content_control_translations,
    _apply_revision_translations,
    _revision_layout,
    translated_revision_units,
    _atomic_docx_writer,
    _replace_cell_text,
    _apply_cell_review_mark,
    _apply_paragraph_review_mark,
    _apply_story_translations,
    _cell_has_review_highlight,
    _cell_text_paragraphs,
    _copy_math_to_translation,
    _ensure_owner_writable,
    _insert_translation_paragraph_after,
    _is_toc_or_field_paragraph,
    _iter_cell_direct_paragraphs,
    _iter_unique_table_cells,
    _normalize_existing_highlight_policy,
    _normalize_review_mark_colors,
    _normalize_review_marks,
    _normalize_word_output_name,
    _paragraph_has_review_highlight,
    _paragraph_source_text,
    _paragraph_has_field,
    _replace_paragraph_text,
    _replace_paragraph_text_around_fields,
    apply_header_footer_translations,
    marked_source,
    report_unbound_controls,
    translate_numbering_formats,
    log_story_summary,
    _review_mark_highlight_values,
    _sanitize_filename_fragment,
    existing_translation_labels,
    find_word_front_matter_boundary,
)
from core.markup_wrappers import save_document, unwrap_wrapper_tags

# "未请求前置内容保护"时的占位边界：found 恒为 False，因此下面的分类逻辑天然
# 不会保护任何段落或表格——不需要另外一个 if protect_front_matter 分支。
_NO_FRONT_MATTER_PROTECTION = WordFrontMatterBoundary(body_start_index=None)

# unit.data 里的标记：「修订一起翻译」时这一处（含修订的段落、含修订的单元格）由修订
# 那一路判断和写回（core/word_revisions.py），常规补译不碰它。
REVISION_OWNED = "revision_owned"


def _front_matter_or_none(front_matter: WordFrontMatterBoundary) -> WordFrontMatterBoundary | None:
    """保护开着就传边界（哪怕没找到正文标题：封面页控件照样要保护），关着传 None。"""
    return None if front_matter is _NO_FRONT_MATTER_PROTECTION else front_matter


@dataclass
class WordCoveragePlan:
    path: Path
    units: list[CoverageUnit]
    front_matter: WordFrontMatterBoundary = field(default_factory=lambda: _NO_FRONT_MATTER_PROTECTION)

    @property
    def ordinary_units(self) -> list[CoverageUnit]:
        """常规补译负责的位置：去掉「修订一起翻译」时归修订那一路的段落和单元格。"""
        return [unit for unit in self.units if not unit.data.get(REVISION_OWNED)]

    @property
    def source_units(self) -> list[CoverageUnit]:
        return [unit for unit in self.ordinary_units if unit.status == COVERAGE_SOURCE_ONLY]

    @property
    def residual_units(self) -> list[CoverageUnit]:
        """Covered positions whose translation still carries a few CJK characters."""
        return [unit for unit in self.units if unit.data.get("residual_cjk")]

    @property
    def source_texts(self) -> list[str]:
        seen: set[str] = set()
        texts: list[str] = []
        for unit in self.source_units:
            source = unit.source_text.strip()
            if source and source not in seen:
                seen.add(source)
                texts.append(source)
        return texts

    @property
    def summary(self) -> dict[str, int]:
        return coverage_summary(self.units)


def build_word_coverage_plan(
    path: str | Path,
    *,
    target_lang: str,
    source_lang: str = "zh",
    protect_front_matter: bool = False,
    revision_mode: str = REVISION_MODE_SKIP,
) -> WordCoveragePlan:
    """Classify app-style bilingual Word content by coverage status.

    ``revision_mode`` 要和这一趟写回用的一致：「修订一起翻译」时，含修订的段落和单元格
    由修订那一路逐段判断、逐段补译，计划里标成 :data:`REVISION_OWNED`，不进
    ``source_units``——否则这些位置的原文会被常规补译再送一次，译文却用不上（#285）。
    """
    source_path = Path(path)
    doc = unwrap_wrapper_tags(Document(str(source_path)))
    front_matter = (
        find_word_front_matter_boundary(doc)
        if protect_front_matter
        else _NO_FRONT_MATTER_PROTECTION
    )
    revisions = _revision_layout(doc, revision_mode, _front_matter_or_none(front_matter))
    owned = frozenset(revisions.paragraphs | revisions.cells)
    units: list[CoverageUnit] = []
    units.extend(
        _classify_body_paragraphs(
            doc,
            target_lang=target_lang,
            source_lang=source_lang,
            front_matter=front_matter,
            owned=owned,
        )
    )
    units.extend(
        _classify_table_cells(
            doc,
            target_lang=target_lang,
            source_lang=source_lang,
            front_matter=front_matter,
            owned=owned,
        )
    )
    units.extend(
        _classify_content_control_paragraphs(
            doc,
            target_lang=target_lang,
            source_lang=source_lang,
            front_matter=front_matter,
            owned=owned,
        )
    )
    return WordCoveragePlan(path=source_path, units=_ignore_code(doc, units), front_matter=front_matter)


def _ignore_code(doc, units: list[CoverageUnit]) -> list[CoverageUnit]:
    """代码段（整段等宽字体）本来就原样保留、不送翻（core/word_code.py），不算漏翻。"""
    code = code_only_texts(doc)
    if not code:
        return units
    return [
        replace(unit, status=COVERAGE_IGNORED, reason="代码（整段等宽字体）原样保留。")
        if unit.status == COVERAGE_SOURCE_ONLY and unit.source_text in code
        else unit
        for unit in units
    ]


def _classify_content_control_paragraphs(
    doc: Document,
    *,
    target_lang: str,
    source_lang: str,
    front_matter: WordFrontMatterBoundary = _NO_FRONT_MATTER_PROTECTION,
    owned: frozenset = frozenset(),
) -> list[CoverageUnit]:
    """内容控件里的段落：补译时和正文段落同一套判定。

    控件里的段落不在 ``doc.paragraphs`` 里，覆盖率计划按 body 下标定位也就找不到它们；
    不单独列一遍的话，补译会跳过这些格子——它们本来就住在表单里，用户最容易只看到
    正文翻好、格子里还是原文。定位用 ``content_control[i].paragraph[j]``，写回同一套。

    和正文一样成对判定：原文段后面紧跟着一段译文就算已译，那段译文也不再单独算。
    逐段各判各的话，双语版式里每个原文段都会被报成「未翻译」。封面页控件在「保护封面」
    时整个不算（和写回时同一条边界）。
    """
    from core.word_revisions import (
        content_control_paragraph_entries,
        front_matter_start,
        paragraph_coverage_text,
        toc_controls,
    )

    body = doc.element.body
    entries = content_control_paragraph_entries(
        body,
        excluded=toc_controls(body),
        parent=doc._body,
        front_matter_start=front_matter_start(doc, front_matter),
        protect_cover=front_matter is not _NO_FRONT_MATTER_PROTECTION,
    )
    units: list[CoverageUnit] = []
    consumed: set[int] = set()
    for position, (paragraph, control_index, paragraph_index) in enumerate(entries):
        if position in consumed:
            continue
        text = _paragraph_source_text(paragraph)
        if not clean_coverage_text(text):
            continue
        location = f"content_control[{control_index}].paragraph[{paragraph_index}]"
        data: dict = {"control_index": control_index, "paragraph_index": paragraph_index}
        if paragraph._p in owned:
            data[REVISION_OWNED] = True
        if _is_toc_or_field_paragraph(paragraph):
            continue
        if looks_like_source_text(text, source_lang=source_lang, target_lang=target_lang):
            following = entries[position + 1] if position + 1 < len(entries) else None
            next_text = (
                paragraph_coverage_text(following[0])
                if following is not None and following[1] == control_index
                else ""
            )
            if next_text and looks_like_translation_of(
                text, next_text, source_lang=source_lang, target_lang=target_lang
            ):
                _mark_residual_cjk(
                    data,
                    next_text,
                    target_lang=target_lang,
                    location=f"content_control[{control_index}].paragraph[{following[2]}]",
                    index=following[2],
                )
                if labels := existing_translation_labels([paragraph]):
                    data[TRANSLATION_LABELS] = labels
                units.append(
                    CoverageUnit(
                        source_text=text,
                        target_text=next_text,
                        status=COVERAGE_COVERED,
                        location=location,
                        kind="content_control",
                        section_path="内容控件",
                        reason="内容控件里的下一段为目标语言译文。",
                        data=data,
                    )
                )
                consumed.add(position + 1)
                continue
            units.append(
                CoverageUnit(
                    source_text=text,
                    status=COVERAGE_SOURCE_ONLY,
                    location=location,
                    kind="content_control",
                    section_path="内容控件",
                    reason="内容控件里的段落是源语言文本，未识别到目标语言译文。",
                    data=data,
                )
            )
        elif looks_like_target_text(text, source_lang=source_lang, target_lang=target_lang):
            units.append(
                CoverageUnit(
                    source_text="",
                    target_text=text,
                    status=COVERAGE_IGNORED,
                    location=location,
                    kind="content_control",
                    section_path="内容控件",
                    reason="内容控件里的段落疑似目标语言译文，默认跳过。",
                    data=data,
                )
            )
        else:
            units.append(
                CoverageUnit(
                    source_text=text,
                    status=COVERAGE_IGNORED,
                    location=location,
                    kind="content_control",
                    section_path="内容控件",
                    reason="内容控件里的段落不符合补译候选规则。",
                    data=data,
                )
            )
    return units


def coverage_marked_sources(source, plan: WordCoveragePlan) -> dict[str, tuple[str, dict[int, str]]]:
    """待补位置里带段内局部格式（上标、加粗、链接、公式）的：原文 → (带标记原文, 占位符说明)。

    补译、续译和整份翻译用同一套标记；不带的话「10⁵」写回就成了「105」。``source`` 是路径或已打开的文档。"""
    doc = unwrap_wrapper_tags(Document(str(source))) if isinstance(source, (str, os.PathLike)) else source
    paragraphs = list(doc.paragraphs)
    cells = [cell for table in doc.tables for cell in _iter_unique_table_cells(table)]
    found: dict[str, tuple[str, dict[int, str]]] = {}
    for unit in plan.source_units:
        text = unit.source_text.strip()
        if text in found:
            continue
        entry = None
        if unit.kind == "paragraph":
            entry = marked_source(paragraphs[unit.data["paragraph_index"]], text)
        elif unit.kind == "table_cell":
            entry = marked_source(cells[unit.data["cell_index"]], text)
        if entry is not None:
            found[text] = entry
    return found


@_atomic_docx_writer
def write_untranslated_docx(
    *,
    source_path: str | Path,
    output_dir: str | Path,
    plan: WordCoveragePlan,
    translations: dict[str, str],
    target_lang: str,
    source_lang: str = "zh",
    output_name: str | None = None,
    review_marks: dict[str, str] | None = None,
    review_mark_colors: dict[str, str] | None = None,
    existing_highlight_policy: str = EXISTING_HIGHLIGHT_POLICY_SKIP,
    log_callback=None,
    translate_headers_footers: bool = False,
    output_translation_only: bool = False,
    issue_callback=None,
    revision_mode: str = "skip",
    revision_callback=None,
    failed_sources: set[str] | frozenset[str] = frozenset(),
    marked_translations: dict[str, tuple[str, str]] | None = None,
    formula_flags: dict[str, list[tuple[int, int, int]]] | None = None,
    numbering_templates: dict[str, str] | None = None,
) -> Path:
    """Copy a Word document and insert translations only at source-only positions.

    ``translate_headers_footers``：页眉页脚不在覆盖率计划里（计划只按正文段落和表格
    单元格的下标定位），要单独写一趟；重复追加由 ``apply_header_footer_translations``
    自己挡（原文后面已经有同一句译文就跳过），补译重跑不会越接越长。

    内容控件和未接受的修订同样不在覆盖率计划里，和页眉页脚一样单独写一趟；
    ``revision_mode`` 见 core/word_revisions.py。

    ``marked_translations`` / ``formula_flags`` / ``numbering_templates`` 同 ``write_bilingual_docx``：
    段内格式按标记还原；只输出译文时编号格式里的字（「第%1条」）换成译好的。
    """
    source_path = Path(source_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    review_mark_map = _normalize_review_marks(
        review_marks=review_marks,
        review_highlight_sources=None,
        review_highlight_color="",
    )
    review_color_map = _normalize_review_mark_colors(review_mark_colors)
    highlight_policy = _normalize_existing_highlight_policy(existing_highlight_policy)

    lang_display = _sanitize_filename_fragment(
        get_target_lang_display(target_lang, include_optional=True)
    )
    source_output_name = _normalize_word_output_name(output_name or source_path.name)
    out_path = output_dir / bilingual_output_name(
        source_output_name, lang_display, translation_only=output_translation_only
    )
    shutil.copy2(source_path, out_path)
    _ensure_owner_writable(out_path)

    doc = unwrap_wrapper_tags(Document(str(out_path)))
    body_paragraphs = list(doc.paragraphs)
    table_cells = [
        cell
        for table in doc.tables
        for cell in _iter_unique_table_cells(table)
    ]
    front_matter = _front_matter_or_none(plan.front_matter)
    # 「修订一起翻译」时含修订的段落由修订那一趟接手，下面的常规补译跳过它们。
    revisions = _revision_layout(doc, revision_mode, front_matter)
    translated_revisions = translated_revision_units(
        doc,
        revisions,
        mode=revision_mode,
        include_headers_footers=translate_headers_footers,
        target_lang=target_lang,
        source_lang=source_lang,
    )
    if output_translation_only and numbering_templates:
        translate_numbering_formats(doc, plan.front_matter, numbering_templates, target_lang=target_lang)
    marked_writer = MarkedWriter(doc, marked_translations, formula_flags, target_lang=target_lang, issue_callback=issue_callback)

    paragraph_insertions = 0
    table_insertions = 0
    highlight_count = 0
    highlight_skip_count = 0
    for unit in reversed(plan.source_units):
        source_text = unit.source_text.strip()
        translation = str(translations.get(source_text) or "").strip()
        review_mark = review_mark_map.get(source_text)
        if not translation or translation.casefold() == source_text.casefold():
            continue
        kind = str(unit.kind or "")
        if kind == "paragraph":
            index = int(unit.data.get("paragraph_index", -1))
            if index < 0 or index >= len(body_paragraphs):
                continue
            paragraph = body_paragraphs[index]
            if _paragraph_source_text(paragraph) != source_text:
                continue
            if revisions.skips_paragraph(paragraph._p):
                continue
            translation_paragraph = None
            already_written = bool(unit.data.get(ALREADY_WRITTEN))
            marked = marked_writer.prepare(paragraph, source_text, translation, unit.location)
            if already_written:
                # 续译底稿里紧挨着的下一段就是这条译文，不再插；复核标记照样涂在它上面。
                translation_paragraph = body_paragraphs[index + 1]
            elif output_translation_only and marked and not _paragraph_has_field(paragraph) and marked.replace_source():
                pass
            elif output_translation_only and not _paragraph_has_field(paragraph):
                _replace_paragraph_text(paragraph, translation, target_lang=target_lang)
            elif output_translation_only and _replace_paragraph_text_around_fields(
                paragraph, translation, target_lang=target_lang
            ):
                pass
            else:
                translation_paragraph = _insert_translation_paragraph_after(
                    paragraph, translation, target_lang=target_lang
                )
                if not (marked and marked.write_translation(translation_paragraph)):
                    _copy_math_to_translation([paragraph], translation_paragraph)
            paragraph_insertions += not already_written
            if review_mark:
                # 原文段和刚插进去的译文段都涂上：用户在文档里翻到哪一边都看得见。
                marked = _apply_paragraph_review_mark(
                    paragraph,
                    review_mark,
                    highlight_policy,
                    review_color_map,
                )
                if translation_paragraph is not None:
                    _apply_paragraph_review_mark(
                        translation_paragraph,
                        review_mark,
                        highlight_policy,
                        review_color_map,
                    )
                if marked:
                    highlight_count += 1
                else:
                    highlight_skip_count += 1
        elif kind == "table_cell":
            index = int(unit.data.get("cell_index", -1))
            if index < 0 or index >= len(table_cells):
                continue
            cell = table_cells[index]
            if revisions.skips_cell(cell._tc):
                continue
            # 复核打回的单元格里还留着那条可疑译文，格子的文字和 source_text 对不上，
            # 认分类时记下的完整文字。译文照旧追加在格子末尾——旧的那条留着，删不删
            # 得由人对着原件定（报告里已经写明并上了底色）。
            expected = str(unit.data.get("cell_text") or source_text)
            if _cell_coverage_text(
                cell, source_lang=source_lang, target_lang=target_lang
            ) not in {source_text, expected}:
                continue
            already_written = bool(unit.data.get(ALREADY_WRITTEN))
            marked = marked_writer.prepare(cell, source_text, translation, unit.location)
            if output_translation_only and marked and marked.replace_source():
                pass
            elif output_translation_only:
                _replace_cell_text(cell, translation, target_lang=target_lang)
            elif not already_written:
                sources = _cell_text_paragraphs(cell)
                translation_paragraph = _append_translation_to_cell(cell, translation, target_lang=target_lang)
                if not (marked and marked.write_translation(translation_paragraph)):
                    _copy_math_to_translation(sources, translation_paragraph)
            loosen_row_height(cell)
            table_insertions += not already_written
            if review_mark:
                if _apply_cell_review_mark(
                    cell,
                    review_mark,
                    highlight_policy,
                    review_color_map,
                ):
                    highlight_count += 1
                else:
                    highlight_skip_count += 1

    header_footer_insertions = (
        apply_header_footer_translations(
            doc,
            translations,
            target_lang=target_lang,
            source_lang=source_lang,
            output_translation_only=output_translation_only,
            skip_revisions=normalize_revision_mode(revision_mode) == REVISION_MODE_TRANSLATE,
        )
        if translate_headers_footers
        else 0
    )
    # 文本框和脚注/尾注同样不在覆盖率计划里：只补后面还没跟着译文的段落。
    story_stats = _apply_story_translations(
        doc,
        translations,
        target_lang=target_lang,
        source_lang=source_lang,
        output_translation_only=output_translation_only,
        untranslated_only=True,
        include_headers_footers=translate_headers_footers,
        skip_revisions=normalize_revision_mode(revision_mode) == REVISION_MODE_TRANSLATE,
        review_mark_map=review_mark_map,
        highlight_policy=highlight_policy,
        review_color_map=review_color_map,
        issue_callback=issue_callback,
    )
    highlight_count += story_stats.highlight_count
    highlight_skip_count += story_stats.highlight_skip_count

    content_control_insertions = _apply_content_control_translations(
        doc,
        translations,
        target_lang=target_lang,
        source_lang=source_lang,
        output_translation_only=output_translation_only,
        untranslated_only=True,
        front_matter=front_matter,
        layout=revisions,
    )
    revision_stats = _apply_revision_translations(
        doc,
        translations,
        target_lang=target_lang,
        source_lang=source_lang,
        mode=revision_mode,
        untranslated_only=True,
        output_translation_only=output_translation_only,
        front_matter=front_matter,
        layout=revisions,
        already_translated=translated_revisions,
        failed_sources=failed_sources,
        include_headers_footers=translate_headers_footers,
        measured_boxes=story_stats.deferred,
        issue_callback=issue_callback,
    )
    if revision_callback is not None:
        revision_callback(revision_stats)
    report_unbound_controls(doc, issue_callback)

    apply_east_asian_language(doc, target_lang)
    renumber_duplicate_revision_ids(doc)
    save_document(doc, out_path)
    from core.word_charts import write_charts_after_save

    write_charts_after_save(
        out_path,
        translations,
        target_lang=target_lang,
        source_lang=source_lang,
        translation_only=output_translation_only,
        untranslated_only=True,
        log_callback=log_callback,
    )
    if log_callback:
        highlight_summary = ""
        if review_mark_map:
            highlight_summary = f"，复核标记 {highlight_count}"
            if highlight_skip_count:
                highlight_summary += f"，跳过已有标记 {highlight_skip_count}"
        # 开关开着就报数，哪怕是 0——用户要能从日志分辨"没有可翻的页眉"和"这一趟没做"。
        header_footer_summary = (
            f"，页眉页脚 {header_footer_insertions}" if translate_headers_footers else ""
        )
        log_callback(
            f"[OK] 已输出：{out_path.name}（补译段落 {paragraph_insertions}，"
            f"表格单元格 {table_insertions}{header_footer_summary}{highlight_summary}）"
        )
        log_story_summary(log_callback, out_path.name, story_stats)
        if content_control_insertions:
            log_callback(f"  → {out_path.name}：已补译内容控件 {content_control_insertions} 段")
        if revision_stats.tracked_change_count:
            log_callback(f"  → {out_path.name}：{revision_stats.describe()}")
    return out_path


def apply_coverage_review_marks(
    output_path: str | Path,
    *,
    plan: WordCoveragePlan,
    review_mark_colors: dict[str, str] | None = None,
    existing_highlight_policy: str = EXISTING_HIGHLIGHT_POLICY_SKIP,
) -> int:
    """把「成品文档体检」查出来的需复核位置，直接涂到成品文档上。

    报告里每写一条「需人工复核」，文件里就该有一处看得见的标记——否则用户拿到
    一张几十条的清单，却要自己在几百页里翻。体检只能在成品文档上做（要看的正是
    写完之后的结果），所以这一趟是"写完再涂"：按下标（段落序号／单元格序号）定位，
    不靠文字匹配，段落对里残留中文的那一段也能精确涂到。

    返回涂上的位置数。
    """
    output_path = Path(output_path)
    source_units = plan.source_units
    residual_units = plan.residual_units
    if not source_units and not residual_units:
        return 0

    color_map = _normalize_review_mark_colors(review_mark_colors)
    highlight_policy = _normalize_existing_highlight_policy(existing_highlight_policy)
    own_highlights = _review_mark_highlight_values(color_map)

    doc = unwrap_wrapper_tags(Document(str(output_path)))
    body_paragraphs = list(doc.paragraphs)
    table_cells = [
        cell
        for table in doc.tables
        for cell in _iter_unique_table_cells(table)
    ]

    marked = 0
    for unit, mark, index_key in (
        # 未译源文 → unresolved 色；译文里只残留零星中文（章节序号、单个汉字、日期片段
        # 都见过）是更轻的问题，换 foreign_noise 色，用户一眼分得清"整段没翻"和
        # "翻好了但留了几个字"。
        *((unit, MIXED_MARK_UNRESOLVED, None) for unit in source_units),
        *((unit, MIXED_MARK_FOREIGN_NOISE, "residual_index") for unit in residual_units),
    ):
        kind = str(unit.kind or "")
        if kind == "paragraph":
            raw_index = unit.data.get(index_key) if index_key else None
            if raw_index is None:
                raw_index = unit.data.get("paragraph_index", -1)
            index = int(raw_index)
            if index < 0 or index >= len(body_paragraphs):
                continue
            paragraph = body_paragraphs[index]
            if _paragraph_has_review_highlight(paragraph, own_highlights):
                continue
            if _apply_paragraph_review_mark(
                paragraph,
                mark,
                highlight_policy,
                color_map,
            ):
                marked += 1
        elif kind == "table_cell":
            index = int(unit.data.get("cell_index", -1))
            if index < 0 or index >= len(table_cells):
                continue
            cell = table_cells[index]
            if _cell_has_review_highlight(cell, own_highlights):
                continue
            if _apply_cell_review_mark(
                cell,
                mark,
                highlight_policy,
                color_map,
            ):
                marked += 1

    if marked:
        with tempfile.TemporaryDirectory(prefix=".word-staging-", dir=output_path.parent) as stage_dir:
            staged_path = Path(stage_dir) / output_path.name
            save_document(doc, staged_path)
            Document(str(staged_path))
            os.replace(staged_path, output_path)
    return marked


def _mark_residual_cjk(
    data: dict,
    target_text: str,
    *,
    target_lang: str,
    location: str,
    index: int | None = None,
) -> None:
    """Record the CJK left inside an accepted translation, for a softer report item."""
    if not has_incidental_cjk(target_text, target_lang=target_lang):
        return
    fragments = residual_cjk_fragments(target_text)
    if not fragments:
        return
    data["residual_cjk"] = fragments
    data["residual_location"] = location
    data["residual_text"] = clean_coverage_text(target_text)
    # 残留位置往往不是这个单元本身：段落对里，残中文的是"下一段"那条译文。
    # 记下它的下标，写完体检那一趟才涂得准——否则只能拿文字去猜。
    if index is not None:
        data["residual_index"] = index


def _classify_body_paragraphs(
    doc: Document,
    *,
    target_lang: str,
    source_lang: str,
    front_matter: WordFrontMatterBoundary = _NO_FRONT_MATTER_PROTECTION,
    owned: frozenset = frozenset(),
) -> list[CoverageUnit]:
    units: list[CoverageUnit] = []
    paragraphs = list(doc.paragraphs)
    consumed_targets: set[int] = set()
    index = 0
    while index < len(paragraphs):
        paragraph = paragraphs[index]
        text = _paragraph_source_text(paragraph)
        location = f"body.paragraph[{index}]"
        data: dict = {"paragraph_index": index}
        if paragraph._p in owned:
            data[REVISION_OWNED] = True
        if not text:
            index += 1
            continue
        if _is_toc_or_field_paragraph(paragraph):
            units.append(
                CoverageUnit(
                    source_text=text,
                    status=COVERAGE_IGNORED,
                    location=location,
                    kind="paragraph",
                    reason="目录或域段落默认跳过。",
                    data=data,
                )
            )
            index += 1
            continue
        if index in consumed_targets:
            index += 1
            continue
        if index in front_matter.protected_paragraph_indices:
            units.append(
                CoverageUnit(
                    source_text=text,
                    status=COVERAGE_IGNORED,
                    location=location,
                    kind="paragraph",
                    reason="前置内容保护：正文标题之前的封面/目录/前言默认跳过。",
                    data=data,
                )
            )
            index += 1
            continue
        if looks_like_source_text(text, source_lang=source_lang, target_lang=target_lang):
            next_index = index + 1
            # 「修订一起翻译」写出的译文段可能整段都在修订里，按接受修订后的文字认。
            next_text = (
                paragraph_coverage_text(paragraphs[next_index])
                if next_index < len(paragraphs)
                else ""
            )
            if next_text and looks_like_translation_of(
                text,
                next_text,
                source_lang=source_lang,
                target_lang=target_lang,
            ):
                _mark_residual_cjk(
                    data,
                    next_text,
                    target_lang=target_lang,
                    location=f"body.paragraph[{next_index}]",
                    index=next_index,
                )
                if labels := existing_translation_labels([paragraph]):
                    data[TRANSLATION_LABELS] = labels
                units.append(
                    CoverageUnit(
                        source_text=text,
                        target_text=next_text,
                        status=COVERAGE_COVERED,
                        location=location,
                        kind="paragraph",
                        reason="下一段为目标语言译文。",
                        data=data,
                    )
                )
                consumed_targets.add(next_index)
                index += 2
                continue
            units.append(
                CoverageUnit(
                    source_text=text,
                    status=COVERAGE_SOURCE_ONLY,
                    location=location,
                    kind="paragraph",
                    reason="源语言段落后未发现紧邻目标语言译文。",
                    data=data,
                )
            )
            index += 1
            continue
        if looks_like_target_text(text, source_lang=source_lang, target_lang=target_lang):
            _mark_residual_cjk(
                data, text, target_lang=target_lang, location=location, index=index
            )
            units.append(
                CoverageUnit(
                    source_text="",
                    target_text=text,
                    status=COVERAGE_IGNORED,
                    location=location,
                    kind="paragraph",
                    reason="段落疑似目标语言译文，默认跳过。",
                    data=data,
                )
            )
            index += 1
            continue
        units.append(
            CoverageUnit(
                source_text=text,
                status=COVERAGE_IGNORED,
                location=location,
                kind="paragraph",
                reason="段落不符合补译候选规则。",
                data=data,
            )
        )
        index += 1
    return units


def _classify_table_cells(
    doc: Document,
    *,
    target_lang: str,
    source_lang: str,
    front_matter: WordFrontMatterBoundary = _NO_FRONT_MATTER_PROTECTION,
    owned: frozenset = frozenset(),
) -> list[CoverageUnit]:
    units: list[CoverageUnit] = []
    cell_index = 0
    for table_index, table in enumerate(doc.tables):
        protect_table = table_index in front_matter.protected_table_indices
        for cell in _iter_unique_table_cells(table):
            text = _cell_coverage_text(cell, source_lang=source_lang, target_lang=target_lang)
            location = f"table[{table_index}].cell[{cell_index}]"
            # cell_text 是这一格当时的完整文字。补译复核会把「原文＋译文挤在同一格」
            # 的单元格打回重译，那种 unit 的 source_text 只是格子里的原文那一半，
            # 写入器拿它去核对格子会对不上（格里还有旧译文）——认这一条。
            data: dict = {
                "cell_index": cell_index,
                "table_index": table_index,
                "cell_text": text,
            }
            if cell._tc in owned:
                data[REVISION_OWNED] = True
            if protect_table and clean_coverage_text(text):
                unit = CoverageUnit(
                    source_text=text,
                    status=COVERAGE_IGNORED,
                    location=location,
                    kind="table_cell",
                    section_path="表格",
                    reason="前置内容保护：正文标题之前的表格（常见于封面）默认跳过。",
                    data=data,
                )
            else:
                unit = _classify_cell_text(
                    text,
                    location=location,
                    data=data,
                    source_lang=source_lang,
                    target_lang=target_lang,
                    has_revisions=any(
                        paragraph_has_revisions(paragraph._p)
                        for paragraph in _iter_cell_direct_paragraphs(cell)
                    ),
                )
            if unit is not None:
                if unit.status == COVERAGE_COVERED:
                    sources = _cell_source_paragraphs(cell, unit.source_text)
                    if labels := existing_translation_labels(sources):
                        data[TRANSLATION_LABELS] = labels
                units.append(unit)
            cell_index += 1
    return units


def _cell_source_paragraphs(cell, source_text: str) -> list:
    """单元格里属于原文的那几段（译文可能都在后面，也可能和原文交替）。"""
    remaining = non_empty_lines(source_text)
    paragraphs: list = []
    for paragraph in _cell_text_paragraphs(cell):
        lines = non_empty_lines(paragraph.text)
        if remaining[: len(lines)] == lines:
            paragraphs.append(paragraph)
            del remaining[: len(lines)]
    return paragraphs


def _is_translation_line(text: str, *, source_lang: str, target_lang: str) -> bool:
    return looks_like_target_text(
        text, source_lang=source_lang, target_lang=target_lang
    ) and not looks_like_source_text(text, source_lang=source_lang, target_lang=target_lang)


def _cell_coverage_text(cell, *, source_lang: str, target_lang: str) -> str:
    """覆盖率判定用的整格文字：各段原文，加上整段都在修订里的译文段。

    「修订一起翻译」写出的译文段，修改前、修改后两句译文差得多时整段是一删一增，
    普通读法读出来是空段，这一格就被认成「只有原文」（#285）。这种段按接受修订后的
    文字认——但只认译文：整段都在修订里的原文段，常规写回本来就不碰它（「跳过修订」
    时保持原样），算进来反而会让补译把修订里的字送去翻。
    """
    lines: list[str] = []
    for paragraph in _iter_cell_direct_paragraphs(cell):
        text = _paragraph_source_text(paragraph)
        if not text:
            revised = paragraph_coverage_text(paragraph)
            if revised and _is_translation_line(
                revised, source_lang=source_lang, target_lang=target_lang
            ):
                text = revised
        if text:
            lines.append(text)
    return "\n".join(lines).strip()


def _split_interleaved_cell_lines(
    lines: list[str], *, source_lang: str, target_lang: str, allow_missing: bool = False
) -> tuple[str, str] | None:
    """格子里「一段原文、一段译文」交替排：(原文各段, 译文各段)，不是这种排法返回 None。

    「修订一起翻译」时，带修订的格子逐段处理，每段原文下面紧跟它自己的译文
    （core/word_revisions.py）。整格判定只认「原文都在前、译文都在后」，认不出
    这种排法：续译前核对底稿时把这一格当成「源文件改过」，放弃上次结果整份重翻（#285）。

    ``allow_missing``：有的原文段后面还没有译文（上次中途停下、这一段没译成）也认。
    只对带修订的格子开——只有修订那一路会逐段写，普通格子里「中文、英文、中文」
    多半是原文本身就中英混排，拆开会把中间那行英文从原文里丢掉。
    """
    sources: list[str] = []
    targets: list[str] = []
    block: list[str] = []  # 最近一组连着的原文
    previous_is_source = False
    for line in lines:
        if previous_is_source and is_unrelated_number(sources[-1], line):
            sources.append(line)  # 原文自己的数字行，译文还在后面
            block.append(line)
        elif targets and not previous_is_source and is_unrelated_number("", line):
            # 译文下面的数字：上一组原文里有这一行，它是那一行的译文；没有，是原文自己的一行，不用翻，两边都算
            if not any(is_same_number(line, item) for item in block):
                sources.append(line)
            targets.append(line)
        elif _is_translation_line(line, source_lang=source_lang, target_lang=target_lang):
            if not previous_is_source:
                return None
            targets.append(line)
            previous_is_source = False
        elif looks_like_source_text(line, source_lang=source_lang, target_lang=target_lang):
            if previous_is_source and not allow_missing:
                return None
            block = [*block, line] if previous_is_source else [line]
            sources.append(line)
            previous_is_source = True
        else:
            return None
    if not targets or (previous_is_source and not allow_missing):
        return None
    return join_lines(sources), join_lines(targets)


def _classify_cell_text(
    text: str,
    *,
    location: str,
    data: dict,
    source_lang: str,
    target_lang: str,
    has_revisions: bool = False,
) -> CoverageUnit | None:
    cleaned = clean_coverage_text(text)
    if not cleaned:
        return None
    paragraph_lines = [line for line in cleaned.splitlines() if line.strip()]
    interleaved = _split_interleaved_cell_lines(
        paragraph_lines, source_lang=source_lang, target_lang=target_lang
    )
    if interleaved is not None:
        source, target = interleaved
        _mark_residual_cjk(
            data,
            target,
            target_lang=target_lang,
            location=location,
            index=data.get("cell_index"),
        )
        return CoverageUnit(
            source_text=source,
            target_text=target,
            status=COVERAGE_COVERED,
            location=location,
            kind="table_cell",
            section_path="表格",
            reason="表格单元格内每段原文后都跟着一段译文。",
            data=data,
        )
    split = split_existing_bilingual_text(
        join_lines(paragraph_lines),
        source_lang=source_lang,
        target_lang=target_lang,
    )
    if split is not None:
        source, target = split
        _mark_residual_cjk(
            data,
            target,
            target_lang=target_lang,
            location=location,
            index=data.get("cell_index"),
        )
        return CoverageUnit(
            source_text=source,
            target_text=target,
            status=COVERAGE_COVERED,
            location=location,
            kind="table_cell",
            section_path="表格",
            reason="表格单元格内已包含源文和目标语言译文。",
            data=data,
        )
    partial = (
        _split_interleaved_cell_lines(
            paragraph_lines, source_lang=source_lang, target_lang=target_lang, allow_missing=True
        )
        if has_revisions
        else None
    )
    if partial is not None:
        # 有的段已译、有的还没：原文半边记全部原文段（续译核对底稿时和源文件那一格
        # 对得上），状态是待补。「修订一起翻译」时这一格归修订那一路，只补没译的那几段。
        source, target = partial
        return CoverageUnit(
            source_text=source,
            target_text=target,
            status=COVERAGE_SOURCE_ONLY,
            location=location,
            kind="table_cell",
            section_path="表格",
            reason="表格单元格里有的段落已有译文，有的还没有。",
            data=data,
        )
    if looks_like_source_text(cleaned, source_lang=source_lang, target_lang=target_lang):
        return CoverageUnit(
            source_text=cleaned,
            status=COVERAGE_SOURCE_ONLY,
            location=location,
            kind="table_cell",
            section_path="表格",
            reason="表格单元格包含源语言文本，未识别到目标语言译文。",
            data=data,
        )
    if looks_like_target_text(cleaned, source_lang=source_lang, target_lang=target_lang):
        _mark_residual_cjk(
            data,
            cleaned,
            target_lang=target_lang,
            location=location,
            index=data.get("cell_index"),
        )
        return CoverageUnit(
            source_text="",
            target_text=cleaned,
            status=COVERAGE_IGNORED,
            location=location,
            kind="table_cell",
            section_path="表格",
            reason="表格单元格疑似目标语言译文，默认跳过。",
            data=data,
        )
    if len(paragraph_lines) > 1:
        return CoverageUnit(
            source_text=cleaned,
            status=COVERAGE_AMBIGUOUS,
            location=location,
            kind="table_cell",
            section_path="表格",
            reason="表格单元格无法可靠拆分源文和译文。",
            data=data,
        )
    return CoverageUnit(
        source_text=cleaned,
        status=COVERAGE_IGNORED,
        location=location,
        kind="table_cell",
        section_path="表格",
        reason="表格单元格不符合补译候选规则。",
        data=data,
    )
