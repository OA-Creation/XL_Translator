"""图纸括号检查要区分尺寸、样式开关和括号内的编号列表。"""

from types import SimpleNamespace

import pytest

from core.formats.cad.cad_control_codes import strip_cad_controls
from core.formats.cad.cad_single_line import escape_single_line
from core.formats.cad.cad_translation import CadTranslationPipeline
from core.translation_core import rules_drawing
from core.translation_core.qa_checks import check_text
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
    # 非行首编号也计入原文差值，圆括号不平衡时不检查这一类。
    skipped = {
        "Assemblage ( 1) cuivre 2) acier )": "组件（ 1) 铜 2) 钢",
        "Assemblage (1) cuivre (tube) 2) acier )": "组件（1) 铜（管） 2) 钢",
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
        "%%u5) Béton (barre (2%%13318))%%u": "%%u5) 混凝土（钢筋（2%%133 18）%%u",
        "Ouverture [ronde (%%c22)]": "洞口［圆形（%%c 22）",
    }
    answers = balanced | skipped | broken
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
        assert filtered == {text: original[text] for text in balanced | skipped}


@pytest.mark.parametrize("symbol", ["%%C", "%%p", "%%133", "⌀", "±", "Φ", "∅"])
@pytest.mark.parametrize(
    "value, status", [("（{} 16）", "translated"), ("{} 16）", "review"), ("（{} 16", "review")]
)
def test_spaced_symbol_never_creates_a_list_marker(tmp_path, monkeypatch, symbol, value, status):
    source = f"Tube ({symbol} 16)"
    translation = "管道" + value.format(symbol)
    result = _translate(tmp_path, monkeypatch, {"Mur extérieur": "外墙", source: translation}, enabled=True)
    assert result[3][source]["status"] == status


def _reviewer_96_cases():
    cases = []
    for i, symbol in enumerate([
        "%%C", "%%p", "%%132", "%%133", "%%147", "⌀", "Φ", "φ", "Ø", "ø", "∅", "±",
        r"\U+2300", r"\U+2205", r"\U+03A6", r"\U+03C6", r"\U+00B1", r"\U+00D8",
        r"\U+00F8", "%%c\u00a0", "%%p　", r"%%c\~", "%%c%%u",
    ]):
        for j in range(3):
            dimension = symbol + " " + str(100 + 3 * i + j) + ("%%u" if symbol.endswith("%%u") else "")
            translation = "钢管" + ("（" if j != 1 else "") + dimension + ("）" if j != 2 else "")
            cases.append(("translated" if j == 0 else "review",
                          f"Tube ({dimension}), acier", translation))
    cases.extend([
        ("translated", "Assemblage ( 1) acier 2) bois )", "组件（1）钢 2）木材）"),
        ("translated", "Assemblage ( 1) alliage 2) métal )", "组件（1） 合金 2） 金属）"),
        ("translated", "Assemblage ( 1) tube (%%c 16) 2) tôle (%%p 3) )", "组件（1）管（%%c16） 2）板（%%p3））"),
        ("translated", "Assemblage ( 1) tube (%%c 17) 2) tôle (%%p 4) )", "组件（1） 管（%%c17） 2） 板（%%p4））"),
        ("review", "Assemblage ( 1) tube (%%c 18) 2) tôle (%%p 5) )", "组件（1） 管（%%c18） 2） 板（%%p5）"),
        ("review", "Assemblage ( 1) support (1) côté 2) tôle )", "组件（ 1) 支架 (1) 侧边 2) 板"),
        ("review", "Assemblage ( 1) appui (4) côté 2) plaque )", "组件（ 1) 支座 (4) 侧边 2) 板"),
        ("review", "Matériaux ( a) cuivre b) acier )", "材料（ a) 铜 b) 钢"),
        ("review", "Matériaux ( i) cuivre ii) acier )", "材料（ i) 铜 ii) 钢"),
        ("review", "Matériaux ( 1) cuivre 3) acier )", "材料（ 1) 铜 3) 钢"),
        ("translated", "Matériaux ( 1) tube (%%c20) 2) acier 3) métal )", "材料（ 1) 管（%%c20） 2) 钢 3) 金属 ）"),
        ("review", "Matériaux ( 1) tube (%%c21) 2) acier 3) métal )", "材料（ 1) 管（%%c21） 2) 钢 3) 金属"),
        ("translated", "%%u1)%%u Tube (%%c 25) 2) Bride (%%c 26)", "%%u1)%%u 管（%%c25） 2) 法兰（%%c26）"),
        ("review", "%%u1)%%u Tube (%%c 27) 2) Bride (%%c 28)", "%%u1)%%u 管（%%c27） 2) 法兰%%c28）"),
        ("translated", "Platine (1) et (2) en acier", "钢板（1） 和（2） 钢制"),
        ("translated", "Détail (1) et (2) du tube (%%c30)", "管道（%%c30）详图（1） 和（2）"),
        ("translated", "1) Tube (%%c30) 2) Coude (%%c32)", "1）管道（%%c30） 2）弯头（%%c32）"),
        ("translated", "%%u1) Tube (%%c35)%%u", "%%u1）管道（%%c35）%%u"),
        ("translated", "Pente (35%%d), angle", "坡角（35%%d）"),
        ("review", "Pente (40%%d), angle", "坡角40%%d）"),
        ("translated", "Pente (45°), angle", "坡角（45°）"),
        ("review", "Pente (55°), angle", "坡角55°）"),
        ("translated", "Porte (%%c 200 mm) et tôle (%%p 1 mm)", "门（%%c 200 mm）与板（%%p 1 mm）"),
        ("review", "Porte (%%c 205 mm) et tôle (%%p 2 mm)", "门（%%c 205 cm）与板（%%p 2 cm）"),
        ("translated", "Tubes ( 1) rouge 2) vert ) et raccords ( 1) jaune 2) noir )",
         "管道（ 1) 红色 2) 绿色 ）与管件（ 1) 黄色 2) 黑色 ）"),
        ("review", "Tubes ( 1) rouge 2) bleu ) et raccords ( 1) jaune 2) noir )",
         "管道（ 1) 红色 2) 蓝色 ）与管件（ 1) 黄色 2) 黑色"),
        ("translated", "Armature (2%%132 16@150), ajout", "附加钢筋（2%%13216@150）"),
    ])
    assert len(cases) == 96
    return cases


# 保留审查样例的原始标签，单列原文含非行首编号、按新规则跳过的漏报。
_SKIPPED_ROUND = {
    "Assemblage ( 1) tube (%%c 18) 2) tôle (%%p 5) )",
    "Assemblage ( 1) support (1) côté 2) tôle )",
    "Assemblage ( 1) appui (4) côté 2) plaque )",
    "Matériaux ( a) cuivre b) acier )",
    "Matériaux ( i) cuivre ii) acier )",
    "Matériaux ( 1) cuivre 3) acier )",
    "Matériaux ( 1) tube (%%c21) 2) acier 3) métal )",
    "%%u1)%%u Tube (%%c 27) 2) Bride (%%c 28)",
    "Tubes ( 1) rouge 2) bleu ) et raccords ( 1) jaune 2) noir )",
}


@pytest.mark.parametrize(("expected", "source", "translation"), _reviewer_96_cases())
def test_reviewer_96_cases_use_bracket_counts(expected, source, translation):
    source_plain = strip_cad_controls(source, replacement=" ")
    translation_plain = strip_cad_controls(translation, replacement=" ")
    issues = check_text(source_plain, translation_plain, bracket_count_mode=True)
    # Reviewer labels include the unchanged unit check as well as brackets.
    assert bool(issues) == (expected == "review" and source not in _SKIPPED_ROUND)


def test_reviewer_96_cases_keep_reviewed_text_out_of_all_reuse_paths(tmp_path, monkeypatch):
    cases = _reviewer_96_cases()
    answers = {source: translation for _, source, translation in cases}
    result = _translate(tmp_path, monkeypatch, answers, enabled=True)
    assert len(result[3]) == 96
    for expected, raw, _ in cases:
        source = escape_single_line(raw)  # 单行文字里的「\\~」照字面取
        unit = result[3][source]
        assert unit["status"] == ("translated" if raw in _SKIPPED_ROUND else expected)
        reviewed = unit["status"] == "review"
        assert all((source not in saved) == reviewed for saved in result[4:])


@pytest.mark.parametrize(("source", "translation", "warning"), [
    ("Porte (acier)", "钢门", False),
    ("Tube", "管道（钢制）", False),
    ("[Attention] Haute tension", "【注意】高压", False),
    ("Plaque ｢Entrée｣", "标牌「入口」", False),
    ("Plaque 「Sortie」", "标牌｢出口｣", False),
    ("Plaque 「Sortie」", "标牌｢出口", True),
    ("Plaque ｢Entrée」", "标牌入口｣", True),
    ("3. Vérifier la fixation", "3）检查固定情况", False),
    ("1) Couper le courant", "1、切断电源", False),
    ("2) Poser le support", "（2）安装支架", False),
    ("Note\nA. Tube", "说明\nA）管道", False),
    ("Note 3. Tube", "说明 3）管道", True),
    ("Note 1) Tube", "说明（管道", False),
    ("Note 1) Tube [acier]", "说明 1）管道［钢制", True),
    ("123. Tube", "123）管道", False),
    ("1234. Tube", "1234）管道", True),
])
def test_cad_source_balance_is_per_family(source, translation, warning):
    assert bool(check_text(source, translation, bracket_count_mode=True)) == warning


def test_leading_controls_preserve_numbering_boundaries(tmp_path, monkeypatch):
    good = {
        "3. Vérifier la fixation": "3）检查固定情况",
        "%%u1) Porte (acier)%%u": "%%u1、钢门%%u",
        "Note %%u2. Tube%%u": "说明 %%u2）管道%%u",
    }
    bad = {
        "%%u1) Tube (%%c16)%%u": "%%u1）钢管%%c16）%%u",
        "Note 3. Bride": "说明 3）法兰",
    }
    result = _translate(tmp_path, monkeypatch, good | bad, enabled=True)
    assert {entry["source"] for entry in result[2].quality_review} == set(bad)
    for saved in result[4:]:
        assert saved.keys() == good.keys()


def test_backslash_control_starts_a_marker_inside_text():
    source = r"Note \L1) Tube (%%c16)\l"
    job = SimpleNamespace(
        shell=CadTranslationPipeline(converter=None), checked_texts=[source],
        translations={source: r"说明 \L1、钢管（%%c16）\l"},
        quality_review={}, review_drafts={}, invalid_reasons={},
    )
    rules_drawing.deterministic_qa(job)
    assert not job.quality_review
    job.translations[source] = r"说明 \L1）钢管%%c16）\l"
    rules_drawing.deterministic_qa(job)
    assert "括号" in job.quality_review[source][1]
