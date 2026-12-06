"""复核小窗「按要求重译」（api/review_ask_service.py、core/review_edit/ask*.py）。

假模型走完整流程：输入 → 重译 → 待确定 → 确定（存词条、规则，可撤销）→ 按修改更新译文；等模型时不能写回；
一起改；认词条和规则；我的规则的生效范围；内部开关 user_rules_skip_memory。
"""

from __future__ import annotations

import json
import re
import sqlite3
import tempfile
import threading
import time
import zlib
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient

from core.api_config_check import ApiConfigCheckResult
from core.review_edit import ask as ask_core
from core.review_edit import ask_terms, store
from core.user_rules.model import KIND_PROTECT, MODE_CONTAINS, Match, Pack, Rule, When
from core.user_rules.session import RuleSession
from tests.app_data_isolation import IsolatedAppDataTestCase

# ── 认词条和规则 ─────────────────────────────────────────


def test_recognize_render_keep_forbid_in_three_languages() -> None:
    assert ask_terms.recognize_pairs("garde-corps 都译成「护栏」") == [("garde-corps", "护栏")]
    assert ask_terms.recognize_pairs("把栏杆统一用 guardrail") == [("栏杆", "guardrail")]
    assert ask_terms.recognize_pairs("translate garde-corps as guardrail") == [("garde-corps", "guardrail")]
    assert ask_terms.recognize_pairs("traduire 栏杆 par garde-corps") == [("栏杆", "garde-corps")]
    assert ask_terms.recognize_keeps("公司名 CIVISAFE 不要翻") == ["CIVISAFE"]
    assert ask_terms.recognize_keeps("don't translate CIVISAFE") == ["CIVISAFE"]
    assert ask_terms.recognize_keeps("ne pas traduire CIVISAFE") == ["CIVISAFE"]
    assert ask_terms.recognize_forbids("不能出现 rambarde") == ["rambarde"]
    assert ask_terms.recognize_forbids("never use rambarde") == ["rambarde"]
    both = "garde-corps 都译成护栏，CIVISAFE 别翻"
    assert ask_terms.recognize_pairs(both) == [("garde-corps", "护栏")]
    assert ask_terms.recognize_keeps(both) == ["CIVISAFE"]
    assert ask_terms.recognize_pairs("语气正式一点") == []
    # 真模型实测里找到的说法（tests/quality_bench/review_ask.py）
    assert ask_terms.recognize_pairs("为什么这里用 grade？") == []
    assert ask_terms.recognize_pairs("Provide 别译成「提供」，用「设置」") == []
    assert ask_terms.recognize_forbids("译文里不能出现「型」字") == ["型"]
    assert ask_terms.recognize_pairs("béton de propreté 译成「素混凝土垫层」，cm 写成厘米") == [
        ("béton de propreté", "素混凝土垫层"), ("cm", "厘米")]


def test_suggestions_are_checked_against_source_and_translation() -> None:
    source = "Le garde-corps CIVISAFE est fixé au mur."
    good = "CIVISAFE 护栏固定在墙上。"
    items = ask_terms.suggestions_for("garde-corps 都译成护栏，CIVISAFE 别翻", source=source, translation=good)
    kinds = {(item.kind, item.source, item.checked) for item in items}
    # 记忆库默认勾，规则默认不勾。
    assert ("memory", "garde-corps", True) in kinds
    assert ("keep", "CIVISAFE", False) in kinds
    # B 不在新译文里：不出这一条，只给「存下这句要求」（默认不勾）。
    items = ask_terms.suggestions_for("garde-corps 都译成栏杆", source=source, translation=good)
    assert [(item.kind, item.checked) for item in items] == [("requirement", False)]
    # 「这份」：全不勾。
    items = ask_terms.suggestions_for("这份文件里 garde-corps 都译成护栏", source=source, translation=good)
    assert all(not item.checked for item in items)
    # 已有一样的不重复；已有不同的写出原来的。
    assert ask_terms.suggestions_for("garde-corps 译成护栏", source=source, translation=good, existing={"garde-corps": "护栏"}) == []
    items = ask_terms.suggestions_for("garde-corps 译成护栏", source=source, translation=good, existing={"garde-corps": "栏杆"})
    assert items[0].replaces == "栏杆"
    # 只是提问：什么都不存。
    assert ask_terms.suggestions_for("这句为什么这么译？", source=source, translation=good) == []


def test_default_scope_uses_folder_or_file_name() -> None:
    assert ask_terms.default_scope("/Users/a/Work/盛泰项目/合同.docx") == "盛泰项目"
    assert ask_terms.default_scope("/Users/a/Downloads/合同 A.docx") == "合同 A"
    assert ask_terms.default_scope("C:\\Users\\a\\Desktop\\b.xlsx".replace("\\", "/")) == "b"


def test_similar_rows_finds_same_problem_only() -> None:
    rows = [
        {"key": "1", "source": "Le garde-corps est haut.", "current": "栏杆很高。"},
        {"key": "2", "source": "garde-corps en acier", "current": "钢护栏"},
        {"key": "3", "source": "La porte", "current": "门"},
    ]
    hits = ask_terms.similar_rows(rows, request="garde-corps 都译成护栏", skip_key="x", translation_of=lambda r: r["current"])
    assert [row["key"] for row in hits] == ["1"]


# ── 模型回答 ─────────────────────────────────────────────


def test_parse_one_accepts_numbered_object_and_fences() -> None:
    assert ask_core.parse_one('{"1": "护栏", "note": "改了用词"}') == ("护栏", "改了用词")
    assert ask_core.parse_one('```json\n{"1": "护栏"}\n```') == ("护栏", "")
    assert ask_core.parse_one('好的：{"translation": "护栏", "note": "x"}') == ("护栏", "x")
    assert ask_core.parse_one('["护栏"]') == ("护栏", "")
    assert ask_core.parse_one("护栏") is None
    assert ask_core.parse_one('{"1": ""}') is None


class _Chat:
    def __init__(self, answers: list[str]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str]] = []

    def chat(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        return self.answers.pop(0)


def test_ask_one_retries_once_then_gives_up() -> None:
    item = ask_core.AskInput(source="a", current="b", request="改", target_lang="zh")
    engine = _Chat(["不是 JSON", '{"1": "新", "note": "好"}'])
    answer = ask_core.ask_one(engine, "sys", item)
    assert (answer.translation, answer.note, len(engine.calls)) == ("新", "好", 2)
    engine = _Chat(["x", "y"])
    try:
        ask_core.ask_one(engine, "sys", item)
    except ask_core.AskError:
        pass
    else:  # pragma: no cover
        raise AssertionError("should fail")


def test_system_prompt_keeps_cache_order() -> None:
    system = ask_core.system_prompt("内置规则", target_name="中文", ui_lang="zh", profile="这是合同")
    from core.prompt_cache import plain_system

    text = plain_system(system)
    assert text.index("内置规则") < text.index("只输出一个 JSON") < text.index("文档说明：这是合同")


def test_check_reports_numbers_terms_and_protected() -> None:
    rules = RuleSession.build(
        [Pack(name="p", rules=[Rule(name="料号", kind=KIND_PROTECT, match=Match(MODE_CONTAINS, "KX-20"))])],
        target_lang="zh", surface="word",
    )
    warnings = ask_core.check(
        "Pose KX-20 en 2 jours, garde-corps", "两天内安装护栏", target_lang="zh", source_lang="fr",
        terms=[("garde-corps", "栏杆")], rules=rules,
    )
    texts = [w["text"] for w in warnings]
    assert any("受保护的片段" in t for t in texts)
    assert any("记忆库里设定的译法" in t for t in texts)
    # 用户这次就是要改这个词：不按旧词条核对。
    warnings = ask_core.check(
        "garde-corps", "护栏", target_lang="zh", source_lang="fr", terms=[("garde-corps", "栏杆")], skip_terms=["garde-corps"]
    )
    assert not any("设定的译法" in w["text"] for w in warnings)


# ── 我的规则：生效范围 ───────────────────────────────────


def test_rule_scope_paths_round_trip_and_match() -> None:
    plain = Rule(name="a", kind=KIND_PROTECT, match=Match(MODE_CONTAINS, "X"))
    assert "paths" not in plain.to_dict()["when"]  # 旧规则存出来一字不差
    scoped = Rule(name="b", kind=KIND_PROTECT, match=Match(MODE_CONTAINS, "X"), when=When(paths=["盛泰项目"]))
    again = Rule.from_dict(json.loads(json.dumps(scoped.to_dict())))
    assert again.when.paths == ["盛泰项目"]
    assert again.when.holds(target_lang="zh", surface="word", preset="", file_paths=["/w/盛泰项目/a.docx"])
    assert not again.when.holds(target_lang="zh", surface="word", preset="", file_paths=["/w/别的/a.docx"])
    assert not again.when.holds(target_lang="zh", surface="word", preset="")
    session = RuleSession.build([Pack(name="p", rules=[plain, scoped])], target_lang="zh", surface="word",
                                file_paths=["/w/别的/a.docx"])
    assert [item.rule.name for item in session.rules] == ["a"]


# ── 端到端 ───────────────────────────────────────────────

SOURCE = "CIVISAFE 栏杆固定在墙上。"
OTHER = "这里的栏杆很高。"


def fake(text: str) -> str:
    return {SOURCE: "The CIVISAFE railing is fixed to the wall.", OTHER: "The railing here is high."}.get(text) or (
        f"Text {zlib.crc32(text.encode()) % 1000}"
    )


class AskEngine:
    engine_name = "fake"
    gate: threading.Event | None = None
    chats: list[str] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {text: fake(text) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        return [TranslationLanguageResult(t, fake(t), source_lang="zh", target_lang=target_lang) for t in texts]

    def chat(self, system: str, user: str) -> str:
        if "用户的要求" not in user:
            raise NotImplementedError
        AskEngine.chats.append(user)
        if AskEngine.gate is not None:
            AskEngine.gate.wait(10)
        if "下面每条是原文" in user:
            items = json.loads(user.split("\n", 1)[1].split("\n\n用户的要求")[0])
            return json.dumps({item["id"]: item["translation"].replace("railing", "guardrail") for item in items}, ensure_ascii=False)
        current = user.split("现在的译文：\n", 1)[1].split("\n", 1)[0]
        return json.dumps({"1": current.replace("railing", "guardrail"), "note": "把 railing 改成了 guardrail"}, ensure_ascii=False)


class ReviewAskEndToEndTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        AskEngine.gate = None
        AskEngine.chats = []
        ok = ApiConfigCheckResult(ok=True)
        engine = AskEngine()
        stack = ExitStack()
        self.addCleanup(stack.close)
        for target, value in (
            ("api.surfaces.base.check_translation_api_config", ok),
            ("core.word_task_runner.check_translation_api_config", ok),
            ("core.word_task_runner.build_engine", engine),
            ("core.word_task_runner.resolve_effective_model_config", object()),
            ("core.engine_dispatcher.build_role_engine", engine),
        ):
            stack.enter_context(patch(target, return_value=value))
        from api.app import create_app

        self.client = stack.enter_context(TestClient(create_app()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "盛泰项目"
        self.root.mkdir()

    def _task(self) -> str:
        path = self.root / "合同.docx"
        document = Document()
        for text in (SOURCE, "门是开着的。", OTHER):
            document.add_paragraph(text)
        document.save(str(path))
        response = self.client.post(
            "/api/tasks", json={"surface": "word", "source_path": str(path), "options": {"target_lang": "en", "source_lang": "zh"}}
        )
        self.assertLess(response.status_code, 300, response.text)
        task_id = response.json()["task_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.client.get(f"/api/tasks/{task_id}").json().get("terminal"):
                return task_id
            time.sleep(0.05)
        self.fail("task did not finish")

    def _page(self, task_id: str) -> dict:
        return self.client.get(f"/api/tasks/{task_id}/review-edit").json()

    def _row(self, page: dict, source: str) -> tuple[str, dict]:
        for file in page["files"]:
            for row in file["rows"]:
                if row["source"] == source:
                    return file["key"], row
        self.fail(source)

    def _wait(self, task_id: str, source: str, done) -> dict:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            row = self._row(self._page(task_id), source)[1]
            if done(row):
                return row
            time.sleep(0.05)
        self.fail("ask did not finish")

    def test_full_flow(self) -> None:
        task_id = self._task()
        file_key, row = self._row(self._page(task_id), SOURCE)
        AskEngine.gate = threading.Event()
        body = {"file": file_key, "key": row["key"], "request": "栏杆都译成 guardrail，CIVISAFE 别翻"}
        response = self.client.post(f"/api/tasks/{task_id}/review-edit/ask", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        # 等模型时：这一条不能改、不能写回，页面数得到。
        self.assertEqual(self._page(task_id)["asking"], 1)
        self.client.put(f"/api/tasks/{task_id}/review-edit/edits", json={"file": file_key, "key": "x", "value": "y"})
        response = self.client.put(f"/api/tasks/{task_id}/review-edit/edits", json={"file": file_key, "key": row["key"], "value": "y"})
        self.assertEqual(response.status_code, 409, response.text)
        response = self.client.post(f"/api/tasks/{task_id}/review-edit/rewrite")
        self.assertEqual(response.status_code, 409, response.text)
        AskEngine.gate.set()
        row = self._wait(task_id, SOURCE, lambda r: (r.get("ask") or {}).get("state") == "ready")
        ask = row["ask"]
        self.assertEqual(ask["translation"], "The CIVISAFE guardrail is fixed to the wall.")
        self.assertEqual(ask["note"], "把 railing 改成了 guardrail")
        self.assertEqual(ask["before"], "The CIVISAFE railing is fixed to the wall.")
        self.assertNotIn("token", ask)
        # 不自动确定：没有待更新的修改。
        self.assertEqual(self._page(task_id)["totals"]["pending"], 0)
        # 上下文进了提示：前后文、用户原话。
        self.assertIn("后文（原文 → 译文）", AskEngine.chats[0])
        kinds = {item["kind"]: item for item in ask["suggestions"]}
        self.assertTrue(kinds["memory"]["checked"])
        self.assertFalse(kinds["keep"]["checked"])
        self.assertEqual(ask["scope"]["default"], {"kind": "folder", "value": "盛泰项目"})
        # 同样的问题：另一段「这里的栏杆很高。」
        self.assertEqual(ask["similar"]["count"], 1)

        # 一起改
        response = self.client.post(f"/api/tasks/{task_id}/review-edit/ask/batch", json={"file": file_key, "key": row["key"]})
        self.assertEqual(response.status_code, 200, response.text)
        row = self._wait(task_id, SOURCE, lambda r: (r["ask"].get("batch") or {}).get("state") == "ready")
        items = row["ask"]["batch"]["items"]
        self.assertEqual([item["translation"] for item in items], ["The guardrail here is high."])
        response = self.client.post(
            f"/api/tasks/{task_id}/review-edit/ask/batch/adopt",
            json={"file": file_key, "key": row["key"], "items": [{"file": items[0]["file"], "key": items[0]["key"]}]},
        )
        self.assertEqual(response.json(), {"adopted": 1})

        # 确定：改成存为修改，按勾选存词条和规则。
        self.client.put(f"/api/tasks/{task_id}/review-edit/edits", json={"file": file_key, "key": row["key"], "value": ask["translation"]})
        response = self.client.post(
            f"/api/tasks/{task_id}/review-edit/ask/settle",
            json={"file": file_key, "key": row["key"], "accept": True,
                  "picks": [{"id": kinds["memory"]["id"], "scope": "盛泰项目"}, {"id": kinds["keep"]["id"], "scope": "盛泰项目"}]},
        )
        self.assertEqual(response.json()["saved"], {"memory": 1, "rules": 1})
        with sqlite3.connect(self.app_data_dir / "tm.db") as connection:
            rows = connection.execute("SELECT source_text, target_text, scope, usage FROM tm_entries WHERE source_text='栏杆'").fetchall()
        self.assertEqual(rows, [("栏杆", "guardrail", "盛泰项目", "always")])
        from core.user_rules import store as rules_store

        pack = next(p for p in rules_store.load().packs if p.name == "复核时添加")
        self.assertEqual(pack.rules[0].when.paths, ["盛泰项目"])
        page = self._page(task_id)
        self.assertEqual(page["totals"]["pending"], 2)
        self.assertIsNone(self._row(page, SOURCE)[1]["ask"])
        # 撤销刚存的词条和规则
        self.client.post(f"/api/tasks/{task_id}/review-edit/ask/undo-saved")
        with sqlite3.connect(self.app_data_dir / "tm.db") as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM tm_entries WHERE source_text='栏杆'").fetchone()[0], 0)
        self.assertFalse(any(p.name == "复核时添加" for p in rules_store.load().packs))
        # 写回
        response = self.client.post(f"/api/tasks/{task_id}/review-edit/rewrite")
        self.assertEqual(response.status_code, 200, response.text)
        deadline = time.monotonic() + 30
        while self._page(task_id)["rewrite"].get("active") and time.monotonic() < deadline:
            time.sleep(0.05)
        output = Path(store.load_ledger(task_id)["files"][0]["output_path"])
        texts = [p.text for p in Document(str(output)).paragraphs]
        self.assertIn("The CIVISAFE guardrail is fixed to the wall.", texts)
        self.assertIn("The guardrail here is high.", texts)

    def test_cancel_and_revert(self) -> None:
        task_id = self._task()
        file_key, row = self._row(self._page(task_id), SOURCE)
        AskEngine.gate = threading.Event()
        self.client.post(f"/api/tasks/{task_id}/review-edit/ask", json={"file": file_key, "key": row["key"], "request": "语气正式一点"})
        response = self.client.post(f"/api/tasks/{task_id}/review-edit/ask/cancel", json={"file": file_key, "key": row["key"]})
        self.assertIsNone(response.json()["ask"])
        AskEngine.gate.set()
        time.sleep(0.3)
        self.assertIsNone(self._row(self._page(task_id), SOURCE)[1]["ask"])
        # 只能查看的说法：要求是空的
        response = self.client.post(f"/api/tasks/{task_id}/review-edit/ask", json={"file": file_key, "key": row["key"], "request": " "})
        self.assertEqual(response.status_code, 422)

    def test_model_failure_is_retryable(self) -> None:
        task_id = self._task()
        file_key, row = self._row(self._page(task_id), SOURCE)
        with patch.object(AskEngine, "chat", lambda self, s, u: "我不会输出 JSON" if "用户的要求" in u else (_ for _ in ()).throw(NotImplementedError())):
            self.client.post(f"/api/tasks/{task_id}/review-edit/ask", json={"file": file_key, "key": row["key"], "request": "改一下"})
            row = self._wait(task_id, SOURCE, lambda r: (r.get("ask") or {}).get("state") == "failed")
        self.assertIn("模型没有交回能用的译文", row["ask"]["error"])
        self.assertEqual(self._page(task_id)["totals"]["pending"], 0)


# ── 改短词：默认只用于这个文件夹 ─────────────────────────


class MemoryScopeTests(IsolatedAppDataTestCase):
    def test_short_edits_are_scoped_to_folder(self) -> None:
        from core.review_edit import memory

        saved = memory.remember(
            [("栏杆", "guardrail", "/w/盛泰项目/a.docx"), ("门", "door")], source_lang="zh", target_lang="en", max_len=25
        )
        self.assertEqual(saved, 2)
        with sqlite3.connect(self.app_data_dir / "tm.db") as connection:
            scopes = dict(connection.execute("SELECT source_text, scope FROM tm_entries").fetchall())
        self.assertEqual(scopes, {"栏杆": "盛泰项目", "门": ""})


# ── 内部开关 user_rules_skip_memory ──────────────────────


class SkipMemorySwitchTests(IsolatedAppDataTestCase):
    def _resolve(self, switch: str) -> dict:
        from core import tm_manager
        from core.internal_switches import USER_RULES_SKIP_MEMORY, env_name
        from core.term_session import TaskTermSession
        from core.user_rules.active import ACTIVE_RULES
        from settings import load_settings

        tm_manager.init_db()
        tm_manager.insert_batch([("Pose du KX-20 au mur.", "旧整句")], "fr-zh", 25, "fake", sync_reverse=False)
        rules = RuleSession.build(
            [Pack(name="p", rules=[Rule(name="料号", kind=KIND_PROTECT, match=Match(MODE_CONTAINS, "KX-20"))])],
            target_lang="zh", surface="word",
        )
        token = ACTIVE_RULES.set(rules)
        try:
            with patch.dict("os.environ", {env_name(USER_RULES_SKIP_MEMORY): switch}):
                session = TaskTermSession(load_settings().tm, target_lang="zh", smart_mode=False)
                return session.resolve({"Pose du KX-20 au mur.": {"fr-zh"}, "La porte.": {"fr-zh"}})
        finally:
            ACTIVE_RULES.reset(token)

    def test_off_reuses_old_sentence(self) -> None:
        self.assertEqual(self._resolve("0"), {"Pose du KX-20 au mur.": "旧整句"})

    def test_on_sends_rule_hit_sentence_to_model(self) -> None:
        self.assertEqual(self._resolve("1"), {})


def test_switch_listed_for_batch() -> None:
    text = Path("docs/VERIFICATION_BATCHES.md").read_text(encoding="utf-8")
    assert "`user_rules_skip_memory`" in text  # 批测第 3 批改默认开
