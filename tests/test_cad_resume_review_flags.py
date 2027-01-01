"""CAD 续译：「写最后一版」「复查后采用」的标记和原因，要和一次跑完时一样（按产品的接线，假模型）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.task_contracts import TaskOptions
from api.task_manager import TranslationTaskManager
from core.formats.cad.cad_translation import CadPipelineOptions, CadStopRequested, CadTranslationPipeline
from core.process_artifacts import latest_resumable
from core.text_translation_service import TranslationResults
from core.translation_core import resume_ledger
from core.translation_core.drawing_flow import DrawingCoreFlow, attach_resume_ledger
from core.user_rules.model import KIND_PROTECT, MODE_REGEX, Match, Pack, Rule
from core.user_rules.session import RuleSession, activate, deactivate
from engines.base_engine import TranslationEngine
from settings import AppSettings
from tests.test_103_w7_preflight_resume import _minimal_dxf

CLEAN = "抗震设防烈度七度"
#: 译得正常时没有标记；译得明显偏短时送复查，复查判意思一致。
SLAB = "钢筋混凝土楼板厚度和钢筋间距应符合结构施工图纸的全部要求并经监理确认"
#: 带控制码：送模型的是冻结后的文字。
CODED = "%%u" + SLAB
#: 数字总是译错，复查不通过，写最后一版。
DRAFT = "垫层厚度25毫米"
FULL = "Slab thickness and bar spacing shall follow the structural drawings and be confirmed"


class Engine(TranslationEngine):
    engine_name = "openai/test"

    def __init__(self, short=(), stop=None):
        self.short, self.stop = set(short), stop  # 哪几张图纸译得偏短；译到第几张时任务被停止
        self.drawing, self.stopped = 0, False
        self.asked, self.reviews = [], 0

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.asked += [(self.drawing, text) for text in texts]
        self.stopped = self.stopped or self.drawing == self.stop
        return {text: self.answer(text) for text in texts}

    def answer(self, text):
        if text == CLEAN:
            return "Seismic intensity seven"
        if text == DRAFT:
            return "Bedding thickness 35 mm"
        return text.replace(SLAB, "slab" if self.drawing in self.short else FULL)

    def chat(self, system, user):
        self.reviews += 1
        return json.dumps({"results": [
            {"id": item["id"], "verdict": "not_equivalent" if item["source"] == DRAFT else "equivalent", "reason": "意见"}
            for item in json.loads(user)["items"]
        ]})


class TaskEngine(Engine):
    """整个任务用：停止时按任务的停止键。"""

    runner = None

    def __init__(self, short=(), stop=None, halt=None):
        super().__init__(short, stop)
        self.halt = halt

    def translate_batch(self, *args, **kwargs):
        answers = super().translate_batch(*args, **kwargs)
        if self.stopped:
            self.runner._stop_event.set()
        return answers


def _collect(publish, results):
    def wrapped(result, *args):
        results.append([entry["source"] for entry in (*result.review_accepted, *result.review_drafts)])
        return publish(result, *args)

    return wrapped


@pytest.fixture
def run_task(tmp_path, monkeypatch):
    monkeypatch.setattr("settings.APP_DATA_DIR", tmp_path / "app")
    monkeypatch.setattr("api.surfaces.cad.probe_status", lambda: {"converter": ""})
    monkeypatch.setattr("core.engine_dispatcher.get_system_prompt", lambda *a, **k: "CAD")
    monkeypatch.setattr("core.strong_retry.strong_retry_for", lambda _settings: None)
    count = iter(range(100))

    def run(drawings, engine, previous=None, *, upto=None):
        """``drawings`` 每张是文字列表或整份 DXF；只译前 ``upto`` 张。返回 (记录, 每张的结果)。"""
        monkeypatch.setattr("core.engine_dispatcher.build_role_engine", lambda *a, **k: engine)
        name = f"run{next(count)}"
        path = tmp_path / f"{name}.jsonl"
        sources = []
        for number, drawing in enumerate(drawings):
            source = tmp_path / f"d{number}.dxf"
            source.write_text(drawing if isinstance(drawing, str) else _minimal_dxf(*drawing), encoding="utf-8")
            sources.append(source)
        settings = AppSettings()
        runner = TranslationTaskManager(settings_loader=lambda: settings)._build_runner(
            surface="cad", files=[SimpleNamespace(path=s, name=s.name, format="dxf") for s in sources],
            settings=settings, source_root=tmp_path, options=TaskOptions(), source_lang="zh", key_overrides={},
        )
        writer = resume_ledger.LedgerWriter(path)
        replay = resume_ledger.load([previous]) if previous else None
        results = []
        for number, source in enumerate(sources[:upto]):
            engine.drawing = number
            pipeline = CadTranslationPipeline(converter=None, translator=runner._translator)
            attach_resume_ledger(pipeline, writer=writer, replay=replay)
            output = tmp_path / f"{name}-{number}.dxf"
            try:
                result = pipeline.translate_file(
                    source, output, stop_requested=lambda: engine.stopped,
                    options=CadPipelineOptions(source_lang="zh", target_lang="en", display_mode="translation"),
                )
            except CadStopRequested:
                break
            results.append((result.review_accepted, result.review_drafts, result.stats.changed, output.read_bytes()))
        return path, results

    return run


def block_dxf(text):
    """同一块定义里一句文字，图上引用三次。"""
    block = f"0\nBLOCK\n8\n0\n2\nNOTE\n70\n0\n10\n0\n20\n0\n0\nTEXT\n8\nA\n10\n0\n20\n0\n40\n2.5\n1\n{text}\n0\nENDBLK\n"
    inserts = "".join(f"0\nINSERT\n8\nA\n2\nNOTE\n10\n{x}\n20\n0\n" for x in (0, 100, 200))
    return f"0\nSECTION\n2\nBLOCKS\n{block}0\nENDSEC\n" + _minimal_dxf(CLEAN, extra_entities=inserts)


CASES = {
    "accepted": ([[SLAB, CLEAN]], (0,)),
    "repeated_in_one_drawing": ([[SLAB, CLEAN, SLAB, SLAB]], (0,)),
    "block_inserted_three_times": ([block_dxf(SLAB)], (0,)),
    "draft": ([[DRAFT, CLEAN], [DRAFT]], ()),
    "clean_then_flagged": ([[SLAB, CLEAN], [SLAB]], (1,)),
    "flagged_then_clean": ([[SLAB, CLEAN], [SLAB]], (0,)),
    "control_codes": ([[CODED, CLEAN], [CODED]], (1,)),
}


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("cuts", [(None,), (None, None), (None, 1), (None, 0)])
def test_flags_survive_resume(run_task, case, cuts):
    """上次全部译完后中断，之后又连续中断（只译了前几张）：最后续译到底和一次跑完一样。"""
    drawings, short = CASES[case]
    _, whole = run_task(drawings, Engine(short))
    assert any(accepted or drafts for accepted, drafts, *_ in whole)
    previous = None
    for upto in cuts:
        previous, _ = run_task(drawings, Engine(short), previous, upto=upto)
    engine = Engine(short)
    _, resumed = run_task(drawings, engine, previous)
    assert resumed == whole
    if cuts != (None, 0):
        assert CLEAN not in {text for _, text in engine.asked}, "没标记的不重新问"


@pytest.mark.parametrize("drawings", [[[SLAB, CLEAN]], [[SLAB, CLEAN], [SLAB]]])
def test_stopped_before_review(run_task, drawings):
    """最后一张译得偏短、还没复查就停止：续译时要复查，不能沿用前一张图纸的定稿。"""
    last = len(drawings) - 1
    _, whole = run_task(drawings, Engine({last}))
    engine = Engine({last}, stop=last)
    first, _ = run_task(drawings, engine)
    assert engine.reviews == 0
    engine = Engine({last})
    _, resumed = run_task(drawings, engine, first)
    assert resumed == whole and whole[last][0]
    assert engine.reviews == 1


def test_clean_repeats_are_not_asked_again(run_task):
    drawings = [[SLAB, CLEAN], [SLAB, CLEAN], [CLEAN, SLAB]]
    first, whole = run_task(drawings, Engine())
    engine = Engine()
    _, resumed = run_task(drawings, engine, first)
    assert resumed == whole and not engine.asked and not engine.reviews


#: 整个任务的走法：每张图纸的文字。重复句两张图纸都有；
#: 控制码、「我的规则」的保护片段换成占位符后才是同一句的也算（``C30``、``C40`` 是保护片段）。
TASKS = {
    "plain_repeated": [[SLAB, CLEAN], [SLAB]],
    "coded_repeated": [[CODED, CLEAN], [CODED]],
    "coded_differently": [["%%o" + SLAB, CLEAN], [CODED]],
    "protected": [["C30" + SLAB, CLEAN], ["C30" + SLAB]],
    "protected_and_coded": [["C30" + CODED, CLEAN], ["C40" + CODED]],
    "plain_once": [[CLEAN], [SLAB]],
    "coded_once": [[CLEAN], [CODED]],
}


@pytest.mark.parametrize("shared", [False, True])  # 本批图纸里一样的长句沿不沿用前一张的定稿
@pytest.mark.parametrize("task", TASKS)
@pytest.mark.parametrize("short", [(1,), (0,)])
@pytest.mark.parametrize("change_model", [False, True])
@pytest.mark.parametrize("cuts", [
    ("before_review",), ("after_translation",),
    ("before_review", "before_send"), ("after_translation", "before_send"),
    ("after_translation", "before_review"), ("before_review", "after_translation"),
    ("after_translation", "before_send", "before_send"),
])
def test_whole_task_resumed(request, tmp_path, monkeypatch, run_task, shared, task, short, change_model, cuts):
    """整个任务每次都停在第 2 张。没换模型时第 1 张整张跳过，换了就重做；第 2 张的标记都要和一次跑完一样，
    不能拿到第 1 张那句的回答或定稿。"""
    if not shared:  # 每张图纸各自问，第 2 张才会有自己的标记
        monkeypatch.setattr("core.translation_core.drawing_flow.REUSE_MIN_CHARS", 10_000)
    protect = Rule(kind=KIND_PROTECT, match=Match(MODE_REGEX, "C[34]0"))
    rules = RuleSession.build([Pack(name="包", rules=[protect])], target_lang="en", surface="cad", preset="")
    token = activate(rules if task.startswith("protected") else None)
    request.addfinalizer(lambda: deactivate(token))
    translate_file, route = CadTranslationPipeline.translate_file, CadTranslationPipeline._drawing_route

    def stop_after(pipeline, source, *args, **kwargs):
        engine.drawing = int(Path(source).stem[1:])
        result = translate_file(pipeline, source, *args, **kwargs)
        if engine.halt and engine.drawing == 1:  # 写好了，还没登记成做完
            engine.runner._stop_event.set()
            raise CadStopRequested("已停止")
        return result

    def stop_before(pipeline, job):
        if engine.halt == "before_send" and engine.drawing == 1:
            engine.runner._stop_event.set()
            raise CadStopRequested("已停止")
        return route(pipeline, job)

    monkeypatch.setattr(CadTranslationPipeline, "translate_file", stop_after)
    monkeypatch.setattr(CadTranslationPipeline, "_drawing_route", stop_before)

    def run(name, model, previous=None):
        monkeypatch.setattr("core.engine_dispatcher.build_role_engine", lambda *a, **k: engine)
        settings = AppSettings(target_lang="en")
        settings.engine.cloud_model = model
        settings.cad_output.output_mode, settings.cad_output.use_custom_output_dir = "task_folder", True
        settings.cad_output.custom_output_dir = str(tmp_path / name)
        runner = TranslationTaskManager(settings_loader=lambda: settings)._build_runner(
            surface="cad", files=[SimpleNamespace(path=s, name=s.name, format="dxf") for s in sources],
            settings=settings, source_root=tmp_path, source_lang="zh", key_overrides={},
            options=TaskOptions(resume_output_dir=str(previous) if previous else None, cad_use_memory=False),
        )
        engine.runner = runner
        results = []
        monkeypatch.setattr(runner, "_publish_result", _collect(runner._publish_result, results))
        runner._run()
        return runner._output_dir, results

    sources = [tmp_path / f"d{n}.dxf" for n in range(2)]
    for source, drawing in zip(sources, TASKS[task], strict=True):
        source.write_text(_minimal_dxf(*drawing), encoding="utf-8")
    engine = TaskEngine(short)
    _, whole = run("whole", "m0")
    assert task.startswith("protected") == any("⟦R1⟧" in text for _, text in engine.asked)
    reused = shared and short == (1,) and TASKS[task][0][0] == TASKS[task][1][0]  # 第 1 张译得好：第 2 张沿用
    assert sum(SLAB in text for _, text in engine.asked) == (1 if reused or task.endswith("once") else 2)
    assert len(whole) == 2 and not (reused and whole[1]) and (reused or whole[1] == TASKS[task][1] if short == (1,) else not whole[1])
    output = None
    for number, cut in enumerate(cuts):
        engine = TaskEngine(short, stop=1 if cut == "before_review" else None, halt=cut)
        output, done = run(f"cut{number}", f"m{number * change_model}", output)
        assert len(done) == (0 if number and not change_model else 1), "停在第 2 张"
        assert latest_resumable(output, "cad"), "没记成中断的话，续译读不到记录，这条测试就白跑了"
    engine = TaskEngine(short)
    _, resumed = run("last", f"m{(len(cuts) - 1) * change_model}", output)
    assert resumed == whole[1:], "只重做第 2 张，标记和一次跑完一样"


@pytest.mark.parametrize("kind", ["drafts", "review_accepted"])
def test_translator_that_returns_checked_answers(tmp_path, kind):
    """翻译器交回的已是检查过的结果（没有引擎那一层）：带标记的回答也不能沿用，要重新问。"""
    source = tmp_path / "d.dxf"
    source.write_text(_minimal_dxf(SLAB, CLEAN), encoding="utf-8")
    asked = []

    def translate(texts, glossary, **_):
        asked.append(sorted(texts))
        flagged = {SLAB: "意见"} if SLAB in texts else {}
        return TranslationResults({t: FULL if t == SLAB else "Seismic intensity seven" for t in texts}, **{kind: flagged})

    def run(name, previous=None):
        path = tmp_path / f"{name}.jsonl"
        pipeline = CadTranslationPipeline(converter=None, translator=translate)
        attach_resume_ledger(pipeline, writer=resume_ledger.LedgerWriter(path),
                             replay=resume_ledger.load([previous]) if previous else None)
        result = pipeline.translate_file(source, tmp_path / f"{name}.out.dxf", options=CadPipelineOptions(
            source_lang="zh", target_lang="en", display_mode="translation"))
        return path, (result.review_accepted, result.review_drafts)

    first, whole = run("first")
    assert any(whole)
    assert run("second", first)[1] == whole
    assert asked == [sorted([SLAB, CLEAN]), [SLAB]]


def test_old_ledger_without_review_lines(run_task, tmp_path):
    """旧进度文件没有 review 行：照旧沿用定稿，不重新问。"""
    first, _ = run_task([[SLAB, CLEAN]], Engine({0}))
    old = tmp_path / "old.jsonl"
    old.write_text("".join(line for line in first.read_text(encoding="utf-8").splitlines(True)
                           if '"k":"review"' not in line), encoding="utf-8")
    engine = Engine({0})
    run_task([[SLAB, CLEAN]], engine, old)
    assert not engine.asked


def test_unwritable_final_from_an_older_version_is_asked_again(run_task):
    """旧版本把 ``{}`` 当成译文记了定稿、随后整张失败：续译时重新问，不再沿用。"""
    first, whole = run_task([[CLEAN]], Engine())
    records = [json.loads(line) for line in first.read_text(encoding="utf-8").splitlines()]
    finals = [record for record in records if record["k"] == "final"]
    assert finals
    first.write_text(
        "".join(json.dumps(r, ensure_ascii=False).replace("Seismic intensity seven", "{}") + "\n" for r in finals),
        encoding="utf-8",
    )
    engine = Engine()
    _, resumed = run_task([[CLEAN]], engine, first)
    assert resumed == whole
    assert [text for _, text in engine.asked] == [CLEAN]


def test_half_a_character_only_costs_that_sentence(run_task):
    """模型回了半个字符：续译记录照样写得下，图纸照常生成，同批别的句子不重问；续译时也一样。"""
    class HalfCharacter(Engine):
        def answer(self, text):
            return "a\udfffb" if text == SLAB else super().answer(text)

    engine = HalfCharacter()
    first, whole = run_task([[CLEAN, SLAB]], engine)
    assert [result[2] for result in whole] == [1]
    assert [text for _, text in engine.asked].count(CLEAN) == 1
    _, resumed = run_task([[CLEAN, SLAB]], HalfCharacter(), first)
    assert resumed == whole


def test_half_a_character_from_the_language_check_is_recorded(tmp_path):
    writer = resume_ledger.LedgerWriter(tmp_path / "ledger.jsonl")
    answers = {SLAB: ("a\udfffb", "zh"), CLEAN: ("Seismic", "zh")}
    wrapped = DrawingCoreFlow._wrap_language_translator(lambda *_: answers, fp="p", replay=None, writer=writer)
    assert wrapped([SLAB, CLEAN], {}) == answers
    replay = resume_ledger.load([writer.path])
    assert [replay.take("p", text)[0] for text in (SLAB, CLEAN)] == ["a\udfffb", "Seismic"]
