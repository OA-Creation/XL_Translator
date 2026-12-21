"""图纸括号检查要区分尺寸、样式开关和括号内的编号列表。"""

import pytest

from tests.test_cad_deterministic_qa import _translate


def test_dimension_brackets_and_nested_lists_in_drawing(tmp_path, monkeypatch):
    balanced = {
        "Assemblage ( 1) bois 2) béton )": "组件（ 1) 木材 2) 混凝土 ）",
        "%%u4) Acier (barre (2%%132 16))%%u": "%%u4) 钢材（钢筋（2%%13216））%%u",
        "Caisson [rond (%%c 20)]": "箱体［圆形（%%c 20）］",
        "Tube (%%c 16), cuivre": "铜管（%%c16）",
        "Tolérance (%%p5), hauteur": "高度公差（%%p 5）",
        "%%u11) Tube (%%c55)%%u": "%%u11) 管道（%%c55）%%u",
        "Repères ( 1) et ( 2) ailleurs": "标记（ 1） 和（ 2） 另见",
    }
    broken = {
        "Tube (%%c16), acier": "钢管%%c16）",
        "Tube (%%c 20), fonte": "铸铁管%%c 20）",
        "Barre (2%%13218), acier": "钢筋2%%13218）",
        "Tolérance (%%p5), largeur": "宽度公差%%p5）",
        "Boulon (%%c42)": "螺栓%%c42）",
        "Trou (%%c120)": "孔径%%c120）",
        "Gaine (%%c60), acier": "护套%%c60）",
        "%%u10) Tube (%%c40)%%u": "%%u10) 管道%%c40）%%u",
        "%%u12) Tube (%%c56)%%u": "%%u12) 管道（%%c56%%u",
        "Assemblage ( 1) cuivre 2) acier )": "组件（ 1) 铜 2) 钢",
        "Assemblage (1) cuivre (tube) 2) acier )": "组件（1) 铜（管） 2) 钢",
        "%%u5) Béton (barre (2%%13318))%%u": "%%u5) 混凝土（钢筋（2%%133 18）%%u",
        "Ouverture [ronde (%%c22)]": "洞口［圆形（%%c 22）",
    }
    answers = balanced | broken
    before = _translate(tmp_path, monkeypatch, answers, enabled=False)
    after = _translate(tmp_path, monkeypatch, answers, enabled=True)
    assert before[:2] == after[:2]
    assert not before[2].quality_review
    assert {entry["source"] for entry in after[2].quality_review} == set(broken)
    for text in answers:
        unit = after[3][text]
        assert unit["translation"] == before[3][text]["translation"]
        if text in broken:
            assert unit["status"] == "review"
            assert "括号" in unit["reason"]
        else:
            assert unit["status"] == "translated"
    for original, filtered in zip(before[4:], after[4:], strict=True):
        assert original.keys() == answers.keys()
        assert filtered == {text: original[text] for text in balanced}


@pytest.mark.parametrize("symbol", ["%%C", "%%p", "%%133", "⌀", "±", "Φ", "∅"])
@pytest.mark.parametrize(
    "value, status", [("（{} 16）", "translated"), ("{} 16）", "review"), ("（{} 16", "review")]
)
def test_spaced_symbol_never_creates_a_list_marker(tmp_path, monkeypatch, symbol, value, status):
    source = f"Tube ({symbol} 16)"
    translation = "管道" + value.format(symbol)
    result = _translate(tmp_path, monkeypatch, {"Mur extérieur": "外墙", source: translation}, enabled=True)
    assert result[3][source]["status"] == status
