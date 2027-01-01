"""模型把两条并成一条、又把后面的编号往前挪：只缺最后一个编号，但中间的译文都写错了位置。"""

import json

import pytest

from core import numbered_batch
from core.batch_errors import PartialBatchError
from core.engine_dispatcher import TranslationBatchRunStats, translate_texts
from core.text_transport import TRUNCATED_ANSWER, TextTransportError
from tests.test_numbered_batch import ScriptedModel, tr

TEXTS = [f"Made-up clause number {n}" for n in range(1, 9)]
RIGHT = {text: tr(text) for text in TEXTS}


def _joined(items, at=0, value=tr) -> str:
    values = [value(item["text"]) for item in items]
    values[at:at + 2] = [" ".join(values[at:at + 2])]
    return json.dumps({str(n): v for n, v in enumerate(values, 1)})


@pytest.mark.parametrize("at", range(len(TEXTS) - 1))
def test_a_joined_and_renumbered_answer_never_misplaces_a_translation(at):
    model = ScriptedModel(lambda n, items: _joined(items, at) if n == 1 else None)
    stats = TranslationBatchRunStats()
    result = translate_texts(TEXTS, model, "en", "S", batch_size=10, concurrency=1, stats=stats, review=False)
    assert result == RIGHT
    assert [len(call) for call in model.calls] == [8, 4, 4]


@pytest.mark.parametrize("at", [0, 1, 5])
def test_a_model_that_joins_every_time_is_split_until_each_answer_is_complete(at):
    """每次都并：拆到一条为止，也不收可能错位的。"""
    model = ScriptedModel(lambda n, items: _joined(items, min(at, len(items) - 2)) if len(items) > 1 else None)
    assert model.translate_batch(TEXTS, "en", "S") == RIGHT


def test_different_wording_in_the_second_answer_does_not_hide_the_shift():
    """两次措辞完全不同也一样：不靠比较译文像不像来猜。"""
    model = ScriptedModel(
        lambda n, items: _joined(items, 1, value=lambda text: f"first wording of {text}") if n == 1 else None
    )
    assert model.translate_batch(TEXTS, "en", "S") == RIGHT


def test_a_joined_answer_that_keeps_the_last_key_empty_is_caught_too():
    def script(n, items):
        if n > 1:
            return None
        return json.dumps({**json.loads(_joined(items, 2)), str(len(items)): ""})

    assert ScriptedModel(script).translate_batch(TEXTS, "en", "S") == RIGHT


def test_a_joined_answer_to_the_gap_question_is_caught_too():
    """先漏第 4、5 条，补问 3 到 6 时又并条、编号往前挪。"""
    def script(n, items):
        values = {item["id"]: tr(item["text"]) for item in items}
        if n == 1:
            return json.dumps({key: value for key, value in values.items() if key not in {"4", "5"}})
        if n == 2:
            return json.dumps({"3": values["3"] + " " + values["4"], "4": values["5"], "5": values["6"]})
        return None

    model = ScriptedModel(script)
    assert model.translate_batch(TEXTS, "en", "S") == RIGHT
    assert [len(call) for call in model.calls] == [8, 4, 2, 2]


def test_with_source_languages_a_joined_answer_is_caught_too():
    asked = []

    def ask(user):
        items = json.loads(user)
        asked.append(len(items))
        entries = [{"translation": tr(item["text"]), "source_lang": "en"} for item in items]
        if len(asked) == 1:
            entries[:2] = [{"translation": "joined", "source_lang": "en"}]
        return json.dumps({str(n): entry for n, entry in enumerate(entries, 1)})

    found = numbered_batch.translate_numbered(ask, TEXTS, with_sources=True)
    assert {TEXTS[i]: value["translation"] for i, value in found.items()} == RIGHT
    assert asked == [8, 4, 4]


def test_an_item_that_is_always_left_out_is_handed_up_and_costs_few_requests():
    def script(n, items):
        return json.dumps({i["id"]: tr(i["text"]) for i in items if i["text"] != TEXTS[-1]})

    model = ScriptedModel(script)
    with pytest.raises(PartialBatchError) as caught:
        model.translate_batch(TEXTS, "en", "S")
    assert caught.value.missing == [TEXTS[-1]]
    assert caught.value.partial == {text: tr(text) for text in TEXTS[:-1]}
    assert [len(call) for call in model.calls] == [8, 4, 4, 2, 2, 1, 1]


def test_a_failed_request_while_splitting_keeps_only_complete_answers():
    def script(n, items):
        if n == 1:
            return _joined(items)
        if n == 3:
            raise TextTransportError("请求已取消。", kind="cancelled")
        return None

    model = ScriptedModel(script)
    with pytest.raises(PartialBatchError) as caught:
        model.translate_batch(TEXTS, "en", "S")
    assert caught.value.partial == {text: tr(text) for text in TEXTS[:4]}
    assert caught.value.missing == TEXTS[4:]
    assert len(model.calls) == 3


def test_a_first_failure_while_splitting_is_raised_and_nothing_is_kept():
    def script(n, items):
        if n == 1:
            return _joined(items)
        raise TextTransportError("请求已取消。", kind="cancelled")

    model = ScriptedModel(script)
    with pytest.raises(TextTransportError):
        model.translate_batch(TEXTS, "en", "S")
    assert len(model.calls) == 2


def test_stopping_ends_the_split_requests():
    calls = []

    def ask(user):
        calls.append(user)
        return _joined(json.loads(user)) if len(calls) == 1 else json.dumps(
            {item["id"]: tr(item["text"]) for item in json.loads(user)}
        )

    with numbered_batch.stop_between_items(lambda: len(calls) >= 2), pytest.raises(PartialBatchError) as caught:
        numbered_batch.translate_numbered(ask, TEXTS)
    assert len(calls) == 2
    assert caught.value.missing == TEXTS[4:]


def test_a_cut_off_answer_still_asks_only_for_the_rest():
    def script(n, items):
        if n == 1:
            body = json.dumps({item["id"]: tr(item["text"]) for item in items[:6]})
            raise TextTransportError("截断", kind=TRUNCATED_ANSWER, partial_text=body[:-1] + ', "7": "half')
        return None

    model = ScriptedModel(script)
    assert model.translate_batch(TEXTS, "en", "S") == RIGHT
    assert [len(call) for call in model.calls] == [8, 2]


@pytest.mark.parametrize("empty", ["", None])
def test_a_joined_answer_with_an_empty_first_item_is_caught_too(empty):
    def script(n, items):
        return json.dumps({**json.loads(_joined(items, 2)), "1": empty}) if n == 1 else None

    assert ScriptedModel(script).translate_batch(TEXTS, "en", "S") == RIGHT


@pytest.mark.parametrize("kind", [TRUNCATED_ANSWER, "incomplete"])
@pytest.mark.parametrize("broken_call", [1, 2])
def test_a_joined_answer_that_was_finished_before_the_break_is_caught_too(kind, broken_call):
    """结束括号都收到了才断：缺最后一条不是断出来的。"""
    def script(n, items):
        if n > broken_call:
            return None
        if n == broken_call:
            raise TextTransportError("断开", kind=kind, partial_text=_joined(items))
        return _joined(items)

    assert ScriptedModel(script).translate_batch(TEXTS, "en", "S") == RIGHT


def test_a_three_item_batch_with_an_empty_first_item_is_caught_too():
    """可用的译文只剩一条，但回了两个编号。"""
    def script(n, items):
        return json.dumps({"1": "", "2": tr(items[2]["text"])}) if n == 1 else None

    assert ScriptedModel(script).translate_batch(TEXTS[:3], "en", "S") == {t: tr(t) for t in TEXTS[:3]}


def test_a_gap_answer_with_an_empty_first_item_is_caught_too():
    def script(n, items):
        values = {item["id"]: tr(item["text"]) for item in items}
        if n == 1:
            return json.dumps({key: value for key, value in values.items() if key != "5"})
        return json.dumps({"4": "", "5": values["6"]}) if n == 2 else None

    assert ScriptedModel(script).translate_batch(TEXTS, "en", "S") == RIGHT
