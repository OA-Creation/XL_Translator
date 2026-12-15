"""「按文件」的走法跳过已经是目标语言的内容（R1.2，``rules_text.skip_target_language``；整体审查 12-05 第 15 条③）。

- 判断本身：像原文的一定翻；有目标语言证据的才跳过；拿不准、夹杂、自动识别时只有汉字的照常翻；
- 用假模型真的翻一份文本：英文段不发给模型、原样写回、日志说一句。
"""

from __future__ import annotations

import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from core.api_config_check import ApiConfigCheckResult
from core.review_edit import store
from core.translation_core.hooks import DedupScope, Position
from core.translation_core.registry import REGISTRY, check_registry
from core.translation_core.rules_text import skip_target_language
from tests.app_data_isolation import IsolatedAppDataTestCase

ENGLISH = "The concrete shall be poured into the formwork in one continuous operation."
SENT: list[str] = []


def _job(source: str, target: str) -> SimpleNamespace:
    return SimpleNamespace(shell=SimpleNamespace(source_lang=source, target_lang=target), skipped={})


@pytest.mark.parametrize(
    ("source", "target", "text", "skipped"),
    [
        ("zh", "en", ENGLISH, True),
        ("auto", "en", "Steel plate", True),
        ("zh", "en", "钢筋混凝土", False),
        ("zh", "en", "Q235钢板", False),
        ("zh", "en", "土石方工程合计 Total of Earthworks", False),
        # 法文不是目标语言英文：照常翻
        ("zh", "en", "Béton armé coulé sur place", False),
        # 没有目标语言独有的证据：拿不准，照常翻
        ("zh", "en", "Total", False),
        # 英译法：英文就是原文
        ("en", "fr", ENGLISH, False),
        ("en", "zh", "钢筋混凝土结构", True),
        # 自动识别、目标中文：只有汉字的分不出中文还是日文
        ("auto", "zh", "钢筋混凝土结构", False),
        # 原文语言和目标语言相同（润色）：不跳
        ("en", "en", ENGLISH, False),
    ],
)
def test_judgement(source: str, target: str, text: str, skipped: bool) -> None:
    job = _job(source, target)
    unit = SimpleNamespace(id="u1", text=text)
    assert skip_target_language(job, unit) is skipped
    assert (job.skipped.get("u1") == "target_language") is skipped


def test_registered_first_in_unit_select() -> None:
    assert check_registry() == []
    rule = next(rule for rule in REGISTRY if rule.id == "R1.2")
    assert rule.scope is DedupScope.FILE and rule.position is Position.UNIT_SELECT
    assert rule.when.switch is None


class FakeEngine:
    engine_name = "skip-target/mock"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        SENT.extend(texts)
        return {text: "Reinforced concrete is used for the main structure." for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        raise AssertionError("源语言是中文，不该走自动识别")

    def chat(self, system: str, user: str) -> str:
        return "测试文档"


class SkipTargetLanguageTaskTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        SENT.clear()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch("api.surfaces.base.check_translation_api_config", return_value=ApiConfigCheckResult(ok=True))
        )
        stack.enter_context(patch("core.engine_dispatcher.build_role_engine", return_value=FakeEngine()))
        self.stack = stack
        from api.app import create_app

        self.client = stack.enter_context(TestClient(create_app()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "a.txt"
        self.path.write_text(f"主体结构采用钢筋混凝土。\n\n{ENGLISH}\n", encoding="utf-8")

    def _run(self) -> tuple[str, list[str]]:
        response = self.client.post(
            "/api/tasks",
            json={"surface": "ext:text", "source_path": str(self.path), "options": {"target_lang": "en", "source_lang": "zh"}},
        )
        self.assertLess(response.status_code, 300, response.text)
        task_id = response.json()["task_id"]
        deadline = time.monotonic() + 60
        status: dict = {}
        while time.monotonic() < deadline:
            status = self.client.get(f"/api/tasks/{task_id}").json()
            if status.get("terminal"):
                break
            time.sleep(0.05)
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        output = Path(ledger["files"][0]["output_path"]).read_text(encoding="utf-8")
        return output, [str(line.get("message")) for line in status.get("logs") or []]

    def test_keeps_english_as_is_without_asking(self) -> None:
        output, logs = self._run()
        self.assertNotIn(ENGLISH, SENT)
        self.assertIn("主体结构采用钢筋混凝土。", SENT)
        self.assertIn(ENGLISH, output)
        self.assertTrue(any("已经是目标语言，原样保留" in line for line in logs), logs)
