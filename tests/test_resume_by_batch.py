"""PDF 原位替换、CAD 请模型报语种：漏了几句、断在补问时，再续只付漏掉的（按产品的接线，假模型）。"""

from __future__ import annotations

import json
from contextlib import suppress
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.surfaces.pdf import _inplace_hooks
from api.task_contracts import TaskOptions
from api.task_manager import TranslationTaskManager
from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError
from core.batch_errors import PartialBatchError
from core.formats.cad.cad_translation import CadPipelineOptions, CadStopRequested, CadTranslationPipeline
from core.formats.pdf.pdf_image_translation import _InplacePageProgress, _with_stop
from core.language_preflight import TranslationLanguageResult
from core.translation_core import resume_ledger
from core.translation_core.drawing_flow import attach_resume_ledger
from core.user_rules.model import KIND_PROTECT, MODE_REGEX, Match, Pack, Rule
from core.user_rules.session import RuleSession, activate, deactivate
from engines.base_engine import TranslationEngine
from settings import AppSettings
from tests.test_103_w7_preflight_resume import _minimal_dxf
from tests.test_pdf_resume_review_flags import translate_page

WORDS = dict(zip(["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot"], "甲乙丙丁戊己", strict=True))
PLAIN = [f"{word} wall finish shall be smooth" for word in WORDS]
#: ``Hilti`` 是「我的规则」的保护片段，发出去时遮成 ⟦R1⟧。
GUARDED = [f"{word} wall anchors made by Hilti" for word in WORDS]


def answer(text: str) -> str:
    word = WORDS[text.split()[0]]
    return f"{word}墙锚栓由⟦R1⟧制造" if "⟦R1⟧" in text else f"{word}墙饰面应保持平整光滑"


class Model(TranslationEngine):
    """``gone`` 里的词在多句一批时漏掉；补问它时按 ``cut`` 断开（额度用完、停止）。"""

    engine_name = "openai/test"

    def __init__(self, gone="", cut="", special=None):
        self.gone, self.cut, self.special = gone, cut, dict(special or {})
        self.calls: list[list[str]] = []
        self.stopped = False
        self.reviews = 0
        self.missed = ""  # 原样退回、却报成原文语种的

    def _answers(self, texts):
        self.calls.append(list(texts))
        if self.cut in ("dead", "stop_first", "offline"):  # 第一个请求就断
            self.stopped = self.cut == "stop_first"
            raise (RuntimeError("401 Unauthorized") if self.cut == "offline" else ApiKeyTemporarilyUnavailableError("额度用完"))
        lost = [text for text in texts if len(texts) > 1 and self.gone and text.startswith(self.gone)]
        if len(texts) == 1 and self.cut == "quota" and texts[0].startswith(self.gone):
            raise ApiKeyTemporarilyUnavailableError("额度用完")
        self.stopped = self.stopped or bool(lost and self.cut == "stop")
        return {t: self.special.get(t) or answer(t) for t in texts if t not in lost}, lost

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        got, lost = self._answers(texts)
        if lost:
            raise PartialBatchError("缺", partial=got, missing=lost)
        return got

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        got, lost = self._answers(texts)
        items = {t: TranslationLanguageResult(t, v, source_lang="zh" if v == t and t != self.missed else "en", target_lang=target_lang)
                 for t, v in got.items()}
        if lost:
            raise PartialBatchError("缺", partial=items, missing=lost)
        return list(items.values())

    def chat(self, system, user):
        self.reviews += 1
        return json.dumps({"results": [{"id": item["id"], "verdict": "not_equivalent", "reason": "意见"}
                                       for item in json.loads(user)["items"]]})


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr("settings.APP_DATA_DIR", tmp_path / "app")
    monkeypatch.setattr("api.surfaces.cad.probe_status", lambda: {"converter": ""})
    monkeypatch.setattr("core.engine_dispatcher.get_system_prompt", lambda *a, **k: "P")
    monkeypatch.setattr("core.strong_retry.strong_retry_for", lambda _settings: None)
    count = iter(range(100))

    def ledgers(previous):
        path = tmp_path / f"{next(count)}.jsonl"
        return path, resume_ledger.LedgerWriter(path), resume_ledger.load([previous]) if previous else None

    def pdf(texts, model, previous=None):
        """每个列表是一页。返回 (记录, 每句的译文, 每行的结果)。"""
        monkeypatch.setattr("core.engine_dispatcher.build_role_engine", lambda *a, **k: model)
        settings = AppSettings()
        settings.pdf.target_lang = "zh"
        hooks = _inplace_hooks(settings, ())
        runner = SimpleNamespace(_log=lambda *a: None, _record_text_batch_counts=lambda *a: None,
                                 _inplace_page_fraction={}, _send_translation_progress=lambda *a: None)
        path, writer, replay = ledgers(previous)
        rows = []
        for number, page in enumerate(texts if isinstance(texts[0], list) else [texts]):
            progress = _InplacePageProgress(runner, ("a", number), total_pages=1, log=lambda *a: None, batch_label="页")
            monkeypatch.setattr(progress, "_phase", SimpleNamespace(report=lambda *a: None))
            translate = _with_stop(progress.wrap_translate(hooks.translate), lambda: model.stopped)
            rows += translate_page(number, page, translate, writer, replay)
        return path, {r[0]: r[4] for r in rows if r[1] == "write"}, rows

    def cad(texts, model, previous=None, uncertain=True):
        monkeypatch.setattr("core.engine_dispatcher.build_role_engine", lambda *a, **k: model)
        source = tmp_path / "d.dxf"
        source.write_text(_minimal_dxf(*texts), encoding="utf-8")
        settings = AppSettings()
        settings.target_lang = "zh"
        runner = TranslationTaskManager(settings_loader=lambda: settings)._build_runner(
            surface="cad", files=[SimpleNamespace(path=source, name=source.name, format="dxf")],
            settings=settings, source_root=tmp_path, options=TaskOptions(), source_lang="auto", key_overrides={},
        )
        path, writer, replay = ledgers(previous)
        pipeline = CadTranslationPipeline(converter=None, translator=runner._translator,
                                          language_translator=runner._language_translator)
        attach_resume_ledger(pipeline, writer=writer, replay=replay)
        routed, route = [], CadTranslationPipeline._drawing_route

        def all_uncertain(self, job):
            job.uncertain_texts = set(job.texts) if uncertain else set()
            route(self, job)
            routed.append(job)

        monkeypatch.setattr(CadTranslationPipeline, "_drawing_route", all_uncertain)
        options = CadPipelineOptions(source_lang="auto", target_lang="zh", display_mode="translation")
        with suppress(CadStopRequested, ApiKeyTemporarilyUnavailableError):
            pipeline.translate_file(source, path.with_suffix(".dxf"), stop_requested=lambda: model.stopped, options=options)
        monkeypatch.setattr(CadTranslationPipeline, "_drawing_route", route)
        assert not routed or bool(routed[0].plain) != uncertain or not routed[0].remaining
        return path, dict(routed[0].translations) if routed else {}, routed

    return {"pdf": pdf, "cad": cad, "cad_plain": partial(cad, uncertain=False)}


@pytest.fixture
def rules(request):
    rule = Rule(kind=KIND_PROTECT, match=Match(MODE_REGEX, "Hilti"))
    token = activate(RuleSession.build([Pack(name="p", rules=[rule])], target_lang="zh", surface="pdf", preset=""))
    request.addfinalizer(lambda: deactivate(token))


def recorded(path: Path, kind: str = "answer") -> list[str]:
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [line["s"] for line in lines if line["k"] == kind]


def masked(texts):
    return [text.replace("Hilti", "⟦R1⟧") for text in texts]


@pytest.mark.parametrize("way", ["pdf", "cad"])
@pytest.mark.parametrize("cut", ["quota", "stop"])
@pytest.mark.parametrize("texts", [PLAIN, GUARDED], ids=["plain", "guarded"])
def test_cut_while_filling_a_gap_only_pays_the_gap(world, rules, way, cut, texts):
    run, sent = world[way], masked(texts)
    _, whole, _ = run(texts, Model())
    assert set(whole) == set(texts)

    first, _, _ = run(texts[:4], Model("Bravo", cut))
    assert sorted(recorded(first)) == sorted([sent[0], *sent[2:4]])
    # 续译多了两句新的，又断在同一处：混着上次的回答，只问没付过的，每句只记一次。
    model = Model("Bravo", cut)
    second, _, _ = run(texts, model, first)
    assert sorted(model.calls[0]) == sorted([sent[1], *sent[4:]])
    assert sorted(recorded(second)) == sorted(set(sent) - {sent[1]})
    model = Model("Bravo")
    third, resumed, _ = run(texts, model, second)
    assert model.calls == [[sent[1]]]
    assert resumed == whole
    # 都定稿了：再续一次不问模型。
    model = Model()
    assert run(texts, model, third)[1] == whole and not model.calls


@pytest.mark.parametrize("way", ["pdf", "cad", "cad_plain"])
@pytest.mark.parametrize("cut", ["dead", "stop_first", "offline"])
@pytest.mark.parametrize("texts", [PLAIN, GUARDED], ids=["plain", "guarded"])
def test_cut_at_the_first_request_keeps_what_was_paid(world, rules, way, cut, texts):
    """续译一开头就断（额度没恢复、停止、连不上），连着两次：上次付过的都带进新记录，每句只记一次。"""
    run, sent = world[way], masked(texts)
    whole = run(texts, Model())[1]
    path = run(texts, Model("Bravo", "quota"))[0]
    for _ in range(2):
        path = run(texts, Model(cut=cut), path)[0]
        assert sorted(recorded(path)) == sorted(set(sent) - {sent[1]})
    model = Model("Bravo")
    path, resumed, _ = run(texts, model, path)
    assert model.calls == [[sent[1]]] and resumed == whole
    # 定稿也带得过去。
    path = run([*texts, "Alpha door"], Model(cut=cut), path)[0]
    model = Model()
    assert run(texts, model, path)[1] == whole and not model.calls


def test_answer_waiting_for_a_request_is_carried_once(tmp_path):
    """停止时还在等同一批请求的回答也抄过去；请求后来成了或没成，都不多记一版。"""
    old = tmp_path / "old.jsonl"
    for value in ("一", "二"):
        resume_ledger.LedgerWriter(old).answer("f", "a", value)
    for succeeds in (True, False):
        replay, path = resume_ledger.load([old]), tmp_path / f"{succeeds}.jsonl"
        writer = resume_ledger.LedgerWriter(path)

        class Slow:
            def translate_batch(self, texts, *args, writer=writer, replay=replay, succeeds=succeeds, **kwargs):
                replay.carry(writer)
                if not succeeds:
                    raise RuntimeError("断了")
                return {text: "新" for text in texts}

        engine = resume_ledger.ReplayEngine(Slow(), fp="f", replay=replay, writer=writer)
        with suppress(RuntimeError):
            engine.translate_batch(["a", "b"], "zh", "p")
        replay.carry(writer)
        assert [entry[0] for entry in resume_ledger.load([path]).answers["f"]["a"]] == ["一", "二"]


def test_already_target_language_is_not_asked_again(world):
    """模型原样交回并报「已是目标语言」：续译时不再问，和以前一样。"""
    model = Model("Bravo", "quota", {PLAIN[0]: PLAIN[0]})
    first, _, _ = world["cad"](PLAIN, model)
    model = Model("Bravo")
    _, _, jobs = world["cad"](PLAIN, model, first)
    assert model.calls == [[PLAIN[1]]] and jobs[0].kept_texts == {PLAIN[0]}

    # 原样退回却报「英语」的是漏译：不记，续译时重新问。
    model = Model("Bravo", "quota", {PLAIN[0]: PLAIN[0]})
    model.missed = PLAIN[0]
    first, _, _ = world["cad"](PLAIN, model)
    assert PLAIN[0] not in recorded(first)


@pytest.mark.parametrize("way", ["pdf", "cad"])
def test_records_from_the_old_version(world, rules, way):
    """旧记录按原文记：没有保护片段的照样用；有的对不上，只重新问，不用错。"""
    texts = [PLAIN[0], GUARDED[1]]
    probe, whole, _ = world[way](texts, Model())
    fp = json.loads(next(line for line in probe.read_text(encoding="utf-8").splitlines() if '"answer"' in line))["p"]
    old = probe.with_name("old.jsonl")
    for text in texts:
        resume_ledger.LedgerWriter(old).answer(fp, text, whole[text], lang="en" if way == "cad" else "")
    model = Model()
    assert world[way](texts, model, old)[1] == whole
    assert model.calls == [masked(texts[1:])]


@pytest.mark.parametrize("killed", [False, True])
@pytest.mark.parametrize("guarded", [False, True])
def test_flagged_answer_is_flagged_again(world, rules, killed, guarded):
    """复查没通过、写最后一版的：续译后照样有标记。软件被强退、标记还没写下时，记过的回答重新过检查。"""
    text = "Alpha wall anchors 25 mm made by Hilti" if guarded else "Alpha wall thickness 25 mm"
    sent = masked([text])[0]
    bad = {sent: "甲墙锚栓35毫米由⟦R1⟧制造" if guarded else "甲墙厚度为35毫米"}
    first, _, whole = world["pdf"]([text, PLAIN[1]], Model(special=bad))
    assert whole[0][2] == "model_review_draft"
    assert set(recorded(first, "review")) == {text, sent}
    if killed:
        lines = first.read_text(encoding="utf-8").splitlines(True)
        first.write_text("".join(x for x in lines if '"k":"answer"' in x), encoding="utf-8")
    model = Model(special=bad)
    second, _, resumed = world["pdf"]([text, PLAIN[1]], model, first)
    assert resumed == whole
    assert {t for call in model.calls for t in call} == (set() if killed else {sent})
    assert set(recorded(second, "review")) == {text, sent}


def test_void_drops_earlier_answers_but_not_finals(tmp_path):
    path = tmp_path / "a.jsonl"
    writer = resume_ledger.LedgerWriter(path)
    writer.finals("f", {"a": "别的页的定稿"})
    writer.answer("f", "a", "坏的")
    writer.void("f", ["a"])
    writer.answer("f", "a", "后来的")
    replay = resume_ledger.load([path])
    assert replay.final("f", "a") and [entry[0] for entry in replay.answers["f"]["a"]] == ["后来的"]


def test_page_void_is_written_for_rejected(tmp_path, rules):
    from core.text_translation_service import TranslationResults

    def translate(texts, prompt, wrap_engine=None):
        wrap_engine(Model()).translate_batch(masked(texts), "zh", "p")
        return TranslationResults({}, rejected={text: "没通过" for text in texts})

    path = tmp_path / "a.jsonl"
    translate_page(0, GUARDED[:1], translate, resume_ledger.LedgerWriter(path))
    assert set(recorded(path, "void")) == {GUARDED[0], masked(GUARDED[:1])[0]}
    assert not any(resume_ledger.load([path]).answers.values())


def test_same_sentence_on_two_pages_keeps_its_own_answer(world):
    """两页都有同一句：第一页定稿，断在第二页的补问；续译用定稿，只付漏掉的。"""
    pages = [[PLAIN[0], PLAIN[2]], [PLAIN[0], PLAIN[1], PLAIN[3]]]
    _, _, whole = world["pdf"](pages, Model())
    first, _, _ = world["pdf"](pages, Model("Bravo", "quota"))
    model = Model("Bravo")
    _, _, resumed = world["pdf"](pages, model, first)
    assert resumed == whole and model.calls == [[PLAIN[1]]]


def test_page_terms_only_look_at_unanswered_texts(tmp_path, rules):
    from core.translation_core.page_flow import _PageReplayTranslate
    from core.translation_core.page_job import prepare_page_terms

    old = tmp_path / "old.jsonl"
    for text in (PLAIN[0], masked(GUARDED)[1]):
        resume_ledger.LedgerWriter(old).answer("f", text, "旧")
    seen = []

    def translate(texts, prompt, wrap_engine=None):
        prepare_page_terms.get()(texts)

    token = prepare_page_terms.set(seen.append)
    try:
        hook = _PageReplayTranslate(translate, fp="f", replay=resume_ledger.load([old]), writer=None)
        hook([PLAIN[0], GUARDED[1], PLAIN[2]], "p")
        hook([PLAIN[0], GUARDED[1]], "p")
    finally:
        prepare_page_terms.reset(token)
    assert seen == [[PLAIN[2]]]


@pytest.mark.parametrize("auto", [False, True])
def test_full_answer_with_one_lost_fragment_only_asks_that_one(tmp_path, rules, auto):
    """整批都答了、有一句的保护片段没原样回来：只补问它，上次付过的和这次拿到的都不重付。"""
    from core.engine_dispatcher import translate_texts, translate_texts_with_sources

    sent = masked(GUARDED)
    first, second = tmp_path / "0.jsonl", tmp_path / "1.jsonl"
    for text in sent[:3]:
        resume_ledger.LedgerWriter(first).answer("f", text, answer(text), lang="en" if auto else "")
    model = Model(special={sent[4]: "戊墙锚栓"})
    real = model._answers

    def once(texts):
        got = real(texts)
        model.special = {}
        return got

    model._answers = once
    engine = resume_ledger.ReplayEngine(model, fp="f", replay=resume_ledger.load([first]),
                                        writer=resume_ledger.LedgerWriter(second))
    run = translate_texts_with_sources if auto else translate_texts
    result = run(GUARDED, engine, "zh", "p", batch_size=10, concurrency=1)
    assert {t: getattr(v, "translation", v) for t, v in result.items()} == {
        text: answer(one).replace("⟦R1⟧", "Hilti") for text, one in zip(GUARDED, sent, strict=True)
    }
    assert model.calls == [sent[3:], [sent[4]]]
