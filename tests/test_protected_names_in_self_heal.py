"""质量自愈的请求里不出现「保护片段」的名称；没能把问题完整告诉模型的，译文照用并标「需复核」。"""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from core.engine_dispatcher import TranslationBatchRunStats, translate_texts
from core.strong_retry import StrongRetry
from core.task_runner import TaskRunner
from core.text_translation_service import TranslationResults
from core.translation_core.rules_page import deterministic_qa as page_deterministic_qa
from core.translation_core.rules_qa import self_heal_deterministic_qa
from core.translation_core.rules_task import deterministic_qa as task_deterministic_qa
from core.user_rules.model import MODE_CONTAINS, MODE_REGEX
from core.user_rules.session import REASON_WITHHELD, RuleSession
from tests.test_protected_names_in_revisions import _active, _Engine, _parties, _protect


def _heal(source: str, draft: str, rules: RuleSession | None, engine, **options):
    with _active(rules):
        return self_heal_deterministic_qa(
            {source: draft}, target_lang="en", source_lang="zh", **{"engine": engine, "max_attempts": 1, **options}
        )


def test_the_fixed_wording_of_a_quality_hint_is_not_taken_for_a_name() -> None:
    """提示里的「工程物理单位」不是「中铁第四工程局」；括号里填进去的内容照样遮。"""
    source, engine = "中铁第四工程局设备 2 mm", _Engine("⟦R1⟧ device 2 mm")
    result = _heal(source, "中铁第四工程局 device 2", _protect("中铁第四工程局"), engine)
    assert result.fixed == {source: "中铁第四工程局 device 2 mm"} and not result.flagged
    assert "原文中的工程物理单位与数值（2 mm）" in engine.sent() and "中铁" not in engine.sent()


def test_self_heal_masks_every_request_including_the_stronger_model() -> None:
    engine, strong = _Engine("⟦R1⟧ device 4 mm"), _Engine("⟦R1⟧ device 2 mm")
    rules = _protect("ACME Corp", MODE_CONTAINS, ("ACME", "Not sent here."))
    result = _heal("ACME Corp 设备 2 mm", "ACME Corp device 3 mm", rules, engine, max_attempts=2,
                   strong_retry=StrongRetry(lambda: strong, model="strong"))
    assert result.fixed == {"ACME Corp 设备 2 mm": "ACME Corp device 2 mm"} and not result.flagged
    assert "上一版译文：⟦R1⟧ device 3 mm" in engine.sent() and len(strong.calls) == 1
    assert not re.search("ACME|Not sent", engine.sent() + strong.sent())
    assert [row["hits"] for row in rules.report()] == [0, 0]


def test_pages_healing_at_the_same_time_keep_their_own_requirements() -> None:
    """两段原文遮好以后一模一样：各自的附加要求不能串。"""
    rules = _protect("甲公司|乙公司", MODE_REGEX, ("甲公司", "STYLE-A"), ("乙公司", "STYLE-B"))
    engine = _Engine("⟦R1⟧ pump installation 25 mm")
    gate = threading.Barrier(2)

    def heal(name: str) -> str:
        def call(texts, prompt):
            gate.wait(10)
            return translate_texts(texts, engine, "en", f"{prompt}\nPAGE-{name}", 10, 1, review=False)

        source = f"{name}水泵安装 25 mm"
        return _heal(source, f"{name} pump installation 24 mm", rules, None, translate_fn=call).fixed[source]

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(heal, ["甲公司", "乙公司"])) == [f"{name} pump installation 25 mm" for name in ("甲公司", "乙公司")]
    styles = {(re.findall("PAGE-(.)", prompt)[0], *re.findall("STYLE-[AB]", prompt)) for _texts, prompt in engine.calls}
    assert styles == {("甲", "STYLE-A"), ("乙", "STYLE-B")}


def test_a_reordered_fix_in_excel_is_marked_and_stays_out_of_the_memory() -> None:
    source, same = "ALPHA向BRAVO付款 2 mm", "ALPHA设备 2 mm"
    engine = _Engine("⟦R2⟧ is paid by ⟦R1⟧ 2 mm", "⟦R1⟧ device 2 mm")
    marked: dict = {}
    session = SimpleNamespace(key_info_review={}, not_applied_texts=set)
    shell = SimpleNamespace(
        engine=engine, target_lang="en", source_lang="zh", stop_event=threading.Event(), log=lambda *_: None,
        settings=None, record_key_info=lambda _job, found: marked.update(found),
    )
    job = SimpleNamespace(
        shell=shell, prompt="SYSTEM", rate_limited=False, hits={}, marks={}, issues=[], term_session=session,
        translations={source: "ALPHA pays BRAVO 3 mm", same: "ALPHA device 3 mm"},
    )
    with _active(_parties()), pytest.MonkeyPatch.context() as patch:
        patch.setattr("core.translation_core.rules_task._reviewed_sources", lambda _job: set())
        patch.setattr("core.strong_retry.strong_retry_for", lambda *_a, **_k: None)
        task_deterministic_qa(job)
    assert job.translations == {source: "BRAVO is paid by ALPHA 2 mm", same: "ALPHA device 2 mm"}
    assert list(marked) == [source]
    runner = SimpleNamespace(_term_session=session)
    assert [TaskRunner._smart_skips_tm(runner, text) for text in (source, same)] == [True, False]


def _healed_row(source: str, draft: str, rules: RuleSession, engine: _Engine, **options) -> dict:
    row = {"source_text": source, "model_input": source, "translation": draft,
           "translation_source": "model", "decision": "write", "decision_reason": "model_translation"}

    def translate(texts, prompt):
        stats = TranslationBatchRunStats()
        found = translate_texts(texts, engine, "en", prompt, 10, 1, stats=stats, **options)
        return TranslationResults(found, drafts=stats.review_drafts, withheld=stats.withheld_sources)

    job = SimpleNamespace(
        to_model=[row], target_lang="en", source_lang="zh", strong_retry=None, prompt="SYSTEM", log=None,
        translate=translate, fmt=SimpleNamespace(clean_text=str, norm_text=str),
    )
    with _active(rules):
        page_deterministic_qa(job)
    return row


@pytest.mark.parametrize(("reply", "listed"), [("⟦R2⟧ is paid by ⟦R1⟧ 2 mm", True), ("⟦R1⟧ pays ⟦R2⟧ 2 mm", False)])
def test_a_pdf_page_writes_a_reordered_fix_and_lists_it(reply, listed) -> None:
    row = _healed_row("ALPHA向BRAVO付款 2 mm", "ALPHA pays BRAVO 3 mm", _parties(), _Engine(reply), review=False)
    assert row["decision"] == "write" and row["translation"].endswith("2 mm")
    assert ("key_info_review" in row) is listed


def test_a_note_hidden_in_a_revision_inside_the_page_heal_is_listed() -> None:
    """自愈的回答又被复查、改稿：里面遮掉了一部分意见，这一行也要列复核。"""
    engine = _Engine("⟦R1⟧ supplies pumps 2 mm", "⟦R1⟧ supplies 3 pumps 2 mm", reason="ACME 供货的台数没有译出")
    row = _healed_row(
        "由ACME Corp供货3台水泵 2 mm", "ACME Corp supplies 3 pumps 4 mm", _protect("ACME Corp"), engine, item_retries=1
    )
    assert (row["translation"], row["key_info_review"]) == ("ACME Corp supplies 3 pumps 2 mm", REASON_WITHHELD)


def test_a_note_hidden_in_an_earlier_round_is_still_listed() -> None:
    """第一轮自愈里面改稿时遮掉了意见、没改好；第二轮只改对了数字，仍要列复核。"""
    engine = _Engine("⟦R1⟧ supplies pumps 2 mm", "⟦R1⟧ supplies 3 pumps 5 mm", "⟦R1⟧ supplies 3 pumps 2 mm",
                     reason="ACME 供货的台数没有译出")
    row = _healed_row(
        "由ACME Corp供货3台水泵 2 mm", "ACME Corp supplies 3 pumps 4 mm", _protect("ACME Corp"), engine, item_retries=1
    )
    assert (row["translation"], row.get("key_info_review")) == ("ACME Corp supplies 3 pumps 2 mm", REASON_WITHHELD)


def test_a_long_paragraph_split_after_the_rule_stopped_leaves_no_marker() -> None:
    """长段触发上下文超限、拆成两段再发，这时规则正好停用：标记没换回来，这一轮不算，下一轮重译。"""
    source, rules = "由ACME Corp供货3台水泵 2 mm。" + "水泵安装前应检查基础。" * 70, _protect("ACME Corp")
    draft = "ACME Corp supplies 3 pumps 4 mm." + " Check the base." * 70
    engine = _Engine("⟦R1⟧ supplies 3 pumps 2 mm." + " Check the base." * 35)
    answer = engine.translate_batch

    def overflow_first(texts, *args, **kwargs):
        if not engine.calls:
            engine.calls.append((list(texts), ""))
            rules._disable(rules.rules[0], "运行超时")
            raise RuntimeError("maximum context length exceeded")
        return answer(texts, *args, **kwargs)

    engine.translate_batch = overflow_first
    row = _healed_row(source, draft, rules, engine, review=False)
    assert [len(texts[0]) for texts, _prompt in engine.calls] == [787, 396, 396, 787]
    assert row["translation"].startswith("ACME Corp supplies 3 pumps 2 mm.") and "⟦R" not in row["translation"]
    assert row["key_info_review"] == REASON_WITHHELD
