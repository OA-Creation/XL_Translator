"""单位质检的边界：单位紧贴数字也算保留，单位真的缺了或换了仍要报。"""

import pytest

from core.translation_core.qa_checks import CODE_UNIT_CONVERSION
from core.translation_core.rules_qa import deterministic_qa_issues


def _codes(source: str, translation: str) -> list[str]:
    return [issue.code for issue in deterministic_qa_issues(source, translation)]


@pytest.mark.parametrize("source", ["管径250mm", "管径250 mm", "管径250㎜"])
@pytest.mark.parametrize(
    "translation",
    ["Pipe 250mm", "Pipe 250 mm", "Pipe 250㎜", "Pipe 250MM.", "Pipe (250mm)", "Tuyau 250 millimètres"],
)
def test_unit_is_kept_with_or_without_a_space(source, translation):
    assert _codes(source, translation) == []


@pytest.mark.parametrize(
    ("source", "translation"),
    [
        ("压力2.5MPa", "Pressure 2.5MPa, tested"),
        ("荷载50kN", "Load 50kN"),
        ("重量30kg", "Weight 30kg"),
        ("截面250×300mm", "Section 250x300mm"),
        ("钢板300×3 mm", "Plate 300mm wide × 3mm thick"),
        ("电压10kV", "Voltage 10kV."),
        ("压力2.5MPa", "Pressure 2.5㎫"),
        ("压力2.5MPa", "Pression 2,5MPa"),
        ("长1234mm", "Length 1,234mm"),
        ("总重1,234.5kg", "Total 1234.5kg"),
        ("截面20mm²", "Section 20mm²"),
        ("荷载5kN/m²", "Load 5kN/m2"),
        ("密度30kg/m³", "Density 30kg/㎥"),
        ("管径250mm，壁厚5mm", "Pipe 250mm, wall 5mm"),
        ("壁厚 5 mm，截面 20 mm²", "Wall 5mm, section 20 mm²"),
    ],
)
def test_other_glued_units_are_kept(source, translation):
    assert _codes(source, translation) == []


@pytest.mark.parametrize(
    ("source", "translation"),
    [
        # 单位缺了
        ("管径250mm", "Pipe 250"),
        ("管径250mm", "Pipe 250, comma"),
        # 单位换了：紧贴和带空格都要报
        ("管径250mm", "Pipe 250 m"),
        ("管径250mm", "Pipe 250m"),
        ("管径250mm", "Pipe 250cm"),
        ("管径250mm", "Pipe 250 cm"),
        ("压力2.5MPa", "Pressure 2.5kPa"),
        ("荷载50kN", "Load 50kg"),
        ("荷载50kN", "Load 50N"),
        # 单位字母只是别的词、别的单位的一部分
        ("管径250mm", "Pipe 250mmHg"),
        ("管径250mm", "Pipe 250dmm"),
        ("管径250mm", "Pipe 250mm2"),
        ("管径250mm", "Pipe 250㎝"),
        ("管径250mm", "Pipe 250㎟"),
        ("管径250mm", "Pipe 250mm²"),
        ("截面20mm²", "Section 20mm"),
        ("荷载50kN", "Load 50kN·m"),
        ("荷载50kN", "Load 50kN/m"),
        ("荷载5kN/m", "Load 5kN/m²"),
        ("功率5MW", "Power 5mW"),
        # 一处对了不能盖住另一处换错的
        ("管径250mm，壁厚5mm", "Pipe 250m, wall 5mm"),
        ("荷载50kN，自重20kN", "Load 50kg, self-weight 20kN"),
        ("甲管250mm，乙管250mm", "Pipe A 250m, pipe B 250mm"),
        ("钢板300×3 mm", "Plate 300m wide × 3mm thick"),
        # 换成英制
        ("管径250mm", "Pipe 9.84 inches, was 250mm"),
    ],
)
def test_missing_or_changed_unit_is_still_reported(source, translation):
    assert CODE_UNIT_CONVERSION in _codes(source, translation)
