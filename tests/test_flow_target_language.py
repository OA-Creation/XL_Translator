"""错语基线。判定器测应有的结果，各条流程记录实际请求和写回。"""

from collections import Counter
from contextlib import contextmanager
import json
from pathlib import Path
import threading
from unittest.mock import patch

import pytest

from core import tm_manager
from core.adapter_runner import AdapterTaskRunner
from core.format_adapter import BUNDLED_ADAPTERS_DIR, InProcessAdapterHost
from core.target_language_check import wrong_target_language
from core.task_runner_messages import DoneMsg
from core.text_translation_service import TextTranslationService
from settings import AppSettings
from tests import test_drawing_core_cad as cad
from tests import test_page_core_pdf as page
from tests import test_pdf_reflow_core as reflow
from tests import test_task_core_excel as excel
from tests import test_task_core_word as word
from tests.fixtures.cli_engine import EchoEngine
from tests.test_adapter_runner import _item
from translator_adapter import MODE_TRANSLATION_ONLY, TranslatedUnit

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


@contextmanager
def _isolated(case):
    try:
        case.setUp()
        yield case
    finally:
        case.doCleanups()


def _check_requests(sent, *, retry_kana=False):
    expected = Counter(ANSWERS.keys())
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
    _check_requests(text for call in json.loads(result["calls"]) for text in call[0])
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


def test_pdf_reflow(memory, tmp_path, monkeypatch):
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
    _check_requests(engine.sent)
    assert result.answers == ANSWERS


class _Engine(EchoEngine):
    def __init__(self):
        self.sent = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.sent.extend(texts)
        answers = super().translate_batch(
            texts, target_lang, system_prompt, source_lang
        )
        return {text: ANSWERS.get(text, value) for text, value in answers.items()}

    def chat(self, system, user):
        return ""


@pytest.mark.parametrize("adapter", ["pptx", "text", "subtitle"])
def test_file(memory, tmp_path, adapter):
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
    _check_requests(engine.sent)
    output = Path(done.file_results[0]["output_path"])
    assert set(ANSWERS.values()) <= {u.text for u in host.extract(output)}
