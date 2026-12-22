"""同一文件流程的同块上下文（流程通用化 11）。"""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core import tm_manager
from core.context_pack import CONTEXT_NOTE
from core.formats.pdf.pdf_reflow_core import translate_paragraphs
from core.internal_switches import FILE_CONTEXT_PACK, env_name
from core.prompt_cache import split_system
from core.translation_core.job import FileJob
from core.translation_core.rules_text import (
    _safe_context_text,
    file_context_pack,
    review_neighbours,
)
from core.user_rules.model import KIND_KEEP, KIND_PROTECT, MODE_EQUALS, MODE_REGEX
from core.user_rules.session import activate, deactivate
from tests.test_pdf_reflow_core import _service, _zh
from tests.test_user_rules import rule, session
from translator_adapter import TextUnit


def _job(units: list[TextUnit], *, hits: dict[str, str] | None = None) -> FileJob:
    job = FileJob(
        shell=SimpleNamespace(),
        index=0,
        item=SimpleNamespace(),
        path=Path("flow.txt"),
        units=units,
    )
    job.sent = {unit.id: unit.text for unit in units}
    job.texts = list(dict.fromkeys(job.sent.values()))
    job.prompt = "固定指令"
    job.session = SimpleNamespace(hits=hits or {})
    return job


def _attach(job: FileJob) -> None:
    with patch.dict("os.environ", {env_name(FILE_CONTEXT_PACK): "1"}):
        review_neighbours(job)
        file_context_pack(job)


@pytest.mark.parametrize("blocks", [("", ""), ("page-a", ""), ("", "page-b")])
def test_missing_block_leaves_the_file_flow_unchanged(blocks: tuple[str, str]) -> None:
    job = _job([TextUnit("a", "前文", context="第 1 页", block=blocks[0]),
                TextUnit("b", "后文", block=blocks[1])])
    review_neighbours(job)
    before = job.review_contexts.copy()

    _attach(job)

    assert job.context_pack is None
    assert job.prompt == "固定指令"
    assert job.review_contexts == before


def test_repeated_source_in_different_blocks_has_no_first_occurrence_neighbours() -> None:
    job = _job(
        [
            TextUnit("a", "前文", block="chapter-a"),
            TextUnit("b", "同词", block="chapter-a"),
            TextUnit("c", "后文", block="chapter-a"),
            TextUnit("d", "同词", block="chapter-b"),
            TextUnit("e", "另一个章节", block="chapter-b"),
        ]
    )

    _attach(job)

    block = job.context_pack.block(["同词"])
    assert job.context_pack.facts("同词").count == 2
    assert block == ""
    assert "前文" not in block
    assert "后文" not in block
    assert "另一个章节" not in block


def test_context_contains_safe_memory_hits_and_filters_protected_neighbours() -> None:
    job = _job(
        [
            TextUnit("a", "已有术语", block="good"),
            TextUnit("b", "目标", block="good"),
            TextUnit("c", "第3项", block="unsafe"),
            TextUnit("d", "⟦1⟧", block="unsafe", protected=["代码"]),
            TextUnit("e", "00:01:02", block="unsafe"),
            TextUnit("f", "安全目标", block="unsafe"),
        ],
        hits={"已有术语": "Known term"},
    )

    _attach(job)

    good = job.context_pack.block(["目标"])
    assert "已有术语" in good
    assert "已定译文：Known term" in good

    unsafe = job.context_pack.block(["安全目标"])
    assert "第3项" not in unsafe
    assert "⟦1⟧" not in unsafe
    assert "00:01:02" not in unsafe
    assert "已有术语" in job.review_contexts["目标"]
    assert "Known term" in job.review_contexts["目标"]
    assert "安全目标" not in job.review_contexts


def test_disabled_switch_does_not_attach_a_context_pack() -> None:
    job = _job([TextUnit("a", "前文", block="b")])

    with patch.dict("os.environ", {"TRANSLATOR_SWITCH_FILE_CONTEXT_PACK": "0"}):
        file_context_pack(job)

    assert job.context_pack is None
    assert job.prompt == "固定指令"


@pytest.mark.parametrize("unsafe", [
    "第3项", "第\u2163项", "第一项", "面积 2500 m²", "PIN", "part_code", "A-B", "a - b",
    "{name}", "{{name}}", "${name}", "%s", "⟦secret⟧", "<secret>", "`secret`",
    "=SUM(A:B)", "alpha = beta", "α + β", "00:01:02 --> 00:01:05",
    "https://example.org", "C:\\secret\\file", "/secret/file", "name@example.org",
    "使用PIN码。", "采用型号A-B。", "sin(x)", "α-β", "www.example.org", ":username",
    "使用函数sin（x）", "请访问example.org", "参数:username", "α – β",
])
def test_unsafe_neighbours_and_memory_translations_are_not_exposed(unsafe: str) -> None:
    assert not _safe_context_text(unsafe)
    job = _job([TextUnit("a", "Farther neighbour", block="b"),
                TextUnit("b", unsafe, block="b"),
                TextUnit("c", "Target paragraph", block="b"),
                TextUnit("d", "Known neighbour", block="b")],
               hits={"Known neighbour": unsafe})
    _attach(job)
    rendered = job.context_pack.block(["Target paragraph"])
    review = job.review_contexts.get("Target paragraph", "")
    for context in (rendered, review):
        assert unsafe not in context
        assert "Farther neighbour" not in context
        assert "Known neighbour" in context
        assert "已定译文" not in context


@pytest.mark.parametrize("protected", [False, True])
def test_protected_and_skipped_units_break_adjacency(protected: bool) -> None:
    barrier = TextUnit("b", "An ordinary company name", block="b",
                       protected=["company"] if protected else [], locked=not protected)
    job = _job([TextUnit("a", "Farther neighbour", block="b"), barrier,
                TextUnit("c", "Target paragraph", block="b"),
                TextUnit("d", "Near neighbour", block="b")])
    if not protected:
        del job.sent[barrier.id]
        job.texts.remove(barrier.text)
    _attach(job)
    for context in (job.context_pack.block(["Target paragraph"]), job.review_contexts["Target paragraph"]):
        assert "Near neighbour" in context
        assert "Farther neighbour" not in context
        assert barrier.text not in context


def test_user_rule_protection_filters_neighbours_and_memory_translations() -> None:
    rules = session(rule(KIND_PROTECT, "Private phrase"))
    job = _job([TextUnit("a", "Farther neighbour", block="b"),
                TextUnit("b", "Private phrase inside prose", block="b"),
                TextUnit("c", "Target paragraph", block="b"),
                TextUnit("d", "Known neighbour", block="b")],
               hits={"Known neighbour": "Private phrase in translation"})
    with patch("core.translation_core.rules_text.current_rules", return_value=rules):
        _attach(job)

    for context in (job.context_pack.block(["Target paragraph"]), job.review_contexts["Target paragraph"]):
        assert "Known neighbour" in context
        assert "Private phrase" not in context
        assert "Farther neighbour" not in context
        assert "已定译文" not in context


@pytest.mark.parametrize("mode", [MODE_EQUALS, MODE_REGEX])
def test_keep_is_a_barrier_before_dispatch_without_changing_rule_counts(mode: str) -> None:
    rules = session(rule(KIND_KEEP, "Private phrase", mode), rule(KIND_PROTECT, "Secret"))
    job = _job([TextUnit(str(i), text, block="page") for i, text in enumerate(
        ["Left paragraph", "Private phrase", "Right paragraph", "Known neighbour", "Secret text"]
    )], hits={"Known neighbour": "Private phrase", "Private phrase": "Hidden translation"})
    token = activate(rules)
    try:
        _attach(job)
        assert not rules.kept
        assert [row["hits"] for row in rules.report()] == [0, 0]
        engine = _RecordingEngine()
        service = _service(engine)
        service.rate = replace(service.rate, batch_items=1, concurrency=1, item_retry=0)
        service.translate(job.texts, prompt=job.prompt, context_pack=job.context_pack,
                          review_contexts=job.review_contexts)
        assert [row["hits"] for row in rules.report()] == [1, 1]
    finally:
        deactivate(token)
    assert len(engine.calls) == 4
    assert "Known neighbour" in job.review_contexts["Right paragraph"]
    assert "Left paragraph" not in job.review_contexts["Right paragraph"]
    assert "Left paragraph" not in job.review_contexts
    for value in (str(engine.calls), str(job.review_contexts)):
        assert all(fragment not in value for fragment in ("Private phrase", "Hidden translation", "Secret"))


def test_all_repeated_occurrences_break_adjacency_even_in_the_same_block() -> None:
    job = _job([TextUnit("a", "Repeated term", block="a"),
                TextUnit("b", "First meaning", block="a"),
                TextUnit("c", "Repeated term", block="a"),
                TextUnit("d", "Second meaning", block="a"),
                TextUnit("e", "Local neighbour", block="a")],
               hits={"Repeated term": "Saved meaning"})
    _attach(job)
    assert job.context_pack.block(["Repeated term"]) == ""
    assert "Repeated term" not in job.review_contexts
    context = job.context_pack.block(["Second meaning"])
    assert "Local neighbour" in context
    assert "First meaning" not in context
    assert "Repeated term" not in context
    assert "Saved meaning" not in context


def test_noncontiguous_blocks_and_parent_ids_are_not_used_as_prose() -> None:
    job = _job([TextUnit("a", "Earlier paragraph", block="opaque-secret", parent="secret-parent"),
                TextUnit("b", "Other chapter", block="another"),
                TextUnit("c", "Target paragraph", block="opaque-secret", parent="secret-parent"),
                TextUnit("d", "Local neighbour", block="opaque-secret", parent="secret-parent")])
    _attach(job)
    context = job.context_pack.block(["Target paragraph"])
    assert "Local neighbour" in context
    assert all(text not in context for text in ("Earlier paragraph", "Other chapter", "opaque-secret", "secret-parent"))
    assert job.context_pack.block(["Other chapter", "Target paragraph"]) == ""


def test_parent_change_breaks_the_block() -> None:
    job = _job([TextUnit("a", "Other chapter", block="shared", parent="a"),
                TextUnit("b", "Target paragraph", block="shared", parent="b"),
                TextUnit("c", "Local neighbour", block="shared", parent="b")])
    _attach(job)
    assert "Other chapter" not in job.review_contexts["Target paragraph"]


def test_safe_multilingual_prose_and_memory_remain_in_the_volatile_prompt() -> None:
    for text in ("Check the anchors.", "Vérifier les ancrages.", "检查锚固。", "Ve\u0301rifier les ancrages."):
        assert _safe_context_text(text)
    job = _job([TextUnit("a", "Check the anchors.", block="a"),
                TextUnit("b", "Check the beams.", block="a")],
               hits={"Check the anchors.": "检查锚固。"})
    _attach(job)
    captured = []
    engine = SimpleNamespace(translate_batch=lambda texts, target, prompt, source_lang: captured.append(prompt))
    job.context_pack.wrap(engine).translate_batch(["Check the beams."], "zh", job.prompt)
    stable, volatile = split_system(captured[0])
    assert CONTEXT_NOTE in volatile and CONTEXT_NOTE not in stable
    assert "Check the anchors." not in stable
    assert "Check the anchors." in volatile and "检查锚固。" in volatile
    assert not job.context_pack.skeleton_first


def test_singletons_and_empty_jobs_do_not_add_prompt_tokens() -> None:
    for units in ([], [TextUnit("a", "One paragraph", block="a")]):
        job = _job(units)
        _attach(job)
        assert job.prompt == "固定指令"


class _RecordingEngine:
    engine_name = "openai/fake"

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str]] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="en"):
        self.calls.append((list(texts), system_prompt))
        return {text: _zh(text) for text in texts}

    def chat(self, system, user):
        raise AssertionError("Context must not issue another request")


def test_dispatcher_keeps_batches_and_request_count_with_skeleton_switch_enabled(tmp_path) -> None:
    job = _job([TextUnit("a", "Check the anchors.", block="a", kind="heading"),
                TextUnit("b", "Check the beams.", block="a"),
                TextUnit("c", "Other chapter.", block="b"),
                TextUnit("d", "Other paragraph.", block="b")])
    _attach(job)
    engine = _RecordingEngine()
    service = _service(engine)
    service.rate = replace(service.rate, batch_items=3, concurrency=1, item_retry=0)
    baseline = service.translate(job.texts, prompt="固定指令")
    before = list(engine.calls)
    engine.calls.clear()
    with patch.dict("os.environ", {"TRANSLATOR_SWITCH_SKELETON_FIRST": "1"}):
        after = service.translate(job.texts, prompt=job.prompt, context_pack=job.context_pack)
    assert dict(after) == dict(baseline)
    assert [call[0] for call in engine.calls] == [call[0] for call in before]
    assert len(engine.calls) == 2
    assert "本批的前后文（" not in engine.calls[0][1]
    assert "Other chapter." in split_system(engine.calls[1][1])[1]


def test_service_omits_optional_dispatcher_argument_for_other_flows() -> None:
    service = _service(_RecordingEngine())
    with patch("core.text_translation_service.engine_dispatcher.translate_texts", return_value={}) as translate:
        service.translate(["Source paragraph"])
    assert "context_pack" not in translate.call_args.kwargs
    assert "unit_order" not in translate.call_args.kwargs


def test_pdf_reflow_keeps_pages_formulas_styles_and_request_count(tmp_path) -> None:
    paragraphs = ["Check the anchors.", "Check the beams.", "See <style id='2'>Table {v1}</style>.",
                  "Read the document.", "Sign the document."]
    outcomes, calls = [], []
    for enabled in (False, True):
        root = tmp_path / str(enabled)
        engine = _RecordingEngine()
        service = _service(engine)
        service.rate = replace(service.rate, batch_items=1, concurrency=1, item_retry=0)
        with patch.dict("os.environ", {env_name(FILE_CONTEXT_PACK): str(int(enabled))}), \
                patch.object(tm_manager, "DB_PATH", root / "tm.db"), \
                patch.object(tm_manager, "BACKUPS_DIR", root / "backups"):
            root.mkdir()
            tm_manager.init_db()
            outcome = translate_paragraphs(
                paragraphs, name="two.pdf", source_path=root / "two.pdf", work_dir=root / "core",
                service=service, term_memory=service.term_memory(), target_lang="zh", source_lang="en",
                extra_rules="", stop_event=threading.Event(), log=lambda *_: None, progress=lambda _: None,
                wait_if_paused=lambda: True, add_api_calls=lambda _: None,
                page_numbers=[1, 1, 1, 2, 2], document_profile="",
            )
            outcomes.append(outcome)
            calls.append(list(engine.calls))
    assert outcomes[0] == outcomes[1]
    assert [call[0] for call in calls[0]] == [call[0] for call in calls[1]]
    assert len(calls[0]) == 5
    context = [split_system(prompt)[1] for _, prompt in calls[1]]
    assert "Check the beams." in context[0]
    assert "Read the document." not in context[1]
    assert "本批的前后文（" not in context[2]
    assert "Sign the document." in context[3]
    assert all("{v1}" not in text and "⟦" not in text and "<style" not in text for text in context)


@pytest.mark.parametrize("unsafe", [
    "请输入PIN码。", "请确认型号A-B。", "保护设备A3B12。", "铭牌代号ABCD。", "请输入ＰＩＮ码。",
    "型号ＡＢＣＤ。", "代号ＡＢＣ。", "代号ＰIＮ。", "代号ＡＢ１２。", "设备ＸＹＺ。", "代号A.B.C。",
    "α-β", "sin(x)", "α – β", "tan（θ）", "=SUM(A1:B5)", "x²+y²", "x=y", "Use ΔT = T₂ − T₁.",
    "f(x) = x+1", "Area πr²", "x + y", "α−β", "A × B", "xⁿ",
    "www.example.org", "http://example.com", "https://例子.测试/路径", "example.org?name=query",
    "www。example。org", "www．example．org", "https：//example.org", "example.org.", "https://用户:密码@例子.测试/",
    "person@example.org", "a+b@sub.example.org", "人名＠例子。中国", "xx@domain", "名@example.cn",
    "${name}", "{name}", "{{ name }}", "{0}", "{1:02d}", "$1", "%1$s", "%s", ":name", "@name",
    "⟦R2⟧", "<tag>", "{{0}}", "%USERNAME%", "%(arg)s", "⟦1⟧", "{v1}", "＄｛ｎａｍｅ｝",
    "00:01:02,000 --> 00:01:03,100", "00:12.301 --> 02:00.000", "<00:02:00.500>",
    "0:01:02.40,0:01:03.00", "００：０１：０２",
    "120 kPa", "1.5 m³", "五公里", "٣٫٥ كغ", "全长１５米", "一千毫米", "温度−26°C",
    "三分之一英寸", "22.5％", "Ⅳ级", "①m²",
])
def test_unsafe_source_and_memory_are_absent_from_fake_requests_and_review(unsafe: str) -> None:
    target = "Check the beams."
    far = "Read the schedule."
    near = "Known neighbour"
    for protected in ([], [unsafe]):
        job = _job([
            TextUnit("far", far, block="pg"),
            TextUnit("barrier", unsafe, block="pg", protected=protected),
            TextUnit("target", target, block="pg"),
            TextUnit("near", near, block="pg"),
        ], hits={near: unsafe})
        _attach(job)
        engine = _RecordingEngine()
        job.context_pack.wrap(engine).translate_batch([target], "zh", job.prompt, source_lang="en")
        assert len(engine.calls) == 1
        for context in (split_system(engine.calls[0][1])[1], job.review_contexts[target]):
            assert near in context
            assert far not in context
            assert unsafe not in context
            # The note names 「已定译文」; an attached translation is written as below.
            assert "（已定译文：" not in context


@pytest.mark.parametrize("value", [
    "请输入ＰＩＮ码。", "型号ＡＢＣＤ。", "代号ＡＢＣ。", "代号ＰIＮ。", "设备ＸＹＺ。",
    "已启用xⁿ公式。", "请访问www。example。org。",
])
def test_unicode_memory_hits_stay_out_of_both_pdf_reflow_requests(tmp_path: Path, value: str) -> None:
    engine = _RecordingEngine()
    service = _service(engine)
    service.rate = replace(service.rate, batch_items=1, concurrency=1, item_retry=0)
    source = "Check the access code."
    with patch.dict("os.environ", {env_name(FILE_CONTEXT_PACK): "1"}), \
            patch.object(tm_manager, "DB_PATH", tmp_path / "tm.db"), \
            patch.object(tm_manager, "BACKUPS_DIR", tmp_path / "backups"):
        tm_manager.init_db()
        tm_manager.insert_manual_entry_detailed(source, value, "en-zh")
        result = translate_paragraphs(
            ["Read the schedule.", source, "Check the beams."], name="test.pdf",
            source_path=tmp_path / "test.pdf", work_dir=tmp_path / "core",
            service=service, term_memory=service.term_memory(), target_lang="zh", source_lang="en",
            extra_rules="", stop_event=threading.Event(), log=lambda *_: None, progress=lambda _: None,
            wait_if_paused=lambda: True, add_api_calls=lambda _: None,
            page_numbers=[1, 1, 1], document_profile="",
        )
    assert result.tm_hits == 1
    assert len(engine.calls) == 2
    for _, prompt in engine.calls:
        assert source in split_system(prompt)[1]
        assert value not in prompt
        assert "已定译文：" not in split_system(prompt)[1]
