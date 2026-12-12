"""CAD 仅译文：放不下的短标签写回前请模型按字数改短（R6.9，内部开关 cad_shorten_to_fit）。

改前：「标题栏」译成「Bloc titre du projet」，右边 12 处就是标高，只能缩到最小比例还压着，进报告。
改后：写回前按原图算出这处最多放约 11 个字符，请模型改短一次；交回「Cartouche」，不超上限、数字没丢、
过了图纸的检查，就写「Cartouche」，按默认比例就放得下；报告里标「为放下而改短」并写明原译文。
"""
from __future__ import annotations

import json

import pytest

from core.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.internal_switches import CAD_SHORTEN_TO_FIT, env_name
from tests.test_aligned_quality_steps import _Steps
from tests.test_cad_new_features import _drawing, _entities, _field, _text

HEIGHT = 2.5
TITLE = {"标题栏": "Bloc titre du projet", "2830X1700": "2830X1700"}


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setenv(env_name(CAD_SHORTEN_TO_FIT), "1")


@pytest.fixture
def switch_off(monkeypatch):
    monkeypatch.setenv(env_name(CAD_SHORTEN_TO_FIT), "0")


def _reply(*texts: str) -> str:
    return json.dumps({"items": [{"id": number, "text": text} for number, text in enumerate(texts, 1)]})


def _title(label="标题栏", neighbour_x=12.0):
    return _drawing(
        *_text("30", label, x=0, y=0, height=HEIGHT),
        *_text("31", "2830X1700", x=neighbour_x, y=0, height=HEIGHT),
    )


def _run(tmp_path, drawing, translations, steps, **options):
    source = tmp_path / "plan.dxf"
    source.write_text(drawing, encoding="utf-8")
    output = tmp_path / "plan_out.dxf"
    messages: list[str] = []
    result = CadTranslationPipeline(
        converter=None,
        translator=lambda texts, glossary: {text: translations[text] for text in texts if text in translations},
        progress=lambda event: messages.append(event.message),
        quality_steps=steps,
    ).translate_file(source, output, options=CadPipelineOptions(target_lang="fr", **options))
    return result, output, messages


def _label(output):
    body = next(body for body in _entities(output, "TEXT") if _field(body, 5) == "30")
    return _field(body, 1), float(_field(body, 40)) * float(_field(body, 41, 1.0))


def test_switch_off_keeps_the_long_translation_and_reports_it(tmp_path, switch_off):
    steps = _Steps(_reply("Cartouche"))
    result, output, _messages = _run(tmp_path, _title(), TITLE, steps)
    assert steps.engine.calls == 0
    assert _label(output)[0] == "Bloc titre du projet"
    assert result.stats.layout_unresolved == 1


def test_a_label_that_would_shrink_too_far_is_shortened_by_the_model(tmp_path, switch_on):
    steps = _Steps(_reply("Cartouche"))
    result, output, messages = _run(tmp_path, _title(), TITLE, steps)
    assert steps.engine.calls == 1
    text, scale = _label(output)
    assert text == "Cartouche"
    # 改短后按默认比例 0.7 就放得下，不再缩到最小比例、不再进报告。
    assert scale == pytest.approx(HEIGHT * 0.7)
    assert result.stats.layout_unresolved == 0
    [entry] = result.quality_review
    assert entry["kind"] == "shortened" and entry["problem"] == "为放下而改短"
    assert "Bloc titre du projet" in entry["reason"]
    assert any("改短" in message for message in messages)
    summary = (tmp_path / "plan_out.dxf.summary.md")
    if summary.exists():
        assert "为放下而改短" in summary.read_text(encoding="utf-8")


def test_the_request_carries_the_character_budget(tmp_path, switch_on):
    steps = _Steps(_reply("Cartouche"))
    sent: list[str] = []
    chat = steps.engine.chat

    def recording(system: str, user: str) -> str:
        sent.append(user)
        return chat(system, user)

    steps.engine.chat = recording  # type: ignore[method-assign]
    _run(tmp_path, _title(), TITLE, steps)
    [item] = json.loads(sent[0])["items"]
    assert item["source"] == "标题栏" and item["current"] == "Bloc titre du projet"
    # 右边 12 处是标高：按默认比例大约放 11 个字符。
    assert 8 <= item["max_chars"] <= 12


def test_an_answer_over_the_budget_is_not_used(tmp_path, switch_on):
    steps = _Steps(_reply("Bloc titre projet"))
    result, output, _messages = _run(tmp_path, _title(), TITLE, steps)
    assert _label(output)[0] == "Bloc titre du projet"
    assert result.quality_review == []


def test_an_answer_that_drops_a_number_is_not_used(tmp_path, switch_on):
    translations = {"3号提升泵": "Pompe de relevage n° 3", "2830X1700": "2830X1700"}
    steps = _Steps(_reply("Pompe relev."))
    _result, output, _messages = _run(tmp_path, _title("3号提升泵"), translations, steps)
    assert _label(output)[0] == "Pompe de relevage n° 3"


def test_a_label_with_room_is_not_sent(tmp_path, switch_on):
    steps = _Steps(_reply("Cartouche"))
    _run(tmp_path, _title(neighbour_x=40.0), TITLE, steps)
    assert steps.engine.calls == 0


def test_bilingual_output_is_not_shortened(tmp_path, switch_on):
    steps = _Steps(_reply("Cartouche"))
    _run(tmp_path, _title(), TITLE, steps, display_mode="source_first")
    assert steps.engine.calls == 0
