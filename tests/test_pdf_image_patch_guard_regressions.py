"""合成带水印发票回归测试：覆盖数字错贴防护、小数/整数严格区分、去水印深墨补检、
多列表格竖排单位归并、幻觉句检测与方案 B 精准逐项兜底。

所有测试数据均为完全虚构的合成发票内容，不含任何真实用户文件或客户信息。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from core.formats.pdf.pdf_image_number_guard import (
    PageTextCheckContext,
    check_page_invented_sentences,
    check_page_units,
    compare_numbers,
    verify_redrawn_page,
)
from core.formats.pdf.pdf_image_ocr_patch import (
    _build_items_from_ocr_rows,
    _detect_unit_kind,
    _labels_match,
    find_unverified_printed_numbers,
    plan_ocr_replacements,
    replace_mismatched_regions_by_ocr,
)


def _make_synthetic_invoice_image(
    size: tuple[int, int],
    *,
    with_diagonal_watermark: bool = False,
) -> Image.Image:
    im = Image.new("RGB", size, (250, 250, 250))
    if with_diagonal_watermark:
        # 绘制覆盖大面积的淡灰背景波纹与斜向水印，模拟带水印扫描票据（faint 比例 > 14%）
        overlay = Image.new("RGB", size, (250, 250, 250))
        draw = ImageDraw.Draw(overlay)
        w, h = size
        for y in range(20, h, 14):
            draw.line([(0, y), (w, y)], fill=(210, 210, 210), width=4)
        wm_layer = Image.new("RGBA", size, (0, 0, 0, 0))
        wm_draw = ImageDraw.Draw(wm_layer)
        wm_font = ImageFont.load_default(72)
        for offset in range(-h, w + h, 260):
            wm_draw.text((offset, h // 2), "SAMPLE CHAMBER WATERMARK", fill=(185, 185, 185, 220), font=wm_font)
        rotated = wm_layer.rotate(38, expand=False)
        overlay.paste(rotated, (0, 0), rotated)
        im = overlay
    return im


def _draw_dark_text_boxes(im: Image.Image, rows: list[dict]) -> None:
    """在合成发票的文本框内绘制深色文字笔迹，模拟真实票据（深墨正文叠在淡灰斜水印之上）。"""
    draw = ImageDraw.Draw(im)
    for row in rows:
        x0, y0, x1, y1 = (int(v) for v in row["display_box"])
        mid_y = (y0 + y1) // 2
        draw.rectangle([x0 + 3, max(y0 + 2, mid_y - 4), max(x0 + 6, x1 - 3), min(y1 - 2, mid_y + 4)], fill=(28, 28, 28))


def _is_ink_cleaned_image(gray: Image.Image) -> bool:
    """判断传入 fake_ocr 的灰度图是否经过去淡灰水印深墨阈值处理（淡灰区间像素极少）。"""
    hist = gray.histogram()[:256]
    total = sum(hist) or 1
    faint = sum(hist[155:236]) / total
    return faint < 0.01


def _build_synthetic_ar_en_export_invoice() -> tuple[list[dict], list[dict], tuple[int, int]]:
    """构造完全虚构的 8 列→7 列阿/英双语出口发票夹具（供 T1/T2 复现表头错贴与错列错数）。"""
    size = (1400, 1800)
    src_rows = [
        {"source_text": "فاتورة تصدير", "display_box": [580, 120, 800, 154]},
        {"source_text": "Invoice No: 88421009312", "display_box": [860, 220, 1180, 248]},
        {"source_text": "Commercial Reg: 58529", "display_box": [860, 270, 1140, 298]},
        {"source_text": "No", "display_box": [120, 620, 160, 646]},
        {"source_text": "Description", "display_box": [200, 620, 340, 646]},
        {"source_text": "Quantity", "display_box": [410, 620, 500, 646]},
        {"source_text": "Unit", "display_box": [540, 620, 600, 646]},
        {"source_text": "Price", "display_box": [640, 620, 710, 646]},
        {"source_text": "Weight", "display_box": [755, 620, 840, 646]},
        {"source_text": "Origin", "display_box": [880, 620, 960, 646]},
        {"source_text": "Total", "display_box": [1020, 620, 1100, 646]},
        {"source_text": "1", "display_box": [132, 682, 146, 706]},
        {"source_text": "Polypropylene Resin", "display_box": [195, 682, 375, 706]},
        {"source_text": "32 كيس / 48.520 طن", "display_box": [400, 682, 520, 706]},
        {"source_text": "طن", "display_box": [555, 682, 588, 706]},
        {"source_text": "50.71 USD", "display_box": [630, 682, 725, 706]},
        {"source_text": "48520", "display_box": [765, 682, 835, 706]},
        {"source_text": "KG", "display_box": [782, 712, 816, 732]},
        {"source_text": "Gulf City", "display_box": [880, 682, 965, 706]},
        {"source_text": "2,460.640 USD", "display_box": [1005, 682, 1135, 706]},
        {"source_text": "Gross Weight: 48.520 ton", "display_box": [760, 840, 1060, 866]},
        {"source_text": "640/1000 Fils only", "display_box": [200, 900, 460, 926]},
    ]
    # 译图缺「重量」列剩 7 列，表头「数量」与「单位」之间留出斜水印空隙，错数 58520/KG 落在「单价」列下方
    red_rows = [
        {"source_text": "出口发票", "display_box": [580, 120, 760, 154]},
        {"source_text": "发票编号：88421009312", "display_box": [860, 220, 1180, 248]},
        {"source_text": "商业登记号：58529", "display_box": [860, 270, 1120, 298]},
        {"source_text": "序号", "display_box": [120, 620, 165, 646]},
        {"source_text": "品名", "display_box": [205, 620, 270, 646]},
        {"source_text": "数量", "display_box": [430, 620, 495, 646]},
        {"source_text": "单位", "display_box": [615, 620, 675, 646]},
        {"source_text": "单价", "display_box": [725, 620, 790, 646]},
        {"source_text": "原产地", "display_box": [875, 620, 955, 646]},
        {"source_text": "合计", "display_box": [1020, 620, 1085, 646]},
        {"source_text": "1", "display_box": [132, 682, 146, 706]},
        {"source_text": "聚丙烯树脂", "display_box": [200, 682, 340, 706]},
        {"source_text": "32 袋 / 48.520 吨", "display_box": [410, 682, 540, 706]},
        {"source_text": "吨", "display_box": [628, 682, 662, 706]},
        {"source_text": "58520", "display_box": [725, 682, 795, 706]},
        {"source_text": "KG", "display_box": [744, 712, 778, 732]},
        {"source_text": "海湾城", "display_box": [885, 682, 950, 706]},
        {"source_text": "2,460.640 USD", "display_box": [1005, 682, 1135, 706]},
        {"source_text": "毛重：48.520 吨", "display_box": [760, 840, 1010, 866]},
    ]
    return src_rows, red_rows, size


class StrictDecimalAndUnitGuardTests(unittest.TestCase):
    def test_compare_numbers_never_treats_three_digit_decimal_as_same_as_integer(self) -> None:
        # 54812（整数公斤）与 54.812（小数吨）绝不能互相抵消
        missing, extra = compare_numbers("Weight: 54812 KG\nQty: 54.812 ton", "总重: 54.812 吨", page_level=True)
        self.assertIn("54812", missing)
        self.assertEqual(extra, [])

        missing_row, extra_row = compare_numbers("54812 KG", "54.812 吨", page_level=False)
        self.assertIn("54812", missing_row)
        self.assertIn("54.812", extra_row)

        # 合法千分位写法依然保持兼容（不产生误报）
        m_ok, e_ok = compare_numbers("Total: 1,250.450 USD / 3,400 pcs", "总计：1250.450 USD / 3400 件", page_level=True)
        self.assertEqual(m_ok, [])
        self.assertEqual(e_ok, [])

    def test_ton_unit_regex_ignores_t_inside_alphanumeric_code(self) -> None:
        self.assertEqual(_detect_unit_kind("8842100931T3: 发票编号"), "")
        self.assertEqual(_detect_unit_kind("54.812 t"), "ton")

    def test_check_page_units_catches_one_digit_mutated_decimal_unit_swap(self) -> None:
        # 既覆盖有显式吨参照、也覆盖水印遮挡导致源图 KG/吨 均漏读仅剩 1000 倍整数+小数（54812 与 54.812）时的单位错换
        issues = check_page_units(
            ["数量 54.812 吨", "总计 1,250.450 USD"],
            ["数量 54.816 公斤", "总计 1,250.450 USD"],
        )
        self.assertTrue(issues, "54.812 吨 错印为 54.816 公斤 时必须报单位错误")
        issues_hidden = check_page_units(
            ["54.812", "54812", "1,250.450 USD"],
            ["54.816 公斤", "1,250.450 USD"],
        )
        self.assertTrue(issues_hidden, "源图单位被水印遮挡仅剩 54812 与 54.812 时仍须抓出 54.816 公斤")


class AntiWrongPatchTests(unittest.TestCase):
    def test_ambiguous_or_label_conflicting_or_overwide_source_never_mispastes(self) -> None:
        src_im = _make_synthetic_invoice_image((1200, 1600))
        red_im = _make_synthetic_invoice_image((1200, 1600))

        # 源图：右上角 64819（含未识别外文标签的超宽框 320x36, aspect=8.9），中部表格 Weight 列 54812（紧凑框 66x22）
        src_rows = [
            {"source_text": "64819", "display_box": [780, 260, 1100, 296]},
            {"source_text": "Weight", "display_box": [620, 620, 690, 644]},
            {"source_text": "54812", "display_box": [622, 680, 688, 702]},
            {"source_text": "KG", "display_box": [636, 712, 672, 732]},
            {"source_text": "54.812", "display_box": [480, 860, 560, 884]},
        ]
        # 译图：右上角 64819 错成 64817；表格 Weight 格 54812 错成 54819（与 64819、54812 均差 1 位！）
        red_rows = [
            {"source_text": "商业登记号：64817", "display_box": [780, 260, 1020, 290]},
            {"source_text": "Weigh", "display_box": [620, 620, 688, 644]},
            {"source_text": "54819", "display_box": [620, 680, 692, 704]},
            {"source_text": "KG", "display_box": [636, 712, 672, 732]},
            {"source_text": "54.812", "display_box": [480, 860, 560, 884]},
        ]
        src_items = _build_items_from_ocr_rows(src_rows, src_im.size)
        red_items = _build_items_from_ocr_rows(red_rows, red_im.size)

        from core.formats.pdf.pdf_image_number_guard import verify_redrawn_page

        verdict = verify_redrawn_page(
            source_texts=[r["source_text"] for r in src_rows],
            approved_targets=[],
            output_texts=[r["source_text"] for r in red_rows],
            has_ocr_source=True,
        )
        self.assertIn("54812", verdict.missing_numbers)
        ops, unfixed = plan_ocr_replacements(
            src_items, red_items, source_image=src_im, redrawn_image=red_im, verdict=verdict
        )
        # 绝不把 64819 贴进 Weight 格，也绝不复用 64819 贴两处，且超宽带标签源框 64819 不强贴
        self.assertFalse(
            any(op.source_value == "64819" and op.printed_value == "54819" for op in ops),
            f"64819 must never patch into Weight cell 54819: {ops}",
        )
        self.assertLessEqual(sum(1 for op in ops if op.source_value == "64819"), 0, ops)
        # 54819 存在歧义（64819 与 54812 同为 dist=1 且译图表头 Weigh 未匹配到 weight）时宁可不贴、交复核标红
        self.assertFalse(
            any(op.printed_value == "54819" for op in ops),
            f"ambiguous 54819 without matched label must not be patched: {ops}",
        )
        self.assertTrue(any(sp.printed_value == "54819" for sp in unfixed), unfixed)

    def test_label_conflict_blocks_single_candidate_cross_region_patch(self) -> None:
        src_im = _make_synthetic_invoice_image((1200, 1600))
        red_im = _make_synthetic_invoice_image((1200, 1600))
        # 假设源图 54812 被漏读，只有右上角商业登记号 64819；译图表格 Weight 格写成了 54819 KG
        src_rows = [{"source_text": "Commercial Reg: 64819", "display_box": [820, 220, 1120, 252]}]
        red_rows = [
            {"source_text": "Weight", "display_box": [620, 620, 690, 646]},
            {"source_text": "54819 KG", "display_box": [610, 680, 710, 706]},
        ]
        src_items = _build_items_from_ocr_rows(src_rows, src_im.size)
        red_items = _build_items_from_ocr_rows(red_rows, red_im.size)

        from core.formats.pdf.pdf_image_number_guard import verify_redrawn_page

        verdict = verify_redrawn_page(
            source_texts=["Commercial Reg: 64819"],
            approved_targets=[],
            output_texts=["Weight", "54819 KG"],
            has_ocr_source=True,
        )
        ops, unfixed = plan_ocr_replacements(
            src_items, red_items, source_image=src_im, redrawn_image=red_im, verdict=verdict
        )
        self.assertEqual(ops, [], f"conflicting labels reg_no vs weight must not patch: {ops}")
        self.assertTrue(any(sp.printed_value == "54819" for sp in unfixed), unfixed)

    def test_ocr_truncated_source_never_overwrites_complete_redrawn_number(self) -> None:
        src_im = _make_synthetic_invoice_image((1200, 1600))
        red_im = _make_synthetic_invoice_image((1200, 1600))
        # 源图 OCR 截断少读末位（884210093），译图实际画对了完整 10 位编号（8842100931）
        src_rows = [{"source_text": "Tax ID: 884210093", "display_box": [180, 320, 420, 348], "origin": "ocr"}]
        red_rows = [{"source_text": "税号：8842100931", "display_box": [180, 320, 420, 348], "origin": "ocr"}]
        src_items = _build_items_from_ocr_rows(src_rows, src_im.size)
        red_items = _build_items_from_ocr_rows(red_rows, red_im.size)

        from core.formats.pdf.pdf_image_number_guard import verify_redrawn_page

        verdict = verify_redrawn_page(
            source_texts=["Tax ID: 884210093"],
            approved_targets=[],
            output_texts=["税号：8842100931"],
            has_ocr_source=True,
        )
        ops, _unfixed = plan_ocr_replacements(
            src_items, red_items, source_image=src_im, redrawn_image=red_im, verdict=verdict
        )
        self.assertFalse(
            any(op.source_value == "884210093" and op.printed_value == "8842100931" for op in ops),
            f"OCR truncated source must never overwrite longer redrawn number: {ops}",
        )

    def test_missing_weight_never_pastes_onto_table_header_row(self) -> None:
        """T1: 缺失数值绝不能贴到表头行，且 _labels_match 必须拦住不同 label_key 穿透到多列合并表头。"""
        src_rows, red_rows, size = _build_synthetic_ar_en_export_invoice()
        src_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)
        red_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)
        src_items = _build_items_from_ocr_rows(src_rows, size)
        red_items = _build_items_from_ocr_rows(red_rows, size)

        # 1) _labels_match 互斥：weight 与 qty 即使 translation_pairs 含合并表头也必须返回 False
        src_weight_item = next(it for it in src_items if "48520" in it.text)
        red_qty_header = next(it for it in red_items if it.text == "数量")
        self.assertEqual(src_weight_item.label_key, "weight")
        self.assertEqual(red_qty_header.label_key, "qty")
        self.assertFalse(
            _labels_match(src_weight_item, red_qty_header, [("Quantity Weight", "数量 重量")]),
            "_labels_match must reject conflicting label_key even with merged header translation_pairs",
        )

        # 2) 子用例 1：译图缺「重量」列、错数 58520 落在「单价」列下，且 translation_pairs 含合并表头
        verdict = verify_redrawn_page(
            source_texts=[r["source_text"] for r in src_rows],
            approved_targets=[],
            output_texts=[r["source_text"] for r in red_rows],
            has_ocr_source=True,
        )
        self.assertIn("48520", verdict.missing_numbers)
        self.assertIn("58520", verdict.extra_numbers)
        ops, unfixed = plan_ocr_replacements(
            src_items,
            red_items,
            source_image=src_im,
            redrawn_image=red_im,
            verdict=verdict,
            translation_pairs=[("Quantity Weight", "数量 重量")],
        )
        self.assertFalse(
            any(op.dst_box[1] < 660.0 for op in ops),
            f"missing weight must never paste onto table header row: {ops}",
        )
        self.assertFalse(
            any(op.kind == "missing_value" and op.source_value == "48520" for op in ops),
            f"missing_value 48520 must not paste when near wrong number 58520 exists: {ops}",
        )
        self.assertTrue(any(sp.source_value == "48520" for sp in unfixed), unfixed)
        self.assertTrue(any(sp.printed_value == "58520" for sp in unfixed), unfixed)

        # 3) 子用例 2：translation_pairs 为空、译图保留同族表头「重量」但数据行完全缺失 48520（无近似错数）
        red_rows_same_hdr = [
            r for r in red_rows if r["source_text"] not in {"58520", "KG"}
        ] + [{"source_text": "重量", "display_box": [795, 620, 855, 646]}]
        red_items_same_hdr = _build_items_from_ocr_rows(red_rows_same_hdr, size)
        verdict_missing_only = verify_redrawn_page(
            source_texts=[r["source_text"] for r in src_rows],
            approved_targets=[],
            output_texts=[r["source_text"] for r in red_rows_same_hdr],
            has_ocr_source=True,
        )
        ops2, unfixed2 = plan_ocr_replacements(
            src_items,
            red_items_same_hdr,
            source_image=src_im,
            redrawn_image=red_im,
            verdict=verdict_missing_only,
            translation_pairs=[],
        )
        self.assertFalse(
            any(op.dst_box[1] < 660.0 for op in ops2),
            f"missing value must never paste onto matching table header row: {ops2}",
        )
        self.assertFalse(
            any(op.kind == "missing_value" and op.source_value == "48520" for op in ops2),
            f"table data cell 48520 must not inline-paste onto table header: {ops2}",
        )
        self.assertTrue(any(sp.source_value == "48520" for sp in unfixed2), unfixed2)

        # 4) 子用例 3：落点背景洁净度护栏 —— 行内键值对若标签右侧/下方均有深色边框或重水印覆盖，应拒贴并交复核
        dirty_red_im = _make_synthetic_invoice_image((1000, 1000), with_diagonal_watermark=False)
        ImageDraw.Draw(dirty_red_im).rectangle([250, 200, 560, 290], fill=(120, 120, 120))
        ImageDraw.Draw(dirty_red_im).rectangle([80, 235, 360, 320], fill=(120, 120, 120))
        kv_src_im = _make_synthetic_invoice_image((1000, 1000), with_diagonal_watermark=False)
        kv_src_items = _build_items_from_ocr_rows(
            [
                {"source_text": "Customer No:", "display_box": [80, 200, 240, 230]},
                {"source_text": "9104827361", "display_box": [260, 200, 420, 230]},
            ],
            (1000, 1000),
        )
        kv_red_items = _build_items_from_ocr_rows(
            [{"source_text": "Customer No:", "display_box": [80, 200, 240, 230]}],
            (1000, 1000),
        )
        kv_verdict = verify_redrawn_page(
            source_texts=["Customer No: 9104827361"],
            approved_targets=["Customer No:"],
            output_texts=["Customer No:"],
            has_ocr_source=True,
        )
        ops_dirty, unfixed_dirty = plan_ocr_replacements(
            kv_src_items,
            kv_red_items,
            source_image=kv_src_im,
            redrawn_image=dirty_red_im,
            verdict=kv_verdict,
        )
        self.assertEqual(ops_dirty, [], f"dirty background must block missing_value paste: {ops_dirty}")
        self.assertTrue(any(sp.source_value == "9104827361" for sp in unfixed_dirty), unfixed_dirty)
        # 对照：白底行内键值对正常路径仍可成功补回
        clean_red_im = _make_synthetic_invoice_image((1000, 1000), with_diagonal_watermark=False)
        ops_clean, _unfixed_clean = plan_ocr_replacements(
            kv_src_items,
            kv_red_items,
            source_image=kv_src_im,
            redrawn_image=clean_red_im,
            verdict=kv_verdict,
        )
        self.assertEqual(len(ops_clean), 1, ops_clean)
        self.assertEqual(ops_clean[0].kind, "missing_value")
        self.assertEqual(ops_clean[0].source_value, "9104827361")


class WatermarkInkOcrAndSyntheticInvoiceTests(unittest.TestCase):
    def test_watermark_ink_pass_triggers_only_on_watermarked_pages_and_recovers_hidden_cell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) 无水印干净页：深墨通道绝不触发
            clean_src = _make_synthetic_invoice_image((1000, 1200), with_diagonal_watermark=False)
            clean_red = _make_synthetic_invoice_image((1000, 1200), with_diagonal_watermark=False)
            p_csrc, p_cred, p_cout = root / "c_src.png", root / "c_red.png", root / "c_out.png"
            clean_src.save(p_csrc)
            clean_red.save(p_cred)

            ink_calls_clean = {"n": 0}

            def clean_ocr(gray, _progress=None, **_kw):
                if _is_ink_cleaned_image(gray):
                    ink_calls_clean["n"] += 1
                sx, sy = gray.size[0] / 1000.0, gray.size[1] / 1200.0
                return [{"source_text": "Weight: 54812 KG", "display_box": [100 * sx, 200 * sy, 360 * sx, 232 * sy]}]

            ctx_clean = PageTextCheckContext(
                source_texts=["Weight: 54812 KG"], approved_targets=["重量：54812 KG"], has_ocr_source=True
            )
            res_clean = replace_mismatched_regions_by_ocr(
                p_csrc, p_cred, p_cout, ocr_reader=clean_ocr, check_ctx=ctx_clean, page_number=1
            )
            self.assertTrue(res_clean.recheck_passed)
            # 纯白底页面本身淡灰占比 < 0.01，不应触发额外深墨补检（共 2 次 OCR：源图 + 译图 + 复检 = 3，而不是 6）
            self.assertLessEqual(ink_calls_clean["n"], 3)

            # 2) 带斜向水印合成发票 + 固定重绘图（同时复现 3 类问题）
            # 在源图左上角画一块小深色定位标记，供 fake_ocr 区分源图与重绘图（无论触发多少次深墨/多尺度通道）
            wm_src = _make_synthetic_invoice_image((1400, 1800), with_diagonal_watermark=True)
            ImageDraw.Draw(wm_src).rectangle([4, 4, 24, 24], fill=(10, 10, 10))
            wm_red = _make_synthetic_invoice_image((1400, 1800), with_diagonal_watermark=True)
            p_src, p_red, p_out = root / "wm_src.png", root / "wm_red.png", root / "wm_out.png"

            # 模拟真实水印页 OCR 行为：
            # - 普通灰度图下，译图斜水印压住了 54.816 / 公斤 / 92.5 USD，主通道读不出；
            # - 去水印深墨图下（faint < 0.01），54.816 / 公斤 / 92.5 USD 被清晰读出！
            def _scale_rows(rows: list[dict], gray: Image.Image) -> list[dict]:
                sx, sy = gray.size[0] / 1400.0, gray.size[1] / 1800.0
                return [
                    {
                        **r,
                        "display_box": [
                            r["display_box"][0] * sx,
                            r["display_box"][1] * sy,
                            r["display_box"][2] * sx,
                            r["display_box"][3] * sy,
                        ],
                    }
                    for r in rows
                ]

            src_main_rows = [
                {"source_text": "Invoice No: 88421009312", "display_box": [820, 260, 1140, 288]},
                {"source_text": "64819", "display_box": [860, 360, 1180, 396]},  # 超宽带未识别外文标签框
                {"source_text": "No", "display_box": [120, 620, 160, 646]},
                {"source_text": "Description", "display_box": [220, 620, 360, 646]},
                {"source_text": "Quantity", "display_box": [440, 620, 540, 646]},
                {"source_text": "Price", "display_box": [580, 620, 660, 646]},
                {"source_text": "Weight", "display_box": [720, 620, 810, 646]},
                {"source_text": "Total", "display_box": [940, 620, 1020, 646]},
                {"source_text": "1", "display_box": [132, 680, 146, 704]},
                {"source_text": "Polypropylene Resin", "display_box": [210, 680, 390, 706]},
                {"source_text": "54.812", "display_box": [456, 682, 524, 704]},
                {"source_text": "ton", "display_box": [474, 712, 506, 732]},
                {"source_text": "92.50 USD", "display_box": [582, 682, 676, 704]},
                {"source_text": "54812", "display_box": [732, 682, 796, 704]},
                {"source_text": "KG", "display_box": [750, 712, 782, 732]},
                {"source_text": "1,250.450 USD", "display_box": [920, 682, 1060, 704]},
                {"source_text": "Gross Weight: 54.812 ton", "display_box": [760, 860, 1060, 886]},
                {"source_text": "420/1000 cents only", "display_box": [220, 910, 480, 936]},
            ]
            # 固定重绘图：
            # 1) 右上角 64819 改错为 64817；表格 Weight 格 54812 错为 54819（与 64819、54812 同距离，绝不可被 64819 错贴！）
            # 2) 表格数量格 54.812 ton 被斜水印压住且错印成 54.816（上）+ 公斤（下），仅深墨通道能读出！
            # 3) 3 句幻觉句：破折号拆成 3 短框的无数字句 + 海关第(420)号法令句 + (注: ...) 注释句！
            red_main_rows = [
                {"source_text": "发票编号：88421009312", "display_box": [820, 260, 1140, 288]},
                {"source_text": "商业登记号：64817", "display_box": [860, 360, 1080, 390]},
                {"source_text": "品名：聚丙烯颗粒", "display_box": [240, 560, 440, 586]},
                {"source_text": "原产地：海湾港", "display_box": [510, 560, 680, 586]},
                {"source_text": "仅供工业用途", "display_box": [760, 560, 910, 586]},
                {"source_text": "序号", "display_box": [120, 620, 165, 646]},
                {"source_text": "货物描述", "display_box": [220, 620, 340, 646]},
                {"source_text": "数量", "display_box": [450, 620, 520, 646]},
                {"source_text": "单价", "display_box": [590, 620, 650, 646]},
                {"source_text": "Weigh", "display_box": [725, 620, 800, 646]},
                {"source_text": "合计", "display_box": [940, 620, 1010, 646]},
                {"source_text": "1", "display_box": [132, 680, 146, 704]},
                {"source_text": "聚丙烯树脂颗粒", "display_box": [210, 680, 380, 706]},
                {"source_text": "54819", "display_box": [730, 682, 798, 704]},
                {"source_text": "KG", "display_box": [750, 712, 782, 732]},
                {"source_text": "1,250.450 USD", "display_box": [920, 682, 1060, 704]},
                {"source_text": "毛重：54.812", "display_box": [760, 860, 960, 886]},
                {"source_text": "根据海关规定：根据第（420）号法令", "display_box": [380, 920, 820, 948]},
                {"source_text": "（注：本单据于2028年5月18日签发、随附文件为单据）", "display_box": [320, 975, 920, 1004]},
            ]
            red_ink_extra_rows = [
                {"source_text": "54.816", "display_box": [456, 682, 524, 704]},
                {"source_text": "公斤", "display_box": [468, 712, 514, 736]},
            ]
            _draw_dark_text_boxes(wm_src, src_main_rows)
            _draw_dark_text_boxes(wm_red, red_main_rows + red_ink_extra_rows)
            wm_src.save(p_src)
            wm_red.save(p_red)

            call_log: list[tuple[bool, tuple[str, ...]]] = []

            def wm_ocr(gray, _progress=None, **kw):
                is_ink = _is_ink_cleaned_image(gray)
                packs = tuple(kw.get("packs") or ())
                call_log.append((is_ink, packs))
                px = gray.getpixel((10, 10))
                is_source = isinstance(px, int) and px < 50
                if is_source:
                    return _scale_rows(src_main_rows, gray)
                rows = list(red_main_rows)
                if is_ink:
                    rows.extend(red_ink_extra_rows)
                return _scale_rows(rows, gray)

            ctx = PageTextCheckContext(
                source_texts=[r["source_text"] for r in src_main_rows],
                approved_targets=[
                    "发票编号：88421009312",
                    "聚丙烯树脂颗粒",
                    "毛重：54.812 吨",
                ],
                unlisted_prose_count=2,  # 模拟扫描页有未列清单的存疑行
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=wm_ocr, check_ctx=ctx, target_lang="zh", page_number=2
            )
            self.assertTrue(res.applied)
            self.assertFalse(res.recheck_passed)
            self.assertTrue(any(is_ink for is_ink, _ in call_log), "watermarked page must trigger ink OCR pass")

            # 1) 绝没有把 64819 错贴进 Weight 格 54819；54812 缺失与 54819 错数都必须被标出
            self.assertFalse(any("64819->54819" in d for d in res.replaced_details), res.replaced_details)
            self.assertTrue(any(sp.source_value == "54812" for sp in res.review_spots), res.review_spots)
            self.assertTrue(any(sp.printed_value == "54819" for sp in res.review_spots), res.review_spots)

            # 2) 被水印压住的 54.816 与 公斤 单位错换都必须被检出
            self.assertTrue(any(sp.printed_value == "54.816" for sp in res.review_spots), res.review_spots)
            self.assertTrue(any(sp.kind == "unit_mismatch" for sp in res.review_spots), res.review_spots)

            # 3) 3 句幻觉句（含破折号拆框的无数字句、海关法令句、注释句）全部被检出
            inv_spots = [sp for sp in res.review_spots if sp.kind == "invented_sentence"]
            inv_joined = "\n".join(sp.printed_value for sp in inv_spots)
            self.assertIn("仅供工业用途", inv_joined, inv_spots)
            self.assertIn("法令", inv_joined, inv_spots)
            self.assertIn("2028年5月18日", inv_joined, inv_spots)
            # 复核页 issue 中，自造句原文绝不被数字模糊匹配覆写成 420/1000
            for issue in res.review_issues:
                if any(k in issue["dst_text"] for k in ("仅供工业用途", "法令", "2028年5月18日")):
                    self.assertEqual(issue["src_text"], "（原文无此句）", issue)
                    self.assertIsNone(issue["src_bbox"], issue)

    def test_wrong_weight_in_shifted_column_is_flagged_without_header_mispaste(self) -> None:
        """T2: 端到端带斜水印发票缺列错位时，严禁贴回表头行，且错数 58520 与缺数 48520 必须在复核页标出。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_rows, red_rows, size = _build_synthetic_ar_en_export_invoice()
            wm_src = _make_synthetic_invoice_image(size, with_diagonal_watermark=True)
            ImageDraw.Draw(wm_src).rectangle([4, 4, 24, 24], fill=(10, 10, 10))
            wm_red = _make_synthetic_invoice_image(size, with_diagonal_watermark=True)
            _draw_dark_text_boxes(wm_src, src_rows)
            _draw_dark_text_boxes(wm_red, red_rows)
            p_src, p_red, p_out = root / "t2_src.png", root / "t2_red.png", root / "t2_out.png"
            wm_src.save(p_src)
            wm_red.save(p_red)

            header_before_bytes = wm_red.crop((100, 610, 1120, 656)).tobytes()

            def _scale_rows(rows: list[dict], gray: Image.Image) -> list[dict]:
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                return [
                    {
                        **r,
                        "display_box": [
                            r["display_box"][0] * sx,
                            r["display_box"][1] * sy,
                            r["display_box"][2] * sx,
                            r["display_box"][3] * sy,
                        ],
                    }
                    for r in rows
                ]

            def fake_ocr(gray, _progress=None, **_kw):
                px = gray.getpixel((10, 10))
                is_source = isinstance(px, int) and px < 50
                return _scale_rows(src_rows if is_source else red_rows, gray)

            ctx = PageTextCheckContext(
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=[
                    "出口发票",
                    "发票编号：88421009312",
                    "聚丙烯树脂",
                    "毛重：48.520 吨",
                ],
                translation_pairs=[("Quantity Weight", "数量 重量")],
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=fake_ocr, check_ctx=ctx, target_lang="zh", page_number=2
            )
            self.assertTrue(res.applied)
            self.assertFalse(res.recheck_passed)
            # ① 绝不把 48520 贴回表头行，且洁净译图表头区域像素原封不动
            self.assertFalse(
                any("missing_value:48520" in d for d in res.replaced_details),
                f"48520 must never be pasted as missing_value onto header: {res.replaced_details}",
            )
            with Image.open(p_out) as out_im:
                self.assertEqual(
                    out_im.crop((100, 610, 1120, 656)).tobytes(),
                    header_before_bytes,
                    "table header pixels must remain untouched",
                )
            # ② 复核页 review_spots 与 review_issues 必须标出 58520 错数与 48520 缺失
            self.assertTrue(
                any(sp.printed_value == "58520" and sp.severity == "error" for sp in res.review_spots),
                res.review_spots,
            )
            self.assertTrue(
                any(sp.source_value == "48520" and sp.severity == "error" for sp in res.review_spots),
                res.review_spots,
            )
            self.assertTrue(
                any(it["dst_text"] == "58520" and it["severity"] == "error" for it in res.review_issues),
                res.review_issues,
            )
            self.assertTrue(
                any(it["src_text"] == "48520" and it["severity"] == "error" for it in res.review_issues),
                res.review_issues,
            )
            # ③ 不得产生指向表头行 y=620..646 的缺失红框
            for sp in res.review_spots:
                if sp.source_value == "48520" and sp.box_px is not None:
                    self.assertGreaterEqual(
                        sp.box_px[1],
                        660.0,
                        f"48520 review box must not point to table header row: {sp}",
                    )


class InventedSentenceAndFallbackBTests(unittest.TestCase):
    def test_invented_sentences_caught_even_with_unlisted_prose_and_no_digits(self) -> None:
        flagged = check_page_invented_sentences(
            source_texts=[
                "Invoice No: 88421009312",
                "Address: Harbor Industrial Area, Block 4 / المنطقة الصناعية",
                "Description: General Purpose Polypropylene",
                "Origin: Gulf Port",
                "420/1000 cents only",
            ],
            approved_targets=[
                "发票编号：88421009312",
                "货物描述：通用聚丙烯",
                "原产地：海湾港",
                "金额：肆佰贰拾分整",
                "发件人：北星物流有限公司",
            ],
            output_texts=[
                "发票编号：88421009312",
                "货物描述：通用聚丙烯",
                "品名：聚丙烯颗粒 —— 原产地：海湾港 —— 仅供工业用途",
                "根据海关规定：根据第（420）号法令",
                "本批货物须于抵达港口后七日内完成质量检验手续。",
            ],
            unlisted_prose_count=1,
        )
        joined = "\n".join(flagged)
        self.assertIn("仅供工业用途", joined, flagged)
        self.assertIn("法令", joined, flagged)
        self.assertIn("质量检验手续", joined, flagged)

    def test_garbled_export_only_and_truncated_decree_hallucinations_caught(self) -> None:
        """T3: 无句末标点的乱字法令句与借用地名的限定句必须检出并进入复核页，且合法正行零误报。"""
        source_texts = [
            "فاتورة تصدير",
            "Address: Gulf City, Industrial Area, Plot 4",
            "Origin: Gulf City",
            "640/1000 Fils only",
            "Weight: 48520 KG",
        ]
        approved_targets = [
            "出口发票",
            "地址：海湾城，工业区，4号地块",
            "原产地：海湾城",
            "单价：50.71 USD",
            "重量：48520 KG",
        ]
        output_texts = [
            "出口发票",
            "地址：海湾城，工业区，4号地块",
            "原产地：海湾城",
            "重量：48520 KG",
            "货根第640号行皷决空，仅限出口",
            "海湾城，工业区须，仅限出口用途)",
            "发发票的有效期为自开票之日起640天)",
            "海湾城，工业区须，专供保税区核验凭证)",
            "本批出口单据须按港口新规执行抽检复核",
        ]
        flagged = check_page_invented_sentences(
            source_texts=source_texts,
            approved_targets=approved_targets,
            output_texts=output_texts,
            unlisted_prose_count=2,
        )
        joined = "\n".join(flagged)
        self.assertIn("货根第640号行皷决空", joined, flagged)
        self.assertIn("仅限出口用途)", joined, flagged)
        self.assertIn("有效期为自开票之日起640天", joined, flagged)
        self.assertIn("专供保税区核验凭证", joined, flagged)
        self.assertIn("港口新规执行抽检复核", joined, flagged)
        # 合法正文零误报
        self.assertNotIn("原产地:海湾城", flagged)
        self.assertNotIn("地址:海湾城,工业区,4号地块", flagged)
        self.assertNotIn("出口发票", flagged)

        # 端到端 replace_mismatched_regions_by_ocr 校验：两类幻觉句进入 review_issues 且 src_text=="（原文无此句）"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            size = (1400, 1800)
            src_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)
            ImageDraw.Draw(src_im).rectangle([4, 4, 24, 24], fill=(10, 10, 10))
            red_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)
            src_rows = [
                {"source_text": "فاتورة تصدير", "display_box": [560, 120, 780, 152]},
                {"source_text": "Address: Gulf City, Industrial Area, Plot 4", "display_box": [160, 260, 760, 290]},
                {"source_text": "Origin: Gulf City", "display_box": [160, 320, 420, 350]},
                {"source_text": "Weight: 48520 KG", "display_box": [160, 680, 420, 710]},
                {"source_text": "640/1000 Fils only", "display_box": [160, 900, 460, 930]},
            ]
            # 译图把无标点乱字法令句拆成紧邻两段（模拟斜水印切段），加借用地名限定句
            red_rows = [
                {"source_text": "出口发票", "display_box": [560, 120, 740, 152]},
                {"source_text": "地址：海湾城，工业区，4号地块", "display_box": [160, 260, 640, 290]},
                {"source_text": "原产地：海湾城", "display_box": [160, 320, 380, 350]},
                {"source_text": "重量：48520 KG", "display_box": [160, 680, 400, 710]},
                {"source_text": "货根第640号", "display_box": [180, 960, 340, 988]},
                {"source_text": "行皷决空，仅限出口", "display_box": [375, 960, 620, 988]},
                {"source_text": "海湾城，工业区须，仅限出口用途)", "display_box": [180, 1010, 600, 1038]},
            ]
            _draw_dark_text_boxes(src_im, src_rows)
            _draw_dark_text_boxes(red_im, red_rows)
            p_src, p_red, p_out = root / "t3_src.png", root / "t3_red.png", root / "t3_out.png"
            src_im.save(p_src)
            red_im.save(p_red)

            def fake_ocr(gray, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                px = gray.getpixel((10, 10))
                rows = src_rows if (isinstance(px, int) and px < 50) else red_rows
                return [
                    {
                        **r,
                        "display_box": [
                            r["display_box"][0] * sx,
                            r["display_box"][1] * sy,
                            r["display_box"][2] * sx,
                            r["display_box"][3] * sy,
                        ],
                    }
                    for r in rows
                ]

            ctx = PageTextCheckContext(
                source_texts=source_texts,
                approved_targets=approved_targets,
                unlisted_prose_count=2,
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=fake_ocr, check_ctx=ctx, target_lang="zh", page_number=2
            )
            self.assertTrue(res.applied)
            self.assertFalse(res.recheck_passed)
            inv_issues = [
                it for it in res.review_issues if it.get("src_text") == "（原文无此句）"
            ]
            inv_dst_joined = "\n".join(str(it.get("dst_text") or "") for it in inv_issues)
            self.assertIn("货根第640号", inv_dst_joined, res.review_issues)
            self.assertIn("仅限出口用途", inv_dst_joined, res.review_issues)
            for it in inv_issues:
                self.assertEqual(it["src_text"], "（原文无此句）", it)
                self.assertIsNone(it["src_bbox"], it)

    def test_fallback_b_catches_excess_occurrences_and_cross_location_truncation_without_comma_false_alarms(self) -> None:
        # 1) 原文只有 1 处 64819，译图却出现 2 处（右上角 + 表格错贴）→ 必须标出多余那处
        src_rows = [
            {"source_text": "Commercial Reg: 64819", "display_box": [820, 220, 1100, 250]},
            {"source_text": "54.812 ton", "display_box": [440, 680, 560, 706]},
            {"source_text": "Interval [0, 1] and set {1, 2}", "display_box": [120, 920, 560, 948]},
        ]
        red_rows = [
            {"source_text": "商业登记号：64819", "display_box": [820, 220, 1080, 250]},
            {"source_text": "64819", "display_box": [720, 680, 790, 706]},  # 多余重复！
            {"source_text": "54.81", "display_box": [440, 680, 520, 706]},  # 表格内残缺截断小数！
            {"source_text": "54.812", "display_box": [760, 860, 850, 886]},  # 底部完整小数（不同位置，不能豁免上面 54.81）
            {"source_text": "区间 [0,1] 与集合 {1,2}", "display_box": [120, 920, 540, 948]},
        ]
        src_items = _build_items_from_ocr_rows(src_rows, (1400, 1800))
        red_items = _build_items_from_ocr_rows(red_rows, (1400, 1800))

        spots = find_unverified_printed_numbers(
            source_texts=[r["source_text"] for r in src_rows],
            source_items=src_items,
            redrawn_items=red_items,
            img_size=(1400, 1800),
            page_number=1,
        )
        printed = [sp.printed_value for sp in spots]
        # 多余重复的 64819 必须被标出，且框指向表格位置 y≈680 而非右上角 y≈220
        dup_spots = [sp for sp in spots if sp.printed_value == "64819"]
        self.assertEqual(len(dup_spots), 1, spots)
        assert dup_spots[0].box_px is not None
        self.assertGreater(dup_spots[0].box_px[1], 500.0)
        # 跨位置残缺小数 54.81 必须被标出
        self.assertIn("54.81", printed, spots)
        # 集合/区间逗号无空格 [0,1] / {1,2} 绝不误报
        self.assertNotIn("0,1", printed, spots)
        self.assertNotIn("1,2", printed, spots)


class LayoutCompletenessDetectionTests(unittest.TestCase):
    """PR-4: 确定性版面结构完整度检测、分层选版打分与本地 OCR 短噪点滤波单元测试。"""

    def test_check_layout_completeness_catches_missing_column_regions_and_summary_row(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        src_rows, red_7col_rows, size = _build_synthetic_ar_en_export_invoice()
        # 补上中上部收件人段（band 1: y=360..720）与底部页脚段（band 4: y=1440..1800），构造完整源页
        full_src_rows = [
            *src_rows,
            {"source_text": "Consignee: Al-Noor Materials Co.", "display_box": [120, 380, 620, 408]},
            {"source_text": "Civil ID: 9104827361", "display_box": [120, 430, 440, 458]},
            {"source_text": "Mobile: +971 501234567", "display_box": [120, 480, 460, 508]},
            {"source_text": "P.O.Box 612 Gulf City", "display_box": [140, 1540, 560, 1568]},
            {"source_text": "Tel: 31804215 - 31946100", "display_box": [140, 1590, 560, 1618]},
            {"source_text": "Fax: 31809563", "display_box": [620, 1590, 860, 1618]},
        ]
        src_items = _build_items_from_ocr_rows(full_src_rows, size)

        # 1) 缺 Weight 列 + 缺收件人 + 缺页脚 + 缺毛重汇总行
        truncated_red_rows = [r for r in red_7col_rows if "毛重" not in r["source_text"]]
        trunc_items = _build_items_from_ocr_rows(truncated_red_rows, size)
        issues = check_layout_completeness(src_items, trunc_items, source_size=size, redrawn_size=size)
        kinds = [li.kind for li in issues]
        self.assertIn("missing_table_column", kinds, issues)
        self.assertIn("missing_page_region", kinds, issues)
        self.assertIn("missing_summary_row", kinds, issues)
        col_issue = next(li for li in issues if li.kind == "missing_table_column")
        self.assertIn("重量", col_issue.summary)
        self.assertIn("Weight", col_issue.feedback)
        region_fbs = " ".join(li.feedback for li in issues if li.kind == "missing_page_region")
        self.assertIn("footer", region_fbs.lower(), issues)

        # 2) 完整 8 列 + 完整收件人 + 完整汇总行 + 完整页脚（含轻微 2% 纵向位移）-> 零结构告警
        complete_red_rows = [
            *red_7col_rows,
            {"source_text": "重量", "display_box": [800, 620, 855, 646]},
            {"source_text": "收件人：努尔材料公司", "display_box": [120, 395, 580, 423]},
            {"source_text": "民事登记号：9104827361", "display_box": [120, 445, 460, 473]},
            {"source_text": "手机：+971 501234567", "display_box": [120, 495, 480, 523]},
            {"source_text": "信箱 612 海湾城", "display_box": [140, 1560, 520, 1588]},
            {"source_text": "电话：31804215 - 31946100", "display_box": [140, 1610, 560, 1638]},
            {"source_text": "传真：31809563", "display_box": [620, 1610, 840, 1638]},
        ]
        complete_items = _build_items_from_ocr_rows(complete_red_rows, size)
        self.assertEqual(
            check_layout_completeness(src_items, complete_items, source_size=size, redrawn_size=size),
            [],
        )

    def test_candidate_rank_score_prioritizes_layout_and_critical_missing_while_keeping_review_issue_score_compat(
        self,
    ) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import (
            OcrPatchResult,
            ReviewSpot,
            candidate_rank_score,
            review_issue_score,
        )

        # 完整候选：8 条 OCR 拆分 extra_number 红标
        complete_spots = [
            ReviewSpot("（原文无此数字）", f"800{i}", "拆块", kind="extra_number", severity="error")
            for i in range(8)
        ]
        complete_issues = [{"id": i + 1, "severity": "error"} for i in range(8)]
        complete_res = OcrPatchResult(applied=True, review_spots=complete_spots, review_issues=complete_issues)

        # 残缺候选：1 条缺列 + 3 条缺失数字（总红标仅 4 条，少于完整候选的 8 条）
        truncated_spots = [
            ReviewSpot("表格结构", "表格缺少「重量」列", "缺列", kind="missing_table_column", severity="error"),
            ReviewSpot("48520", "（缺失）", "缺失", kind="missing_number", severity="error"),
            ReviewSpot("31809563", "（缺失）", "缺失", kind="missing_number", severity="error"),
            ReviewSpot("9104827361", "（缺失）", "缺失", kind="missing_number", severity="error"),
        ]
        truncated_issues = [{"id": i + 1, "severity": "error"} for i in range(4)]
        truncated_res = OcrPatchResult(applied=True, review_spots=truncated_spots, review_issues=truncated_issues)

        # review_issue_score 保持向后兼容返回 (red, check)
        self.assertEqual(review_issue_score(complete_issues), (8, 0))
        self.assertEqual(review_issue_score(truncated_issues), (4, 0))
        # candidate_rank_score 分层打分：完整候选绝对优于残缺候选
        self.assertLess(candidate_rank_score(complete_res), candidate_rank_score(truncated_res))

        # 同为 0 结构缺陷时：4 条 extra_number 电话拆块（权重 4）优于 2 条 5+ 位关键编号完全缺失（权重 6）
        split_4_res = OcrPatchResult(
            applied=True,
            review_spots=[ReviewSpot("（原文无此数字）", f"248{i}", "拆块", kind="extra_number") for i in range(4)],
            review_issues=[{"id": i + 1, "severity": "error"} for i in range(4)],
        )
        miss_2_res = OcrPatchResult(
            applied=True,
            review_spots=[
                ReviewSpot("88421009312", "（缺失）", "缺失", kind="missing_number"),
                ReviewSpot("48520", "（缺失）", "缺失", kind="missing_number"),
            ],
            review_issues=[{"id": 1, "severity": "error"}, {"id": 2, "severity": "error"}],
        )
        self.assertLess(candidate_rank_score(split_4_res), candidate_rank_score(miss_2_res))

    def test_verify_redrawn_page_filters_low_confidence_short_local_ocr_noise_from_retry_feedback(self) -> None:
        from core.formats.pdf.pdf_image_number_guard import verify_redrawn_page

        source_boxes = [
            {"source_text": "Total Qty: 32 127", "origin": "ocr", "ocr_score": 0.78},
            {"source_text": "Weight: 48520 KG", "origin": "ocr", "ocr_score": 0.82},
            {"source_text": "Gross Weight: 48.520 ton", "origin": "ocr", "ocr_score": 0.80},
            {"source_text": "Code: 612", "origin": "ocr", "ocr_score": 0.95},
        ]
        verdict = verify_redrawn_page(
            source_texts=[b["source_text"] for b in source_boxes],
            approved_targets=["总数量：32 袋"],
            output_texts=["总数量：32 袋"],
            has_ocr_source=True,
            source_boxes=source_boxes,
        )
        # 4+ 位数字 48520、小数 48.520、高置信度 >=0.90 的 612 保留在重试反馈中；低把握 3 位短噪点 127 绝不注入
        self.assertIn("48520", verdict.retry_feedback)
        self.assertIn("48.520", verdict.retry_feedback)
        self.assertIn("612", verdict.retry_feedback)
        self.assertNotIn("127", verdict.retry_feedback)


if __name__ == "__main__":
    unittest.main(verbosity=2)
