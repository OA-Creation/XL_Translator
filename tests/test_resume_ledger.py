"""续译记账（``core.translation_core.resume_ledger``；整体审查 12-05 第 15 条①）。

用假模型把三份文本真的翻一遍：
- 开关关着：不建过程目录、不记任何东西；
- 开着：第三份文件翻到一半额度用完；「继续上次翻译」时前两份的定稿直接用、不再问模型，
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

from fastapi.testclient import TestClient

from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError
from core.api_config_check import ApiConfigCheckResult
from core.internal_switches import RESUME_LEDGER, env_name
from core.translation_core import resume_ledger
from core.translation_core.resume_ledger import LedgerWriter, ReplayEngine, fingerprint, load, term_signature
from tests.app_data_isolation import IsolatedAppDataTestCase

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
        stack.enter_context(patch.dict("os.environ", {env_name("align_store_sentences"): "0"}))
        from api.app import create_app

        self.client = stack.enter_context(TestClient(create_app()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "src"
        self.root.mkdir()
        for index in range(3):
            body = [*SHARED, _unique(index)]
            (self.root / f"{index}.txt").write_text("\n\n".join(body) + "\n", encoding="utf-8")

    def _scan(self, *, on: bool = True) -> dict | None:
        with patch.dict("os.environ", {env_name(RESUME_LEDGER): "1" if on else "0"}):
            response = self.client.post("/api/sources/scan", json={"surface": "ext:text", "path": str(self.root)})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["previous_output"]

    def _run(self, *, on: bool, resume_dir: str | None = None) -> dict:
        body: dict = {
            "surface": "ext:text",
            "source_path": str(self.root),
            "options": {"target_lang": "en", "source_lang": "zh"},
        }
        if resume_dir:
            body["resume_output_dir"] = resume_dir
        with patch.dict("os.environ", {env_name(RESUME_LEDGER): "1" if on else "0"}):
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
        from core import process_artifacts

        root = process_artifacts._process_root(create=False)
        return sorted(root.glob(f"*/{resume_ledger.LEDGER_NAME}")) if root.is_dir() else []

    def _ours(self, ledgers: set[Path]) -> set[Path]:
        """记的是这个用例这批文件的（第一行 task 记录里的文件在 self.root 下）：并行跑的别的用例
        同时也往共用的过程目录里记账，只数自己的。"""
        root = str(self.root)
        ours: set[Path] = set()
        for ledger in ledgers:
            try:
                first = ledger.read_text(encoding="utf-8").splitlines()[:1]
            except OSError:
                continue  # 别的用例按保留规则删掉了
            try:
                files = json.loads(first[0]).get("files") or [] if first else []
            except ValueError:
                continue
            if any(str(item).startswith(root) for item in files):
                ours.add(ledger)
        return ours

    def test_off_records_nothing(self) -> None:
        # 过程目录在共用的应用数据里，别的用例跑完会按保留规则删掉旧目录、并行的用例会记新的，
        # 所以只看有没有多出这批文件的记账文件，不比整份清单。
        before = set(self._ledgers())
        self._run(on=False)
        self.assertEqual(self._ours(set(self._ledgers()) - before), set())

    def test_resume_after_quota_asks_only_what_is_missing(self) -> None:
        QUOTA["out"] = True
        before = set(self._ledgers())
        first = self._run(on=True)
        self.assertNotIn(_unique(2), SENT)
        self.assertEqual(len(set(self._ledgers()) - before), 1)

        # 扫描时认出来：前两份翻完了，第三份还没开始；弹窗要的是上次的输出文件夹。
        self.assertIsNone(self._scan(on=False))
        previous = self._scan()
        assert previous is not None
        self.assertEqual(previous["selected_dir"], str(Path(self._output_dir(first)).resolve()))
        self.assertEqual((previous["summary"]["full"], previous["summary"]["none"]), (2, 1))
        self.assertEqual(previous["ledger"]["done"], 6)
        self.assertEqual(previous["target_lang"], "en")

        QUOTA["out"] = False
        SENT.clear()
        status = self._run(on=True, resume_dir=previous["selected_dir"])
        # 前两份定了稿的（包括第三份里也有的共同句）不再问模型，只问没翻完的那一句。
        self.assertEqual(SENT, [_unique(2)])
        logs = [str(line.get("message")) for line in status.get("logs") or []]
        self.assertTrue(any("接着上次翻译" in line for line in logs), logs)
        self.assertTrue(any("上次已经翻好，接着用" in line for line in logs), logs)

        # 接着翻出来的和一口气翻完的逐字节相同。
        fresh = self._run(on=False)
        self.assertNotEqual(self._output_dir(fresh), self._output_dir(status))
        self.assertEqual(self._texts(status), self._texts(fresh))
        self.assertEqual(len(self._texts(fresh)), 3)

    def test_finished_task_is_not_resumed(self) -> None:
        first = self._run(on=True)
        # 上次已经做完：扫描不提，硬要接着翻也没有可接的记录，照常全部翻一遍。
        self.assertIsNone(self._scan())
        SENT.clear()
        self._run(on=True, resume_dir=self._output_dir(first))
        self.assertIn(_unique(0), SENT)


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


def test_replay_engine_gives_answers_back_when_the_request_fails(tmp_path: Path) -> None:
    path = tmp_path / resume_ledger.LEDGER_NAME
    LedgerWriter(path).answer("f", "a", "A")

    class Broken:
        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
            raise RuntimeError("断网")

    replay = load([path])
    engine = ReplayEngine(Broken(), fp="f", replay=replay, writer=None)
    try:
        engine.translate_batch(["a", "b"], "en", "p")
    except RuntimeError:
        pass
    assert replay.take("f", "a") == ("A", None, "", False)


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
    from core.language_preflight import TranslationLanguageResult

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
