"""夹杂多种语言的译文、PDF 里转 Word 的译文也进续译记录：停下后接着翻，付过钱的不再问（假模型、自编内容）。"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document

from core.formats.pdf import pdf_word_route
from core.mixed_language import MIXED_ACTION_TRANSLATE, translate_mixed_language_texts
from core.translation_core import resume_ledger
from core.translation_core.pipeline import CoreFlow
from core.translation_core.rules_text import translate_mixed
from engines.base_engine import TranslationEngine
from settings import AppSettings
from tests import test_word_resume
from tests.test_translation_only_mixed import CONCRETE, FIXED, REBAR, KeepsForeignEngine

DOOR = "防火门 fire door"
WINDOW = "铝合金窗 window"


class Mixed(TranslationEngine):
    """按 ``stop_after`` 次回答后当作用户按了停止；记下问过哪些句子。"""

    engine_name = "fake/mixed"

    def __init__(self, stop_after: int = 99) -> None:
        self.asked: list[str] = []
        self.left = stop_after
        self.stopped = False

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        raise AssertionError("这里只有夹杂多种语言的内容")

    def chat(self, system: str, user: str) -> str:
        items = json.loads(user)
        self.asked += [item["text"] for item in items]
        self.left -= 1
        self.stopped = self.left <= 0
        return json.dumps([{"id": item["id"], "action": MIXED_ACTION_TRANSLATE,
                            "translation": "Porte" if item["text"] == DOOR else "Châssis"} for item in items])


def run(path: Path, model, texts, *, previous: Path | None = None, only: bool = False, fp: str = "fp"):
    writer = resume_ledger.LedgerWriter(path)
    replay = resume_ledger.load([previous]) if previous else None
    if replay is not None:
        replay.carry(writer)
    return translate_mixed_language_texts(
        texts, engine=resume_ledger.ReplayEngine(model, fp=fp, replay=replay, writer=writer),
        target_lang="fr", system_prompt="base", max_items_per_batch=1, retry_attempts=1,
        should_stop=lambda: getattr(model, "stopped", False), translation_only=only,
    )


def test_continuing_asks_only_for_what_is_missing(tmp_path: Path) -> None:
    first = Mixed(stop_after=1)
    run(tmp_path / "1.jsonl", first, [DOOR, WINDOW])
    assert first.asked == [DOOR]

    second = Mixed()
    results = run(tmp_path / "2.jsonl", second, [DOOR, WINDOW], previous=tmp_path / "1.jsonl")
    assert second.asked == [WINDOW]
    assert {text: result.translation for text, result in results.items()} == {DOOR: "Porte", WINDOW: "Châssis"}

    # 第二份记录自己就够用：第三次一个请求都不发。
    third = Mixed()
    assert {t: r.translation for t, r in run(tmp_path / "3.jsonl", third, [DOOR, WINDOW], previous=tmp_path / "2.jsonl").items()} == {
        DOOR: "Porte", WINDOW: "Châssis"}
    assert third.asked == []


def test_other_settings_ask_again(tmp_path: Path) -> None:
    run(tmp_path / "1.jsonl", Mixed(), [DOOR])
    for name, changed in (("2", {"fp": "other"}), ("3", {"only": True})):
        model = Mixed()
        run(tmp_path / f"{name}.jsonl", model, [DOOR], previous=tmp_path / "1.jsonl", **changed)
        assert model.asked == [DOOR], changed


@pytest.mark.parametrize("fixes", [True, False])
def test_retried_answers_come_back_with_the_same_marks(tmp_path: Path, fixes: bool) -> None:
    """重试、复查过的（改好的和没改好、要标需复核的）接着翻时都不再问，标记也一样。"""
    once = run(tmp_path / "1.jsonl", KeepsForeignEngine(fixes_on_retry=fixes), [REBAR, CONCRETE], only=True)
    again = KeepsForeignEngine(fixes_on_retry=fixes)
    twice = run(tmp_path / "2.jsonl", again, [REBAR, CONCRETE], previous=tmp_path / "1.jsonl", only=True)
    assert again.systems == []
    assert {t: (r.translation, r.mark_kind) for t, r in twice.items()} == {t: (r.translation, r.mark_kind) for t, r in once.items()}


def test_an_answer_cut_off_before_its_retry_gets_the_retry(tmp_path: Path) -> None:
    class Cut(KeepsForeignEngine):
        stopped = False

        def chat(self, system: str, user: str) -> str:
            self.stopped = True
            return super().chat(system, user)

    run(tmp_path / "1.jsonl", Cut(fixes_on_retry=True), [REBAR], only=True)
    model = KeepsForeignEngine(fixes_on_retry=True)
    results = run(tmp_path / "2.jsonl", model, [REBAR], previous=tmp_path / "1.jsonl", only=True)
    assert results[REBAR].translation == FIXED[REBAR][1]
    assert all("上一轮结果未通过质量校验" in s or "verdict" in s for s in model.systems), "第一遍的回答已经付过钱"


def test_finished_retries_survive_a_stop_in_a_later_retry(tmp_path: Path) -> None:
    """一批里两句都要重试，第二句重试时停下：第一句改好的已经付过钱，接着翻时不再问。"""

    class Cut(KeepsForeignEngine):
        stopped = False

        def chat(self, system: str, user: str) -> str:
            self.stopped = self.stopped or CONCRETE in user and not user.count(REBAR)
            return super().chat(system, user)

    def once(name: str, model, previous: Path | None = None):
        writer = resume_ledger.LedgerWriter(tmp_path / name)
        replay = resume_ledger.load([previous]) if previous else None
        return translate_mixed_language_texts(
            [REBAR, CONCRETE], engine=resume_ledger.ReplayEngine(model, fp="fp", replay=replay, writer=writer),
            target_lang="fr", system_prompt="base", retry_attempts=2, translation_only=True,
            should_stop=lambda: getattr(model, "stopped", False),
        )

    once("1.jsonl", Cut(fixes_on_retry=True))
    asked: list[str] = []
    model = KeepsForeignEngine(fixes_on_retry=True)
    plain_chat = model.chat
    model.chat = lambda system, user: asked.append(user) or plain_chat(system, user)
    results = once("2.jsonl", model, tmp_path / "1.jsonl")
    assert {t: r.translation for t, r in results.items()} == {t: FIXED[t][1] for t in (REBAR, CONCRETE)}
    assert not [user for user in asked if REBAR in user]


@pytest.mark.parametrize("after_retry", [False, True])
def test_an_uncertain_verdict_is_kept_but_a_failed_request_is_asked_again(tmp_path: Path, after_retry: bool) -> None:
    class Unsure(KeepsForeignEngine):
        down = False

        def chat(self, system: str, user: str) -> str:
            if self.down:
                raise RuntimeError("down")
            if isinstance(json.loads(user), list) and (not after_retry or "上一轮结果未通过质量校验" in system):
                self.systems.append(system)
                return json.dumps([{"id": "m0001", "action": "uncertain", "translation": "", "note": "?"}])
            return super().chat(system, user)

    def settle(name: str, model, previous: str = ""):
        return run(tmp_path / name, model, [REBAR], previous=tmp_path / previous if previous else None, only=True)

    lost = Unsure(fixes_on_retry=True)
    lost.down = True
    settle("0.jsonl", lost)
    first = Unsure(fixes_on_retry=True)
    once = settle("1.jsonl", first, "0.jsonl")
    assert first.systems, "没答成的要再问"
    again = Unsure(fixes_on_retry=True)
    twice = settle("2.jsonl", again, "1.jsonl")
    assert again.systems == []
    assert once[REBAR].action == twice[REBAR].action == "uncertain"
    assert once[REBAR].mark_kind == twice[REBAR].mark_kind


@pytest.mark.parametrize("failing", ["retry", "review"])
def test_a_failed_retry_or_review_is_done_again(tmp_path: Path, failing: str) -> None:
    """第一遍的译文没过检查，重试或复查又因为断线、限流没答成（没有人按停止）：不算定了，接着翻时再补。"""

    class Broken(KeepsForeignEngine):
        def chat(self, system: str, user: str) -> str:
            if isinstance(json.loads(user), dict) == (failing == "review") and (
                failing == "review" or "上一轮结果未通过质量校验" in system
            ):
                raise RuntimeError("down")
            return super().chat(system, user)

    run(tmp_path / "1.jsonl", Broken(fixes_on_retry=False), [REBAR], only=True)
    model = KeepsForeignEngine(fixes_on_retry=True)
    results = run(tmp_path / "2.jsonl", model, [REBAR], previous=tmp_path / "1.jsonl", only=True)
    assert results[REBAR].translation == FIXED[REBAR][1]
    assert all("上一轮结果未通过质量校验" in s or "verdict" in s for s in model.systems), "第一遍的回答已经付过钱"


def test_a_failed_retry_counts_even_when_the_review_answered_first(tmp_path: Path) -> None:
    """复查先放行了一个仍有外文的「疑似写错」，重试随后没答成：同样不算定了。"""

    class Broken(KeepsForeignEngine):
        def chat(self, system: str, user: str) -> str:
            if isinstance(json.loads(user), dict):
                return json.dumps({"verdict": "accept"})
            if "上一轮结果未通过质量校验" in system:
                time.sleep(0.2)
                raise RuntimeError("down")
            return json.dumps([{"id": "m0001", "action": "foreign_noise_suspected",
                                "translation": "Armatures Rebar HRB400 Ø12", "note": ""}])

    run(tmp_path / "1.jsonl", Broken(fixes_on_retry=False), [REBAR], only=True)
    results = run(tmp_path / "2.jsonl", KeepsForeignEngine(fixes_on_retry=True), [REBAR], previous=tmp_path / "1.jsonl", only=True)
    assert results[REBAR].translation == FIXED[REBAR][1]


def test_counts_include_mixed_answers(tmp_path: Path) -> None:
    path = tmp_path / "1.jsonl"
    writer = resume_ledger.LedgerWriter(path)
    writer.file("*", 3)
    writer.mixed("fp", DOOR, (MIXED_ACTION_TRANSLATE, "Porte", "", "", True))
    assert resume_ledger.load([path]).counts() == (0, 1)
    assert resume_ledger.file_progress(path) == {"*": (3, 1)}


def test_per_file_formats_send_mixed_text_through_the_record(tmp_path: Path) -> None:
    """PPT、文本这些按文件走的：主流程把记账那层交给专门通道。"""
    path = tmp_path / "1.jsonl"
    model = Mixed()
    writer = resume_ledger.LedgerWriter(path)
    shell = SimpleNamespace(
        stop_event=SimpleNamespace(is_set=lambda: False), target_lang="fr", source_lang="zh",
        add_api_calls=lambda n: None, log=lambda *a: None,
        service=SimpleNamespace(engine=lambda: model, api_scheduler=None, system_prompt=lambda: "P",
                                rate=SimpleNamespace(concurrency=1, batch_items=8, batch_chars=3200, item_retry=1)),
    )
    job = SimpleNamespace(shell=shell, mixed=[DOOR], translations={}, origins={}, reasons={}, mark_engine=None)
    flow = CoreFlow(shell, resume_writer=writer)
    translate_mixed(job, prompt="P", progress=None, on_error=None, retranslate=lambda batch: {}, engine=flow._resume_engine(job))
    assert job.translations == {DOOR: "Porte"}
    assert resume_ledger.load([path]).counts() == (0, 1)


class Plain(TranslationEngine):
    """每批一段；第一批交回后停下。"""

    engine_name = "fake/plain"

    def __init__(self, stop: bool) -> None:
        self.asked: list[str] = []
        self.stop = stop
        self.stopped = False

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.asked += texts
        self.stopped = self.stop
        return {text: f"Paragraph number {re.sub(r'[^0-9]', '', text)} is ready." for text in texts}

    def chat(self, system: str, user: str) -> str:
        return "{}"


def test_word_segment_of_a_pdf_keeps_its_paid_answers(tmp_path: Path, monkeypatch) -> None:
    texts = [f"第 {n} 段正文已经写好。" for n in (11, 22, 33)]
    monkeypatch.setattr(pdf_word_route, "convert_pdf_to_docx",
                        lambda _pdf, docx, **_k: test_word_resume.WordResumeTests._make_docx(docx, texts))
    monkeypatch.setattr(pdf_word_route, "math_symbols_in_math_font", lambda _path: None)

    def segment(name: str, model: Plain, previous: Path | None = None):
        path = tmp_path / f"{name}.jsonl"
        replay = resume_ledger.load([previous]) if previous else None
        writer = resume_ledger.start_record(path, surface="pdf", target_lang="en", files=["a.pdf"], replay=replay)
        monkeypatch.setattr("core.word_task_runner.build_engine", lambda _settings: model)
        monkeypatch.setattr("core.word_task_runner.check_translation_api_config",
                            lambda *_a, **_k: SimpleNamespace(ok=True, message="", detail=""))
        settings = AppSettings(source_lang="zh", target_lang="en")
        settings.pdf.target_lang = "en"
        settings.rate.pdf_text.batch_items = 1
        settings.rate.pdf_text.concurrency = 1
        result = pdf_word_route.translate_pdf_via_word(
            tmp_path / "a.pdf", tmp_path / name, tmp_path / f"{name}.docx", settings,
            source_lang="zh", should_stop=lambda: model.stopped, log=lambda *_a: None,
            resume_records=(writer, replay),
        )
        return path, result

    first = Plain(stop=True)
    record, result = segment("one", first)
    assert result.stopped and first.asked
    assert "*" not in resume_ledger.file_progress(record), "记录是整份 PDF 的，不按这一段算总数"

    second = Plain(stop=False)
    _, result = segment("two", second, record)
    assert result.ok, result.error
    assert sorted(second.asked) == sorted(set(texts) - set(first.asked))
    assert len([p for p in Document(result.output_path).paragraphs if p.text.startswith("Paragraph number")]) == 3
