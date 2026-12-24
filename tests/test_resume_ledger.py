"""续译记账（``core.translation_core.resume_ledger``；整体审查 12-05 第 15 条①）。

用假模型把三份文本真的翻一遍：
- 第三份文件翻到一半额度用完；「继续上次翻译」时前两份的定稿直接用、不再问模型，
  只问没翻完的；接着翻出来的和一口气翻完的逐字节相同；
- 记录本身：回答按先后一次交回一个、请求出错时放回去；设置指纹变了、固定术语变了都不沿用；
  强退时写了一半的行跳过。
"""

from __future__ import annotations

import json
import tempfile
import time
import zlib
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from core import process_artifacts
from core.adapter_runner import AdapterTaskRunner
from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError
from core.api_config_check import ApiConfigCheckResult
from core.batch_errors import PartialBatchError
from core.language_preflight import TranslationLanguageResult
from core.process_artifacts import ProcessArtifacts
from core.translation_core import resume_ledger
from core.translation_core.resume_ledger import LedgerWriter, ReplayEngine, fingerprint, load, term_signature
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.output_mode_pins import save_task_folder_settings

SHARED = ["主体结构采用钢筋混凝土。", "施工前应核对图纸。"]
SENT: list[str] = []
QUOTA = {"out": False}
_WORDS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"]


def _en(text: str) -> str:
    return f"Sentence {_WORDS[zlib.crc32(text.encode()) % len(_WORDS)]} is translated here."


def _unique(index: int) -> str:
    return f"第{'一二三'[index]}份文件独有的一句话。"


class FakeEngine:
    engine_name = "resume-ledger/mock"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        if QUOTA["out"] and any(_unique(2) in text for text in texts):
            raise ApiKeyTemporarilyUnavailableError("额度用完")
        SENT.extend(texts)
        return {text: _en(text) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        raise AssertionError("源语言是中文，不该走自动识别")

    def chat(self, system: str, user: str) -> str:
        return "测试文档"


class ResumeLedgerTaskTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        SENT.clear()
        QUOTA["out"] = False
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch("api.surfaces.base.check_translation_api_config", return_value=ApiConfigCheckResult(ok=True))
        )
        stack.enter_context(patch("core.engine_dispatcher.build_role_engine", return_value=FakeEngine()))
        # 整句存进记忆库（R9.1）会让第二次在记忆库里命中，看不出续译；这里只看续译。
        stack.enter_context(patch("core.aligned_quality_steps.ServiceQualitySteps.store_sentences", return_value=0))
        from api.app import create_app

        # 这组看的是「单独的翻译文件夹」布局（两次输出在不同文件夹里逐字节比较）。
        save_task_folder_settings(extensions=("text",))
        self.client = stack.enter_context(TestClient(create_app()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "src"
        self.root.mkdir()
        for index in range(3):
            body = [*SHARED, _unique(index)]
            (self.root / f"{index}.txt").write_text("\n\n".join(body) + "\n", encoding="utf-8")

    def _scan(self) -> dict | None:
        response = self.client.post("/api/sources/scan", json={"surface": "ext:text", "path": str(self.root)})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["previous_output"]

    def _run(self, *, resume_dir: str | None = None) -> dict:
        body: dict = {
            "surface": "ext:text",
            "source_path": str(self.root),
            "options": {"target_lang": "en", "source_lang": "zh"},
        }
        if resume_dir:
            body["resume_output_dir"] = resume_dir
        response = self.client.post("/api/tasks", json=body)
        self.assertLess(response.status_code, 300, response.text)
        task_id = response.json()["task_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status = self.client.get(f"/api/tasks/{task_id}").json()
            if status.get("terminal"):
                return status
            time.sleep(0.05)
        self.fail("task did not finish")

    @staticmethod
    def _output_dir(status: dict) -> str:
        return str((status.get("result") or {}).get("output_dir") or "")

    def _texts(self, status: dict) -> dict[str, str]:
        folder = Path(self._output_dir(status))
        return {path.name: path.read_text(encoding="utf-8") for path in sorted(folder.rglob("*.txt"))}

    def _ledgers(self) -> list[Path]:
        root = process_artifacts._process_root(create=False)
        return sorted(root.glob(f"*/{resume_ledger.LEDGER_NAME}")) if root.is_dir() else []

    def test_resume_after_quota_asks_only_what_is_missing(self) -> None:
        QUOTA["out"] = True
        first = self._run()
        self.assertNotIn(_unique(2), SENT)
        self.assertEqual(len(self._ledgers()), 1)

        # 扫描时认出来：前两份翻完了，第三份还没开始；弹窗要的是上次的输出文件夹。
        previous = self._scan()
        assert previous is not None
        self.assertEqual(previous["selected_dir"], str(Path(self._output_dir(first)).resolve()))
        self.assertEqual((previous["summary"]["full"], previous["summary"]["none"]), (2, 1))
        self.assertEqual(previous["ledger"]["done"], 6)
        self.assertEqual(previous["target_lang"], "en")

        QUOTA["out"] = False
        SENT.clear()
        status = self._run(resume_dir=previous["selected_dir"])
        # 前两份定了稿的（包括第三份里也有的共同句）不再问模型，只问没翻完的那一句。
        self.assertEqual(SENT, [_unique(2)])
        logs = [str(line.get("message")) for line in status.get("logs") or []]
        self.assertTrue(any("接着上次翻译" in line for line in logs), logs)
        self.assertTrue(any("上次已经翻好，接着用" in line for line in logs), logs)

        # 接着翻出来的和一口气翻完的逐字节相同。
        fresh = self._run()
        self.assertNotEqual(self._output_dir(fresh), self._output_dir(status))
        self.assertEqual(self._texts(status), self._texts(fresh))
        self.assertEqual(len(self._texts(fresh)), 3)

    def test_cut_right_after_opening_keeps_what_was_paid(self) -> None:
        QUOTA["out"] = True
        previous = self._output_dir(self._run())
        with patch("core.adapter_runner.AdapterTaskRunner._run_files", side_effect=RuntimeError("断了")):
            self._run(resume_dir=previous)
        QUOTA["out"] = False
        SENT.clear()
        scanned = self._scan()
        self.assertEqual(scanned["ledger"]["done"], 6)
        self._run(resume_dir=scanned["selected_dir"])
        self.assertEqual(SENT, [_unique(2)])

    def test_finished_task_is_not_resumed(self) -> None:
        first = self._run()
        # 上次已经做完：扫描不提，硬要接着翻也没有可接的记录，照常全部翻一遍。
        self.assertIsNone(self._scan())
        SENT.clear()
        self._run(resume_dir=self._output_dir(first))
        self.assertIn(_unique(0), SENT)

    def test_record_is_closed_before_the_terminal_message(self) -> None:
        """记录收尾慢 0.4 秒：界面看到「完成」时，刚翻完的任务也不能被当成中断。"""
        original = ProcessArtifacts.finish

        def slow(artifacts: ProcessArtifacts, status: str) -> None:
            time.sleep(0.4)
            original(artifacts, status)

        with patch.object(ProcessArtifacts, "finish", slow):
            status = self._run()
            self.assertEqual(status["state"], "done")
            self.assertIsNone(self._scan())

    def test_record_that_cannot_be_closed_does_not_block_the_end(self) -> None:
        for error in (OSError("磁盘满"), RuntimeError("意外")):
            with self.subTest(error=error), patch.object(ProcessArtifacts, "finish", side_effect=error):
                status = self._run()
                self.assertEqual(status["state"], "done")
                self.assertEqual(len(self._texts(status)), 3)

    def test_stopped_task_stays_resumable(self) -> None:
        original = AdapterTaskRunner._process_file

        def stop_after_first(runner: AdapterTaskRunner, index: int, item: object) -> dict:
            result = original(runner, index, item)
            runner.stop()
            return result

        with patch.object(AdapterTaskRunner, "_process_file", stop_after_first):
            status = self._run()
        self.assertEqual(status["state"], "stopped")
        [(_, metadata)] = process_artifacts.runs("adapter")
        self.assertEqual((metadata["status"], metadata["resumable"]), ("cancelled", True))
        previous = self._scan()
        assert previous is not None
        SENT.clear()
        self._run(resume_dir=previous["selected_dir"])
        self.assertEqual(sorted(SENT), sorted([_unique(1), _unique(2)]))


# ── 记录本身 ──


def test_replay_engine_hands_back_answers_in_order_and_records_new_ones(tmp_path: Path) -> None:
    path = tmp_path / resume_ledger.LEDGER_NAME
    writer = LedgerWriter(path)
    calls: list[list[str]] = []

    class Inner:
        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
            calls.append(list(texts))
            return {text: f"{text}-v{len(calls)}" for text in texts}

    first = ReplayEngine(Inner(), fp="f", replay=None, writer=writer)
    first.translate_batch(["a", "b"], "en", "p")
    first.translate_batch(["a"], "en", "p")  # 同一句又问了一次（如复查后重翻）
    replay = load([path])
    again = ReplayEngine(Inner(), fp="f", replay=replay, writer=None)
    calls.clear()
    assert again.translate_batch(["a", "b", "c"], "en", "p") == {"a": "a-v1", "b": "b-v1", "c": "c-v1"}
    assert calls == [["c"]]
    # 第二次问 a：交回上次第二次的回答
    assert again.translate_batch(["a"], "en", "p") == {"a": "a-v2"}
    assert again.replayed == 3
    # 记录用完了：再问就真的发给模型
    again.translate_batch(["a"], "en", "p")
    assert calls[-1] == ["a"]


@pytest.mark.parametrize("auto", [False, True])
def test_replay_survives_three_interruptions_before_finals(tmp_path: Path, auto: bool) -> None:
    calls: list[list[str]] = []

    class Inner:
        def __init__(self):
            self.marked_translations = {}

        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
            calls.append(list(texts))
            self.marked_translations.update({text: (text, len(calls)) for text in texts})
            return {text: f"{text}-{len(calls)}" for text in texts}

        def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
            answers = self.translate_batch(texts, target_lang, system_prompt)
            return [
                TranslationLanguageResult(text, value, source_lang="fr", target_lang=target_lang, tm_eligible=text == "a")
                for text, value in answers.items()
            ]

    previous = None
    paths = []
    # 前三轮都在定稿前退出，下一轮只读紧邻的上一份账本。
    for index, texts in enumerate((["a"], ["a", "b"], ["a", "b", "c"], ["a", "b", "c"])):
        path = tmp_path / str(index) / resume_ledger.LEDGER_NAME
        paths.append(path)
        writer = LedgerWriter(path)
        writer.file("*", 3)
        engine = ReplayEngine(Inner(), fp="f", replay=previous, writer=writer)
        translate = engine.translate_batch_with_sources if auto else engine.translate_batch
        translate(texts, "en", "p")
        if index >= 2:
            translate(["a"], "en", "p")  # 第三轮重翻，第四轮应依次回放两版。
        previous = load([path])

    assert calls == [["a"], ["b"], ["c"], ["a"]]
    assert resume_ledger.file_progress(paths[1]) == {"*": (3, 2)}
    assert previous is not None
    for version in (1, 4):
        assert previous.take("f", "a") == (f"a-{version}", ("a", version), "fr" if auto else "", auto)
    assert previous.take("f", "a") is None
    assert previous.take("f", "b") == ("b-2", ("b", 2), "fr" if auto else "", False)


def test_replay_engine_gives_answers_back_when_the_request_fails(tmp_path: Path) -> None:
    path = tmp_path / resume_ledger.LEDGER_NAME
    LedgerWriter(path).answer("f", "a", "A")

    class Broken:
        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
            raise RuntimeError("断网")

    replay = load([path])
    next_path = tmp_path / "next" / resume_ledger.LEDGER_NAME
    engine = ReplayEngine(Broken(), fp="f", replay=replay, writer=LedgerWriter(next_path))
    with pytest.raises(RuntimeError, match="断网"):
        engine.translate_batch(["a", "b"], "en", "p")
    assert not next_path.exists()
    assert replay.take("f", "a") == ("A", None, "", False)


class GapModel:
    """一批里总漏掉 ``missing`` 那几句；只问漏掉的那几句时按 ``on_gap`` 来（额度用完、停止……）。"""

    engine_name = "resume-ledger/gap"

    def __init__(self, missing, on_gap=None) -> None:
        self.missing, self.on_gap = set(missing), on_gap
        self.calls: list[list[str]] = []
        self.marked_translations: dict[str, tuple[str, str]] = {}

    def _answer(self, texts):
        self.calls.append(list(texts))
        if set(texts) <= self.missing:
            if self.on_gap is not None:
                self.on_gap()
            return {text: _en(text) for text in texts}, []
        got = {text: _en(text) for text in texts if text not in self.missing}
        self.marked_translations.update({text: (f"<g1>{text}</g1>", f"<g1>{value}</g1>") for text, value in got.items()})
        return got, [text for text in texts if text in self.missing]

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        got, gone = self._answer(texts)
        if gone:
            raise PartialBatchError("缺", partial=got, missing=gone)
        return got

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        got, gone = self._answer(texts)
        items = {
            text: TranslationLanguageResult(text, value, source_lang="zh", target_lang=target_lang, tm_eligible=True)
            for text, value in got.items()
        }
        if gone:
            raise PartialBatchError("缺", partial=items, missing=gone)
        return list(items.values())


GAP_TEXTS = [f"第{name}段施工说明文字。" for name in "甲乙丙丁戊己"]


def _translate(engine, texts, *, auto: bool, should_stop=None) -> dict[str, str]:
    from core.engine_dispatcher import translate_texts, translate_texts_with_sources

    run = translate_texts_with_sources if auto else translate_texts
    result = run(list(texts), engine, "en", "p", batch_size=10, concurrency=1, should_stop=should_stop)
    return {text: getattr(value, "translation", value) for text, value in result.items()}


def _answers(path: Path) -> list[str]:
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [line["s"] for line in lines if line["k"] == "answer"]


def _quota() -> None:
    raise ApiKeyTemporarilyUnavailableError("额度用完")


@pytest.mark.parametrize("auto", [False, True])
def test_quota_out_while_filling_a_gap_keeps_the_paid_answers(tmp_path: Path, auto: bool) -> None:
    gone = GAP_TEXTS[1]
    first, second, third = (tmp_path / f"{n}.jsonl" for n in range(3))
    model = GapModel([gone], _quota)
    with pytest.raises(ApiKeyTemporarilyUnavailableError):
        _translate(ReplayEngine(model, fp="f", replay=None, writer=LedgerWriter(first)), GAP_TEXTS[:4], auto=auto)
    assert model.calls == [GAP_TEXTS[:4], [gone]]
    assert sorted(_answers(first)) == sorted(set(GAP_TEXTS[:4]) - {gone})

    # 续译又断在同一处：这一批里混着上次的回答、新的回答和又漏掉的；只问没付过钱的。
    model = GapModel([gone], _quota)
    engine = ReplayEngine(model, fp="f", replay=load([first]), writer=LedgerWriter(second))
    with pytest.raises(ApiKeyTemporarilyUnavailableError):
        _translate(engine, GAP_TEXTS, auto=auto)
    assert model.calls == [[gone, *GAP_TEXTS[4:]], [gone]]
    # 上次的回答也续记进这一份（下次只读最近一份），每句只记一次。
    assert sorted(_answers(second)) == sorted(set(GAP_TEXTS) - {gone})
    replay = load([second])
    # 带标记的版本和模型报的语言一起记着。
    text = GAP_TEXTS[0]
    assert replay.answers["f"][text][0] == (
        _en(text), (f"<g1>{text}</g1>", f"<g1>{_en(text)}</g1>"), "zh" if auto else "", auto
    )

    # 额度恢复：只付漏掉的那一句，结果和一口气翻完的一样。
    model = GapModel([gone])
    engine = ReplayEngine(model, fp="f", replay=replay, writer=LedgerWriter(third))
    assert _translate(engine, GAP_TEXTS, auto=auto) == {text: _en(text) for text in GAP_TEXTS}
    assert model.calls == [[gone]]
    assert model.marked_translations.keys() == set(GAP_TEXTS) - {gone}
    assert sorted(_answers(third)) == sorted(GAP_TEXTS)


@pytest.mark.parametrize("auto", [False, True])
def test_stopping_after_a_partial_answer_keeps_the_paid_answers(tmp_path: Path, auto: bool) -> None:
    first, second = tmp_path / "0.jsonl", tmp_path / "1.jsonl"
    LedgerWriter(first).answer("f", GAP_TEXTS[0], _en(GAP_TEXTS[0]), lang="zh" if auto else "", eligible=auto)
    gone = GAP_TEXTS[1]
    model = GapModel([gone])
    engine = ReplayEngine(model, fp="f", replay=load([first]), writer=LedgerWriter(second))
    _translate(engine, GAP_TEXTS, auto=auto, should_stop=lambda: bool(model.calls))
    assert len(model.calls) == 1  # 停下以后不再补问
    assert sorted(_answers(second)) == sorted(set(GAP_TEXTS) - {gone})

    model = GapModel([gone])
    engine = ReplayEngine(model, fp="f", replay=load([second]), writer=None)
    assert _translate(engine, GAP_TEXTS, auto=auto) == {text: _en(text) for text in GAP_TEXTS}
    assert model.calls == [[gone]]


@pytest.mark.parametrize("way", ["plain", "auto", "word"])
def test_protected_fragments_do_not_make_a_mixed_partial_batch_paid_twice(tmp_path: Path, way: str) -> None:
    """「我的规则」遮住片段后再往里送：漏句时交上来的要换回原文，不然分批层认不出，会整批重问、重付。"""
    from core.user_rules.model import KIND_PROTECT, MODE_REGEX, Match, Pack, Rule
    from core.user_rules.session import RuleSession, activate, deactivate
    from core.word_batching import translate_word_texts
    from settings import WordBatchSettings

    names = "甲乙丙丁戊己"
    texts = [f"第{name}段由宏远公司负责施工。" for name in names]
    words = dict(zip(names, _WORDS, strict=False))
    expected = {text: f"Section {words[text[1]]} is built by 宏远公司." for text in texts}

    class Masked(GapModel):
        def _answer(self, sent):
            assert all("宏远公司" not in text for text in sent)
            got, gone = super()._answer(sent)
            # 戊的片段第一次没有原样回来：只有它和漏掉的己要再问。
            lost = len(self.calls) == 1
            return {
                text: f"Section {words[text[1]]} is built by " + ("them." if lost and "戊" in text else "⟦R1⟧.")
                for text in got
            }, gone

    session = RuleSession.build(
        [Pack(name="p", rules=[Rule(kind=KIND_PROTECT, match=Match(MODE_REGEX, "宏远公司"))])],
        target_lang="en", surface="excel", preset="",
    )
    masked = [text.replace("宏远公司", "⟦R1⟧") for text in texts]
    first, second = tmp_path / "0.jsonl", tmp_path / "1.jsonl"
    for text in masked[:3]:
        LedgerWriter(first).answer(
            "f", text, f"Section {words[text[1]]} is built by ⟦R1⟧.", lang="zh" if way == "auto" else "", eligible=True
        )
    model = Masked([masked[5]])
    engine = ReplayEngine(model, fp="f", replay=load([first]), writer=LedgerWriter(second))
    token = activate(session)
    try:
        if way == "word":
            settings = WordBatchSettings()
            settings.max_paragraphs_per_batch, settings.max_chars_per_batch = 8, 5000
            result = translate_word_texts(texts, engine, "en", "p", settings, concurrency=1, source_lang="zh")
        else:
            result = _translate(engine, texts, auto=way == "auto")
    finally:
        deactivate(token)
    assert result == expected
    assert model.calls[0] == masked[3:]
    asked_again = {text for call in model.calls[1:] for text in call}
    assert asked_again == {masked[4], masked[5]}  # 上次付过的三句和刚拿到的丁都不再问
    assert {text: _answers(second).count(text) for text in masked[:4]} == dict.fromkeys(masked[:4], 1)


def test_an_answer_that_only_echoes_the_source_is_not_recorded_from_a_partial_batch(tmp_path: Path) -> None:
    path = tmp_path / resume_ledger.LEDGER_NAME

    class Echo:
        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
            raise PartialBatchError("缺", partial={"a": "a", "b": "B"}, missing=["c"])

    with pytest.raises(PartialBatchError) as caught:
        ReplayEngine(Echo(), fp="f", replay=None, writer=LedgerWriter(path)).translate_batch(["a", "b", "c"], "en", "p")
    assert _answers(path) == ["b"]
    assert caught.value.partial == {"a": "a", "b": "B"} and caught.value.missing == ["c"]


def test_other_settings_do_not_match(tmp_path: Path) -> None:
    path = tmp_path / resume_ledger.LEDGER_NAME
    base = fingerprint(target_lang="en", source_lang="zh", prompt="p")
    LedgerWriter(path).finals(base, {"a": "A"})
    replay = load([path])
    assert replay.final(base, "a") == ("A", None, "")
    for other in (
        fingerprint(target_lang="fr", source_lang="zh", prompt="p"),
        fingerprint(target_lang="en", source_lang="zh", prompt="p 加一句要求"),
        fingerprint(target_lang="en", source_lang="zh", prompt="p", rules=SimpleNamespace(rules=["保留品牌名"])),
    ):
        assert other != base and replay.final(other, "a") is None


def test_term_signature_only_counts_terms_in_the_sentence() -> None:
    terms = [("钢筋", "rebar"), ("图纸", "drawing")]
    assert term_signature(terms, "没有术语") == ""
    assert term_signature(terms, "钢筋") == term_signature([("钢筋", "rebar")], "钢筋")
    assert term_signature(terms, "钢筋") != term_signature([("钢筋", "reinforcement")], "钢筋")


def test_half_written_line_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / resume_ledger.LEDGER_NAME
    LedgerWriter(path).finals("f", {"a": "A"})
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"k": "final", "p": "f", "s": "b"})[:-5])
    replay = load([path])
    assert replay.final("f", "a") is not None and replay.final("f", "b") is None


def test_truncated_utf8_keeps_complete_ledger_records(tmp_path: Path) -> None:
    path = tmp_path / resume_ledger.LEDGER_NAME
    writer = LedgerWriter(path)
    writer.task(surface="excel", target_lang="en", files=["sample.xlsx"])
    writer.file("*", 2)
    writer.answer("f", "甲", "A")
    with path.open("ab") as handle:
        handle.write('{"k":"answer","s":"乙'.encode("utf-8")[:-1])

    assert load([path]).take("f", "甲") == ("A", None, "", False)
    assert resume_ledger.file_progress(path) == {"*": (2, 1)}
    assert resume_ledger.read_task(path) == {"k": "task", "surface": "excel", "target": "en", "files": ["sample.xlsx"]}


@pytest.mark.parametrize("bad", ['"many"', "[2]", "null", "Infinity", "-7"])
def test_a_broken_sentence_count_keeps_the_paid_answers(tmp_path: Path, bad: str) -> None:
    path = tmp_path / resume_ledger.LEDGER_NAME
    LedgerWriter(path).task(surface="excel", target_lang="en", files=["sample.xlsx"])
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f'{{"k":"file","f":"*","n":{bad}}}\n')
        handle.write('{"k":"answer","p":["f"],"s":"丙","t":"C"}\n{"k":"final","p":"f","s":"丁","t":4}\n')
    LedgerWriter(path).answer("f", "甲", "A")

    # 弹窗仍说「没翻完」，接着翻；刚打开新记录就断，第二次还是一样
    assert resume_ledger.file_progress(path) == {"*": (2, 1)}
    again = tmp_path / "again.jsonl"
    resume_ledger.start_record(again, surface="excel", target_lang="en", files=["sample.xlsx"], replay=load([path]))
    assert resume_ledger.file_progress(again) == {"*": (2, 1)}
    replay = load([again])
    assert replay.counts() == (0, 1)
    assert replay.take("f", "甲") == ("A", None, "", False)


def test_unicode_line_separator_stays_in_ledger_answer(tmp_path: Path) -> None:
    path = tmp_path / resume_ledger.LEDGER_NAME
    writer = LedgerWriter(path)
    writer.file("*", 1)
    writer.answer("f", "甲\u2028乙", "A\u2028B")

    replay = load([path])
    assert replay.counts() == (0, 1)
    assert replay.take("f", "甲\u2028乙") == ("A\u2028B", None, "", False)
    assert resume_ledger.file_progress(path) == {"*": (1, 1)}


def test_resumed_finals_keep_marks_and_follow_terms() -> None:
    from core.translation_core.pipeline import CoreFlow

    shell = SimpleNamespace(
        log=lambda *_: None,
        target_lang="en",
        source_lang="zh",
        service=SimpleNamespace(system_prompt=lambda: "p"),
    )
    fp = fingerprint(target_lang="en", source_lang="zh", prompt="p")
    replay = resume_ledger.Replay()
    replay.finals[fp] = {
        "钢筋必须除锈": ("Rebar must be derusted", ("<g1>钢筋</g1>必须除锈", "<g1>Rebar</g1> must be derusted"), ""),
        "图纸": ("Drawing", None, term_signature([("图纸", "plan")], "图纸")),
    }
    flow = CoreFlow(shell, resume_replay=replay)
    engine = SimpleNamespace(marked_translations={})
    index = SimpleNamespace(entries=[SimpleNamespace(source="图纸", target="drawing", origin="manual", usage="")])
    job = SimpleNamespace(
        name="a.pptx", translations={}, origins={}, mark_engine=engine, session=SimpleNamespace(index=index), resume_fp=""
    )
    resumed = flow._resume_finals(job, ["钢筋必须除锈", "图纸", "新句子"])
    # 图纸的固定术语从 plan 改成了 drawing：不沿用
    assert resumed == ["钢筋必须除锈"] and job.origins["钢筋必须除锈"] == "resume"
    flow._restore_resumed_marks(job, resumed)
    assert engine.marked_translations["钢筋必须除锈"][1] == "<g1>Rebar</g1> must be derusted"


def test_replay_with_sources_keeps_order_and_language(tmp_path: Path) -> None:
    path = tmp_path / resume_ledger.LEDGER_NAME
    LedgerWriter(path).answer("f", "b", "B", lang="fr", eligible=True)

    class Inner:
        def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
            return [TranslationLanguageResult(text, text.upper(), source_lang="de", target_lang=target_lang) for text in texts]

    engine = ReplayEngine(Inner(), fp="f", replay=load([path]), writer=None)
    results = engine.translate_batch_with_sources(["a", "b", "c"], "en", "p")
    assert [(item.source_text, item.translation, item.source_lang) for item in results] == [
        ("a", "A", "de"),
        ("b", "B", "fr"),
        ("c", "C", "de"),
    ]
    assert results[1].tm_eligible
