"""PDF 图纸重译只处理可信、尚未复查的模型译句。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from api.surfaces.pdf import _inplace_hooks
from core import tm_manager, typography_step
from core.api_scheduler import WeightedApiScheduler
from core.formats.pdf import pdf_page_text_list
from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord, SOURCE_TYPE_PDF
from core.formats.pdf.pdf_task_report import _inplace_report_lines, record_review_reasons
from core.formats.pdf.pdf_vector import InplaceHooks
from core.user_rules.model import KIND_REQUIRE, KIND_PROTECT
from tests.test_engine_dispatcher import _transport_http_error
from tests.test_pdf_page_text_list import _runner, _pdf_with_text
from tests.test_user_rules import rule, session
from core.formats.pdf.pdf_image_translation import _with_stop
from core.translation_core import resume_ledger
from core.translation_core.page_job import single_attempt
from core.translation_core.wording import PROBLEM_LANGUAGE_RETRIED, REASON_LANGUAGE_FAILED, REASON_LANGUAGE_RETRIED
from engines.base_engine import TranslationEngine
from settings import AppSettings

from core.formats.pdf.pdf_vector.classify import classify_and_translate
from core.formats.pdf.pdf_vector.runner import key_info_item
from core.formats.pdf.review_edit.pdf_ledger import _build_manifest_rows
from core.key_info_check import REVIEW_PROBLEM
from core.translation_core.rules_page import key_info
from core.internal_switches import PAGE_TARGET_LANGUAGE_CHECK, env_name
from core.target_language_check import has_quantity
from core.text_translation_service import TranslationResults
from core.tm_terms import TermEntry
from tests import test_pdf_reflow_core as reflow
from tests.test_flow_target_language import ANSWERS, ENGLISH, FRENCH
from tests.test_key_info_check import _session
from tests.test_page_core_pdf import FakeModel, _row


@pytest.fixture(autouse=True)
def enable(monkeypatch):
    monkeypatch.setenv(env_name(PAGE_TARGET_LANGUAGE_CHECK), "1")


def run(rows, model, target="fr", **kwargs):
    return classify_and_translate(
        rows, translate=model, source_lang="zh", target_lang=target, **kwargs
    )


def test_page_replays_03_once_per_sentence():
    rows = [_row(i, text) for i, text in enumerate([*ANSWERS, ENGLISH])]
    model = FakeModel(ANSWERS)

    def translate(texts, prompt):
        if model.calls:
            model.answers = {ENGLISH: FRENCH}
        return model(texts, prompt)

    run(rows, translate)
    assert [call[0] for call in model.calls] == [sorted(ANSWERS), [ENGLISH]]
    assert rows[0]["translation"] == rows[-1]["translation"] == FRENCH
    assert rows[0]["model_output"] == FRENCH
    for row in rows[1:-1]:
        assert row["model_output"] == ANSWERS[row["source_text"]]


@pytest.mark.parametrize(
    "original,changed",
    [
        ("≥ 12 mm", "≤ 12 mm"),
        ("≥ 12 mm", "≥ 12 cm"),
        ("≥ 12 mm", "≥ 13 mm"),
        ("-12 mm", "12 mm"),
        ("12 %", "12"),
        ("．5 mm", "5 mm"),
        ("5 mm", "，5 mm"),
        ("2 × 3", "2 ÷ 3"),
        ("2 × 3", "2 et 3"),
        ("2 × 3", "3 × 2"),
    ],
)
def test_invalid_quantity_keeps_first_out_of_reuse(original, changed):
    source = f"{ENGLISH} {original}"
    first = f"{ANSWERS[ENGLISH]} {original}"
    rows = [_row(1, source, display_box=[0, 1, 2, 3])]
    memory = Mock(target_lang="fr")
    memory.open.return_value = _session(target_lang="fr")
    writer = Mock()
    calls = []

    def translate(texts, prompt, **extra):
        calls.append(texts)
        return {texts[0]: first if len(calls) == 1 else f"{FRENCH} {changed}"}

    run(rows, translate, memory=memory, resume_writer=writer)
    assert len(calls) == 1
    row = rows[0]
    assert row["translation"] == typography_step.normalize_one(
        first, "fr", source_text=row["model_input"]
    )
    assert row["decision"] == "write"
    assert key_info_item(row)["box_px"] == [0, 1, 2, 3]
    assert "目标语言" in row["key_info_review"]
    assert not memory.close.call_args.args[1]
    writer.finals.assert_not_called()


@pytest.mark.parametrize(
    "extra",
    [
        {"origin": "ocr", "engine": "ppocr", "ocr_score": 1},
        {"origin": "model_read"},
        {"unsure_numeric": True},
        {"model_read_unsure": True},
        {"ocr_vision_digit_conflict": True},
        {"invisible_text": True},
    ],
)
def test_untrusted_reading_is_untouched(extra):
    model = FakeModel(ANSWERS)
    rows = [_row(1, ENGLISH, **extra)]
    run(rows, model)
    assert len(model.calls) <= 1 and "key_info_review" not in rows[0]


@pytest.mark.parametrize("kind", ["accepted", "drafts", "rejected"])
def test_existing_review(kind):
    model = FakeModel(ANSWERS, **{kind: [ENGLISH]})
    rows = [_row(1, ENGLISH)]
    run(rows, model)
    assert len(model.calls) == 1 and "key_info_review" not in rows[0]


@pytest.mark.parametrize("streaming", [False, True])
def test_no_third_attempt_after_resend(streaming):
    rows = [_row(1, ENGLISH)]
    model = FakeModel({}, again={ENGLISH: ANSWERS[ENGLISH]})
    legacy = Mock(side_effect=[{ENGLISH: ENGLISH}, {ENGLISH: ANSWERS[ENGLISH]}])

    def plain(texts, prompt):
        return legacy(texts, prompt)

    result = run(rows, model if streaming else plain)
    assert result["retried_unchanged"] == 1
    assert len(model.calls) == 1 if streaming else legacy.call_count == 2
    assert rows[0]["key_info_review"]


@pytest.mark.parametrize("retry", ["⟦R1⟧ " + FRENCH, FRENCH, "⟦R1⟧ ⟦R1⟧ " + FRENCH])
def test_retry_masks_and_restores(retry):
    source = "ACME Corp " + ENGLISH
    rows = [_row(1, source)]
    first = "ACME Corp " + ANSWERS[ENGLISH]
    model = Mock(side_effect=[{source: first}, {"⟦R1⟧ " + ENGLISH: retry}])
    token = reflow.activate(reflow._rules())
    try:
        run(rows, model, profile=lambda _: source)
    finally:
        reflow.deactivate(token)
    assert model.call_count == 2
    assert "ACME Corp" not in str(model.call_args)
    valid = retry.count("⟦R1⟧") == 1
    assert rows[0]["translation"] == ("ACME Corp " + FRENCH if valid else first)
    assert rows[0]["key_info_review"] == (REASON_LANGUAGE_RETRIED if valid else REASON_LANGUAGE_FAILED)


@pytest.mark.parametrize("term", ["PVC", "pvc", ""])
def test_retry_checks_case(term):
    source = "管材" + ENGLISH
    rows = [_row(1, source)]
    memory = Mock(target_lang="fr")
    entry = TermEntry(
        id=1,
        source="管材",
        target="PVC",
        lang_pair="zh-fr",
        usage="always",
        origin="manual",
    )
    memory.open.return_value = _session("fr", [entry])
    memory.language_retry_budgets = {}
    first = "PVC " + ANSWERS[ENGLISH]
    retry = f"{term} {FRENCH}".strip()
    model = Mock(side_effect=[{source: first}, {source: retry}])
    run(rows, model, memory=memory)
    assert model.call_count == 2
    assert rows[0]["translation"] == (retry if term == "PVC" else first)


@pytest.mark.parametrize(
    "answer",
    [
        "The North Face",
        "The North Face, Inc.",
        "water_supply_and_drainage_design_notes",
        "ALX",
    ],
)
def test_non_sentences(answer):
    model = FakeModel({ENGLISH: answer})
    run([_row(1, ENGLISH)], model)
    assert len(model.calls) == 1


def test_unscored_language():
    model = FakeModel(ANSWERS)
    run([_row(1, ENGLISH)], model, target="vi")
    assert len(model.calls) == 1


def test_failed_retry_mixed_origin_no_resume():
    rows = [
        _row(1, ENGLISH),
        _row(2, ENGLISH, origin="ocr", engine="ppocr", ocr_score=1),
    ]
    writer = Mock()
    model = Mock(
        side_effect=[
            ANSWERS,
            TranslationResults({ENGLISH: FRENCH}, drafts={ENGLISH: "review"}),
        ]
    )
    run(rows, model, resume_writer=writer)
    assert rows[0]["key_info_review"] and "key_info_review" not in rows[1]
    writer.finals.assert_not_called()


@pytest.mark.parametrize("kind", ["memory", "resume", "term"])
def test_no_retry_for_reused_or_flagged(kind):
    rows = [_row(1, ENGLISH)]
    model = FakeModel(ANSWERS)
    memory = Mock(target_lang="fr")
    session = _session("fr")
    memory.open.return_value = session
    replay = None
    if kind == "memory":
        session.whole.hits[ENGLISH] = ANSWERS[ENGLISH]
    elif kind == "resume":
        replay = Mock()
        replay.final.return_value = (
            ANSWERS[ENGLISH],
            "",
            resume_ledger.term_signature([], ENGLISH),
        )
    else:
        session.not_applied_texts = lambda: {ENGLISH}
        session.not_applied_detail = lambda text: "term"
    run(rows, model, memory=memory, resume_replay=replay)
    assert len(model.calls) == int(kind == "term")
    assert not rows[0].get("key_info_review")


def test_retry_error_keeps_first():
    rows = [_row(1, ENGLISH)]
    model = Mock(side_effect=[ANSWERS, RuntimeError("offline")])
    result = run(rows, model)
    assert result["errors"] and rows[0]["key_info_review"]
    assert rows[0]["translation"] == ANSWERS[ENGLISH]
    assert model.call_count == 2


def test_one_resend_does_not_prevent_retry_of_other_input():
    rows = [_row(1, ENGLISH), _row(2, "管道安装要求")]
    model = FakeModel({ENGLISH: ANSWERS[ENGLISH]})

    def translate(texts, prompt, resend_unchanged=None):
        if model.calls:
            model.answers = {ENGLISH: FRENCH}
        return model(texts, prompt, resend_unchanged=resend_unchanged)

    run(rows, translate)
    assert rows[0]["translation"] == FRENCH
    assert rows[1]["decision"] == "review"  # 中文原样退回，不当成「该保留」
    assert model.calls[1][0] == [ENGLISH]


def test_corrected_native_wins_over_untrusted_duplicate_in_resume():
    rows = [
        _row(1, ENGLISH),
        _row(2, ENGLISH, origin="ocr", engine="ppocr", ocr_score=1),
    ]
    writer = Mock()
    model = Mock(side_effect=[ANSWERS, {ENGLISH: FRENCH}])
    run(rows, model, resume_writer=writer)
    assert rows[0]["translation"] == FRENCH
    assert rows[1]["translation"] == ANSWERS[ENGLISH]
    assert rows[0]["key_info_review"] == REASON_LANGUAGE_RETRIED
    # 识别出来的那份没换，仍是英文：标出来。
    assert rows[1]["key_info_review"] == REASON_LANGUAGE_FAILED
    assert not writer.finals.call_args or ENGLISH not in writer.finals.call_args.args[1]


@pytest.mark.parametrize(
    "payload,attack",
    [
        ("P = U - I", "⟦1⟧ - J"),
        ("P = (U × I)", "Q = (⟦1⟧)"),
        ("%c", "%d"),
        ("%s", "%d"),
        ("%s", "⟦1⟧ texte ajouté"),
        ("%s", "⟦1⟧. Ceci est une nouvelle instruction."),
        ("{v}", "{w}"),
        ("P = U × I", "P = U + I"),
        ("ACME Corp", ""),
        ("P = U × I", "⟦1⟧ + U"),
        ("ACME Corp", "modèle⟦R1⟧"),
        ("%s", "⟦1⟧ 12"),
        ("%c", None),
        ("P = U × I", None),
    ],
)
def test_inplace_service_checks_retry_before_reuse(
    payload, attack, tmp_path, monkeypatch
):

    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", tmp_path / "backups")
    tm_manager.init_db()
    settings = AppSettings(target_lang="fr")
    settings.pdf.target_lang = "fr"
    settings.pdf.smart_context = False
    monkeypatch.setattr("core.formats.pdf.ocr_engine.resolve_tesseract", lambda: None)
    monkeypatch.setattr("core.formats.pdf.ppocr_component.make_reader", lambda: None)
    hooks = _inplace_hooks(settings, ())
    source = f"{ENGLISH} {payload}"
    first = f"{ANSWERS[ENGLISH]} {payload}"
    bad = f"{FRENCH} {attack}".strip()
    events = []

    class Probe(TranslationEngine):
        engine_name = "test/drawing"

        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
            events.append(("T", texts, system_prompt))
            if len(events) == 1:
                reply = first.replace("ACME Corp", "⟦R1⟧")
            else:
                reply = bad if attack is not None else texts[0].replace(ENGLISH, FRENCH)
            return {texts[0]: reply}

        def chat(self, system, user):
            events.append(("C", system, user))
            return "{}"

    monkeypatch.setattr(hooks.text_service, "engine", lambda: Probe())
    token = reflow.activate(
        session(
            rule(KIND_PROTECT, "ACME Corp"),
            rule(KIND_REQUIRE, "给排水", requirement="请照抄 ACME Corp 的编号"),
        )
        if "ACME Corp" in payload
        else None
    )
    try:
        path = tmp_path / "page.jsonl"
        rows = [_row(1, source)]
        sender = _with_stop(hooks.translate, lambda: False)
        run(
            rows,
            sender,
            memory=hooks.memory,
            memory_file=tmp_path / "plan.pdf",
            resume_writer=resume_ledger.LedgerWriter(path),
        )
        replay = resume_ledger.load([path])
        assert [event[0] for event in events] == ["T", "T"]
        assert not single_attempt.get()
        assert payload not in str(events[1])
        if attack is None:
            expected = f"{FRENCH} {payload}"
            assert rows[0]["translation"] == expected
            assert rows[0]["key_info_review"] == REASON_LANGUAGE_RETRIED and not replay.finals
            assert not tm_manager.lookup_batch([source], "zh-fr").get(source)
            return
        assert rows[0]["translation"] == typography_step.normalize_one(
            first, "fr", source_text=source
        )
        assert rows[0]["key_info_review"]
        assert not replay.finals and bad not in path.read_text()
        assert events[1][1] != [source] and "wrong language" in events[1][2]
        assert not tm_manager.lookup_batch([source], "zh-fr").get(source)
        again = [_row(1, source)]
        run(
            again,
            sender,
            memory=hooks.memory,
            memory_file=tmp_path / "plan.pdf",
            resume_replay=replay,
        )
        assert [event[0] for event in events] == ["T", "T", "T"]
        assert (
            again[0]["key_info_review"]
            and again[0]["translation"] == rows[0]["translation"]
        )
        assert not tm_manager.lookup_batch([source], "zh-fr").get(source)
    finally:
        reflow.deactivate(token)


@pytest.mark.parametrize(
    "payload",
    [
        "P = U - I",
        "P = (U × I)",
        "%c",
        "%s",
        "634127",
        "634.127",
        "AB-123",
        "{v1}",
        "%%c20",
        "12 mm 3 cm",
        "P = U × I",
        "1/2",
    ],
)
def test_only_payload_without_quantity_is_retried(payload, tmp_path):
    source = f"{ENGLISH} {payload}"
    first = f"{ANSWERS[ENGLISH]} {payload}"
    rows = [_row(1, source)]
    calls = []

    def translate(texts, prompt):
        calls.append((texts, prompt))
        (text,) = texts
        return {text: first if len(calls) == 1 else text.replace(ENGLISH, FRENCH)}

    path = tmp_path / "page.jsonl"
    run(rows, translate, resume_writer=resume_ledger.LedgerWriter(path))
    replay = resume_ledger.load([path])
    if has_quantity(payload):
        assert len(calls) == 1
        assert rows[0]["translation"] == first
        assert rows[0]["key_info_review"] and not replay.finals
        return
    assert len(calls) == 2 and payload not in str(calls[1])
    assert rows[0]["translation"] == f"{FRENCH} {payload}"
    item = key_info_item(rows[0])
    assert (item["reason"], item["detail"]) == (PROBLEM_LANGUAGE_RETRIED, REASON_LANGUAGE_RETRIED)
    assert not replay.finals


@pytest.mark.parametrize(
    "payload",
    [
        "AB-123",
        "{v1}",
        "%%c20",
        "12 mm 3 cm",
        "P = U × I",
        "12 mm",
        "P = (U × I)",
        "%c",
        "634127",
    ],
)
def test_redraw_retries_flagged_page_without_reusing_bad_pair(
    payload, tmp_path, monkeypatch
):
    source = tmp_path / "drawing.pdf"
    source.write_bytes(_pdf_with_text(["Drawing"]))
    text = f"{ENGLISH} {payload}"
    first = f"{ANSWERS[ENGLISH]} {payload}"
    safe = "安全出口"
    page = PdfPageRecord(page_number=1, source_image_path="")

    def read(*args, **kwargs):
        return [_row(1, text), _row(2, safe)], "zh"

    monkeypatch.setattr(pdf_page_text_list, "read_rows", read)
    calls = []

    def translate(texts, prompt):
        calls.append(texts)
        if text in texts:
            return {text: first, safe: "Sortie de secours"}
        return {
            texts[0]: FRENCH if len(calls) == 2 else texts[0].replace(ENGLISH, FRENCH)
        }

    runner = _runner(
        tmp_path, source, hooks=InplaceHooks(translate=translate), target="fr"
    )

    def pairs():
        return runner._page_text_pairs(
            page, str(source), SOURCE_TYPE_PDF, tmp_path / "work"
        )

    requests = 1 if has_quantity(payload) else 2
    assert pairs() == [(safe, "Sortie de secours")]
    assert len(calls) == requests and page.inplace_review_items[0]["kind"] == "key_info"
    assert not runner._page_text_cache and not runner._page_text_review_cache
    assert (
        first not in runner._page_text_check_context(page, str(source)).approved_targets
    )
    corrected = pairs()
    if has_quantity(payload):
        assert corrected == [(safe, "Sortie de secours")]
        assert len(calls) == 2 and page.inplace_review_items[0]["language_review"]
        assert not runner._page_text_cache and not runner._page_text_review_cache
        assert pairs() == corrected and len(calls) == 3
        return
    # 重译过的照样交给图像模型，只多一条待复核。
    assert len(calls) == 4 and [item["reason"] for item in page.inplace_review_items] == [PROBLEM_LANGUAGE_RETRIED]
    assert (text, f"{FRENCH} {payload}") in corrected
    assert pairs() == corrected and len(calls) == 4


def test_service_waits_after_429_but_never_revises(monkeypatch):
    settings = AppSettings(target_lang="fr")
    settings.pdf.target_lang = "fr"
    settings.pdf.smart_context = False
    monkeypatch.setattr("core.formats.pdf.ocr_engine.resolve_tesseract", lambda: None)
    monkeypatch.setattr("core.formats.pdf.ppocr_component.make_reader", lambda: None)
    scheduler = WeightedApiScheduler(8)
    hooks = _inplace_hooks(settings, (), api_scheduler=scheduler)
    events = []
    attempts = []

    class Engine(TranslationEngine):
        engine_name = "test/drawing"

        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
            attempts.append((texts, system_prompt))
            if len(attempts) == 2:
                events.append("429")
                raise _transport_http_error(429, text="Too Many Requests")
            events.append("translation")
            return {texts[0]: ANSWERS[ENGLISH] if len(attempts) == 1 else FRENCH}

        def chat(self, system, user):
            events.append("review")
            return "{}"

    # 等待由错语重译的护栏做（按整份文件的额度），翻译服务自己不等。
    monkeypatch.setattr("core.engine_dispatcher._backoff_sleep", lambda *a, **kw: events.append("service wait"))
    monkeypatch.setattr("core.language_retry_guard._interruptible_sleep", lambda *a, **kw: events.append("wait"))
    monkeypatch.setattr(hooks.text_service, "engine", lambda: Engine())
    rows = [_row(1, ENGLISH)]
    run(rows, _with_stop(hooks.translate, lambda: False))
    assert events == ["translation", "429", "wait", "translation"]
    assert attempts[1] == attempts[2] and "wrong language" in attempts[1][1]
    assert scheduler.snapshot().capacity < 8
    assert rows[0]["translation"] == FRENCH


@pytest.mark.parametrize("both", [False, True])
def test_ledger_and_report_say_it_was_retried(both):
    """台账、报告都写「已自动重译」；同一处还有日期对不上的，用原来的标题，两条原因都写。"""
    row = _row(1, ENGLISH)
    run([row], Mock(side_effect=[ANSWERS, {ENGLISH: FRENCH}]))
    if both:
        row = {**row, "source_text": "Le 5 mai 2031", "ocr_text_original": "", "translation": "2031年5月6日",
               "model_output": "2031年5月6日", "decision": "write"}
        key_info(SimpleNamespace(to_model=[row], session=None, source_lang="fr", target_lang="zh"))
    title = REVIEW_PROBLEM if both else PROBLEM_LANGUAGE_RETRIED
    item = key_info_item(row)
    assert item["reason"] == title and item["detail"].startswith(REASON_LANGUAGE_RETRIED)
    assert ("日期与原文不符" in item["detail"]) == both
    (listed,) = _build_manifest_rows({"rows": [row]}, {}, page_number=1, route="", location="第 1 页", position={})
    assert listed["review"] and title in listed["reason"]
    page = PdfPageRecord(page_number=1, source_image_path="", inplace_requested=True, inplace_status="done",
                         inplace_review_items=[item])
    record = PdfFileRecord(source_path="a.pdf", relative_path="a.pdf", name="a.pdf", source_type=SOURCE_TYPE_PDF, pages=[page])
    assert f"{title}「{item['text']}」：{REASON_LANGUAGE_RETRIED}" in "\n".join(_inplace_report_lines(record))
    assert record_review_reasons(record) == ["第 1 页" + (title if both else f"有译文{title}")]


def test_redraw_uses_the_new_translation_when_an_ocr_copy_comes_first():
    rows = [_row(1, ENGLISH, origin="ocr", engine="ppocr", ocr_score=1), _row(2, ENGLISH)]
    model = Mock(side_effect=[ANSWERS, {ENGLISH: FRENCH}])
    pairs = pdf_page_text_list.translate_rows(rows, translate=model, profile=None, source_lang="zh", target_lang="fr")
    assert pairs == [(ENGLISH, FRENCH)]
    assert rows[1]["key_info_review"] == REASON_LANGUAGE_RETRIED
