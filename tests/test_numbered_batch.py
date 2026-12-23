"""带编号返回、缺哪条补哪条（工作包 2b，细则第五节）。

假模型在「真正发请求」那一层（``_call_api``）按剧本回答，往上整条链都是真的：引擎的
解析和补问、四层包装、分批层的拆批和逐条重试。验收（细则 5.5）：漏一条、多一条、并条、
截断、夹解释文字，各一个测试，结果是「只补缺的」，不是整批重发。
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from core import call_ledger
from core.engine_dispatcher import TranslationBatchRunStats, _apply_quality_filter, translate_texts
from core.failover_engine import FailoverTranslationEngine
from core.internal_switches import env_name
from core.language_preflight import TranslationLanguageResult
from core.length_anomaly import length_anomaly
from core.numbered_batch import (
    NumberedParseError,
    PartialBatchError,
    parse_numbered,
    salvage_numbered,
    translate_numbered,
)
from core.text_transport import TRUNCATED_ANSWER, TextTransportError
from core.word_batching import WordBatchRunStats, translate_word_texts
from core.word_inline_marks import InlineMarkEngine
from engines.base_engine import (
    TASK_INSTRUCTION,
    TASK_INSTRUCTION_NUMBERED,
    BatchTranslateMixin,
    TranslationEngine,
)
from settings import WordBatchSettings


@pytest.fixture(autouse=True)
def _no_backoff_sleep():
    with patch("core.engine_dispatcher._backoff_sleep", lambda *args, **kwargs: None):
        yield


def tr(text: str) -> str:
    return f"T({text})"


class ScriptedModel(BatchTranslateMixin, TranslationEngine):
    """按编号回答；``script(call_no, items)`` 可以改写回答，返回字符串（回答原文）或抛错。"""

    _response_label = "Fake"

    def __init__(self, script=None) -> None:
        self.script = script
        self.calls: list[list[dict]] = []
        self.systems: list[str] = []

    @property
    def engine_name(self) -> str:
        return "fake/scripted"

    def _call_api(self, system: str, user_msg: str) -> str:
        items = json.loads(user_msg)
        self.calls.append(items)
        self.systems.append(system)
        if self.script is not None:
            answer = self.script(len(self.calls), items)
            if answer is not None:
                return answer
        if items and isinstance(items[0], dict):
            if "source_lang" in system and "translation" in system:
                return json.dumps(
                    {i["id"]: {"translation": tr(i["text"]), "source_lang": "fr"} for i in items}, ensure_ascii=False
                )
            return json.dumps({i["id"]: tr(i["text"]) for i in items}, ensure_ascii=False)
        return json.dumps([tr(t) for t in items], ensure_ascii=False)

    def chat(self, system: str, user: str) -> str:
        return self._call_api(system, user)


def _answer(items, *, skip=(), extra=None, merge=None) -> str:
    out = {}
    by_id = {i["id"]: i["text"] for i in items}
    for i in items:
        if i["id"] in skip:
            continue
        out[i["id"]] = tr(i["text"])
    if merge:
        keep, gone = merge
        if keep in by_id and gone in by_id:
            out[keep] = tr(by_id[keep]) + " " + tr(by_id[gone])
            out.pop(gone, None)
    if extra:
        out.update(extra)
    return json.dumps(out, ensure_ascii=False)


TEXTS = [f"第{i}条内容" for i in range(1, 7)]


# ── 解析 ────────────────────────────────────────────────────────────────────


def test_parse_reads_the_id_map_object_list_and_equal_length_legacy_array():
    ids = ["1", "2"]
    assert parse_numbered('{"1": "a", "2": "b"}', ids) == {"1": "a", "2": "b"}
    assert parse_numbered('[{"id": 1, "translation": "a"}, {"id": "2", "text": "b"}]', ids) == {"1": "a", "2": "b"}
    assert parse_numbered('["a", "b"]', ids) == {"1": "a", "2": "b"}
    with pytest.raises(NumberedParseError):
        parse_numbered('["a"]', ids)  # 旧数组只在条数一致时认


def test_parse_treats_empty_as_missing_and_ignores_keys_that_are_not_ids():
    assert parse_numbered('{"1": "first", "2": "", "note": "done", "note": "x"}', ["1", "2"]) == {"1": "first"}


# 编号和问的对不上的各种样子：译文可能整批错位，整份不收。
WRONG_IDS = {
    "从 0 起": ["0", "1", "2", "3"],
    "整体偏移一位": ["2", "3", "4", "5"],
    "偏移很多": ["11", "12", "13", "14"],
    "从 0 起还漏了一条": ["0", "1", "2"],
    "多出一条": ["1", "2", "3", "4", "5"],
    "重复": ["1", "2", "2", "4"],
    "重复，条数也多": ["1", "2", "3", "3", "4"],
    "负数": ["-1", "0", "1", "2"],
    "跳号跳出范围": ["1", "3", "5", "7"],
}


@pytest.mark.parametrize("answer_ids", WRONG_IDS.values(), ids=WRONG_IDS.keys())
@pytest.mark.parametrize("shape", ["map", "wrapped", "list", "cut"])
def test_an_answer_whose_ids_do_not_match_is_rejected_whole(answer_ids, shape):
    asked = ["1", "2", "3", "4"]
    body = "{" + ", ".join(f'"{key}": "t{n}"' for n, key in enumerate(answer_ids)) + "}"
    with pytest.raises(NumberedParseError):
        if shape == "map":
            parse_numbered(body, asked)
        elif shape == "wrapped":
            parse_numbered('{"translations": ' + body + "}", asked)
        elif shape == "list":
            parse_numbered(json.dumps([{"id": int(key), "text": "t"} for key in answer_ids]), asked)
        else:
            salvage_numbered(body[:-1] + ', "99": "写到一半', asked)


def test_shuffled_and_skipped_ids_are_read_by_id():
    asked = ["1", "2", "3", "4"]
    assert parse_numbered('{"3": "c", "1": "a", "4": "d", "2": "b"}', asked) == {"1": "a", "2": "b", "3": "c", "4": "d"}
    assert parse_numbered('{"1": "a", "2": "b", "4": "d"}', asked) == {"1": "a", "2": "b", "4": "d"}


def test_the_only_answer_to_a_single_item_is_used_whatever_its_id():
    assert parse_numbered('{"0": "a"}', ["1"]) == {"1": "a"}
    assert parse_numbered('{"translations": {"0": "a"}}', ["1"]) == {"1": "a"}
    assert parse_numbered('[{"id": 0, "text": "a"}]', ["1"]) == {"1": "a"}
    assert parse_numbered('{"0": ""}', ["1"]) == {}
    for raw in ('{"0": "a", "1": "b"}', '{"0": "a", "0": "b"}'):
        with pytest.raises(NumberedParseError):
            parse_numbered(raw, ["1"])


def test_parse_digs_json_out_of_explanations_and_code_fences():
    raw = 'Here are the translations:\n```json\n{"1": "a", "2": "b"}\n```\nHope this helps.'
    assert parse_numbered(raw, ["1", "2"]) == {"1": "a", "2": "b"}
    assert parse_numbered('Sure! {"1": "a", "2": "b"} done', ["1", "2"]) == {"1": "a", "2": "b"}
    assert parse_numbered('{"translations": {"1": "a"}}', ["1", "2"]) == {"1": "a"}


def test_salvage_keeps_only_entries_that_were_finished():
    assert salvage_numbered('{"1": "a", "2": "b", "3": "c', ["1", "2", "3"]) == {"1": "a", "2": "b"}
    # 引号刚收住、后面没有逗号：不知道是不是写完了，不收。
    assert salvage_numbered('{"1": "a", "2": "b"', ["1", "2"]) == {"1": "a"}
    assert salvage_numbered('[{"id": "1", "translation": "a"}, {"id": "2", "tr', ["1", "2"]) == {"1": "a"}
    assert salvage_numbered("nothing here", ["1"]) == {}


# ── 引擎这一层：只补缺的 ────────────────────────────────────────────────────


def test_request_carries_ids_and_the_numbered_instruction():
    model = ScriptedModel()
    result = model.translate_batch(TEXTS[:2], "en", "SYSTEM", source_lang="zh")
    assert result == {t: tr(t) for t in TEXTS[:2]}
    assert model.calls == [[{"id": "1", "text": TEXTS[0]}, {"id": "2", "text": TEXTS[1]}]]
    assert "键是词条的 id" in model.systems[0]
    assert TASK_INSTRUCTION_NUMBERED.split("翻译规则：")[1].split("  6.")[0] == TASK_INSTRUCTION.split("翻译规则：")[1].split("  6.")[0]


def test_an_engine_without_numbered_return_keeps_the_legacy_array():
    # 本地 Ollama（``_numbered_return = False``）和记成 RETURN_LEGACY 的模型仍用旧的字符串数组。
    model = ScriptedModel()
    model._numbered_return = False
    assert model.translate_batch(TEXTS[:2], "en", "S") == {t: tr(t) for t in TEXTS[:2]}
    assert model.calls == [TEXTS[:2]]


def test_one_missing_item_is_asked_again_with_its_neighbours_only():
    model = ScriptedModel(lambda n, items: _answer(items, skip={"3"}) if n == 1 else None)
    result = model.translate_batch(TEXTS, "en", "S")
    assert result == {t: tr(t) for t in TEXTS}
    assert len(model.calls) == 2
    assert [i["id"] for i in model.calls[1]] == ["2", "3", "4"]  # 缺的第 3 条和它前后两条，带原来的编号


def test_an_extra_id_means_the_batch_is_asked_again():
    # 第 2 条被拆成两条、后面顺延：编号 1–6 都在，只多出一个 7，照编号收会错位。
    def script(n, items):
        if n > 1:
            return None
        values = [tr(i["text"]) for i in items]
        values[1:2] = ["半句", "另半句"]
        return json.dumps({str(k): v for k, v in enumerate(values, 1)}, ensure_ascii=False)

    model = ScriptedModel(script)
    assert model.translate_batch(TEXTS, "en", "S") == {t: tr(t) for t in TEXTS}
    assert _sent_texts(model) == [TEXTS, TEXTS]


@pytest.mark.parametrize("offset", [-1, 1, 10])
@pytest.mark.parametrize("always", [False, True])
def test_a_first_answer_with_shifted_ids_never_misplaces_a_translation(offset, always):
    def script(n, items):
        if n > 1 and not always:
            return None
        return json.dumps({str(int(i["id"]) + offset): tr(i["text"]) for i in items}, ensure_ascii=False)

    model = ScriptedModel(script)
    stats = TranslationBatchRunStats()
    result = translate_texts(TEXTS, model, "en", "S", batch_size=10, concurrency=1, stats=stats, review=False)
    assert result == {t: tr(t) for t in TEXTS}
    assert not stats.untranslated_sources
    # 偶然编错：整批再问一次就好；每次都编错：改成一次只问一条。
    assert _sent_texts(model) == [TEXTS, TEXTS, *([[t] for t in TEXTS] if always else [])]


def test_a_rejected_first_answer_counts_as_a_format_failure_even_if_the_second_is_right():
    from core import numbered_batch

    model = ScriptedModel(lambda n, items: _renumbered(items, start=0) if n == 1 else None)
    reported: list[str] = []
    with patch.object(numbered_batch, "report_answer", side_effect=lambda *a, **k: reported.append("answer")), \
            patch.object(numbered_batch, "report_error", side_effect=lambda exc: reported.append("error")):
        model.translate_batch(TEXTS, "en", "S")
    assert reported[0] == "error"


def test_asking_every_item_alone_stops_when_a_request_fails():
    def script(n, items):
        if n == 5:
            raise TextTransportError("请求已取消。", kind="cancelled")
        return json.dumps({str(k): tr(i["text"]) for k, i in enumerate(items)}, ensure_ascii=False)

    model = ScriptedModel(script)
    with pytest.raises(PartialBatchError) as caught:
        model.translate_batch(TEXTS, "en", "S")
    assert len(model.calls) == 5
    assert caught.value.partial == {t: tr(t) for t in TEXTS[:2]} and caught.value.missing == TEXTS[2:]


def test_a_word_batch_with_ids_from_zero_never_misplaces_a_translation():
    model = ScriptedModel(
        lambda n, items: json.dumps({str(k): tr(i["text"]) for k, i in enumerate(items)}, ensure_ascii=False)
    )
    settings = WordBatchSettings()
    settings.max_paragraphs_per_batch = 8
    settings.max_chars_per_batch = 2000
    result = translate_word_texts(
        TEXTS, model, "en", "S", settings, concurrency=1, source_lang="zh", stats=WordBatchRunStats()
    )
    assert result == {t: tr(t) for t in TEXTS}


def test_a_merged_neighbour_is_replaced_by_its_own_translation():
    # 第 2 条吞了第 3 条，第 3 条没返回：补问时第 2 条单独译回来，换成短的那版。
    model = ScriptedModel(lambda n, items: _answer(items, merge=("2", "3")) if n == 1 else None)
    result = model.translate_batch(TEXTS, "en", "S")
    assert result == {t: tr(t) for t in TEXTS}


def test_a_truncated_answer_keeps_the_finished_items_and_asks_only_the_rest():
    def script(n, items):
        if n == 1:
            full = _answer(items)
            cut = full[: full.index('"4"') + 6]  # 第 4 条写到一半
            raise TextTransportError("截断", kind=TRUNCATED_ANSWER, partial_text=cut)
        return None

    model = ScriptedModel(script)
    assert model.translate_batch(TEXTS, "en", "S") == {t: tr(t) for t in TEXTS}
    assert [i["id"] for i in model.calls[1]] == ["4", "5", "6"]


def test_explanation_text_around_the_answer_needs_no_second_request():
    model = ScriptedModel(lambda n, items: "好的，译文如下：\n```json\n" + _answer(items) + "\n```")
    assert model.translate_batch(TEXTS, "en", "S") == {t: tr(t) for t in TEXTS}
    assert len(model.calls) == 1


def test_still_missing_after_the_second_ask_raises_partial_with_what_was_kept():
    model = ScriptedModel(lambda n, items: _answer(items, skip={"3"}))
    with pytest.raises(PartialBatchError) as caught:
        model.translate_batch(TEXTS, "en", "S")
    assert caught.value.missing == [TEXTS[2]]
    assert set(caught.value.partial) == set(TEXTS) - {TEXTS[2]}
    assert TEXTS[2] not in str(caught.value)  # 报错里不带原文


<<<<<<< origin/main
def _renumbered(items, *, start=1) -> str:
    return json.dumps({str(n): tr(i["text"]) for n, i in enumerate(items, start)}, ensure_ascii=False)


def _sent_texts(model) -> list[list[str]]:
    return [[i["text"] for i in call] for call in model.calls]


@pytest.mark.parametrize("start", [0, 1])
def test_a_renumbered_gap_answer_is_rejected_and_each_item_asked_alone(start):
    # 漏了第 3、4 条，补问 2–5；模型自己从头编号。照编号收就会把后一句的译文写到前一句上。
    def script(n, items):
        if n == 1:
            return _answer(items, skip={"3", "4"})
        return _renumbered(items, start=start) if n == 2 else None

    model = ScriptedModel(script)
    assert model.translate_batch(TEXTS, "en", "S") == {t: tr(t) for t in TEXTS}
    assert _sent_texts(model)[1:] == [TEXTS[1:5], *([t] for t in TEXTS[1:5])]
    assert all(call[0]["id"] == "1" for call in model.calls[2:])  # 单独问时从 1 编号，模型重编也对得上


def test_a_model_that_always_renumbers_never_misplaces_a_translation():
    def script(n, items):
        return _answer(items, skip={"2", "5"}) if n == 1 else _renumbered(items)

    model = ScriptedModel(script)
    assert model.translate_batch(TEXTS, "en", "S") == {t: tr(t) for t in TEXTS}


@pytest.mark.parametrize(
    "bad",
    [
        '{"2": "x", "3": "y", "3": "z", "4": "w"}',  # 同一个编号两次
        '{"2": "x", "3": "y", "4": "w", "7": "v"}',  # 没问过的编号
        '{"translations": {"1": "x", "2": "y", "3": "z"}}',
        '[{"id": 1, "translation": "x"}, {"id": 2, "translation": "y"}, {"id": 3, "translation": "z"}]',
        '[{"id": 2, "translation": "x"}, {"id": 3, "translation": "y"}, {"id": 3, "translation": "z"}]',
    ],
)
def test_a_gap_answer_with_wrong_ids_is_not_used_at_all(bad):
    def script(n, items):
        return _answer(items, skip={"3"}) if n == 1 else (bad if n == 2 else None)

    model = ScriptedModel(script)
    assert model.translate_batch(TEXTS, "en", "S") == {t: tr(t) for t in TEXTS}
    assert _sent_texts(model)[2:] == [[t] for t in TEXTS[1:4]]


@pytest.mark.parametrize(
    "good",
    [
        '{"3": "T3", "4": "T4", "2": "T2"}',
        '{"2": "T2", "3": "T3", "4": "T4", "note": "done"}',  # 不是编号的键不算
        '{"translations": {"2": "T2", "3": "T3", "4": "T4"}}',
        '[{"id": 2, "text": "T2"}, {"id": 3, "text": "T3"}, {"id": 4, "text": "T4"}]',
        '["T2", "T3", "T4"]',
        '{"3": "T3"}',
    ],
)
def test_a_usable_gap_answer_costs_no_extra_request(good):
    model = ScriptedModel(lambda n, items: _answer(items, skip={"3"}) if n == 1 else good)
    assert model.translate_batch(TEXTS, "en", "S")[TEXTS[2]] == "T3"
    assert len(model.calls) == 2


def test_a_truncated_renumbered_gap_answer_is_rejected_too():
    def script(n, items):
        if n == 1:
            return _answer(items, skip={"3", "4"})
        if n == 2:
            raise TextTransportError("截断", kind=TRUNCATED_ANSWER, partial_text=_renumbered(items)[:-5])
        return None

    model = ScriptedModel(script)
    assert model.translate_batch(TEXTS, "en", "S") == {t: tr(t) for t in TEXTS}
    assert _sent_texts(model)[2:] == [[t] for t in TEXTS[1:5]]


def test_a_swallowed_neighbour_is_still_replaced_when_asked_alone():
    def script(n, items):
        if n == 1:
            return _answer(items, merge=("2", "3"))
        return _renumbered(items) if n == 2 else None

    model = ScriptedModel(script)
    assert model.translate_batch(TEXTS, "en", "S") == {t: tr(t) for t in TEXTS}


def test_asking_alone_stops_at_the_first_failed_request_and_keeps_what_came_back():
    def script(n, items):
        if n == 1:
            return _answer(items, skip={"3", "4"})
        if n == 2:
            return _renumbered(items)
        if n == 5:
            raise TextTransportError("请求已取消。", kind="cancelled")
        return None

    model = ScriptedModel(script)
    with pytest.raises(PartialBatchError) as caught:
        model.translate_batch(TEXTS, "en", "S")
    assert len(model.calls) == 5
    assert caught.value.missing == [TEXTS[3]]
    assert caught.value.partial == {t: tr(t) for t in TEXTS if t != TEXTS[3]}
    assert getattr(caught.value.__cause__, "kind", "") == "cancelled"


@pytest.mark.parametrize("stop_after", [1, 2, 4])
def test_stopping_a_word_task_ends_the_repeated_requests(stop_after):
    model = ScriptedModel(lambda n, items: _renumbered(items, start=0))
    settings = WordBatchSettings()
    settings.max_paragraphs_per_batch = 8
    settings.max_chars_per_batch = 2000
    translate_word_texts(
        TEXTS, model, "en", "S", settings, concurrency=1, source_lang="zh", stats=WordBatchRunStats(),
        should_stop=lambda: len(model.calls) >= stop_after,
    )
    assert len(model.calls) == stop_after


def test_stopping_a_word_task_ends_the_one_by_one_requests():
    def script(n, items):
        if n == 1:
            return _answer(items, skip={"3", "4"})
        return _renumbered(items) if n == 2 else None

    model = ScriptedModel(script)
    settings = WordBatchSettings()
    settings.max_paragraphs_per_batch = 8
    settings.max_chars_per_batch = 2000
    translate_word_texts(
        TEXTS, model, "en", "S", settings, concurrency=1, source_lang="zh", stats=WordBatchRunStats(),
        should_stop=lambda: len(model.calls) >= 3,
    )
    assert len(model.calls) == 3  # 第 1 条单独问完时按了停止，后面三条不再发


def test_with_sources_rejects_a_renumbered_gap_answer():
    def script(n, items):
        values = [{"translation": tr(i["text"]), "source_lang": "fr"} for i in items]
        ids = [i["id"] for i in items] if n != 2 else [str(k + 1) for k in range(len(items))]
        return json.dumps({k: v for k, v in zip(ids, values) if n > 1 or k != "3"}, ensure_ascii=False)

    model = ScriptedModel(script)
    items = model.translate_batch_with_sources(TEXTS, "zh", "S")
    assert [item.translation for item in items] == [tr(t) for t in TEXTS]


=======
>>>>>>> 139bf495678c38b48bde4c0c1f7db51d3c8e4992
def test_nothing_usable_is_still_a_whole_batch_failure():
    model = ScriptedModel(lambda n, items: '{"x": "y"}')
    with pytest.raises(NumberedParseError):
        model.translate_batch(TEXTS[:2], "en", "S")


def test_with_sources_uses_numbered_objects_and_fills_gaps():
    def script(n, items):
        if n == 1:
            return json.dumps(
                {i["id"]: {"translation": tr(i["text"]), "source_lang": "fr"} for i in items if i["id"] != "2"}
            )
        return None

    model = ScriptedModel(script)
    items = model.translate_batch_with_sources(TEXTS[:3], "zh", "S")
    assert [item.translation for item in items] == [tr(t) for t in TEXTS[:3]]
    assert all(item.source_lang == "fr" for item in items)
    assert "source_lang" in model.systems[0] and "键是词条的 id" in model.systems[0]


def test_translate_numbered_maps_duplicate_texts_once():
    # 第 2 条和第 1 条原文相同：它没返回也不算缺，另一处已经译了。
    found = translate_numbered(lambda user: json.dumps({"1": "a", "3": "c"}), ["x", "x", "y"])
    assert found[0] == "a" and found[2] == "c"


# ── 分批层：缺的交给原来的拆批和逐条重试，拿到的不重发 ──────────────────────


def test_dispatcher_keeps_what_came_back_and_retries_only_the_gap():
    # 第 3 条前两次都不返回，第三次单独问才返回。
    def script(n, items):
        if n <= 2:
            return _answer(items, skip={"3"})
        return None

    model = ScriptedModel(script)
    stats = TranslationBatchRunStats()
    result = translate_texts(TEXTS, model, "en", "S", batch_size=10, concurrency=1, stats=stats, review=False)
    assert result == {t: tr(t) for t in TEXTS}
    sent = [[i["text"] for i in call] for call in model.calls]
    assert sent[2] == [TEXTS[2]]  # 第三次只发缺的那一条
    assert len(sent) == 3


def test_word_batching_keeps_what_came_back_and_retries_only_the_gap():
    def script(n, items):
        return _answer(items, skip={"2"}) if n <= 2 else None

    model = ScriptedModel(script)
    settings = WordBatchSettings()
    settings.max_paragraphs_per_batch = 8
    settings.max_chars_per_batch = 2000
    result = translate_word_texts(
        TEXTS[:4], model, "en", "S", settings, concurrency=1, source_lang="zh", stats=WordBatchRunStats()
    )
    assert result == {t: tr(t) for t in TEXTS[:4]}
    assert [[i["text"] for i in call] for call in model.calls][2] == [TEXTS[1]]


def test_ledger_counts_the_gap_and_does_not_discard_the_partial_call():
    model = ScriptedModel(lambda n, items: _answer(items, skip={"3"}) if n <= 2 else None)
    with call_ledger.task_ledger() as ledger:
        translate_texts(TEXTS, model, "en", "S", batch_size=10, concurrency=1, review=False)
        summary = ledger.summary()
    assert summary["gaps"]["batches"] >= 1
    assert summary["discarded"] == 0
    assert summary["by_purpose"].get("gap_fill") == 1


# ── 四层包装：原样透传 ──────────────────────────────────────────────────────


class PartialInner(TranslationEngine):
    """总缺最后一条的内层引擎（已经补问过）。"""

    engine_name = "fake/partial"

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.calls.append(list(texts))
        if len(texts) > 1:
            raise PartialBatchError("缺", partial={t: tr(t) for t in texts[:-1]}, missing=[texts[-1]])
        return {texts[0]: tr(texts[0])}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        self.calls.append(list(texts))
        made = [TranslationLanguageResult(t, tr(t), source_lang="fr", target_lang=target_lang) for t in texts]
        if len(texts) > 1:
            raise PartialBatchError("缺", partial={m.source_text: m for m in made[:-1]}, missing=[texts[-1]])
        return made

    def chat(self, system, user):
        return "{}"


def test_failover_wrapper_passes_partial_through_without_switching():
    inner = PartialInner()
    switched = []
    engine = FailoverTranslationEngine(
        build_engine_for=lambda conn: inner,
        candidates=[type("C", (), {"id": "a"})(), type("C", (), {"id": "b"})()],
        on_switch=lambda *a: switched.append(a),
    )
    with pytest.raises(PartialBatchError) as caught:
        engine.translate_batch(["a", "b"], "en", "S")
    assert caught.value.missing == ["b"] and switched == []


def test_inline_mark_wrapper_maps_partial_back_to_plain_text():
    inner = PartialInner()
    plain = "注意：施工前必须完成技术交底。"
    other = "第二段"
    marks = InlineMarkEngine(inner, {plain: "<g1>注意：</g1>施工前必须完成技术交底。"})
    with pytest.raises(PartialBatchError) as caught:
        marks.translate_batch([plain, other], "en", "S")
    assert set(caught.value.partial) == {plain}
    assert caught.value.missing == [other]
    assert "<g1>" not in caught.value.partial[plain]
    assert inner.calls[0][0].startswith("<g1>")


def test_term_wrapper_checks_what_came_back_and_hands_the_gap_up():
    from core.term_engine import TermAwareEngine
    from core.tm_terms import TermEntry, TermIndex

    index = TermIndex([
        TermEntry(id=1, source="预埋件", target="embedded part", lang_pair="zh-en", note="", usage="always",
                  origin="manual", scope=""),
    ])
    inner = PartialInner()
    engine = TermAwareEngine(inner, index, target_lang="en", retry_attempts=1)
    with pytest.raises(PartialBatchError) as caught:
        engine.translate_batch(["预埋件位置", "其他说明"], "en", "S")
    assert caught.value.missing == ["其他说明"]
    assert set(caught.value.partial) == {"预埋件位置"}


def test_cad_and_extension_service_path_fills_the_gap(monkeypatch):
    """CAD、扩展格式、PDF 原位替换走共用的 TextTranslationService → 分批层。"""
    from core.text_translation_service import TextTranslationService
    from settings import AppSettings

    model = ScriptedModel(lambda n, items: _answer(items, skip={"2"}) if n <= 2 else None)
    settings = AppSettings(target_lang="en")
    settings.rate.cad.batch_items = 10
    settings.rate.cad.concurrency = 1
    settings.rate.cad.request_retry = 0
    settings.rate.cad.item_retry = 1
    with patch("core.engine_dispatcher.build_role_engine", return_value=model):
        service = TextTranslationService(
            settings, surface_key="cad", rate_surface="cad", target_lang="en", source_lang="zh", marked_in="cad_review"
        )
        result = service.translate(TEXTS[:3], glossary={})
    assert {t: result[t] for t in TEXTS[:3]} == {t: tr(t) for t in TEXTS[:3]}


# ── 长度异常：送复查，不直接判错 ────────────────────────────────────────────


def test_length_anomaly_thresholds():
    assert length_anomaly("合", "Closing position of the breaker") == ""  # 短格子不查
    assert length_anomaly("第一条内容很短", "x" * 200)
    assert length_anomaly("这是一段相当长的原文，有很多很多字需要翻译出来才行", "Ok.")
    assert length_anomaly("这是一段相当长的原文", "This is a rather long source text") == ""


def test_length_anomaly_without_a_reviewer_keeps_the_translation():
    long_tr = "word " * 80
    results = {"这是一句话": long_tr}
    stats = TranslationBatchRunStats()
    _apply_quality_filter(results, "en", source_lang="zh", stats=stats, review=None)
    assert results["这是一句话"] == long_tr
    assert not stats.quality_reset_reasons


# ── 「只返回 JSON」参数（细则 5.4，开关 json_output）────────────────────────


def test_json_output_flag_becomes_the_route_specific_parameter():
    import httpx

    from core.text_transport import JSON_OUTPUT_KEY, Route, _payload, classify_http_error

    chat = _payload(Route("chat", "https://x/v1/chat/completions"), "m", "S", "U", {JSON_OUTPUT_KEY: True})
    assert chat["response_format"] == {"type": "json_object"} and JSON_OUTPUT_KEY not in chat
    responses = _payload(Route("responses", "https://x/v1/responses"), "m", "S", "U", {JSON_OUTPUT_KEY: True})
    assert responses["text"] == {"format": {"type": "json_object"}} and JSON_OUTPUT_KEY not in responses
    plain = _payload(Route("chat", "https://x/v1/chat/completions"), "m", "S", "U", None)
    assert "response_format" not in plain
    dropped = _payload(
        Route("chat", "https://x/v1/chat/completions", frozenset({"response_format"})), "m", "S", "U",
        {JSON_OUTPUT_KEY: True},
    )
    assert "response_format" not in dropped

    request = httpx.Request("POST", "https://x/v1/chat/completions")
    rejected = httpx.Response(400, text='{"error": {"message": "response_format is not supported"}}', request=request)
    assert classify_http_error(httpx.HTTPStatusError("x", request=request, response=rejected)) == (
        "parameter", "response_format",
    )


def test_openai_engine_asks_for_json_only_when_json_output_is_on(monkeypatch):
    from core.internal_switches import JSON_OUTPUT
    from core.text_transport import JSON_OUTPUT_KEY
    from engines.openai_engine import OpenAIEngine

    seen: list[dict] = []

    def fake_request_text(**kwargs):
        seen.append(dict(kwargs.get("chat_extra") or {}))
        if not kwargs["user"].startswith("["):
            return "ok", None
        items = json.loads(kwargs["user"])
        return json.dumps({i["id"]: tr(i["text"]) for i in items}), None

    monkeypatch.setattr("engines.openai_engine.request_text", fake_request_text)
    engine = OpenAIEngine(api_key="k", model="m", base_url="https://x/v1")
    engine.translate_batch(["甲"], "en", "S")
    monkeypatch.setenv(env_name(JSON_OUTPUT), "1")
    engine.translate_batch(["乙"], "en", "S")
    engine.chat("S", "U")  # 对话（复查等）不要求 JSON
    assert [JSON_OUTPUT_KEY in extra for extra in seen] == [False, True, False]


def test_truncated_chat_answer_carries_the_partial_text():
    from core.text_transport import extract_chat_text

    payload = {"choices": [{"finish_reason": "length", "message": {"content": '{"1": "a", "2": "b'}}]}
    with pytest.raises(TextTransportError) as caught:
        extract_chat_text(payload)
    assert caught.value.kind == TRUNCATED_ANSWER
    assert caught.value.partial_text == '{"1": "a", "2": "b'
    assert "a" not in str(caught.value)
