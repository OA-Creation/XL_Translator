"""「按文件」的走法一个任务里同一句只翻一次（``CoreFlow`` 的 ``DedupScope.TASK``；整体审查 12-05 第 15 条②）。

用假模型把三份有重复句子的文本、Markdown 真的翻一遍：
- 后面的文件沿用前面定了稿的句子，不再问模型，译文和前面一样；带段内格式的不用再请模型补标记；
  需复核的句子不沿用（后面的文件照常再翻）；
- 「复核译文」写回不调模型、没改时输出逐字节相同。
"""

from __future__ import annotations

import tempfile
import time
import zlib
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.api_config_check import ApiConfigCheckResult
from core.review_edit import store
from tests.app_data_isolation import IsolatedAppDataTestCase

SHARED = ["主体结构采用钢筋混凝土。", "施工前应核对图纸。", "所有焊缝必须检查。"]
FAILING = "这一句模型总是照抄原文。"
SENT: list[str] = []
CHATS: list[str] = []
_WORDS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"]


def _en(text: str) -> str:
    return f"Sentence {_WORDS[zlib.crc32(text.encode()) % len(_WORDS)]} is translated here."


class FakeEngine:
    engine_name = "dedup-across-files/mock"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        SENT.extend(texts)
        out = {}
        for text in texts:
            if FAILING in text:
                out[text] = text
            elif "<g1>" in text:
                plain = text.replace("<g1>", "").replace("</g1>", "")
                out[text] = f"<g1>{_en(plain)}</g1>"
            else:
                out[text] = _en(text)
        return out

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        raise AssertionError("源语言是中文，不该走自动识别")

    def chat(self, system: str, user: str) -> str:
        CHATS.append(system[:20])
        return "测试文档"


class DedupAcrossFilesTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        SENT.clear()
        CHATS.clear()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch("api.surfaces.base.check_translation_api_config", return_value=ApiConfigCheckResult(ok=True))
        )
        stack.enter_context(patch("core.engine_dispatcher.build_role_engine", return_value=FakeEngine()))
        # 整句存进记忆库（R9.1）会让后面的文件在记忆库里命中，看不出沿用；这里只看沿用。
        stack.enter_context(patch("core.aligned_quality_steps.ServiceQualitySteps.store_sentences", return_value=0))
        self.stack = stack
        from api.app import create_app

        self.client = stack.enter_context(TestClient(create_app()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for index in range(3):
            body = [*SHARED, FAILING, f"第{'一二三'[index]}份文件独有的一句话。"]
            (self.root / f"{index}.txt").write_text("\n\n".join(body) + "\n", encoding="utf-8")

    def _run(self, *, folder: Path | None = None) -> dict:
        response = self.client.post(
            "/api/tasks",
            json={
                "surface": "ext:text",
                "source_path": str(folder or self.root),
                "options": {"target_lang": "en", "source_lang": "zh"},
            },
        )
        self.assertLess(response.status_code, 300, response.text)
        task_id = response.json()["task_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status = self.client.get(f"/api/tasks/{task_id}").json()
            if status.get("terminal"):
                return status
            time.sleep(0.05)
        self.fail("task did not finish")

    def _outputs(self, status: dict) -> dict[str, str]:
        ledger = store.load_ledger(status["task_id"])
        assert ledger is not None
        return {Path(f["output_path"]).name: Path(f["output_path"]).read_text(encoding="utf-8") for f in ledger["files"]}

    def test_reuses_finals_and_keeps_asking_for_review_items(self) -> None:
        status = self._run()
        for text in SHARED:
            self.assertEqual(SENT.count(text), 1, text)
        # 模型照抄、标了需复核的不沿用：每个文件照常再问
        self.assertEqual(sum(FAILING in text for text in SENT), 3)
        outputs = self._outputs(status)
        self.assertEqual(len(outputs), 3)
        for output in outputs.values():
            for text in SHARED:
                self.assertIn(_en(text), output)
        logs = [str(line.get("message")) for line in status.get("logs") or []]
        self.assertEqual(sum("前面的文件已经翻过，沿用同一译文" in line for line in logs), 2, logs)

    def test_review_edit_rewrite_replays_without_the_model(self) -> None:
        status = self._run()
        before = self._outputs(status)
        from core.review_edit.rewrite import rewrite

        SENT.clear()
        CHATS.clear()
        rewrite(status["task_id"], build_runner=self.client.app.state.task_manager.build_review_runner)
        self.assertEqual((SENT, CHATS), ([], []))
        self.assertEqual(self._outputs(status), before)


def test_reused_sentences_bring_their_marked_translation() -> None:
    """沿用的句子带段内格式时，前面文件模型带回的带标记译文交给这个文件的标记引擎，补标记那一步就不再请模型。"""
    from types import SimpleNamespace

    from core.translation_core.hooks import DedupScope
    from core.translation_core.pipeline import CoreFlow

    flow = CoreFlow(SimpleNamespace(log=lambda *_: None), dedup_scope=DedupScope.TASK)
    flow.finals = {"钢筋必须除锈": ("Rebar must be derusted", ("<g1>钢筋</g1>必须除锈", "<g1>Rebar</g1> must be derusted"))}
    engine = SimpleNamespace(marked_translations={})
    job = SimpleNamespace(name="b.pptx", translations={}, origins={}, mark_engine=engine)
    reused = flow._reuse_finals(job, ["钢筋必须除锈", "新句子"])
    assert reused == ["钢筋必须除锈"]
    assert job.translations == {"钢筋必须除锈": "Rebar must be derusted"} and job.origins["钢筋必须除锈"] == "task"
    flow._reuse_marks(job, reused)
    assert engine.marked_translations["钢筋必须除锈"][1] == "<g1>Rebar</g1> must be derusted"


def test_file_scope_reuses_nothing() -> None:
    from types import SimpleNamespace

    from core.translation_core.pipeline import CoreFlow

    flow = CoreFlow(SimpleNamespace(log=lambda *_: None))
    flow.finals = {"a": ("A", None)}
    job = SimpleNamespace(name="x", translations={}, origins={}, mark_engine=None)
    assert flow._reuse_finals(job, ["a"]) == []
