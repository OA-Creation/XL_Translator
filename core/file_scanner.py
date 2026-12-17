"""
文件扫描模块。
支持两种输入：
1) 文件夹路径：递归扫描目录下所有 .xlsx / .xls
2) 单文件路径：若为支持类型则仅返回该文件

嵌入图片 / 文本框计数：用与 `core/xlsx_patcher.py` 相同的
思路——把 .xlsx 当 zip 直接解析目标部件的 XML，只统计「有多少」，不读取、不搬运
图片本身。用于扫描阶段给界面提示「这些内容当前不会被翻译」，不接入翻译主流程。
"""
import dataclasses
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger
from lxml import etree

from core import office_parse_cache
from core.source_stats import DEFAULT_TIME_BUDGET_SECONDS, ScanBudget, file_size, xml_parts_size
from core.user_facing_errors import humanize_error
from core.output_metadata import is_translation_output
from core.output_dir_names import LEGACY_OUTPUT_DIR_MARKER, is_under_generated_output_dir
from core.opc_package import resolve_part as _resolve_part
from core.xlsx_names import (
    NS_A,
    NS_XDR,
    REL_TYPE_COMMENTS,
    REL_TYPE_THREADED_COMMENT,
)

SUPPORTED_EXCEL_SUFFIXES = {".xlsx", ".xls"}
# Translator owns output folders with this marker.  Keeping the exclusion at
# the scanner boundary prevents a recursive scan from treating a previous
# bilingual result as new source input.
# 中文界面建的那种（老名字）；按界面语言起名、四种都认见 core/output_dir_names.py。
GENERATED_OUTPUT_DIR_MARKER = LEGACY_OUTPUT_DIR_MARKER


@dataclass
class FileItem:
    path: Path
    name: str                          # 不含扩展名
    size_kb: float
    sheets: list[str] = field(default_factory=list)
    original_path: Path | None = None  # 用于记录原 .xls 路径
    relative_path: str = ""
    format: str = "xlsx"
    risk: dict[str, object] = field(default_factory=dict)
    # 非空文本单元格总数，与 Word 的 paragraph_count 同为不去重、不过滤的结构计数；
    # 运行时真正送模型的词条数会在全局去重和语种过滤后小得多。
    text_cell_count: int = 0
    # 嵌入图片数量：常规浮动图片（xl/drawings/drawingN.xml 里的 <xdr:pic>）
    # + WPS 单元格图片（xl/cellimages.xml 的 <etc:cellImage>，供 DISPIMG 公式引用）
    # + Excel「置于单元格内」的图片（xl/richData/rdrichvalue.xml 里结构类型为
    #   _localImage 的 <rv> 条目；股票、地理位置等非图片富数据已排除）。
    # None 表示扫描阶段无法确认：目前仅 .xls 走这个分支（需先经 Excel COM 转换
    # 成 .xlsx 才能看到这些部件），不代表「确认没有图片」。
    image_count: int | None = None
    # 含文字的文本框/形状数量：xl/drawings/drawingN.xml 里 <xdr:sp> 元素中，
    # 其 <a:t> 至少有一处非空文本的个数；纯装饰性形状（无文字）不计入。
    # None 语义同 image_count：目前仅 .xls 为 None。
    shape_text_count: int | None = None
    # 带批注的单元格数量（批注文字不翻译，原样保留）。同一格上的多条回复算一条。
    # None 语义同 image_count：目前仅 .xls 为 None。
    comment_count: int | None = None
    # 读取时没有打开它数（文件大或这次读取已经数了够久，见 core/source_stats.py）：
    # 上面的计数都还不知道，界面显示「统计中」，随后逐个统计接口再数。
    counts_pending: bool = False


@dataclass
class ScanSkippedItem:
    """One source that was visible to the scan but cannot be selected."""

    path: Path
    relative_path: str
    reason: str
    format: str = ""


@dataclass
class ExcelScanResult:
    """Typed Excel scan result used by the local API/UI contract.

    ``scan_path`` remains a compatibility wrapper returning only selectable
    items; new code should call :func:`scan_excel_sources` when it must expose
    skipped files, counts and `.xls` compatibility risk to the user.
    """

    root: Path
    items: list[FileItem] = field(default_factory=list)
    skipped: list[ScanSkippedItem] = field(default_factory=list)

    @property
    def summary(self) -> dict[str, int]:
        # image_count / shape_text_count 在部分文件（目前是 .xls）上是 None
        # （「数不出来」），不能当 0 加进汇总，否则会和「确认没有」混为一谈。
        # 因此汇总里额外给出 *_unknown_files，统计有多少文件的计数是未知的。
        # 「统计中」的文件还没数，不是「数不出来」：不进已知合计，也不进 *_unknown_files。
        counted = [item for item in self.items if not item.counts_pending]
        known_image_counts = [
            item.image_count for item in counted if item.image_count is not None
        ]
        known_shape_text_counts = [
            item.shape_text_count
            for item in counted
            if item.shape_text_count is not None
        ]
        return {
            "scanned_count": len(self.items),
            "selected_count": len(self.items),
            "sheet_count": sum(len(item.sheets) for item in self.items),
            "text_cell_count": sum(item.text_cell_count for item in self.items),
            "xls_count": sum(1 for item in self.items if item.format == "xls"),
            "skipped_count": len(self.skipped),
            "image_count": sum(known_image_counts),
            "image_count_unknown_files": sum(
                1 for item in counted if item.image_count is None
            ),
            "shape_text_count": sum(known_shape_text_counts),
            "shape_text_count_unknown_files": sum(
                1 for item in counted if item.shape_text_count is None
            ),
            "comment_count": sum(
                item.comment_count
                for item in counted
                if item.comment_count is not None
            ),
            "comment_count_unknown_files": sum(
                1 for item in counted if item.comment_count is None
            ),
            "counts_pending_count": sum(1 for item in self.items if item.counts_pending),
        }

    @property
    def risk(self) -> dict[str, object]:
        xls_count = self.summary["xls_count"]
        # 只有真有 .xls 文件时才值得探一次 soffice——没有 .xls 的扫描不该为一个
        # 用不上的字段多付一次文件系统查找的代价。
        has_libreoffice = False
        if xls_count:
            from core.xls_converter import (
                describe_xls_compatibility_consequence,
                libreoffice_xls_conversion_available,
            )

            has_libreoffice = libreoffice_xls_conversion_available()
        return {
            "has_xls": bool(xls_count),
            "xls_count": xls_count,
            "requires_explicit_compatibility_confirmation": bool(xls_count),
            # 前端弹窗按这个字段切换「允许兼容转换」的文案变体——装了 LibreOffice
            # 的机器上，兼容转换不再等于「公式变数值」。
            "libreoffice_available": has_libreoffice,
            "message": (
                "检测到 .xls 文件：优先用本机 Microsoft Excel 高保真转换；"
                "若确认改用兼容转换"
                + describe_xls_compatibility_consequence(has_libreoffice=has_libreoffice)
                if xls_count
                else ""
            ),
        }


def is_supported_excel_file(path: str | Path) -> bool:
    """判断是否为可处理的单个 Excel 文件（排除 ~ 临时文件）。"""
    path = Path(path)
    return (
        path.is_file()
        and path.suffix.lower() in SUPPORTED_EXCEL_SUFFIXES
        and not path.name.startswith("~")
    )


def _is_generated_output(path: Path) -> bool:
    """跳过程序自己生成的输出目录，避免双语结果在下次扫描时被重复纳入任务。"""
    return is_under_generated_output_dir(path.parts)


def scan_path(path: str | Path, *, budget: ScanBudget | None = None) -> list[FileItem]:
    """Compatibility entry point returning selectable Excel items only."""
    return scan_excel_sources(path, budget=budget).items


# 读取时单个文件最多数这么多：工作表和共享字符串 XML 解压后的大小。云端实测约 0.13 秒/MB，
# 普通笔记本再慢 2–3 倍；100 万个格子的表有 130 MB，读取里数要 17 秒。
EXCEL_SCAN_MAX_XML_BYTES = 8 * 1024 * 1024
_excel_xml_size = xml_parts_size(("xl/worksheets/", "xl/sharedStrings"))


def excel_scan_cost(path: Path) -> float | None:
    if path.suffix.lower() == ".xls":
        # 老格式不是 zip；按文件大小估，BIFF 比 XML 紧凑得多，乘一个系数和 xlsx 对齐。
        size = file_size(path)
        return None if size is None else size * 4
    return _excel_xml_size(path)


def excel_scan_budget(*, list_only: bool = False) -> ScanBudget:
    """Excel 页读取的规则；``list_only`` 时只用记住的结果（点开始时）。"""
    return ScanBudget(
        kind="excel",
        max_cost=EXCEL_SCAN_MAX_XML_BYTES,
        cost=excel_scan_cost,
        time_budget=0.0 if list_only else DEFAULT_TIME_BUDGET_SECONDS,
    )


def scan_excel_sources(path: str | Path, *, budget: ScanBudget | None = None) -> ExcelScanResult:
    """Recursively scan Excel input while retaining skipped-source evidence.

    ``budget`` (core/source_stats.py) decides which files are counted now; the
    others come back with ``counts_pending`` for the per-file count.  Without
    it every file is opened and counted, as before.
    """
    source = Path(path).expanduser()
    root = source if source.is_dir() else source.parent
    result = ExcelScanResult(root=root)
    if not source.exists():
        reason = f"路径不存在：{source}"
        logger.warning(reason)
        result.skipped.append(ScanSkippedItem(source, source.name, reason))
        return result

    if source.is_file():
        if is_translation_output(source):
            return result
        _scan_one_excel_file(source, source.parent, result, budget)
    elif source.is_dir():
        for candidate in sorted(source.rglob("*")):
            if not candidate.is_file():
                continue
            # 点开头的也不算：macOS 在 U 盘、网络盘上给每个文件配的「._文件名」不是表格，
            # 以前会逐个报成「读取失败」。PDF 和扩展类型的扫描一直是这样跳过的。
            if candidate.name.startswith(("~", ".")):
                continue
            try:
                relative = candidate.relative_to(source)
            except ValueError:
                relative = candidate.name
            if _is_generated_output(Path(relative)):
                continue
            if candidate.suffix.lower() not in SUPPORTED_EXCEL_SUFFIXES:
                continue
            if is_translation_output(candidate):
                continue
            _scan_one_excel_file(candidate, source, result, budget)
    else:
        result.skipped.append(
            ScanSkippedItem(source, source.name, f"路径既不是文件也不是目录：{source}")
        )

    result.items.sort(key=lambda item: str(item.path))
    result.skipped.sort(key=lambda item: str(item.path))
    logger.info(
        f"Excel 扫描完成：{source}，可选 {len(result.items)}，跳过 {len(result.skipped)}"
    )
    return result


def _scan_one_excel_file(
    path: Path,
    root: Path,
    result: ExcelScanResult,
    budget: ScanBudget | None = None,
) -> None:
    if not is_supported_excel_file(path):
        result.skipped.append(
            ScanSkippedItem(
                path=path,
                relative_path=_relative_path(path, root),
                reason="不支持的 Excel 文件或 Office 临时文件",
                format=path.suffix.lower().lstrip("."),
            )
        )
        return
    try:
        if budget is None:
            result.items.append(_build_file_item(path, root=root))
            return
        remembered = budget.remembered(path)
        if remembered is not None:
            result.items.append(
                dataclasses.replace(remembered, path=path, relative_path=_relative_path(path, root))
            )
        elif budget.allows(path):
            result.items.append(budget.count(path, lambda: _build_file_item(path, root=root)))
        else:
            result.items.append(_pending_file_item(path, root))
    except Exception as exc:  # scan must not hide a corrupt/unreadable file
        # 这句会原样出现在「查看扫描报告」里。原来直接拼 str(exc)，用户看到的是
        # File is not a zip file 之类的英文库报错，既不知道是哪一类问题也不知道怎么办。
        message = "读取失败：" + humanize_error(
            exc, fallback="无法读取该文件，可能已损坏或格式与扩展名不符。"
        )
        logger.warning(f"扫描文件失败 {path.name}：{exc!r}")
        result.skipped.append(
            ScanSkippedItem(
                path=path,
                relative_path=_relative_path(path, root),
                reason=message,
                format=path.suffix.lower().lstrip("."),
            )
        )


def _count_xlsx_text_cells(wb) -> int:
    """统计 .xlsx 内的非空文本单元格总数（不去重、不按语种过滤）。"""
    total = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            for value in row:
                if isinstance(value, str) and value.strip():
                    total += 1
    return total


def _count_xls_text_cells(wb) -> int:
    """统计 .xls 内的非空文本单元格总数，无需先转换为 .xlsx。"""
    total = 0
    for index in range(wb.nsheets):
        sheet = wb.sheet_by_index(index)
        try:
            for row in range(sheet.nrows):
                for value in sheet.row_values(row):
                    if isinstance(value, str) and value.strip():
                        total += 1
        finally:
            # on_demand 打开时逐表释放，避免大文件把整本工作簿留在内存里
            wb.unload_sheet(index)
    return total


_DRAWING_PART_RE = re.compile(r"^xl/drawings/drawing\d+\.xml$")
# 传统批注（Excel 里的「注释」）与新版对话式批注。Excel 写新版批注时会同时留一份
# 传统批注做兼容，两边的 ref 指的是同一个格子——按 (工作表, ref) 去重，否则同一条
# 批注会被数两遍。批注部件按工作表的关系文件找，不按文件名猜：Excel 写成
# xl/comments1.xml，openpyxl 等工具写成 xl/comments/comment1.xml，名字不可靠，
# 关系才是翻译时实际读取的依据（见 core.xlsx_embedded_text._sheet_parts）。
_SHEET_RELS_PART_RE = re.compile(r"^xl/worksheets/_rels/([^/]+\.xml)\.rels$")
_COMMENT_REL_TAGS = {REL_TYPE_COMMENTS: "comment", REL_TYPE_THREADED_COMMENT: "threadedComment"}
_CELL_IMAGES_PART = "xl/cellimages.xml"
_RICH_VALUE_PART = "xl/richData/rdrichvalue.xml"
_RICH_VALUE_STRUCTURE_PART = "xl/richData/rdrichvaluestructure.xml"
_RICH_VALUE_REL_PART = "xl/richData/richValueRel.xml"
# 「置于单元格内」的本地图片在结构表里的类型名；其余类型（_linkedEntity2 等
# 股票/地理位置富数据）不是图片，不能计入。
_LOCAL_IMAGE_STRUCTURE_TYPE = "_localImage"
_XDR_PIC_TAG = f"{{{NS_XDR}}}pic"
_XDR_SP_TAG = f"{{{NS_XDR}}}sp"
_A_T_TAG = f"{{{NS_A}}}t"


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _count_drawing_part(data: bytes) -> tuple[int, int]:
    """解析单个 xl/drawings/drawingN.xml：统计图片数与含文字形状数。

    复用 xlsx_patcher.fix_drawing_anchors 已验证过的命名空间常量和解析思路，
    不另起一套。图片：<xdr:pic> 元素（含嵌套在组合形状 <xdr:grpSp> 内的）。
    含文字形状：<xdr:sp> 且其 <a:t> 至少一处非空文本，纯装饰形状不计。
    """
    root = etree.fromstring(data)
    image_count = sum(1 for _ in root.iter(_XDR_PIC_TAG))
    shape_text_count = 0
    for sp in root.iter(_XDR_SP_TAG):
        if any((t.text or "").strip() for t in sp.iter(_A_T_TAG)):
            shape_text_count += 1
    return image_count, shape_text_count


def _count_cell_images_part(data: bytes) -> int:
    """WPS xl/cellimages.xml：每个 <etc:cellImage> 子元素对应一张被 DISPIMG
    公式引用的单元格内图片，按子元素计数（不依赖其内部是否套 <xdr:pic>）。
    """
    root = etree.fromstring(data)
    return sum(1 for child in root if _local_name(child.tag) == "cellImage")


def _local_image_structure_indexes(data: bytes) -> set[int]:
    """xl/richData/rdrichvaluestructure.xml：哪些结构下标代表「本地图片」。

    富数据条目 <rv s="N"> 里的 N 是结构表下标（按 <s> 出现顺序从 0 起）。只有
    t="_localImage" 的结构才是「置于单元格内」的图片，股票、地理位置等富数据
    各有自己的类型名。不做这层过滤的话，一张图都没有的股票表会被报成一堆图片。
    """
    root = etree.fromstring(data)
    structures = [child for child in root if _local_name(child.tag) == "s"]
    return {
        index
        for index, structure in enumerate(structures)
        if structure.get("t") == _LOCAL_IMAGE_STRUCTURE_TYPE
    }


def _count_rich_value_images(data: bytes, image_structures: set[int]) -> int:
    """xl/richData/rdrichvalue.xml：只数结构下标落在 image_structures 里的条目。"""
    root = etree.fromstring(data)
    count = 0
    for child in root:
        if _local_name(child.tag) != "rv":
            continue
        try:
            index = int(child.get("s"))
        except (TypeError, ValueError):
            continue
        if index in image_structures:
            count += 1
    return count


def _count_rich_value_rels(data: bytes) -> int:
    """xl/richData/richValueRel.xml：<rel> 直接指向被富数据引用的图片文件。

    仅在结构表缺失或解析失败时兜底。同一张图片被多个单元格引用时会少算，但绝
    不会把非图片富数据算成图片——宁可少报，不能虚报给用户看的数字。
    """
    root = etree.fromstring(data)
    return sum(1 for child in root if _local_name(child.tag) == "rel")


def _count_comment_refs(data: bytes, tag: str) -> set[str]:
    """收集一个批注部件里所有带批注的单元格地址。

    按地址去重：一个格子上挂三条回复是一条批注，不是三条。
    """
    root = etree.fromstring(data)
    refs: set[str] = set()
    for node in root.iter():
        if _local_name(node.tag) != tag:
            continue
        ref = (node.get("ref") or "").strip()
        if ref:
            refs.add(ref)
    return refs


def _count_xlsx_comments(archive: zipfile.ZipFile, names: list[str], label: str) -> int:
    """统计 .xlsx 内带批注的单元格数量（传统批注 ∪ 新版对话式批注）。"""
    available = set(names)
    total = 0
    for name in names:
        match = _SHEET_RELS_PART_RE.match(name)
        if not match:
            continue
        sheet_part = f"xl/worksheets/{match.group(1)}"
        refs: set[str] = set()
        try:
            rels = etree.fromstring(archive.read(name))
        except Exception as exc:
            logger.debug(f"解析 {name} 失败（{label}）：{exc}")
            continue
        for rel in rels:
            tag = _COMMENT_REL_TAGS.get(str(rel.get("Type") or ""))
            if tag is None or str(rel.get("TargetMode") or "") == "External":
                continue
            part = _resolve_part(sheet_part, rel.get("Target") or "")
            if part not in available:
                continue
            try:
                refs.update(_count_comment_refs(archive.read(part), tag))
            except Exception as exc:
                logger.debug(f"解析 {part} 失败（{label}）：{exc}")
        total += len(refs)
    return total


def _count_xlsx_images_and_shapes(path: Path) -> tuple[int, int, int]:
    """统计 .xlsx 内嵌入图片数、含文字文本框/形状数、带批注单元格数。

    只读取需要的 zip 部件，不解压整包。任何部件缺失或解析失败都不应让扫描
    失败——按 0 处理并继续，损坏文件的判定仍然只看 _build_file_item 外层
    是否抛异常。
    """
    image_count = 0
    shape_text_count = 0
    comment_count = 0
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            comment_count = _count_xlsx_comments(archive, names, path.name)
            for name in names:
                if not _DRAWING_PART_RE.match(name):
                    continue
                try:
                    images, shapes = _count_drawing_part(archive.read(name))
                except Exception as exc:
                    logger.debug(f"解析 {name} 失败（{path.name}）：{exc}")
                    continue
                image_count += images
                shape_text_count += shapes

            if _CELL_IMAGES_PART in names:
                try:
                    image_count += _count_cell_images_part(
                        archive.read(_CELL_IMAGES_PART)
                    )
                except Exception as exc:
                    logger.debug(f"解析 cellimages.xml 失败（{path.name}）：{exc}")

            image_structures: set[int] | None = None
            if _RICH_VALUE_STRUCTURE_PART in names:
                try:
                    image_structures = _local_image_structure_indexes(
                        archive.read(_RICH_VALUE_STRUCTURE_PART)
                    )
                except Exception as exc:
                    logger.debug(f"解析 richData 结构表失败（{path.name}）：{exc}")

            if image_structures is not None and _RICH_VALUE_PART in names:
                try:
                    image_count += _count_rich_value_images(
                        archive.read(_RICH_VALUE_PART), image_structures
                    )
                except Exception as exc:
                    logger.debug(f"解析 richData 部件失败（{path.name}）：{exc}")
            elif _RICH_VALUE_REL_PART in names:
                try:
                    image_count += _count_rich_value_rels(
                        archive.read(_RICH_VALUE_REL_PART)
                    )
                except Exception as exc:
                    logger.debug(f"解析 richValueRel.xml 失败（{path.name}）：{exc}")
    except Exception as exc:
        logger.debug(f"统计嵌入图片/文本框/批注失败（{path.name}）：{exc}")
        return 0, 0, 0
    return image_count, shape_text_count, comment_count


def _relative_path(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


def _pending_file_item(path: Path, root: Path) -> FileItem:
    """没打开的文件：只有名字、大小和格式，计数等逐个统计。"""
    is_xls = path.suffix.lower() == ".xls"
    return FileItem(
        path=path,
        name=path.stem,
        size_kb=round(path.stat().st_size / 1024, 1),
        original_path=path if is_xls else None,
        relative_path=_relative_path(path, root),
        format=path.suffix.lower().lstrip("."),
        risk=_xls_file_risk() if is_xls else {},
        counts_pending=True,
    )


def _xls_file_risk() -> dict[str, object]:
    from core.xls_converter import (
        describe_xls_compatibility_consequence,
        libreoffice_xls_conversion_available,
    )

    return {
        "compatibility_required": True,
        "message": (
            ".xls 需通过本机 Microsoft Excel 高保真转换；"
            "或经用户明确确认后改用兼容转换"
            + describe_xls_compatibility_consequence(
                has_libreoffice=libreoffice_xls_conversion_available()
            )
        ),
    }


def _xlsx_has_formula_tags(path: Path) -> bool:
    """Quick zip scan to check whether any worksheet XML contains a formula element."""
    try:
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                lowered = name.lower()
                if lowered.startswith("xl/worksheets/") and lowered.endswith(".xml"):
                    data = archive.read(name)
                    if (
                        b"<f>" in data
                        or b"<f " in data
                        or b":f>" in data
                        or b":f " in data
                    ):
                        return True
    except Exception as exc:  # noqa: BLE001 - conservative fallback to assume formulas exist
        logger.debug(f"检查 Excel 公式标签失败（{path.name}）：{exc!r}")
        return True
    return False


def _openpyxl_compat() -> Any:
    """Deferred import so startup does not pull in openpyxl."""
    from core import openpyxl_compat

    return openpyxl_compat


def _xlrd_module() -> Any:
    """Deferred import so startup does not pull in xlrd."""
    return office_parse_cache.import_xlrd()


def _build_xlsx_scan_facts(path: Path) -> dict[str, Any]:
    """Scan an ``.xlsx`` workbook into lightweight ``excel.parse_facts`` (``scope='scan'``)."""
    load_workbook = _openpyxl_compat().load_workbook
    wb = load_workbook(str(path), read_only=True, data_only=True)
    try:
        sheets = list(wb.sheetnames)
        worksheet_count = len(wb.worksheets)
        text_cell_count = _count_xlsx_text_cells(wb)
    finally:
        wb.close()
    image_count, shape_text_count, comment_count = _count_xlsx_images_and_shapes(path)
    return {
        "schema": office_parse_cache.EXCEL_FACTS_SCHEMA,
        "format": "xlsx",
        "sheets": sheets,
        "worksheet_count": worksheet_count,
        "text_cell_count": text_cell_count,
        "image_count": image_count,
        "shape_text_count": shape_text_count,
        "comment_count": comment_count,
    }


def _build_xlsx_parse_facts(
    path: Path,
    *,
    marked_fn: Callable[..., dict[str, str]] | None = None,
    embedded_fn: Callable[..., Any] | None = None,
    chart_fn: Callable[..., tuple[Any, int]] | None = None,
) -> dict[str, Any]:
    """Parse an ``.xlsx`` workbook into full option-independent ``excel.parse_facts``."""
    load_workbook = _openpyxl_compat().load_workbook

    display_text_counts: dict[str, int] = {}
    text_cell_count = 0
    wb = load_workbook(str(path), read_only=True, data_only=True)
    try:
        sheets = list(wb.sheetnames)
        worksheets = wb.worksheets
        worksheet_count = len(worksheets)
        for ws in worksheets:
            for row in ws.iter_rows(values_only=True):
                for value in row:
                    if isinstance(value, str):
                        trimmed = value.strip()
                        if trimmed:
                            text_cell_count += 1
                            display_text_counts[trimmed] = display_text_counts.get(trimmed, 0) + 1
    finally:
        wb.close()

    if _xlsx_has_formula_tags(path):
        non_formula_seen: dict[str, None] = {}
        wb_formula = load_workbook(str(path), read_only=True, data_only=False)
        try:
            for ws in wb_formula.worksheets:
                for row in ws.iter_rows():
                    for cell in row:
                        if cell.data_type == "f":
                            continue
                        val = cell.value
                        if isinstance(val, str):
                            trimmed = val.strip()
                            if trimmed:
                                non_formula_seen.setdefault(trimmed, None)
        finally:
            wb_formula.close()
        non_formula_texts = list(non_formula_seen.keys())
    else:
        non_formula_texts = list(display_text_counts.keys())

    image_count, shape_text_count, comment_count = _count_xlsx_images_and_shapes(path)

    marked_sources: dict[str, str] | None = None
    if marked_fn is not None:
        try:
            marked_sources = marked_fn(path, wanted=None)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"收集 Excel 富文本标记失败（{path.name}）：{exc!r}")
            marked_sources = None

    embedded_ok = embedded_fn is not None
    embedded_units: list[dict[str, str]] = []
    if embedded_fn is not None:
        try:
            for unit in embedded_fn(path, shapes=True, comments=True, coverage=None):
                embedded_units.append(
                    {
                        "key": unit.key,
                        "kind": unit.kind,
                        "text": unit.text,
                    }
                )
        except Exception as exc:  # noqa: BLE001 - 读不出来留给执行器按原逻辑提示
            logger.debug(f"缓存收集 Excel 文本框/批注失败（{path.name}）：{exc!r}")
            embedded_ok = False

    chart_ok = chart_fn is not None
    chart_texts: list[str] = []
    new_charts = 0
    if chart_fn is not None:
        try:
            units, new_charts = chart_fn(path, coverage=None)
            chart_texts = [unit.text for unit in units]
        except Exception as exc:  # noqa: BLE001 - 读不出来留给执行器按原逻辑提示
            logger.debug(f"缓存收集 Excel 图表失败（{path.name}）：{exc!r}")
            chart_ok = False

    return {
        "schema": office_parse_cache.EXCEL_FACTS_SCHEMA,
        "format": "xlsx",
        "sheets": sheets,
        "worksheet_count": worksheet_count,
        "text_cell_count": text_cell_count,
        "display_text_counts": display_text_counts,
        "non_formula_texts": non_formula_texts,
        "image_count": image_count,
        "shape_text_count": shape_text_count,
        "comment_count": comment_count,
        "marked_sources": marked_sources,
        "embedded_ok": embedded_ok,
        "embedded_units": embedded_units,
        "chart_ok": chart_ok,
        "chart_texts": chart_texts,
        "new_charts": int(new_charts),
    }


def _build_xls_scan_facts(path: Path) -> dict[str, Any]:
    """Scan a legacy ``.xls`` workbook into minimal ``excel.parse_facts``."""
    xlrd = _xlrd_module()
    wb = xlrd.open_workbook(str(path), on_demand=True)
    try:
        sheets = list(wb.sheet_names())
        text_cell_count = _count_xls_text_cells(wb)
    finally:
        wb.release_resources()
    return {
        "schema": office_parse_cache.EXCEL_FACTS_SCHEMA,
        "format": "xls",
        "sheets": sheets,
        "worksheet_count": len(sheets),
        "text_cell_count": text_cell_count,
    }


def build_excel_scan_facts(path: str | Path) -> dict[str, Any]:
    """Build uncached lightweight scan facts for ``.xlsx`` or ``.xls`` (no xlsx_* collectors)."""
    file_path = Path(path)
    if file_path.suffix.lower() == ".xls":
        return _build_xls_scan_facts(file_path)
    return _build_xlsx_scan_facts(file_path)


def build_excel_parse_facts(
    path: str | Path,
    *,
    marked_fn: Callable[..., dict[str, str]] | None = None,
    embedded_fn: Callable[..., Any] | None = None,
    chart_fn: Callable[..., tuple[Any, int]] | None = None,
) -> dict[str, Any]:
    """Build uncached full ``excel.parse_facts`` for ``.xlsx`` or ``.xls``."""
    file_path = Path(path)
    if file_path.suffix.lower() == ".xls":
        return _build_xls_scan_facts(file_path)
    return _build_xlsx_parse_facts(
        file_path,
        marked_fn=marked_fn,
        embedded_fn=embedded_fn,
        chart_fn=chart_fn,
    )


def get_excel_parse_facts(
    path: str | Path,
    *,
    scope: str = "full",
    marked_fn: Callable[..., dict[str, str]] | None = None,
    embedded_fn: Callable[..., Any] | None = None,
    chart_fn: Callable[..., tuple[Any, int]] | None = None,
    allow_disk_cache: bool | None = None,
) -> dict[str, Any]:
    """Return cached or freshly built ``excel.parse_facts`` for ``.xlsx`` / ``.xls``."""
    file_path = Path(path)
    builder = (
        (lambda: build_excel_scan_facts(file_path))
        if scope == "scan"
        else (
            lambda: build_excel_parse_facts(
                file_path,
                marked_fn=marked_fn,
                embedded_fn=embedded_fn,
                chart_fn=chart_fn,
            )
        )
    )
    return office_parse_cache.get_or_build_excel_parse_facts(
        file_path,
        builder=builder,
        scope=scope,
        allow_disk_cache=allow_disk_cache,
    )


def _scan_file_item_counts_from_facts(
    facts: dict[str, Any], *, is_xls: bool
) -> tuple[list[str], int, int | None, int | None, int | None]:
    raw_sheets = facts.get("sheets")
    sheets = [str(s) for s in raw_sheets] if isinstance(raw_sheets, list) else []
    text_cell_count = int(facts.get("text_cell_count", 0) or 0)
    if is_xls:
        return sheets, text_cell_count, None, None, None
    return (
        sheets,
        text_cell_count,
        int(facts.get("image_count", 0) or 0),
        int(facts.get("shape_text_count", 0) or 0),
        int(facts.get("comment_count", 0) or 0),
    )


def _scan_file_item_counts_uncached(
    path: Path, *, is_xls: bool
) -> tuple[list[str], int, int | None, int | None, int | None]:
    if is_xls:
        xlrd = _xlrd_module()
        wb = xlrd.open_workbook(str(path), on_demand=True)
        try:
            sheets = wb.sheet_names()
            text_cell_count = _count_xls_text_cells(wb)
        finally:
            wb.release_resources()
        # .xls（BIFF 老格式）扫描阶段读不到图片/文本框：这些部件是 OOXML
        # 概念，.xls 要先经 Excel COM 转换成 .xlsx 才谈得上。用 None 表示
        # 「未知」，不要猜成 0（那会被误读成「确认没有」）。
        return sheets, text_cell_count, None, None, None
    load_workbook = _openpyxl_compat().load_workbook
    wb = load_workbook(str(path), read_only=True, data_only=True)
    try:
        sheets = wb.sheetnames
        text_cell_count = _count_xlsx_text_cells(wb)
    finally:
        wb.close()
    image_count, shape_text_count, comment_count = _count_xlsx_images_and_shapes(path)
    return sheets, text_cell_count, image_count, shape_text_count, comment_count


def _build_file_item(path: Path, *, root: Path | None = None) -> FileItem:
    is_xls = path.suffix.lower() == ".xls"
    sheets, text_cell_count, image_count, shape_text_count, comment_count = (
        office_parse_cache.with_excel_parse_facts(
            path,
            scope="scan",
            build_facts=lambda: build_excel_scan_facts(path),
            from_facts=lambda facts: _scan_file_item_counts_from_facts(facts, is_xls=is_xls),
            uncached=lambda: _scan_file_item_counts_uncached(path, is_xls=is_xls),
        )
    )

    size_kb = path.stat().st_size / 1024

    original_path = path if is_xls else None
    file_risk: dict[str, object] = _xls_file_risk() if is_xls else {}

    return FileItem(
        path=path,
        name=path.stem,
        size_kb=round(size_kb, 1),
        sheets=sheets,
        original_path=original_path,
        relative_path=_relative_path(path, root or path.parent),
        format=path.suffix.lower().lstrip("."),
        text_cell_count=text_cell_count,
        image_count=image_count,
        shape_text_count=shape_text_count,
        comment_count=comment_count,
        risk=file_risk,
    )
