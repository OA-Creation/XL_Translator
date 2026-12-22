"""错语重译的安全边界：数字、保护名称、段内格式、字幕断句、取消、断网和过期结果。全部用假模型。"""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.formats.pdf.pdf_vector.classify import classify_and_translate
from core.internal_switches import FILE_TARGET_LANGUAGE_CHECK, PAGE_TARGET_LANGUAGE_CHECK, env_name
from core.target_language_check import has_quantity, retry_target_language
from core.translation_core.job import FileJob
from core.translation_core.rules_task import retry_wrong_language as retry_office
from core.translation_core.rules_text import retry_wrong_language as retry_file
from core.translation_core.rules_units import attach_marks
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
    assert bool(result.review_by_source) != accepted


def _file_job(tmp_path, source, engine, *, text=None):
    shell = Mock(target_lang="fr", source_lang="zh", stop_event=threading.Event(), label="")
    shell.service.engine.return_value = engine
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
