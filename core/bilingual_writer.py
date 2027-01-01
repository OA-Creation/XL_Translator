"""
双语回填与文件导出模块。

回填规则：
  - 直接修改目标单元格，格式：原文 + "\\n" + 译文
  - 若译文与原文实质相同（剔除空格大小写），仅保留原文
  - 不插入新行或新列

输出：
  - 输出目录：{源目录}_翻译输出_{timestamp}/
  - 文件名：{原文件名}_{语言}_双语.xlsx（后缀式，译文紧挨着原文排序）
  - 可选：保留原始中文分表（sheet 名称加 _原文 后缀）
"""
import os
import shutil
import stat
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile

from loguru import logger

from config import EXCEL_REVIEW_EXISTING_FILL_POLICY_DEFAULT
from core.output_dir_names import output_dir_marker
from core.output_guard import wrote
from core.output_metadata import read_translation_metadata, write_translation_metadata
from core.safe_filename import clean_filename_fragment
from core.staged_output import staged_output
from core.language_registry import get_target_lang_display
from core.user_facing_errors import humanize_error


OUTPUT_MODE_TASK_FOLDER = "task_folder"
OUTPUT_MODE_SOURCE_FOLDER = "source_folder"


@dataclass(frozen=True)
class OutputDirectoryResolution:
    """实际用于本次任务的输出根目录及其兜底信息。"""

    output_dir: Path
    requested_mode: str
    fallback_used: str = ""
    attempts: tuple[str, ...] = ()


def _probe_output_directory(path: Path) -> None:
    """创建并实际写入一个短暂探针，确认目录不是“看起来可用”。"""
    path.mkdir(parents=True, exist_ok=True)
    probe = path / f".xlt-output-probe-{uuid.uuid4().hex}"
    try:
        with probe.open("xb") as stream:
            stream.write(b"ok")
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            # A transient cleanup failure (for example, a locked probe on
            # Windows) does not mean the directory cannot receive outputs.
            # The probe is hidden and the actual output path remains usable.
            pass


def desktop_output_root() -> Path:
    """Return the user's Desktop when available, with home as a last OS fallback."""
    desktop = Path.home() / "Desktop"
    try:
        if desktop.exists() and desktop.is_dir():
            return desktop
    except OSError:
        pass
    return Path.home()


def resolve_output_directory(
    source_root: str | Path,
    *,
    custom_output_dir: str | Path | None = None,
    output_mode: str = OUTPUT_MODE_TASK_FOLDER,
    batch_output_dir: str | Path | None = None,
    primary_output_dir: str | Path | None = None,
) -> OutputDirectoryResolution:
    """Choose a writable output root without turning a bad path into task failure.

    The primary location is tried first; a task folder on the Desktop is the
    only fallback (the user-chosen 「备用输出文件夹」 was removed 2026-12-04 to
    simplify the output settings, old saved values are ignored).  In
    ``source_folder`` mode the source root itself is the primary location;
    the Desktop candidate is a task folder so a failed source folder does not
    scatter files across the Desktop.  When the Desktop is used,
    ``fallback_used`` is ``"desktop"`` and the result says so to the user.
    """
    source = Path(source_root).expanduser()
    mode = output_mode if output_mode in {OUTPUT_MODE_TASK_FOLDER, OUTPUT_MODE_SOURCE_FOLDER} else OUTPUT_MODE_TASK_FOLDER
    attempts: list[str] = []
    candidates: list[tuple[str, Path]] = []

    if batch_output_dir:
        candidates.append(("batch", Path(batch_output_dir).expanduser()))
    elif mode == OUTPUT_MODE_SOURCE_FOLDER:
        candidates.append(("source", source))
    else:
        candidates.append(
            (
                "primary",
                Path(primary_output_dir).expanduser()
                if primary_output_dir is not None
                else build_output_dir(source, custom_output_dir),
            )
        )

    desktop_root = desktop_output_root()
    candidates.append(("desktop", build_output_dir(source, desktop_root)))

    seen: set[str] = set()
    for label, candidate in candidates:
        try:
            key = str(candidate.expanduser().resolve())
        except OSError:
            key = str(candidate.expanduser())
        if key in seen:
            continue
        seen.add(key)
        try:
            _probe_output_directory(candidate)
            return OutputDirectoryResolution(
                output_dir=candidate,
                requested_mode=mode,
                fallback_used=_batch_fallback(label, candidate, source, desktop_root)
                if label == "batch"
                else ("" if label in {"primary", "source"} else label),
                attempts=tuple(attempts),
            )
        except (OSError, ValueError) as exc:
            attempts.append(f"{label}: {exc}")

    raise OSError("首选位置和桌面均无法写入")


def _batch_fallback(label: str, candidate: Path, source: Path, desktop_root: Path) -> str:
    """一批任务共用的输出文件夹是批量接口先建好的；它本身落到了桌面（源文件不在桌面上）时，
    说明首选位置写不进、已经改存到桌面，每个任务都要照样提示。"""
    try:
        on_desktop = candidate.expanduser().resolve().parent == desktop_root.resolve()
        source_on_desktop = source.expanduser().resolve().is_relative_to(desktop_root.resolve())
    except OSError:
        return ""
    return "desktop" if on_desktop and not source_on_desktop else ""


def _ensure_owner_writable(path: Path) -> None:
    """Ensure copied outputs stay writable even when the source workbook is read-only."""
    current_mode = path.stat().st_mode
    if current_mode & stat.S_IWUSR:
        return
    path.chmod(current_mode | stat.S_IWUSR)


def patch_into_output(
    source_path: Path,
    out_path: Path,
    patch,
    *,
    staging_dir: Path | None = None,
) -> Path:
    """先在临时文件上打补丁，成功了才让它占用最终文件名。

    输出副本是在打补丁**之前**拷过去的。若直接拷成最终文件名，补丁中途失败
    （译文含非法 XML 字符、包结构异常、磁盘写满……）就会在输出目录里留下一个
    文件名完全正常的「xxx_中文_双语.xlsx」，内容却一个字没翻。用户看不出区别，
    极可能直接发出去。所以：要么产出一个翻译好的文件，要么什么都不留。

    ``patch`` 接收临时文件路径，就地改写它。
    """
    staging_root = out_path.parent
    if staging_dir is not None:
        candidate = Path(staging_dir)
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            # os.replace is atomic only within one filesystem. Fall back to a
            # hidden sibling when the app-data directory is on another volume.
            if os.stat(candidate).st_dev == os.stat(out_path.parent).st_dev:
                staging_root = candidate
        except OSError:
            staging_root = out_path.parent
    with staged_output(staging_root, ".partial") as staging:
        shutil.copy2(source_path, staging)
        _ensure_owner_writable(staging)
        patch(staging)
        wrote(out_path, staging, over_own=source_path == out_path)
        os.replace(staging, out_path)
    return out_path


def resolve_custom_output_dir(custom_output_dir: str | Path | None) -> Path | None:
    """Normalize a custom output root; return None for empty input."""
    if custom_output_dir is None:
        return None

    normalized = str(custom_output_dir).strip()
    if not normalized:
        return None

    return Path(normalized).expanduser()


def build_output_dir(source_dir: str | Path, custom_output_dir: str | Path | None = None) -> Path:
    """生成带时间戳的输出目录路径（不创建目录）。
    
    :param source_dir: 源文件夹路径
    :param custom_output_dir: 自定义输出目录（None 或空字符串时使用默认位置）
    :return: 输出目录路径
    
    默认行为：在源文件夹内部创建 {源文件夹名}_翻译输出_{时间戳}
    自定义行为：在指定目录内创建 {源文件夹名}_翻译输出_{时间戳}
    「翻译输出」这一段跟界面语言走（英文界面是 Translation），见 core/output_dir_names.py。

    时间戳到秒即止。以前还带六位微秒和一段 uuid 前缀，出来的目录名长成
    `fixtures_翻译输出_20260811_190017_854547_acb7b37a`——用户要在访达里认它、
    在报告里读它、还要手动复制它，那两截随机数字对他毫无意义。同一秒内重跑同一个
    源文件夹时用 `_2`、`_3` 递增避让，唯一性照旧成立。
    """
    source_dir = Path(source_dir)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"{source_dir.name}{output_dir_marker()}{timestamp}"

    custom_output_root = resolve_custom_output_dir(custom_output_dir)
    parent = custom_output_root if custom_output_root is not None else source_dir

    candidate = parent / base_name
    suffix = 2
    while candidate.exists():
        candidate = parent / f"{base_name}_{suffix}"
        suffix += 1
    return candidate


def write_bilingual_file(
    source_path: Path,
    output_dir: Path,
    translations: dict[str, str],
    target_lang: str,
    keep_original_sheets: bool,
    formula_display_value_backfill: bool,
    output_translation_only: bool = False,
    source_lang: str = "zh",
    lock_row_height: bool = False,
    review_marks: dict[str, str] | None = None,
    review_mark_colors: dict[str, str] | None = None,
    mark_review_items: bool = True,
    existing_fill_policy: str = EXCEL_REVIEW_EXISTING_FILL_POLICY_DEFAULT,
    log_callback=None,
    original_path: Path | None = None,
    review_positions: list[dict[str, str]] | None = None,
    external_autofit_planned: bool = False,
    stats: dict[str, object] | None = None,
    output_basename: str | None = None,
    staging_dir: Path | None = None,
    embedded_text=None,
    marked_translations: dict[str, tuple[str, str]] | None = None,
) -> Path:
    """
    将翻译结果回填至 Excel 文件并保存至输出目录。

    :param source_path:          原始文件路径
    :param output_dir:           输出目录（已创建）
    :param translations:         {原文: 译文} 字典
    :param target_lang:          目标语言代码
    :param keep_original_sheets: 是否保留原始中文分表
    :param formula_display_value_backfill:
                                 是否对公式生成的显示文本按显示值匹配后回填
    :param lock_row_height:      是否锁定行高并通过缩小字号适配内容
    :param review_marks:         {原文: 风险标记类型}，用于整格标记需复核内容
    :param review_mark_colors:   风险标记类型到 RGB 色值的映射
    :param mark_review_items:    是否写入需复核标记
    :param existing_fill_policy: 已有底色处理策略：skip/overwrite/red_font
    :param log_callback:         日志回调 log_callback(msg: str)
    :param original_path:        原 .xls 路径（如果是经过转换的临时文件）
    :param external_autofit_planned:
                                 写完之后调用方还会跑 Excel COM 的整表 AutoFit。
                                 为 True 时写入器会把整张表的悬浮图片锚点全部固定，
                                 否则 Excel 重排行高会把没冻结的图片拉变形
    :param stats:                可选统计出参，写入 mutated_cells / anchor_frozen_count
    :param embedded_text:        文本框和批注的翻译选项（core.xlsx_embedded_text.EmbeddedTextOptions）
    :param marked_translations:  一格里有几种格式时带标记的译文（core/xlsx_rich_text.py）
    :return:                     输出文件路径
    """
    lang_display = _sanitize_filename_fragment(
        get_target_lang_display(target_lang, include_optional=True)
    )
    
    # 确定输出文件名，处理源文件可能是临时文件的场景
    basename = output_basename or (original_path.name if original_path else source_path.name)
    # 强制最终输出为 .xlsx（即使源文件是 .xls）
    if basename.lower().endswith(".xls"):
        basename = basename[:-4] + ".xlsx"
        
    out_name     = bilingual_output_name(
        basename, lang_display, translation_only=output_translation_only
    )
    out_path     = output_dir / out_name

    output_dir.mkdir(parents=True, exist_ok=True)

    from core.xlsx_patcher import write_bilingual_workbook  # 用到时再加载（工作包 1.9）

    patch_into_output(
        source_path,
        out_path,
        lambda staging: write_bilingual_workbook(
            staging,
            translations=translations,
            target_lang=target_lang,
            source_lang=source_lang,
            keep_original_sheets=keep_original_sheets,
            formula_display_value_backfill=formula_display_value_backfill,
            output_translation_only=output_translation_only,
            lock_row_height=lock_row_height,
            review_marks=review_marks,
            review_mark_colors=review_mark_colors,
            mark_review_items=mark_review_items,
            existing_fill_policy=existing_fill_policy,
            log_callback=log_callback,
            review_positions=review_positions,
            external_autofit_planned=external_autofit_planned,
            embedded_text=embedded_text,
            stats=stats,
            marked_translations=marked_translations,
        ),
        staging_dir=staging_dir,
    )

    if log_callback:
        log_callback(f"[OK] 已输出：{out_path.name}")

    return out_path


def _sanitize_filename_fragment(value: str) -> str:
    """Remove Windows-illegal filename characters from user-facing fragments."""
    return clean_filename_fragment(value, "目标语言")


#: 双语产物的形态标签。跟 PDF 的 `_高清`/`_压缩` 是同一个位置上的东西——它回答的是
#: 「这份译文长什么样」，而不是「翻成了哪种语言」。双语跟纯译文的内容确实不一样
#: （每格是原文加译文），所以这个词得留着，不能只写语言。
BILINGUAL_OUTPUT_FORM_LABEL = "双语"


def bilingual_output_name(
    basename: str, lang_display: str, *, translation_only: bool = False
) -> str:
    """双语产物的文件名：`{原文件名}_{语言}_双语.ext`；「仅显示译文」时是 `{原文件名}_{语言}.ext`。

    以前是前缀式的「双语(中文)_合同报价表.xlsx」。前缀式有个实打实的毛病：在 Finder
    或资源管理器里按名字排序，所有译文会挤成一堆排到别处去，跟各自的原文完全脱节，
    几十个文件的目录里配对全靠人眼找。换成后缀式之后，`.`(0x2E) 排在 `_`(0x5F) 前面，
    `合同报价表.xlsx` 紧挨着 `合同报价表_中文_双语.xlsx`，原文和译文自然成对。

    只重排不改字：原文件名主干原样保留，不做清洗——它本来就是磁盘上存在的名字，
    再洗一遍只会凭空制造和源文件对不上的风险。语言片段仍然清洗，那是用户在设置里
    填的自定义语言名，可能带非法字符。

    与 PDF 的 translated_pdf_base_name 遵循同一条家族规则：{原名}_{语言}_{形态}。
    「仅显示译文」的产物里没有原文，不是双语，形态标签不写——跟 PDF 译文同样只有
    `{原名}_{语言}`。
    """
    source = Path(basename)
    lang = _sanitize_filename_fragment(lang_display)
    form = "" if translation_only else f"_{BILINGUAL_OUTPUT_FORM_LABEL}"
    return f"{source.stem}_{lang}{form}{source.suffix}"


def _merged_rows_or_empty(path: Path) -> dict[str, dict[int, float]]:
    from core.xlsx_patcher import merged_row_heights_by_sheet  # 用到时再加载（工作包 1.9）

    try:
        return merged_row_heights_by_sheet(path)
    except Exception as exc:  # noqa: BLE001 - 读不出合并区域就照旧整表调整
        logger.warning(f"读取合并单元格失败，按整表调整行高：{exc!r}")
        return {}


def _row_runs(rows) -> list[tuple[int, int]]:
    """把行号排好、连成一段一段：{3, 4, 5, 9} → [(3, 5), (9, 9)]。"""
    runs: list[tuple[int, int]] = []
    for row_num in sorted(rows):
        if runs and runs[-1][1] == row_num - 1:
            runs[-1] = (runs[-1][0], row_num)
        else:
            runs.append((row_num, row_num))
    return runs


def _row_range(ws, first: int, last: int):
    return ws.range(f"A{first}" if first == last else f"A{first}:A{last}")


def _collect_lowered_rows(ws, first: int, last: int, before: dict[int, float], lowered: dict[int, float]) -> None:
    """读 ``first``～``last`` 行调整后的行高，比调整前矮的记进 ``lowered``。

    一段行一样高时 Excel 一次就报出来（合并标题压回一行后大多一样高）；不一样高时报
    None，对半分开再读。"""
    try:
        height = _row_range(ws, first, last).row_height
    except Exception as exc:  # noqa: BLE001 - 读不到就不保护这几行
        logger.debug(f"读取合并单元格行高失败（第 {first}～{last} 行），已忽略：{exc!r}")
        return
    if height is None:
        if first == last:
            return
        middle = (first + last) // 2
        _collect_lowered_rows(ws, first, middle, before, lowered)
        _collect_lowered_rows(ws, middle + 1, last, before, lowered)
        return
    for row_num in range(first, last + 1):
        if float(height) < before[row_num]:
            lowered[row_num] = before[row_num]


def _autofit_keeping_merged_rows(ws, before: dict[int, float]) -> None:
    """整表自动调整行高，但有合并单元格的行不许比调整前矮。

    Excel 的 AutoFit 不认合并单元格，横跨几列的合并标题行会被压回一行高、译文被裁；
    这些行写入时已经按整个合并区域的宽度估过行高，调整后取两者较高的。

    ``before`` 是调整前的行高，从 xlsx 直接读（merged_row_heights_by_sheet）。和 Excel
    来回的调用按「连着的行」成段做：一段一样高就一次读完；要抬回去的行，连着且同高的
    一次设完。以前每行三四次跨进程调用，Mac 上几百个合并行要几分钟、会超过看门狗。
    """
    ws.used_range.rows.autofit()
    if not before:
        return
    lowered: dict[int, float] = {}
    for first, last in _row_runs(before):
        _collect_lowered_rows(ws, first, last, before, lowered)
    runs: list[tuple[int, int, float]] = []
    for row_num in sorted(lowered):
        height = lowered[row_num]
        if runs and runs[-1][1] == row_num - 1 and runs[-1][2] == height:
            runs[-1] = (runs[-1][0], row_num, height)
        else:
            runs.append((row_num, row_num, height))
    for first, last, height in runs:
        try:
            _row_range(ws, first, last).row_height = height
        except Exception as exc:  # noqa: BLE001 - 这几行恢复失败不影响整份文件
            logger.warning(f"恢复合并单元格行高失败（{ws.name} 第 {first}～{last} 行）：{exc!r}")


def carry_translation_metadata(output: Path, replacement: Path) -> None:
    """替换成品前，把「本软件输出」标记带到新文件上；丢了它，重新扫描会把成品当成新的原文件。"""
    metadata = read_translation_metadata(output)
    if metadata is not None and not write_translation_metadata(replacement, metadata):
        logger.debug(f"Excel 输出文件不支持写入 XL_Translator 文件属性：{output}")


def _publish_autofit(staged_path: Path, output: Path) -> None:
    """Excel 临时副本可能在另一卷，先复制到成品同目录再原子替换。"""
    with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".partial", delete=False) as tmp:
        pending = Path(tmp.name)
    try:
        shutil.copy2(staged_path, pending)
        _ensure_owner_writable(pending)
        with ZipFile(pending) as workbook:
            workbook.read("xl/workbook.xml")
        carry_translation_metadata(output, pending)
        wrote(output, pending, over_own=True)
        os.replace(pending, output)
    finally:
        pending.unlink(missing_ok=True)


def autofit_files_batch(
    file_paths: list[Path],
    log_callback=None,
    app=None,
    progress_callback=None,
    file_start_callback=None,
    writeback_error_callback=None,
) -> bool:
    """使用一次 Excel 进程对多个文件批量执行 AutoFit 行高调整。

    相比逐文件启动 Excel，只付出一次进程启动开销（约 5-8s），
    N 个文件的总耗时从 N×8s 降为 5s + N×1-2s。

    :param file_paths:   要处理的 Excel 文件路径列表
    :param log_callback: 日志回调
    :param app:          如果有现成的 xlwings App，可直接传入复用
    :param progress_callback: 进度回调 progress_callback(done, total, current_file)
    :param file_start_callback: 单文件开始 AutoFit 前调用 file_start_callback(current_file)
    :param writeback_error_callback: 回写失败时，在进度回调前报告文件和原因
    :return:             批处理不可用或有文件回写失败时返回 False
    """
    if not file_paths:
        return True

    try:
        import xlwings as xw
    except ImportError:
        if log_callback:
            log_callback("[WARN] 本机 Excel 无法自动调整行高，已按估算行高保存。")
        logger.warning("xlwings 未安装，跳过 AutoFit")
        return False

    staged_paths: list[tuple[Path, Path]] = []
    writeback_failed = False
    temp_workspace = tempfile.TemporaryDirectory(prefix="xl_translator_autofit_")
    try:
        temp_root = Path(temp_workspace.name)
        for index, file_path in enumerate(file_paths, start=1):
            staged_path = temp_root / f"{index:03d}_{file_path.name}"
            shutil.copy2(file_path, staged_path)
            _ensure_owner_writable(staged_path)
            staged_paths.append((file_path, staged_path))

        def _do_autofit(current_app):
            nonlocal writeback_failed
            total = len(staged_paths)
            done = 0
            for original_path, staged_path in staged_paths:
                if file_start_callback:
                    try:
                        file_start_callback(original_path)
                    except Exception as callback_error:  # noqa: BLE001 - progress must not break output
                        logger.warning(f"AutoFit 起始进度回调失败：{callback_error!r}")
                try:
                    logger.info(
                        f"Excel AutoFit 打开临时副本：{staged_path}（原文件：{original_path}）"
                    )
                    merged_rows = _merged_rows_or_empty(staged_path)
                    wb = current_app.books.open(str(staged_path))
                    try:
                        for ws in wb.sheets:
                            _autofit_keeping_merged_rows(ws, merged_rows.get(ws.name, {}))
                        wb.save()
                    finally:
                        # A failed autofit/save must still close the book, or
                        # it lingers in the shared Excel process and keeps the
                        # staged copy locked so the temp cleanup fails too.
                        try:
                            wb.close()
                        except Exception as exc:  # noqa: BLE001 - best-effort cleanup only
                            logger.debug(f"关闭 Excel 工作簿失败，已忽略：{exc!r}")
                            pass
                    try:
                        _publish_autofit(staged_path, original_path)
                    except Exception as exc:
                        writeback_failed = True
                        reason = humanize_error(exc, fallback="调整行高后的文件未能写出。")
                        message = f"调整行高后回写失败，已保留估算行高的文件：{reason}"
                        logger.warning(f"{original_path.name}：{message}（{exc!r}）")
                        if writeback_error_callback:
                            writeback_error_callback(original_path, message)
                        if log_callback:
                            log_callback(f"[ERROR] {original_path.name}：{message}")
                        continue
                    if log_callback:
                        log_callback(f"[INFO] 已调整行高：{original_path.name}")
                    logger.info(f"AutoFit 完成：{original_path.name}")
                except Exception as e:
                    reason = humanize_error(e, fallback="Excel 出现错误。")
                    logger.warning(f"AutoFit 异常（{original_path.name}）：{e!r}；{reason}")
                    if log_callback:
                        log_callback(
                            f"[WARN] {original_path.name} 未能自动调整行高，已按估算行高保存：{reason}"
                        )
                finally:
                    done += 1
                    if progress_callback:
                        progress_callback(done, total, original_path)

        if app is not None:
            _do_autofit(app)
        else:
            with xw.App(visible=False) as new_app:
                new_app.display_alerts = False
                _do_autofit(new_app)

        if writeback_failed:
            return False
        if log_callback:
            log_callback(f"[INFO] 自动调整行高完成，共 {len(file_paths)} 个文件")
        return True
    except Exception as e:
        reason = humanize_error(e, fallback="Excel 出现错误。")
        if log_callback:
            log_callback(f"[WARN] Excel 未能自动调整行高，已按估算行高保存：{reason}")
        logger.warning(f"AutoFit 批量处理异常：{e!r}；{reason}")
        return False
    finally:
        temp_workspace.cleanup()
