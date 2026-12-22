"""统一翻译核心（core/translation_core，工作包 5.1）。

接入时（5.1）PPT、文本、字幕三种格式在假模型下，新流程（统一核心）和旧流程（``AdapterTaskRunner``
自己那一份）的输出文件、需复核清单、结果、记忆库、发给模型的请求和日志逐字节相同（细则 10.3 的验收）。
旧流程在 5.6 删掉了；这里留下这些场景，钉住每种格式都写得出、同样的输入两遍逐字节相同。另外钉住登记表的规矩、本次工序单、
排印规则（Q7）作为第一条语言方向规则：按目标语言是否有规则包生效。
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import threading
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from api.surfaces.adapter import BILINGUAL_OPTION_KEY, AdapterSurface
from api.surfaces.base import RunnerRequest
from api.task_contracts import TaskOptions
from core import tm_manager
from core.format_adapter import BUNDLED_ADAPTERS_DIR, InProcessAdapterHost, load_manifest
from core.task_runner_messages import DoneMsg, LogMsg
from core.translation_core.hooks import POSITION_HOOK, Hook, Position
from core.translation_core.job import FileJob
from core.translation_core.pipeline import CoreFlow, DedupScope
from core.translation_core.registry import (
    FORMAT_EXCEPTIONS,
    REGISTRY,
    TaskFacts,
    check_registry,
    step_sheet,
)
from core.translation_core.rules_units import attach_marks, mark_unit, mask_unit
from core.user_rules.model import KIND_PROTECT, Match, Pack, Rule
from core.user_rules.session import RuleSession, activate, deactivate
from settings import AppSettings, ExtensionSettings
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_adapter_runner import FakeEngine, _drain, _item
from translator_adapter import MODE_BILINGUAL, MODE_TRANSLATION_ONLY, TextUnit, TranslatedUnit

ROOT = Path(__file__).resolve().parents[1]
_CJK = re.compile(r"[㐀-鿿豈-﫿]")


class _Engine(FakeEngine):
    """确定性的假模型：同样的输入永远同样的回答，这样两遍可以逐字节比。

    中文换成 x、前面加 FR；带「原样」的原文原样还回（走「模型原样还回原文」那条路）；
    带「问」的句子末尾加一个半角问号（排印规则那条测试用）。仅译文模式下夹杂多种语言的内容走
    结构化的那一路，回答 translate。
    """

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        with self.lock:
            self.calls.append(list(texts))
            self.prompts.append(system_prompt)
        return {text: self._answer(text) for text in texts}

    @staticmethod
    def _answer(text: str) -> str:
        if "原样" in text:
            return text
        value = "\n".join("FR " + _CJK.sub("x", line) for line in text.split("\n"))
        if "问" in text:
            value = value.rstrip("?？") + "?"
        return value

    def chat(self, system, user):
        try:
            payload = json.loads(user)
        except ValueError:
            payload = None
        if isinstance(payload, list) and payload and all(isinstance(item, dict) and "text" in item for item in payload):
            with self.lock:
                self.calls.append([item["text"] for item in payload])
            return json.dumps(
                [{"id": item["id"], "action": "translate", "translation": self._answer(item["text"])} for item in payload]
            )
        return super().chat(system, user)


def test_mark_placement_fallback_masks_protected_text() -> None:
    class _ChatEngine:
        engine_name = "fake"

        def __init__(self) -> None:
            self.requests: list[tuple[str, str]] = []

        def chat(self, system: str, user: str) -> str:
            self.requests.append((system, user))
            return json.dumps(["⟦R1⟧ <g1>Notes de conception</g1>"], ensure_ascii=False)

    engine = _ChatEngine()
    shell = SimpleNamespace(
        service=SimpleNamespace(engine=lambda: engine),
        stop_event=threading.Event(),
        add_api_calls=lambda _count: None,
        label="test",
    )
    source = TextUnit(
        "paragraph-1",
        "ACME Corp Bauplan",
        marked="ACME Corp <g1>Bauplan</g1>",
    )
    job = FileJob(shell, 0, None, Path("sample.pptx"), [source])
    mask_unit(job, source)
    mark_unit(job, source)
    written = TranslatedUnit(source.id, source.text, "ACME Corp Notes de conception")
    job.written = [written]
    rules = RuleSession.build(
        [Pack(name="test", rules=[Rule(name="protected name", kind=KIND_PROTECT, match=Match(value="ACME Corp"))])],
        target_lang="fr",
        surface="pptx",
    )
    token = activate(rules)
    try:
        attach_marks(job)
    finally:
        deactivate(token)

    assert len(engine.requests) == 1
    payload = json.loads(engine.requests[0][1])
    assert "ACME Corp" not in engine.requests[0][1]
    assert payload == [{
        "原文": "⟦R1⟧ <g1>Bauplan</g1>",
        "译文": "⟦R1⟧ Notes de conception",
        "插入": "<g1>…</g1>",
    }]
    assert written.translation == "ACME Corp Notes de conception"
    assert written.marked_translation == "ACME Corp <g1>Notes de conception</g1>"
    assert rules.report()[0]["hits"] == 0


_ELAPSED = re.compile(r"用时 [0-9.]+ 秒")
_FORMATS = ("pptx", "text", "subtitle")

#: （名字, 原文语言, 双语对照, 「自动识别场景」）
_SCENARIOS = (
    ("zh-only", "zh", False, False),
    ("zh-only-smart", "zh", False, True),
    ("auto-bilingual-smart", "auto", True, True),
)


class CoreFlowFormatTests(IsolatedAppDataTestCase):
    """假模型下每种格式都写得出，两遍逐字节相同。"""

    def setUp(self) -> None:
        super().setUp()
        tm_manager.init_db()
        self.source = self.app_data_dir.parent / "docs"
        patcher = patch("core.engine_dispatcher._backoff_sleep", lambda *args, **kwargs: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, key: str, *, source_lang: str, bilingual: bool, smart: bool) -> dict[str, Any]:
        tm_manager.discard_database()
        tm_manager.init_db()
        shutil.rmtree(self.source, ignore_errors=True)
        self.source.mkdir(parents=True)
        directory = BUNDLED_ADAPTERS_DIR / key
        samples = sorted((directory / "samples").iterdir())
        for sample in samples:
            data = sample.read_bytes()
            if sample.suffix in (".md", ".txt"):
                # 加两段：模型原样还回原文、法文问号前的空格（排印规则）这两条路也走到。
                newline = b"\r\n" if b"\r\n" in data else b"\n"
                data += newline + "这一句会被原样还回。".encode() + newline * 2 + "你问什么?".encode() + newline
            (self.source / sample.name).write_bytes(data)
        manifest = load_manifest(directory)
        surface = AdapterSurface(manifest, InProcessAdapterHost(directory, manifest))
        settings = AppSettings(target_lang="fr")
        settings.extensions[key] = ExtensionSettings(smart_context=smart)
        engine = _Engine()
        options = {BILINGUAL_OPTION_KEY: True} if bilingual else {}
        with patch("core.engine_dispatcher.build_role_engine", return_value=engine):
            runner = surface.build_runner(
                RunnerRequest(
                    files=[_item(self.source / sample.name) for sample in samples],
                    settings=settings,
                    source_root=self.source,
                    options=TaskOptions(options=options),
                    source_lang=source_lang,
                    key_overrides={},
                )
            )
            runner.start()
            messages = _drain(runner, timeout=60)
        done = messages[-1]
        assert isinstance(done, DoneMsg), done
        out_dir = Path(done.output_dir)
        outputs: dict[str, bytes] = {}
        for path in sorted(out_dir.rglob("*")):
            if path.is_file():
                data = path.read_bytes()
                if path.name == "需复核清单.txt":
                    lines = data.decode("utf-8-sig").split("\n")
                    data = "\n".join(lines[:1] + lines[2:]).encode()  # 第二行是生成时间
                outputs[str(path.relative_to(out_dir))] = data
        shutil.rmtree(out_dir, ignore_errors=True)
        with tm_manager._get_conn() as conn:
            tm = sorted(
                tuple(row)
                for row in conn.execute("SELECT source_text, target_text, lang_pair, word_type FROM tm_entries")
            )
        results = [
            {k: v for k, v in result.items() if k != "output_path"} | {"output": Path(result["output_path"]).name}
            for result in done.file_results
        ]
        review = {k: v for k, v in done.review.items() if k != "report_path"}
        return {
            "outputs": outputs,
            "results": results,
            "review": review,
            "counts": (done.tm_hit_count, done.api_call_count),
            "language": done.language,
            "tm": tm,
            "calls": Counter(tuple(batch) for batch in engine.calls),
            "prompts": Counter(engine.prompts),
            "chats": Counter(engine.chats),
            # 「用时 0.0 秒」随机器快慢变（Windows 运行器上 0.0 / 0.1 都见过），比的是内容，不比耗时。
            "logs": Counter(
                (message.level, _ELAPSED.sub("用时 ? 秒", message.message))
                for message in messages
                if isinstance(message, LogMsg)
            ),
        }

    def test_three_formats_byte_for_byte(self) -> None:
        # 三种格式×三种场景，同样输入两遍逐字节相同（法文排印规则 Q7 默认生效）。
        for key in _FORMATS:
            for name, source_lang, bilingual, smart in _SCENARIOS:
                with self.subTest(format=key, scenario=name):
                    first = self._run(key, source_lang=source_lang, bilingual=bilingual, smart=smart)
                    second = self._run(key, source_lang=source_lang, bilingual=bilingual, smart=smart)
                    assert first["outputs"], "样例应当写出文件"
                    assert any(result["translated_count"] for result in first["results"])
                    for part in first:
                        assert second[part] == first[part], f"{key} {name}：{part} 两遍不一样"

    def test_typography_applies_to_french_output(self) -> None:
        """排印规则（Q7）对法文输出生效：问号、冒号前自动放入不换行空格。"""
        run = self._run("text", source_lang="zh", bilingual=False, smart=False)
        translated = [result["output"] for result in run["results"]]
        assert translated, "text 样例应当写出译文文件"
        for name in translated:
            text = run["outputs"][name].decode("utf-8-sig")
            assert re.search(r"[\u00a0\u202f][?:;!]", text), name


# ── 登记表和工序单 ──────────────────────────────────────────────────────────


def _facts(**overrides: Any) -> TaskFacts:
    base = dict(target_lang="fr", source_lang="zh", mode=MODE_TRANSLATION_ONLY, smart=False)
    base.update(overrides)
    units = base.pop("units", [TextUnit("1", "你好")])
    return TaskFacts.of(units, **base)


def test_registry_keeps_its_own_rules() -> None:
    assert check_registry() == []


def test_registry_is_written_in_flow_order_and_ids_are_unique() -> None:
    # 同一道工序两种走法（按文件、整个任务）各有一份实现时编号相同，同一种走法里不许重复。
    ids = [(rule.scope, rule.id) for rule in REGISTRY]
    assert len(ids) == len(set(ids))
    assert all(rule.hook is POSITION_HOOK[rule.position] for rule in REGISTRY)
    assert {rule.hook for rule in REGISTRY} <= set(Hook)


def test_no_rule_names_a_file_type() -> None:
    # 按文件走的那一段（扩展格式、PPT、文本、字幕）一条都不许写文件类型。
    assert all(not rule.when.formats for rule in REGISTRY if rule.scope is DedupScope.FILE)
    # 整个任务去重的那一段：Excel、Word 各有一套写法的几道工序（5.3 原样搬进来，拉齐要各自开关、
    # 尺子量过）。这张清单钉死在这里：变长要在评审里看得见，每条都要写明原因（细则 10.6）。
    assert set(FORMAT_EXCEPTIONS) == {"R5.11", "R5.8", "R2.2", "R7.2", "R7.3"}
    assert all(reason.strip() for reason in FORMAT_EXCEPTIONS.values())
    assert {rule.id for rule in REGISTRY if rule.when.formats} == set(FORMAT_EXCEPTIONS)


def test_typography_is_a_language_direction_rule() -> None:
    assert "Q7" in step_sheet(_facts()).ids()
    assert "Q7" in step_sheet(_facts(target_lang="zh-TW")).ids()
    # 没有规则包的目标语言：这条规则在本次任务里不存在。
    assert "Q7" not in step_sheet(_facts(target_lang="th")).ids()
    rule = next(rule for rule in REGISTRY if rule.id == "Q7")
    assert rule.hook is Hook.FIX
    order = [rule.id for rule in REGISTRY]
    # 排在残留修复之后、定稿后的检查（关键信息核对）之前。
    assert order.index("R6.2") < order.index("Q7") < order.index("R5.12")


def test_step_sheet_follows_constraints_and_output_mode() -> None:
    plain = step_sheet(_facts()).ids()
    assert "R2.1" not in plain and "R4.4" not in plain and "R2.2" not in plain
    protected = step_sheet(_facts(units=[TextUnit("1", "运行 `ls`", protected=["`ls`"])])).ids()
    assert "R4.4" in protected
    marked = step_sheet(_facts(units=[TextUnit("1", "粗体", marked="<g1>粗体</g1>")])).ids()
    assert {"R2.1", "R4.5", "R2.2"} <= set(marked)
    assert "R1.4" in plain
    assert "R1.4" not in step_sheet(_facts(mode=MODE_BILINGUAL)).ids()


def test_residual_repair_ladder_is_always_in_step_sheet() -> None:
    assert "R6.2" in step_sheet(_facts()).ids()
    assert "R6.1" not in {rule.id for rule in REGISTRY}


def test_unit_positions_are_only_used_by_unit_rules() -> None:
    unit_positions = {Position.UNIT_SELECT, Position.UNIT_MASK, Position.UNIT_RESTORE}
    for rule in REGISTRY:
        params = rule.run.__code__.co_argcount
        if rule.position in unit_positions:
            assert params >= 2, rule.id
        else:
            assert params == 1, rule.id


def test_file_flow_takes_file_or_task_dedup_only() -> None:
    # 按文件走的 CoreFlow：每个文件各自去重，或一个任务里前面文件的定稿后面沿用。
    # 每页、每张图纸是另外的走法（page_flow、drawing_flow），不收。
    CoreFlow(object(), dedup_scope=DedupScope.TASK)  # type: ignore[arg-type]
    for scope in (DedupScope.PAGE, DedupScope.DRAWING):
        with pytest.raises(NotImplementedError):
            CoreFlow(object(), dedup_scope=scope)  # type: ignore[arg-type]


# ── 格式和规则的分界（细则 10.7 的三条契约测试） ─────────────────────────────


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


#: 格式的读写模块（内置的三种扩展格式，和它们用到的读写实现）。
_FORMAT_MODULES = ("adapters", "core.pptx_text", "core.pptx_fit", "core.ppt_converter")


def test_format_plugins_do_not_import_rules() -> None:
    files = [*ROOT.joinpath("adapters").rglob("*.py"), ROOT / "core" / "pptx_text.py", ROOT / "core" / "pptx_fit.py"]
    for path in files:
        if path.exists():
            assert not any(name.startswith("core.translation_core") for name in _imports(path)), path


def test_rules_do_not_import_any_format() -> None:
    for path in ROOT.joinpath("core", "translation_core").glob("*.py"):
        for name in _imports(path):
            assert not name.startswith(_FORMAT_MODULES), f"{path.name} 引用了格式的读写模块 {name}"
            assert not name.startswith(("core.word_task_runner", "core.task_runner", "core.formats.cad")), path.name
