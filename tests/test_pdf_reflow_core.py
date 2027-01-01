"""PDF 段落重排（BabelDOC）的页接进统一翻译核心（开关 pdf_reflow_core，core/formats/pdf/pdf_reflow_core.py）。

钉住：BabelDOC 的占位符怎么变成核心的受保护片段和段内格式标记、再换回去；「我的规则」、记忆库整句复用、
翻完存记忆库在段落重排的页上生效；开关开着时任务先取段、核心翻、再拿定稿排版（查不到的段照旧问模型），
没过检查的页不再重排第二次；开关关着时 BabelDOC 收到的参数和以前一样。
"""

from __future__ import annotations

import functools
import json
import re
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from core.formats.pdf import babeldoc_component as component
from core import tm_manager
from core.formats.pdf.babeldoc_component import batch_items, single_item
from core.formats.pdf.pdf_reflow_core import AnswerLookup, ParagraphCollector, babeldoc_answer, paragraph_unit, translate_paragraphs
from core.text_translation_service import TextTranslationService
from core.user_rules.model import KIND_KEEP, KIND_PROTECT, MODE_CONTAINS, MODE_EQUALS, MODE_PATTERN, MODE_REGEX, Match, Pack, Rule
from core.user_rules.session import RuleSession, activate, deactivate
from settings import AppSettings
from translator_adapter import TranslatedUnit


def _zh(text: str) -> str:
    """假译文：一句中文，原文里的标记（⟦n⟧、<gN>）按原顺序留着；不带原文（带了会被当成残留，不存记忆库）。"""
    tokens = re.findall(r"⟦[^⟧]*⟧|</?g\d+>", text)
    return "译文" + "中".join(tokens) + f"共{len(text)}字。"


class Engine:
    """假模型：每段译成 :func:`_zh`；记下每批送了什么。"""

    engine_name = "openai/fake"

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.lock = threading.Lock()

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="en"):
        with self.lock:
            self.sent.extend(texts)
        return {text: _zh(text) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        with self.lock:
            self.sent.extend(texts)
        return [TranslationLanguageResult(text, _zh(text), source_lang="en", target_lang=target_lang)
                for text in texts]

    def chat(self, system, user):
        return ""


@pytest.fixture
def tm(tmp_path):
    with patch.object(tm_manager, "DB_PATH", tmp_path / "tm.db"), \
            patch.object(tm_manager, "BACKUPS_DIR", tmp_path / "backups"):
        tm_manager.init_db()
        yield


@pytest.fixture(autouse=True)
def _no_backoff():
    with patch("core.engine_dispatcher._backoff_sleep", lambda *args, **kwargs: None):
        yield


def _service(engine: Engine) -> TextTranslationService:
    settings = AppSettings(target_lang="zh")
    settings.tm.max_len = 200            # 默认只存 25 字以内的句子
    settings.pdf.smart_context = False   # 「自动识别场景」下短句另存成词条，这里只看整句
    with patch("core.engine_dispatcher.build_role_engine", return_value=engine):
        service = TextTranslationService(settings, surface_key="pdf", rate_surface="pdf_text", target_lang="zh",
                                         source_lang="en", marked_in="pdf_pages")
        service.engine()
    return service


def _rules() -> RuleSession:
    rules = [
        Rule(name="公司名", kind=KIND_PROTECT, match=Match(MODE_CONTAINS, "ACME Corp")),
        Rule(name="单独成段的公司名", kind=KIND_KEEP, match=Match(MODE_EQUALS, "ACME Corp")),
    ]
    session = RuleSession.build([Pack(name="我的规则", rules=rules)], target_lang="zh", surface="pdf")
    assert session is not None
    return session


# ── 占位符 ──────────────────────────────────────────────────────────────────


def test_formula_placeholders_are_protected_and_styles_become_marks():
    unit = paragraph_unit(3, "See <style id='2'>Table {v1}</style> for the values.", page=4)
    assert unit.text == "See Table {v1} for the values."
    assert unit.marked == "See <g2>Table {v1}</g2> for the values."
    assert unit.protected == ["{v1}"]
    assert unit.context == "第 4 页第 4 段" and unit.block == "page-4"
    written = TranslatedUnit(unit.id, unit.text, "数值见表 {v1}。", marked_translation="数值见<g2>表 {v1}</g2>。")
    assert babeldoc_answer(unit, written) == "数值见<style id='2'>表 {v1}</style>。"
    # 标记没完整回来：交纯译文（BabelDOC 按这一段的主样式排）
    assert babeldoc_answer(unit, TranslatedUnit(unit.id, unit.text, "数值见表 {v1}。")) == "数值见表 {v1}。"


def test_unpaired_styles_are_left_as_text_and_protected():
    unit = paragraph_unit(0, "a <style id='1'>b c")
    assert unit.marked == "" and unit.text == "a <style id='1'>b c"
    assert unit.protected == ["<style id='1'>"]



def test_a_raised_note_number_does_not_join_the_number_before_it() -> None:
    source = "Le lot 48<style id='2'>1</style> comprend 10<style id='3'>5</style> éléments."
    unit = paragraph_unit(0, source)
    assert unit.text == "Le lot 48¹ comprend 10⁵ éléments."
    assert unit.marked == "Le lot 48<g2>¹</g2> comprend 10<g3>⁵</g3> éléments."
    written = TranslatedUnit(unit.id, unit.text, "第48¹批含10⁵个构件。", marked_translation="第48<g2>¹</g2>批含10<g3>⁵</g3>个构件。")
    # 交还 BabelDOC 时仍是普通数字，缩小抬高由样式画。
    assert babeldoc_answer(unit, written, source) == "第48<style id='2'>1</style>批含10<style id='3'>5</style>个构件。"
    # 标记没回来时也不写成 481。
    assert babeldoc_answer(unit, TranslatedUnit(unit.id, unit.text, "第48¹批"), source) == "第48¹批"


def test_superscripts_the_page_already_has_stay() -> None:
    source = "Le lot 48<style id='2'>¹</style>"
    unit = paragraph_unit(0, source)
    written = TranslatedUnit(unit.id, unit.text, "第48¹批", marked_translation="第48<g2>¹</g2>批")
    assert babeldoc_answer(unit, written, source) == "第48<style id='2'>¹</style>批"


def test_other_styled_numbers_are_left_as_they_are() -> None:
    for source in ("Article <style id='1'>12</style>", "1<style id='1'>234</style>", "m<style id='1'>2</style>"):
        assert paragraph_unit(0, source).text == re.sub("<[^>]+>", "", source)

def test_pages_are_found_around_formulas(tmp_path):
    import fitz

    from core.formats.pdf.pdf_reflow_core import locate_pages

    source = tmp_path / "two.pdf"
    doc = fitz.open()
    for text in ("The first page says hello.", "where x is the load per metre of beam"):
        doc.new_page().insert_text((50, 80), text, fontsize=11)
    doc.save(source)
    assert locate_pages(source, [1, 2], ["where {v1} is the load per metre of beam", "Not on any page."]) == [2, 0]


def test_paragraphs_the_core_could_not_translate_go_back_to_the_model(tm, tmp_path):
    engine = Engine()
    service = _service(engine)
    engine.translate_batch = lambda texts, *a, **k: (_ for _ in ()).throw(RuntimeError("HTTP 500"))
    engine.translate_batch_with_sources = engine.translate_batch
    from core.translation_core.pipeline import Failure

    with pytest.raises(Failure):   # 一段都没拿到：整份算失败，这些页改走转 Word
        translate_paragraphs(
            ["One paragraph."], name="a.pdf", source_path=tmp_path / "a.pdf", work_dir=tmp_path / "core",
            service=service, term_memory=service.term_memory(), target_lang="zh", source_lang="en",
            extra_rules="", stop_event=threading.Event(), log=lambda *_a: None, progress=lambda _f: None,
            wait_if_paused=lambda: True, add_api_calls=lambda _n: None,
        )


def test_lookup_answers_known_paragraphs_and_asks_the_model_for_the_rest():
    asked: list[str] = []
    lookup = AnswerLookup({"Hello": "你好"}, lambda kind, text: asked.append(text) or "模型")
    assert lookup("plain", "Hello") == "你好"
    assert lookup("plain", "Other") == "模型"
    assert asked == ["Other"] and lookup.missed == 1
    collector = ParagraphCollector()
    assert collector("plain", "x") == "x" and collector.paragraphs == ["x"]
    # 取不出段落表的整批提示词：不当段落记，第二遍照以前问模型、不算对不上
    assert collector("llm", "prompt") == "prompt" and collector.paragraphs == ["x"]
    assert lookup("llm", "prompt") == "模型" and lookup.missed == 1


def test_the_paragraph_table_is_taken_from_babeldocs_batch_prompt():
    """段落走统一核心时 BabelDOC 仍走整批翻译（逐段翻译给的原文没有段内样式）：从提示词末尾取段落表。"""
    rows = [{"id": 0, "input": "Title", "layout_label": "title"},
            {"id": 1, "input": "Sample Author{v1}Example Coauthor{v2}<style id='3'>1</style>",
             "layout_label": "plain text"}]
    prompt = ("## Do NOT Modify\n... Example: ## Here is the input: is not this one\n"
              "## Here is the input:\n\n" + json.dumps(rows, indent=2))
    assert batch_items(prompt) == [(0, "Title"), (1, rows[1]["input"])]
    assert batch_items("Extract key terms\nInput Text:\n```x```") is None
    assert batch_items("## Here is the input:\n\n[{\"id\": 0}]") is None
    assert batch_items("## Here is the input:\n\nnot json") is None
    # 整批里译文和原文一样的段（取段那一遍全是这样），BabelDOC 会再单独问一次
    single = "## Output\n\nOutput ONLY the translated zh-CN text.\n\nNow translate the following text:\n\n3.8 W/(m{v1}K)"
    assert single_item(single) == "3.8 W/(m{v1}K)"
    assert single_item("Extract key terms") is None


# ── 段落走统一核心 ────────────────────────────────────────────────────────────


def test_my_rules_memory_and_storing_work_on_reflow_paragraphs(tm, tmp_path):
    tm_manager.insert_manual_entry_detailed("Keep the drawings dry.", "图纸保持干燥。", "en-zh")
    engine = Engine()
    service = _service(engine)
    paragraphs = [
        "The contract is signed by ACME Corp.",
        "ACME Corp",
        "The load is {v1} kN per metre.",
        "<style id='1'>Warning</style>: check the anchors.",
        "Keep the drawings dry.",
    ]
    token = activate(_rules())
    try:
        outcome = translate_paragraphs(
            paragraphs, name="spec.pdf", source_path=tmp_path / "spec.pdf", work_dir=tmp_path / "core",
            service=service, term_memory=service.term_memory(), target_lang="zh", source_lang="en",
            extra_rules="Copy every number.", stop_event=threading.Event(), log=lambda *_a: None,
            progress=lambda _f: None, wait_if_paused=lambda: True, add_api_calls=lambda _n: None,
        )
    finally:
        deactivate(token)
    answers = outcome.answers
    # 我的规则：公司名受保护（模型看不到原文里的公司名）、单独成段的原样保留、不送模型
    assert "ACME Corp" in answers["The contract is signed by ACME Corp."]
    assert not any("ACME Corp" in text for text in engine.sent)
    assert answers["ACME Corp"] == "ACME Corp"
    # 公式占位符原样回来；样式占位符换成标记送出、再换回来
    assert "{v1}" in answers["The load is {v1} kN per metre."]
    assert not any("{v1}" in text for text in engine.sent)
    assert answers["<style id='1'>Warning</style>: check the anchors."].count("<style id='1'>") == 1
    assert any("<g1>" in text for text in engine.sent)
    # 记忆库整句复用：不问模型
    assert answers["Keep the drawings dry."] == "图纸保持干燥。"
    assert "Keep the drawings dry." not in engine.sent
    # 翻完存进记忆库（存的是不带样式的那句；带公司名的那句译文里有拉丁字母，按残留规则不存）
    stored = tm_manager.lookup_batch(["Warning: check the anchors."], "en-zh")
    assert stored.get("Warning: check the anchors.")
    assert not outcome.stopped


@pytest.mark.parametrize(
    ("prefix", "matches", "masked", "skip_placement"),
    [
        ("ACME Corp", [Match(MODE_CONTAINS, "ACME Corp")], "⟦R1⟧", False),
        ("ACME Corp {v7}", [Match(MODE_CONTAINS, "ACME Corp")], "⟦R1⟧ ⟦1⟧", False),
        ("ACME Corp {v7}", [Match(MODE_REGEX, r"ACME Corp \S+")], "⟦R1⟧", False),
        ("https://example.org/client42{v7}", [Match(MODE_REGEX, r"https?://\S+")], "⟦R1⟧", False),
        ("REF {v7} ACME Corp", [Match(MODE_REGEX, r"\S+ ACME Corp"), Match(MODE_REGEX, r"REF \S+")],
         "REF ⟦R1⟧", False),
        ("REF {v7} https://example.org/client42", [Match(MODE_REGEX, r"\S+ https?://\S+"), Match(MODE_REGEX, r"REF \S+")],
         "REF ⟦R1⟧", False),
        ("REF {v7} <style id='2'>ACME Corp</style>", [Match(MODE_REGEX, r"\S+ ACME Corp"), Match(MODE_REGEX, r"REF \S+")],
         "REF ⟦R1⟧", True),
        ("Project ID ACME Corp", [Match(MODE_CONTAINS, "ID ACME Corp"), Match(MODE_CONTAINS, "Project ID")],
         "Project ⟦R1⟧", False),
        ("Order ID KX-2041", [Match(MODE_PATTERN, "ID KX-####"), Match(MODE_CONTAINS, "Order ID")],
         "Order ⟦R1⟧", False),
    ],
    ids=["name", "separate-masks", "name-spanning-formula", "url-spanning-formula",
         "overlap-name", "overlap-url", "overlap-split-style", "overlap-literal", "overlap-pattern"],
)
def test_mark_placement_does_not_disclose_my_rules_protected_name(tm, tmp_path, prefix, matches, masked, skip_placement):
    class PlacementEngine(Engine):
        def __init__(self) -> None:
            super().__init__()
            self.placement_requests: list[str] = []

        def translate_batch(self, texts, target_lang, system_prompt, source_lang="en"):
            self.sent.extend(texts)
            return {
                text: text.replace("<g1>", "").replace("</g1>", "").replace("Bauplan", "设计方案")
                for text in texts
            }

        def chat(self, system, user):
            if system.startswith("你是文档排版助手"):
                self.placement_requests.append(user)
                return json.dumps([f"{masked} <g1>设计方案</g1>"], ensure_ascii=False)
            return ""

    engine = PlacementEngine()
    service = _service(engine)
    source = f"{prefix} <style id='1'>Bauplan</style>"
    rules = RuleSession.build(
        [Pack(name="test", rules=[Rule(name=m.value, kind=KIND_PROTECT, match=m) for m in matches])],
        target_lang="zh",
        surface="pdf",
    )
    token = activate(rules)
    try:
        outcome = translate_paragraphs(
            [source], name="spec.pdf", source_path=tmp_path / "spec.pdf", work_dir=tmp_path / "core",
            service=service, term_memory=service.term_memory(), target_lang="zh", source_lang="en",
            extra_rules="", stop_event=threading.Event(), log=lambda *_a: None, progress=lambda _f: None,
            wait_if_paused=lambda: True, add_api_calls=lambda _n: None,
        )
    finally:
        deactivate(token)

    assert engine.sent == [f"{masked} Bauplan"]
    assert [row["hits"] for row in rules.report()] == [1] + [0] * (len(matches) - 1)
    if skip_placement:
        assert engine.placement_requests == []
        assert outcome.answers[source] == f"{paragraph_unit(1, prefix).text} 设计方案"
        return
    assert len(engine.placement_requests) == 1
    assert "ACME Corp" not in engine.placement_requests[0]
    assert "example.org" not in engine.placement_requests[0]
    assert json.loads(engine.placement_requests[0]) == [{
        "原文": f"{masked} <g1>Bauplan</g1>",
        "译文": f"{masked} 设计方案",
        "插入": "<g1>…</g1>",
    }]
    assert outcome.answers[source] == f"{prefix} <style id='1'>设计方案</style>"


# ── 任务里：开关开着 ─────────────────────────────────────────────────────────

_PARAGRAPHS = ["Applicants must show a valid passport.", "Travel insurance is required."]


class _CoreRuns:
    """假 BabelDOC：取段那一遍把段落一段段交出来；排版那一遍再要一次译文（多一段取段时没有的）。"""

    def __init__(self, good_pages: set[int]) -> None:
        self.good_pages = good_pages
        self.calls: list[dict] = []

    def __call__(self, source, work_dir, *, pages, lang_in, lang_out, translate, workers, custom_prompt="",
                 glossary=None, progress=None, should_stop=None, paths=None, plain_only=False, collect_only=False,
                 font_family=""):
        from tests.test_babeldoc_component import _babeldoc_output

        texts = list(_PARAGRAPHS) if collect_only else [*_PARAGRAPHS, "A paragraph seen only now."]
        answers = [translate("plain", text) for text in texts]
        self.calls.append({"pages": list(pages), "collect_only": collect_only, "plain_only": plain_only,
                           "workers": workers, "answers": answers})
        if collect_only:
            return component.BabelDocResult(True)
        output = Path(work_dir) / "out" / "mono.pdf"
        _babeldoc_output(Path(source), output, self.good_pages)
        if progress is not None:
            progress(100.0)
        return component.BabelDocResult(True, output_pdf=str(output), version="0.7.1")


def _layout_pages_follow_the_old_route(monkeypatch) -> None:
    """这里量段落重排本身：合成的单行页算版式页，不让它们先走原位替换。"""
    monkeypatch.setattr("core.formats.pdf.pdf_routes.layout_inplace_first", lambda _settings: False)


def test_the_task_collects_translates_then_typesets(tm, tmp_path, monkeypatch):
    from core.formats.pdf.pdf_vector import InplaceHooks
    from tests.test_babeldoc_component import _run_task, _sorted_pages

    _layout_pages_follow_the_old_route(monkeypatch)
    engine = Engine()
    service = _service(engine)
    fake = _CoreRuns(good_pages={1})
    with patch("core.formats.pdf.pdf_vector.InplaceHooks", functools.partial(InplaceHooks, text_service=service)):
        _runner, record, client, logs, chats, word = _run_task(tmp_path, fake_babeldoc=fake)
    collect, typeset, retry = fake.calls
    assert collect["collect_only"] and collect["workers"] == 1 and collect["answers"] == _PARAGRAPHS
    assert typeset["plain_only"] and not typeset["collect_only"]
    # 取到的段落问一次核心（一批），排版时直接查定稿；取段时没有的那一段照旧直接问模型
    assert typeset["answers"][:2] == [_zh(text) for text in _PARAGRAPHS]
    assert sorted(engine.sent) == sorted(_PARAGRAPHS)
    assert typeset["answers"][2] == "你好" and len(chats) == 2   # 排版、再排各问一次
    assert any("1 段和取段时对不上" in text for _level, text in logs)
    # 第 2 页没过检查：有段直接问了模型（译文会变），只拿这一页再排一次，照样查定稿；还不过才转 Word
    assert retry["pages"] == [2] and retry["plain_only"] and retry["answers"][:2] == typeset["answers"][:2]
    assert word == [1] and len(client.calls) == 0
    first, second = _sorted_pages(record)
    assert first.babeldoc_status == "done" and second.babeldoc_status != "done"


def test_without_a_model_answer_in_the_layout_pass_failing_pages_are_not_laid_out_again(tm, tmp_path, monkeypatch):
    from core.formats.pdf.pdf_vector import InplaceHooks
    from tests.test_babeldoc_component import _run_task

    class _AllKnown(_CoreRuns):
        def __call__(self, source, work_dir, **kwargs):
            if not kwargs.get("collect_only"):
                original = kwargs["translate"]
                kwargs["translate"] = lambda kind, text: original(kind, text) if text in _PARAGRAPHS else "x"
            return super().__call__(source, work_dir, **kwargs)

    _layout_pages_follow_the_old_route(monkeypatch)
    fake = _AllKnown(good_pages={1})
    with patch("core.formats.pdf.pdf_vector.InplaceHooks", functools.partial(InplaceHooks, text_service=_service(Engine()))):
        _runner, _record, _client, _logs, chats, word = _run_task(tmp_path, fake_babeldoc=fake)
    assert len(fake.calls) == 2 and word == [1] and chats == []


def test_an_error_in_the_core_sends_the_pages_to_word_not_the_task_down(tm, tmp_path, monkeypatch):
    from core.formats.pdf.pdf_vector import InplaceHooks
    from tests.test_babeldoc_component import _run_task, _sorted_pages

    _layout_pages_follow_the_old_route(monkeypatch)
    service = _service(Engine())
    fake = _CoreRuns(good_pages={1, 2})
    with patch("core.formats.pdf.pdf_vector.InplaceHooks", functools.partial(InplaceHooks, text_service=service)), \
            patch("core.formats.pdf.pdf_reflow_core.translate_paragraphs", side_effect=OSError("disk full")):
        _runner, record, _client, logs, _chats, word = _run_task(tmp_path, fake_babeldoc=fake)
    assert len(fake.calls) == 1 and word == [2]
    assert all(page.babeldoc_status != "done" for page in _sorted_pages(record))
    assert any("段落重排出错" in text for level, text in logs if level == "WARN")


def test_without_a_text_service_babeldoc_asks_the_model_itself(tmp_path, monkeypatch):
    # 原位替换的回调里没有文本翻译服务（text_service）时不接核心：BabelDOC 收到的参数和接核心以前一样
    from tests.test_babeldoc_component import _Runs, _run_task

    _layout_pages_follow_the_old_route(monkeypatch)
    fake = _Runs(good_pages={1, 2})
    _run_task(tmp_path, fake_babeldoc=fake)   # _Runs 不收 plain_only：收到就会报错
    assert len(fake.calls) == 1 and fake.calls[0]["reply"] == "你好"


def test_collecting_stops_once_babeldoc_has_asked_for_every_paragraph():
    import asyncio

    sent: list[dict] = []

    async def events(last: str):
        yield {"type": "progress_update", "stage": "Parse Page Layout", "overall_progress": 10.0}
        yield {"type": "progress_update", "stage": component.TRANSLATE_STAGE, "overall_progress": 50.0}
        yield {"type": last, "stage": component.TRANSLATE_STAGE if last == "progress_end" else "Typesetting",
               "overall_progress": 60.0}
        raise AssertionError("排版不该再跑")

    protocol = type("P", (), {"send": lambda self, message: sent.append(message)})()
    for last in ("progress_end", "progress_update"):
        result = asyncio.run(component._consume(events(last), protocol, stop_after=component.TRANSLATE_STAGE))
        assert result is component._COLLECTED


def test_the_profile_written_for_the_whole_pdf_is_reused():
    from core.formats.pdf.pdf_reflow_core import _ReflowService

    asked: list[list[str]] = []
    service = type("S", (), {"document_profile": lambda self, texts, **_k: asked.append(texts) or "new",
                             "system_prompt": lambda self: "BASE"})()
    assert _ReflowService(service, "RULES", "整份文件的说明").document_profile(["a"]) == "整份文件的说明"
    assert _ReflowService(service, "RULES", "").document_profile(["a"]) == ""     # 「自动识别场景」关着
    assert _ReflowService(service, "RULES", None).document_profile(["a"]) == "new" and asked == [["a"]]
    assert _ReflowService(service, "RULES").system_prompt() == "BASE\nRULES"
