"""错语重译的安全边界：数字、保护名称、段内格式、字幕断句、取消、断网和过期结果。全部用假模型。"""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError
from core.api_scheduler import WeightedApiScheduler
from core.formats.pdf.pdf_vector.classify import classify_and_translate
from core.internal_switches import FILE_TARGET_LANGUAGE_CHECK, PAGE_TARGET_LANGUAGE_CHECK, env_name
from core.language_retry_guard import BREAKER_THRESHOLD, LIMIT_WAIT_SECONDS, MAX_RETRIES, LanguageRetryGuard, RetryBudget
from core.target_language_check import has_quantity, retry_target_language
from core.request_stop import _SHOULD_STOP
from core.text_transport import TextTransportError, clear_protocol_cache, request_text
from core.translation_core.job import FileJob
from core.translation_core.page_job import single_attempt
from core.translation_core.rules_task import retry_wrong_language as retry_office
from core.translation_core.rules_text import retry_wrong_language as retry_file
from core.translation_core.rules_units import attach_marks
from core.translation_core.wording import REASON_LANGUAGE_FAILED, REASON_LANGUAGE_RETRIED
from core.word_inline_marks import InlineMarkEngine
from tests import test_flow_target_language as flow
from tests.test_flow_target_language import ANSWERS, ENGLISH, FRENCH, memory  # noqa: F401 - pytest fixture
from tests.test_page_core_pdf import _row

DRAFT = ANSWERS[ENGLISH]


@pytest.mark.parametrize("text", [
    "温度上限为5", "５ mm", "½", "10⁻³", "①", "Ⅳ", "٥", "五十米", "至少一台", "两台水泵", "百分之五", "第三层", "⟦12 mm⟧",
    "第一定位销", "任一定位销", "阀门一定子", "阀一定期检查", "第一致动器", "只能前进一步", "机组统一台", "半小时", "俩水泵",
    "系统一台", "合同一份", "十分钟", "四周内完成", "三分之一",
    "倆水泵", "両端", "发现一致命缺陷", "由一律师在场", "设有一致冷机组", "保持一致", "采用一般做法", "唯一", "零部件", "一旦停机",
])
def test_quantity(text):
    assert has_quantity("", text)


@pytest.mark.parametrize("text", [
    "", ENGLISH, "请让阀门保持同样的位置", "<g1>阀门</g1><x2/> ⟦R1⟧ ⟦2⟧", "The valve",
])
def test_not_a_quantity(text):
    assert not has_quantity(text)


@pytest.mark.parametrize("source,reply,accepted", [
    ("ACME 给排水说明", "Notes de conception de la plomberie ACME", True),
    ("ACME 给排水说明", "Notes de conception de l’ACME", True),
    ("由ACME提供给排水说明", "Notes de conception de la plomberie (ACME)", True),
    ("ACME 给排水说明", "Notes de conception de la modèleACME", False),
    ("ACME 给排水说明", "Notes de conception de la plomberie ACMEs", False),
    ("⟦1⟧ 给排水说明", "Notes de conception de la modèle⟦1⟧", False),
    ("ACMEnet的给排水说明", "Notes de conception de l’ACMEnet", True),
    ("ACMEnet的给排水说明", "Notes de conception de la modèleACMEnet", False),
    ("ACMEnet与ACME的给排水说明", "Notes de conception de la modèleACME pour ACMEnet", False),
    ("ACMEnet的给排水说明", "Notes de conception de l’ACMEgaz", False),
    ("给排水说明", "Notes de conception de la plomberie 5", False),
])
def test_retry_keeps_names_whole_and_adds_no_number(source, reply, accepted):
    value = retry_target_language(
        source, "fr", translate=lambda *_: reply, validate=lambda _: True, protected=["ACME"] if "ACME" in source else [])
    assert (value == reply) == accepted


@pytest.mark.parametrize("target,reply,accepted", [
    ("ar", "ملاحظات تصميم شبكة ACME للمياه والصرف", True),
    ("ar", "ملاحظات تصميم شبكةACME للمياه والصرف", False),
    ("ru", "Проектные заметки по водоснабжениюACME", False),
    ("ja", "ACMEの給排水設計に関する説明です", True),
    ("ko", "ACME는 급배수 설계 설명을 제공합니다", True),
])
def test_joined_name_in_other_scripts(target, reply, accepted):
    value = retry_target_language(
        "ACME给排水设计说明", target, translate=lambda *_: reply, validate=lambda _: True, protected=["ACME"])
    assert (value == reply) == accepted


@pytest.mark.parametrize("source", ["", "ACME。", "⟦1⟧ ACME", "温度上限为5"])
def test_nothing_to_translate_or_number_sends_nothing(source):
    translate = Mock()
    assert retry_target_language(source, "fr", translate=translate, validate=lambda _: True, protected=["ACME"]) is None
    translate.assert_not_called()


@pytest.mark.parametrize("accepted", [True, False])
def test_repeated_styles_never_expose_the_name(memory, tmp_path, monkeypatch, accepted):  # noqa: F811
    """同一句两种格式只能记住一种标记：成功的只带遮盖补标记，没通过的连补标记请求也不发。"""
    monkeypatch.setenv(env_name(FILE_TARGET_LANGUAGE_CHECK), "1")
    engine = flow.reflow.Engine()
    outgoing, chats = [], []

    def translate(texts, target_lang, system_prompt, source_lang="zh"):
        outgoing.append((texts, system_prompt))
        reply = FRENCH if accepted else "Réponse"
        first = "wrong language" not in system_prompt
        return {t: f"⟦R1⟧ {DRAFT}" if first else f"⟦R1⟧ <g1>{reply}</g1>" for t in texts}

    engine.translate_batch = translate
    engine.chat = lambda system, user: chats.append((system, user)) or ""
    service = flow._service(engine, "pdf")
    texts = ["ACME Corp <style id='1'>Bauplan</style>", "<style id='2'>ACME Corp</style> Bauplan"]
    token = flow.reflow.activate(flow.reflow._rules())
    try:
        result = flow.reflow.translate_paragraphs(
            texts, name="styles.pdf", source_path=tmp_path / "styles.pdf", work_dir=tmp_path / "core", service=service,
            term_memory=service.term_memory(), target_lang="fr", source_lang="de", extra_rules="",
            stop_event=threading.Event(), log=lambda *_: None, progress=lambda _: None, wait_if_paused=lambda: True,
            add_api_calls=lambda _: None,
        )
    finally:
        flow.reflow.deactivate(token)
    assert sum("wrong language" in prompt for _, prompt in outgoing) == 1
    assert "ACME Corp" not in str(outgoing) + str(chats)
    assert bool(chats) == accepted
    assert all("ACME Corp" in value for value in result.answers.values())
    assert sum(result.review_by_source.values(), []) == [REASON_LANGUAGE_RETRIED if accepted else REASON_LANGUAGE_FAILED] * 2


def _file_job(tmp_path, source, engine, *, text=None):
    shell = Mock(target_lang="fr", source_lang="zh", stop_event=threading.Event(), label="")
    shell.service.engine.return_value = engine
    shell.service.api_scheduler = None
    unit = SimpleNamespace(id="u", text=text or source, marked="", protected=[])
    job = FileJob(shell, 0, None, tmp_path / "test.srt", [unit])
    job.sent = {"u": source}
    job.remaining = [source]
    job.translations = {source: DRAFT}
    job.origins = {source: "model"}
    return job


@pytest.mark.parametrize("source,retried", [("今天给排水说明请看", True), ("今天5号给排水说明", False)])
def test_rejected_retry_keeps_the_draft_marks(tmp_path, source, retried):
    """字幕靠标记分条：重译没通过时，初稿自己带回的标记照用，不再请模型补。"""
    engine = Mock()
    job = _file_job(tmp_path, source, engine)
    marked = f"<g1>{source[:4]}</g1><g2>{source[4:]}</g2>"
    draft = "<g1>Water supply</g1><g2> and drainage design notes</g2>"
    job.units[0].marked = job.marked["u"] = marked
    job.mark_sources = {source: marked}
    job.mark_engine = InlineMarkEngine(engine, job.mark_sources)
    job.mark_engine.marked_translations[source] = (marked, draft)
    engine.translate_batch.return_value = {marked: "<g1>Notes de conception</g1>"}
    retry_file(job)
    unit = SimpleNamespace(id="u", text=source, translation=DRAFT, marked_translation="")
    job.written = [unit]
    attach_marks(job)
    assert unit.marked_translation == draft
    assert engine.translate_batch.call_count == retried
    # 初稿的标记不能用时留空，仍然不请模型补。
    job.mark_engine.marked_translations.clear()
    unit.marked_translation = ""
    attach_marks(job)
    assert unit.marked_translation == ""
    engine.chat.assert_not_called()


def test_number_inside_a_format_mask_is_not_retried(tmp_path):
    engine = Mock()
    job = _file_job(tmp_path, ENGLISH + " ⟦1⟧", engine, text=ENGLISH + " 5 MPa")
    retry_file(job)
    assert not engine.mock_calls and job.reasons and job.review_drafts


@pytest.mark.parametrize("route", ["file", "office", "page"])
@pytest.mark.parametrize("source", ["2024年给排水设计说明", "5 MPa", "ACME Corp 5", "5 ACME Corp"])
def test_leading_or_fully_hidden_number_sends_nothing(tmp_path, monkeypatch, route, source):
    """数字打头，或名称和数字合起来遮满整句：三路都不重译，保留初稿并标复核。"""
    token = flow.reflow.activate(flow.reflow._rules())
    try:
        if route == "page":
            monkeypatch.setenv(env_name(PAGE_TARGET_LANGUAGE_CHECK), "1")
            row = _row(1, source)
            # 初稿要带上原数字，否则页面自己的数字核对会先拦下。
            first = f"{DRAFT} {source.removesuffix('年给排水设计说明')}"
            model = Mock(return_value={source: first})
            classify_and_translate([row], translate=model, source_lang="zh", target_lang="fr")
            assert model.call_count == 1
            assert row["translation"] == first and row["language_review"]
            return
        job = _file_job(tmp_path, source, Mock()) if route == "file" else flow._office_job(source, FRENCH)
        engine = job.shell.service.engine() if route == "file" else job.shell.engine
        (retry_file if route == "file" else retry_office)(job)
    finally:
        flow.reflow.deactivate(token)
    assert not engine.mock_calls and job.translations[source] == DRAFT
    assert source in (job.review_drafts if route == "file" else job.term_session.key_info_review)


@pytest.mark.parametrize("route", ["file", "office"])
@pytest.mark.parametrize("event", ["offline", "stale", "empty", "none", "stop"])
def test_interrupted_retry_keeps_the_draft(tmp_path, route, event):
    """断网、答非所问（别的原文的结果）、空回答只问一次；中途取消后，后面的句子不再发请求。"""
    other = "管道" + ENGLISH
    job = _file_job(tmp_path, ENGLISH, Mock()) if route == "file" else flow._office_job(ENGLISH, FRENCH)
    engine = job.shell.service.engine() if route == "file" else job.shell.engine
    (job.remaining if route == "file" else job.misses).append(other)
    job.translations[other] = DRAFT
    if route == "file":
        job.origins[other] = "model"
    else:
        job.api_translations[other] = DRAFT

    def translate(texts, *args, **kwargs):
        if event == "offline":
            raise ConnectionError("offline")
        if event == "stop":
            job.shell.stop_event.set()
        return {"stale": {"别的原文": FRENCH}, "empty": {texts[0]: ""}, "none": None, "stop": {texts[0]: ""}}[event]

    engine.translate_batch = Mock(side_effect=translate)
    (retry_file if route == "file" else retry_office)(job)
    assert engine.translate_batch.call_count == (1 if event == "stop" else 2)
    assert job.translations == {ENGLISH: DRAFT, other: DRAFT}
    assert set(job.review_drafts if route == "file" else job.term_session.key_info_review) == {ENGLISH, other}


def _many(tmp_path, route, count, capacity=1):
    """一份文件里 count 句都译错语言；返回（作业、引擎、跑这一步）。"""
    sources = ["管道" * (n + 1) + ENGLISH for n in range(count)]
    if route == "file":
        job = _file_job(tmp_path, sources[0], Mock())
        job.shell.service.api_scheduler = WeightedApiScheduler(capacity)
        job.remaining, job.origins = sources, dict.fromkeys(sources, "model")
        engine, step = job.shell.service.engine(), retry_file
    else:
        job = flow._office_job(sources[0], FRENCH)
        job.shell.scheduler = WeightedApiScheduler(capacity)
        job.misses, job.api_translations = sources, dict.fromkeys(sources, DRAFT)
        engine, step = job.shell.engine, retry_office
    job.translations = dict.fromkeys(sources, DRAFT)
    return job, engine, lambda: step(job)


def _flagged(job, route):
    if route == "file":
        return job.review_drafts
    return [source for source, (issue,) in job.term_session.key_info_review.items() if issue.message == REASON_LANGUAGE_FAILED]


class _RateLimited(RuntimeError):
    status_code = 429


@pytest.mark.parametrize("route", ["file", "office"])
@pytest.mark.parametrize("error,calls", [
    (None, MAX_RETRIES),
    (ConnectionError("offline"), BREAKER_THRESHOLD),
    (ApiKeyTemporarilyUnavailableError("limited"), 1),
])
def test_retry_requests_are_bounded(tmp_path, route, error, calls):
    """整份都译错语言时最多重译 120 句；断网连续 4 次、密钥暂时不能用就停。剩下的都标复核，任务照常往下走。"""
    job, engine, run = _many(tmp_path, route, MAX_RETRIES + 5)
    engine.translate_batch = Mock(side_effect=error or (lambda texts, *a, **k: {texts[0]: ""}))
    run()
    assert engine.translate_batch.call_count == calls
    assert set(_flagged(job, route)) == set(job.translations)
    assert set(job.translations.values()) == {DRAFT}


@pytest.fixture
def clock(monkeypatch):
    """假时钟：等待不真睡，只把时间往前拨；调度器、降档和退避都是真的。"""
    now = [1000.0]
    fake = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
    for module in ("core.language_retry_guard", "core.api_concurrency_control", "core.engine_dispatcher"):
        monkeypatch.setattr(f"{module}.time", fake)
    return now


@pytest.mark.parametrize("route", ["file", "office"])
@pytest.mark.parametrize("capacity", [1, 20])
@pytest.mark.parametrize("limited_for", [15, 30, 60, 10**6])
def test_rate_limit_is_waited_out_once_per_file(tmp_path, route, capacity, limited_for, clock):
    """限流不到一分钟、不带 Retry-After：等过去一句不丢。一直限流：整份文件只等一轮，后面的句子不再问。"""
    job, engine, run = _many(tmp_path, route, 9, capacity)
    began, sent = clock[0], []

    def translate(texts, *args, **kwargs):
        sent.append(texts[0])
        if clock[0] < began + limited_for:
            raise _RateLimited("429")
        return {texts[0]: FRENCH}

    engine.translate_batch = translate
    run()
    ends = limited_for <= 60
    assert set(job.translations.values()) == {FRENCH if ends else DRAFT}
    assert len(_flagged(job, route)) == (0 if ends else 9) and len(set(sent)) == (9 if ends else 1)
    assert len(sent) - len(set(sent)) <= 15 and clock[0] - began <= LIMIT_WAIT_SECONDS + 1


def test_repeated_short_limits_share_one_budget(clock):
    """每句都先被限流一阵再成功：加起来等满额度也停。"""
    guard = LanguageRetryGuard(scheduler=WeightedApiScheduler(20))
    asked = 0
    while guard.open:
        asked += 1
        guard.run(Mock(side_effect=[_RateLimited("429")] * 4 + [FRENCH]))
    assert 3 < asked < 12


def test_stop_ends_the_wait(clock):
    """等待中按停止：不再问，不算失败。"""
    began = clock[0]
    guard = LanguageRetryGuard(scheduler=WeightedApiScheduler(20), should_stop=lambda: clock[0] - began > 10)
    request = Mock(side_effect=_RateLimited("429"))
    assert guard.run(request) is None and guard.last_error is None
    assert clock[0] - began < 11


def _http(status):
    return httpx.HTTPStatusError(str(status), request=Mock(), response=Mock(status_code=status))


def _wrapped(kind, cause=None):
    error = TextTransportError(kind, kind=kind)
    error.__cause__ = cause
    return error


DOWN = [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), _wrapped("total_timeout"), _http(502), _http(401),
        _wrapped("incomplete", httpx.ReadError("reset")), _wrapped("unreachable")]
UNUSABLE = [_http(400), ValueError("Claude API 返回格式异常"),
            *map(_wrapped, ("invalid_response", "incomplete", "truncated", "content_filter"))]


@pytest.mark.parametrize("error,down", [*((e, True) for e in DOWN), *((e, False) for e in UNUSABLE)])
def test_only_a_service_that_is_down_trips_the_breaker(error, down):
    guard = LanguageRetryGuard()
    request = Mock(side_effect=error)
    for _ in range(9):
        assert guard.run(request) is None
    assert request.call_count == (BREAKER_THRESHOLD if down else 9)


def test_refused_connection_trips_the_breaker_through_the_real_transport():
    """连不上的失败会缓存 2 秒，后面几句拿到的是不带原因的副本，照样要算断网。"""
    clear_protocol_cache()
    request = Mock(side_effect=lambda: request_text(
        base_url="http://127.0.0.1:9/v1", api_key="k", model="m", system="s", user="u"))
    guard = LanguageRetryGuard()
    for _ in range(9):
        guard.run(request)
    assert request.call_count == BREAKER_THRESHOLD


@pytest.mark.parametrize("route", ["file", "office"])
def test_stop_reaches_the_request_in_flight(tmp_path, route):
    """请求发出后按停止：传输层看得到停止信号，这一句保留初稿，后面的不再发。"""
    job, engine, run = _many(tmp_path, route, 3)

    def translate(texts, *args, **kwargs):
        should_stop = _SHOULD_STOP.get()
        assert should_stop is not None and not should_stop()
        job.shell.stop_event.set()
        assert should_stop()
        raise RuntimeError("cancelled")

    engine.translate_batch = Mock(side_effect=translate)
    run()
    assert engine.translate_batch.call_count == 1
    assert len(_flagged(job, route)) == 3 and set(job.translations.values()) == {DRAFT}


def _page_service(monkeypatch, translate_batch, scheduler=None):
    """真实的 TextTranslationService（断网时它吞掉异常、只是少交回几句），接成 PDF 页的发送钩子。"""
    from core.text_translation_service import TextTranslationService
    from settings import AppSettings

    engine = Mock(translate_batch=Mock(side_effect=translate_batch))
    service = TextTranslationService(
        AppSettings(), surface_key="pdf", rate_surface="pdf_text", target_lang="fr", source_lang="zh",
        api_scheduler=scheduler)
    monkeypatch.setattr(service, "engine", lambda: engine)
    monkeypatch.setattr("core.engine_dispatcher._wait_before_transient_retry", lambda *a, **k: True)

    def hook(texts, prompt, source_lang=None, term_session=None):
        return service.translate(texts, prompt=prompt, source_lang=source_lang, single_attempt=single_attempt.get())

    return hook


@pytest.mark.parametrize("error,calls", [(ConnectionError("offline"), BREAKER_THRESHOLD), (TextTransportError("bad"), 9)])
def test_page_breaker_sees_failures_the_service_swallows(monkeypatch, error, calls):
    """断网 4 次就停；答得不合格式只影响这一句。"""
    monkeypatch.setenv(env_name(PAGE_TARGET_LANGUAGE_CHECK), "1")
    retries = []

    def translate(texts, target, prompt, source_lang="zh"):
        if "wrong language" not in prompt:
            return dict.fromkeys(texts, DRAFT)
        retries.append(texts)
        raise error

    rows = [_row(i, "管道" * (i + 1) + ENGLISH) for i in range(9)]
    classify_and_translate(rows, translate=_page_service(monkeypatch, translate), source_lang="zh", target_lang="fr")
    assert len(retries) == calls
    assert all(row["language_review"] and row["translation"] == DRAFT for row in rows)


@pytest.mark.parametrize("limited_for", [30, 10**6])
def test_pages_of_one_file_share_the_limit_budget(monkeypatch, clock, memory, limited_for):  # noqa: F811
    """真实服务里限流：短的等过去，每页都重译成功；一直限流的，后面几页不再各等一轮。"""
    monkeypatch.setenv(env_name(PAGE_TARGET_LANGUAGE_CHECK), "1")
    recovers = clock[0] + limited_for
    retries = []

    def translate(texts, target, prompt, source_lang="zh"):
        if "wrong language" not in prompt:
            return dict.fromkeys(texts, DRAFT)
        retries.append(texts)
        if clock[0] < recovers:
            raise _RateLimited("429")
        return dict.fromkeys(texts, FRENCH)

    hook = _page_service(monkeypatch, translate)
    terms = flow._service(Mock(), "pdf").term_memory(target_lang="fr", lang_pairs=())
    began, after_first = clock[0], 0
    for page in range(3):
        rows = [_row(i, "管道" * (page * 3 + i + 1) + ENGLISH) for i in range(3)]
        classify_and_translate(rows, translate=hook, source_lang="zh", target_lang="fr",
                               memory=terms, memory_file="a.pdf")
        after_first = after_first or len(retries)
        assert {row["translation"] for row in rows} == {FRENCH if limited_for == 30 else DRAFT}
    if limited_for != 30:
        assert len(retries) == after_first <= 15
        assert clock[0] - began <= LIMIT_WAIT_SECONDS + 1


def test_pages_with_one_limit_after_another_stay_within_the_file_budget(monkeypatch, clock, memory):  # noqa: F811
    """第一页限流 60 秒后恢复，后面又一直限流：第二页只能用剩下的额度，不会再等一整轮。"""
    monkeypatch.setenv(env_name(PAGE_TARGET_LANGUAGE_CHECK), "1")
    began, answered = clock[0], []

    def translate(texts, target, prompt, source_lang="zh"):
        if "wrong language" not in prompt:
            return dict.fromkeys(texts, DRAFT)
        if answered or clock[0] - began < 60:
            raise _RateLimited("429")
        answered.append(texts)
        return dict.fromkeys(texts, FRENCH)

    hook = _page_service(monkeypatch, translate)
    terms = flow._service(Mock(), "pdf").term_memory(target_lang="fr", lang_pairs=())
    got = []
    for page in range(3):
        rows = [_row(0, "管道" * (page + 1) + ENGLISH)]
        classify_and_translate(rows, translate=hook, source_lang="zh", target_lang="fr",
                               memory=terms, memory_file="a.pdf")
        got.append(rows[0]["translation"])
    assert got == [FRENCH, DRAFT, DRAFT]
    assert clock[0] - began <= LIMIT_WAIT_SECONDS + 1


@pytest.mark.parametrize("error,calls", [(None, MAX_RETRIES), (ConnectionError("offline"), BREAKER_THRESHOLD)])
def test_pages_of_one_file_share_the_count_and_the_breaker(monkeypatch, memory, error, calls):  # noqa: F811
    """120 句和连续 4 次都按整份文件算；换一份文件重新算。"""
    monkeypatch.setenv(env_name(PAGE_TARGET_LANGUAGE_CHECK), "1")
    retries = []

    def translate(texts, target, prompt, source_lang="zh"):
        if "wrong language" not in prompt:
            return dict.fromkeys(texts, DRAFT)
        retries.append(texts)
        if error:
            raise error
        return dict.fromkeys(texts, DRAFT)

    hook = _page_service(monkeypatch, translate)
    terms = flow._service(Mock(), "pdf").term_memory(target_lang="fr", lang_pairs=())
    for name, total in (("a.pdf", calls), ("b.pdf", calls + 1)):
        for page in range(3 if name == "a.pdf" else 1):
            count = 50 if name == "a.pdf" else 1
            rows = [_row(i, "管道" * (page * 50 + i + 1) + ENGLISH) for i in range(count)]
            classify_and_translate(rows, translate=hook, source_lang="zh", target_lang="fr",
                                   memory=terms, memory_file=name)
            assert all(row["language_review"] and row["translation"] == DRAFT for row in rows)
        assert len(retries) == total


@pytest.mark.parametrize("error,recovers,most", [
    (_RateLimited("usage_limit_reached: weekly limit reached"), False, 1),  # 周期额度用尽：等也没用，问一次就停
    (RuntimeError("rate_limit_exceeded"), False, 40),  # 不带 429 的短时限流：一直不好
    (RuntimeError("rate_limit_exceeded"), True, 120),  # 每句等一阵才成功：等待也要累计
])
def test_page_retries_follow_the_subscription_limit_rules(monkeypatch, clock, memory, error, recovers, most):  # noqa: F811
    """订阅账号有自己的限流规则：护栏照它判断，总等待仍不超过整份文件的额度。"""
    from core import subscription_concurrency

    monkeypatch.setenv(env_name("subscription_accounts_enabled"), "1")
    monkeypatch.setenv(env_name(PAGE_TARGET_LANGUAGE_CHECK), "1")
    retries, began = [], clock[0]
    scheduler = WeightedApiScheduler(1)
    scheduler._resource_key = ("subscription", "codex", "acct-1", "")

    def translate(texts, target, prompt, source_lang="zh"):
        if "wrong language" not in prompt:
            return dict.fromkeys(texts, DRAFT)
        retries.append(texts[0])
        if recovers and retries.count(texts[0]) > 3:
            return dict.fromkeys(texts, FRENCH)
        raise error

    try:
        rows = [_row(i, "管道" * (i + 1) + ENGLISH) for i in range(60)]
        classify_and_translate(rows, translate=_page_service(monkeypatch, translate, scheduler), source_lang="zh",
                               target_lang="fr", memory_file="a.pdf",
                               memory=flow._service(Mock(), "pdf").term_memory(target_lang="fr", lang_pairs=()))
    finally:
        subscription_concurrency.clear_subscription_account_health()
    assert 1 <= len(retries) <= most
    assert (rows[0]["translation"] == FRENCH) is recovers and rows[-1]["translation"] == DRAFT
    assert clock[0] - began <= LIMIT_WAIT_SECONDS + 1


def test_overlapping_waits_count_once(clock):
    """甲页等 0–100 秒，乙页等 50–60 秒且先结束：一共算 100 秒。"""
    budget, began = RetryBudget(), clock[0]
    clock[0] = began + 60
    budget.spend(began + 50)
    clock[0] = began + 100
    budget.spend(began)
    assert budget.left == LIMIT_WAIT_SECONDS - 100


def test_page_stop_is_not_reported_as_a_failure(monkeypatch):
    monkeypatch.setenv(env_name(PAGE_TARGET_LANGUAGE_CHECK), "1")
    stop, retries = threading.Event(), []

    def translate(texts, prompt, **kwargs):
        if "wrong language" not in prompt:
            return dict.fromkeys(texts, DRAFT)
        retries.append(texts)
        stop.set()
        return {}

    translate.should_stop = stop.is_set
    rows = [_row(i, "管道" * (i + 1) + ENGLISH) for i in range(9)]
    result = classify_and_translate(rows, translate=translate, source_lang="zh", target_lang="fr")
    assert len(retries) == 1 and not result["errors"]
    assert all(row["language_review"] for row in rows)


@pytest.mark.parametrize("capacity", [1, 20])
@pytest.mark.parametrize("retry_after,least", [(None, 3), ("5", 10)])
def test_each_resend_waits_as_long_as_the_service_asks(clock, capacity, retry_after, least):
    """并发还没降到最低时，真实的调度器只降档、不等待；护栏自己要等。降到最低时不重复等。"""
    error = _RateLimited("429")
    error.response = SimpleNamespace(status_code=429, headers={"Retry-After": retry_after} if retry_after else {})
    began = clock[0]
    guard = LanguageRetryGuard(scheduler=WeightedApiScheduler(capacity))
    assert guard.run(Mock(side_effect=[error, error, FRENCH])) == FRENCH and guard.open
    assert least <= clock[0] - began <= least + 5
