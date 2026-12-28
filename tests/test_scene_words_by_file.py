"""「自动识别场景」下，没过质检的短词不能存成场景词条：PPT、文本、字幕，加上 Excel、Word。"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from api.surfaces.adapter import AdapterSurface
from api.surfaces.base import RunnerRequest
from api.task_contracts import TaskOptions
from core import tm_manager
from core.document_profile import is_context_sensitive
from core.format_adapter import BUNDLED_ADAPTERS_DIR, InProcessAdapterHost, load_manifest
from core.language_preflight import LANGUAGE_PREFLIGHT_SYSTEM_PROMPT
from core.residual_classifier import short_word_left_untranslated
from core.task_runner_messages import DoneMsg, StoppedMsg
from core.term_session import TaskTermSession
from core.translation_core.rules_task import short_words
from settings import AppSettings, ExtensionSettings
from tests import test_task_core_excel as excel
from tests import test_task_core_word as word
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_adapter_runner import FakeEngine, _drain, _item
from tests.test_term_memory_paths import TM_SETTINGS

FORMATS = ("text", "subtitle", "pptx")
DECK = Path(__file__).resolve().parent / "fixtures" / "pptx" / "mixed.pptx"
#: 前两个没过质检（少了括号、夹着原文），第三个是好的。
BRACKET, RESIDUAL, GOOD = "（甲）", "图乙", "详图"
NOTE = "建筑施工图说明"
SENTENCE = "本图所有尺寸以毫米为单位"
ANSWERS = {
    BRACKET: "(A",
    RESIDUAL: "Fig. 乙",
    GOOD: "Détail",
    SENTENCE: "Toutes les dimensions de ce plan sont en millimètres",
}


class SceneEngine(FakeEngine):
    """按表回答；值是列表时一次用一个，用完一直用最后一个。``stop_on`` 出现在请求里时停任务。"""

    def __init__(self, answers: dict[str, Any], stop_on: str = "") -> None:
        super().__init__()
        self.answers = {text: list(v) if isinstance(v, list) else [v] for text, v in answers.items()}
        self.stop_on = stop_on
        self.stop: Any = None

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        with self.lock:
            self.calls.append(list(texts))
            self.prompts.append(system_prompt)
        if self.stop_on and self.stop_on in system_prompt:
            self.stop()
        return {t: self.answers[t].pop(0) if len(self.answers[t]) > 1 else self.answers[t][0] for t in texts}

    def chat(self, system, user):
        with self.lock:
            self.chats.append(system)
        return '{"source_langs": ["zh"]}' if system == LANGUAGE_PREFLIGHT_SYSTEM_PROMPT else f"文档：{NOTE}"


def _write(fmt: str, path: Path, lines: list[str]) -> Path:
    if fmt == "text":
        path.write_text("\n\n".join(lines) + "\n", encoding="utf-8")
    elif fmt == "subtitle":
        cues = [f"{i + 1}\n00:00:{i * 9:02d},000 --> 00:00:{i * 9 + 5:02d},000\n{t}\n" for i, t in enumerate(lines)]
        path.write_text("\n".join(cues), encoding="utf-8")
    else:
        # 第一张幻灯片换成要测的几段，其余地方的文字清空。
        ns = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
        body = "".join(f"<a:p {ns}><a:r><a:t>{t}</a:t></a:r></a:p>" for t in lines)
        slide = (
            f'<p:sld {ns} xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"><p:cSld><p:spTree>'
            '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
            '<p:sp><p:nvSpPr><p:cNvPr id="2" name="T"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr/>'
            f"<p:txBody><a:bodyPr/>{body}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
        )
        with zipfile.ZipFile(DECK) as src, zipfile.ZipFile(path, "w") as out:
            for name in src.namelist():
                data = src.read(name)
                if name == "ppt/slides/slide1.xml":
                    data = slide.encode()
                elif name.endswith(".xml"):
                    data = re.sub(rb"<a:t>[^<]*</a:t>", b"<a:t></a:t>", data)
                out.writestr(name, data)
    return path


@pytest.fixture
def run(request, tmp_path):
    case = IsolatedAppDataTestCase()
    case.setUp()
    request.addfinalizer(case.doCleanups)
    request.addfinalizer(case.tearDown)
    tm_manager.init_db()

    def _run(fmt: str, engine: SceneEngine, files: list[list[str]], *, source_lang: str = "zh", resume_from: str = ""):
        folder = BUNDLED_ADAPTERS_DIR / fmt
        manifest = load_manifest(folder)
        suffix = {"text": ".txt", "subtitle": ".srt", "pptx": ".pptx"}[fmt]
        paths = [_write(fmt, tmp_path / f"{i}{suffix}", lines) for i, lines in enumerate(files)]
        settings = AppSettings(target_lang="fr")
        settings.extensions[fmt] = ExtensionSettings(smart_context=True)
        with (
            patch("core.engine_dispatcher.build_role_engine", return_value=engine),
            patch("core.engine_dispatcher._backoff_sleep", lambda *a, **k: None),
        ):
            runner = AdapterSurface(manifest, InProcessAdapterHost(folder, manifest)).build_runner(
                RunnerRequest(
                    files=[_item(path) for path in paths], settings=settings, source_root=tmp_path,
                    options=TaskOptions(options={}, resume_output_dir=str(resume_from)), source_lang=source_lang,
                    key_overrides={},
                )
            )
            engine.stop = runner._stop_event.set
            runner.start()
            messages = _drain(runner, timeout=60)
        return runner, next(m for m in reversed(messages) if isinstance(m, (DoneMsg, StoppedMsg)))

    return _run


def _memory() -> dict[str, list[tuple[str, str]]]:
    with tm_manager._get_conn() as conn:
        rows = conn.execute("SELECT source_text, target_text, note FROM tm_entries ORDER BY id").fetchall()
    out: dict[str, list[tuple[str, str]]] = {}
    for source, target, note in rows:
        out.setdefault(source, []).append((target, note))
    return out


@pytest.mark.parametrize("source_lang", ["zh", "auto"])
@pytest.mark.parametrize("fmt", FORMATS)
def test_flagged_short_words_are_not_saved(run, fmt, source_lang):
    _, end = run(fmt, SceneEngine(ANSWERS), [list(ANSWERS)], source_lang=source_lang)
    stored = _memory()
    assert set(stored) == {GOOD, SENTENCE}
    assert stored[GOOD] == [(ANSWERS[GOOD], NOTE)]
    # 译文和需复核标记不变：错的照样写出，照样列进清单。
    review = {item["excerpt"]: item["action"] for item in end.review["items"]}
    assert review[BRACKET] == review[RESIDUAL] == "已保留译文" and GOOD not in review


@pytest.mark.parametrize(("source", "wrong", "right"), [(BRACKET, "(A", "(A)"), ("（一）", "(1", "(1)")])
@pytest.mark.parametrize("fmt", FORMATS)
def test_a_word_fixed_by_the_retry_is_saved(run, fmt, source, wrong, right):
    run(fmt, SceneEngine({**ANSWERS, source: [wrong, right]}), [[source, SENTENCE]])
    assert _memory()[source] == [(right, NOTE)]


@pytest.mark.parametrize(
    ("source", "answers"),
    [("（图乙）", ["(Fig. B", "(Fig. 乙)"]), ("（一）", ["(1", "(一)"]), ("（万）", ["(10 000", "(万)"])],
    ids=["residual", "numbering", "unit"],
)
@pytest.mark.parametrize("fmt", FORMATS)
def test_a_retry_that_brings_the_source_back_is_not_saved(run, fmt, source, answers):
    """自愈补齐了括号，却把原文的字又带回译文：质量核对放行，入库前的残留检查要拦下，能自动改的序号也不例外。"""
    engine = SceneEngine({**ANSWERS, source: answers})
    run(fmt, engine, [[source, GOOD, SENTENCE]])
    assert engine.sent.count(source) == 2
    assert set(_memory()) == {GOOD, SENTENCE}


TARGETS = ("ja", "zh", "zh-TW", "fr", "ko", "x-custom-yue")
ALL = set(TARGETS)
CHINESE = {"zh", "zh-TW"}
#: 原文类型 × 译文类型：每行列出哪些目标语言该存，其余都不该存。
SAVED_BY_TARGET = [
    # 去掉括号、空格、全半角后和原文一样：哪种目标语言都不存。
    ("（一）", "(一)", set()),
    ("（万）", "(万)", set()),
    ("（图乙）", "(图乙)", set()),
    ("（上り）", "(上り)", set()),
    ("（上り）", "上り", set()),
    ("ｱ棟", "ア棟", set()),
    ("ﾊﾞﾙﾌﾞ", "バルブ", set()),
    ("【甲】", "「 甲 」", set()),
    ("（Ａ１）", "(A1)", set()),
    # 原文只有汉字。
    ("（一）", "(1)", ALL),
    ("（甲）", "(갑)", ALL),
    ("・甲", "・A", ALL),
    ("图", "圖", {"ja", *CHINESE, "x-custom-yue"}),
    ("图甲", "圖甲", {"ja", *CHINESE}),
    ("图甲", "図甲", {"ja", *CHINESE}),
    ("图乙", "Fig. 乙", {"ja", *CHINESE}),
    ("图乙", "Fig. 图乙", {"ja", *CHINESE}),
    ("图乙", "Fig. B", ALL),
    ("上", "うえ", {"ja", *CHINESE, "x-custom-yue"}),
    # 原文夹着假名：留了假名的只有日文能存，只留汉字的中文也能存。
    ("ア棟", "ア栋", {"ja"}),
    ("ｱ棟", "ア栋", {"ja"}),
    ("（ア棟）", "(Bât. ア)", {"ja"}),
    ("㋐棟", "ア栋", {"ja"}),
    ("上り", "上行", {"ja", *CHINESE}),
    ("（ア棟）", "(Bât. A)", ALL),
    # 原文只有假名。
    ("ドア", "ドア扇", {"ja"}),
    ("ドア", "门", {"ja", *CHINESE, "x-custom-yue"}),
    ("ドア", "Porte", ALL),
    # 原文没有汉字、假名。
    ("DN", "通径", {"ja", *CHINESE, "x-custom-yue"}),
    ("DN", "バルブ", {"ja", *CHINESE, "x-custom-yue"}),
    ("DN", "Ø", ALL),
    ("㈱", "(株)", {"ja", *CHINESE}),
]


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(("source", "answer", "saved_by"), SAVED_BY_TARGET)
def test_the_last_gate_by_target_language(run, target, source, answer, saved_by):
    """所有格式（含 PDF）共用的最后一道，按「目标语言 × 原文类型 × 译文类型」列全。"""
    saved = target in saved_by
    assert short_word_left_untranslated(source, answer, target) is not saved
    session = TaskTermSession(TM_SETTINGS, target_lang=target, smart_mode=True)
    session.resolve({source: {f"xx-{target}"}}, profile=NOTE)
    session.auto_save_short_words(SceneEngine({}), {source: answer}, pair_for_text=lambda _text: f"xx-{target}")
    assert [item["target"] for item in session.auto_saved] == (
        # 全是假名、带数字的不算「离开上下文就可能译错的短词」，本来就不走这条路，只核对上面的判断。
        [answer] if saved and is_context_sensitive(source) else []
    )


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_word_that_fails_in_one_file_and_passes_in_the_next(run, fmt):
    """首译加两次自愈都错；第二个文件里同一个词译对了，只存对的那个。"""
    engine = SceneEngine({**ANSWERS, BRACKET: ["(A", "(A", "(A", "(A)"]})
    run(fmt, engine, [[BRACKET, SENTENCE], [BRACKET, GOOD]])
    assert engine.sent.count(BRACKET) == 4
    assert _memory()[BRACKET] == [("(A)", NOTE)]


@pytest.mark.parametrize("fmt", FORMATS)
def test_cancel_then_resume(run, fmt):
    """自愈途中取消、再接着翻：一直没过质检就一直不存。"""
    engine = SceneEngine(ANSWERS, stop_on="上一次的译文没有通过检查")
    _, end = run(fmt, engine, [[BRACKET, GOOD, SENTENCE]])
    assert isinstance(end, StoppedMsg)
    assert BRACKET not in _memory()

    again = SceneEngine(ANSWERS)
    runner, end = run(fmt, again, [[BRACKET, GOOD, SENTENCE]], resume_from=end.output_dir)
    assert isinstance(end, DoneMsg)
    assert runner._resume_replay is not None
    stored = _memory()
    assert BRACKET not in stored and stored[GOOD] == [(ANSWERS[GOOD], NOTE)]


@pytest.mark.parametrize("fmt", FORMATS)
def test_entries_already_in_the_memory_stay(run, fmt):
    old = tm_manager.insert_scene_entry(BRACKET, "(Partie A)", "zh-fr", "合同")
    assert old
    before = _memory()[BRACKET]
    run(fmt, SceneEngine(ANSWERS), [[BRACKET, SENTENCE]])
    assert _memory()[BRACKET] == before


@pytest.mark.full_review
@pytest.mark.parametrize("module", [excel, word], ids=["excel", "word"])
def test_office_does_not_save_flagged_short_words(module, monkeypatch, request):
    case = excel.ExcelCoreFlowTests() if module is excel else word.WordFlowHarness()
    if module is excel:
        monkeypatch.setattr(excel, "SHEET_A", [["名称"], *[[text] for text in ANSWERS]])
    else:
        monkeypatch.setattr(word, "DOC_A", [(text, None) for text in ANSWERS])
    original = module._answer
    monkeypatch.setattr(module, "_answer", lambda text: ANSWERS.get(text) or original(text))
    case.setUp()
    request.addfinalizer(case.doCleanups)
    request.addfinalizer(case.tearDown)
    options = {"rich": True} if module is excel else {}
    result = case._run(run="scene", bilingual=False, smart=True, auto=False, target="fr", **options)
    stored = {row[0] for row in result["memory"]}
    assert GOOD in stored and not stored & {BRACKET, RESIDUAL}
    assert BRACKET in str(result["issues"]) and RESIDUAL in str(result["issues"])


def test_office_skips_words_accepted_or_kept_after_review():
    """Excel 复查后才采用的、写最后一版的不涂底色，只记在执行器上，同样不能存成场景词条。"""
    session = Mock(key_info_review={})
    shell = Mock(runner=SimpleNamespace(_review_accepted_sources={"甲"}, _review_draft_sources={"乙": ""}))
    shell.kept_out_of_memory.return_value = frozenset()
    words = ["甲", "乙", "丙", GOOD]
    job = SimpleNamespace(
        shell=shell, term_session=session, misses=words, marks={"丙": "review"}, translations=dict.fromkeys(words, "X")
    )
    short_words(job)
    assert session.auto_save_short_words.call_args.args[1] == {GOOD: "X"}
