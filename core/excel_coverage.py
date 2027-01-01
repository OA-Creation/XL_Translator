"""Excel coverage detection and position-based untranslated-only writing."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from core import bilingual_writer, xlsx_patcher
from core.language_registry import get_target_lang_display
from core.translation_coverage import (
    ALREADY_WRITTEN,
    COVERAGE_AMBIGUOUS,
    COVERAGE_COVERED,
    COVERAGE_IGNORED,
    COVERAGE_SOURCE_ONLY,
    CoverageUnit,
    clean_coverage_text,
    coverage_summary,
    looks_like_source_text,
    looks_like_target_text,
    split_existing_bilingual_text,
)


@dataclass
class ExcelCoveragePlan:
    path: Path
    units: list[CoverageUnit]
    sheet_count: int
    # 参与计划的分表名（不含上一轮克隆的「_原文」副本），按工作簿顺序。
    sheet_names: tuple[str, ...] = ()
    # 数值、日期、公式等不一定进入翻译单元，续译仍须核对。只存摘要，避免保留整张数值表。
    value_digest: bytes | None = None

    @property
    def source_units(self) -> list[CoverageUnit]:
        return [unit for unit in self.units if unit.status == COVERAGE_SOURCE_ONLY]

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


def build_excel_coverage_plan(
    path: str | Path,
    *,
    target_lang: str,
    source_lang: str = "zh",
    formula_display_value_backfill: bool = True,
    original_sheet_names: Iterable[str] = (),
) -> ExcelCoveragePlan:
    """Classify app-style bilingual Excel cells by coverage status.

    ``original_sheet_names``：给续译底稿建计划时传源文件的分表名。上一轮开着
    「翻译工作表名称」时，底稿里的母表已经改成译名，克隆出来的「报价单_原文」
    在底稿里找不到同名母表，单靠底稿自己的分表名认不出它是副本——整张原文表
    就被当成待译内容重翻一遍。传进来的分表一律照常计划，哪怕名字像副本（原文件
    自带「数据」和「数据_原文」）；不看内容猜它是不是副本，猜错会整张漏翻。
    """
    from core import openpyxl_compat, xlsx_tables

    source_path = Path(path)
    wb = openpyxl_compat.load_workbook(str(source_path), read_only=True, data_only=False)
    # 第二次 load 也会失败（同一个文件损坏、内存不够、被别的进程锁住），失败时
    # 第一个工作簿还开着——read_only 的 openpyxl 抱着 zip 文件句柄不放，异常一路
    # 抛出去就再没人关得掉它。Windows 上这个句柄还会让后续的改名/删除直接失败。
    try:
        wb_values = (
            openpyxl_compat.load_workbook(str(source_path), read_only=True, data_only=True)
            if formula_display_value_backfill
            else None
        )
    except BaseException:
        wb.close()
        raise
    units: list[CoverageUnit] = []
    # 同一段文字在整本工作簿里反复出现（下拉选项、状态词、双语成品里的整列译文）：
    # 判定只看文字本身，按文字记一次，不再每格重跑一遍语言判断。
    verdicts: dict[str, tuple[str, str, str, str]] = {}
    try:
        workbook_sheet_names = set(wb.sheetnames)
        sheet_order = {name: index for index, name in enumerate(wb.sheetnames)}
        originals = tuple(original_sheet_names)
        planned_sheet_names: list[str] = []
        values = hashlib.sha256()
        table_columns: dict[str, dict[str, str]] | None = None
        for ws in wb.worksheets:
            if is_copy_in_output(ws.title, sheet_order[ws.title], workbook_sheet_names, originals):
                continue
            planned_sheet_names.append(ws.title)
            # 公式格的显示值一次性读成内存映射。read_only 工作表的
            # ``ws[coord]`` 每次都要重新解析整张 sheet XML，逐格去问是 O(n²)：
            # 实测 1600 个公式格就要 7.7s，万级公式表直接卡到分钟级。
            values_by_coordinate = (
                _DisplayValues(wb_values[ws.title]) if wb_values is not None else None
            )
            for row in ws.iter_rows():
                for cell in row:
                    if cell.value is not None and cell.data_type not in ("s", "inlineStr", "str"):
                        # 按参与计划的表序定位，允许上次翻译过表名、另存了原文副本。
                        value = cell.value
                        if cell.data_type == "f":
                            # 上次的成品里「表格」的列名跟着标题格译过，按第几列比，不按列名比。
                            if table_columns is None:
                                table_columns = xlsx_tables.column_positions(source_path)
                            value = xlsx_tables.comparable_formula(value, table_columns)
                        entry = (len(planned_sheet_names), cell.coordinate, cell.data_type, value)
                        values.update(repr(entry).encode("utf-8"))
                    raw = _resolve_cell_text(
                        cell, values_by_coordinate, formula_display_value_backfill
                    )
                    if raw is None:
                        continue
                    unit = _classify_excel_cell(
                        raw,
                        sheet_name=ws.title,
                        coordinate=cell.coordinate,
                        source_lang=source_lang,
                        target_lang=target_lang,
                        is_formula=getattr(cell, "data_type", None) == "f",
                        formula_display_value_backfill=formula_display_value_backfill,
                        verdicts=verdicts,
                    )
                    if unit is not None:
                        units.append(unit)
        return ExcelCoveragePlan(
            path=source_path,
            units=units,
            sheet_count=len(wb.worksheets),
            sheet_names=tuple(planned_sheet_names),
            value_digest=values.digest(),
        )
    finally:
        wb.close()
        if wb_values is not None:
            wb_values.close()


def write_untranslated_excel_file(
    *,
    source_path: str | Path,
    output_dir: str | Path,
    plan: ExcelCoveragePlan,
    translations: dict[str, str],
    target_lang: str,
    source_lang: str = "zh",
    keep_original_sheets: bool = True,
    formula_display_value_backfill: bool = True,
    output_translation_only: bool = False,
    lock_row_height: bool = False,
    review_marks: dict[str, str] | None = None,
    review_mark_colors: dict[str, str] | None = None,
    mark_review_items: bool = False,
    existing_fill_policy: str | None = None,
    review_positions: list[dict[str, str]] | None = None,
    log_callback=None,
    original_path: Path | None = None,
    external_autofit_planned: bool = False,
    stats: dict[str, object] | None = None,
    output_basename: str | None = None,
    staging_dir: Path | None = None,
    embedded_text=None,
    resume_source_path: Path | None = None,  # 续译时的原文件，只用来核对公式里写死的文字
) -> Path:
    """Copy an Excel file and patch translations only at plan-limited source-only positions.

    坐标限定 + 文本匹配双重守卫都交给 ``xlsx_patcher.write_bilingual_workbook`` 的
    ``allowed_positions`` 机制完成：只有 ``plan.source_units`` 里的 (sheet, coordinate)
    才允许改写，且写入时会用当前单元格的实际文本重新核对是否仍匹配 ``translations``
    的键，防止误伤已经变化的单元格或同文本的其它位置。

    复核改判过的单元格（格里已经躺着一条可疑译文）按格子的**完整文字**建键：补上的
    新译文接在整格内容后面，原有的原文和那条可疑译文一个字都不删。删掉的话，万一模型
    判错了，用户连"原来写的是什么"都看不到；留着最多是一格里两条译文，肉眼一比就知道
    该留哪条。底色也跟着按完整文字建一份键，否则标记落不到这一格上。
    """
    source_path = Path(source_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    lang_display = bilingual_writer._sanitize_filename_fragment(
        get_target_lang_display(target_lang, include_optional=True)
    )
    basename = output_basename or (original_path.name if original_path else source_path.name)
    if basename.lower().endswith(".xls"):
        basename = basename[:-4] + ".xlsx"
    out_path = output_dir / bilingual_writer.bilingual_output_name(
        basename, lang_display, translation_only=output_translation_only
    )

    allowed_positions: dict[str, set[str]] = {}
    scoped_translations: dict[str, str] = {}
    scoped_marks: dict[str, str] = dict(review_marks or {})
    for unit in plan.source_units:
        sheet_name = str(unit.data.get("sheet") or "")
        coordinate = str(unit.data.get("coordinate") or "")
        if not sheet_name or not coordinate:
            continue
        source_key = unit.source_text.strip()
        translation = str(translations.get(source_key) or "").strip()
        if not translation:
            continue
        allowed_positions.setdefault(sheet_name, set()).add(coordinate)
        already_written = bool(unit.data.get(ALREADY_WRITTEN))
        if not already_written:
            scoped_translations[source_key] = translation
        # 复核改判过来的格子：格里是「原文＋可疑译文」，写入器核对的是这一整串。
        cell_key = str(unit.data.get("cell_text") or "").strip()
        if cell_key and cell_key != source_key:
            # 空串：格子的文字不动，有复核标记的照样上底色。
            scoped_translations[cell_key] = "" if already_written else translation
            mark = scoped_marks.get(source_key)
            if mark:
                scoped_marks[cell_key] = mark

    # 调用方传了 stats 就直接写进去，省一次拷贝；没传就用本地临时字典。
    if stats is None:
        stats = {}
    # 补丁失败时不能在输出目录里留下一个「看起来正常」的未翻译副本，
    # 所以先在临时文件上打补丁，成功了再改名。见 bilingual_writer.patch_into_output。
    bilingual_writer.patch_into_output(
        source_path,
        out_path,
        lambda staging: xlsx_patcher.write_bilingual_workbook(
            staging,
            translations=scoped_translations,
            target_lang=target_lang,
            source_lang=source_lang,
            keep_original_sheets=keep_original_sheets,
            formula_display_value_backfill=formula_display_value_backfill,
            output_translation_only=output_translation_only,
            lock_row_height=lock_row_height,
            review_marks=scoped_marks,
            review_mark_colors=review_mark_colors,
            mark_review_items=mark_review_items,
            existing_fill_policy=xlsx_patcher.normalize_existing_fill_policy(
                existing_fill_policy or ""
            ),
            review_positions=review_positions,
            log_callback=log_callback,
            allowed_positions=allowed_positions,
            external_autofit_planned=external_autofit_planned,
            stats=stats,
            embedded_text=embedded_text,
            original_path=resume_source_path,
        ),
        staging_dir=staging_dir,
    )
    write_count = stats.get("mutated_cells", 0)

    if log_callback:
        log_callback(f"[OK] 已输出：{out_path.name}（补译 {write_count} 个单元格）")
    return out_path


def _classify_excel_cell(
    raw: str,
    *,
    sheet_name: str,
    coordinate: str,
    source_lang: str,
    target_lang: str,
    is_formula: bool = False,
    formula_display_value_backfill: bool = True,
    verdicts: dict[str, tuple[str, str, str, str]] | None = None,
) -> CoverageUnit | None:
    """``verdicts``：同一次建计划里按文字记下的判定（见 :func:`_excel_text_verdict`），可省。"""
    text = clean_coverage_text(raw)
    if not text:
        return None

    location = f"{sheet_name}!{coordinate}"
    # cell_text 是这一格当时的完整文字。补译复核会把「原文＋译文挤在同一格」的单元格
    # 打回重译，那种 unit 的 source_text 只是格里的原文那一半，写入器按它去核对格子会
    # 对不上（格里还有旧译文）——认这一条。
    data = {"sheet": sheet_name, "coordinate": coordinate, "cell_text": text}

    if is_formula and not formula_display_value_backfill:
        # 公式格的产品约定：译文以「值」覆盖公式——原公式在「_原文」分表和原始
        # 文件里都完好，所以「公式显示值回填」开着（默认）时公式格按显示值走下面
        # 的普通分类，补译与全量同一条规则。只有用户明确关掉回填才保护公式：此时
        # 这一格的「文本」是公式源码，送翻是白花一次 API 调用译公式源码，写回还会
        # 把 <f> 删掉换成静态译文，两头都不该发生，直接判 ignored。
        return CoverageUnit(
            source_text=text,
            status=COVERAGE_IGNORED,
            location=location,
            kind="cell",
            reason="公式单元格：公式显示值回填已关闭，不覆盖以保留公式。",
            data=data,
        )

    verdict = verdicts.get(text) if verdicts is not None else None
    if verdict is None:
        verdict = _excel_text_verdict(text, source_lang=source_lang, target_lang=target_lang)
        if verdicts is not None:
            verdicts[text] = verdict
    status, source_text, target_text, reason = verdict
    return CoverageUnit(
        source_text=source_text,
        target_text=target_text,
        status=status,
        location=location,
        kind="cell",
        reason=reason,
        data=data,
    )


def _excel_text_verdict(text: str, *, source_lang: str, target_lang: str) -> tuple[str, str, str, str]:
    """一段单元格文字的补译判定：``(状态, 原文, 译文, 理由)``。只看文字本身，和所在格子无关。"""
    split = split_existing_bilingual_text(
        text,
        source_lang=source_lang,
        target_lang=target_lang,
    )
    if split is not None:
        source, target = split
        return COVERAGE_COVERED, source, target, "同一单元格已包含源文和目标语言译文。"

    if looks_like_source_text(text, source_lang=source_lang, target_lang=target_lang):
        return COVERAGE_SOURCE_ONLY, text, "", "单元格包含源语言文本，未识别到目标语言译文。"

    if looks_like_target_text(text, source_lang=source_lang, target_lang=target_lang):
        return COVERAGE_IGNORED, "", text, "单元格疑似目标语言译文，默认跳过。"

    if len(text.splitlines()) > 1:
        return COVERAGE_AMBIGUOUS, text, "", "多行单元格无法可靠拆分源文和译文。"

    return COVERAGE_IGNORED, text, "", "单元格不符合补译候选规则。"


class _DisplayValues:
    """一张分表的公式显示值，整表读一次、之后按坐标查表。

    openpyxl 的 read_only 工作表不缓存单元格：``ws["B7"]`` 每次都从头重新解析
    这张分表的 XML。逐个公式格去问就成了 O(n²)。这里在第一次真正需要显示值时
    整表遍历一遍，之后都是字典查询。没有公式格的分表连这一遍都不会跑。
    """

    def __init__(self, worksheet) -> None:
        self._worksheet = worksheet
        self._values: dict[str, str] | None = None

    def get(self, coordinate: str) -> str | None:
        if self._values is None:
            # 错误值公式格（算出来是 #N/A / #REF! 的格）在 data_only 视图里的
            # 「值」就是那串错误符号本身，也是字符串。进了显示值映射就会被当成
            # 正文送翻——写入端拦得住改写（_is_error_cell），但词条那次 API 调用
            # 的钱已经花了，补译报告还会把它算成「未翻译内容」。这里直接不收。
            self._values = {
                cell.coordinate: cell.value
                for row in self._worksheet.iter_rows()
                for cell in row
                if isinstance(cell.value, str)
                and getattr(cell, "data_type", None) != "e"
            }
        return self._values.get(coordinate)


def _resolve_cell_text(
    cell,
    display_values: _DisplayValues | None,
    formula_display_value_backfill: bool,
) -> str | None:
    value = cell.value
    if not isinstance(value, str):
        return None
    if getattr(cell, "data_type", None) == "e":
        # 错误值格（``<c t="e">``）的「值」就是 ``#N/A`` / ``#REF!`` 这串符号本身，
        # openpyxl 把它读成字符串，于是整条管线都把它当正文：排进待译词条 →
        # 花一次 API 调用译成「不适用」→ 写入端按同一把键命中这一格。写入端已经
        # 挡住了改写（xlsx_patcher._is_error_cell），这里连词条都不该收——收下就是
        # 白花钱，还会让补译报告把这一格算成「未翻译内容」。
        return None
    if getattr(cell, "data_type", None) != "f":
        return value
    if xlsx_patcher.is_dispimg_formula_text(value):
        # WPS 的 DISPIMG「嵌入图片」格：格里的公式是图片引用，缓存显示值只是
        # 占位文本。写入层（xlsx_patcher）对这类格无条件跳过、永远写不进去——
        # 把它的显示值排进补译候选，等于花一次 API 调用换一个永远清不掉的
        # 「未翻译」计数（续译弹窗每次都报同样的数字）。两个开关分支都不收。
        return None
    if not formula_display_value_backfill:
        return value
    if display_values is None:
        return None
    return display_values.get(cell.coordinate)


def _open_read_only(path: str | Path, *, data_only: bool = False):
    from core.openpyxl_compat import load_workbook

    return load_workbook(str(path), read_only=True, data_only=data_only)


def workbook_sheet_titles(path: str | Path) -> list[str]:
    """工作簿的分表名（按顺序）；读不出来返回空列表，调用方按「没有额外信息」处理。"""
    try:
        wb = _open_read_only(path)
    except Exception:  # noqa: BLE001 - 只是辅助信息，读不出来不能拖垮建计划。
        return []
    try:
        return list(wb.sheetnames)
    finally:
        wb.close()


def own_sheet_titles(
    path: str | Path, *, target_lang: str, source_lang: str, formula_display_value_backfill: bool = True
) -> list[str]:
    """拿来翻译的文件里要照常翻的分表名：去掉能证明是软件以前加的「_原文」副本。

    标记丢了的旧成品（经邮件、网盘传过）会被当成原文件，里面的副本不该再翻。只看名字分不清副本和
    用户自己起的「X_原文」，所以要逐格对上才算：副本的每一处文字，在母表同一格里要么一字不差，要么
    是那一格双语内容的原文，而且至少有一格是双语。对不上、读不了的一律照常翻：多翻不丢内容，漏翻会丢。
    仅译文的旧成品没有双语格，证明不了，副本也会照常翻。
    """
    titles = workbook_sheet_titles(path)
    parents = {
        title: [other for other in titles if other != title and _is_generated_original_sheet(title, {other})]
        for title in titles
    }
    if not any(parents.values()):
        return titles
    books = []
    try:
        books.append(_open_read_only(path))
        if formula_display_value_backfill:
            books.append(_open_read_only(path, data_only=True))
        sheets = {sheet.title: sheet for sheet in books[0].worksheets}

        def texts(title: str) -> dict[str, str]:
            shown = _DisplayValues(books[1][title]) if formula_display_value_backfill else None
            found = {}
            for row in sheets[title].iter_rows():
                for cell in row:
                    if shown is None and getattr(cell, "data_type", None) == "f":
                        continue  # 不翻公式时公式不算文字；副本的公式指着别的副本，本来就和母表不同
                    text = _resolve_cell_text(cell, shown, formula_display_value_backfill)
                    if text := clean_coverage_text(text or ""):
                        found[cell.coordinate] = text
            return found

        def is_copy(title: str, parent: str) -> bool:
            if title not in sheets or parent not in sheets:
                return False
            originals, translated = texts(title), texts(parent)
            bilingual = 0
            for place, text in originals.items():
                shown = translated.get(place, "")
                if shown == text:
                    continue
                if not shown.startswith(f"{text}\n"):
                    return False
                langs = {"source_lang": source_lang, "target_lang": target_lang}
                split = split_existing_bilingual_text(shown, **langs)  # 认得「件⏎pc」这类短单位
                if not looks_like_target_text(shown[len(text) + 1 :], **langs) and (not split or split[0] != text):
                    return False  # 母表多出来的不是译文，是用户自己改过的内容
                bilingual += 1
            return bilingual > 0

        return [title for title in titles if not any(is_copy(title, parent) for parent in parents[title])]
    except Exception as exc:  # noqa: BLE001 - 核对不了就当都是用户自己的，照常翻
        logger.debug(f"核对「_原文」分表失败 {Path(path).name}：{exc!r}")
        return titles
    finally:
        for book in books:
            book.close()


def is_copy_in_output(title: str, index: int, names: set[str], originals: tuple[str, ...]) -> bool:
    """成品里排第 ``index`` 的分表是不是软件加的「_原文」副本；``originals`` 为空时只能按名字认。"""
    if title in originals:
        return False
    if _is_generated_original_sheet(title, set(originals)):
        return True
    # 只跟成品里的译名对得上：表名译完可能碰巧像副本（备注→Data_原文）。真的副本都加在原文件的分表后面。
    return index >= len(originals) and _is_generated_original_sheet(title, names)


def _is_generated_original_sheet(sheet_name: str, workbook_sheet_names: set[str]) -> bool:
    """这张分表是不是我们自己上一轮克隆出来的「_原文」分表（补译时要跳过）。

    判据交给生成方 ``xlsx_patcher``，它才知道分表名是怎么被 31 字符上限截断、
    怎么加去重后缀的。这里不做任何字符串反推——原名超 27 字符时「_原文」会被
    截没，反推必然落空，结果就是把自己生成的原文分表当成待译内容重翻一遍。
    """
    return xlsx_patcher.is_generated_original_sheet_title(
        sheet_name, workbook_sheet_names
    )
