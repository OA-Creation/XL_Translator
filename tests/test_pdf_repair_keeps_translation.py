"""Repairing one wrong number by copying from the source page must not put source wording over the translation.
All texts are made up."""
import io

import pytest
from PIL import Image

from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_image_ocr_patch import replace_mismatched_regions_by_ocr

SIZE = (1200, 1600)


def repair(tmp_path, source, drawn, target_lang="zh"):
    """``source`` and ``drawn``: one text each. The source page is dark there, the drawing is grey."""
    boxes = {20: (100, 300, 100 + 18 * len(source), 340), 160: (100, 300, 100 + 24 * len(drawn), 340)}
    for name, (shade, box) in zip(("source", "drawn"), boxes.items(), strict=True):
        page = Image.new("RGB", SIZE, "white")
        page.paste((shade, shade, shade), box)
        page.save(tmp_path / f"{name}.png")

    def read(gray, _progress=None, **_kwargs):
        sx, sy = gray.size[0] / SIZE[0], gray.size[1] / SIZE[1]
        shade = gray.crop((0, round(320 * sy), gray.size[0], round(320 * sy) + 1)).getextrema()[0]
        box = boxes[20 if shade < 90 else 160]
        return [{"source_text": source if shade < 90 else drawn,
                 "display_box": [box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy]}]

    target = drawn.replace("47586", "47526")
    context = PageTextCheckContext(source_texts=[source], approved_targets=[], translation_pairs=[(source, target)], has_ocr_source=True)
    result = replace_mismatched_regions_by_ocr(tmp_path / "source.png", tmp_path / "drawn.png", tmp_path / "out.png",
                                               ocr_reader=read, check_ctx=context, target_lang=target_lang)
    with Image.open(io.BytesIO((tmp_path / "out.png").read_bytes())) as page:
        pasted = page.convert("L").crop((0, 320, SIZE[0], 321)).getextrema()[0] < 90
    return result, pasted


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
