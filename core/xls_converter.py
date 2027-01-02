"""
XLS 格式转换器模块。
提供将老的 .xls 格式转换为 .xlsx 格式的功能。
对外仍是二元授权（高保真 / 兼容），但「兼容」内部分两级：
1. xlwings（优先复用本地 Excel 链路，高保真授权专用）：保真度更高，但运行前提
   取决于本机实际环境。
2. 兼容转换先试 LibreOffice headless（convert_with_libreoffice）：本机装了就
   用它转，公式、样式、合并单元格通常能保留；没装或转换失败再退到
3. xlrd + openpyxl（纯 Python，convert_with_fallback）：兜底转换，只取裸值，
   公式必丢、复杂格式（合并单元格样式、图片、宏等）也丢。
"""
import datetime
import os
import platform
import shutil
import subprocess
import tempfile
from pathlib import Path

from loguru import logger

from core import office_parse_cache
from core.excel_automation import probe_local_excel_automation
from core.user_facing_errors import humanize_error


# 单文件转换超时。与 word_converter.WORD_CONVERSION_TIMEOUT_SECONDS 同值——两条
# 管线都是「起一个 soffice 进程转一个文件」，没有理由给不同的上限。
LIBREOFFICE_XLS_CONVERSION_TIMEOUT_SECONDS = 180


class XlwingsUnavailableError(Exception):
    """当尝试使用 xlwings 但环境不可用时抛出。"""


class LibreOfficeConversionError(Exception):
    """LibreOffice 转换 .xls 失败时抛出：未安装、超时、非零退出、没有产物皆属此类。

    调用方（task_runner.py 的兼容转换分支）接住它之后退回 convert_with_fallback，
    这个异常从不需要直接展示给用户。
    """


XLS_CORRUPTED_MESSAGE = (
    "此 .xls 文件已损坏或不完整（可能是下载或拷贝时中断），无法读取。"
    "请用 Excel 打开确认后另存一份，再重新翻译。"
)

# OLE2 复合文档的文件头：Excel 97–2003 的 .xls 都装在这种容器里。
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class XlsFileCorruptedError(ValueError):
    """.xls 本身读不出来（截断、内部结构损坏）。

    LibreOffice 遇到截断的 .xls 不报错，而是静默转出一整张乱码表；xlrd 兜底则抛一个
    裸的 IndexError。两条路都会把用户的内容弄丢或说不清，所以转换前先查一遍，
    读不出来就直说文件坏了，不再往下转。
    """

    def __init__(self, message: str = XLS_CORRUPTED_MESSAGE) -> None:
        super().__init__(message)


def _open_xls_with_xlrd(xls_path: Path, *, structure_only: bool = False):
    """用 xlrd 打开 .xls；读不出来的（加密除外）一律换成 XlsFileCorruptedError。

    加密文件照原样抛 xlrd 的「Workbook is encrypted」，上层把它说成「受密码保护」。
    ``structure_only``：转换前的检查用。只看容器和流是否完整（截断会在打开时就被
    认出来），不逐张表解析；也放过 xlrd 自己的「Workbook corruption」严格检查——
    有些第三方导出的文件触发它，Excel 和 LibreOffice 却能正常打开。
    """
    import xlrd

    extra = {"on_demand": True, "ignore_workbook_corruption": True} if structure_only else {}
    with open(os.devnull, "w", encoding="utf-8") as quiet:
        try:
            return xlrd.open_workbook(
                str(xls_path), formatting_info=False, logfile=quiet, **extra
            )
        except xlrd.XLRDError as error:
            if "encrypted" in str(error).lower():
                raise
            raise XlsFileCorruptedError() from error
        except (OSError, MemoryError):
            raise
        except Exception as error:  # noqa: BLE001 - 截断的文件会以各种内部错误收场
            raise XlsFileCorruptedError() from error


def read_xls_texts(xls_path: Path) -> dict[str, dict[tuple[int, int], str]]:
    """不转换，直接读出 .xls 每张分表各格显示的文字：分表名 →（行, 列，从 1 起）→ 文字。"""
    return {
        sheet.name: {(r + 1, c): v for r in range(sheet.nrows) for c, v in enumerate(sheet.row_values(r), 1) if v and isinstance(v, str)}
        for sheet in _open_xls_with_xlrd(xls_path).sheets()
    }


def read_xls_values(xls_path: Path) -> dict[str, dict[tuple[int, int], tuple[str, str]]]:
    """.xls 每张分表各格的值：分表名 →（行, 列，从 1 起）→（.xlsx 里的类型, 内容）。xlrd 分不出哪些是公式，全部列出。"""
    import xlrd

    def stored(cell) -> tuple[str, str] | None:
        if cell.ctype == xlrd.XL_CELL_TEXT:
            return "str", cell.value
        if cell.ctype == xlrd.XL_CELL_BOOLEAN:
            return "b", str(int(cell.value))
        if cell.ctype == xlrd.XL_CELL_ERROR:
            return ("e", text) if (text := xlrd.error_text_from_code.get(cell.value)) else None
        if cell.ctype in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_DATE):
            return "n", str(int(cell.value)) if cell.value.is_integer() else repr(cell.value)
        return None

    return {
        sheet.name: {(r + 1, c + 1): value for r in range(sheet.nrows) for c, cell in enumerate(sheet.row(r)) if (value := stored(cell))}
        for sheet in _open_xls_with_xlrd(xls_path).sheets()
    }


def xls_sheet_names(xls_path: Path) -> list[str]:
    """.xls 的分表名。xlrd 不列图表页、宏表，名单和转换后的文件对不上，有这种表就抛 ValueError。"""
    book = _open_xls_with_xlrd(xls_path, structure_only=True)
    try:
        names = book.sheet_names()
        if getattr(book, "_all_sheets_count", None) != len(names):
            raise ValueError("有 xlrd 不列出的分表")
        return names
    finally:
        book.release_resources()  # 不放开的话，Windows 上用户可能一时删不掉、改不了原文件


def check_xls_readable(xls_path: Path) -> None:
    """转换前的完整性检查：真 .xls（OLE2 容器）读不出来就抛 XlsFileCorruptedError。

    不是 OLE2 容器的（改了扩展名的 .xlsx、HTML、CSV）不在这里判断，交给
    LibreOffice 照旧去认。
    """
    with open(xls_path, "rb") as handle:
        if handle.read(len(_OLE2_MAGIC)) != _OLE2_MAGIC:
            return
    import xlrd

    try:
        book = _open_xls_with_xlrd(xls_path, structure_only=True)
    except xlrd.XLRDError:
        return  # 加密：LibreOffice 会以非零退出收场，上层另有说法
    except MemoryError:
        return  # 太大读不进 Python 不等于坏了：交给 LibreOffice
    book.release_resources()


def is_excel_automation_permission_denied(exc: BaseException | str) -> bool:
    """Return whether an Excel automation error is a macOS privacy denial."""
    text = str(exc or "").lower()
    return (
        "oserror: -1743" in text
        or "the user has declined permission" in text
        or "not authorized to send apple events" in text
        or "自动化权限" in text
    )


def _format_excel_conversion_error(exc: BaseException) -> str:
    """Compose the sentence the user sees when Excel refuses to convert a .xls.

    The raw AppleScript/COM text stays in the debug log: it is either an error
    code the reader cannot act on, or — in the permission case — noise appended
    to an explanation that already says exactly what to do.
    """
    message = str(exc)
    logger.debug(f"使用 Excel 转换 .xls 失败原始错误：{exc!r}")
    if not is_excel_automation_permission_denied(message):
        return "使用 Excel 转换失败：" + humanize_error(
            message,
            fallback="本机 Excel 未能完成本次转换，可返回任务设置，选择兼容转换后重试。",
        )

    consequence = describe_xls_compatibility_consequence(
        has_libreoffice=libreoffice_xls_conversion_available()
    )
    return (
        "使用 Excel 转换失败：macOS 已拒绝 Translator 控制 Microsoft Excel 的自动化权限。"
        f"请在「{macos_excel_automation_privacy_path()}」中允许 Translator 控制 Microsoft Excel，"
        f"或返回任务设置并明确选择兼容转换{consequence}"
    )


def libreoffice_xls_conversion_available() -> bool:
    """本机能不能把 .xls 兼容转换交给 LibreOffice。

    探测复用 Word 管线已有的 ``_find_soffice``（core/word_converter.py:570-593），
    不在这里另起一份查找逻辑——两条管线找的是同一个 soffice 二进制，写两份候选
    路径列表迟早会走岔。探测本身只是查几个文件是否存在，很便宜，调用方可以按
    需现查，不用自己缓存。
    """
    from core.word_converter import _find_soffice

    return _find_soffice() is not None


def describe_xls_compatibility_consequence(*, has_libreoffice: bool) -> str:
    """兼容转换实际会造成什么后果：按本机有没有 LibreOffice 二选一。

    预检报错、Excel 自动化权限报错、扫描聚合/单文件告警原来各自写死一份「公式会
    变成算好的数值」——LibreOffice 接入后这句对装了 LO 的用户不再成立，统一到这
    一处，以后口径变化只改这一个函数。返回值是接在「……兼容转换」后面的从句
    （含标点），调用方按自己的引导语拼接前半句。两个变体都保留「原始文件不会被
    改动」这层安抚：兼容转换动的从来只是输出的新文件，不是用户手上那份 .xls。
    """
    if has_libreoffice:
        return (
            "，此步骤将由本机 LibreOffice 完成，公式、"
            "样式和合并单元格通常可以保留（图表、图片可能有差异）；源文件不会被修改。"
        )
    return (
        "后，输出文件中的公式将变为计算结果，样式、合并单元格、图片和图表不会保留；"
        "源文件不会被修改。"
    )


def convert_with_libreoffice(xls_path: Path) -> Path:
    """用本机 LibreOffice headless 转换 .xls，公式/样式/合并单元格通常能保留。

    「兼容转换」内部藏的隐藏档位：授权语义对用户仍是二元的，这一层是实现细节。
    调用方（task_runner.py）在 xlrd 纯值化兜底之前先试这条路，失败（soffice 不
    在、超时、非零退出、没有产物）一律抛 LibreOfficeConversionError，接住后退回
    convert_with_fallback。

    每次转换单独传 ``-env:UserInstallation``：两个 soffice 进程不能共享用户配置
    目录，用户开着 LibreOffice 图形界面时共享 profile 会静默失败——本仓库 Word
    的 UNO 路径已经踩过这个坑（word_converter.py:308-319）。``--convert-to`` 的
    产物名固定是 ``<stem>.xlsx``，先落进独立的临时子目录，再挪到
    ``_get_temp_xlsx_path`` 生成的唯一路径上；临时 profile 和这个子目录用完
    整个删掉，不留任何残余。
    """
    from core.word_converter import _find_soffice

    xls_path = Path(xls_path)
    soffice_path = _find_soffice()
    if soffice_path is None:
        raise LibreOfficeConversionError("本机未找到 LibreOffice。")
    if xls_path.suffix.lower() == ".xls":  # 也用来把没存计算结果的 .xlsx 算一遍
        check_xls_readable(xls_path)

    out_path = _get_temp_xlsx_path(xls_path)
    work_dir = Path(tempfile.mkdtemp(prefix="xl_translator_lo_"))
    profile_dir = work_dir / "profile"
    convert_dir = work_dir / "out"
    profile_dir.mkdir(parents=True, exist_ok=True)
    convert_dir.mkdir(parents=True, exist_ok=True)
    logger.info(f"使用 LibreOffice 将 {xls_path.name} 转换为临时 .xlsx")
    try:
        command = [
            str(soffice_path),
            "--headless",
            "--invisible",
            "--nologo",
            "--nofirststartwizard",
            "--norestore",
            "--nodefault",
            f"-env:UserInstallation={profile_dir.as_uri()}",
            "--convert-to",
            "xlsx",
            "--outdir",
            str(convert_dir),
            str(xls_path),
        ]
        run_kwargs: dict[str, object] = {
            "capture_output": True,
            "check": False,
            "text": True,
            "timeout": LIBREOFFICE_XLS_CONVERSION_TIMEOUT_SECONDS,
        }
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if create_no_window:
            run_kwargs["creationflags"] = create_no_window
        try:
            result = subprocess.run(command, **run_kwargs)  # type: ignore[call-overload]
        except subprocess.TimeoutExpired as error:
            raise LibreOfficeConversionError(
                f"LibreOffice 转换超时（{LIBREOFFICE_XLS_CONVERSION_TIMEOUT_SECONDS} 秒）。"
            ) from error

        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            logger.debug(
                f"LibreOffice 转换返回码 {result.returncode}：{detail or '（无输出）'}"
            )
            raise LibreOfficeConversionError(
                f"LibreOffice 未能转换此文件：{detail}" if detail else "LibreOffice 未能转换此文件。"
            )

        converted_path = convert_dir / f"{xls_path.stem}.xlsx"
        if not converted_path.exists():
            # soffice 偶尔会按内部规范化过的文件名落盘（比如原名带它不认的字符）；
            # 目录里只要唯一一个 .xlsx，就认它是这次转换的产物。
            candidates = list(convert_dir.glob("*.xlsx"))
            if len(candidates) == 1:
                converted_path = candidates[0]
        if not converted_path.exists():
            raise LibreOfficeConversionError("LibreOffice 未生成转换后的文件。")

        shutil.move(str(converted_path), str(out_path))
        return out_path
    except Exception:
        _discard_partial_output(out_path)
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def macos_excel_automation_privacy_path() -> str:
    """Return the user-visible automation permission path for this macOS."""
    if platform.system() != "Darwin":
        return "系统的自动化隐私设置"
    try:
        major = int(str(platform.mac_ver()[0]).split(".", 1)[0])
    except (TypeError, ValueError):
        major = 13
    if major <= 12:
        return "系统偏好设置 > 安全性与隐私 > 隐私 > 自动化"
    return "系统设置 > 隐私与安全性 > 自动化"


def get_local_excel_availability() -> tuple[bool, str]:
    """检查当前环境是否真的可用本地 Excel 自动化。"""
    return probe_local_excel_automation()


def _discard_partial_output(out_path: Path) -> None:
    """转换半途失败时删掉写了一半的 .xlsx。

    Excel 的 Save As 和 openpyxl 的 save 都可能先建好文件再写坏中途退出。留着它
    没有任何人会回收：临时目录里那个半截文件既不会被后续任务读到，也不在任何
    清扫清单上，只会一直占着磁盘。转换失败的调用方拿到的是异常，不是路径。
    """
    try:
        out_path.unlink(missing_ok=True)
    except OSError as error:
        # 清理失败不该盖住真正的转换异常，记一笔就够了。
        logger.debug(f"清理半成品 .xlsx 失败（{out_path}）：{error}")


def _get_temp_xlsx_path(original_path: Path) -> Path:
    """在系统临时目录生成一个对应的 .xlsx 路径。"""
    temp_dir = Path(tempfile.gettempdir()) / "xl_translator_temp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    
    # 避免重名冲突，加入文件大小或修改时间等哈希，这里简单用随机/自增
    import uuid
    safe_name = f"{original_path.stem}_{uuid.uuid4().hex[:6]}.xlsx"
    return temp_dir / safe_name


def convert_with_excel(app, xls_path: Path) -> Path:
    """
    使用由外部管理的 xlwings App 将 .xls 转换为 .xlsx。
    
    :param app: 外部传入的 xlwings.App 实例，实现全局进程复用。
    :param xls_path: 原 .xls 文件路径
    :return: 转换后的临时 .xlsx 文件路径
    """
    out_path = _get_temp_xlsx_path(xls_path)
    logger.info(f"使用 xlwings 将 {xls_path.name} 转换为临时 .xlsx")
    
    wb = None
    failure: Exception | None = None
    try:
        wb = app.books.open(str(xls_path))
        # 统一通过 xlwings 的跨平台 save() 触发 Save As，
        # 由目标扩展名 .xlsx 决定输出格式，避免写死 Windows COM 风格接口。
        wb.save(str(out_path))
    except Exception as e:
        # 这里只记下失败，删半成品要等工作簿关掉之后——见下面。
        failure = e
    finally:
        # A failed save must still close the book, or it lingers open in the
        # shared Excel automation process and poisons later conversions.
        if wb is not None:
            try:
                wb.close()
            except Exception as exc:  # noqa: BLE001 - best-effort cleanup only
                # 关不掉工作簿不能盖住真正的转换失败，记一笔就够。
                logger.debug(f"关闭 Excel 工作簿失败，已忽略：{exc!r}")
                pass

    if failure is not None:
        # 清理必须排在 wb.close() 之后：Save As 中途失败时 Excel 已经建好 out_path
        # 并仍持有它，Windows 上这时 unlink 会抛 PermissionError（被
        # _discard_partial_output 吞成一条 debug 日志），半截文件照样留在临时目录里
        # 没人回收。except 里删、finally 里关，正好是反的。
        _discard_partial_output(out_path)
        raise XlwingsUnavailableError(_format_excel_conversion_error(failure)) from failure

    return out_path


def _cell_value_by_ctype(cell, datemode: int):
    """把一个 xlrd 单元格还原成 openpyxl 认得的 Python 值。

    ``row_values()`` 只给裸值不给类型：.xls 里日期和布尔在底层都是数字，日期
    ``2023-07-15`` 是 ``45122.0``、``True`` 是 ``1.0``。照抄进 .xlsx 就是一串序列号
    和 0/1，还会一路带进最终的双语文件——那不是「损失样式」，是数据被改写。所以
    必须看 ``ctype`` 逐类还原。

    返回 ``None`` 表示这一格不用写（空格/空白格）。
    """
    import xlrd

    ctype = cell.ctype
    value = cell.value

    if ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return None
    if ctype == xlrd.XL_CELL_TEXT:
        return value or None
    if ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(value)
    if ctype == xlrd.XL_CELL_ERROR:
        # 错误值在 xlrd 里是错误码整数（0x07 = #DIV/0! 之类）。写成数字会被当成
        # 正常数据参与后续处理，写回它本来的文本形态才是原样：openpyxl 认得
        # ``#N/A`` 这类合法错误码，会把它存成真正的 ``<c t="e">`` 错误格。
        # 认不出的码一律不写：编一个 ``#ERR`` 出来不是 Excel 的错误码，落进 .xlsx
        # 只是个普通文本格，会被抽取端当正文送去翻译。
        text = xlrd.error_text_from_code.get(value)
        if text is None:
            logger.debug(f"未知的 .xls 错误码 {value!r}，该单元格留空")
        return text
    if ctype == xlrd.XL_CELL_DATE:
        return _xls_date_value(value, datemode)
    # 剩下的就是普通数字：整数形态的浮点还原成 int，免得 5 变成 5.0。
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _xls_date_value(value: float, datemode: int):
    """把 .xls 的日期序列号还原成 date / time / datetime。

    只有日期没有时间的写成 ``date``，只有时间的写成 ``time``，两者都有才写
    ``datetime``——否则 openpyxl 会给纯日期配上 ``00:00:00`` 的时间格式，
    表面上又变成另一种「不是原来那个值」。序列号本身越界时（.xls 允许写出
    xlrd 换算不了的日期）退回原始数字，至少不丢内容。
    """
    import xlrd

    try:
        year, month, day, hour, minute, second = xlrd.xldate_as_tuple(value, datemode)
    except (xlrd.XLDateError, ValueError, OverflowError) as error:
        logger.debug(f"日期序列号 {value!r} 无法换算，按数字写入：{error}")
        return value

    if not (year or month or day):
        return datetime.time(hour, minute, second)
    if not (hour or minute or second):
        return datetime.date(year, month, day)
    return datetime.datetime(year, month, day, hour, minute, second)


def convert_with_fallback(xls_path: Path) -> Path:
    """
    纯 Python 降级方案：使用 xlrd 读取，openpyxl 写出。

    :param xls_path: 原 .xls 文件路径
    :return: 转换后的临时 .xlsx 文件路径
    """
    import xlrd
    from openpyxl import Workbook

    out_path = _get_temp_xlsx_path(xls_path)
    logger.info(f"使用降级方案将 {xls_path.name} 转换为临时 .xlsx")

    wb_in = _open_xls_with_xlrd(xls_path)
    try:
        wb_out = Workbook()
        try:
            # 删除默认创建的第一个 sheet
            if wb_out.sheetnames:
                del wb_out[wb_out.sheetnames[0]]

            for sheet_idx in range(wb_in.nsheets):
                ws_in = wb_in.sheet_by_index(sheet_idx)
                # 防止重名限制 (最大31字符等 openpyxl 自身会校验，这里直接传递)
                ws_out = wb_out.create_sheet(title=ws_in.name)
                # 隐藏的分表照样隐藏，不能把用户藏起来的内容露出来。
                ws_out.sheet_state = {1: "hidden", 2: "veryHidden"}.get(ws_in.visibility, "visible")

                for rowx in range(ws_in.nrows):
                    # openpyxl 行和列是从 1 开始的
                    for colx in range(ws_in.row_len(rowx)):
                        # 值按 ctype 还原，样式、合并和图片一律不管
                        value = _cell_value_by_ctype(
                            ws_in.cell(rowx, colx), wb_in.datemode
                        )
                        if value is not None:
                            cell_out = ws_out.cell(row=rowx + 1, column=colx + 1, value=value)
                            if ws_in.cell(rowx, colx).ctype == xlrd.XL_CELL_TEXT:
                                # openpyxl 把「=」开头的字当公式、「#N/A」当错误值；原文件里就是文字。
                                cell_out.data_type = "s"

            if all(ws.sheet_state != "visible" for ws in wb_out.worksheets):
                # 看得见的只有图表页（xlrd 不读）：Excel 要求至少有一张看得见，加一张空的。
                wb_out.create_sheet()
            wb_out.save(str(out_path))
        finally:
            wb_out.close()
    except Exception:
        _discard_partial_output(out_path)
        raise
    finally:
        wb_in.release_resources()

    return out_path


def convert_xls_cached(
    xls_path: Path,
    *,
    allow_fallback: bool,
    convert_fn,
) -> tuple[Path, str]:
    """Convert ``.xls -> .xlsx`` via ``convert_fn`` with L2 ``excel.xls_convert`` caching.

    ``convert_fn`` returns ``(temp_xlsx_path, conversion_mode)``. Password-protected
    ``.xls`` files force ``allow_disk_cache=False`` (0 bytes written to L2).
    """
    source = Path(xls_path)

    def _build() -> tuple[Path, dict[str, object]]:
        out_path, mode = convert_fn()
        return Path(out_path), {"schema": 1, "conversion_mode": str(mode)}

    out_path, meta, from_cache = office_parse_cache.get_or_build_xls_conversion(
        source,
        allow_fallback=allow_fallback,
        dest_factory=lambda: _get_temp_xlsx_path(source),
        builder=_build,
    )
    mode = str(meta.get("conversion_mode") or "compatibility_fallback")
    if from_cache:
        logger.debug(f".xls 转换命中共用解析缓存：{source.name} -> {out_path.name} ({mode})")
    return out_path, mode
