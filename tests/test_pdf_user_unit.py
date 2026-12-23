"""页面单位放大（/UserUnit）的 PDF 页：原位替换的译文写在原处，字号和页面大小不变。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

fitz = pytest.importorskip("fitz")

from core.formats.pdf.pdf_vector import find_cjk_font, translate_page_inplace  # noqa: E402
from core.formats.pdf.pdf_vector.user_unit import modernize_manifest, put_user_unit, take_user_unit, working_dpi  # noqa: E402
from core.formats.pdf.review_edit import pdf_rewrite  # noqa: E402

needs_font = pytest.mark.skipif(not find_cjk_font(), reason="no CJK font on this machine")
ZH = {"Plan de toiture": "屋面平面图", "Mur coupe feu 1 heure": "1小时防火墙"}


def _source(path: Path, unit: str | None, rotation: int = 0, size: float = 14,
            paper: tuple[int, int] = (595, 842)) -> Path:
    doc = fitz.open()
    page = doc.new_page(width=paper[0], height=paper[1])
    page.insert_text((60, 100), "Plan de toiture", fontsize=size)
    page.insert_text((60, 140), "Mur coupe feu 1 heure", fontsize=size)
    page.draw_rect(fitz.Rect(50, 80, 300, 160))
    page.set_rotation(rotation)
    if unit:
        doc.xref_set_key(page.xref, "UserUnit", unit)
    doc.save(path)
    return path


def _refer(path: Path, unit: str | None) -> None:
    """把 /UserUnit 写成引用；``unit`` 是 None 时引用的对象不存在。"""
    with fitz.open(path) as doc:
        number = doc.get_new_xref()
        if unit is not None:
            doc.update_object(number, unit)
        doc.xref_set_key(doc.page_xref(0), "UserUnit", f"{number} 0 R")
        doc.saveIncr()


def _translate(source: Path, work: Path, **options):
    result = translate_page_inplace(
        source, 0, work, translate=lambda texts, _prompt, **_extra: {t: ZH[t] for t in texts},
        source_lang="fr", target_lang="zh", **{"native_only": True, **options})
    assert result.ok, result
    return result


def _spans(pdf, scale: float = 1.0) -> list:
    """每段字的内容、起点和字号；``scale`` 把放大过的坐标换回页面单位。"""
    with fitz.open(pdf) as doc:
        return [(span["text"], *(round(v / scale, 1) for v in (*span["origin"], span["size"])))
                for block in doc[0].get_text("dict")["blocks"] for line in block.get("lines", []) for span in line["spans"]]


def _unit(pdf) -> str:
    with fitz.open(pdf) as doc:
        return doc.xref_get_key(doc.page_xref(0), "UserUnit")[1]


@needs_font
@pytest.mark.parametrize(("unit", "rotation"), [("2", 0), ("1.5", 0), ("2", 90)])
def test_the_translation_sits_where_it_does_on_an_ordinary_page(tmp_path, unit, rotation):
    plain = _translate(_source(tmp_path / "plain.pdf", None, rotation), tmp_path / "plain")
    scaled_source = _source(tmp_path / "scaled.pdf", unit, rotation)
    scaled = _translate(scaled_source, tmp_path / "scaled")

    assert (scaled.written, scaled.review) == (2, 0)
    for (text, *got), (want_text, *want) in zip(
            sorted(_spans(scaled.output_pdf, float(unit))), sorted(_spans(plain.output_pdf)), strict=True):
        assert text == want_text
        assert got == pytest.approx(want, abs=0.3)
    with fitz.open(scaled_source) as before, fitz.open(scaled.output_pdf) as after:
        assert after[0].rect == before[0].rect
    assert float(_unit(scaled.output_pdf)) == float(unit)


@pytest.mark.parametrize("unit", [
    None, "1", "/Bad", "(2)", "[2]", "true", "null", "0", "-2", "-0.5", "0.00001", "75001", "99999999999999999999"])
@pytest.mark.parametrize("by_reference", [False, True])
def test_pages_without_a_larger_unit_are_not_touched(tmp_path, unit, by_reference):
    path = _source(tmp_path / "page.pdf", None if by_reference else unit)
    if by_reference:
        _refer(path, unit)
    before = path.read_bytes()
    assert take_user_unit(path) == 1.0
    put_user_unit(path, 1.0)
    assert path.read_bytes() == before


def test_the_unit_can_be_a_reference(tmp_path):
    path = _source(tmp_path / "page.pdf", None)
    _refer(path, "2.5")
    assert take_user_unit(path) == 2.5
    assert _unit(path) == "null"


@needs_font
def test_picture_lettering_is_read_as_sharp_as_before(tmp_path):
    """识别画成线条的字、看图模型逐框读字，看到的都是放大后的页面。"""
    sizes, seen = [], []

    def reader(gray, _progress=None, **_packs):
        sizes.append(gray.size)
        return [{"origin": "ocr", "source_text": "Local technique", "display_box": [500, 2000, 900, 2050],
                 "display_rotation": 0, "words": None, "ocr_score": 0.99, "source_passes": ["ppocr"]}]

    def reread(rows, page_pdf, _work):
        seen.append((_unit(page_pdf), [row["display_box"] for row in rows if row["origin"] == "ocr"]))

    source = _source(tmp_path / "scaled.pdf", "2")
    with patch.dict(ZH, {"Local technique": "设备间"}):
        translate_page_inplace(source, 0, tmp_path / "work", source_lang="fr", target_lang="zh", ocr_reader=reader,
                               reread=reread, translate=lambda texts, _prompt, **_extra: {t: ZH[t] for t in texts})
    # 页面实际 1190×1684 pt，按 300 dpi 读
    assert sizes[0] == pytest.approx((1190 / 72 * 300, 1684 / 72 * 300), abs=2)
    ((unit, boxes),) = seen
    assert float(unit) == 2
    # 框按 200 dpi 的放大后页面
    assert boxes[0] == pytest.approx([v * 200 / 300 for v in (500, 2000, 900, 2050)], abs=1)


def _rewrite(source: Path, manifest: dict, work: Path) -> Path:
    """「更新译文」重画这一页：不重新读页面，也不调模型。"""
    ctx = SimpleNamespace(
        task_id="unit", work_dir=work, dirty_pages=[1], stop_requested=None, effective_edits={}, rows_by_key={},
        pending_edits={}, settled=frozenset(), replay={"target_lang": "zh"}, ledger_file={},
        replay_file={"source_path": str(source), "pages": {"1": {"source_page_index": 0, "output_page_index": 0}}})
    with patch.object(pdf_rewrite, "load_page_manifest", return_value=manifest):
        return pdf_rewrite._render_vector_route_pages(ctx, route=pdf_rewrite.ROUTE_INPLACE)[1].rendered_pdf


@needs_font
@pytest.mark.parametrize("recorded_by_old_version", [False, True])
def test_updating_the_translation_keeps_it_in_place(tmp_path, recorded_by_old_version):
    source = _source(tmp_path / "scaled.pdf", "2")
    result = _translate(source, tmp_path / "work")
    manifest = json.loads((tmp_path / "work" / "manifest.json").read_text(encoding="utf-8"))
    assert (manifest["user_unit"], manifest["dpi"]) == (2, 400)
    if recorded_by_old_version:  # 以前按放大后的页面、200 dpi 记
        del manifest["user_unit"]
        manifest["dpi"] = 200
        for row in manifest["rows"]:
            row["font_size_pt"] *= 2
    redrawn = _rewrite(source, manifest, tmp_path / "rewrite")
    assert _spans(redrawn) == _spans(result.output_pdf)
    assert float(_unit(redrawn)) == 2


@needs_font
@pytest.mark.parametrize("policy", ["write_translation", "keep_source"])
def test_small_type_on_a_much_larger_page_keeps_its_size(tmp_path, policy):
    """单位放大 10 倍、实际 8 pt 的字，在页面单位里只有 0.8：最小字号也按页面单位算。"""
    source = _source(tmp_path / "scaled.pdf", "10", size=0.8, paper=(200, 200))
    result = _translate(source, tmp_path / "work", overflow_policy=policy)
    assert (result.written, result.overflow_written) == (2, 0)
    manifest = json.loads((tmp_path / "work" / "manifest.json").read_text(encoding="utf-8"))
    for pdf in (result.output_pdf, _rewrite(source, manifest, tmp_path / "rewrite")):
        assert [size for *_rest, size in _spans(pdf)] == pytest.approx([8, 8], abs=0.5)


def test_a_page_metres_across_is_looked_at_less_sharply(tmp_path):
    path = _source(tmp_path / "page.pdf", None)
    assert working_dpi(path, 1.0, 200) == 200
    assert working_dpi(path, 2.0, 200) == 400
    dpi = working_dpi(path, 20.0, 200)
    assert 595 * 842 * (dpi / 72) ** 2 == pytest.approx(100e6)


def test_a_file_held_for_a_moment_does_not_cost_the_page(tmp_path):
    """Windows 上刚存好的文件可能正被杀毒软件占着。"""
    path = _source(tmp_path / "page.pdf", "2")
    real, calls = os.replace, []

    def busy_once(source, target):
        calls.append(target)
        if len(calls) == 1:
            raise PermissionError(13, "in use")
        real(source, target)

    with patch("os.replace", busy_once), patch("core.busy_files._is_windows", return_value=True):
        assert take_user_unit(path) == 2
    assert len(calls) == 2
    assert _unit(path) == "null"


def test_records_of_ordinary_pages_are_left_alone():
    manifest = {"dpi": 200, "rows": [{"font_size_pt": 14.0, "math_atoms": [1]}]}
    before = json.dumps(manifest)
    modernize_manifest(manifest, 1.0)
    assert json.dumps(manifest) == before
