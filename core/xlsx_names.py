"""Spreadsheet XML namespaces, relationship types and the titles of 「_原文」 copies.

Kept apart from ``core.xlsx_patcher`` so that code which only needs these names
(``core.file_scanner``) does not load the spreadsheet writer and openpyxl when
the engine starts (work package 1.9).
"""

import re

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS_CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
NS_XDR = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

REL_TYPE_OFFICE_DOCUMENT = f"{NS_REL}/officeDocument"
REL_TYPE_WORKSHEET = f"{NS_REL}/worksheet"
REL_TYPE_DRAWING = f"{NS_REL}/drawing"
REL_TYPE_VML_DRAWING = f"{NS_REL}/vmlDrawing"
REL_TYPE_COMMENTS = f"{NS_REL}/comments"
REL_TYPE_TABLE = f"{NS_REL}/table"
REL_TYPE_CALC_CHAIN = f"{NS_REL}/calcChain"
REL_TYPE_THREADED_COMMENT = (
    "http://schemas.microsoft.com/office/2017/10/relationships/threadedComment"
)

MAX_SHEET_TITLE_LEN = 31        # Excel 分表名长度上限
ORIGINAL_SHEET_SUFFIX = "_原文"  # keep_original_sheets 克隆分表的名字后缀
_DEDUP_SUFFIX_RE = re.compile(r"(_\d+)$")  # 重名时补的 _2 / _3 …


def unique_sheet_title(title: str, used_names: set[str]) -> str:
    """Excel 分表名上限 31 个字符，且必须唯一。"""
    candidate = title[:MAX_SHEET_TITLE_LEN]
    if candidate not in used_names:
        return candidate
    index = 2
    while True:
        suffix = f"_{index}"
        candidate = title[: MAX_SHEET_TITLE_LEN - len(suffix)] + suffix
        if candidate not in used_names:
            return candidate
        index += 1


def is_generated_original_sheet_title(title: str, workbook_sheet_names) -> bool:
    """``title`` 是否是写入器从 ``workbook_sheet_names`` 里某张分表克隆出来的原文分表。

    必须和上面 ``unique_sheet_title`` 的规则严格对应，所以放在一起：先拼
    ``{原名}_原文``、截到 31 字符、重名再退一步加 ``_2``/``_3`` 后缀。

    不能反过来用 ``title[:-3]`` 去掉「_原文」猜原名——原名一长，「_原文」这三个字
    本身就被 31 字符上限截掉了（30 字符的原名只剩一个下划线），反推必然落空。
    这里改成正推：对现存的每个分表名算出它可能生成的克隆名，再看 ``title`` 是否命中。
    """
    dedup = _DEDUP_SUFFIX_RE.search(title)
    dedup_suffix = dedup.group(1) if dedup else ""
    for other in workbook_sheet_names:
        if other == title:
            continue
        base = f"{other}{ORIGINAL_SHEET_SUFFIX}"
        if title == base[:MAX_SHEET_TITLE_LEN]:
            return True
        if dedup_suffix and title == (
            base[: MAX_SHEET_TITLE_LEN - len(dedup_suffix)] + dedup_suffix
        ):
            return True
    return False
