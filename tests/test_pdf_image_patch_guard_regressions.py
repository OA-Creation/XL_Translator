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

    def test_watermarked_8col_source_vs_6col_truncated_catches_two_missing_columns_and_true_count(self) -> None:
        """复现 G3：源页 8 列表头被斜水印遮掉 3 列仅读出 5 个表头框，译图缺「单位+重量」剩 6 列（5 个清晰表头）仍须检出且列数准确。"""
        from core.formats.pdf.pdf_image_ocr_patch import OcrItem, check_layout_completeness

        size = (1400, 1800)
        # 场景 A：源图 8 列（No/Description/Weight/Origin/Total 5 个表头清晰；Quantity/Unit/Price 表头被斜水印挡住，但下方数据行 8 列齐全）
        src_wm_rows = [
            {"source_text": "Invoice No: 88421009312", "display_box": [840, 220, 1180, 248]},
            {"source_text": "No", "display_box": [110, 640, 150, 666]},
            {"source_text": "Description", "display_box": [220, 640, 340, 666]},
            {"source_text": "Weight", "display_box": [835, 640, 915, 666]},
            {"source_text": "Origin", "display_box": [965, 640, 1045, 666]},
            {"source_text": "Total", "display_box": [1120, 640, 1200, 666]},
            # 表格正文第 1 行：覆盖全部 8 列（含表头被水印遮住的 3 列）
            {"source_text": "1", "display_box": [122, 710, 138, 734]},
            {"source_text": "Polypropylene Resin", "display_box": [175, 705, 420, 730]},
            {"source_text": "Grade A Material", "display_box": [175, 736, 330, 760]},
            {"source_text": "32 كيس / 48.520 طن", "display_box": [465, 710, 600, 736]},
            {"source_text": "طن", "display_box": [635, 710, 675, 736]},
            {"source_text": "50.71 USD", "display_box": [710, 710, 805, 736]},
            {"source_text": "48520", "display_box": [845, 706, 910, 730]},
            {"source_text": "KG", "display_box": [860, 736, 895, 756]},
            {"source_text": "Gulf City", "display_box": [965, 710, 1050, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1095, 710, 1230, 736]},
        ]
        # 译图仅 6 列（序号|品名|[数量被水印遮住]|单价|产地|总计）：缺「单位」和「重量」两列，可见表头刚好也是 5 个！
        red_6col_rows = [
            {"source_text": "发票编号：88421009312", "display_box": [840, 220, 1180, 248]},
            {"source_text": "序号", "display_box": [100, 640, 155, 666]},
            {"source_text": "品名", "display_box": [230, 640, 305, 666]},
            # 「数量」表头被斜水印挡住未读出，但下方有数据单元
            {"source_text": "单价", "display_box": [700, 640, 775, 666]},
            {"source_text": "产地", "display_box": [910, 640, 985, 666]},
            {"source_text": "总计", "display_box": [1110, 640, 1190, 666]},
            {"source_text": "1", "display_box": [118, 710, 134, 734]},
            {"source_text": "聚丙烯树脂", "display_box": [185, 710, 360, 736]},
            {"source_text": "2,460.640", "display_box": [475, 706, 610, 730]},
            {"source_text": "USD", "display_box": [515, 736, 570, 756]},
            {"source_text": "58529", "display_box": [705, 706, 775, 730]},
            {"source_text": "KG", "display_box": [722, 736, 758, 756]},
            {"source_text": "海湾城", "display_box": [915, 710, 985, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1090, 710, 1225, 736]},
        ]
        src_items = _build_items_from_ocr_rows(src_wm_rows, size)
        red_items = _build_items_from_ocr_rows(red_6col_rows, size)
        issues = check_layout_completeness(src_items, red_items, source_size=size, redrawn_size=size)
        col_issues = [li for li in issues if li.kind == "missing_table_column"]
        self.assertEqual(len(col_issues), 1, issues)
        self.assertIn("原文 8 列", col_issues[0].summary)
        self.assertIn("译图仅 6 列", col_issues[0].summary)
        self.assertIn("重量", col_issues[0].summary)
        self.assertNotIn("合计", col_issues[0].summary, "「总计」应识别为 total 列族，不应误报缺合计列")

        # 场景 B：源图 8 列全部表头可见（含 Unit 与 Weight），译图缺「单位」与「重量」两列剩 6 列
        full_src_rows, _, _ = _build_synthetic_ar_en_export_invoice()
        full_src_items = _build_items_from_ocr_rows(full_src_rows, size)
        red_6col_visible = [
            *red_6col_rows,
            {"source_text": "数量", "display_box": [495, 640, 565, 666]},
        ]
        issues_b = check_layout_completeness(
            full_src_items, _build_items_from_ocr_rows(red_6col_visible, size), source_size=size, redrawn_size=size
        )
        col_b = [li for li in issues_b if li.kind == "missing_table_column"]
        self.assertEqual(len(col_b), 1, issues_b)
        self.assertIn("原文 8 列", col_b[0].summary)
        self.assertIn("译图仅 6 列", col_b[0].summary)
        self.assertIn("单位", col_b[0].summary)
        self.assertIn("重量", col_b[0].summary)

        # 场景 C：即使源图受极端遮挡只读出 5 列且无数据行补列，译图 6 列全部可归类但缺重量列时仍须检出
        src_5only = _build_items_from_ocr_rows(src_wm_rows[:6], size)
        red_6clean = _build_items_from_ocr_rows(
            [
                {"source_text": "序号", "display_box": [100, 640, 155, 666]},
                {"source_text": "品名", "display_box": [230, 640, 305, 666]},
                {"source_text": "数量", "display_box": [495, 640, 565, 666]},
                {"source_text": "单价", "display_box": [700, 640, 775, 666]},
                {"source_text": "产地", "display_box": [910, 640, 985, 666]},
                {"source_text": "总计", "display_box": [1110, 640, 1190, 666]},
            ],
            size,
        )
        issues_c = check_layout_completeness(src_5only, red_6clean, source_size=size, redrawn_size=size)
        self.assertTrue(any(li.kind == "missing_table_column" and "重量" in li.summary for li in issues_c), issues_c)

        # 场景 D：源图表头被误标 is_watermark=True、双语两行表头或相邻两列表头合并为一个框时仍能准确统计
        src_bilingual = [
            OcrItem("م", (110.0, 610.0, 145.0, 634.0)),
            OcrItem("البيان", (220.0, 610.0, 320.0, 634.0)),
            OcrItem("الكمية", (430.0, 610.0, 510.0, 634.0)),
            OcrItem("الوحدة", (550.0, 610.0, 620.0, 634.0)),
            OcrItem("Price", (660.0, 642.0, 730.0, 666.0)),
            OcrItem("Weight", (780.0, 642.0, 860.0, 666.0), is_watermark=True),
            OcrItem("Origin Total", (920.0, 642.0, 1140.0, 666.0)),
        ]
        issues_d = check_layout_completeness(src_bilingual, red_6clean, source_size=size, redrawn_size=size)
        col_d = [li for li in issues_d if li.kind == "missing_table_column"]
        self.assertEqual(len(col_d), 1, issues_d)
        self.assertIn("原文 8 列", col_d[0].summary)
        self.assertIn("重量", col_d[0].summary)
        self.assertIn("单位", col_d[0].summary)

    def test_missing_consignee_and_footer_subblocks_caught_despite_same_band_neighbors_and_sidebar_copy(self) -> None:
        """复现 G3：收件人整段被删且原位被侧栏编号顶替、同 20% 条带内还有发货方与表头时，仍须检出缺失区块；页脚在 band3 同理。"""
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        # 源页（完全虚构）：发货方在 y≈0.22，收件人段在 y≈0.28..0.33，表头在 y≈0.36（全都在 band1 0.20..0.40 内！）
        # 页脚在 y≈0.72..0.75（在 band3 0.60..0.80 内，与印章、底部认证框共存！）
        src_rows = [
            {"source_text": "Invoice No: 88421009312", "display_box": [740, 300, 1080, 328]},
            {"source_text": "From: Al-Noor Materials Co.", "display_box": [740, 370, 1080, 398]},
            {"source_text": "Commercial Reg: 58529", "display_box": [780, 405, 1080, 433]},
            {"source_text": "Export Invoice", "display_box": [520, 465, 760, 498]},
            {"source_text": "9104827361", "display_box": [180, 505, 360, 533]},
            {"source_text": "To: Horizon Polymer Factory", "display_box": [680, 500, 1080, 528]},
            {"source_text": "Civil ID: 2039485761", "display_box": [680, 535, 1040, 563]},
            {"source_text": "Tel: +971 501234567", "display_box": [680, 570, 1020, 598]},
            {"source_text": "Address: Industrial Zone East", "display_box": [680, 602, 1080, 628]},
            # 8 列表头位于 y≈0.365（仍在 band 1 0.20..0.40 内）
            {"source_text": "No", "display_box": [100, 648, 140, 674]},
            {"source_text": "Description", "display_box": [190, 648, 330, 674]},
            {"source_text": "Quantity", "display_box": [410, 648, 500, 674]},
            {"source_text": "Unit", "display_box": [540, 648, 600, 674]},
            {"source_text": "Price", "display_box": [640, 648, 710, 674]},
            {"source_text": "Weight", "display_box": [755, 648, 840, 674]},
            {"source_text": "Origin", "display_box": [880, 648, 960, 674]},
            {"source_text": "Total", "display_box": [1020, 648, 1100, 674]},
            # 印章与页脚同在 band 3（0.60..0.80），底部认证框在 y≈0.82
            {"source_text": "Company Stamp: Al-Noor Co.", "display_box": [140, 1140, 520, 1170]},
            {"source_text": "P.O.Box 612 Gulf City 13005", "display_box": [140, 1295, 580, 1322]},
            {"source_text": "Tel: 31804215/6 - 31946100/601", "display_box": [600, 1295, 1060, 1322]},
            {"source_text": "Fax: 31809563 - Email: info@alnoor.example", "display_box": [220, 1330, 880, 1358]},
            {"source_text": "Chamber Certificate: Origin Gulf City", "display_box": [260, 1475, 920, 1508]},
            {"source_text": "Member: Al-Noor Materials LLC", "display_box": [620, 1540, 1020, 1570]},
        ]
        src_items = _build_items_from_ocr_rows(src_rows, size)

        # 译图 1：收件人整段缺失，原位被侧栏编号顶替，但发货方 58529、8 列表头、页脚全部健在
        red_no_consignee = [
            {"source_text": "发票编号：88421009312", "display_box": [740, 300, 1080, 328]},
            {"source_text": "来自 Al-Noor 材料公司", "display_box": [740, 370, 1080, 398]},
            {"source_text": "商业登记号：58529", "display_box": [780, 405, 1080, 433]},
            {"source_text": "发票编号", "display_box": [520, 465, 700, 498]},
            # 侧栏信息被模型错复制到收件人位置，令 band1 文本框数保持很高
            {"source_text": "409/26/12 : 参考编号 473 : 注期编号", "display_box": [620, 505, 1080, 533]},
            {"source_text": "770219405 : 发票编号", "display_box": [740, 540, 1080, 568]},
            {"source_text": "14:04:44 10/12/2026 : 日期", "display_box": [680, 575, 1080, 603]},
            {"source_text": "序号", "display_box": [100, 648, 150, 674]},
            {"source_text": "品名", "display_box": [190, 648, 280, 674]},
            {"source_text": "数量", "display_box": [410, 648, 490, 674]},
            {"source_text": "单位", "display_box": [540, 648, 600, 674]},
            {"source_text": "单价", "display_box": [640, 648, 710, 674]},
            {"source_text": "重量", "display_box": [755, 648, 830, 674]},
            {"source_text": "产地", "display_box": [880, 648, 955, 674]},
            {"source_text": "总计", "display_box": [1020, 648, 1095, 674]},
            {"source_text": "公司印章：努尔材料公司", "display_box": [140, 1140, 520, 1170]},
            {"source_text": "邮政信箱 612 号 海湾城 13005", "display_box": [140, 1295, 580, 1322]},
            {"source_text": "电话：31804215/6 - 31946100/601", "display_box": [600, 1295, 1060, 1322]},
            {"source_text": "传真：31809563 - 邮箱：info@alnoor.example", "display_box": [220, 1330, 880, 1358]},
            {"source_text": "商会证明：原产地为海湾城", "display_box": [260, 1475, 920, 1508]},
            {"source_text": "会员名称：努尔材料有限责任公司", "display_box": [620, 1540, 1020, 1570]},
        ]
        issues_cons = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_no_consignee, size), source_size=size, redrawn_size=size
        )
        reg_cons = [li for li in issues_cons if li.kind == "missing_page_region"]
        self.assertEqual(len(reg_cons), 1, issues_cons)
        self.assertIn("收件人", reg_cons[0].summary)

        # 译图 2：收件人健在，但 y≈0.72..0.75 页脚联系栏整段缺失（公司印章与底部认证框仍在）
        red_no_footer = [
            *red_no_consignee[:4],
            {"source_text": "9104827361", "display_box": [180, 505, 360, 533]},
            {"source_text": "收件人：地平线聚合物工厂", "display_box": [680, 500, 1080, 528]},
            {"source_text": "民事登记号：2039485761", "display_box": [680, 535, 1040, 563]},
            {"source_text": "电话：+971 501234567", "display_box": [680, 570, 1020, 598]},
            {"source_text": "地址：东部工业区", "display_box": [680, 602, 1020, 628]},
            *red_no_consignee[7:16],
            # 跳过 3 条页脚，保留底部商会证明与会员名称
            *red_no_consignee[19:],
        ]
        issues_foot = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_no_footer, size), source_size=size, redrawn_size=size
        )
        reg_foot = [li for li in issues_foot if li.kind == "missing_page_region"]
        self.assertEqual(len(reg_foot), 1, issues_foot)
        self.assertIn("页脚", reg_foot[0].summary)

    def test_missing_summary_row_caught_on_single_row_table_even_when_total_qty_present_or_decimal_dropped(
        self,
    ) -> None:
        """单行表表内与表下毛重汇总行垂向仅差 ~0.06 页高，且表下仅有「总数量 袋」或 48.520 全丢时，仍须报缺失汇总行。"""
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        src_rows = [
            {"source_text": "Invoice No: 88421009312", "display_box": [840, 220, 1180, 248]},
            {"source_text": "32 كيس / 48.520 طن", "display_box": [410, 740, 560, 766]},
            {"source_text": "Total Qty: 32 bags", "display_box": [720, 815, 980, 841]},
            {"source_text": "Gross Weight: 48.520 ton", "display_box": [720, 848, 1040, 874]},
        ]
        # 情况 1：表内 48.520 还在，表下仅有「总数量 袋」、缺少「毛重：48.520 吨」（dy = (861-753)/1800 = 0.06）
        red_only_qty = [
            {"source_text": "发票编号：88421009312", "display_box": [840, 220, 1180, 248]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [410, 740, 560, 766]},
            {"source_text": "总数量 袋", "display_box": [720, 815, 880, 841]},
        ]
        issues_1 = check_layout_completeness(
            _build_items_from_ocr_rows(src_rows, size),
            _build_items_from_ocr_rows(red_only_qty, size),
            source_size=size,
            redrawn_size=size,
        )
        self.assertTrue(any(li.kind == "missing_summary_row" and "48.520" in li.summary for li in issues_1), issues_1)

        # 情况 2：译图把 48.520 表内与表下全部丢光，仅剩「总数量 袋」
        red_dropped_all = [
            {"source_text": "发票编号：88421009312", "display_box": [840, 220, 1180, 248]},
            {"source_text": "2,460.640 USD", "display_box": [410, 740, 560, 766]},
            {"source_text": "总数量 袋", "display_box": [720, 815, 880, 841]},
        ]
        issues_2 = check_layout_completeness(
            _build_items_from_ocr_rows(src_rows, size),
            _build_items_from_ocr_rows(red_dropped_all, size),
            source_size=size,
            redrawn_size=size,
        )
        self.assertTrue(any(li.kind == "missing_summary_row" and "48.520" in li.summary for li in issues_2), issues_2)

    def test_complete_watermarked_and_noisy_ocr_pages_never_false_positive(self) -> None:
        """正常完整页防误报矩阵：斜水印遮表头、Total→总计、非常规同义词表头、OCR 号码拆块/单字误差、日期改写、RTL↔LTR 换边均须 0 误报。"""
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        src_full = [
            {"source_text": "Invoice Date: 2026/12/10", "display_box": [140, 220, 440, 248]},
            {"source_text": "Due Date: 2026/12/31", "display_box": [140, 260, 420, 288]},
            {"source_text": "Invoice No: 88421009312", "display_box": [740, 220, 1080, 248]},
            {"source_text": "Commercial Reg: 58529", "display_box": [780, 390, 1080, 418]},
            {"source_text": "9104827361", "display_box": [180, 505, 360, 533]},
            {"source_text": "To: Horizon Polymer Factory", "display_box": [680, 500, 1080, 528]},
            {"source_text": "Civil ID: 2039485761", "display_box": [680, 535, 1040, 563]},
            {"source_text": "Tel: +971 501234567", "display_box": [680, 570, 1020, 598]},
            # 8 列表头（其中 Quantity/Unit 表头在源图被水印遮住，数据行完整 8 列）
            {"source_text": "No", "display_box": [110, 640, 150, 666]},
            {"source_text": "Description", "display_box": [220, 640, 340, 666]},
            {"source_text": "Price", "display_box": [715, 640, 785, 666]},
            {"source_text": "Total Weight", "display_box": [835, 640, 935, 666]},
            {"source_text": "Origin", "display_box": [975, 640, 1055, 666]},
            {"source_text": "Total", "display_box": [1120, 640, 1200, 666]},
            {"source_text": "1", "display_box": [122, 710, 138, 734]},
            {"source_text": "Polypropylene Resin", "display_box": [175, 705, 420, 730]},
            {"source_text": "Grade A Material", "display_box": [175, 736, 330, 760]},
            {"source_text": "32 كيس / 48.520 طن", "display_box": [465, 710, 600, 736]},
            {"source_text": "طن", "display_box": [635, 710, 675, 736]},
            {"source_text": "50.71 USD", "display_box": [710, 710, 805, 736]},
            {"source_text": "48520", "display_box": [855, 706, 920, 730]},
            {"source_text": "KG", "display_box": [870, 736, 905, 756]},
            {"source_text": "Gulf City", "display_box": [975, 710, 1060, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1095, 710, 1230, 736]},
            {"source_text": "Gross Weight: 48.520 ton", "display_box": [720, 845, 1040, 872]},
            {"source_text": "P.O.Box 612 Gulf City 13005", "display_box": [140, 1295, 580, 1322]},
            {"source_text": "Tel: 31804215/6 - 31946100/601", "display_box": [600, 1295, 1060, 1322]},
            {"source_text": "Fax: 31809563 Hotline: 1899922", "display_box": [220, 1330, 880, 1358]},
        ]
        src_items = _build_items_from_ocr_rows(src_full, size)

        # 完整译图 1：日期改写、RTL↔LTR 换边、轻微纵向漂移、OCR 拆块/单字误差、仅丢 1 个热线号、Total→总计、Total Weight→总重、斜水印遮住 数量/单位 表头
        red_complete_noisy = [
            {"source_text": "开票日期：2026年12月10日", "display_box": [140, 235, 480, 263]},
            {"source_text": "到期日期：2026年12月31日", "display_box": [140, 275, 480, 303]},
            {"source_text": "发票编号：88421009312", "display_box": [740, 235, 1080, 263]},
            {"source_text": "商业登记号：58529", "display_box": [180, 410, 480, 438]},
            # 收件人段换到左侧且轻微下移，数字带 OCR 单字误差/截断
            {"source_text": "9104827367", "display_box": [780, 530, 960, 558]},
            {"source_text": "收件人：地平线聚合物工厂", "display_box": [140, 525, 540, 553]},
            {"source_text": "民事登记号：203948576", "display_box": [140, 560, 500, 588]},
            {"source_text": "电话：+971 50123456", "display_box": [140, 595, 480, 623]},
            # 完整 8 列（数量/单位表头被水印挡住，但下方 8 列数据全在）
            {"source_text": "序号", "display_box": [110, 655, 155, 681]},
            {"source_text": "品名", "display_box": [220, 655, 290, 681]},
            {"source_text": "单价", "display_box": [715, 655, 785, 681]},
            {"source_text": "总重", "display_box": [850, 655, 920, 681]},
            {"source_text": "产地", "display_box": [975, 655, 1045, 681]},
            {"source_text": "总计", "display_box": [1120, 655, 1190, 681]},
            {"source_text": "1", "display_box": [122, 725, 138, 749]},
            {"source_text": "聚丙烯树脂", "display_box": [175, 720, 390, 745]},
            {"source_text": "A 级材料", "display_box": [175, 750, 310, 774]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [465, 725, 600, 751]},
            {"source_text": "吨", "display_box": [635, 725, 670, 751]},
            {"source_text": "50.71 USD", "display_box": [710, 725, 805, 751]},
            {"source_text": "48520", "display_box": [855, 720, 920, 745]},
            {"source_text": "KG", "display_box": [870, 750, 905, 770]},
            {"source_text": "海湾城", "display_box": [975, 725, 1050, 751]},
            {"source_text": "2,460.640 USD", "display_box": [1095, 725, 1230, 751]},
            {"source_text": "毛重：48.520 吨", "display_box": [720, 860, 1010, 886]},
            # 页脚：电话被 OCR 粘连成 318042156、31946100，仅 1 个热线 1899922 未读出
            {"source_text": "信箱 612 海湾城 13005", "display_box": [140, 1310, 560, 1338]},
            {"source_text": "电话：318042156 - 31946100", "display_box": [600, 1310, 1020, 1338]},
            {"source_text": "传真：31809563", "display_box": [220, 1345, 520, 1372]},
        ]
        self.assertEqual(
            check_layout_completeness(
                src_items, _build_items_from_ocr_rows(red_complete_noisy, size), source_size=size, redrawn_size=size
            ),
            [],
        )

        # 完整译图 2：非常规同义词表头（Weight→「净标」，不在列族正则中）且 8 列全齐，或「重量」表头本身被水印遮住但数据格 48520 KG 仍在 -> 均须 0 误报
        red_synonym = [
            {**r, "source_text": "净标"} if r["source_text"] == "总重" else r for r in red_complete_noisy
        ]
        self.assertEqual(
            check_layout_completeness(
                src_items, _build_items_from_ocr_rows(red_synonym, size), source_size=size, redrawn_size=size
            ),
            [],
        )
        red_weight_hdr_occluded = [r for r in red_complete_noisy if r["source_text"] != "总重"]
        self.assertEqual(
            check_layout_completeness(
                src_items,
                _build_items_from_ocr_rows(red_weight_hdr_occluded, size),
                source_size=size,
                redrawn_size=size,
            ),
            [],
        )

    def test_duplicate_header_and_two_missing_columns_caught_and_loses_in_rank_score(self) -> None:
        """I1(a): 译图 7 列且表头重复「数量」（或第 3 列糊字/遮挡）、缺「单位+重量」两列必须检出，并在选版打分中输给完整候选。"""
        from core.formats.pdf.pdf_image_ocr_patch import (
            OcrPatchResult,
            ReviewSpot,
            candidate_rank_score,
            check_layout_completeness,
        )

        size = (1400, 1800)
        # 虚构 8 列源表：Unit 表头被水印遮挡、Quantity 与 Unit 数据格间距仅 10px（旧逻辑会把原文 8 列误数成 7 列）
        src_8col_wm_rows = [
            {"source_text": "Invoice No: 88421009312", "display_box": [780, 200, 1120, 228]},
            {"source_text": "No", "display_box": [110, 640, 150, 666]},
            {"source_text": "Description", "display_box": [220, 640, 340, 666]},
            {"source_text": "Quantity", "display_box": [455, 640, 540, 666]},
            # Unit 表头被斜水印遮挡，仅数据格 "طن" 可见且紧邻 Quantity 数据格（间距 10px）
            {"source_text": "Price", "display_box": [685, 640, 755, 666]},
            {"source_text": "Weight", "display_box": [835, 640, 915, 666]},
            {"source_text": "Origin", "display_box": [965, 640, 1045, 666]},
            {"source_text": "Total", "display_box": [1120, 640, 1200, 666]},
            {"source_text": "1", "display_box": [122, 710, 138, 734]},
            {"source_text": "Polypropylene Resin", "display_box": [175, 705, 410, 730]},
            {"source_text": "32 كيس / 48.520 طن", "display_box": [430, 710, 585, 736]},
            {"source_text": "طن", "display_box": [595, 710, 635, 736]},
            {"source_text": "50.71 USD", "display_box": [665, 710, 765, 736]},
            {"source_text": "48520 KG", "display_box": [830, 710, 925, 736]},
            {"source_text": "Gulf City", "display_box": [960, 710, 1055, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1095, 710, 1230, 736]},
        ]
        src_items = _build_items_from_ocr_rows(src_8col_wm_rows, size)

        # 变体 1：7 列，第 3 列糊字「提量」（未归类），第 4 列「数量」，缺单位与重量；且「数量」下印 64 USD、「单价」下印海湾城
        red_7col_garbled = [
            {"source_text": "发票编号：88421009312", "display_box": [780, 200, 1120, 228]},
            {"source_text": "序号", "display_box": [110, 640, 155, 666]},
            {"source_text": "货物描述", "display_box": [220, 640, 340, 666]},
            {"source_text": "提量", "display_box": [460, 640, 520, 666]},
            {"source_text": "数量", "display_box": [600, 640, 665, 666]},
            {"source_text": "单价", "display_box": [745, 640, 810, 666]},
            {"source_text": "产地", "display_box": [910, 640, 975, 666]},
            {"source_text": "总计", "display_box": [1110, 640, 1190, 666]},
            {"source_text": "1", "display_box": [122, 710, 138, 734]},
            {"source_text": "聚丙烯树脂", "display_box": [200, 710, 360, 736]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [430, 710, 565, 736]},
            {"source_text": "64 USD", "display_box": [595, 710, 675, 736]},
            {"source_text": "海湾城", "display_box": [740, 710, 820, 736]},
            {"source_text": "城", "display_box": [930, 710, 955, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1090, 710, 1225, 736]},
        ]
        issues_garbled = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_7col_garbled, size), source_size=size, redrawn_size=size
        )
        kinds_garbled = {li.kind for li in issues_garbled}
        self.assertIn("missing_table_column", kinds_garbled, issues_garbled)
        self.assertIn("misaligned_table_column", kinds_garbled, issues_garbled)
        col_g = next(li for li in issues_garbled if li.kind == "missing_table_column")
        self.assertIn("原文 8 列", col_g.summary)
        self.assertIn("译图仅 7 列", col_g.summary)
        self.assertIn("重量", col_g.summary)

        # 变体 2：7 列，表头直接重复「数量 | 数量」，缺单位与重量
        red_7col_dup = [
            {**r, "source_text": "数量"} if r["source_text"] == "提量" else r for r in red_7col_garbled
        ]
        issues_dup = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_7col_dup, size), source_size=size, redrawn_size=size
        )
        kinds_dup = {li.kind for li in issues_dup}
        self.assertIn("duplicate_table_header", kinds_dup, issues_dup)
        self.assertIn("missing_table_column", kinds_dup, issues_dup)
        self.assertIn("misaligned_table_column", kinds_dup, issues_dup)

        # 即使完整源表 8 列表头全齐（含 Unit+Weight），译图 8 列但重复「数量」顶替「重量」仍须报 duplicate_table_header
        full_src_rows, _, _ = _build_synthetic_ar_en_export_invoice()
        full_src_items = _build_items_from_ocr_rows(full_src_rows, size)
        issues_full_dup = check_layout_completeness(
            full_src_items, _build_items_from_ocr_rows(red_7col_dup, size), source_size=size, redrawn_size=size
        )
        col_fd = next(li for li in issues_full_dup if li.kind == "missing_table_column")
        self.assertIn("单位", col_fd.summary)
        self.assertIn("重量", col_fd.summary)
        self.assertTrue(any(li.kind == "duplicate_table_header" for li in issues_full_dup), issues_full_dup)

        # candidate_rank_score：带重复表头/错列的残缺候选必须输给结构完整（即使红标条数更多）的候选
        bad_spots = [
            ReviewSpot(li.source_label, li.summary, li.summary, li.dst_box, li.kind, severity="error")
            for li in issues_dup
        ]
        bad_res = OcrPatchResult(
            applied=True,
            review_spots=bad_spots,
            review_issues=[{"id": i + 1, "severity": "error"} for i in range(len(bad_spots))],
        )
        complete_noisy_res = OcrPatchResult(
            applied=True,
            review_spots=[
                ReviewSpot("（原文无此数字）", f"900{i}", "拆块", kind="extra_number", severity="error")
                for i in range(8)
            ],
            review_issues=[{"id": i + 1, "severity": "error"} for i in range(8)],
        )
        self.assertLess(candidate_rank_score(complete_noisy_res), candidate_rank_score(bad_res))

    def test_misaligned_column_content_and_origin_alias_caught(self) -> None:
        """I1(b): 「来源」列印重量 48520 KG、「总重量」列印产地「海湾城」必须判出错列（即使列数相同也能判出）。"""
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        # 场景 1：源图 8 列，译图 7 列缺「单位」且「来源」与「总重量」内容互换
        full_src_rows, _, _ = _build_synthetic_ar_en_export_invoice()
        full_src_items = _build_items_from_ocr_rows(full_src_rows, size)
        red_swapped_7col = [
            {"source_text": "发票编号：88421009312", "display_box": [780, 200, 1120, 228]},
            {"source_text": "序号", "display_box": [110, 620, 155, 646]},
            {"source_text": "品名", "display_box": [220, 620, 290, 646]},
            {"source_text": "数量", "display_box": [410, 620, 480, 646]},
            {"source_text": "单价", "display_box": [585, 620, 655, 646]},
            {"source_text": "来源", "display_box": [720, 620, 790, 646]},
            {"source_text": "总重量", "display_box": [855, 620, 935, 646]},
            {"source_text": "合计", "display_box": [1015, 620, 1085, 646]},
            {"source_text": "1", "display_box": [125, 682, 140, 706]},
            {"source_text": "聚丙烯树脂", "display_box": [185, 682, 340, 706]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [385, 682, 520, 706]},
            {"source_text": "50.71 USD", "display_box": [575, 682, 670, 706]},
            {"source_text": "48520 KG", "display_box": [705, 682, 810, 706]},
            {"source_text": "海湾城", "display_box": [860, 682, 935, 706]},
            {"source_text": "2,460.640 USD", "display_box": [995, 682, 1130, 706]},
        ]
        issues = check_layout_completeness(
            full_src_items, _build_items_from_ocr_rows(red_swapped_7col, size), source_size=size, redrawn_size=size
        )
        kinds = {li.kind for li in issues}
        self.assertIn("missing_table_column", kinds, issues)
        self.assertIn("misaligned_table_column", kinds, issues)
        mis = next(li for li in issues if li.kind == "misaligned_table_column")
        self.assertIn("产地", mis.summary)
        self.assertIn("重量", mis.summary)

        # 场景 2：源图本身仅 7 列（无 Unit），译图也是 7 列但「来源」印重量、「总重量」印产地 -> 仍须判出 misaligned_table_column
        src_7col = [r for r in full_src_rows if r["source_text"] not in {"Unit", "طن"}]
        issues_same_cols = check_layout_completeness(
            _build_items_from_ocr_rows(src_7col, size),
            _build_items_from_ocr_rows(red_swapped_7col, size),
            source_size=size,
            redrawn_size=size,
        )
        self.assertTrue(
            any(li.kind == "misaligned_table_column" for li in issues_same_cols),
            issues_same_cols,
        )

        # 场景 3：源图 8 列但 Unit 表头被水印遮挡（仅正文 طن 可见），译图 7 列缺 Unit 且「来源」「总重量」互换 -> 须同时判出缺列与错列
        src_8col_unit_wm = [r for r in full_src_rows if r["source_text"] != "Unit"]
        issues_wm_unit = check_layout_completeness(
            _build_items_from_ocr_rows(src_8col_unit_wm, size),
            _build_items_from_ocr_rows(red_swapped_7col, size),
            source_size=size,
            redrawn_size=size,
        )
        kinds_wm = {li.kind for li in issues_wm_unit}
        self.assertIn("missing_table_column", kinds_wm, issues_wm_unit)
        self.assertIn("misaligned_table_column", kinds_wm, issues_wm_unit)
        col_wm = next(li for li in issues_wm_unit if li.kind == "missing_table_column")
        self.assertIn("原文 8 列", col_wm.summary)
        self.assertIn("译图仅 7 列", col_wm.summary)

    def test_source_8col_count_accurate_under_tight_gaps_and_bilingual_headers(self) -> None:
        """I1(d): 源图 8 列在紧密间距水印遮挡与双语两行表头轻度擦边下均须准确数出 8 列，不得误数成 7 列。"""
        from core.formats.pdf.pdf_image_ocr_patch import _extract_table_structures

        size = (1400, 1800)
        # 1) Quantity 与 Unit 表头均被水印遮挡，正文格间距仅 15px（< 旧阈值 0.015 * 1400 = 21px）
        src_both_occluded = _build_items_from_ocr_rows(
            [
                {"source_text": "No", "display_box": [110, 640, 150, 666]},
                {"source_text": "Description", "display_box": [220, 640, 340, 666]},
                {"source_text": "Price", "display_box": [685, 640, 755, 666]},
                {"source_text": "Weight", "display_box": [835, 640, 915, 666]},
                {"source_text": "Origin", "display_box": [965, 640, 1045, 666]},
                {"source_text": "Total", "display_box": [1120, 640, 1200, 666]},
                {"source_text": "1", "display_box": [122, 710, 138, 734]},
                {"source_text": "Polypropylene Resin", "display_box": [175, 705, 410, 730]},
                {"source_text": "32 كيس / 48.520 طن", "display_box": [455, 710, 590, 736]},
                {"source_text": "طن", "display_box": [605, 710, 640, 736]},
                {"source_text": "50.71 USD", "display_box": [665, 710, 765, 736]},
                {"source_text": "48520 KG", "display_box": [830, 710, 925, 736]},
                {"source_text": "Gulf City", "display_box": [960, 710, 1055, 736]},
                {"source_text": "2,460.640 USD", "display_box": [1095, 710, 1230, 736]},
            ],
            size,
        )
        t1 = _extract_table_structures(src_both_occluded, src_both_occluded, size[0], size[1])
        self.assertTrue(t1)
        self.assertEqual(t1[0][3], 8, f"expected 8 source columns, got {t1[0][3]}")

        # 2) 双语两行表头：阿拉伯文行与英文行纵向轻度交叠 3px，且「الوحدة」与「Unit Price」横向擦边 4px -> 仍须数出 8 列
        src_bilingual_grazing = _build_items_from_ocr_rows(
            [
                {"source_text": "م", "display_box": [115, 610, 145, 636]},
                {"source_text": "البيان", "display_box": [230, 610, 320, 636]},
                {"source_text": "الكمية", "display_box": [430, 610, 505, 636]},
                {"source_text": "وحدة", "display_box": [525, 610, 580, 636]},
                {"source_text": "السعر", "display_box": [605, 610, 675, 636]},
                {"source_text": "وزن", "display_box": [745, 610, 815, 636]},
                {"source_text": "المنشأ", "display_box": [880, 610, 950, 636]},
                {"source_text": "الإجمالي", "display_box": [1020, 610, 1100, 636]},
                # 英文第 2 行：y0=633（与上行 y1=636 交叠 3px），Unit Price x0=576（与 وحدة x1=580 擦边 4px）
                {"source_text": "No", "display_box": [112, 633, 148, 659]},
                {"source_text": "Description", "display_box": [210, 633, 335, 659]},
                {"source_text": "Quantity", "display_box": [425, 633, 510, 659]},
                {"source_text": "Unit", "display_box": [530, 633, 572, 659]},
                {"source_text": "Unit Price", "display_box": [576, 633, 685, 659]},
                {"source_text": "Weight", "display_box": [740, 633, 820, 659]},
                {"source_text": "Origin", "display_box": [880, 633, 955, 659]},
                {"source_text": "Total", "display_box": [1025, 633, 1095, 659]},
            ],
            size,
        )
        t2 = _extract_table_structures(src_bilingual_grazing, src_bilingual_grazing, size[0], size[1])
        self.assertTrue(t2)
        self.assertEqual(t2[0][3], 8, f"expected 8 bilingual source columns, got {t2[0][3]}")

    def test_complete_8col_variants_and_valid_special_tables_zero_false_positives(self) -> None:
        """I1(c): 完整 8 列正常页（含「来源」「货物描述」「总重量」、表内合计行、按重量计单价、毛/净重双列、N/A 占位）均须 0 误报。"""
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        full_src_rows, _, _ = _build_synthetic_ar_en_export_invoice()
        src_items = _build_items_from_ocr_rows(full_src_rows, size)

        # 1) 完整 8 列（用「货物描述」「总重量」「来源」「总计」）+ 表内底部合计行（合计字样落在产地列）
        complete_8col_with_summary = [
            {"source_text": "出口发票", "display_box": [560, 90, 760, 126]},
            {"source_text": "发票编号：88421009312", "display_box": [840, 160, 1180, 188]},
            {"source_text": "序号", "display_box": [110, 620, 155, 646]},
            {"source_text": "货物描述", "display_box": [195, 620, 315, 646]},
            {"source_text": "数量", "display_box": [395, 620, 465, 646]},
            {"source_text": "单位", "display_box": [525, 620, 585, 646]},
            {"source_text": "单价", "display_box": [625, 620, 695, 646]},
            {"source_text": "总重量", "display_box": [745, 620, 825, 646]},
            {"source_text": "来源", "display_box": [875, 620, 945, 646]},
            {"source_text": "总计", "display_box": [1015, 620, 1085, 646]},
            {"source_text": "1", "display_box": [125, 682, 140, 706]},
            {"source_text": "聚丙烯树脂", "display_box": [185, 682, 340, 706]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [385, 682, 520, 706]},
            {"source_text": "吨", "display_box": [540, 682, 575, 706]},
            {"source_text": "50.71 USD/KG", "display_box": [610, 682, 720, 706]},
            {"source_text": "48520 KG", "display_box": [740, 682, 845, 706]},
            {"source_text": "海湾城", "display_box": [875, 682, 950, 706]},
            {"source_text": "2,460.640 USD", "display_box": [1000, 682, 1140, 706]},
            # 表内合计行：「合计」文字落在「来源」列，不应误报
            {"source_text": "合计", "display_box": [880, 740, 940, 766]},
            {"source_text": "2,460.640 USD", "display_box": [1000, 740, 1140, 766]},
            {"source_text": "毛重：48.520 吨", "display_box": [720, 920, 1010, 946]},
        ]
        self.assertEqual(
            check_layout_completeness(
                src_items,
                _build_items_from_ocr_rows(complete_8col_with_summary, size),
                source_size=size,
                redrawn_size=size,
            ),
            [],
        )

        # 2) 合法双重量列（Net Weight / Gross Weight -> 净重 / 毛重）+ 合法占位符「免费」 -> 0 误报
        src_dual_wt = [
            {"source_text": "Item", "display_box": [120, 620, 260, 646]},
            {"source_text": "Qty", "display_box": [340, 620, 410, 646]},
            {"source_text": "Unit Price", "display_box": [480, 620, 580, 646]},
            {"source_text": "Net Weight", "display_box": [650, 620, 760, 646]},
            {"source_text": "Gross Weight", "display_box": [820, 620, 945, 646]},
            {"source_text": "Total", "display_box": [1010, 620, 1090, 646]},
            {"source_text": "Sample Part", "display_box": [120, 682, 270, 706]},
            {"source_text": "10 pcs", "display_box": [340, 682, 415, 706]},
            {"source_text": "Free", "display_box": [495, 682, 555, 706]},
            {"source_text": "120 KG", "display_box": [660, 682, 745, 706]},
            {"source_text": "135 KG", "display_box": [835, 682, 920, 706]},
            {"source_text": "0.00 USD", "display_box": [1005, 682, 1105, 706]},
        ]
        red_dual_wt = [
            {"source_text": "品名", "display_box": [120, 620, 240, 646]},
            {"source_text": "数量", "display_box": [340, 620, 410, 646]},
            {"source_text": "单价", "display_box": [480, 620, 560, 646]},
            {"source_text": "净重", "display_box": [660, 620, 735, 646]},
            {"source_text": "毛重", "display_box": [835, 620, 910, 646]},
            {"source_text": "总计", "display_box": [1010, 620, 1090, 646]},
            {"source_text": "样品件", "display_box": [120, 682, 240, 706]},
            {"source_text": "10 件", "display_box": [340, 682, 415, 706]},
            {"source_text": "免费", "display_box": [495, 682, 550, 706]},
            {"source_text": "120 KG", "display_box": [660, 682, 745, 706]},
            {"source_text": "135 KG", "display_box": [835, 682, 920, 706]},
            {"source_text": "0.00 USD", "display_box": [1005, 682, 1105, 706]},
        ]
        self.assertEqual(
            check_layout_completeness(
                _build_items_from_ocr_rows(src_dual_wt, size),
                _build_items_from_ocr_rows(red_dual_wt, size),
                source_size=size,
                redrawn_size=size,
            ),
            [],
        )

    def test_long_black_disclaimer_line_luma_and_zero_step2e_paste_without_watermark(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import _box_ink_luma

        size = (1400, 1800)
        src_im = Image.new("RGB", size, (252, 252, 252))
        red_im = Image.new("RGB", size, (252, 252, 252))
        sd = ImageDraw.Draw(src_im)
        rd = ImageDraw.Draw(red_im)

        # 模拟细长单行黑字（1000×35 免责声明 + 折行两行备注 + 结论首行）：
        # 源图用深蓝黑（灰度约 33）以便检测是否被 Step 2e 错贴到译图上；译图用纯黑（灰度 22）。
        disclaimer_box = (180.0, 720.0, 1180.0, 755.0)
        conclusion_box = (180.0, 1020.0, 1160.0, 1058.0)
        remarks_l1_box = (180.0, 1220.0, 1120.0, 1256.0)
        remarks_l2_box = (180.0, 1262.0, 620.0, 1296.0)

        def _draw_fine_strokes(draw: ImageDraw.ImageDraw, box: tuple[float, float, float, float], color: tuple[int, int, int]) -> None:
            x0, y0, x1, y1 = (int(v) for v in box)
            # 模拟真实 2px 细笔画文字（约 8% 墨迹覆盖率，旧 thumbnail+BILINEAR 会把它糊成 luma > 135）
            for x in range(x0 + 8, x1 - 8, 16):
                draw.line([(x, y0 + 7), (x, y1 - 7)], fill=color, width=2)
                draw.line([(x, y0 + 14), (x + 6, y0 + 14)], fill=color, width=2)

        for bx in (disclaimer_box, conclusion_box, remarks_l1_box, remarks_l2_box):
            _draw_fine_strokes(sd, bx, (10, 20, 165))
            _draw_fine_strokes(rd, bx, (22, 22, 22))
        # 顶部报告号
        sd.rectangle([200, 180, 560, 206], fill=(22, 22, 22))
        rd.rectangle([200, 180, 560, 206], fill=(22, 22, 22))

        self.assertLess(_box_ink_luma(src_im.convert("L"), disclaimer_box), 80.0)
        self.assertLess(_box_ink_luma(red_im.convert("L"), disclaimer_box), 80.0)
        self.assertLess(_box_ink_luma(red_im.convert("L"), remarks_l1_box), 80.0)

        src_rows = [
            {"source_text": "报告编号：NS-2026-44108", "display_box": [200, 180, 560, 206]},
            {"source_text": "本报告仅对送检实验室样品有效，未经书面授权不得部分复制。", "display_box": list(disclaimer_box)},
            {"source_text": "检验结论：该样品耐候性能符合项目技术规范要求。", "display_box": list(conclusion_box)},
            {"source_text": "注：耐候性老化试验按委托方提供的工况时长执行。", "display_box": list(remarks_l1_box)},
        ]
        # 译图备注自然折成 2 行（无法全等命中单行 approved_targets）
        red_rows = [
            {"source_text": "Report No: NS-2026-44108", "display_box": [200, 180, 560, 206]},
            {
                "source_text": "This report is valid solely for the submitted laboratory specimen without partial reproduction.",
                "display_box": list(disclaimer_box),
            },
            {
                "source_text": "Inspection Conclusion: The sample meets all project technical specification requirements.",
                "display_box": list(conclusion_box),
            },
            {
                "source_text": "Note: Weathering aging tests were performed according to the duration",
                "display_box": list(remarks_l1_box),
            },
            {
                "source_text": "specified by the commissioning client.",
                "display_box": list(remarks_l2_box),
            },
        ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_src, p_red, p_out = root / "clean_zh.png", root / "clean_en.png", root / "clean_out.png"
            # 左上角标记像素仅供 fake_ocr 区分源图与译图
            ImageDraw.Draw(src_im).rectangle([2, 2, 12, 12], fill=(5, 5, 5))
            src_im.save(p_src)
            red_im.save(p_red)

            def fake_ocr(gray: Image.Image, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                rows = src_rows if int(gray.getpixel((5, 5))) < 100 else red_rows
                return [
                    {
                        "source_text": r["source_text"],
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
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=[
                    "Report No: NS-2026-44108",
                    "This report is valid solely for the submitted laboratory specimen without partial reproduction.",
                    "Inspection Conclusion: The sample meets all project technical specification requirements.",
                    "Note: Weathering aging tests were performed according to the duration specified by the commissioning client.",
                ],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=fake_ocr, check_ctx=ctx, target_lang="en", page_number=2
            )
            self.assertEqual(res.watermark_replaced_count, 0, res.replaced_details)
            self.assertEqual(res.replaced_count, 0, res.replaced_details)
            self.assertTrue(res.recheck_passed, res.review_spots)
            # 确认输出译图的免责声明与备注区未混入任何源图深蓝像素
            with Image.open(p_out) as out_im:
                for bx in (disclaimer_box, conclusion_box, remarks_l1_box):
                    raw = out_im.crop(tuple(int(v) for v in bx)).convert("RGB").tobytes()
                    src_blue = sum(
                        1 for i in range(0, len(raw), 3) if raw[i + 2] > raw[i] + 60 and raw[i + 2] > 100
                    )
                    self.assertEqual(src_blue, 0, f"Step 2e must not paste source pixels onto clean body line {bx}")

    def test_real_light_grey_diagonal_watermark_still_patched_and_distant_wide_blocked(self) -> None:
        size = (1400, 1800)
        src_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=True)
        red_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=True)
        sd = ImageDraw.Draw(src_im)
        rd = ImageDraw.Draw(red_im)

        # 左上角标记源图，供 fake_ocr 区分
        sd.rectangle([2, 2, 14, 14], fill=(10, 10, 10))
        # 真实浅灰水印区（带轻微浅蓝特征色，灰度约 185，方便验证是否被贴回）
        src_wm_box = (420.0, 520.0, 680.0, 610.0)
        red_wm_box = (428.0, 525.0, 685.0, 614.0)
        sd.rectangle([int(v) for v in src_wm_box], fill=(175, 190, 225))
        rd.rectangle([int(v) for v in red_wm_box], fill=(185, 185, 185))
        # 远处无关位置（dy = 0.25 > 0.06，源图该处无水印）与单行超宽正文（wr = 0.65 > 0.45）：均不得被贴回
        far_box = (420.0, 980.0, 680.0, 1070.0)
        wide_body_box = (160.0, 1240.0, 1070.0, 1276.0)
        sd.rectangle([int(v) for v in far_box], fill=(250, 250, 250))
        rd.rectangle([int(v) for v in far_box], fill=(185, 185, 185))
        rd.rectangle([int(v) for v in wide_body_box], fill=(185, 185, 185))
        sd.rectangle([int(v) for v in wide_body_box], fill=(24, 24, 24))
        sd.rectangle([200, 180, 560, 208], fill=(24, 24, 24))
        rd.rectangle([200, 180, 560, 208], fill=(24, 24, 24))

        src_rows = [
            {"source_text": "Invoice No: 9920144", "display_box": [200, 180, 560, 208]},
            {"source_text": "SAMPLE", "display_box": list(src_wm_box)},
            {"source_text": "General contract terms apply to this shipment.", "display_box": list(wide_body_box)},
        ]
        red_rows = [
            {"source_text": "发票号：9920144", "display_box": [200, 180, 560, 208]},
            {"source_text": "样章", "display_box": list(red_wm_box)},
            {"source_text": "远距", "display_box": list(far_box)},
            {"source_text": "通用合同条款适用于本批次交付货物说明", "display_box": list(wide_body_box)},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_src, p_red, p_out = root / "wm_src.png", root / "wm_red.png", root / "wm_out.png"
            src_im.save(p_src)
            red_im.save(p_red)

            def fake_ocr(gray: Image.Image, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                rows = src_rows if int(gray.getpixel((6, 6))) < 100 else red_rows
                return [
                    {
                        "source_text": r["source_text"],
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
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=["发票号：9920144"],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=fake_ocr, check_ctx=ctx, target_lang="zh", page_number=1
            )
            self.assertEqual(res.watermark_replaced_count, 1, res.replaced_details)
            with Image.open(p_out) as out_im:
                # 真实水印位置应贴入源图浅蓝水印像素
                wm_px = out_im.convert("RGB").getpixel((550, 565))
                self.assertGreater(wm_px[2] - wm_px[0], 25, f"expected source watermark pasted, got {wm_px}")
                # 远处无关位置不应被源图水印跨区贴入
                far_px = out_im.convert("RGB").getpixel((550, 1025))
                self.assertLess(abs(far_px[2] - far_px[0]), 10, f"distant box must not be patched, got {far_px}")
                # 单行超宽正文位置不应被源图黑字贴入
                wide_px = out_im.convert("RGB").getpixel((550, 1258))
                self.assertGreater(wide_px[0], 150, f"wide body line must not be patched, got {wide_px}")


class LayoutShiftToleranceAndInspectionTableTests(unittest.TestCase):
    """PR 3: 位置偏移容忍、复核框重锚定、Voronoi 表格归列与 6 列检测报告结构保护回归测试。"""

    def test_whole_page_shift_and_wrapped_row_expansion_zero_false_alarms(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import (
            _build_coord_mapper,
            check_layout_completeness,
        )

        size = (1400, 1800)
        src_rows = [
            {"source_text": "Report No: 20250604", "display_box": [140, 160, 440, 188]},
            {"source_text": "Batch No: 884210", "display_box": [840, 160, 1120, 188]},
            {"source_text": "Standard: GB 18242", "display_box": [140, 260, 440, 288]},
            {"source_text": "Sample Ref: 910482", "display_box": [840, 260, 1120, 288]},
            # 非数字说明段位于 band 1 底部（y=660..712, ny=0.37..0.39）
            {"source_text": "本报告仅对实验室来样负责，未经许可不得部分复制。", "display_box": [140, 658, 960, 682]},
            {"source_text": "检测环境符合标准温湿度规范要求。", "display_box": [140, 688, 720, 712]},
            # 6 列检测表，表头较窄，正文单行
            {"source_text": "序号", "display_box": [120, 760, 165, 786]},
            {"source_text": "检验项目", "display_box": [240, 760, 360, 786]},
            {"source_text": "单位", "display_box": [535, 760, 575, 786]},
            {"source_text": "指标", "display_box": [665, 760, 745, 786]},
            {"source_text": "检验结果", "display_box": [865, 760, 965, 786]},
            {"source_text": "单项评定", "display_box": [1055, 760, 1155, 786]},
            {"source_text": "1", "display_box": [132, 820, 148, 844]},
            {"source_text": "最大峰拉力", "display_box": [240, 820, 380, 844]},
            {"source_text": "N/50mm", "display_box": [520, 820, 590, 844]},
            {"source_text": "≥800", "display_box": [680, 820, 740, 844]},
            {"source_text": "48.520", "display_box": [880, 820, 955, 844]},
            {"source_text": "合格", "display_box": [1080, 820, 1130, 844]},
            # 表下汇总行（y=1080, ny=0.607）
            {"source_text": "Gross Weight: 48.520 ton", "display_box": [720, 1080, 1040, 1106]},
            {"source_text": "Lab Code: 774519", "display_box": [140, 1520, 420, 1548]},
        ]
        # 译图：整体上移 2%（-36px），非数字说明段跨过 0.40 边界下移至 ny=0.45（+5.5%，>旧 3% 容差），
        # 表格因英文换行行高膨胀 14%，把表下汇总行推到 ny=0.747（+14%，>旧 10% 容差），
        # 同时 Unit 单元格相对窄表头轻度右偏 18px（>旧 0.4% 宽度 5.6px，但仍在 Voronoi 区间内）。
        red_shifted = [
            {"source_text": "Report No: 20250604", "display_box": [140, 124, 440, 152]},
            {"source_text": "Batch No: 884210", "display_box": [840, 124, 1120, 152]},
            {"source_text": "Standard: GB 18242", "display_box": [140, 224, 440, 252]},
            {"source_text": "Sample Ref: 910482", "display_box": [840, 224, 1120, 252]},
            {"source_text": "This report applies solely to the submitted sample.", "display_box": [140, 785, 920, 810]},
            {"source_text": "Testing environment satisfies standard conditions.", "display_box": [140, 816, 860, 840]},
            {"source_text": "No.", "display_box": [120, 880, 160, 906]},
            {"source_text": "Test Item", "display_box": [240, 880, 355, 906]},
            {"source_text": "Unit", "display_box": [535, 880, 575, 906]},
            {"source_text": "Requirement", "display_box": [665, 880, 785, 906]},
            {"source_text": "Test Result", "display_box": [865, 880, 985, 906]},
            {"source_text": "Assessment", "display_box": [1055, 880, 1175, 906]},
            {"source_text": "1", "display_box": [132, 955, 148, 979]},
            {"source_text": "Maximum peak tensile force", "display_box": [220, 950, 440, 992]},
            {"source_text": "N/50mm", "display_box": [593, 955, 650, 979]},  # 偏出窄表头右沿 18px，仍在 Unit Voronoi 内
            {"source_text": "≥800", "display_box": [700, 955, 760, 979]},
            {"source_text": "48.520", "display_box": [890, 955, 965, 979]},
            {"source_text": "Conforming", "display_box": [1065, 955, 1175, 979]},
            # 汇总行下移 14%（y=1332, ny=0.747），且 OCR 漏读重复小数，仅靠标签容差识别
            {"source_text": "Gross Weight", "display_box": [720, 1332, 920, 1358]},
            {"source_text": "Lab Code: 774519", "display_box": [140, 1484, 420, 1512]},
        ]
        src_items = _build_items_from_ocr_rows(src_rows, size)
        red_items = _build_items_from_ocr_rows(red_shifted, size)
        self.assertEqual(
            check_layout_completeness(src_items, red_items, source_size=size, redrawn_size=size),
            [],
        )

        # 非补白页锚点校准：5 个唯一数字锚点整体上移 2%（-36px），校准后投影误差应 < 6px
        mapper = _build_coord_mapper(src_items, red_items, size, size)
        projected = mapper.src_to_dst((140.0, 260.0, 440.0, 288.0))
        self.assertIsNotNone(projected)
        assert projected is not None
        self.assertLess(abs(projected[1] - 224.0), 6.0, f"expected calibrated y near 224, got {projected}")

        # 反向对照组：真正删掉非数字说明段与汇总行时，仍必须检出 missing_page_region 与 missing_summary_row
        red_really_missing = [
            r for r in red_shifted
            if "solely" not in r["source_text"]
            and "environment" not in r["source_text"]
            and "Gross Weight" not in r["source_text"]
        ]
        issues_missing = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_really_missing, size), source_size=size, redrawn_size=size
        )
        kinds_missing = {li.kind for li in issues_missing}
        self.assertIn("missing_page_region", kinds_missing, issues_missing)
        self.assertIn("missing_summary_row", kinds_missing, issues_missing)

    def test_inspection_report_6col_missing_and_extra_split_column_flagged(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import (
            OcrPatchResult,
            ReviewSpot,
            candidate_rank_score,
            check_layout_completeness,
        )

        size = (1240, 1755)
        src_6col = [
            {"source_text": "报告编号：2025W06018", "display_box": [190, 230, 420, 258]},
            {"source_text": "序号", "display_box": [200, 295, 242, 320]},
            {"source_text": "检验项目", "display_box": [335, 295, 445, 320]},
            {"source_text": "单位", "display_box": [545, 295, 590, 320]},
            {"source_text": "指 标", "display_box": [648, 295, 745, 320]},
            {"source_text": "检验结果", "display_box": [830, 295, 945, 320]},
            {"source_text": "单项", "display_box": [1005, 286, 1048, 310]},
            {"source_text": "评定", "display_box": [1005, 312, 1048, 336]},
            {"source_text": "9", "display_box": [212, 370, 228, 394]},
            {"source_text": "最大峰拉力", "display_box": [340, 370, 445, 394]},
            {"source_text": "N/50mm", "display_box": [535, 370, 600, 394]},
            {"source_text": "≥800", "display_box": [670, 370, 730, 394]},
            {"source_text": "1190", "display_box": [865, 370, 915, 394]},
            {"source_text": "合格", "display_box": [1005, 370, 1048, 394]},
        ]
        src_items = _build_items_from_ocr_rows(src_6col, size)

        # 1) 完整 6 列译表（零误报）
        red_6col_ok = [
            {"source_text": "Report No.: 2025W06018", "display_box": [140, 214, 420, 240]},
            {"source_text": "No.", "display_box": [145, 275, 190, 298]},
            {"source_text": "Test item", "display_box": [305, 275, 405, 298]},
            {"source_text": "Unit", "display_box": [535, 275, 582, 298]},
            {"source_text": "Requirement", "display_box": [640, 275, 765, 298]},
            {"source_text": "Test result", "display_box": [850, 275, 955, 298]},
            {"source_text": "Assessment", "display_box": [1015, 275, 1130, 298]},
            {"source_text": "9", "display_box": [160, 350, 176, 374]},
            {"source_text": "Maximum peak tensile force", "display_box": [265, 350, 460, 374]},
            {"source_text": "N/50mm", "display_box": [525, 350, 595, 374]},
            {"source_text": "≥800", "display_box": [675, 350, 735, 374]},
            {"source_text": "1190", "display_box": [880, 350, 930, 374]},
            {"source_text": "Conforming", "display_box": [1020, 350, 1125, 374]},
        ]
        self.assertEqual(
            check_layout_completeness(
                src_items, _build_items_from_ocr_rows(red_6col_ok, size), source_size=size, redrawn_size=size
            ),
            [],
        )

        # 2) 真缺列：丢掉「指标 / Requirement」列剩 5 列 -> 必报 missing_table_column
        red_5col_missing = [
            r for r in red_6col_ok if r["source_text"] not in {"Requirement", "≥800"}
        ]
        issues_miss = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_5col_missing, size), source_size=size, redrawn_size=size
        )
        self.assertTrue(any(li.kind == "missing_table_column" for li in issues_miss), issues_miss)

        # 3) 多拆列：表头多拆出独立「Item」列变为 7 列（复现第 5 页真问题）-> 必报 extra_table_column 且记为严重结构缺陷
        red_7col_split = [
            {"source_text": "Report No.: 2025W06018", "display_box": [140, 214, 420, 240]},
            {"source_text": "No.", "display_box": [107, 275, 151, 298]},
            {"source_text": "Test item", "display_box": [248, 275, 344, 298]},
            {"source_text": "Item", "display_box": [441, 275, 492, 298]},
            {"source_text": "Unit", "display_box": [526, 275, 577, 298]},
            {"source_text": "Requirement", "display_box": [633, 275, 771, 298]},
            {"source_text": "Test result", "display_box": [857, 275, 970, 298]},
            {"source_text": "Assessment", "display_box": [1021, 275, 1138, 298]},
            {"source_text": "9", "display_box": [122, 350, 138, 374]},
            {"source_text": "Tensile", "display_box": [245, 350, 320, 374]},
            {"source_text": "Maximum", "display_box": [430, 350, 505, 374]},
            {"source_text": "N/50mm", "display_box": [525, 350, 590, 374]},
            {"source_text": "≥800", "display_box": [675, 350, 735, 374]},
            {"source_text": "1190", "display_box": [885, 350, 935, 374]},
            {"source_text": "Conforming", "display_box": [1025, 350, 1135, 374]},
        ]
        issues_split = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_7col_split, size), source_size=size, redrawn_size=size
        )
        self.assertTrue(any(li.kind == "extra_table_column" for li in issues_split), issues_split)
        split_spot = next(li for li in issues_split if li.kind == "extra_table_column")
        bad_rank = candidate_rank_score(
            OcrPatchResult(
                applied=True,
                review_spots=[
                    ReviewSpot(split_spot.source_label, split_spot.summary, split_spot.summary, split_spot.dst_box, split_spot.kind)
                ],
                review_issues=[{"id": 1, "severity": "error"}],
            )
        )
        self.assertGreaterEqual(bad_rank[1], 1, f"extra_table_column must count as severe: {bad_rank}")

    def test_multiple_date_columns_no_false_duplicate_header_but_real_dup_caught(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        # 源表 6 列含多个日期列（模拟其中 1 列被 OCR 漏读「期」字未归入 date 族，令译图 date 列数 > 源图）
        src_dates = [
            {"source_text": "序号", "display_box": [100, 420, 145, 446]},
            {"source_text": "检验项目", "display_box": [200, 420, 320, 446]},
            {"source_text": "到样日", "display_box": [410, 420, 500, 446]},
            {"source_text": "检验日期", "display_box": [580, 420, 700, 446]},
            {"source_text": "签发日", "display_box": [780, 420, 880, 446]},
            {"source_text": "单项评定", "display_box": [980, 420, 1100, 446]},
            {"source_text": "1", "display_box": [115, 490, 130, 514]},
            {"source_text": "耐热性", "display_box": [210, 490, 300, 514]},
            {"source_text": "2026-06-01", "display_box": [400, 490, 515, 514]},
            {"source_text": "2026-06-04", "display_box": [580, 490, 700, 514]},
            {"source_text": "2026-06-10", "display_box": [775, 490, 895, 514]},
            {"source_text": "合格", "display_box": [1010, 490, 1065, 514]},
        ]
        # 译图 3 个语义不同的日期列（Receipt / Inspection / Issue Date），即使缺 1 列也绝不把它们误报成重复表头
        red_distinct_dates = [
            {"source_text": "No.", "display_box": [100, 420, 145, 446]},
            {"source_text": "Test Item", "display_box": [200, 420, 320, 446]},
            {"source_text": "Receipt Date", "display_box": [395, 420, 535, 446]},
            {"source_text": "Inspection Date", "display_box": [575, 420, 735, 446]},
            {"source_text": "Issue Date", "display_box": [785, 420, 905, 446]},
            {"source_text": "Assessment", "display_box": [980, 420, 1110, 446]},
            {"source_text": "1", "display_box": [115, 490, 130, 514]},
            {"source_text": "Heat resistance", "display_box": [195, 490, 345, 514]},
            {"source_text": "2026-06-01", "display_box": [400, 490, 515, 514]},
            {"source_text": "2026-06-04", "display_box": [585, 490, 705, 514]},
            {"source_text": "2026-06-10", "display_box": [785, 490, 905, 514]},
            {"source_text": "Conforming", "display_box": [985, 490, 1100, 514]},
        ]
        src_items = _build_items_from_ocr_rows(src_dates, size)
        issues_ok = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_distinct_dates, size), source_size=size, redrawn_size=size
        )
        self.assertFalse(any(li.kind == "duplicate_table_header" for li in issues_ok), issues_ok)

        # 即使删掉 1 列使 d_cols < s_cols（进入第 2 轮区分词检查），3 个带不同区分词的日期列仍不误报 duplicate_table_header
        red_distinct_5col = [
            r for r in red_distinct_dates if r["source_text"] not in {"Assessment", "Conforming"}
        ]
        issues_5col = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_distinct_5col, size), source_size=size, redrawn_size=size
        )
        self.assertFalse(any(li.kind == "duplicate_table_header" for li in issues_5col), issues_5col)
        self.assertTrue(any(li.kind == "missing_table_column" for li in issues_5col), issues_5col)

        # 对照：两列同样写「Inspection Date」时必须报 duplicate_table_header
        red_real_dup = [
            {**r, "source_text": "Inspection Date"} if r["source_text"] == "Receipt Date" else r
            for r in red_distinct_dates
        ]
        issues_dup = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_real_dup, size), source_size=size, redrawn_size=size
        )
        self.assertTrue(any(li.kind == "duplicate_table_header" for li in issues_dup), issues_dup)

    def test_organization_unit_column_not_treated_as_measurement_unit_and_empty_src_col_safe(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        # 1) 机构「受检单位 / 委托单位 -> Inspected Unit / Client Unit」列内含长编号/小数，绝不误报计量单位错列
        src_org = [
            {"source_text": "序号", "display_box": [100, 420, 145, 446]},
            {"source_text": "受检单位", "display_box": [220, 420, 340, 446]},
            {"source_text": "委托单位", "display_box": [460, 420, 580, 446]},
            {"source_text": "检验结果", "display_box": [720, 420, 840, 446]},
            {"source_text": "单项评定", "display_box": [980, 420, 1100, 446]},
            {"source_text": "1", "display_box": [115, 490, 130, 514]},
            {"source_text": "北星建材 2025.04812 公司", "display_box": [190, 490, 400, 514]},
            {"source_text": "华东工程 884210 局", "display_box": [440, 490, 640, 514]},
            {"source_text": "1190", "display_box": [755, 490, 810, 514]},
            {"source_text": "合格", "display_box": [1015, 490, 1065, 514]},
        ]
        red_org = [
            {"source_text": "No.", "display_box": [100, 420, 145, 446]},
            {"source_text": "Inspected Unit", "display_box": [210, 420, 365, 446]},
            {"source_text": "Client Unit", "display_box": [465, 420, 585, 446]},
            {"source_text": "Test Result", "display_box": [720, 420, 840, 446]},
            {"source_text": "Assessment", "display_box": [980, 420, 1110, 446]},
            {"source_text": "1", "display_box": [115, 490, 130, 514]},
            {"source_text": "Northstar Materials 2025.04812 Co.", "display_box": [180, 490, 425, 514]},
            {"source_text": "East Bureau 884210", "display_box": [445, 490, 645, 514]},
            {"source_text": "1190", "display_box": [755, 490, 810, 514]},
            {"source_text": "Conforming", "display_box": [985, 490, 1100, 514]},
        ]
        self.assertEqual(
            check_layout_completeness(
                _build_items_from_ocr_rows(src_org, size),
                _build_items_from_ocr_rows(red_org, size),
                source_size=size,
                redrawn_size=size,
            ),
            [],
        )

        # 2) 对照：真正的计量「单位 / Unit」列印出金额/大数 48520.5 USD 仍必须报 misaligned_table_column
        src_meas = [
            {"source_text": "序号", "display_box": [100, 420, 145, 446]},
            {"source_text": "检验项目", "display_box": [220, 420, 340, 446]},
            {"source_text": "单位", "display_box": [490, 420, 545, 446]},
            {"source_text": "检验结果", "display_box": [720, 420, 840, 446]},
            {"source_text": "单项评定", "display_box": [980, 420, 1100, 446]},
            {"source_text": "1", "display_box": [115, 490, 130, 514]},
            {"source_text": "拉力", "display_box": [250, 490, 310, 514]},
            {"source_text": "N/50mm", "display_box": [485, 490, 555, 514]},
            {"source_text": "1190", "display_box": [755, 490, 810, 514]},
            {"source_text": "合格", "display_box": [1015, 490, 1065, 514]},
        ]
        red_meas_bad = [
            {"source_text": "No.", "display_box": [100, 420, 145, 446]},
            {"source_text": "Test Item", "display_box": [220, 420, 340, 446]},
            {"source_text": "Unit", "display_box": [490, 420, 545, 446]},
            {"source_text": "Test Result", "display_box": [720, 420, 840, 446]},
            {"source_text": "Assessment", "display_box": [980, 420, 1110, 446]},
            {"source_text": "1", "display_box": [115, 490, 130, 514]},
            {"source_text": "Tensile", "display_box": [245, 490, 320, 514]},
            {"source_text": "48520.5 USD", "display_box": [465, 490, 585, 514]},
            {"source_text": "1190", "display_box": [755, 490, 810, 514]},
            {"source_text": "Conforming", "display_box": [985, 490, 1100, 514]},
        ]
        issues_meas = check_layout_completeness(
            _build_items_from_ocr_rows(src_meas, size),
            _build_items_from_ocr_rows(red_meas_bad, size),
            source_size=size,
            redrawn_size=size,
        )
        self.assertTrue(any(li.kind == "misaligned_table_column" for li in issues_meas), issues_meas)

        # 3) 源表某列 OCR 漏读（s_items 为空）时，不借用全表 src_has_digits 把译图正常文字误报成非数字错列
        src_empty_total = [
            {"source_text": "No", "display_box": [100, 420, 145, 446]},
            {"source_text": "Description", "display_box": [220, 420, 350, 446]},
            {"source_text": "Quantity", "display_box": [460, 420, 560, 446]},
            {"source_text": "Total", "display_box": [720, 420, 800, 446]},
            {"source_text": "1", "display_box": [115, 490, 130, 514]},
            {"source_text": "Polymer Sheet", "display_box": [210, 490, 360, 514]},
            {"source_text": "250 pcs", "display_box": [470, 490, 550, 514]},
            # Total 列源图正文被漏读（空）
        ]
        red_text_total = [
            {"source_text": "序号", "display_box": [100, 420, 145, 446]},
            {"source_text": "品名", "display_box": [220, 420, 310, 446]},
            {"source_text": "数量", "display_box": [460, 420, 530, 446]},
            {"source_text": "合计", "display_box": [720, 420, 790, 446]},
            {"source_text": "1", "display_box": [115, 490, 130, 514]},
            {"source_text": "高分子卷材", "display_box": [210, 490, 340, 514]},
            {"source_text": "250 件", "display_box": [470, 490, 540, 514]},
            {"source_text": "按合同结算", "display_box": [705, 490, 825, 514]},
        ]
        self.assertEqual(
            check_layout_completeness(
                _build_items_from_ocr_rows(src_empty_total, size),
                _build_items_from_ocr_rows(red_text_total, size),
                source_size=size,
                redrawn_size=size,
            ),
            [],
        )

    def test_missing_number_box_reanchors_to_translated_cell_not_empty_space(self) -> None:
        size = (1400, 1800)
        src_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)
        red_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)

        # 源图：4 个唯一数字锚点 + 规格单元格（4.0 10）+ 右上角页码（共5页第2页）
        src_rows = [
            {"source_text": "报告编号：20250604", "display_box": [160, 180, 440, 208]},
            {"source_text": "共5页第2页", "display_box": [940, 224, 1060, 252]},
            {"source_text": "批次号：884210", "display_box": [160, 320, 400, 348]},
            {"source_text": "规格型号", "display_box": [160, 460, 300, 488]},
            {"source_text": "SBS II PY PE 4.0 10", "display_box": [360, 460, 620, 488]},
            {"source_text": "依据标准：GB 18242", "display_box": [160, 720, 460, 748]},
            {"source_text": "样本编码：910482", "display_box": [160, 1180, 440, 1208]},
        ]
        # 译图整体上移 2%（-36px），规格单元格仅印出 SBS II PY PE 10（漏印 4.0）且横向轻移至 [400, 420, 600, 448]（原位 y=460..488 为空白！）
        target_cell_box = (400.0, 420.0, 600.0, 448.0)
        red_rows = [
            {"source_text": "Report No.: 20250604", "display_box": [160, 144, 460, 172]},
            {"source_text": "Page 2 of 5", "display_box": [975, 188, 1095, 216]},
            {"source_text": "Batch No.: 884210", "display_box": [160, 284, 420, 312]},
            {"source_text": "Model / Spec", "display_box": [160, 420, 310, 448]},
            {"source_text": "SBS II PY PE 10", "display_box": list(target_cell_box)},
            {"source_text": "Standard: GB 18242", "display_box": [160, 684, 460, 712]},
            {"source_text": "Sample Code: 910482", "display_box": [160, 1144, 460, 1172]},
        ]
        # 绘制表格边框与正文深色笔迹，避免 Step 2d 在空白处硬贴缺失值，走 missing_number 复核框重锚定路径
        _draw_dark_text_boxes(src_im, src_rows)
        _draw_dark_text_boxes(red_im, red_rows)
        ImageDraw.Draw(red_im).rectangle([312, 418, 398, 452], fill=(120, 120, 120))
        ImageDraw.Draw(red_im).rectangle([155, 452, 340, 510], fill=(120, 120, 120))
        src_items = _build_items_from_ocr_rows(src_rows, size)
        red_items = _build_items_from_ocr_rows(red_rows, size)

        verdict = verify_redrawn_page(
            source_texts=[r["source_text"] for r in src_rows],
            approved_targets=[r["source_text"] for r in red_rows],
            output_texts=[r["source_text"] for r in red_rows],
            has_ocr_source=True,
        )
        self.assertIn("4.0", verdict.missing_numbers)
        _ops, unfixed = plan_ocr_replacements(
            src_items,
            red_items,
            source_image=src_im,
            redrawn_image=red_im,
            verdict=verdict,
            translation_pairs=[("规格型号", "Model / Spec")],
        )
        spot_40 = next((sp for sp in unfixed if sp.kind == "missing_number" and sp.source_value == "4.0"), None)
        self.assertIsNotNone(spot_40, unfixed)
        assert spot_40 is not None and spot_40.box_px is not None
        # 红框必须落在译图单元格 [400, 420, 600, 448] 上，而不是旧硬投影的空白处 y=460..488
        self.assertLessEqual(abs(spot_40.box_px[1] - target_cell_box[1]), 6.0, f"box landed in empty space: {spot_40}")
        self.assertLessEqual(abs(spot_40.box_px[0] - target_cell_box[0]), 25.0, f"box missed cell horizontally: {spot_40}")

        # 端到端 replace_mismatched_regions_by_ocr 也应把 review_issues[...]['dst_bbox'] 重锚定在译图单元格上
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ImageDraw.Draw(src_im).rectangle([4, 4, 18, 18], fill=(10, 10, 10))
            _draw_dark_text_boxes(src_im, src_rows)
            _draw_dark_text_boxes(red_im, red_rows)
            p_src, p_red, p_out = root / "s.png", root / "r.png", root / "o.png"
            src_im.save(p_src)
            red_im.save(p_red)

            def fake_ocr(gray: Image.Image, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                rows = src_rows if int(gray.getpixel((10, 10))) < 50 else red_rows
                return [
                    {
                        "source_text": r["source_text"],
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
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=[r["source_text"] for r in red_rows],
                translation_pairs=[("规格型号", "Model / Spec")],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=fake_ocr, check_ctx=ctx, target_lang="en", page_number=2
            )
            issue_40 = next((it for it in res.review_issues if it["src_text"] == "4.0"), None)
            self.assertIsNotNone(issue_40, res.review_issues)
            assert issue_40 is not None
            dst_bbox = issue_40["dst_bbox"]
            self.assertLessEqual(abs(dst_bbox[1] - target_cell_box[1]), 6.0, f"review dst_bbox missed cell: {issue_40}")

    def test_missing_unit_column_caught_after_header_widened_or_occluded_by_watermark(self) -> None:
        """合成用例：表头加宽/Voronoi 邻列贴近或水印整列遮挡「单位」列时，7 列缺单位与 6 列重头均须检出，完整 8 列与窄表头偏移保持零误报。"""
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        # 场景 A：源表 8 列，Quantity/Unit/Price 表头被斜水印遮挡，Price 正文格（52 USD）紧贴 Weight（仅差 0.042 表宽且与 48520 纵距 2px），
        # 且 Unit 整列被不透明水印完全挡空（Quantity 与 Price 之间留出 0.22 表宽纯空洞）
        src_wm_occluded = [
            {"source_text": "No", "display_box": [160, 660, 185, 682]},
            {"source_text": "Description", "display_box": [250, 660, 340, 682]},
            {"source_text": "Weight", "display_box": [835, 660, 905, 682]},
            {"source_text": "Origin", "display_box": [960, 660, 1020, 682]},
            {"source_text": "Total", "display_box": [1100, 660, 1155, 682]},
            {"source_text": "1", "display_box": [168, 710, 178, 732]},
            {"source_text": "Polymer Granules Grade B", "display_box": [210, 710, 410, 736]},
            {"source_text": "32 bags / 48.520", "display_box": [440, 710, 520, 736]},
            # Price 单元格 y=[738, 760] 仅低于 Weight 单元格 y=[714, 736] 2px，横向离 Weight 左沿 42px（0.042*995）
            {"source_text": "52 USD", "display_box": [738, 738, 793, 760]},
            {"source_text": "48520", "display_box": [838, 714, 902, 736]},
            {"source_text": "KG", "display_box": [852, 742, 888, 762]},
            {"source_text": "Northport", "display_box": [958, 738, 1025, 760]},
            {"source_text": "2,460.640 USD", "display_box": [1065, 738, 1195, 760]},
        ]
        # 译图 1：缺「单位」列仅剩 7 列，且各表头被拉宽铺满表宽
        red_7col_wider = [
            {"source_text": "序号", "display_box": [150, 660, 200, 684]},
            {"source_text": "品名", "display_box": [275, 660, 350, 684]},
            {"source_text": "数量", "display_box": [455, 660, 535, 684]},
            {"source_text": "单价", "display_box": [620, 660, 695, 684]},
            {"source_text": "重量", "display_box": [785, 660, 860, 684]},
            {"source_text": "原产地", "display_box": [935, 660, 1020, 684]},
            {"source_text": "合计", "display_box": [1095, 660, 1165, 684]},
            {"source_text": "1", "display_box": [168, 725, 180, 748]},
            {"source_text": "聚合颗粒 B 级", "display_box": [240, 725, 385, 748]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [435, 725, 555, 748]},
            {"source_text": "52 USD", "display_box": [625, 725, 690, 748]},
            {"source_text": "48520 KG", "display_box": [780, 725, 865, 748]},
            {"source_text": "北港", "display_box": [955, 725, 1000, 748]},
            {"source_text": "2,460.640 USD", "display_box": [1065, 725, 1195, 748]},
        ]
        issues_7 = check_layout_completeness(
            _build_items_from_ocr_rows(src_wm_occluded, size),
            _build_items_from_ocr_rows(red_7col_wider, size),
            source_size=size,
            redrawn_size=size,
        )
        col_7 = [li for li in issues_7 if li.kind == "missing_table_column"]
        self.assertEqual(len(col_7), 1, issues_7)
        self.assertIn("原文 8 列", col_7[0].summary)
        self.assertIn("译图仅 7 列", col_7[0].summary)

        # 场景 B：源表 Quantity/Price 表头加宽后紧贴未标头 Unit 单元格（طن），Voronoi 绝不可把 Unit 吞入已填满的邻列
        src_wider_hdr = [
            {"source_text": "No", "display_box": [150, 660, 190, 684]},
            {"source_text": "Description", "display_box": [240, 660, 380, 684]},
            {"source_text": "Quantity", "display_box": [430, 660, 565, 684]},
            # Unit 表头被遮，仅正文格「MT」在 [605, 638]，距加宽的 Quantity 右沿 40px（<0.045*1005）
            {"source_text": "Unit Price", "display_box": [685, 660, 795, 684]},
            {"source_text": "Weight", "display_box": [840, 660, 915, 684]},
            {"source_text": "Origin", "display_box": [960, 660, 1030, 684]},
            {"source_text": "Total", "display_box": [1095, 660, 1155, 684]},
            {"source_text": "1", "display_box": [165, 720, 178, 742]},
            {"source_text": "Polymer Granules", "display_box": [230, 720, 390, 744]},
            {"source_text": "32 bags / 48.520", "display_box": [440, 710, 555, 732]},
            {"source_text": "MT", "display_box": [605, 735, 638, 757]},
            {"source_text": "52 USD", "display_box": [695, 720, 785, 742]},
            {"source_text": "48520 KG", "display_box": [835, 720, 920, 742]},
            {"source_text": "Northport", "display_box": [958, 720, 1035, 742]},
            {"source_text": "2,460.640 USD", "display_box": [1065, 720, 1195, 742]},
        ]
        issues_wider = check_layout_completeness(
            _build_items_from_ocr_rows(src_wider_hdr, size),
            _build_items_from_ocr_rows(red_7col_wider, size),
            source_size=size,
            redrawn_size=size,
        )
        self.assertTrue(
            any(li.kind == "missing_table_column" and "原文 8 列" in li.summary and "译图仅 7 列" in li.summary for li in issues_wider),
            issues_wider,
        )

        # 对照：完整 8 列译图零误报
        red_8col_ok = [
            {"source_text": "序号", "display_box": [150, 660, 195, 684]},
            {"source_text": "品名", "display_box": [250, 660, 330, 684]},
            {"source_text": "数量", "display_box": [445, 660, 515, 684]},
            {"source_text": "单位", "display_box": [585, 660, 640, 684]},
            {"source_text": "单价", "display_box": [700, 660, 770, 684]},
            {"source_text": "重量", "display_box": [835, 660, 905, 684]},
            {"source_text": "原产地", "display_box": [955, 660, 1025, 684]},
            {"source_text": "合计", "display_box": [1095, 660, 1165, 684]},
            {"source_text": "1", "display_box": [168, 725, 180, 748]},
            {"source_text": "聚合颗粒 B 级", "display_box": [220, 725, 365, 748]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [430, 725, 540, 748]},
            {"source_text": "吨", "display_box": [602, 725, 626, 748]},
            {"source_text": "52 USD", "display_box": [702, 725, 770, 748]},
            {"source_text": "48520 KG", "display_box": [830, 725, 912, 748]},
            {"source_text": "北港", "display_box": [968, 725, 1015, 748]},
            {"source_text": "2,460.640 USD", "display_box": [1065, 725, 1195, 748]},
        ]
        self.assertEqual(
            check_layout_completeness(
                _build_items_from_ocr_rows(src_wm_occluded, size),
                _build_items_from_ocr_rows(red_8col_ok, size),
                source_size=size,
                redrawn_size=size,
            ),
            [],
        )

    def test_missing_table_bottom_total_and_below_table_summary_rows_flagged(self) -> None:
        """合成用例：表底合计行整行缺失、表下毛重行因 OCR 截断一位（48.52 vs 48.520）或被误印成「电话号码：48.520」均须报 missing_summary_row。"""
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        src_rows = [
            {"source_text": "No", "display_box": [120, 620, 155, 644]},
            {"source_text": "Description", "display_box": [220, 620, 340, 644]},
            {"source_text": "Quantity", "display_box": [430, 620, 515, 644]},
            {"source_text": "Weight", "display_box": [740, 620, 820, 644]},
            {"source_text": "Origin", "display_box": [880, 620, 955, 644]},
            {"source_text": "Total", "display_box": [1040, 620, 1110, 644]},
            {"source_text": "1", "display_box": [132, 680, 145, 704]},
            {"source_text": "Polymer Sheet", "display_box": [205, 680, 360, 704]},
            {"source_text": "48.520", "display_box": [445, 680, 510, 704]},
            {"source_text": "48520 KG", "display_box": [735, 680, 825, 704]},
            {"source_text": "Northport", "display_box": [875, 680, 960, 704]},
            {"source_text": "2,460.640 USD", "display_box": [1015, 680, 1165, 704]},
            # 表底合计行（距数据行 dy = 0.032，Total 标签被水印遮挡仅剩金额）
            {"source_text": "2,460.640 USD", "display_box": [1015, 738, 1165, 762]},
            # 表下汇总：第 1 行为总数量，第 2 行为毛重（OCR 截断为 48.52 且缺少标签文字）
            {"source_text": "Total Qty: 32 bags", "display_box": [880, 792, 1165, 818]},
            {"source_text": "48.52", "display_box": [920, 826, 1165, 852]},
        ]
        src_items = _build_items_from_ocr_rows(src_rows, size)

        # 译图 1：表底合计行整行缺失，且表下仅有「总数量：32 袋」无毛重行 -> 两条汇总缺失均须检出
        red_missing_both = [
            {"source_text": "序号", "display_box": [120, 620, 160, 644]},
            {"source_text": "品名", "display_box": [220, 620, 290, 644]},
            {"source_text": "数量", "display_box": [430, 620, 495, 644]},
            {"source_text": "重量", "display_box": [740, 620, 805, 644]},
            {"source_text": "产地", "display_box": [880, 620, 945, 644]},
            {"source_text": "合计", "display_box": [1040, 620, 1105, 644]},
            {"source_text": "1", "display_box": [132, 680, 145, 704]},
            {"source_text": "聚合板材", "display_box": [210, 680, 320, 704]},
            {"source_text": "48.520", "display_box": [445, 680, 510, 704]},
            {"source_text": "48520 KG", "display_box": [735, 680, 825, 704]},
            {"source_text": "北港", "display_box": [890, 680, 940, 704]},
            {"source_text": "2,460.640 USD", "display_box": [1015, 680, 1165, 704]},
            {"source_text": "总数量：32 袋", "display_box": [920, 792, 1165, 818]},
        ]
        issues_both = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_missing_both, size), source_size=size, redrawn_size=size
        )
        sum_both = [li for li in issues_both if li.kind == "missing_summary_row"]
        self.assertTrue(any("2,460.640" in li.summary for li in sum_both), issues_both)
        self.assertTrue(any("48.520" in li.summary for li in sum_both), issues_both)

        # 译图 2：表底合计存在，但表下毛重行错印成「电话号码：48.520」 -> 仍须检出缺失 48.520 汇总行
        red_wrong_phone_lbl = [
            *red_missing_both[:-1],
            {"source_text": "2,460.640 USD", "display_box": [1015, 738, 1165, 762]},
            {"source_text": "电话号码：48.520", "display_box": [900, 826, 1165, 852]},
        ]
        issues_phone = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_wrong_phone_lbl, size), source_size=size, redrawn_size=size
        )
        self.assertTrue(
            any(li.kind == "missing_summary_row" and "48.520" in li.summary for li in issues_phone),
            issues_phone,
        )

        # 对照：表底合计行 + 表下总数量/毛重齐全 -> 0 误报
        red_complete = [
            *red_missing_both,
            {"source_text": "2,460.640 USD", "display_box": [1015, 738, 1165, 762]},
            {"source_text": "毛重：48.520 吨", "display_box": [920, 826, 1165, 852]},
        ]
        self.assertEqual(
            check_layout_completeness(
                src_items, _build_items_from_ocr_rows(red_complete, size), source_size=size, redrawn_size=size
            ),
            [],
        )

    def test_missing_left_consignee_column_flagged_while_right_column_present(self) -> None:
        """合成用例：表上收件人双栏布局中左栏（总部+统一编号）整块留空而右栏健在时必报 missing_page_region；双栏齐全与 RTL 换边零误报。"""
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        src_rows = [
            {"source_text": "Invoice No: 88421009312", "display_box": [780, 220, 1140, 248]},
            {"source_text": "Export Invoice", "display_box": [540, 380, 760, 412]},
            # 左栏收件人信息（x=[160..390]）
            {"source_text": "HQ: East Bay", "display_box": [180, 465, 360, 492]},
            {"source_text": "National ID: 9104827361", "display_box": [160, 505, 420, 532]},
            # 右栏收件人信息（x=[660..1120]）
            {"source_text": "To: Meridian Plastics Ltd.", "display_box": [660, 465, 1100, 492]},
            {"source_text": "Civil ID: 2039485761", "display_box": [660, 505, 1020, 532]},
            {"source_text": "Tel: +971 501234567", "display_box": [660, 545, 990, 572]},
            # 表格表头位于 y=660
            {"source_text": "No", "display_box": [120, 660, 155, 684]},
            {"source_text": "Description", "display_box": [220, 660, 340, 684]},
            {"source_text": "Quantity", "display_box": [460, 660, 550, 684]},
            {"source_text": "Weight", "display_box": [740, 660, 820, 684]},
            {"source_text": "Total", "display_box": [1020, 660, 1100, 684]},
        ]
        src_items = _build_items_from_ocr_rows(src_rows, size)

        # 译图 1：左栏完全留空，右栏和表格完整
        red_no_left = [
            {"source_text": "发票编号：88421009312", "display_box": [780, 220, 1140, 248]},
            {"source_text": "出口发票", "display_box": [560, 380, 720, 412]},
            {"source_text": "致：子午线塑料有限公司", "display_box": [660, 465, 1100, 492]},
            {"source_text": "民事登记号：2039485761", "display_box": [660, 505, 1020, 532]},
            {"source_text": "电话：+971 501234567", "display_box": [660, 545, 990, 572]},
            {"source_text": "序号", "display_box": [120, 660, 160, 684]},
            {"source_text": "品名", "display_box": [220, 660, 290, 684]},
            {"source_text": "数量", "display_box": [460, 660, 530, 684]},
            {"source_text": "重量", "display_box": [740, 660, 810, 684]},
            {"source_text": "合计", "display_box": [1020, 660, 1090, 684]},
        ]
        issues = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_no_left, size), source_size=size, redrawn_size=size
        )
        self.assertTrue(
            any(li.kind == "missing_page_region" and "左栏" in li.summary for li in issues),
            issues,
        )

        # 对照 1：左栏齐全 -> 0 误报
        red_with_left = [
            *red_no_left[:2],
            {"source_text": "总部：东湾", "display_box": [180, 465, 340, 492]},
            {"source_text": "统一编号：9104827361", "display_box": [160, 505, 430, 532]},
            *red_no_left[2:],
        ]
        self.assertEqual(
            check_layout_completeness(
                src_items, _build_items_from_ocr_rows(red_with_left, size), source_size=size, redrawn_size=size
            ),
            [],
        )

        # 对照 2：RTL↔LTR 左右换边（编号 9104827361 移到右侧）-> 0 误报
        red_swapped_lr = [
            *red_no_left[:2],
            {"source_text": "致：子午线塑料有限公司", "display_box": [140, 465, 520, 492]},
            {"source_text": "民事登记号：2039485761", "display_box": [140, 505, 480, 532]},
            {"source_text": "电话：+971 501234567", "display_box": [140, 545, 460, 572]},
            {"source_text": "总部：东湾", "display_box": [760, 465, 940, 492]},
            {"source_text": "统一编号：9104827361", "display_box": [760, 505, 1060, 532]},
            *red_no_left[5:],
        ]
        self.assertEqual(
            check_layout_completeness(
                src_items, _build_items_from_ocr_rows(red_swapped_lr, size), source_size=size, redrawn_size=size
            ),
            [],
        )

    def test_page1_missing_or_duplicated_top_left_header_and_blank_bottom_fields_flagged(self) -> None:
        """合成用例：第 1 页左上抬头整块缺失或被重复副标题顶替、底部字段留空或原产地声明缺国名均须检出；正常完整页零误报。"""
        from core.formats.pdf.pdf_image_ocr_patch import check_layout_completeness

        size = (1400, 1800)
        src_p1 = [
            {"source_text": "NORDIC CREST TRADING CO.", "display_box": [95, 110, 560, 148]},
            {"source_text": "MANUFACTURERS MERCHANTS & CONTRACTORS", "display_box": [95, 162, 560, 190]},
            {"source_text": "CRESTMARK", "display_box": [1020, 130, 1260, 185]},
            {"source_text": "2026 / 12 / 10", "display_box": [160, 265, 340, 292]},
            {"source_text": "Invoice No: 88421009312", "display_box": [860, 265, 1240, 292]},
            {"source_text": "We certify that the goods are of origin", "display_box": [320, 1420, 960, 1455]},
            {"source_text": "Northport", "display_box": [840, 1462, 960, 1492]},
            {"source_text": "Member Name:", "display_box": [810, 1520, 960, 1548]},
            {"source_text": "Nordic Crest Trading LLC", "display_box": [660, 1554, 960, 1584]},
        ]
        src_items = _build_items_from_ocr_rows(src_p1, size)

        # 1) 左上角抬头整块缺失（右侧标志与下方发票号均在）
        red_no_tl = [
            {"source_text": "CRESTMARK", "display_box": [1020, 130, 1260, 185]},
            {"source_text": "2026 / 12 / 10", "display_box": [160, 265, 340, 292]},
            {"source_text": "发票编号：88421009312", "display_box": [860, 265, 1240, 292]},
            {"source_text": "兹证明本发票所列货物原产于北港。", "display_box": [320, 1420, 960, 1455]},
            {"source_text": "北港", "display_box": [880, 1462, 960, 1492]},
            {"source_text": "会员名称：", "display_box": [810, 1520, 960, 1548]},
            {"source_text": "北欧峰贸易有限公司", "display_box": [680, 1554, 960, 1584]},
        ]
        issues_no_tl = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_no_tl, size), source_size=size, redrawn_size=size
        )
        self.assertTrue(
            any(li.kind == "missing_page_region" and "左上" in li.summary for li in issues_no_tl),
            issues_no_tl,
        )

        # 2) 左上角公司名被重复副标题顶替
        red_dup_tl = [
            {"source_text": "制造商、商户及承包商", "display_box": [95, 110, 520, 148]},
            {"source_text": "制造商、商户及承包商", "display_box": [95, 162, 460, 190]},
            *red_no_tl,
        ]
        issues_dup_tl = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_dup_tl, size), source_size=size, redrawn_size=size
        )
        self.assertTrue(
            any(li.kind == "missing_page_region" and "重复印出" in li.summary for li in issues_dup_tl),
            issues_dup_tl,
        )

        # 3) 底部「会员名称：」留空 + 4) 底部「原产地为」缺国名
        red_ok_top = [
            {"source_text": "北欧峰贸易公司", "display_box": [95, 110, 440, 148]},
            {"source_text": "制造商、商户及承包商", "display_box": [95, 162, 460, 190]},
            *red_no_tl[:3],
        ]
        red_blank_member = [
            *red_ok_top,
            {"source_text": "兹证明本发票所列货物原产于北港。", "display_box": [320, 1420, 960, 1455]},
            {"source_text": "北港", "display_box": [880, 1462, 960, 1492]},
            {"source_text": "会员名称：", "display_box": [810, 1520, 960, 1548]},
        ]
        issues_blank = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_blank_member, size), source_size=size, redrawn_size=size
        )
        self.assertTrue(
            any(li.kind == "missing_page_region" and "会员名称" in li.summary for li in issues_blank),
            issues_blank,
        )

        red_missing_country = [
            *red_ok_top,
            {"source_text": "兹证明本发票所列货物原产地为", "display_box": [320, 1420, 840, 1455]},
            {"source_text": "会员名称：", "display_box": [810, 1500, 960, 1528]},
            {"source_text": "北欧峰贸易有限公司", "display_box": [680, 1532, 960, 1562]},
        ]
        issues_country = check_layout_completeness(
            src_items, _build_items_from_ocr_rows(red_missing_country, size), source_size=size, redrawn_size=size
        )
        self.assertTrue(
            any(li.kind == "missing_page_region" and "国名" in li.summary for li in issues_country),
            issues_country,
        )

        # 对照：抬头、原产地、会员名称与免检「签名：」均正常 -> 0 误报
        red_full_ok = [
            *red_ok_top,
            {"source_text": "签名：", "display_box": [120, 1250, 210, 1280]},
            *red_no_tl[3:],
        ]
        self.assertEqual(
            check_layout_completeness(
                src_items, _build_items_from_ocr_rows(red_full_ok, size), source_size=size, redrawn_size=size
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
