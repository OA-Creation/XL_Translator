"""续译检测：判断源文件旁（或自定义输出根目录下）是否已有历史翻译产物。

纯只读模块——不创建、不修改、不删除任何文件。任何异常都必须被这里吞掉，绝不能
让一次检测失败拖垮整个扫描请求（见 detect_previous_output 的顶层 try/except）。

产物命名规则不在这里重新发明：Excel/Word 复用 core/bilingual_writer.py 的
bilingual_output_name + core/word_document.py 的 _normalize_word_output_name；
PDF 复用 core/pdf_image_translation.py 的分页归档路径与命名规则。
"""
from __future__ import annotations

import os
import re
import unicodedata
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from core.bilingual_writer import bilingual_output_name
from core.bilingual_writer import _sanitize_filename_fragment as _sanitize_bilingual_fragment
from core.excel_coverage import build_excel_coverage_plan, own_sheet_titles
from core.output_dir_names import (
    generated_output_dir_prefixes,
    generated_output_dir_timestamp,
    is_generated_output_dir_name,
)
from core.language_registry import get_target_lang_display
from core.output_metadata import read_translation_metadata
from core.source_side_content import side_content_changed
from core.formats.pdf.pdf_image_translation import (
    find_pdf_resume_file,
    pdf_manifests_apart,
    pdf_resume_manifests,
    reusable_pdf_pages,
)
from core.translation_coverage import COVERAGE_COVERED, COVERAGE_IGNORED, COVERAGE_SOURCE_ONLY
from core.word_coverage import build_word_coverage_plan
from core.word_document import _normalize_word_output_name

_MAX_CANDIDATES = 5
_DEFAULT_SOURCE_LANG = "zh"
_SIDE_CHANGE = "图片、页眉或批注等内容有变化"



def _safe_int(value: Any) -> int:
    """manifest 是外部文件，page_count 之类的字段拿到什么都不能炸。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# 目录发现与排序
# ---------------------------------------------------------------------------


def _glob_output_dirs(parent: Path, root_name: str) -> list[Path]:
    # 不用 glob：root_name 是用户的文件夹名，含 [ ] * ? 这类通配符元字符时
    # glob 会把它当模式解释（「附件[终稿]」反而匹配不到自己的产物目录）。
    # iterdir + 前缀字面量比对，任何名字都按字面处理。
    # 四种界面语言建的都算（换了界面语言也能续上次的）。
    prefixes = generated_output_dir_prefixes(root_name)
    try:
        if not parent.is_dir():
            return []
        return [
            candidate
            for candidate in parent.iterdir()
            if candidate.name.startswith(prefixes) and candidate.is_dir()
        ]
    except OSError:
        return []


def _root_output_dirs(root: Path, custom_output_root: Path | None) -> list[Path]:
    found = _glob_output_dirs(root, root.name)
    if custom_output_root is not None:
        found = found + _glob_output_dirs(custom_output_root, root.name)
    seen: set[str] = set()
    unique: list[Path] = []
    for candidate in found:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        unique.append(candidate)
    return unique


def _dir_timestamp(dirpath: Path) -> datetime:
    stamp = generated_output_dir_timestamp(dirpath.name)
    if stamp:
        try:
            return datetime.strptime(stamp, "%Y%m%d_%H%M%S")
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(dirpath.stat().st_mtime)
    except OSError:
        return datetime.min


def _sort_dirs_newest_first(dirs: list[Path]) -> list[Path]:
    return sorted(dirs, key=_dir_timestamp, reverse=True)


def _format_time_label(dt: datetime) -> str:
    return dt.strftime("%m-%d %H:%M")


def _is_valid_preferred_dir(preferred_dir: str | None) -> Path | None:
    if not preferred_dir:
        return None
    path = Path(preferred_dir)
    try:
        if not path.is_dir():
            return None
    except OSError:
        return None
    if not is_generated_output_dir_name(path.name):
        return None
    return path


def _normalize_scan_roots(scan_roots: list[str | Path]) -> list[Path]:
    """扫描根统一成目录：直接选中的文件按它所在的文件夹算。

    任务侧就是这么定的（task_manager 里 ``source if source.is_dir() else
    source.parent``），输出目录也建在那个文件夹里、按文件夹名命名。不归一的话，
    从同一个文件夹里多选几个文件会被当成多个根，单选一个文件更是一个产物目录都
    找不到。归一后去重，同文件夹多选自然合并回单根。
    """
    normalized: list[Path] = []
    seen: set[str] = set()
    for raw in scan_roots:
        if not raw:
            continue
        root = Path(raw)
        try:
            if root.is_file():
                root = root.parent
        except OSError:
            pass
        key = str(root)
        if key not in seen:
            seen.add(key)
            normalized.append(root)
    return normalized


def _root_for_item(item_path: Path, scan_roots: list[Path]) -> Path | None:
    best: Path | None = None
    for root in scan_roots:
        if item_path.parent == root:
            return root
        try:
            item_path.relative_to(root)
        except ValueError:
            continue
        if best is None or len(str(root)) > len(str(best)):
            best = root
    return best


def _relative_dir_and_name(item_path: Path, root: Path) -> tuple[Path, str]:
    try:
        relative = item_path.relative_to(root)
    except ValueError:
        return Path("."), item_path.name
    return relative.parent, relative.name


def _item_path(item: Any) -> str | None:
    if isinstance(item, dict):
        return item.get("path")
    return getattr(item, "path", None)


# ---------------------------------------------------------------------------
# 单文件匹配（供 runner 复用）
# ---------------------------------------------------------------------------


def _find_highest_revision(target_dir: Path, stem: str, suffix: str) -> Path | None:
    """在 target_dir 下找 `{stem}{suffix}` 或 `{stem}_R{n}{suffix}`，取修订号最高的一个。"""
    try:
        if not target_dir.is_dir():
            return None
    except OSError:
        return None
    pattern = re.compile(rf"^{re.escape(stem)}(?:_R(\d+))?{re.escape(suffix)}$")
    best: Path | None = None
    best_revision = -1
    try:
        entries = list(target_dir.iterdir())
    except OSError:
        return None
    for candidate in entries:
        if not candidate.is_file():
            continue
        match = pattern.match(candidate.name)
        if not match:
            continue
        revision = int(match.group(1)) if match.group(1) else 0
        if revision > best_revision:
            best_revision = revision
            best = candidate
    return best


def _pdf_base_name(source_filename: str, target_lang: str, variant_label: str | None) -> str:
    """镜像 core/pdf_image_translation.py:translated_pdf_base_name 的拼接规则。

    该函数需要 AppSettings 以支持自定义目标语言，而本模块的调用方只有一个
    target_lang 字符串——这里跟 excel/word 一样退化成不带自定义语言表的
    get_target_lang_display 调用（与 bilingual_writer / word_document 的既有
    调用方式一致）。若目标语言是自定义语言，展示名会退化成语言代码本身，
    检测可能因此失配；这是已知偏离，详见任务报告。
    """
    label = _sanitize_bilingual_fragment(get_target_lang_display(target_lang, include_optional=True))
    source_path = Path(source_filename)
    source_stem = _sanitize_bilingual_fragment(source_path.stem)
    suffix = f"_{_sanitize_bilingual_fragment(variant_label)}" if variant_label else ""
    return f"{source_stem}_{label}{suffix}{source_path.suffix}"


def _named_for_another_case(path: Path, root: Path) -> bool:
    """不分大小写的磁盘上，按 plan 的名字打开的其实是 Plan 的译文：不能当 plan 的底稿。

    从 ``root`` 往下逐级和磁盘上的真实名字比：
    - 文件夹名、文件名（不含扩展名）只差大小写，就是另一份的；
    - 文件的扩展名不分大小写：Plan.XLSX 的译文写成小写 .xlsx，旧版留下的也有大写的；
    - Unicode 写法不同（NFC/NFD）算同一个名字；某一级列不出来就不判断那一级。
    """
    parts = path.relative_to(root).parts
    folder = root
    for depth, part in enumerate(parts, start=1):
        def spelled(name: str, is_file: bool = depth == len(parts)) -> str:
            name = unicodedata.normalize("NFC", name)
            stem, suffix = os.path.splitext(name) if is_file else (name, "")
            return stem + suffix.lower()

        wanted = spelled(part)
        try:
            names = {spelled(name) for name in os.listdir(folder)}
        except OSError as exc:
            logger.debug(f"[续译检测] 列不出文件夹，跳过这一级的大小写核对：{folder}：{exc!r}")
            names = set()
        if wanted not in names and wanted.casefold() in {name.casefold() for name in names}:
            return True
        folder = folder / part
    return False


def match_previous_output(
    resume_dir: str | Path,
    relative_path: str | Path | None,
    source_filename: str,
    target_lang: str,
    surface: str,
) -> Path | None:
    """按镜像相对路径 + 产物命名规则，在 resume_dir 下找上次翻译产物。找不到返回 None。"""
    resume_dir = Path(resume_dir)
    rel_dir = Path(relative_path) if relative_path not in (None, "") else Path(".")
    target_dir = resume_dir / rel_dir

    if surface in ("excel", "word"):
        if surface == "word":
            basename = _normalize_word_output_name(source_filename)
        else:
            basename = source_filename
            if basename.lower().endswith(".xls"):
                basename = basename[:-4] + ".xlsx"
        lang_display = _sanitize_bilingual_fragment(
            get_target_lang_display(target_lang, include_optional=True)
        )
        # 「仅显示译文」的产物不带「_双语」；旧版本不分模式一律带。两种名字都认。
        for translation_only in (False, True):
            candidate = target_dir / bilingual_output_name(
                basename, lang_display, translation_only=translation_only
            )
            try:
                if candidate.is_file() and not _named_for_another_case(candidate, resume_dir):
                    return candidate
            except OSError:
                continue
        return None

    if surface == "pdf":
        # 新命名的主产物没有“高清”后缀；保留旧 `_高清` 文件的兼容识别。
        for variant_label in (None, "压缩", "高清"):
            base_name = _pdf_base_name(source_filename, target_lang, variant_label)
            stem = Path(base_name).stem
            suffix = Path(base_name).suffix
            found = _find_highest_revision(target_dir, stem, suffix)
            if found is not None:
                return found
        return None

    return None


def _metadata_matches_source(
    path: Path,
    *,
    source_path: Path,
    target_lang: str,
    surface: str,
) -> bool:
    """Use file attributes when present to confirm a source-folder output.

    Older outputs have no attributes and remain name-compatible.  A present
    record with a different source or language is rejected so a similarly named
    file cannot become a false resume baseline.
    """
    metadata = read_translation_metadata(path)
    if metadata is None:
        return True
    if str(metadata.get("surface") or "") != surface:
        return False
    recorded_target = str(metadata.get("target_lang") or "")
    if recorded_target and target_lang and recorded_target != target_lang:
        return False
    recorded_name = str(metadata.get("source_name") or "")
    if recorded_name and recorded_name != source_path.name:
        return False
    recorded_path = str(metadata.get("source_path") or "")
    if recorded_path:
        try:
            if Path(recorded_path).expanduser().resolve() != source_path.expanduser().resolve():
                return False
        except OSError:
            pass
    return True


def match_source_folder_output(
    source_path: str | Path,
    target_lang: str,
    surface: str,
) -> Path | None:
    """Find a generated sibling file when ``source_folder`` mode is enabled."""
    source = Path(source_path)
    root = source.parent
    if surface in ("excel", "word"):
        basename = source.name
        if surface == "word":
            basename = _normalize_word_output_name(basename)
        elif basename.lower().endswith(".xls"):
            basename = basename[:-4] + ".xlsx"
        lang_display = _sanitize_bilingual_fragment(
            get_target_lang_display(target_lang, include_optional=True)
        )
        candidates = [
            root / bilingual_output_name(basename, lang_display, translation_only=False),
            root / bilingual_output_name(basename, lang_display, translation_only=True),
        ]
        for candidate in candidates:
            if (
                candidate.is_file()
                and not _named_for_another_case(candidate, root)
                and _metadata_matches_source(candidate, source_path=source, target_lang=target_lang, surface=surface)
            ):
                return candidate
        return None
    if surface == "pdf":
        for variant_label in (None, "压缩", "高清"):
            base_name = _pdf_base_name(source.name, target_lang, variant_label)
            found = _find_highest_revision(root, Path(base_name).stem, Path(base_name).suffix)
            if found is not None and _metadata_matches_source(
                found, source_path=source, target_lang=target_lang, surface=surface
            ):
                return found
    return None


def _folder_names(folder: Path, listings: dict[Path, list[tuple[str, str]]] | None) -> list[tuple[str, str]]:
    """文件夹里的（统一写法的名字, 磁盘上的名字）；``listings`` 让一次扫描里每个文件夹只列一遍。"""
    if listings is not None and folder in listings:
        return listings[folder]
    try:
        names = [(unicodedata.normalize("NFC", entry), entry) for entry in os.listdir(folder)]
    except OSError as exc:
        logger.debug(f"[续译检测] 列不出文件夹，只认不带编号的那份：{folder}：{exc!r}")
        names = []
    if listings is not None:
        listings[folder] = names
    return names


def _later_source_folder_outputs(
    source: Path, target_lang: str, surface: str, listings: dict[Path, list[tuple[str, str]]] | None = None
) -> list[tuple[Path, float]]:
    """源文件旁带编号的成品（``a_2_英文_双语.xlsx``）和生成时间，最新的在前。

    也可能是另一份源文件 ``a_2.xlsx`` 的成品，所以只认自己带标记、标记写着这份源文件的。
    新旧按标记里的生成时间排：编号会补空位，磁盘时间会被同步、拷贝改掉。
    """
    name = source.name
    if surface == "word":
        name = _normalize_word_output_name(name)
    elif name.lower().endswith(".xls"):
        name = name[:-4] + ".xlsx"
    stem, suffix = os.path.splitext(name)
    label = _sanitize_bilingual_fragment(get_target_lang_display(target_lang, include_optional=True))
    tails = [
        bilingual_output_name(f"x{suffix}", label, translation_only=only)[1:] for only in (False, True)
    ]
    # 文件名区分大小写，扩展名不分：Plan.XLSX 的译文写成小写 .xlsx。
    names = "|".join(
        re.escape(unicodedata.normalize("NFC", os.path.splitext(tail)[0])) for tail in tails
    )
    prefix = unicodedata.normalize("NFC", stem) + "_"
    pattern = re.compile(
        rf"{re.escape(prefix)}([2-9]|[1-9]\d+)(?:{names})(?i:{re.escape(suffix)})"
    )
    found = []
    for name, entry in _folder_names(source.parent, listings):
        if not name.startswith(prefix) or not pattern.fullmatch(name):
            continue
        path = source.parent / entry
        metadata = read_translation_metadata(path)
        if metadata is None or not _metadata_matches_source(
            path, source_path=source, target_lang=target_lang, surface=surface
        ):
            continue
        generated = _generated_at(metadata)
        if generated is not None and path.is_file():
            found.append((path, generated))
    return sorted(found, key=lambda item: item[1], reverse=True)


def _generated_at(metadata: dict[str, Any] | None) -> float | None:
    try:
        return datetime.fromisoformat(str((metadata or {}).get("generated_at") or "")).timestamp()
    except (ValueError, OverflowError, OSError) as exc:
        logger.debug(f"[续译检测] 成品标记里没有可用的生成时间：{exc!r}")
        return None


def continued_from(source_path: str | Path, baseline: str | Path) -> dict[str, float]:
    """这份译文接着 ``baseline`` 翻：连它自己接过的几份，记下文件名和这时的修改时间，写进新成品的标记。

    以后凭它认出「更早那份里的手改已经带过来了」。只记源文件旁边的；要在读底稿之前取。"""
    path = Path(baseline)
    if path.parent != Path(source_path).parent:
        return {}
    try:
        modified = path.stat().st_mtime
    except OSError as exc:
        logger.debug(f"[续译检测] 取不到底稿的修改时间：{path}：{exc!r}")
        return {}
    return {**_recorded_chain(read_translation_metadata(path)), path.name: modified}


def _recorded_chain(metadata: dict[str, Any] | None) -> dict[str, float]:
    chain = (metadata or {}).get("continued_from")
    if not isinstance(chain, dict):
        return {}
    return {str(name): float(value) for name, value in chain.items() if isinstance(value, (int, float))}


def _edits_left_out(older: Path, chain: dict[str, float]) -> bool:
    """``older`` 写好以后又改过，而且改动没带进后来那份（说不清也算）。"""
    try:
        modified = older.stat().st_mtime
    except FileNotFoundError:
        return False
    generated = _generated_at(read_translation_metadata(older))
    # 标记只记到秒，有的磁盘时间精度是两秒。
    return not any(
        limit is not None and modified <= limit + 2 for limit in (generated, chain.get(older.name))
    )


def pick_source_folder_baseline(
    source_path: str | Path,
    target_lang: str,
    surface: str,
    *,
    source_lang: str,
    formula_display_value_backfill: bool = True,
    listings: dict[Path, list[tuple[str, str]]] | None = None,
) -> Path | None:
    """接着翻时用哪一份：源文件旁边最新的那份译文（扫描和 Excel、Word 执行器共用）。

    续译、重新翻译都另写一份 ``a_2_…``，不带编号的 ``a_英文_双语`` 一般是最早那份。只有下面都成立才换成更新的，
    拿不准就仍用不带编号的那份：
    - 更早的那几份写好以后没再改过（可能有手改），或者改动已经带进这份（它是接着那份翻的，见 ``continued_from``）；
      没有标记的说不清，也当改过；
    - 它打得开，而且和当前源文件对得上（仅译文的成品对不上，不当底稿）。
    没翻完就停下的那份也算最新的：接着补它，更早的那份留在原处，不改也不删。
    """
    source = Path(source_path)
    first = match_source_folder_output(source, target_lang, surface)
    if surface not in ("excel", "word"):
        return first
    later = _later_source_folder_outputs(source, target_lang, surface, listings)
    first_generated = _generated_at(read_translation_metadata(first)) if first is not None else None
    for index, (candidate, generated) in enumerate(later):
        if first_generated is not None and first_generated >= generated:
            return first  # 不带编号的那份删掉过，后来又写了一份新的
        older = [path for path, _ in later[index + 1:]] + ([first] if first is not None else [])
        chain = _recorded_chain(read_translation_metadata(candidate))
        try:
            if any(_edits_left_out(path, chain) for path in older):
                continue
        except OSError as exc:
            logger.debug(f"[续译检测] 核对不了更早的译文，仍用不带编号的那份：{source}：{exc!r}")
            return first
        missing = baseline_missing_source_texts(
            source,
            candidate,
            surface=surface,
            target_lang=target_lang,
            source_lang=source_lang,
            formula_display_value_backfill=formula_display_value_backfill,
        )
        # 只有图片、批注这些变了：就停在这一份，由调用方说明并用当前源文件；退到更早那份，说不定没有记录、认不出来。
        if missing is not None and (not missing or getattr(missing, "change", "") == _SIDE_CHANGE):
            return candidate
    return first


# ---------------------------------------------------------------------------
# 底稿资格核查（检测层与 Excel/Word runner 共用）
# ---------------------------------------------------------------------------


# 与 word_document 的可见编号格式一致，另认「第一条」。只去掉一个完整编号，
# 不把「禁止：付款」或「1. 禁止：付款」当成「付款」。
_CN_NUMERALS = "零〇一二两三四五六七八九十百千万"
_WORD_NUMBERING = re.compile(
    rf"^(?:第[{_CN_NUMERALS}\d]+[章节篇卷部条]|[{_CN_NUMERALS}]+[、.．]"
    rf"|[（(][{_CN_NUMERALS}\d]+[）)]|[A-Za-z][.)）]|[•·▪▫●○◆◇■□]"
    r"|\d{1,3}(?:\.\d{1,3})*(?:[、)）]|[.．](?!\d))"
    r"|(?:\d{1,2}|\d{1,3}(?:\.\d{1,3})+)\s+)\s*"
)


def _unmatched_texts(
    source_plan: Any,
    baseline_plan: Any,
    *,
    keyed_by_sheet: bool,
    sheet_alias: dict[str, str],
    reverse: bool,
) -> list[str]:
    """正向查新增，反向查删除。每个单元的源文、整格原文和去编号文本共享一次匹配。"""
    def sheet_for(unit: Any, *, baseline: bool) -> str | None:
        data = getattr(unit, "data", None)
        if not keyed_by_sheet or not isinstance(data, dict):
            return None
        sheet = str(data.get("sheet") or "") or None
        return sheet_alias.get(sheet, sheet) if baseline and sheet else sheet

    inventory, requested = (source_plan, baseline_plan) if reverse else (baseline_plan, source_plan)
    # 同一段文字可能出现多次。按文档顺序取用，其他别名中的已用序号在查询时跳过。
    available: dict[tuple[str | None, str], list[int]] = {}
    for index in range(len(inventory.units) - 1, -1, -1):
        unit = inventory.units[index]
        sheet = sheet_for(unit, baseline=not reverse)
        texts = {str(unit.source_text or "").strip()}
        data = getattr(unit, "data", None)
        if isinstance(data, dict):
            texts.add(str(data.get("cell_text") or "").strip())
        if not keyed_by_sheet and not reverse:
            texts.update({_WORD_NUMBERING.sub("", text) for text in texts})
        for text in texts:
            if text:
                available.setdefault((sheet, text), []).append(index)

    consumed: set[int] = set()
    unmatched: list[str] = []
    for unit in requested.units:
        if reverse:
            if unit.status == COVERAGE_IGNORED:
                continue
        elif unit.status != COVERAGE_SOURCE_ONLY:
            continue
        source = str(unit.source_text or "").strip()
        if not source:
            continue
        sheet = sheet_for(unit, baseline=reverse)
        candidates = [source]
        if reverse and not keyed_by_sheet:
            candidates.append(_WORD_NUMBERING.sub("", source))
        # 源文件可能既有「合计」也有手写的「1. 合计」，优先匹配文档中靠前的一处。
        first = None
        for text in candidates:
            matches = available.get((sheet, text))
            while matches and matches[-1] in consumed:
                matches.pop()
            if matches and (first is None or matches[-1] < first):
                first = matches[-1]
        if first is None:
            unmatched.append(source)
        else:
            consumed.add(first)
    return unmatched


class BaselineDivergence(list):
    """底稿核查结果：仍是「分歧文本」列表（真假值、长度语义不变），另带两半明细。

    ``added`` 是源文件新增、底稿里没有的文本；``removed`` 是底稿里还在、源文件里
    已经删掉的源文（审计 高-9）。文本增删之外的差异用 change 描述。
    """

    def __init__(self, added: list[str], removed: list[str], *, change: str = "") -> None:
        super().__init__([change] if change else [*added, *removed])
        self.change = change
        self.added = list(added)
        self.removed = list(removed)


def describe_baseline_divergence(missing: list[str]) -> str:
    """「多出 N 处」/「缺少 M 处」/「多出 N 处、缺少 M 处」，给续译核对的提示文案用。"""
    if isinstance(missing, BaselineDivergence) and missing.change:
        return missing.change
    added = getattr(missing, "added", missing)
    removed = getattr(missing, "removed", [])
    parts = []
    if added:
        parts.append(f"多出 {len(added)} 处")
    if removed:
        parts.append(f"缺少 {len(removed)} 处")
    return "、".join(parts) + "内容"


def baseline_rejection_reason(missing: list[str] | None) -> str:
    if missing is None:
        return "无法与上次翻译结果核对"
    prefix = "中的" if getattr(missing, "change", "") else "比上次翻译时"
    return prefix + describe_baseline_divergence(missing)


def baseline_missing_source_texts(
    source_path: str | Path,
    baseline_path: str | Path,
    *,
    surface: str,
    target_lang: str,
    source_lang: str,
    baseline_plan: Any | None = None,
    formula_display_value_backfill: bool = True,
) -> list[str] | None:
    """核查上次产物有没有资格当续译底稿：源文件里有、底稿里没有的待译文本。

    续译的补译计划只看底稿自身——源文件在上次翻译之后新增的内容根本不在底稿里，
    照常续译会把它静默丢掉（既不翻译也不出现在产物里）。所以换底稿之前必须核对：
    源文件覆盖率计划里每一条 source_only 文本，都要能在底稿计划的文本全集里找到。

    仅空列表表示可复用。None 表示核查失败，非空列表表示有分歧，两者都必须用当前源文件。
    文本增删核查通过后，再按位置核对单元格和数值、按原文顺序核对段落；都对得上时，再看图片、页眉、批注
    这些正文以外的内容变过没有（``core.source_side_content``）。

    比对按多重集做「消耗式」匹配：源文件每一处待译文本消耗底稿里一次同文出现，
    消耗完还有剩就是新增。Excel 额外按分表名分桶——整张新增的工作表即使逐格文字
    都在旧表里出现过，也判为新增。Word 的预处理会给段落物化编号前缀（「1.1 概述」
    对「概述」），允许消耗一条去掉编号后与源文本相同的底稿文本（前缀容差），但同一条
    底稿文本只能被消耗一次——源文件新增的短段落不能靠别的段落带前缀的旧文本蒙混
    过关；Excel 无此机制，严格相等。
    """
    try:
        if surface == "excel":
            # 回填开关要和真正跑任务的补译计划一致：开关关着时公式格根本不进
            # 待译集合，硬要求底稿里有它们的显示值文本只会平白拒掉一份好底稿。
            sheet_names = own_sheet_titles(
                source_path,
                target_lang=target_lang,
                source_lang=source_lang,
                formula_display_value_backfill=formula_display_value_backfill,
            )
            source_plan = build_excel_coverage_plan(
                Path(source_path),
                target_lang=target_lang,
                source_lang=source_lang,
                formula_display_value_backfill=formula_display_value_backfill,
                original_sheet_names=sheet_names,
            )
            if baseline_plan is None:
                baseline_plan = build_excel_coverage_plan(
                    Path(baseline_path),
                    target_lang=target_lang,
                    source_lang=source_lang,
                    formula_display_value_backfill=formula_display_value_backfill,
                    original_sheet_names=sheet_names,
                )
        elif surface == "word":
            source_plan = build_word_coverage_plan(
                Path(source_path), target_lang=target_lang, source_lang=source_lang
            )
            if baseline_plan is None:
                baseline_plan = build_word_coverage_plan(
                    Path(baseline_path), target_lang=target_lang, source_lang=source_lang
                )
        else:
            return None
        keyed_by_sheet = surface == "excel"
        sheet_alias = _baseline_sheet_alias(source_plan, baseline_plan) if keyed_by_sheet else {}
        divergence = _compare_baseline_plans(
            source_plan, baseline_plan, keyed_by_sheet=keyed_by_sheet, sheet_alias=sheet_alias
        )
        if not divergence and side_content_changed(surface, source_path, baseline_path):
            return BaselineDivergence([], [], change=_SIDE_CHANGE)
        return divergence
    except Exception:  # noqa: BLE001 - 无法核实的底稿不能替代当前源文件。
        logger.debug(f"[续译核查] 无法核对上次结果，保留源文件：{source_path}", exc_info=True)
        return None


def _compare_baseline_plans(
    source_plan: Any, baseline_plan: Any, *, keyed_by_sheet: bool, sheet_alias: dict[str, str]
) -> list[str]:
    missing = _unmatched_texts(
        source_plan, baseline_plan, keyed_by_sheet=keyed_by_sheet, sheet_alias=sheet_alias, reverse=False
    )
    removed = _unmatched_texts(
        source_plan, baseline_plan, keyed_by_sheet=keyed_by_sheet, sheet_alias=sheet_alias, reverse=True
    )
    if missing or removed:
        return BaselineDivergence(missing, removed)
    if keyed_by_sheet:
        if not _excel_positions_match(source_plan, baseline_plan, sheet_alias):
            return BaselineDivergence([], [], change="单元格内容或位置有变化")
    elif not _word_order_matches(source_plan, baseline_plan):
        return BaselineDivergence([], [], change="段落内容或顺序有变化")
    return []


def _excel_positions_match(source_plan: Any, baseline_plan: Any, sheet_alias: dict[str, str]) -> bool:
    if (
        source_plan.value_digest is None
        or source_plan.value_digest != baseline_plan.value_digest
        or len(source_plan.sheet_names) != len(baseline_plan.sheet_names)
    ):
        return False
    # 同一位置只对源文半边，不能把上次补上的译文当作源文变化。
    cells = {}
    for unit in baseline_plan.units:
        sheet = unit.data["sheet"]
        cells[sheet_alias.get(sheet, sheet), unit.data["coordinate"]] = unit
    for unit in source_plan.units:
        previous = cells.pop((unit.data["sheet"], unit.data["coordinate"]), None)
        if previous is None:
            return False
        current = unit.data["cell_text"]
        if current not in (previous.source_text, previous.data["cell_text"]) and not _written_below(unit, previous):
            return False
    return not any(unit.status == COVERAGE_IGNORED for unit in cells.values())


def _written_below(unit: Any, previous: Any) -> bool:
    """「钢筋型号⏎HRB400」在源文件里被当成原文加译文，底稿里整段都还在、下面另写了译文：那一行是原文自己的。"""
    current = unit.data.get("cell_text") or f"{unit.source_text}\n{unit.target_text}"
    shown = previous.data.get("cell_text") or f"{previous.source_text}\n{previous.target_text}"
    return unit.status == COVERAGE_COVERED and shown.startswith(f"{current}\n")


def _word_order_matches(source_plan: Any, baseline_plan: Any) -> bool:
    # 覆盖计划已经把紧邻的译文并入原文段；不能直接比较 docx 段落下标。
    # 保留既有编号前缀容差。表格单元格和内容控件分组也要对应。
    previous = deque(baseline_plan.units)
    for unit in source_plan.units:
        old = previous.popleft() if previous else None
        if old is None or unit.kind != old.kind:
            return False
        if unit.kind == "table_cell" and unit.location != old.location:
            return False
        if unit.kind == "content_control" and unit.data["control_index"] != old.data["control_index"]:
            return False
        text = (unit.source_text or unit.target_text).strip()
        original = (old.source_text or old.target_text).strip()
        if text != original and not (
            unit.status == COVERAGE_SOURCE_ONLY and _WORD_NUMBERING.sub("", original) == text
        ):
            return False
        if unit.status == COVERAGE_COVERED and unit.target_text != old.target_text:
            if unit.kind == "table_cell":
                if not _written_below(unit, old):
                    return False
                continue
            # 「钢筋型号」下一段「HRB400」在源文件里被当成译文；底稿里上一句另有译文、这一段还跟在后面，
            # 说明它是原文自己的一段。
            own = previous.popleft() if old.status == COVERAGE_COVERED and previous else None
            if own is None or own.kind != unit.kind or (own.source_text or own.target_text).strip() != unit.target_text:
                return False
        elif unit.target_text and unit.target_text != old.target_text:
            return False
    # 原文段增删已由前面的次数核查处理，另核对不参加翻译的数值等。
    return not any(unit.status == COVERAGE_IGNORED for unit in previous)


def _baseline_sheet_alias(source_plan: Any, baseline_plan: Any) -> dict[str, str]:
    """底稿分表名 → 源文件分表名。

    上一轮开着「翻译工作表名称」时，底稿里的「报价单」已经叫「Quotation」，按分表名
    分桶对账会让每一格都对不上，整份文件被判「源文件已变化」、续译退化成全量重翻。
    改名不改顺序：两边参与计划的分表数一样时按位置一一对应；数量不同说明真的增删了
    分表，不做映射，照旧按名字对账。
    """
    source_names = tuple(getattr(source_plan, "sheet_names", ()) or ())
    baseline_names = tuple(getattr(baseline_plan, "sheet_names", ()) or ())
    if not source_names or len(source_names) != len(baseline_names):
        return {}
    return {
        baseline: source
        for baseline, source in zip(baseline_names, source_names)
        if baseline != source
    }


# ---------------------------------------------------------------------------
# PDF manifest 读取
# ---------------------------------------------------------------------------


def _load_pdf_manifests(resume_dir: Path, *, source_folder_mode: bool = False) -> list[dict[str, Any]]:
    try:
        manifests = list(pdf_resume_manifests(resume_dir))
        # 放回源文件夹时这次也输出到这里，执行器同样不用存在这里的旧页图。
        return pdf_manifests_apart(manifests, resume_dir) if source_folder_mode else manifests
    except Exception:  # noqa: BLE001 - resume detection is best effort.
        logger.debug(f"[续译检测] 读取 PDF 清单失败：{resume_dir}", exc_info=True)
        return []


def _normalize_relative(value: str) -> str:
    return str(value).replace("\\", "/").strip("/")


def _reusable_page_counts(
    manifest: dict[str, Any],
    reusable_cache: dict[str, dict[str, int]],
) -> dict[str, int]:
    """每个文件「续译时真正能复用」的页数——判定标准与 PDF runner 完全同源。

    以前这里自带一套「哪些页算翻完」的标准（含 emergency_normalized、只查
    文件名存在），比 runner 实际复用的标准（仅 success、排除占位页/超限页/
    审校失败页/质量旗标页）宽——弹窗报的剩余页数会比续译实际要跑的少，
    用户看到「还差 2 页」结果跑了 5 页。改为直接调 runner 的
    reusable_pdf_pages 数数（verify_images=False 跳过整图解码，扫描期只要
    计数），两边永远一个口径。
    """
    key = str(manifest["_resume_process_dir"])
    if key not in reusable_cache:
        counts: dict[str, int] = {}
        try:
            for relative, pages in reusable_pdf_pages(
                manifest, key, verify_images=False
            ).items():
                counts[relative] = len(pages)
        except Exception:  # noqa: BLE001 - 复用计数失败退回 0，不拖垮扫描。
            logger.debug(f"[续译检测] reusable_pdf_pages 失败：{key}", exc_info=True)
            counts = {}
        reusable_cache[key] = counts
    return reusable_cache[key]


# ---------------------------------------------------------------------------
# 主检测函数
# ---------------------------------------------------------------------------


def _output_coverage_plan(
    surface: str,
    output_path: Path,
    *,
    source_path: Path,
    target_lang: str,
    source_lang: str,
    formula_display_value_backfill: bool = True,
) -> Any:
    if surface == "excel":
        # 与 runner 的补译计划同一套开关：不然回填关闭的用户会看到弹窗报
        # 「还剩 N 处」、续译跑完却一格没动——正是下面注释里那个死循环观感。
        return build_excel_coverage_plan(
            output_path,
            target_lang=target_lang,
            source_lang=source_lang,
            formula_display_value_backfill=formula_display_value_backfill,
            original_sheet_names=own_sheet_titles(
                source_path,
                target_lang=target_lang,
                source_lang=source_lang,
                formula_display_value_backfill=formula_display_value_backfill,
            ),
        )
    return build_word_coverage_plan(output_path, target_lang=target_lang, source_lang=source_lang)


def count_untranslated_in_output(
    surface: str,
    output_path: str | Path,
    *,
    source_path: str | Path,
    target_lang: str,
    source_lang: str | None,
    formula_display_value_backfill: bool = True,
) -> int | None:
    """产物里还剩多少格/段没翻——与续译弹窗「补 N 格 / 补 N 段」同一口径。

    停止后的横幅和任务记录用它报「还有 N 段没翻」：以前停止那边按去重后的文本条数
    数、弹窗这边按产物里的位置数，同一份文件一边说 314、一边说 337。两边都走这一个
    函数，数字才对得上。数不出来（文件打不开、计划构建失败）返回 None。
    """
    if surface not in {"excel", "word"}:
        return None
    try:
        plan = _output_coverage_plan(
            surface,
            Path(output_path),
            source_path=Path(source_path),
            target_lang=target_lang,
            source_lang=source_lang or _DEFAULT_SOURCE_LANG,
            formula_display_value_backfill=formula_display_value_backfill,
        )
        return int(plan.summary.get(COVERAGE_SOURCE_ONLY, 0))
    except Exception:  # noqa: BLE001 - 数不出来就不报数，绝不拖垮任务收尾。
        logger.debug(f"[续译检测] 产物未译数统计失败：{output_path}", exc_info=True)
        return None


def _classify_excel_or_word(
    surface: str,
    matched: Path,
    *,
    item_path: Path,
    target_lang: str,
    source_lang: str,
    formula_display_value_backfill: bool = True,
) -> tuple[str, int | None]:
    try:
        plan = _output_coverage_plan(
            surface,
            matched,
            source_path=item_path,
            target_lang=target_lang,
            source_lang=source_lang,
            formula_display_value_backfill=formula_display_value_backfill,
        )
        # 只数 source_only：补译写回只处理 source_units，AMBIGUOUS（多行歧义格）
        # 补译碰都不碰。把它算进未译数，会出现「剩 3 处 → 续译 → 还是剩 3 处」
        # 的死循环观感——数字必须对应续译真正会消掉的量。
        untranslated = plan.summary.get(COVERAGE_SOURCE_ONLY, 0)
    except Exception:  # noqa: BLE001 - 覆盖率计划失败一律降级为 found，绝不拖垮扫描。
        logger.debug(f"[续译检测] 覆盖率计划失败，降级为 found：{matched}", exc_info=True)
        return "found", None
    # 底稿自身翻没翻完只是一半真相：源文件在上次翻译之后新增的内容不在底稿里，
    # 光看底稿会把「源文件已经变了」误报成「全部翻完」。
    missing = baseline_missing_source_texts(
        item_path,
        matched,
        surface=surface,
        target_lang=target_lang,
        source_lang=source_lang,
        baseline_plan=plan,
        formula_display_value_backfill=formula_display_value_backfill,
    )
    if missing is None or missing:
        # 核查失败或发现分歧时 runner 会拒用这份底稿、整份按源文件重翻
        # （已有译文由翻译记忆尽量复用）。必须原样上报「diverged」，不能把
        # 「要整份重翻」折算成一个更小的补译数字——那会让弹窗承诺一次并不
        # 存在的省钱。
        return "diverged", None
    return ("full" if untranslated == 0 else "partial"), untranslated


def _classify_pdf(
    resume_dir: Path,
    relative_path_str: str,
    source_filename: str,
    source_path: Path,
    target_lang: str,
    manifest_cache: dict[str, list[dict[str, Any]]],
    reusable_cache: dict[str, dict[str, int]],
    used_manifests: list[dict[str, Any]],
    *,
    source_folder_mode: bool = False,
) -> dict[str, Any]:
    if str(resume_dir) not in manifest_cache:
        manifest_cache[str(resume_dir)] = _load_pdf_manifests(resume_dir, source_folder_mode=source_folder_mode)

    def output_by_name() -> Path | None:
        if source_folder_mode:
            return match_source_folder_output(source_path, target_lang, "pdf")
        return match_previous_output(
            resume_dir, Path(relative_path_str).parent, source_filename, target_lang, "pdf"
        )

    # 和 PDF runner 的续译入口同一个函数：别的语言、别的文件的清单都不算。
    found = find_pdf_resume_file(
        manifest_cache[str(resume_dir)], _normalize_relative(relative_path_str), source_path, target_lang
    )
    if found is not None:
        manifest, record, unchanged = found
        used_manifests.append(manifest)
        matched_output: Path | None = None
        recorded_pdf_path = record.get("translated_pdf_path")
        if recorded_pdf_path:
            try:
                candidate = Path(str(recorded_pdf_path))
                if candidate.is_file():
                    matched_output = candidate
            except OSError:
                matched_output = None
        if matched_output is None:
            matched_output = output_by_name()
        if not unchanged:
            logger.debug("[续译检测] 无法确认 PDF 与上次一致，忽略旧页进度")
            return {
                "status": "diverged",
                "matched_output": str(matched_output) if matched_output else None,
                "untranslated_count": None,
                "page_done": None,
                "page_total": None,
            }
        page_total = _safe_int(record.get("page_count"))
        counts = _reusable_page_counts(manifest, reusable_cache)
        page_done = counts.get(Path(_normalize_relative(relative_path_str)).as_posix(), 0)
        if page_total <= 0:
            status = "found"
        elif page_done >= page_total:
            status = "full"
        else:
            status = "partial"
        return {
            "status": status,
            "matched_output": str(matched_output) if matched_output else None,
            "untranslated_count": None,
            "page_done": page_done,
            "page_total": page_total,
        }

    matched_output = output_by_name()
    if matched_output is None:
        return {
            "status": "none",
            "matched_output": None,
            "untranslated_count": None,
            "page_done": None,
            "page_total": None,
        }
    return {
        "status": "found",
        "matched_output": str(matched_output),
        "untranslated_count": None,
        "page_done": None,
        "page_total": None,
    }


def detect_previous_output(
    surface: str,
    items: list[Any],
    scan_roots: list[str | Path],
    custom_output_root: str | Path | None,
    target_lang: str,
    source_lang: str | None = None,
    preferred_dir: str | None = None,
    formula_display_value_backfill: bool = True,
    output_mode: str = "task_folder",
) -> dict[str, Any] | None:
    """检测扫描输入是否已有历史翻译产物；检测失败一律返回 None（绝不抛给调用方）。"""
    try:
        return _detect_previous_output_impl(
            surface,
            items,
            scan_roots,
            custom_output_root,
            target_lang,
            source_lang,
            preferred_dir,
            formula_display_value_backfill,
            output_mode,
        )
    except Exception:  # noqa: BLE001 - 检测是可选增强，绝不能拖垮扫描主流程。
        logger.warning("[续译检测] detect_previous_output 内部异常，按未检测到处理。", exc_info=True)
        return None


def _detect_previous_output_impl(
    surface: str,
    items: list[Any],
    scan_roots: list[str | Path],
    custom_output_root: str | Path | None,
    target_lang: str,
    source_lang: str | None,
    preferred_dir: str | None,
    formula_display_value_backfill: bool = True,
    output_mode: str = "task_folder",
) -> dict[str, Any] | None:
    resolved_source_lang = source_lang or _DEFAULT_SOURCE_LANG
    roots = _normalize_scan_roots(scan_roots)
    if not roots:
        return None

    custom_root = Path(custom_output_root).expanduser() if custom_output_root else None

    source_folder_mode = output_mode == "source_folder"
    per_root_dirs: dict[str, list[Path]] = {}
    if not source_folder_mode:
        for root in roots:
            per_root_dirs[str(root)] = _sort_dirs_newest_first(_root_output_dirs(root, custom_root))

    listings: dict[Path, list[tuple[str, str]]] = {}
    valid_preferred = _is_valid_preferred_dir(preferred_dir)

    source_folder_hits = (
        any(
            match_source_folder_output(Path(raw_path), target_lang, surface)
            or (
                surface in ("excel", "word")
                and _later_source_folder_outputs(Path(raw_path), target_lang, surface, listings)
            )
            for item in items
            for raw_path in [_item_path(item)]
            if raw_path
        )
        if source_folder_mode
        else False
    )
    manifest_cache: dict[str, list[dict[str, Any]]] = {}
    if source_folder_mode and surface == "pdf" and not source_folder_hits:
        # 停得早、还没写出 PDF 的，画好的页也在进度记录里。
        manifest_cache = {str(root): _load_pdf_manifests(root, source_folder_mode=True) for root in roots}
        source_folder_hits = any(manifest_cache.values())
    has_any_candidate = (
        source_folder_hits if source_folder_mode else valid_preferred is not None or any(per_root_dirs.values())
    )
    if not has_any_candidate:
        return None

    single_root = len(roots) == 1

    candidates: list[dict[str, str]] = []
    selected_dir: Path | None = None

    if source_folder_mode:
        # The source folder itself is the read-only baseline for a source-folder
        # task.  It is also the output root for the next run; writers resolve a
        # fresh revision/file name and never replace the source file.
        selected_dir = roots[0] if single_root else None
        candidates = [
            {
                "dir": str(roots[0]),
                "label": "源文件夹",
                "timestamp": _dir_timestamp(roots[0]).strftime("%Y-%m-%d %H:%M:%S"),
            }
        ] if single_root else []
    elif single_root:
        dirs = per_root_dirs[str(roots[0])]
        candidates = [
            {
                "dir": str(d),
                "label": _format_time_label(_dir_timestamp(d)),
                "timestamp": _dir_timestamp(d).strftime("%Y-%m-%d %H:%M:%S"),
            }
            for d in dirs[:_MAX_CANDIDATES]
        ]
        if valid_preferred is not None:
            selected_dir = valid_preferred
        elif dirs:
            selected_dir = dirs[0]
    else:
        candidates = []
        if valid_preferred is not None:
            selected_dir = valid_preferred

    def resume_dir_for_root(root: Path) -> Path | None:
        if source_folder_mode:
            return root
        if valid_preferred is not None:
            return valid_preferred
        dirs = per_root_dirs[str(root)]
        return dirs[0] if dirs else None

    used_manifests: list[dict[str, Any]] = []
    reusable_cache: dict[str, dict[str, int]] = {}
    files: list[dict[str, Any]] = []
    counts = {"full": 0, "partial": 0, "none": 0, "found": 0, "diverged": 0}
    pdf_page_done_total = 0
    pdf_page_total_total = 0
    pdf_has_page_data = False

    for item in items:
        raw_path = _item_path(item)
        if not raw_path:
            continue
        item_path = Path(raw_path)
        root = _root_for_item(item_path, roots)
        entry: dict[str, Any] = {
            "path": str(item_path),
            "status": "none",
            "matched_output": None,
            "untranslated_count": None,
            "page_done": None,
            "page_total": None,
        }

        resume_dir = resume_dir_for_root(root) if root is not None else None
        # 逐文件兜底：一个文件的分类炸了（坏 manifest 字段、坏产物文件），只降级
        # 这一个条目为 none，不能把整批文件的检测结果一起拖成 None。
        try:
            if resume_dir is not None and root is not None:
                rel_dir, source_filename = _relative_dir_and_name(item_path, root)

                if source_folder_mode and surface != "pdf":
                    matched = pick_source_folder_baseline(
                        item_path,
                        target_lang,
                        surface,
                        source_lang=resolved_source_lang,
                        formula_display_value_backfill=formula_display_value_backfill,
                        listings=listings,
                    )
                    entry["matched_output"] = str(matched) if matched else None
                    if matched:
                        status, untranslated = _classify_excel_or_word(
                            surface,
                            matched,
                            item_path=item_path,
                            target_lang=target_lang,
                            source_lang=resolved_source_lang,
                            formula_display_value_backfill=formula_display_value_backfill,
                        )
                        entry["status"] = status
                        entry["untranslated_count"] = untranslated
                elif surface == "pdf":
                    relative_path_str = str(rel_dir / source_filename) if str(rel_dir) != "." else source_filename
                    result = _classify_pdf(
                        resume_dir,
                        relative_path_str,
                        source_filename,
                        item_path,
                        target_lang,
                        manifest_cache,
                        reusable_cache,
                        used_manifests,
                        source_folder_mode=source_folder_mode,
                    )
                    entry.update(result)
                    if result["page_total"] is not None:
                        pdf_has_page_data = True
                        pdf_page_done_total += result["page_done"] or 0
                        pdf_page_total_total += result["page_total"] or 0
                else:
                    matched = match_previous_output(
                        resume_dir, rel_dir, source_filename, target_lang, surface
                    )
                    if matched is None:
                        entry["status"] = "none"
                    else:
                        entry["matched_output"] = str(matched)
                        status, untranslated = _classify_excel_or_word(
                            surface,
                            matched,
                            item_path=item_path,
                            target_lang=target_lang,
                            source_lang=resolved_source_lang,
                            formula_display_value_backfill=formula_display_value_backfill,
                        )
                        entry["status"] = status
                        entry["untranslated_count"] = untranslated
        except Exception:  # noqa: BLE001
            logger.debug(f"[续译检测] 单文件分类失败，按 none 处理：{item_path}", exc_info=True)

        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
        files.append(entry)

    if source_folder_mode and surface == "pdf" and counts["none"] == len(files):
        return None  # 进度记录都是同一个文件夹里别的文件的

    last_task_stopped: bool | None = None
    last_time_label: str | None = None
    if selected_dir is not None:
        last_time_label = _format_time_label(_dir_timestamp(selected_dir))
        if surface == "pdf":
            # 只看这几份文件用到的清单：别的文件、别的语言那次停没停，和这次无关。
            stopped_values = [item.get("stopped") for item in used_manifests]
            if stopped_values and all(isinstance(value, bool) for value in stopped_values):
                last_task_stopped = any(stopped_values)

    summary: dict[str, Any] = {
        "full": counts["full"],
        "partial": counts["partial"],
        "none": counts["none"],
        "found": counts["found"],
        # 源文件在上次翻译后有改动：底稿/页存档当不了续译起点，续译时整份重翻。
        "diverged": counts["diverged"],
        "page_done": pdf_page_done_total if pdf_has_page_data else None,
        "page_total": pdf_page_total_total if pdf_has_page_data else None,
        "last_task_stopped": last_task_stopped,
        "last_time_label": last_time_label,
    }

    return {
        "target_lang": target_lang,
        "candidates": candidates,
        "selected_dir": str(selected_dir) if selected_dir is not None else None,
        "files": files,
        "summary": summary,
    }
