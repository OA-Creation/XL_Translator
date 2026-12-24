"""图像页的翻译清单：数字写法不同、逐个相等的译文放行，别的照旧挡住（样本全是自编的）。"""

from __future__ import annotations

import unittest
from collections.abc import Sequence

from core.formats.pdf.pdf_number_forms import same_number_check
from core.formats.pdf.pdf_page_text_list import translate_rows
from core.formats.pdf.pdf_vector.classify import classify_and_translate

COMMA_PAGE = ["31,64", "0,55"]


def _rows(sources: Sequence[str]) -> list[dict]:
    return [{"source_text": text, "origin": "native", "display_box": [40, 40 + 30 * i, 500, 60 + 30 * i],
             "display_rotation": 0} for i, text in enumerate(sources)]


def _list(source: str, target: str, page: Sequence[str] = (), target_lang: str = "zh") -> dict[str, str]:
    rows = _rows([source, *page])

    def translate(texts: list[str], _prompt: str = "", **_options: object) -> dict[str, str]:
        return {text: text if text in page else target for text in texts}

    source_lang = "zh" if target_lang != "zh" else "fr"
    return dict(translate_rows(rows, translate=translate, profile=None, source_lang=source_lang, target_lang=target_lang))


class SameValueListTests(unittest.TestCase):
    def test_correct_rows_reach_the_list_as_written(self) -> None:
        for source, target, page in (
            ("Le coût des travaux est de 58 000 000 DH.", "工程造价为5800万迪拉姆。", ()),
            ("La longueur totale du réseau est de 7 201 m.", "管网总长度为7201米。", ()),
            ("Le volume total des déblais est de 10 713 m3.", "挖方总量为10,713立方米。", ()),
            ("La longueur du collecteur est de 31,64 m.", "干管长度为31.64米。", ()),
            ("La cote du radier est de 129,071 m environ.", "底板标高约为129,071米。", COMMA_PAGE),
            ("La cote du radier est de 129,071 m environ.", "底板标高约为129.071米。", COMMA_PAGE),
            ("La capacité est de 12,500 unités par jour.", "每天的能力为12,500个。", ()),
            ("La cote du radier est de -12,50 m.", "底板标高为-12.50米。", ()),
            ("Le débit moyen est de 1 250 m3/h.", "平均流量为1250立方米/小时。", ()),
            ("La pente est de 0,85 % sur 1 200 m.", "坡度为0.85%，长1200米。", ()),
            ("Voir le plan A-12, cote 31,64 m.", "见图A-12，标高31.64米。", ()),
            ("La perméabilité est de 10⁻³ m/s sur 1 200 m.", "渗透系数为10⁻³ m/s，长度1200 m。", ()),
        ):
            with self.subTest(target=target):
                self.assertEqual(_list(source, target, page).get(source), target)

    def test_wrong_rows_stay_out(self) -> None:
        for source, target, page in (
            ("Le coût des travaux est de 58 000 000 DH.", "工程造价为5300万迪拉姆。", ()),
            ("Le coût des travaux est de 58 000 000 DH.", "3号工程造价为5800万迪拉姆。", ()),
            ("Une conduite de 7 201 m est à poser.", "需敷设一条7201米、直径1200的管道。", ()),
            ("La longueur totale du réseau est de 7 201 m.", "管网总长度为7201公里。", ()),
            ("La surface totale des bassins est de 1 120 m2.", "水池总面积为1120立方米。", ()),
            ("La capacité est de 12,500 unités par jour.", "每天的能力为12.5个。", ()),
            ("La cote du radier est de 129,071 m environ.", "底板标高约为129071米。", COMMA_PAGE),
            ("L'épaisseur de la couche est de 0,125 m.", "该层厚度为125米。", ()),
            ("La cote du radier est de 129,071 m environ.", "底板标高约为129071米。", ()),
            ("La longueur totale est de 1234,567 m.", "总长度为1234567米。", COMMA_PAGE),
            ("La longueur totale est de 1.200 m.", "总长度为1.2米。", ()),
            ("Le volume annuel traité est de 10⁶ m³.", "年处理总量为106立方米。", ()),
            ("La pente est > 0,5 % sur 7 201 m.", "坡度为0.5%，长度7201米。", ()),
            ("La pente (voir plan) est de 7 201 m.", "坡度（见图为7201米。", ()),
            ("Le coût est de 2,5 millions de DH.", "造价为2.5迪拉姆。", COMMA_PAGE),
            ("Le coût est de 1 500 millions de DH.", "造价为1500迪拉姆。", ()),
            ("Le coût des études est de 5 800 DH.", "研究费用为5800千迪拉姆。", ()),
            ("La cote du radier est de -12,50 m.", "底板标高为12.50米。", ()),
            ("La cote du radier est de −12,50 m.", "底板标高为12.50米。", ()),
            ("Le débit moyen est de 1 250 m3/h.", "平均流量为1250立方米/日。", ()),
            ("Le lot 1 mesure 31,64 m et le lot 2 mesure 12,50 m.", "1标段长12.50米，2标段长31.64米。", ()),
            ("Lot 1 : 58 000 000 DH, lot 2 : 47 000 000 DH.", "1标段4700万迪拉姆，2标段5800万迪拉姆。", ()),
            ("Voir le plan A-12, cote 31,64 m.", "见图B-12，标高31.64米。", ()),
            ("Voir les lots 3,4 et 5 du marché.", "见合同第3.4和5标段。", ()),
        ):
            with self.subTest(target=target):
                self.assertNotIn(source, _list(source, target, page))

    def test_wrong_language_is_still_checked(self) -> None:
        source = "工程总造价为5800万元，由业主支付全部费用。"
        target = "The total cost of the works is 58,000,000 yuan and it is paid by the owner of the works."
        self.assertNotIn(source, _list(source, target, target_lang="fr"))

    def test_other_routes_still_compare_the_written_form(self) -> None:
        source = "Le coût des travaux est de 58 000 000 DH."
        rows = _rows([source])
        classify_and_translate(rows, translate=lambda texts, _prompt="", **_o: {t: "工程造价为5800万迪拉姆。" for t in texts})
        self.assertEqual(rows[0]["decision"], "review")

    def test_a_number_beside_letters_counts(self) -> None:
        same = same_number_check([])
        self.assertFalse(same("Bâtiment nº2", "3号楼"))
        self.assertTrue(same("Bâtiment nº2", "2号楼"))
        self.assertTrue(same("Le 6 mars 2031, 7 201 m", "2031年3月6日，7201米"))
        self.assertTrue(same("Une longueur de 7 201 m au 06/03/2031", "截至2031年3月6日，长度7201米"))
        self.assertFalse(same("Le 6 mars 2031, 7 201 m", "2031年6月3日，7201米"))
        self.assertFalse(same("Une pente de 0,85 %", "坡度0.85‰"))
        for source, target in (
            ("Le collecteur A mesure 2 000 m et le collecteur B 5 800 m.", "干管A长5800米，干管B长2000米。"),
            ("Le coût est de 1 500 MDH.", "造价为1500迪拉姆。"),
            ("Le coût est de 1 500 kDH.", "造价为1500迪拉姆。"),
            ("Débit moyen 1 250 m3/h, débit total 30 000 m3/j.", "平均流量1250立方米/日，总流量30000立方米/小时。"),
            ("Pente de 5 ‰ sur 1 200 m et de 2 % sur 1 500 m.", "坡度5%，长1200米；坡度2‰，长1500米。"),
            ("Le débit est de 5 800 m3 par heure.", "流量为每天5800立方米。"),
            ("Le bâtiment 12A mesure 1 250 m.", "12B号楼长1250米。"),
            ("Le regard A-12 est à 1 250 m et le regard B-12 à 3 400 m.", "B-12检查井位于1250米，A-12检查井位于3400米。"),
            ("Du 3 mars 2031 au 5 avril 2032, 7 201 m posés.", "2032年4月5日至2031年3月3日，铺设7201米。"),
            ("De 2006 à 2010, 58 000 habitants", "2010年至2006年，58,000人"),
        ):
            with self.subTest(target=target):
                self.assertFalse(same(source, target))
        comma = same_number_check(COMMA_PAGE)
        self.assertFalse(comma("Voir les lots 3,4 et 5, soit 7 201 m.", "见第3.4和5标段，共7201米。"))
        for source, target in (
            ("Voir les plans 1201,1202 et 1203.", "见图1201.1202和1203。"),
            ("Voir les plans 1201,202 et 203.", "见图1201.202和203。"),
            ("Des conduites de 100,200 et 300 mm sont posées.", "敷设100.200和300毫米的管道。"),
            ("Voir les lots 3,4 et le lot 5.", "见第3.4标段和第5标段。"),
            ("Voir les plans 1201,1202", "见图1201.1202"),
            ("Voir les lots 3,4", "见第3.4标段"),
            ("Dans les lots 3,4 l'entreprise pose 7 201 m.", "在第3.4标段，承包商铺设7201米。"),
            ("Voir les plans 101,102,103.", "见图101102103。"),
            ("Le volume est de 1.234,567 m3.", "体积为1.234567立方米。"),
            ("Voir les sections 1.5,200 et 300.", "见断面1.5200和300。"),
            ("造价为2万5000元。", "Le coût est de 200 005 000 yuans."),
            ("Le coût est de 200 005 000 DH.", "造价为2万5000迪拉姆。"),
            ("Le coût est de 2,5 Md€.", "造价为2.5欧元。"),
            ("Le coût est de 1 500 Mds DH.", "造价为1500迪拉姆。"),
        ):
            with self.subTest(target=target):
                self.assertFalse(comma(source, target))
                self.assertFalse(same(source, target))
        self.assertTrue(comma("Voir les plans 1201,1202, soit 7 201 m.", "见图1201,1202，共7201米。"))
        self.assertTrue(comma("31,64", "31.64"))
        self.assertTrue(comma("4 601 706,00", "4,601,706.00"))
        self.assertTrue(comma("Des profondeurs de 3,4 m et 5 m sur 7 201 m.", "深度3.4米和5米，共7201米。"))
        self.assertTrue(same("Le débit est de 5 800 m3 par heure.", "流量为每小时5800立方米。"))
        self.assertTrue(same("58 000 habitants en 2006", "2006年有58,000人"))
        self.assertTrue(same("Du 3 mars 2031 au 5 avril 2032, 7 201 m posés.", "2031年3月3日至2032年4月5日，铺设7201米。"))


if __name__ == "__main__":
    unittest.main()
