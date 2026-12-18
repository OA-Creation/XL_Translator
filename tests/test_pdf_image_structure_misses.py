"""PDF 图像重绘结构检测补漏（合成数据）：表外杂讯虚增列数、表底合计行被改写、表下汇总行缺失、
字段留空但下方紧挨页脚、抬头少一行、「序号」列丢失、印章处同一行印两遍；完整译图保持零误报。"""

from __future__ import annotations

import unittest

from core.formats.pdf.pdf_image_ocr_patch import _build_items_from_ocr_rows, check_layout_completeness

SIZE = (1400, 1800)

# 原文：左上两行抬头 + 8 列商业发票表格 + 表底合计行 + 表下毛重/发票金额 + 印章两行（阿拉伯文、英文）+ 右侧 RTL 会员名称 + 页脚
SRC = [
    {"source_text": "NORDIC CREST TRADING CO.", "display_box": [95, 110, 560, 148]},
    {"source_text": "MANUFACTURERS MERCHANTS & CONTRACTORS", "display_box": [95, 162, 560, 190]},
    {"source_text": "CRESTMARK", "display_box": [1020, 130, 1260, 185]},
    {"source_text": "Invoice No: 88421009312", "display_box": [860, 265, 1240, 292]},
    {"source_text": "No", "display_box": [160, 660, 185, 682]},
    {"source_text": "Description", "display_box": [250, 660, 340, 682]},
    {"source_text": "Quantity", "display_box": [430, 660, 520, 682]},
    {"source_text": "Unit", "display_box": [560, 660, 610, 682]},
    {"source_text": "Price", "display_box": [665, 660, 720, 682]},
    {"source_text": "Weight", "display_box": [835, 660, 905, 682]},
    {"source_text": "Origin", "display_box": [960, 660, 1020, 682]},
    {"source_text": "Total", "display_box": [1100, 660, 1155, 682]},
    {"source_text": "1", "display_box": [168, 710, 178, 732]},
    {"source_text": "Polymer Granules", "display_box": [210, 710, 400, 736]},
    {"source_text": "32 bags / 48.520 t", "display_box": [425, 710, 535, 736]},
    {"source_text": "ton", "display_box": [565, 710, 600, 736]},
    {"source_text": "52 USD", "display_box": [660, 710, 725, 736]},
    {"source_text": "48520", "display_box": [838, 710, 902, 736]},
    {"source_text": "Northport", "display_box": [955, 710, 1025, 736]},
    {"source_text": "2,460.640 USD", "display_box": [1065, 710, 1195, 736]},
    {"source_text": "Two Thousand Four Hundred Sixty USD only", "display_box": [210, 770, 900, 794]},
    {"source_text": "Total", "display_box": [960, 770, 1010, 794]},
    {"source_text": "2,460.640 USD", "display_box": [1065, 770, 1195, 794]},
    {"source_text": "Gross Weight: 48.520 t", "display_box": [800, 830, 1200, 856]},
    {"source_text": "Invoice Value: 2,460.640 USD and 640/1000", "display_box": [300, 870, 1200, 896]},
    {"source_text": "Name: Nordic Crest", "display_box": [150, 1060, 600, 1090]},
    {"source_text": "Company Stamp:", "display_box": [150, 1200, 330, 1228]},
    {"source_text": "شركة نورديك كريست", "display_box": [380, 1190, 640, 1218]},
    {"source_text": "NORDIC CREST CO.", "display_box": [380, 1226, 640, 1254]},
    {"source_text": "اسم العضو:", "display_box": [1100, 1520, 1250, 1548]},
    {"source_text": "شركة نورديك كريست ذ م م", "display_box": [900, 1554, 1250, 1584]},
    {"source_text": "P.O.Box 415 Northport - Tel: (+965) 24814815", "display_box": [150, 1640, 1250, 1668]},
]

# 完整正确的译图（同位置中文）
GOOD = {
    "head1": {"source_text": "北欧峰贸易公司", "display_box": [95, 110, 440, 148]},
    "head2": {"source_text": "制造商、贸易商及承包商", "display_box": [95, 162, 460, 190]},
    "logo": {"source_text": "CRESTMARK", "display_box": [1020, 130, 1260, 185]},
    "inv": {"source_text": "发票编号：88421009312", "display_box": [860, 265, 1240, 292]},
    "h_no": {"source_text": "序号", "display_box": [155, 660, 195, 682]},
    "h_desc": {"source_text": "品名", "display_box": [265, 660, 320, 682]},
    "h_qty": {"source_text": "数量", "display_box": [450, 660, 505, 682]},
    "h_unit": {"source_text": "单位", "display_box": [558, 660, 612, 682]},
    "h_price": {"source_text": "单价", "display_box": [665, 660, 720, 682]},
    "h_wt": {"source_text": "重量", "display_box": [843, 660, 898, 682]},
    "h_org": {"source_text": "产地", "display_box": [963, 660, 1018, 682]},
    "h_tot": {"source_text": "合计", "display_box": [1100, 660, 1155, 682]},
    "c_no": {"source_text": "1", "display_box": [168, 710, 178, 732]},
    "c_desc": {"source_text": "聚合颗粒", "display_box": [230, 710, 360, 736]},
    "c_qty": {"source_text": "32 袋 / 48.520 吨", "display_box": [425, 710, 535, 736]},
    "c_unit": {"source_text": "吨", "display_box": [572, 710, 596, 736]},
    "c_price": {"source_text": "52 USD", "display_box": [660, 710, 725, 736]},
    "c_wt": {"source_text": "48520", "display_box": [838, 710, 902, 736]},
    "c_org": {"source_text": "北港", "display_box": [965, 710, 1015, 736]},
    "c_tot": {"source_text": "2,460.640 USD", "display_box": [1065, 710, 1195, 736]},
    "t_words": {"source_text": "贰仟肆佰陆拾美元整", "display_box": [210, 770, 700, 794]},
    "t_lbl": {"source_text": "合计", "display_box": [960, 770, 1010, 794]},
    "t_val": {"source_text": "2,460.640 USD", "display_box": [1065, 770, 1195, 794]},
    "gross": {"source_text": "毛重：48.520 吨", "display_box": [800, 830, 1200, 856]},
    "amount": {"source_text": "发票金额：2,460.640 USD 及 640/1000", "display_box": [300, 870, 1200, 896]},
    "name": {"source_text": "名称：北欧峰公司", "display_box": [150, 1060, 600, 1090]},
    "stamp_lbl": {"source_text": "公司印章：", "display_box": [150, 1200, 330, 1228]},
    "stamp1": {"source_text": "北欧峰贸易有限责任公司", "display_box": [380, 1190, 700, 1218]},
    "stamp2": {"source_text": "NORDIC CREST CO.", "display_box": [380, 1226, 640, 1254]},
    "member_lbl": {"source_text": "会员名称：", "display_box": [100, 1560, 230, 1588]},
    "member_val": {"source_text": "北欧峰贸易有限责任公司", "display_box": [100, 1594, 480, 1622]},
    "footer": {"source_text": "邮政信箱 415 北港 - 电话：(+965) 24814815", "display_box": [150, 1640, 1250, 1668]},
}


def _check(rows: list[dict]) -> list:
    return check_layout_completeness(
        _build_items_from_ocr_rows(SRC, SIZE), _build_items_from_ocr_rows(rows, SIZE), source_size=SIZE, redrawn_size=SIZE
    )


def _variant(drop: tuple[str, ...] = (), add: tuple[dict, ...] = ()) -> list[dict]:
    return [v for k, v in GOOD.items() if k not in drop] + list(add)


class StructureMissesTest(unittest.TestCase):
    def test_complete_translation_has_no_structure_issue(self) -> None:
        self.assertEqual(_check(_variant()), [])

    def test_missing_unit_column_not_hidden_by_stray_side_glyph(self) -> None:
        # 侧栏竖排字被识别成落在表头行最右侧的单字「ま」，曾把 7 列算成 8 列
        rows = _variant(drop=("h_unit", "c_unit"), add=({"source_text": "ま", "display_box": [1330, 660, 1345, 682]},))
        issues = _check(rows)
        self.assertTrue(any(li.kind == "missing_table_column" for li in issues), issues)

    def test_total_row_replaced_by_relabelled_amount_line(self) -> None:
        rows = _variant(
            drop=("t_words", "t_lbl", "t_val"),
            add=(
                {"source_text": "总数量：32袋", "display_box": [480, 770, 700, 794]},
                {"source_text": "仅限：2,460.640 USD", "display_box": [760, 770, 1195, 794]},
            ),
        )
        issues = _check(rows)
        self.assertTrue(any(li.kind == "missing_summary_row" and "表格底部" in li.summary for li in issues), issues)

    def test_under_table_lines_missing_or_turned_into_phone_line(self) -> None:
        rows = _variant(drop=("gross", "amount"), add=({"source_text": "电话：+640", "display_box": [800, 870, 1000, 896]},))
        issues = _check(rows)
        under = [li for li in issues if li.kind == "missing_summary_row" and "表格下方" in li.summary]
        self.assertTrue(under, issues)
        self.assertIn("48.520", under[0].summary)
        self.assertIn("640/1000", under[0].summary)

    def test_blank_field_with_footer_right_below_is_flagged(self) -> None:
        # 原文标签在右侧（从右往左排），译图标签挪到左侧且值留空，下方紧挨的是页脚邮政信箱行
        rows = _variant(drop=("member_val",), add=({**GOOD["footer"], "display_box": [150, 1610, 1250, 1638]},))
        rows = [r for r in rows if r is not GOOD["footer"]]
        issues = _check(rows)
        self.assertTrue(any("会员名称" in li.summary and "留空" in li.summary for li in issues), issues)

    def test_letterhead_company_line_lost(self) -> None:
        rows = _variant(drop=("head1", "head2"), add=({"source_text": "制造商、贸易商及承包商", "display_box": [95, 110, 520, 148]},))
        issues = _check(rows)
        self.assertTrue(any(li.kind == "missing_page_region" and "抬头少了一行" in li.summary for li in issues), issues)

    def test_serial_column_lost_with_number_printed_in_header(self) -> None:
        rows = _variant(drop=("h_no", "c_no"), add=({"source_text": "1", "display_box": [168, 660, 178, 682]},))
        issues = _check(rows)
        self.assertTrue(any(li.kind == "missing_table_column" and "序号" in li.summary for li in issues), issues)

    def test_same_stamp_line_printed_twice(self) -> None:
        rows = _variant(drop=("stamp2",), add=({**GOOD["stamp1"], "display_box": [380, 1226, 700, 1254]},))
        issues = _check(rows)
        self.assertTrue(any(li.kind == "missing_page_region" and "重复印出" in li.summary for li in issues), issues)


if __name__ == "__main__":
    unittest.main()
