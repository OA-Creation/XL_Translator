"""反馈 #43 复验两处修复的合成测试（开关 pdf_check_rotated_mixed、pdf_scan_mixed_page，批测第 9 批默认开）。

1. 段落重排检查（pdf_check_rotated_mixed）：
   - 正例：含高比例数字的竖排「阿文/英文+发票号/日期」窄条（35%–51% 数字），以及 BabelDOC 写回时
     把旋转行拆碎成逐字逆序断行的输出，均判「有段落没有翻译」；
   - 负例：已译成中文的竖排窄条、正常竖排页码（「Page 12 of 120」「- 12 -」）、表格竖排数字列与短单位列
     （「100 kg 200 mm 300 cm」「123.45 678.90」）、arXiv 页边编号、开关关闭时的旧判据，均不误报。
2. 混合扫描页（pdf_scan_mixed_page）：
   - 正例：整页/大面积底图（≥50%）内嵌大块扫描文档、顶层仅叠少量可见文字（≤400 字符、正文占比 <8%），
     判为 KIND_SCAN，无图像模型配合 pdf_scan_overlay_fallback 改走原位替换，且原位替换保留顶层可见文字不删；
   - 负例：纯色/纸纹底图文字页、花边证书底图页、渐变/照片封面页、简单柱状图、带大插图的正常多段正文页、
     开关关闭时，均保持 KIND_TEXT 不误判。
"""
from __future__ import annotations

import io
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from PIL import Image, ImageDraw, ImageFont

from core.internal_switches import (
    PDF_CHECK_ROTATED_MIXED,
    PDF_CHECK_ROTATED_UNTRANSLATED,
    PDF_SCAN_HIDDEN_TEXT,
    PDF_SCAN_MIXED_PAGE,
    PDF_SCAN_OVERLAY_FALLBACK,
    env_name,
    is_enabled,
)
from core.formats.pdf.pdf_babeldoc_check import (
    _ROTATED_MIN_LETTERS,
    _Line,
    _rotated_untranslated,
    _rotated_untranslated_mixed,
)
from core.formats.pdf.pdf_routes import (
    KIND_SCAN,
    KIND_TEXT,
    ROUTE_INPLACE,
    classify_page,
    classify_page_pdfium,
    exceeds_word_page,
    fallback_route,
    image_has_scanned_text,
    scan_overlay_page,
)

# ---------------------------------------------------------------------------
# 合成 PDF 工具（不依赖 PyMuPDF，pypdfium2 与 PyMuPDF 都能直接打开）
# ---------------------------------------------------------------------------


def _pdf_escape(text: str) -> bytes:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("latin-1", "replace")


def _make_pdf_with_image_and_text(
    path: Path,
    image: Image.Image,
    text_lines: list[tuple[float, float, str, float]],
    *,
    page_w: float = 595.0,
    page_h: float = 842.0,
    image_box: tuple[float, float, float, float] | None = None,
) -> Path:
    """生成带 1 张 JPEG 图片 + 顶层可见文字的最小合法 PDF 1.4（左下原点）。"""
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=90)
    jpg = buf.getvalue()
    iw, ih = image.size
    ix0, iy0, ix1, iy1 = image_box if image_box is not None else (0.0, 0.0, page_w, page_h)

    stream_parts = [f"q {ix1 - ix0:.2f} 0 0 {iy1 - iy0:.2f} {ix0:.2f} {iy0:.2f} cm /Im0 Do Q\n".encode("ascii")]
    for x, y, text, size in text_lines:
        stream_parts.append(
            f"BT /F1 {size:.1f} Tf 1 0 0 1 {x:.2f} {y:.2f} Tm (".encode("ascii")
            + _pdf_escape(text)
            + b") Tj ET\n"
        )
    content = b"".join(stream_parts)

    objs: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            f"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_w:.0f} {page_h:.0f}] "
            "/Resources << /Font << /F1 4 0 R >> /XObject << /Im0 5 0 R >> >> /Contents 6 0 R >>\nendobj\n"
        ).encode("ascii"),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Type /XObject /Subtype /Image /Width {iw} /Height {ih} "
            f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {len(jpg)} >>\nstream\n"
        ).encode("ascii")
        + jpg
        + b"\nendstream\nendobj\n",
        f"6 0 obj\n<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(bytes(out))
    return path


def _draw_embedded_invoice_bg(width: int = 800, height: int = 1120) -> Image.Image:
    """合成 #43 第 2 页式底图：左侧约 65% 嵌入扫描发票文字，其余留白放认证章与顶层文字。"""
    im = Image.new("RGB", (width, height), (250, 250, 250))
    draw = ImageDraw.Draw(im)
    font = ImageFont.load_default(20)
    draw.rectangle((30, 50, 540, 860), outline=(140, 140, 140), width=2)
    scan_lines = [
        "SAMPLE COMMERCIAL INVOICE NO. 100000001",
        "Date: 01/02/2025   Code: 100000000001",
        "From: Example Supply Co. North Sample Park",
        "To: Demo Manufacturing Ltd., Sample City, Exampleland",
        "Registration: 10001   Phone: +000 100000000",
        "No | Description | Qty | Unit | Price | Weight | Total",
        "1  | Standard Industrial Polymer Granules (Sample)",
        "10 Bags / 10.000 Tons  50.0000 EXD  Total 500.000 EXD",
        "Origin: Exampleland   Gross Weight: 10,000 KG",
        "Five Hundred Example Dollars and Zero Cents Only",
        "Authorized Signature and Sample Stamp Below",
        "P.O.Box 100 Sample City 10000 Exampleland Tel 1000000",
    ]
    for idx, line in enumerate(scan_lines):
        draw.text((48, 80 + idx * 60), line, font=font, fill=(28, 28, 28))
    return im


def _draw_certificate_border_bg(width: int = 600, height: int = 840) -> Image.Image:
    """合成花边证书底图：外缘有双线装饰框，中间无扫描文字。"""
    im = Image.new("RGB", (width, height), (252, 250, 245))
    draw = ImageDraw.Draw(im)
    draw.rectangle((14, 14, width - 14, height - 14), outline=(120, 90, 40), width=4)
    draw.rectangle((22, 22, width - 22, height - 22), outline=(160, 130, 80), width=2)
    draw.ellipse((260, 40, 340, 120), outline=(40, 80, 150), width=3)
    return im


def _draw_photo_cover_bg(width: int = 600, height: int = 840) -> Image.Image:
    """合成全出血渐变/照片封面底图。"""
    im = Image.linear_gradient("L").resize((width, height)).convert("RGB")
    draw = ImageDraw.Draw(im)
    for i, col in enumerate(((60, 90, 140), (110, 140, 180), (40, 60, 90), (180, 160, 120))):
        draw.rectangle((i * 150, 380 + i * 20, (i + 1) * 150, height), fill=col)
    return im


def _draw_bar_chart_bg(width: int = 600, height: int = 840) -> Image.Image:
    """合成白底简单柱状图插图。"""
    im = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    draw.line((80, 500, 520, 500), fill=(0, 0, 0), width=2)
    draw.line((80, 180, 80, 500), fill=(0, 0, 0), width=2)
    for i, bh in enumerate((120, 220, 180, 260, 150)):
        draw.rectangle((120 + i * 75, 500 - bh, 170 + i * 75, 500), fill=(70, 130, 180))
    return im


# ---------------------------------------------------------------------------
# 开关默认值
# ---------------------------------------------------------------------------


def test_new_switches_are_on_by_default(monkeypatch):
    monkeypatch.delenv(env_name(PDF_CHECK_ROTATED_MIXED), raising=False)
    monkeypatch.delenv(env_name(PDF_SCAN_MIXED_PAGE), raising=False)
    assert is_enabled(PDF_CHECK_ROTATED_MIXED)
    assert is_enabled(PDF_SCAN_MIXED_PAGE)
    monkeypatch.setenv(env_name(PDF_CHECK_ROTATED_MIXED), "0")
    monkeypatch.setenv(env_name(PDF_SCAN_MIXED_PAGE), "0")
    assert not is_enabled(PDF_CHECK_ROTATED_MIXED)
    assert not is_enabled(PDF_SCAN_MIXED_PAGE)


# ---------------------------------------------------------------------------
# 修复 1：pdf_check_rotated_mixed（高数字占比竖排行 + BabelDOC 碎行）
# ---------------------------------------------------------------------------

ARABIC_STRIP_1 = "رقم الفاتورة : 100000001 رقم التسجيل : 100 رقم المرجع : 100/25/01 "
ARABIC_STRIP_2 = "التاريخ : 01/02/2025 10:00:00 رقم الفاتورة : 10000000001"
ENGLISH_STRIP = "Invoice No: 100000001 Reg No: 100 Ref: 100/25/01"


def test_rotated_mixed_catches_arabic_invoice_strip_and_shattered_babeldoc_output():
    src = [_Line(ARABIC_STRIP_1, [(9.8, 54)], (459.8, 345.5, 469.7, 684.1), rotated=True)]
    # 模拟 BabelDOC 把竖排阿拉伯文拆碎成逐字/逆序断行
    shattered_chars = list(reversed([ch for ch in ARABIC_STRIP_1 if not ch.isspace()]))
    out_lines = [
        _Line(ch, [(9.8, 1)], (460.0, 349.0 + idx * 5.0, 469.0, 354.0 + idx * 5.0), rotated=True)
        for idx, ch in enumerate(shattered_chars)
    ]
    out_text = "\n".join(shattered_chars)

    # 旧判据（20% 数字阈值 + 整行子串）漏检
    old_kept, _ = _rotated_untranslated(src, out_text, "zh")
    assert old_kept == 0

    # 新判据命中（30 个阿拉伯字母原样留在旋转区）
    new_kept, sample = _rotated_untranslated_mixed(src, out_lines, out_text, "zh")
    assert new_kept >= _ROTATED_MIN_LETTERS
    assert new_kept == 30
    assert "100000001" in sample


def test_rotated_mixed_catches_presentation_forms_and_high_digit_strip():
    # 阿拉伯文呈现形式（U+FE70–U+FEFF）与基本形式互换，NFKC 归一化后仍能匹配
    pres_src = "\ufe8e\ufe97\ufeee\ufeae\ufe93 \ufe97\ufe9f\ufe8e\ufead\ufef3\ufe94 100000001 \u0645\u0635\u062f\u0642\u0629"
    base_out = "\u0627\u062a\u0648\u0631\u0629 \u062a\u062c\u0627\u0631\u064a\u0629 100000001 \u0645\u0635\u062f\u0642\u0629"
    src_pres = [_Line(pres_src, [(9.8, 32)], (460.0, 350.0, 470.0, 620.0), rotated=True)]
    out_base = [_Line(base_out, [(9.8, 32)], (460.0, 350.0, 470.0, 620.0), rotated=True)]
    kept_pres, _ = _rotated_untranslated_mixed(src_pres, out_base, base_out, "zh")
    assert kept_pres >= _ROTATED_MIN_LETTERS

    src_line2 = [_Line(ARABIC_STRIP_2, [(9.8, 49)], (478.0, 365.0, 489.0, 682.0), rotated=True)]
    kept2, _ = _rotated_untranslated_mixed(src_line2, src_line2, ARABIC_STRIP_2, "zh")
    assert kept2 >= _ROTATED_MIN_LETTERS

    src_en = [_Line(ENGLISH_STRIP, [(9.8, 41)], (40.0, 100.0, 52.0, 500.0), rotated=True)]
    kept_en, _ = _rotated_untranslated_mixed(src_en, src_en, ENGLISH_STRIP, "zh")
    assert kept_en >= _ROTATED_MIN_LETTERS


def test_rotated_mixed_passes_when_rotated_strip_is_translated_to_target():
    src = [_Line(ARABIC_STRIP_1, [(9.8, 54)], (459.8, 345.5, 469.7, 684.1), rotated=True)]
    translated = "发票号：100000001 注册号：100 参考号：100/25/01"
    # 正文其他位置保留英文网址，不应污染旋转区比对
    out_lines = [
        _Line(translated, [(9.8, 20)], (459.8, 345.5, 469.7, 684.1), rotated=True),
        _Line("verify.example.org", [(8.2, 18)], (478.0, 212.0, 552.0, 221.0), rotated=False),
    ]
    kept, _ = _rotated_untranslated_mixed(src, out_lines, f"{translated}\nverify.example.org", "zh")
    assert kept == 0


@pytest.mark.parametrize(
    "label,text",
    [
        ("arxiv_margin", "arXiv:2301.00001v1 [cs.CL] 1 Jan 2023"),
        ("vertical_page_num_slash", "Page 12 / 120"),
        ("vertical_page_num_of", "Page 12 of 120"),
        ("vertical_page_dash", "- 12 -"),
        ("table_pure_numbers", "123.45 678.90 2026-08-21 999.00"),
        ("table_short_units", "100 kg 200 mm 300 cm 400 ml 500 px"),
        ("table_heavy_digits_over_60pct", "1234567890 item 2345678901 item 3456789012 item"),
        ("table_alnum_codes", "A1 B2 C3 D4 E5 F6 G7 H8"),
    ],
)
def test_rotated_mixed_does_not_false_positive_on_page_numbers_or_table_columns(label, text):
    src = [_Line(text, [(9.0, len(text))], (40.0, 100.0, 52.0, 500.0), rotated=True)]
    kept, _ = _rotated_untranslated_mixed(src, src, text, "zh")
    assert kept < _ROTATED_MIN_LETTERS, f"{label} should not trigger (kept={kept})"


# ---------------------------------------------------------------------------
# 修复 2：pdf_scan_mixed_page（混合扫描页判定与负例防护）
# ---------------------------------------------------------------------------

SPARSE_ATTESTATION = [
    (160.0, 175.0, "This certifies that the goods listed on this invoice", 9.5),
    (160.0, 155.0, "Origin: Exampleland   Member: Example Supply Co.", 9.5),
    (460.0, 210.0, "verify.example.org", 8.0),
]

DENSE_PROSE = [
    (45.0, 760.0 - i * 26.0, "Lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor", 10.5)
    for i in range(16)
]


def test_image_has_scanned_text_separates_embedded_scan_from_non_scan_backgrounds():
    embedded = _draw_embedded_invoice_bg()
    assert image_has_scanned_text(embedded)
    # 若把扫描区域全部作为「可见文字框」掩码掉，剩余白底不再判为扫描图
    assert not image_has_scanned_text(embedded, [(0.0, 0.0, 0.75, 0.85)])
    assert not image_has_scanned_text(Image.new("RGB", (600, 840), (242, 238, 220)))
    assert not image_has_scanned_text(_draw_certificate_border_bg())
    assert not image_has_scanned_text(_draw_photo_cover_bg())
    assert not image_has_scanned_text(_draw_bar_chart_bg())


def test_mixed_scan_page_pdfium_positive_and_negative_cases(tmp_path, monkeypatch):
    import pypdfium2 as pdfium

    mixed_pdf = _make_pdf_with_image_and_text(
        tmp_path / "mixed_scan.pdf", _draw_embedded_invoice_bg(), SPARSE_ATTESTATION
    )
    solid_bg_pdf = _make_pdf_with_image_and_text(
        tmp_path / "solid_bg.pdf", Image.new("RGB", (600, 840), (242, 238, 220)), SPARSE_ATTESTATION
    )
    cert_pdf = _make_pdf_with_image_and_text(
        tmp_path / "cert_border.pdf", _draw_certificate_border_bg(), SPARSE_ATTESTATION
    )
    photo_pdf = _make_pdf_with_image_and_text(
        tmp_path / "photo_cover.pdf", _draw_photo_cover_bg(), SPARSE_ATTESTATION
    )
    chart_pdf = _make_pdf_with_image_and_text(
        tmp_path / "bar_chart.pdf", _draw_bar_chart_bg(), SPARSE_ATTESTATION
    )
    dense_prose_with_scan_pdf = _make_pdf_with_image_and_text(
        tmp_path / "dense_prose_with_fig.pdf", _draw_embedded_invoice_bg(), DENSE_PROSE
    )

    def _pdfium_kind(path: Path):
        doc = pdfium.PdfDocument(str(path))
        try:
            w, h = doc[0].get_size()
            return classify_page_pdfium(doc[0], 1, oversized=exceeds_word_page(w, h))
        finally:
            doc.close()

    # 开关关闭（=0）：保持旧行为（KIND_TEXT）
    with mock.patch.dict(os.environ, {env_name(PDF_SCAN_MIXED_PAGE): "0"}):
        assert _pdfium_kind(mixed_pdf).kind == KIND_TEXT

    # 默认开启：混合扫描页判 KIND_SCAN 并配合默认开启的 pdf_scan_overlay_fallback 走原位替换
    monkeypatch.delenv(env_name(PDF_SCAN_MIXED_PAGE), raising=False)
    monkeypatch.delenv(env_name(PDF_SCAN_OVERLAY_FALLBACK), raising=False)
    pk = _pdfium_kind(mixed_pdf)
    assert pk.kind == KIND_SCAN
    assert scan_overlay_page(pk)
    assert fallback_route(oversized=False, image_available=False, scan_overlay=True) == ROUTE_INPLACE

    # 各类负例仍为 KIND_TEXT，不误判
    for label, sample in (
        ("solid_bg", solid_bg_pdf),
        ("cert_border", cert_pdf),
        ("photo_cover", photo_pdf),
        ("bar_chart", chart_pdf),
        ("dense_prose_with_fig", dense_prose_with_scan_pdf),
    ):
        assert _pdfium_kind(sample).kind == KIND_TEXT, f"{label} should stay KIND_TEXT"


def test_classify_page_fitz_path_with_mock_page_respects_mixed_scan_switch(monkeypatch):
    """不依赖本机安装 PyMuPDF，直接覆盖 classify_page 的混合扫描页分支。"""
    im = _draw_embedded_invoice_bg(420, 594)
    samples = im.tobytes()

    class _FakeRect:
        x0, y0, x1, y1 = 0.0, 0.0, 595.0, 842.0
        width, height = 595.0, 842.0

        def __abs__(self):
            return self.width * self.height

    class _FakePage:
        rect = _FakeRect()

        def get_text(self, mode="text"):
            if mode == "words":
                return [(0, 0, 10, 10, w) for w in "This certifies that the goods listed on this invoice".split()]
            if mode == "dict":
                return {
                    "blocks": [{
                        "lines": [{
                            "bbox": (160.0, 650.0, 420.0, 662.0),
                            "dir": (1.0, 0.0),
                            "spans": [{"text": "This certifies that the goods listed on this invoice", "size": 9.5}],
                        }]
                    }]
                }
            return "This certifies that the goods listed on this invoice"

        def get_drawings(self):
            return []

        def get_images(self, full=False):
            return [(1,)]

        def get_image_info(self):
            return [{"bbox": (0.0, 0.0, 595.0, 842.0)}]

        def get_pixmap(self, matrix=None, alpha=False):
            return SimpleNamespace(width=im.width, height=im.height, samples=samples)

    fake_vis = SimpleNamespace(
        visible=120,
        hidden=0,
        covered=0,
        unmapped=0,
        spans=[(False, (160.0, 650.0, 420.0, 662.0), 120)],
    )
    fake_fitz = SimpleNamespace(Matrix=lambda sx, sy: (sx, sy))
    fake_hidden_mod = SimpleNamespace(
        largest_image_area=lambda _p: 595.0 * 842.0,
        searchable_scan=lambda *_a, **_k: False,
        text_visibility=lambda _p, check_cover=False: fake_vis,
        drop_hidden_text=lambda *_a, **_k: 0,
    )
    fake_classify_mod = SimpleNamespace(
        assess_text_layer_health=lambda *_a, **_k: SimpleNamespace(is_garbled=False, reason=""),
    )
    with (
        mock.patch.dict(
            "sys.modules",
            {
                "core.formats.pdf.pdf_vector": SimpleNamespace(),
                "core.formats.pdf.pdf_vector.hidden_text": fake_hidden_mod,
                "core.formats.pdf.pdf_vector.classify": fake_classify_mod,
            },
        ),
        mock.patch("core.formats.pdf.pdf_component.require_fitz", return_value=fake_fitz),
        mock.patch("core.formats.pdf.pdf_routes._lines_over_big_image", return_value=0),
    ):
        with mock.patch.dict(os.environ, {env_name(PDF_SCAN_MIXED_PAGE): "0"}):
            assert classify_page(_FakePage(), 2, oversized=False).kind == KIND_TEXT
        monkeypatch.delenv(env_name(PDF_SCAN_MIXED_PAGE), raising=False)
        assert classify_page(_FakePage(), 2, oversized=False).kind == KIND_SCAN


def test_drop_text_layer_keeps_visible_text_when_mixed_page_switch_is_on(monkeypatch):
    """混合扫描页走原位盖字时，即使 pdf_scan_hidden_text 关着也不应整页删掉顶层可见文字。"""
    import importlib
    import sys

    fake_page = mock.MagicMock()
    fake_page.get_text.return_value = "Visible attestation text"
    called_drop_hidden = []

    def _fake_drop_hidden(page, *, check_cover=False):
        called_drop_hidden.append((page, check_cover))
        return 0

    if "core.formats.pdf.pdf_vector.runner" in sys.modules:
        runner_mod = importlib.import_module("core.formats.pdf.pdf_vector.runner")
        monkeypatch.delenv(env_name(PDF_SCAN_MIXED_PAGE), raising=False)
        with (
            mock.patch.object(runner_mod, "drop_hidden_text", side_effect=_fake_drop_hidden),
            mock.patch.dict(
                os.environ,
                {env_name(PDF_SCAN_HIDDEN_TEXT): "0"},
            ),
        ):
            runner_mod._drop_text_layer(fake_page)
        assert called_drop_hidden == [(fake_page, True)]
        fake_page.add_redact_annot.assert_not_called()
    else:
        # 无 PyMuPDF 时用源码验证分支逻辑
        src = Path("core/formats/pdf/pdf_vector/runner.py").read_text(encoding="utf-8")
        assert "is_enabled(PDF_SCAN_HIDDEN_TEXT) or is_enabled(PDF_SCAN_MIXED_PAGE)" in src


# ---------------------------------------------------------------------------
# PyMuPDF 端到端集成测试（CI 装有 PyMuPDF 时自动执行）
# ---------------------------------------------------------------------------


def test_fitz_end_to_end_check_pages_rotated_mixed(tmp_path, monkeypatch):
    fitz = pytest.importorskip("fitz")
    from core.formats.pdf.pdf_babeldoc_check import REASON_UNTRANSLATED, check_pages

    src_pdf = tmp_path / "src.pdf"
    out_shattered = tmp_path / "out_shattered.pdf"
    out_translated = tmp_path / "out_translated.pdf"

    def _build(path: Path, body: str, side_pieces: list[tuple[float, str]]):
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        cjk_body = any("\u4e00" <= c <= "\u9fff" for c in body)
        page.insert_text((72, 100), body, fontsize=10, fontname="china-s" if cjk_body else "helv")
        for y, text in side_pieces:
            cjk = any("\u4e00" <= c <= "\u9fff" for c in text)
            page.insert_text((460, y), text, fontsize=10, fontname="china-s" if cjk else "helv", rotate=90)
        doc.save(path)
        doc.close()

    _build(src_pdf, "Payment due within thirty days.", [(650, ENGLISH_STRIP)])
    # BabelDOC 碎行：把旋转行拆成多截逆序写出
    chunks = ["100/25/01", "Ref:", "100", "No:", "Reg", "100000001", "No:", "Invoice"]
    _build(out_shattered, "应在三十天内付款。", [(660 - i * 32, chunk) for i, chunk in enumerate(chunks)])
    _build(out_translated, "应在三十天内付款。", [(650, "发票号：100000001 注册号：100 参考号：100/25/01")])

    monkeypatch.delenv(env_name(PDF_CHECK_ROTATED_UNTRANSLATED), raising=False)
    monkeypatch.setenv(env_name(PDF_CHECK_ROTATED_MIXED), "0")
    old_v = check_pages(src_pdf, out_shattered, [1], target_lang="zh")[1]
    assert REASON_UNTRANSLATED not in old_v.reasons

    monkeypatch.delenv(env_name(PDF_CHECK_ROTATED_MIXED), raising=False)
    new_v = check_pages(src_pdf, out_shattered, [1], target_lang="zh")[1]
    assert REASON_UNTRANSLATED in new_v.reasons

    ok_v = check_pages(src_pdf, out_translated, [1], target_lang="zh")[1]
    assert REASON_UNTRANSLATED not in ok_v.reasons


def test_fitz_and_pdfium_agree_on_mixed_scan_and_non_scan_pages(tmp_path, monkeypatch):
    fitz = pytest.importorskip("fitz")
    import pypdfium2 as pdfium

    mixed_pdf = _make_pdf_with_image_and_text(
        tmp_path / "mixed.pdf", _draw_embedded_invoice_bg(), SPARSE_ATTESTATION
    )
    cert_pdf = _make_pdf_with_image_and_text(
        tmp_path / "cert.pdf", _draw_certificate_border_bg(), SPARSE_ATTESTATION
    )

    monkeypatch.delenv(env_name(PDF_SCAN_MIXED_PAGE), raising=False)
    for path, expected in ((mixed_pdf, KIND_SCAN), (cert_pdf, KIND_TEXT)):
        with fitz.open(path) as doc:
            fitz_kind = classify_page(doc[0], 1, oversized=False).kind
        pdf = pdfium.PdfDocument(str(path))
        try:
            pdfium_kind = classify_page_pdfium(pdf[0], 1, oversized=False).kind
        finally:
            pdf.close()
        assert fitz_kind == expected
        assert pdfium_kind == expected
