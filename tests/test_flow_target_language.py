"""错语基线。判定器测应有的结果，各条流程记录实际请求和写回。"""

from collections import Counter
from contextlib import contextmanager
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core import tm_manager
from core.adapter_runner import AdapterTaskRunner
from core.format_adapter import BUNDLED_ADAPTERS_DIR, InProcessAdapterHost
from core.internal_switches import FILE_TARGET_LANGUAGE_CHECK, env_name, is_enabled
from core.key_info_check import KeyInfoIssue
from core.review_edit import core_state
from core.review_edit.ledger import MARK_REASONS, _issue_reason
from core.target_language_check import obvious_wrong_sentence, wrong_target_language
from core.task_runner_messages import DoneMsg
from core.term_session import TaskTermSession
from core.text_translation_service import TextTranslationService
from core.tm_terms import USAGE_ALWAYS, TermEntry, TermIndex
from core.translation_core import resume_ledger
from core.translation_core.hooks import DedupScope
from core.translation_core.job import FileJob
from core.translation_core.pipeline import CoreFlow
from core.translation_core.rules_memory import final_for_session
from core.translation_core.rules_text import retry_wrong_language
from core.translation_core.rules_task import (
    deterministic_qa,
    retry_wrong_language as retry_office_language,
)
from core.translation_core.task_flow import TaskCoreFlow
from core.translation_core.task_job import TaskJob
from core.translation_core.wording import REASON_LANGUAGE_FAILED, REASON_LANGUAGE_RETRIED
from core.word_inline_marks import InlineMarkEngine
from settings import AppSettings
from tests import test_drawing_core_cad as cad
from tests import test_page_core_pdf as page
from tests import test_pdf_reflow_core as reflow
from tests import test_task_core_excel as excel
from tests import test_task_core_word as word
from tests.fixtures.cli_engine import EchoEngine
from tests.test_adapter_runner import _item
from translator_adapter import MODE_TRANSLATION_ONLY, TranslatedUnit

FRENCH = "Notes de conception de la plomberie"
ENGLISH = "给排水设计说明"
BRAND = "北面品牌"
CODE = "控制柜型号"
KANA = "紧急出口"
MIXED = "按下启动按钮"
ANSWERS = {
    ENGLISH: "Water supply and drainage design notes",
    BRAND: "The North Face",
    CODE: "ALX",
    KANA: "ひじょうぐち",
    MIXED: "Appuyez sur le bouton Start",
}


@pytest.mark.parametrize(
    "source,answer,target,wrong",
    [
        (ENGLISH, ANSWERS[ENGLISH], "fr", True),
        (ENGLISH, "Notes de conception de la plomberie", "fr", False),
        pytest.param(
            BRAND,
            ANSWERS[BRAND],
            "fr",
            False,
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="The 和 North 命中英文词表，品牌被误判为英文句子",
            ),
        ),
        (CODE, ANSWERS[CODE], "fr", False),
        (KANA, ANSWERS[KANA], "ja", False),
        (MIXED, ANSWERS[MIXED], "fr", False),
        pytest.param(
            MIXED,
            "Start Button をおしてください",
            "ja",
            False,
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="日语假名不含汉字，保留两个拉丁词的按钮名时误报",
            ),
        ),
    ],
)
def test_wrong_target_language(source, answer, target, wrong):
    assert wrong_target_language(source, answer, target) is wrong


@pytest.mark.parametrize("name", [FILE_TARGET_LANGUAGE_CHECK, "task_target_language_check", "page_target_language_check"])
def test_language_retry_is_on_by_default_and_can_be_turned_off(name, monkeypatch):
    monkeypatch.delenv(env_name(name), raising=False)
    assert is_enabled(name)
    monkeypatch.setenv(env_name(name), "0")
    assert not is_enabled(name)


@contextmanager
def _isolated(case):
    try:
        case.setUp()
        yield case
    finally:
        case.doCleanups()


def _check_requests(sent, *, retry_kana=False, retry_english=False):
    expected = Counter(ANSWERS.keys())
    if retry_english:
        expected[ENGLISH] += 1
    if retry_kana:
        expected[KANA] += 1
    assert Counter(text for text in sent if text in ANSWERS) == expected


@pytest.mark.parametrize("module", [excel, word], ids=["excel", "word"])
def test_office(module, monkeypatch):
    if module is excel:
        case = excel.ExcelCoreFlowTests()
        monkeypatch.setattr(excel, "SHEET_A", [["名称"], *[[s] for s in ANSWERS]])
        options = {"rich": True}
    else:
        case = word.WordFlowHarness()
        monkeypatch.setattr(word, "DOC_A", [(s, None) for s in ANSWERS])
        options = {}
    original = module._answer
    monkeypatch.setattr(
        module, "_answer", lambda text: ANSWERS.get(text) or original(text)
    )
    with _isolated(case):
        result = case._run(
            run="flow", bilingual=False, smart=False, auto=False, target="fr", **options
        )
    _check_requests(
        (
            text
            for kind, data in result["calls"]
            if kind.startswith("batch")
            for text in data[0]
        ),
        retry_kana=module is word,
        retry_english=True,
    )
    output = b"".join(
        data for files in result["outputs"].values() for data in files.values()
    )
    for answer in ANSWERS.values():
        assert answer.encode() in output


@pytest.fixture(scope="module")
def drawing():
    with _isolated(cad.DrawingFlowEquivalenceTests()) as case:
        result = case._run(
            lambda: cad.FakeModel(ANSWERS),
            drawing=cad._dxf(*ANSWERS),
            options=cad.CadPipelineOptions(source_lang="zh", target_lang="fr"),
        )
    assert not result["error"]
    return (
        case._units(result),
        json.loads(result["calls"]),
        json.loads(result["result"]),
    )


def test_cad(drawing):
    units, calls, result = drawing
    for source, answer in ANSWERS.items():
        assert units[source]["translation"] == answer
    assert sum(ENGLISH in call["texts"] for call in calls) == 2
    assert units[ENGLISH]["status"] == "review"
    assert (ENGLISH, "wrong_language") in {
        (r["source"], r["kind"]) for r in result["quality_review"]
    }
    for source in (CODE, MIXED):
        assert sum(source in call["texts"] for call in calls) == 1


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="CAD 把品牌 The North Face 当成英文句子重译并标为错语",
)
def test_cad_brand_needs_no_language_retry(drawing):
    _, calls, result = drawing
    assert sum(BRAND in call["texts"] for call in calls) == 1
    assert all(r["source"] != BRAND for r in result["quality_review"])


def test_pdf_inplace():
    rows = [page._row(i, text) for i, text in enumerate(ANSWERS)]
    with _isolated(page.PageFlowEquivalenceTests()) as case:
        result = case._run(
            lambda: page.FakeModel(ANSWERS),
            rows=rows,
            source_lang="zh",
            target_lang="fr",
        )
    _check_requests((text for call in json.loads(result["calls"]) for text in call[0]), retry_english=True)
    for row in json.loads(result["rows"]):
        if row["source_text"] == KANA:
            assert row["model_output"] == ANSWERS[KANA]
            assert row["translation"] == KANA
            assert (row["decision"], row["decision_reason"]) == (
                "review",
                "residual_source",
            )
            continue
        assert row["translation"] == ANSWERS[row["source_text"]]
        assert row["decision"] == "write"


@pytest.fixture
def memory(tmp_path, monkeypatch):
    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", tmp_path / "backups")
    tm_manager.init_db()


def _service(engine, surface):
    service = TextTranslationService(
        AppSettings(source_lang="zh", target_lang="fr"),
        surface_key=surface,
        rate_surface="pdf_text" if surface == "pdf" else surface,
        source_lang="zh",
        target_lang="fr",
        smart_mode=False,
    )
    with patch("core.engine_dispatcher.build_role_engine", return_value=engine):
        service.engine()
    return service


@pytest.mark.parametrize("enabled", [False, True])
def test_pdf_reflow(memory, tmp_path, monkeypatch, enabled):
    monkeypatch.setenv(env_name(FILE_TARGET_LANGUAGE_CHECK), str(int(enabled)))
    engine = reflow.Engine()
    monkeypatch.setattr(reflow, "_zh", ANSWERS.__getitem__)
    service = _service(engine, "pdf")
    result = reflow.translate_paragraphs(
        list(ANSWERS),
        name="flow.pdf",
        source_path=tmp_path / "flow.pdf",
        work_dir=tmp_path / "core",
        service=service,
        term_memory=service.term_memory(),
        target_lang="fr",
        source_lang="zh",
        extra_rules="",
        stop_event=threading.Event(),
        log=lambda *_: None,
        progress=lambda _: None,
        wait_if_paused=lambda: True,
        add_api_calls=lambda _: None,
    )
    # 固定回答仍是英文。只对自然句多问一次，保留原译文并在重排的原始段落上标复核。
    _check_requests(engine.sent, retry_english=enabled)
    assert result.answers == ANSWERS
    assert (ENGLISH in result.review_by_source) == enabled


class _Engine(EchoEngine):
    def __init__(self):
        self.sent = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.sent.extend(texts)
        answers = super().translate_batch(
            texts, target_lang, system_prompt, source_lang
        )
        if "previous answer was in the wrong language" in system_prompt:
            return {text: FRENCH for text in texts}
        return {text: ANSWERS.get(text, value) for text, value in answers.items()}

    def chat(self, system, user):
        return ""


@pytest.mark.parametrize("adapter", ["pptx", "text", "subtitle"])
@pytest.mark.parametrize("enabled", [False, True])
def test_file(memory, tmp_path, adapter, monkeypatch, enabled):
    monkeypatch.setenv(env_name(FILE_TARGET_LANGUAGE_CHECK), str(int(enabled)))
    host = InProcessAdapterHost(BUNDLED_ADAPTERS_DIR / adapter)
    if adapter == "pptx":
        source = tmp_path / "flow.pptx"
        deck = Path(__file__).parent / "fixtures/pptx/mixed.pptx"
        units = host.extract(deck)
        replacements = [
            TranslatedUnit(u.id, u.text, text) for u, text in zip(units, ANSWERS)
        ]
        host.write(
            deck, replacements, MODE_TRANSLATION_ONLY, source, {"target_lang": "zh"}
        )
    elif adapter == "text":
        source = tmp_path / "flow.txt"
        source.write_text("\n\n".join(ANSWERS), encoding="utf-8")
    else:
        source = tmp_path / "flow.srt"
        source.write_text(
            "".join(
                f"{i}\n00:00:{i * 10:02},000 --> 00:00:{i * 10 + 6:02},000\n{text}\n\n"
                for i, text in enumerate(ANSWERS, 1)
            ),
            encoding="utf-8",
        )
    engine = _Engine()
    surface = f"ext:{adapter}"
    runner = AdapterTaskRunner(
        [_item(source)],
        host=host,
        service=_service(engine, surface),
        source_root=tmp_path,
        output_dir=tmp_path / "out",
        target_lang="fr",
        source_lang="zh",
        surface_key=surface,
    )
    runner._run()
    done = next(m for m in runner._queue.queue if isinstance(m, DoneMsg))
    # 文本、字幕和演示文稿采用通过检查的第二版。品牌、短码、假名和混语仍只发一次。
    _check_requests(engine.sent, retry_english=enabled)
    output = Path(done.file_results[0]["output_path"])
    expected = {**ANSWERS, ENGLISH: FRENCH} if enabled else ANSWERS
    assert set(expected.values()) <= {u.text for u in host.extract(output)}
    assert (REASON_LANGUAGE_RETRIED in str(vars(done))) == enabled
    assert not enabled or not tm_manager.lookup_batch([ENGLISH], "zh-fr").get(ENGLISH)


@pytest.mark.parametrize("source", list(ANSWERS))
def test_sentence_filter(source):
    assert obvious_wrong_sentence(source, ANSWERS[source], "fr") == (source == ENGLISH)
    assert not obvious_wrong_sentence(source, "Start Button をおしてください", "ja")


def test_replayed_answer_is_retried_but_final_is_reused(memory, tmp_path, monkeypatch):
    monkeypatch.setenv(env_name(FILE_TARGET_LANGUAGE_CHECK), "1")
    monkeypatch.setattr(resume_ledger, "fingerprint", lambda **kwargs: "flow")
    path = tmp_path / "previous.jsonl"
    writer = resume_ledger.LedgerWriter(path)
    writer.answer("flow", ENGLISH, ANSWERS[ENGLISH])
    final = "已定稿的给排水说明"
    writer.finals("flow", {final: ANSWERS[ENGLISH]}, terms={final: resume_ledger.term_signature([], final)})
    engine = _Engine()
    service = _service(engine, "pdf")
    result = reflow.translate_paragraphs(
        [ENGLISH, final],
        name="resume.pdf",
        source_path=tmp_path / "resume.pdf",
        work_dir=tmp_path / "core",
        service=service,
        term_memory=service.term_memory(),
        target_lang="fr",
        source_lang="zh",
        extra_rules="",
        stop_event=threading.Event(),
        log=lambda *_: None,
        progress=lambda _: None,
        wait_if_paused=lambda: True,
        add_api_calls=lambda _: None,
        resume_replay=resume_ledger.load([path]),
    )
    assert engine.sent == [ENGLISH]
    assert result.answers == {ENGLISH: FRENCH, final: ANSWERS[ENGLISH]}
    assert result.review_by_source == {ENGLISH: [REASON_LANGUAGE_RETRIED]}


@pytest.mark.parametrize("answer", [
    "Notes de conception de la plomberie 13 ⟦1⟧",
    "Notes de conception de la plomberie ⟦2⟧",
    "Notes de conception de la plomberie ⟦1⟧ ⟦1⟧",
    "Notes de conception de la plomberie modèle⟦1⟧",
    "Notes de conception du bâtiment ⟦1⟧",
    "Water supply and drainage design notes ⟦1⟧",
    "",
    RuntimeError("unavailable"),
])
def test_failed_retry_keeps_first_answer_out_of_reuse(answer, tmp_path):
    source = ENGLISH + " ⟦1⟧"
    first = ANSWERS[ENGLISH] + " ⟦1⟧"
    engine = Mock()
    if isinstance(answer, Exception):
        engine.translate_batch.side_effect = answer
    else:
        engine.translate_batch.return_value = {source: answer}
    shell = Mock(target_lang="fr", source_lang="zh", stop_event=threading.Event())
    shell.service.engine.return_value = engine
    shell.service.api_scheduler = None
    job = FileJob(shell, 0, None, tmp_path / "test.txt", [])
    job.session = SimpleNamespace(
        index=TermIndex([TermEntry(1, "给排水", "plomberie", "zh-fr", usage=USAGE_ALWAYS, origin="manual")]),
        not_applied_texts=set,
    )
    assert job.session.index.scan(source, include_scene=False)
    job.remaining = job.texts = [source]
    job.translations = {source: first}
    job.origins = {source: "model"}
    retry_wrong_language(job)
    assert job.translations[source] == first
    assert "目标语言" in job.reasons[source]
    assert engine.translate_batch.call_count == 1
    assert "给排水 = plomberie" in engine.translate_batch.call_args.args[2]
    assert not final_for_session(job)
    flow = CoreFlow(shell, dedup_scope=DedupScope.TASK, resume_writer=Mock())
    flow._remember_finals(job)
    flow._record_finals(job)
    assert not flow.finals
    flow.resume_writer.finals.assert_not_called()


@pytest.mark.parametrize("valid", [True, False])
def test_inline_marks_are_committed_only_with_the_new_answer(valid, tmp_path):
    engine = Mock()
    shell = Mock(target_lang="fr", source_lang="zh", stop_event=threading.Event())
    shell.service.engine.return_value = engine
    shell.service.api_scheduler = None
    job = FileJob(shell, 0, None, tmp_path / "test.pptx", [])
    marked = "<g1>给排水</g1>设计说明"
    job.mark_sources = {ENGLISH: marked}
    job.mark_engine = InlineMarkEngine(engine, job.mark_sources)
    old = (marked, "<g1>Water supply and drainage</g1> design notes")
    job.mark_engine.marked_translations[ENGLISH] = old
    job.remaining = [ENGLISH]
    job.translations = {ENGLISH: ANSWERS[ENGLISH]}
    job.origins = {ENGLISH: "model"}
    new = "Notes de conception de la <g1>plomberie</g1>"
    engine.translate_batch.return_value = {marked: new if valid else FRENCH}
    retry_wrong_language(job)
    assert job.translations[ENGLISH] == (FRENCH if valid else ANSWERS[ENGLISH])
    assert job.mark_engine.marked_translations[ENGLISH] == ((marked, new) if valid else old)
    assert bool(job.reasons) != valid
    # 重译成功的到定稿检查才标，这之前全文审校照常看它。
    assert job.language_retried == ({ENGLISH} if valid else set())


@pytest.mark.parametrize("origin", ["memory", "task", "resume", "reviewed", "stop"])
def test_no_language_call_for_existing_decisions_or_stop(origin, tmp_path):
    shell = Mock(target_lang="fr", source_lang="zh", stop_event=threading.Event())
    job = FileJob(shell, 0, None, tmp_path / "test.txt", [])
    job.remaining = [ENGLISH]
    job.origins = {ENGLISH: origin if origin in {"memory", "task", "resume"} else "model"}
    job.translations = {ENGLISH: ANSWERS[ENGLISH]}
    if origin == "reviewed":
        job.review_accepted[ENGLISH] = "accepted"
    if origin == "stop":
        shell.stop_event.set()
    retry_wrong_language(job)
    shell.service.engine.assert_not_called()
    assert job.translations[ENGLISH] == ANSWERS[ENGLISH]
    assert bool(job.reasons) == (origin == "stop")


# PR 816 复核：通过重排的真实文件流程检查请求、写回、复核和两处复用。
def _review_run(tmp_path, monkeypatch, source, first, second, *, src="de", target="fr"):
    monkeypatch.setenv(env_name(FILE_TARGET_LANGUAGE_CHECK), "1")
    engine = reflow.Engine()
    prompts = []

    def translate(texts, target_lang, system_prompt, source_lang="zh"):
        prompts.append(system_prompt)
        engine.sent.extend(texts)
        return {text: first if len(prompts) == 1 else second for text in texts}

    engine.translate_batch = translate
    service = TextTranslationService(
        AppSettings(source_lang=src, target_lang=target), surface_key="pdf",
        rate_surface="pdf_text", source_lang=src, target_lang=target, smart_mode=False,
    )
    ledger = tmp_path / "review.jsonl"
    with patch("core.engine_dispatcher.build_role_engine", return_value=engine):
        result = reflow.translate_paragraphs(
            [source], name="review.pdf", source_path=tmp_path / "review.pdf", work_dir=tmp_path / "core",
            service=service, term_memory=service.term_memory(), target_lang=target, source_lang=src,
            extra_rules="", stop_event=threading.Event(), log=lambda *_: None, progress=lambda _: None,
            wait_if_paused=lambda: True, add_api_calls=lambda _: None, resume_writer=resume_ledger.LedgerWriter(ledger),
        )
    saved = tm_manager.lookup_batch([source], f"{src}-{target}").get(source)
    finals = [rows[source][0] for rows in resume_ledger.load([ledger]).finals.values() if source in rows]
    return engine.sent, prompts, result.answers[source], "；".join(result.review_by_source.get(source, ())), saved, finals


@pytest.mark.parametrize("restore", [False, True])
def test_review_protected_retry(memory, tmp_path, monkeypatch, restore):
    source = "ACME Corp Bauplan"
    first = "⟦R1⟧ " + ANSWERS[ENGLISH]
    second = "⟦R1⟧ " + FRENCH if restore else FRENCH
    token = reflow.activate(reflow._rules())
    try:
        sent, prompts, written, review, saved, finals = _review_run(tmp_path, monkeypatch, source, first, second)
    finally:
        reflow.deactivate(token)
    assert sent == ["⟦R1⟧ Bauplan"] * 2
    assert all("ACME Corp" not in prompt for prompt in prompts)
    assert written == "ACME Corp " + (FRENCH if restore else ANSWERS[ENGLISH])
    assert review != restore
    if not restore:
        assert saved is None and not finals


@pytest.mark.parametrize("original", ["12", "-12", "12.5", "1500"])
def test_review_quantities(memory, tmp_path, monkeypatch, original):
    source = f"Druck {original} mm"
    first = f"{ANSWERS[ENGLISH]} {original} mm"
    sent, _, written, review, saved, finals = _review_run(
        tmp_path, monkeypatch, source, first, f"{FRENCH} {original} mm")
    assert sent == [source]
    assert review and written == first and saved is None and not finals


def test_review_term_hit():
    index = TermIndex([TermEntry(1, "管材", "PVC", "zh-fr", usage=USAGE_ALWAYS, origin="manual")])
    hit, = index.scan("管材给排水设计说明")
    assert hit.applied("Le PVC", "fr") is True
    assert hit.applied("Le pvc", "fr") is False


@pytest.mark.parametrize("term", ["pvc", "", "PVC"])
def test_review_acronym(memory, tmp_path, monkeypatch, term):
    tm_manager.insert_manual_entry_detailed("管材", "PVC", "zh-fr", usage=USAGE_ALWAYS)
    source = "管材" + ENGLISH
    first = "PVC " + ANSWERS[ENGLISH]
    second = (FRENCH + " " + term).strip()
    sent, _, written, review, saved, finals = _review_run(tmp_path, monkeypatch, source, first, second, src="zh")
    assert sent == [source, source]
    assert written == (second if term == "PVC" else first)
    assert (review == REASON_LANGUAGE_RETRIED) == (term == "PVC")
    assert review and saved is None and not finals


@pytest.mark.parametrize("source,answer", [
    ("西部银行", "Bank of the West"),
    ("设备型号", "water_supply_and_drainage"),
    ("公司网址", "http://the.water.supply.com"),
    ("银行名称", "中国工商银行股份有限公司"),
    (BRAND, ANSWERS[BRAND]),
    (MIXED, "Start Button をおしてください"),
])
def test_review_ambiguous_no_call(source, answer):
    assert not obvious_wrong_sentence(source, answer, "fr")
    assert not obvious_wrong_sentence(source, answer, "ja")


@pytest.mark.parametrize("target", ["vi", "pl", "sv", "tr"])
def test_review_unscored_target(memory, tmp_path, monkeypatch, target):
    sent, _, written, review, _, _ = _review_run(
        tmp_path, monkeypatch, ENGLISH, ANSWERS[ENGLISH], "Ghi chú thiết kế cấp thoát nước", src="zh", target=target,
    )
    assert sent == [ENGLISH]
    assert written == ANSWERS[ENGLISH] and not review


@pytest.mark.parametrize("source,answer", [("西部银行", "Bank of the West"), ("设备型号", "water_supply_and_drainage")])
def test_review_brand_writeback(memory, tmp_path, monkeypatch, source, answer):
    sent, _, written, review, _, _ = _review_run(tmp_path, monkeypatch, source, answer, FRENCH, src="zh")
    assert sent == [source]
    assert written == answer and not review


@pytest.mark.parametrize("original", ["5 mm", ".5 mm", ",5 mm", "12 %", "5%", "5 % and 12"])
def test_r2_fraction_and_percent_stay_in_review(memory, tmp_path, monkeypatch, original):
    source = f"Wandstärke {original}"
    first = f"The thickness of the wall is {original}"
    sent, _, written, review, saved, finals = _review_run(
        tmp_path, monkeypatch, source, first, f"Épaisseur de la paroi {original}")
    assert sent == [source]
    assert review and written == first and saved is None and not finals


def test_r2_protected_inline_retry(memory, tmp_path, monkeypatch):
    source = "ACME Corp <style id='1'>Bauplan</style>"
    first = "⟦R1⟧ " + ANSWERS[ENGLISH]
    second = f"⟦R1⟧ <g1>{FRENCH}</g1>"
    token = reflow.activate(reflow._rules())
    try:
        sent, prompts, written, review, _, _ = _review_run(tmp_path, monkeypatch, source, first, second)
    finally:
        reflow.deactivate(token)
    assert sent == ["⟦R1⟧ Bauplan", "⟦R1⟧ <g1>Bauplan</g1>"]
    assert all("ACME Corp" not in prompt for prompt in prompts)
    assert review == REASON_LANGUAGE_RETRIED and written == f"ACME Corp <style id='1'>{FRENCH}</style>"
    assert not resume_ledger.load([tmp_path / "review.jsonl"]).finals


def test_r2_split_protected_name_skips_retry(memory, tmp_path, monkeypatch):
    source = "<style id='1'>ACME</style> Corp Bauplan"
    token = reflow.activate(reflow._rules())
    try:
        sent, _, _, review, _, _ = _review_run(tmp_path, monkeypatch, source, "⟦R1⟧ " + ANSWERS[ENGLISH], FRENCH)
    finally:
        reflow.deactivate(token)
    assert sent == ["⟦R1⟧ Bauplan"]
    assert review and not resume_ledger.load([tmp_path / "review.jsonl"]).finals


@pytest.mark.parametrize("module", [excel, word], ids=["excel", "word"])
@pytest.mark.parametrize("success", [False, True])
def test_office_language_retry(module, success, monkeypatch):
    monkeypatch.setenv(env_name("task_target_language_check"), "1")
    if module is excel:
        case = excel.ExcelCoreFlowTests()
        monkeypatch.setattr(excel, "SHEET_A", [["名称"], *[[s] for s in ANSWERS]])
        options = {"rich": True}
    else:
        case = word.WordFlowHarness()
        monkeypatch.setattr(word, "DOC_A", [(s, None) for s in ANSWERS])
        options = {}
    original = module._answer
    replies = iter([ANSWERS[ENGLISH], FRENCH if success else ANSWERS[ENGLISH]])

    def answer(text):
        return next(replies) if text == ENGLISH else ANSWERS.get(text) or original(text)

    monkeypatch.setattr(module, "_answer", answer)
    with _isolated(case):
        result = case._run(run="flow", bilingual=False, smart=False, auto=False, target="fr", **options)
    batches = [data for kind, data in result["calls"] if kind.startswith("batch")]
    _check_requests((t for texts, _ in batches for t in texts), retry_kana=module is word, retry_english=True)
    assert [texts for texts, prompt in batches if "wrong language" in prompt] == [(ENGLISH,)]
    output = b"".join(data for files in result["outputs"].values() for data in files.values())
    assert (FRENCH if success else ANSWERS[ENGLISH]).encode() in output
    assert [row[1] for row in result["memory"] if row[0] == ENGLISH] == []
    reviews = [issue for issue in result["issues"] if ENGLISH in str(issue) and issue["severity"] == "needs_review"]
    assert len(reviews) == 1
    assert (REASON_LANGUAGE_RETRIED if success else "译文不是目标语言") in str(reviews[0])
    if module is word:
        assert reviews[0]["location"].startswith("body.paragraph")
    else:
        assert reviews[0]["type"] == ("language_retried" if success else "key_info")
        assert "复核标记 1 处" in str(result["logs"])


def _office_job(source, reply):
    engine = Mock()
    engine.translate_batch.side_effect = lambda texts, *args, **kwargs: {texts[0]: reply}
    shell = SimpleNamespace(
        engine=engine, source_lang="zh", target_lang="fr", stop_event=threading.Event(),
        runner=SimpleNamespace(_marked_sources={}, _review_accepted_sources=set(), _review_draft_sources={}),
        kept_out_of_memory=frozenset, record_key_info=Mock(), log=Mock(),
    )
    job = TaskJob(shell=shell, texts={source}, prompt="ACME Corp", misses=[source])
    shell.record_key_info.side_effect = lambda task, issues: task.marks.update(dict.fromkeys(issues, "review"))
    job.term_session = SimpleNamespace(index=None, not_applied_texts=set, key_info_review={})
    job.api_translations[source] = job.translations[source] = ANSWERS[ENGLISH]
    return job


@pytest.mark.parametrize("state", [
    "hit", "resumed", "mark", "review", "accepted", "draft", "term", "stop", "limited", "unscored", "identifier",
])
def test_office_skips_existing_decisions(state):
    source = "A3B12" if state == "identifier" else ENGLISH
    job = _office_job(source, FRENCH)
    if state == "hit":
        job.hits[source] = FRENCH
    elif state == "resumed":
        job.resumed[source] = FRENCH
    elif state == "mark":
        job.shell.runner._marked_sources[source] = f"<g1>{source}</g1>"
    elif state == "review":
        job.marks[source] = "review"
    elif state == "accepted":
        job.shell.runner._review_accepted_sources.add(source)
    elif state == "draft":
        job.shell.runner._review_draft_sources[source] = "review"
    elif state == "term":
        job.term_session.not_applied_texts = lambda: {source}
    elif state == "stop":
        job.shell.stop_event.set()
    elif state == "limited":
        job.rate_limited.append("limited")
    elif state == "unscored":
        job.shell.target_lang = "sv"
    retry_office_language(job)
    job.shell.engine.translate_batch.assert_not_called()
    assert (source in job.term_session.key_info_review) == (state in {"stop", "limited"})


@pytest.mark.parametrize("original", ["5", "−5", "5％", "．5", "，5", "５", "12.5", "½", "五十", "两"])
@pytest.mark.parametrize("protected", [False, True])
def test_office_quantity_is_reviewed_without_request(original, protected):
    prefix = "ACME Corp " if protected else ""
    source = f"{prefix}壁厚 {original} mm"
    job = _office_job(source, ("⟦R1⟧ " if protected else "") + f"{FRENCH} {original} mm")
    token = reflow.activate(reflow._rules() if protected else None)
    try:
        retry_office_language(job)
        deterministic_qa(job)
        writer = Mock()
        TaskCoreFlow(job.shell, resume_writer=writer)._record_finals(job)
        writer.finals.assert_not_called()
    finally:
        reflow.deactivate(token)
    assert not job.shell.engine.mock_calls and not job.api_call_count
    assert job.translations[source] == ANSWERS[ENGLISH]
    assert source in job.term_session.key_info_review


@pytest.mark.parametrize("term", ["PVC", "pvc", "", "PVC <g1>"])
def test_office_checks_fixed_term_and_inline_marks(term):
    source = "管材" + ENGLISH
    job = _office_job(source, FRENCH + " " + term)
    job.term_session.index = TermIndex([TermEntry(1, "管材", "PVC", "zh-fr", usage=USAGE_ALWAYS, origin="manual")])
    retry_office_language(job)
    assert (job.translations[source] == FRENCH + " PVC") == (term == "PVC")
    (issue,) = job.term_session.key_info_review[source]
    assert issue.message == (REASON_LANGUAGE_RETRIED if term == "PVC" else REASON_LANGUAGE_FAILED)


@pytest.mark.parametrize(
    "name,answer",
    [
        ("西部银行", "bank of the west"),
        ("华尔街日报", "the wall street journal"),
        ("华尔街日报", "the wall street journal."),
    ],
)
@pytest.mark.parametrize("module", [excel, word], ids=["excel", "word"])
def test_office_lowercase_names_are_not_retried(name, answer, module, monkeypatch):
    monkeypatch.setenv(env_name("task_target_language_check"), "1")
    if module is excel:
        case = excel.ExcelCoreFlowTests()
        monkeypatch.setattr(excel, "SHEET_A", [[name]])
        opts = {"rich": True}
    else:
        case = word.WordFlowHarness()
        monkeypatch.setattr(word, "DOC_A", [(name, None)])
        opts = {}
    monkeypatch.setattr(
        module,
        "_answer",
        lambda text: (
            answer if text == name else "water supply and drainage design notes"
        ),
    )
    with _isolated(case):
        result = case._run(
            run="lowercase-name",
            bilingual=False,
            smart=False,
            auto=False,
            target="fr",
            **opts,
        )
    batches = [data for kind, data in result["calls"] if kind.startswith("batch")]
    assert sum(name in texts for texts, _ in batches) == 1
    assert not any(
        "wrong language" in prompt and name in texts for texts, prompt in batches
    )


def test_office_sentence_evidence_still_retries():
    job = _office_job(ENGLISH, FRENCH)
    job.translations[ENGLISH] = ANSWERS[ENGLISH]
    job.api_translations[ENGLISH] = ANSWERS[ENGLISH]
    retry_office_language(job)
    job.shell.engine.translate_batch.assert_called_once()


@pytest.mark.parametrize("module", [excel, word], ids=["excel", "word"])
@pytest.mark.parametrize(
    "original,retry",
    [("%5", "5"), ("٫5", "5"), ("1.2e3", "1.2 × 3")],
)
def test_office_reviewer_quantity_replays_keep_first_draft(module, original, retry, monkeypatch):
    monkeypatch.setenv(env_name("task_target_language_check"), "1")
    source = f"给排水设计说明中规定的壁厚为 {original}"
    first = f"Water supply and drainage design notes {original}"
    second = f"Notes de conception de la plomberie {retry}"
    counts = Counter()
    if module is excel:
        case = excel.ExcelCoreFlowTests()
        monkeypatch.setattr(excel, "SHEET_A", [[source]])
        options = {"rich": True}
    else:
        case = word.WordFlowHarness()
        monkeypatch.setattr(word, "DOC_A", [(source, None)])
        options = {}

    def answer(text):
        if text != source:
            return "Water supply and drainage design notes"
        counts[source] += 1
        return first if counts[source] == 1 else second

    monkeypatch.setattr(module, "_answer", answer)
    with _isolated(case):
        result = case._run(
            run="reviewer-quantity",
            bilingual=False,
            smart=False,
            auto=False,
            target="fr",
            **options,
        )
    payloads = [
        (texts, prompt)
        for kind, (texts, prompt) in result["calls"]
        if kind.startswith("batch")
    ]
    assert sum(source in texts for texts, _ in payloads) == 1
    assert not any("wrong language" in prompt and source in texts for texts, prompt in payloads)
    assert not any(row[0] == source for row in result["memory"])
    assert any(source in str(issue) for issue in result["issues"])
    xml_text = b"".join(
        data for files in result["outputs"].values() for data in files.values()
    ).decode("utf-8", "ignore")
    assert first in xml_text
    assert second not in xml_text


@pytest.mark.parametrize("module", [excel, word], ids=["excel", "word"])
@pytest.mark.parametrize(
    "source,first,retry,valid",
    [
        ("规定的最低水温为 − 5", "The minimum temperature of the water is − 5", "La température minimale de l’eau est de 5", False),
        ("设计要求的允许偏差为 ±5", "The allowed deviation of the wall is ±5", "La tolérance du mur est de 5", False),
        ("规定的最低水温为 5", "The minimum temperature of the water is 5", "La température minimale de l’eau est de ±5", False),
        ("请打开阀门 5", "The number of the water valve is 5", "Veuillez ouvrir la vanne numéro 5.", False),
        ("请打开阀门5", "The number of the water valve is 5", "Veuillez ouvrir la vanne numéro 5", False),
        ("请让阀门保持同样的位置", "The water valve positions are consistent", "Gardez les vannes dans la même position.", True),
    ],
)
def test_office_shared_quantity_validator(module, source, first, retry, valid, monkeypatch):
    monkeypatch.setenv(env_name("task_target_language_check"), "1")
    if module is excel:
        case = excel.ExcelCoreFlowTests()
        monkeypatch.setattr(excel, "SHEET_A", [[source]])
        options = {"rich": True}
    else:
        case = word.WordFlowHarness()
        monkeypatch.setattr(word, "DOC_A", [(source, None)])
        options = {}
    counts = Counter()

    def answer(text):
        if text != source:
            return "Water supply and drainage design notes"
        counts[source] += 1
        return first if counts[source] == 1 else retry

    monkeypatch.setattr(module, "_answer", answer)
    with _isolated(case):
        result = case._run(run="shared-quantity", bilingual=False, smart=False, auto=False, target="fr", **options)
    batch = [(texts, prompt) for kind, (texts, prompt) in result["calls"] if kind.startswith("batch")]
    assert sum(source in texts for texts, _ in batch) == 1 + valid
    assert sum("wrong language" in prompt and source in texts for texts, prompt in batch) == valid
    issue, = [str(issue) for issue in result["issues"] if source in str(issue)]
    assert (REASON_LANGUAGE_RETRIED in issue) == valid
    assert not any(row[0] == source for row in result["memory"])


@pytest.mark.parametrize("module", [excel, word], ids=["excel", "word"])
def test_office_short_chinese_sentences_still_retry(module, monkeypatch):
    monkeypatch.setenv(env_name("task_target_language_check"), "1")
    source = "设计要求的门是关闭的"
    if module is excel:
        case = excel.ExcelCoreFlowTests()
        monkeypatch.setattr(excel, "SHEET_A", [[source]])
        options = {"rich": True}
    else:
        case = word.WordFlowHarness()
        monkeypatch.setattr(word, "DOC_A", [(source, None)])
        options = {}
    counts = Counter()

    def answer(text):
        if text != source:
            return "Water supply and drainage design notes"
        counts[text] += 1
        return "This door is shut." if counts[text] == 1 else "Cette porte est fermée."

    monkeypatch.setattr(module, "_answer", answer)
    with _isolated(case):
        result = case._run(run="short-sentence", bilingual=False, smart=False, auto=False, target="fr", **options)
    batch = [(texts, prompt) for kind, (texts, prompt) in result["calls"] if kind.startswith("batch")]
    assert sum(source in texts for texts, _ in batch) == 2
    assert sum(source in texts and "wrong language" in prompt for texts, prompt in batch) == 1
    output = b"".join(data for files in result["outputs"].values() for data in files.values()).decode("utf-8", "ignore")
    assert "Cette porte est fermée." in output
    assert not any(row[0] == source for row in result["memory"])


@pytest.mark.parametrize(
    "source,first,retry,valid",
    [
        ("规定的最低水温为 − 5", "The minimum temperature of the water is − 5", "La température minimale de l’eau est de 5", False),
        ("设计要求的允许偏差为 ±5", "The allowed deviation of the wall is ±5", "La tolérance du mur est de 5", False),
        ("请打开阀门 5", "The number of the water valve is 5", "Veuillez ouvrir la vanne numéro 5.", False),
        ("请打开阀门5", "The number of the water valve is 5", "Veuillez ouvrir la vanne numéro 5", False),
        ("请让阀门保持同样的位置", "The water valve positions are consistent", "Gardez les vannes dans la même position.", True),
    ],
)
def test_file_shared_quantity_validator(memory, tmp_path, monkeypatch, source, first, retry, valid):
    sent, _, written, review, saved, finals = _review_run(tmp_path, monkeypatch, source, first, retry, src="zh")
    assert sent == [source] * (1 + valid)
    assert written == (retry if valid else first)
    assert review == (REASON_LANGUAGE_RETRIED if valid else REASON_LANGUAGE_FAILED)
    assert saved is None and not finals


@pytest.mark.parametrize("module", [excel, word], ids=["excel", "word"])
def test_office_shows_both_reasons(module, monkeypatch):
    """重译过、人名又只是推测的：台账认的那一条要两个原因都有。"""
    source, name = ENGLISH, KeyInfoIssue("name", "人名拼写与原文不符")
    monkeypatch.setattr(TaskTermSession, "check_key_info", lambda self, *a, **k: {source: [name]})
    if module is excel:
        case = excel.ExcelCoreFlowTests()
        monkeypatch.setattr(excel, "SHEET_A", [[source]])
        options = {"rich": True}
    else:
        case = word.WordFlowHarness()
        monkeypatch.setattr(word, "DOC_A", [(source, None)])
        options = {}
    replies = iter([ANSWERS[ENGLISH], FRENCH])
    original = module._answer
    monkeypatch.setattr(module, "_answer", lambda text: next(replies) if text == source else original(text))
    with _isolated(case):
        result = case._run(run="both", bilingual=False, smart=False, auto=False, target="fr", **options)
    (issue,) = [issue for issue in result["issues"] if REASON_LANGUAGE_RETRIED in str(issue)]
    assert "人名拼写" in str(issue) and source in str(issue)
    if module is excel:  # Excel 的台账按标记写原因
        reason = MARK_REASONS[issue["type"]]
    else:
        reason = _issue_reason(core_state.IssueIndex(result["issues"]).first(source))
    assert "已自动重译" in reason and "关键信息" in reason
