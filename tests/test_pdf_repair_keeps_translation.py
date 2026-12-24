"""Repairing one wrong number by copying from the source page must not put source wording over the translation.
All texts are made up."""
import io

import pytest
from PIL import Image

from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_image_ocr_patch import replace_mismatched_regions_by_ocr

SIZE = (1200, 1600)


def repair_page(tmp_path, rows, target_lang="zh"):
    """``rows``: source text, drawn text, right translation. The source page is dark there, the drawing is grey."""
    def box(text, at, per_letter):
        return (100, 300 + 200 * at, 100 + per_letter * len(text), 340 + 200 * at)

    lines = {20: [(row[0], box(row[0], at, 18)) for at, row in enumerate(rows)],
             160: [(row[1], box(row[1], at, 24)) for at, row in enumerate(rows)]}
    for name, (shade, texts) in zip(("source", "drawn"), lines.items(), strict=True):
        page = Image.new("RGB", SIZE, "white")
        for _text, place in texts:
            page.paste((shade, shade, shade), place)
        page.save(tmp_path / f"{name}.png")

    def darkest(page, at):
        y = round((320 + 200 * at) * page.size[1] / SIZE[1])
        return page.convert("L").crop((0, y, page.size[0], y + 1)).getextrema()[0]

    def read(gray, _progress=None, **_kwargs):
        sx, sy = gray.size[0] / SIZE[0], gray.size[1] / SIZE[1]
        found = [lines[20 if darkest(gray, at) < 90 else 160][at] for at in range(len(rows))]
        return [{"source_text": text, "display_box": [x0 * sx, y0 * sy, x1 * sx, y1 * sy]} for text, (x0, y0, x1, y1) in found]

    context = PageTextCheckContext(source_texts=[row[0] for row in rows], approved_targets=[],
                                   translation_pairs=[(row[0], row[2]) for row in rows], has_ocr_source=True)
    result = replace_mismatched_regions_by_ocr(tmp_path / "source.png", tmp_path / "drawn.png", tmp_path / "out.png",
                                               ocr_reader=read, check_ctx=context, target_lang=target_lang)
    with Image.open(io.BytesIO((tmp_path / "out.png").read_bytes())) as page:
        return result, [darkest(page, at) < 90 for at in range(len(rows))]


def repair(tmp_path, source, drawn, target_lang="zh"):
    result, [pasted] = repair_page(tmp_path, [(source, drawn, drawn.replace("47586", "47526"))], target_lang)
    return result, pasted


def marks(result):
    return sorted((spot.source_value, spot.printed_value, round((spot.box_px[1] - 300) / 200)) for spot in result.review_spots)


@pytest.mark.parametrize(("source", "drawn", "target_lang"), [
    ("Le bassin mesure 47526 mm de large", "水池宽47586毫米", "zh"),
    ("The basin is 47526 mm wide", "Le bassin mesure 47586 mm de large", "fr"),
    ("水池宽47526毫米", "Le bassin mesure 47586 mm de large", "fr"),
    ("عرض الحوض 47526 مم", "水池宽47586毫米", "zh"),
    ("Ширина бассейна 47526 мм", "水池宽47586毫米", "zh"),
    ("宽47526毫米", "Largeur 47586 mm", "fr"),
    ("Valmorel Industries a livré 47526 kg", "Valmorel Industries 已交付47586公斤", "zh"),   # the name is the same, the rest is not
    ("Distance totale 47526 m", "Total distance 47586 m", "en"),
    ("47526 à 48210 mm", "47586至48210毫米", "zh"),
    ("47526年5月12日", "12 mai 47586", "fr"),
    ("水池的总宽度47526", "Largeur 47586", "fr"),
    ("סך הכול 47526", "合计47586", "zh"),
    ("สระน้ำมีความกว้าง47526มิลลิเมตร", "水池宽47586毫米", "zh"),
    ("Lebassinmesure47526mmdelarge", "水池宽47586毫米", "zh"),
    ("データセンターのサーバーは47526", "数据中心服务器47586", "zh"),
    ("47526 à 48210 mm", "47586至48210 mm", "zh"),
    ("47526-mai-2024", "2024年5月47586", "zh"),
    ("47526 mai 2024", "2024年5月47586", "zh"),
])
def test_a_sentence_is_not_copied_over_its_translation(tmp_path, source, drawn, target_lang):
    result, pasted = repair(tmp_path, source, drawn, target_lang)
    assert not pasted
    assert [(spot.source_value, spot.printed_value, spot.severity) for spot in result.review_spots] == [("47526", "47586", "error")]


@pytest.mark.parametrize(("source", "drawn"), [
    ("47526", "47586"),
    ("47526 mm", "47586 mm"),
    ("47526 millimètres", "47586毫米"),
    ("47526 كجم", "47586 公斤"),
    ("47526 كيلومتر", "47586公里"),
    ("الوزن : 47526 طن", "重量：47586吨"),
    ("47526 метров", "47586米"),
    ("47526 metros", "47586米"),
    ("47526 heures", "47586小时"),
    ("47526 キログラム", "47586公斤"),
    ("47526 미터", "47586米"),
    ("47526 USD/t", "47586美元/吨"),
    ("47526 KGS", "47586公斤"),
    ("USD 47526", "47586美元"),
    ("47526 m³/j", "47586立方米/天"),
    ("47526 د.إ", "47586迪拉姆"),
    ("47526 м2", "47586平方米"),
    ("47526 kg/m2", "47586公斤/平方米"),
    ("REF-2041/B 47526", "REF-2041/B 47586"),
    ("47526 บาท", "47586泰铢"),
    ("47526 मीटर", "47586米"),
    ("47526 : رقم الفاتورة", "发票编号：47586"),
    ("Total : 47526 درهم", "合计：47586迪拉姆"),
    ("Valmorel Industries 47526 kg", "Valmorel Industries 47586公斤"),
    ("Longueur : 47526 mm", "长度：47586毫米"),   # only the value is copied
    ("47526 m³", "47586立方米"),
    ("REF BELVA 47526", "REF BELVA 47586"),
    ("Valmorel 47526", "Valmorel 47586"),
])
def test_numbers_units_codes_and_names_are_still_repaired(tmp_path, source, drawn):
    result, pasted = repair(tmp_path, source, drawn)
    assert pasted
    assert result.recheck_passed


def test_a_kept_wrong_number_is_marked_although_both_numbers_stand_elsewhere(tmp_path):
    result, pasted = repair_page(tmp_path, [
        ("Le bassin mesure 47526 mm de large", "水池宽47586毫米", "水池宽47526毫米"),
        ("Le canal mesure 47526 mm de long", "水渠长47526毫米", "水渠长47526毫米"),
        ("La digue mesure 47586 mm de haut", "堤坝高47586毫米", "堤坝高47586毫米"),
    ])
    assert not any(pasted)
    # No repair is planned here: both numbers are on the page. Counting them finds the place.
    assert marks(result) == [("47526 mm", "（缺失）", 0), ("（原文无此多余重复）", "47586", 0)]


def test_the_same_wrong_number_in_two_sentences_gives_two_marks(tmp_path):
    result, pasted = repair_page(tmp_path, [
        ("Le bassin mesure 47526 mm de large", "水池宽47586毫米", "水池宽47526毫米"),
        ("Le canal mesure 47526 mm de long", "水渠长47586毫米", "水渠长47526毫米"),
    ])
    assert not any(pasted)
    assert marks(result)[0] == ("47526", "47586", 0)
    assert [mark[2] for mark in marks(result)] == [0, 1, 1]
    assert {mark[:2] for mark in marks(result)[1:]} == {("47526 mm", "（缺失）"), ("（原文无此数字或被遮挡）", "47586")}


def test_a_kept_wrong_unit_is_marked_with_both_values(tmp_path):
    rows = [("Le camion transporte 47526 kg de sable", "卡车运输47526吨沙子", "卡车运输47526公斤沙子")]
    result, pasted = repair_page(tmp_path, rows)
    assert not any(pasted)
    assert marks(result) == [(rows[0][0], rows[0][1], 0)]
