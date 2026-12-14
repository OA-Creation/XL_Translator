"""全文审校（工作包 4，细则第九节）：切窗口、把关、防乱改、出错不动译文、小测验。"""

from __future__ import annotations

import json

import pytest

from core import full_review as fr
from core import review_quiz
from core.full_review import ReviewUnit, WindowSize
from translator_adapter import labels

# 这个文件测的就是全文审校本身：不让 tests/conftest.py 把 run_step 换掉。
pytestmark = pytest.mark.full_review


def _units(n: int, *, block=("b",), parent=("p",), prefix="u", kind=labels.PARAGRAPH, text="原文第{0}句，内容比较长一些，用来凑够审校需要的字数，免得被当成很短的文档跳过不审，所以再多写几个字。"):
    return [
        ReviewUnit(
            id=f"{prefix}{i}",
            source=text.format(i),
            translation=f"Sentence number {i} of the source, which is somewhat longer.",
            block=block,
            parent=parent,
            kind=kind,
        )
        for i in range(n)
    ]


class FakeEngine:
    engine_name = "fake/reviewer"

    def __init__(self, answer):
        self.answer = answer
        self.calls: list[dict] = []

    def chat(self, system_prompt, user):
        payload = json.loads(user)
        self.calls.append(payload)
        value = self.answer(payload) if callable(self.answer) else self.answer
        if isinstance(value, Exception):
            raise value
        return json.dumps(value, ensure_ascii=False)

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {text: "" for text in texts}


# ── 切窗口 ──


def test_windows_respect_item_and_char_limits_and_carry_context():
    units = _units(25)
    windows, long_skipped = fr.build_windows(units)
    assert long_skipped == 0
    assert [len(w.units) for w in windows] == [10, 10, 5]
    assert windows[0].before == [] and windows[0].after.id == "u10"
    assert [u.id for u in windows[1].before] == ["u8", "u9"]
    assert windows[2].after is None
    small = fr.build_windows(units, WindowSize(max_items=40, max_chars=200))[0]
    assert all(w.size() <= 200 or len(w.units) == 1 for w in small)


def test_short_sections_merge_under_same_parent_but_not_across_parents():
    a = _units(2, block=("s1",), parent=("ch1",), prefix="a")
    b = _units(2, block=("s2",), parent=("ch1",), prefix="b")
    c = _units(2, block=("s3",), parent=("ch2",), prefix="c")
    windows, _ = fr.build_windows(a + b + c)
    assert [[u.id for u in w.units] for w in windows] == [["a0", "a1", "b0", "b1"], ["c0", "c1"]]


def test_whole_block_mode_keeps_each_block_whole():
    units = _units(30, block=("x",)) + _units(4, block=("y",), prefix="y")
    windows, _ = fr.build_windows(units, WindowSize(whole_block=True))
    assert [len(w.units) for w in windows] == [30, 4]


def test_short_table_cells_and_empty_translations_stay_out():
    cells = [
        ReviewUnit("c1", "合", "Closed", kind=labels.TABLE_CELL),
        ReviewUnit("c2", "断路器在检修期间必须保持分闸状态并挂牌上锁。", "The breaker shall stay open and locked out during maintenance.", kind=labels.TABLE_CELL),
        ReviewUnit("c3", "没有译文的一条", ""),
    ]
    windows, _ = fr.build_windows(cells)
    assert [u.id for w in windows for u in w.units] == ["c2"]


def test_a_huge_unit_is_skipped_not_reviewed():
    huge = ReviewUnit("h", "很" * 4000, "very " * 4000)
    windows, long_skipped = fr.build_windows([*_units(3), huge])
    assert long_skipped == 1
    assert all(u.id != "h" for w in windows for u in w.units)


# ── 把关 ──


def test_gate_rules():
    unit = ReviewUnit("1", "第 3 条 承包商应在 7 日内提交。", "Article 3: The <g1>Contractor</g1> shall submit within 7 days.",
                      terms=(("承包商", "Contractor"),))
    ok = "Article 3: The <g1>Contractor</g1> shall submit it within 7 days."
    assert fr.gate_change(unit, ok) == ""
    assert "数字" in fr.gate_change(unit, ok.replace("7", "8"))
    assert "标记" in fr.gate_change(unit, ok.replace("<g1>", ""))
    assert "术语" in fr.gate_change(unit, "Article 3: The <g1>Builder</g1> shall submit it within 7 days.")
    assert "长度" in fr.gate_change(unit, ok + " " + "And more words follow here. " * 10)
    assert "标点" in fr.gate_change(unit, unit.translation + " ")
    assert fr.gate_change(unit, ok, rule_problem=lambda s, t: "rule says no" if " it " in t else "") == "rule says no"
    # 改前就有同样问题的不算新问题
    assert fr.gate_change(unit, ok, rule_problem=lambda s, t: "same") == ""


def test_gate_keeps_line_count():
    unit = ReviewUnit("1", "甲\n乙", "First line\nSecond line")
    assert "行数" in fr.gate_change(unit, "First line and the second line")


# ── 整个流程 ──


def _change(id_, translation, kind="指代"):
    return {"id": id_, "type": kind, "reason": "指代接错", "translation": translation}


def test_adopts_good_change_and_ignores_readonly_unknown_and_other_kinds():
    units = _units(10)
    units[1] = ReviewUnit("ro", units[1].source, units[1].translation, block=("b",), parent=("p",), editable=False)

    def answer(payload):
        return {"changes": [
            _change("1", "Sentence number 0 of the source, which is a bit longer."),
            _change("2", "Readonly must not change, sentence number 1."),
            _change("99", "nope"),
            _change("3", "Sentence number 2 of the source, which is rather longer.", kind="润色"),
        ]}

    engine = FakeEngine(answer)
    result = fr.run_full_review(units, engine=engine, source_lang="zh", target_lang="en")
    assert set(result.adopted) == {"u0"}
    assert result.adopted["u0"].translation.endswith("a bit longer.")
    assert [o.problem for o in result.rejected] == ["问题类型不归审校管"]
    payload = engine.calls[0]
    assert payload["items"][1]["readonly"] is True


def test_failed_request_leaves_translations_and_counts_window():
    units = _units(12)
    engine = FakeEngine(RuntimeError("boom"))
    result = fr.run_full_review(units, engine=engine, source_lang="zh", target_lang="en")
    assert result.failed == result.windows == 2
    assert result.adopted == {}


def test_bad_json_counts_as_failed():
    engine = FakeEngine(lambda payload: None)
    engine.chat = lambda s, u: "not json"
    result = fr.run_full_review(_units(5), engine=engine, source_lang="zh", target_lang="en")
    assert result.failed == 1 and result.adopted == {}


def test_too_many_changes_splits_then_drops():
    units = _units(10)

    def everything(payload):
        return {"changes": [_change(item["id"], item["translation"].replace("Sentence", "Phrase")) for item in payload["items"]]}

    result = fr.run_full_review(units, engine=FakeEngine(everything), source_lang="zh", target_lang="en")
    assert result.split == 1 and result.dropped == 2
    assert result.adopted == {}


def test_too_many_on_first_try_but_fine_after_split():
    units = _units(10)
    calls = {"n": 0}

    def answer(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"changes": [_change(i["id"], i["translation"].replace("Sentence", "Phrase")) for i in payload["items"]]}
        first = payload["items"][0]
        return {"changes": [_change(first["id"], first["translation"].replace("somewhat", "a little"))]}

    result = fr.run_full_review(units, engine=FakeEngine(answer), source_lang="zh", target_lang="en")
    assert result.split == 1 and result.dropped == 0
    assert set(result.adopted) == {"u0", "u5"}


def test_gate_failure_revises_once_then_keeps_original():
    units = _units(5)
    answer = {"changes": [_change("1", "Sentence number 9 of the source, which is somewhat longer.")]}
    revised = []

    def revise(unit, reason):
        revised.append(unit.id)
        return "Sentence number 0 of the source, now fixed and somewhat longer."

    result = fr.run_full_review(units, engine=FakeEngine(answer), source_lang="zh", target_lang="en", revise=revise)
    assert revised == ["u0"]
    assert result.adopted["u0"].status == fr.REVISED

    result = fr.run_full_review(units, engine=FakeEngine(answer), source_lang="zh", target_lang="en",
                                revise=lambda unit, reason: "Sentence number 7, still wrong number.")
    assert result.adopted == {}
    assert result.rejected[0].problem == "数字和改前不一致"


def test_stop_skips_everything():
    result = fr.run_full_review(_units(5), engine=FakeEngine({"changes": []}), source_lang="zh", target_lang="en",
                                should_stop=lambda: True)
    assert result.reviewed == 0 and result.adopted == {}


def test_short_document_not_reviewed():
    engine = FakeEngine({"changes": []})
    result = fr.run_full_review(_units(2), engine=engine, source_lang="zh", target_lang="en")
    assert result.skipped_reason == "too_short" and engine.calls == []


def test_occurrences_and_terms_reach_the_model():
    units = _units(5)
    units[0] = ReviewUnit("u0", units[0].source, units[0].translation, block=("b",), parent=("p",), occurrences=3,
                          terms=(("原文", "source"),))
    engine = FakeEngine({"changes": []})
    fr.run_full_review(units, engine=engine, source_lang="zh", target_lang="en", document_note="施工规范")
    payload = engine.calls[0]
    assert payload["items"][0]["occurs"] == 3
    assert payload["terms"] == [{"source": "原文", "translation": "source"}]
    assert payload["document_note"] == "施工规范"


# ── 小测验 ──


def _quiz_engine(correct: bool):
    """correct=True：每道错题都指出那一条；False：每道题都改第一条（错题多半查不出、没错的全误改）。"""
    wrong_by_source = {
        item.pairs[item.wrong][0]: str(item.wrong + 1) for item in review_quiz.QUIZ if item.wrong is not None
    }

    def answer(payload):
        for item in payload["items"]:
            if correct and item["source"] in wrong_by_source:
                return {"changes": [_change(item["id"], item["translation"] + " (fixed)")]}
        if correct:
            return {"changes": []}
        first = payload["items"][0]
        return {"changes": [_change(first["id"], first["translation"] + " x")]}

    return FakeEngine(answer)


def test_quiz_passes_good_model_and_blocks_bad_one(tmp_path, monkeypatch):
    monkeypatch.setattr(review_quiz, "_path", lambda: tmp_path / "review_quiz.json")
    good = _quiz_engine(True)
    ok, record = review_quiz.model_can_review(good)
    assert ok is True and record["found"] == 8 and record["misfired"] == 0
    calls = len(good.calls)
    assert review_quiz.model_can_review(good)[0] is True
    assert len(good.calls) == calls  # 记住了，不再测

    bad = _quiz_engine(False)
    bad.engine_name = "fake/bad"
    ok, record = review_quiz.model_can_review(bad)
    assert ok is False and record["misfired"] == 4


def test_quiz_unfinished_is_not_stored(tmp_path, monkeypatch):
    monkeypatch.setattr(review_quiz, "_path", lambda: tmp_path / "review_quiz.json")
    monkeypatch.setattr(review_quiz, "RETRY_DELAYS", (0.01, 0.01))
    engine = FakeEngine(RuntimeError("offline"))
    assert review_quiz.model_can_review(engine) == (None, None)
    assert not (tmp_path / "review_quiz.json").exists()


def test_quiz_record_expires(tmp_path, monkeypatch):
    monkeypatch.setattr(review_quiz, "_path", lambda: tmp_path / "review_quiz.json")
    engine = _quiz_engine(True)
    review_quiz.model_can_review(engine)
    import time

    assert review_quiz.stored_result(engine, now=time.time() + 31 * 86400) is None


@pytest.mark.parametrize("item", review_quiz.QUIZ)
def test_quiz_items_are_sane(item):
    assert len(item.pairs) >= 3
    assert item.wrong is None or 0 <= item.wrong < len(item.pairs)


# ── 接进流程的那一步（core.full_review_step） ──


def _order(texts, block=("f", 0)):
    from core.unit_order import UnitOrder

    order = UnitOrder()
    for text in texts:
        order.add(text, file=0, block=block, parent=("f",), kind=labels.PARAGRAPH)
    return order


def test_step_applies_adopted_change_and_respects_readonly_and_skip(tmp_path, monkeypatch):
    from core import full_review_step

    monkeypatch.setattr(review_quiz, "_path", lambda: tmp_path / "review_quiz.json")
    texts = [f"第{i}段原文，内容比较长一些，用来凑够审校需要的字数，免得被当成很短的文档跳过。" for i in range(8)]
    translations = {t: f"Paragraph {i} of the source text, long enough to be reviewed here." for i, t in enumerate(texts)}
    quiz = _quiz_engine(True)

    def answer(payload):
        if any(item["source"] in translations for item in payload["items"]):
            items = payload["items"]
            return {"changes": [_change(item["id"], item["translation"].replace("long enough", "quite long enough"))
                                for item in items]}
        return quiz.answer(payload)

    engine = FakeEngine(answer)
    logs = []
    result = full_review_step.run_step(
        engine=engine, translations=translations, unit_order=_order(texts),
        readonly={texts[0]}, skip={texts[1]}, source_lang="zh", target_lang="en",
        log=lambda level, message: logs.append(message),
    )
    # 8 条里 1 条只读、1 条跳过：剩 6 条可改，全要改（超过三成）→ 对半切开后每半 2 条都要改 → 丢掉
    assert result.adopted == {}
    assert all("quite" not in value for value in translations.values())

    def one_change(payload):
        if any(item["source"] in translations for item in payload["items"]):
            for item in payload["items"]:
                if item.get("readonly"):
                    continue
                return {"changes": [_change(item["id"], item["translation"].replace("long enough", "quite long enough"))]}
            return {"changes": []}
        return quiz.answer(payload)

    engine = FakeEngine(one_change)
    result = full_review_step.run_step(
        engine=engine, translations=translations, unit_order=_order(texts),
        readonly={texts[0]}, skip={texts[1]}, source_lang="zh", target_lang="en",
    )
    assert list(result.adopted_by_source()) == [texts[2]]
    assert "quite long enough" in translations[texts[2]]
    assert "quite" not in translations[texts[0]] and "quite" not in translations[texts[1]]
    sent = [p for p in engine.calls if any(i["source"] in translations for i in p["items"])]
    assert all(texts[1] not in [i["source"] for i in p["items"]] for p in sent)


def test_step_skips_when_model_fails_quiz(tmp_path, monkeypatch):
    from core import full_review_step

    monkeypatch.setattr(review_quiz, "_path", lambda: tmp_path / "review_quiz.json")
    texts = [f"第{i}段原文，内容比较长一些，用来凑够审校需要的字数，免得被当成很短的文档跳过。" for i in range(8)]
    translations = {t: f"Paragraph {i}, long enough to be reviewed here." for i, t in enumerate(texts)}
    before = dict(translations)
    bad = _quiz_engine(False)
    logs = []
    result = full_review_step.run_step(
        engine=bad, translations=translations, unit_order=_order(texts), source_lang="zh", target_lang="en",
        log=lambda level, message: logs.append((level, message)),
    )
    assert result.skipped_reason == "quiz_failed"
    assert translations == before
    assert logs and logs[0][0] == "WARN"


# ── 中转站忙时的小测验（2026-12-03：尺子 12 份里 9 份因为小测验没跑完而没审） ──


def _flaky(engine, fail_first: int, exc: Exception):
    """每道题的前 ``fail_first`` 次请求都失败（按题目第一条原文计数）。"""
    seen: dict[str, int] = {}
    answer = engine.answer

    def flaky(payload):
        key = payload["items"][0]["source"]
        seen[key] = seen.get(key, 0) + 1
        if seen[key] <= fail_first:
            return exc
        return answer(payload)

    engine.answer = flaky
    return engine


def test_quiz_retries_failed_requests_then_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(review_quiz, "_path", lambda: tmp_path / "review_quiz.json")
    monkeypatch.setattr(review_quiz, "RETRY_DELAYS", (0.01, 0.01))
    engine = _flaky(_quiz_engine(True), 2, ConnectionError("502 Bad Gateway"))
    ok, record = review_quiz.model_can_review(engine)
    assert ok is True and record["found"] == 8 and "unanswered" not in record
    assert len(engine.calls) == 12 * 3


def test_quiz_partial_answers_decide_when_outcome_is_settled(tmp_path, monkeypatch):
    monkeypatch.setattr(review_quiz, "_path", lambda: tmp_path / "review_quiz.json")
    monkeypatch.setattr(review_quiz, "RETRY_DELAYS", ())
    good = _quiz_engine(True)
    dead = {review_quiz.QUIZ[0].pairs[0][0], review_quiz.QUIZ[1].pairs[0][0]}  # 两道错题一直答不成
    inner = good.answer
    good.answer = lambda payload: RuntimeError("502") if payload["items"][0]["source"] in dead else inner(payload)
    ok, record = review_quiz.model_can_review(good)
    assert ok is True and record["found"] == 6 and record["unanswered"] == 2


def test_quiz_partial_answers_unsettled_stays_unknown():
    result = review_quiz.QuizResult(found=4, misfired=0, wrong_total=6, clean_total=4, complete=False, missing_wrong=2)
    assert result.verdict is None
    assert review_quiz.QuizResult(4, 0, 8, 2, False, 0, 2).verdict is False
    assert review_quiz.QuizResult(5, 1, 8, 3, False, 0, 1).verdict is None
    assert review_quiz.QuizResult(5, 0, 8, 3, False, 0, 1).verdict is True
    assert review_quiz.QuizResult(8, 2, 8, 3, False, 0, 1).verdict is False


def test_quiz_unfinished_reuses_expired_result(tmp_path, monkeypatch):
    monkeypatch.setattr(review_quiz, "_path", lambda: tmp_path / "review_quiz.json")
    monkeypatch.setattr(review_quiz, "RETRY_DELAYS", ())
    good = _quiz_engine(True)
    review_quiz.model_can_review(good)
    data = json.loads((tmp_path / "review_quiz.json").read_text(encoding="utf-8"))
    data[good.engine_name]["time"] -= 40 * 86400
    (tmp_path / "review_quiz.json").write_text(json.dumps(data), encoding="utf-8")
    good.answer = RuntimeError("offline")
    ok, record = review_quiz.model_can_review(good)
    assert ok is True and record["reused_stale"] is True


def test_quiz_runs_once_for_concurrent_tasks(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr(review_quiz, "_path", lambda: tmp_path / "review_quiz.json")
    engine = _quiz_engine(True)
    outcomes = []
    threads = [threading.Thread(target=lambda: outcomes.append(review_quiz.model_can_review(engine)[0])) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes == [True] * 4 and len(engine.calls) == 12


def test_step_warns_when_quiz_unfinished(tmp_path, monkeypatch):
    from core import full_review_step

    monkeypatch.setattr(review_quiz, "_path", lambda: tmp_path / "review_quiz.json")
    monkeypatch.setattr(review_quiz, "RETRY_DELAYS", ())
    texts = [f"第 {i} 条原文，内容足够长以便进入审校窗口。" for i in range(40)]
    translations = {text: f"Sentence {i} translated." for i, text in enumerate(texts)}
    logs = []
    result = full_review_step.run_step(
        engine=FakeEngine(RuntimeError("offline")),
        translations=translations,
        unit_order=_order(texts),
        source_lang="zh",
        target_lang="en",
        log=lambda level, message: logs.append((level, message)),
    )
    assert result is not None and result.skipped_reason == "quiz_unfinished"
    assert any(level == "WARN" and "全文审校这次没有做" in message for level, message in logs)
    assert full_review_step.report(result)["skipped_reason"] == "quiz_unfinished"


# ── 窗口没审成时再问（WINDOW_RETRY_DELAYS） ──


def _window_flaky(fail_first: int):
    attempts = {"n": 0}

    def answer(payload):
        attempts["n"] += 1
        if attempts["n"] <= fail_first:
            return RuntimeError("502 Bad Gateway")
        return {"changes": [_change("1", "Sentence number 0 of the source, which is a bit longer.")]}

    return FakeEngine(answer)


def test_window_without_retry_delays_is_asked_once(monkeypatch):
    monkeypatch.setattr(fr, "WINDOW_RETRY_DELAYS", ())
    engine = _window_flaky(1)
    result = fr.run_full_review(_units(5), engine=engine, source_lang="zh", target_lang="en")
    assert result.failed == 1 and result.adopted == {} and len(engine.calls) == 1


def test_window_retry_reviews_after_failures(monkeypatch):
    monkeypatch.setattr(fr, "WINDOW_RETRY_DELAYS", (0.01, 0.01))
    engine = _window_flaky(2)
    result = fr.run_full_review(_units(5), engine=engine, source_lang="zh", target_lang="en")
    assert result.failed == 0 and set(result.adopted) == {"u0"} and len(engine.calls) == 3


def test_window_retry_gives_up_after_the_last_try(monkeypatch):
    monkeypatch.setattr(fr, "WINDOW_RETRY_DELAYS", (0.01, 0.01))
    engine = _window_flaky(5)
    result = fr.run_full_review(_units(5), engine=engine, source_lang="zh", target_lang="en")
    assert result.failed == 1 and result.adopted == {} and len(engine.calls) == 3
