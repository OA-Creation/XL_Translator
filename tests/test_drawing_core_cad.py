"""工作包 5.5：CAD 每张图纸的翻译由统一核心「每张图纸去重」的走法驱动。

接入时（5.5）假模型下新旧两条流程写出的图纸、译文对照表（manifest / report / 摘要）、返回的结果、运行日志
和进度、送给模型的请求、记忆库里存下的东西都逐字节相同；旧流程在 5.6 删掉了，这里留下各个场景，钉住每个
分支都还走得到、同样的输入两遍结果逐字节相同：记忆库和术语表整段套用（含数字对不上不用的）、复查采用、写最后一版、复查没确认、
接口放弃（未获得译文）、数字对不上、请模型确认语种（保留原文、照译、没答上）、「始终采用」的词条没采用、
残留补译（补好、补不好）、关键信息对不上、整句存记忆库、文档说明、复查前后文、法文排印、双语输出、
请求全部失败（有记忆库译文时照样出图、一条都没有时整张图失败）、没有要送模型的。
"""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import tm_manager
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.nothing_translated import NothingTranslatedError
from core.term_session import DocumentTermMemory
from core.translation_core.hooks import DRAWING_POSITION_ORDER, DedupScope, Hook
from core.translation_core.registry import REGISTRY, TaskFacts, check_registry, step_sheet
from core.text_translation_service import TranslationResults
from tests.test_aligned_quality_steps import _Steps

TM_SETTINGS = SimpleNamespace(
    apply_in_sentences=True,
    term_retry_attempts=2,
    term_batch_budget=20,
    auto_save_short_scene=True,
    local_scene_candidates=False,
)

def _dxf(*texts: str, mtext: tuple[str, ...] = ()) -> str:
    body = "".join(f"0\nTEXT\n8\nA\n10\n{i * 10}\n20\n0\n40\n2.5\n1\n{text}\n" for i, text in enumerate(texts))
    body += "".join(f"0\nMTEXT\n8\nA\n10\n0\n20\n{-10 - i * 10}\n40\n2.5\n41\n80\n1\n{text}\n"
                    for i, text in enumerate(mtext))
    return f"0\nSECTION\n2\nENTITIES\n{body}0\nENDSEC\n0\nEOF\n"


class FakeModel:
    """按原文给译文的假翻译器（应用里 api/surfaces/cad.py 那个钩子的样子）；记下每一次请求。"""

    def __init__(self, answers: dict[str, str], *, accepted=(), drafts=(), rejected=(), dropped=(), fail=False):
        self.answers = answers
        self.accepted, self.drafts, self.rejected = set(accepted), set(drafts), set(rejected)
        self.dropped = set(dropped)
        self.fail = fail
        self.calls: list[dict] = []

    def __call__(self, texts, glossary, progress=None, should_stop=None, error_callback=None, request_callback=None,
                 context="", term_session=None, review_contexts=None):
        self.calls.append({"texts": list(texts), "glossary": dict(glossary), "context": context,
                           "term_session": term_session is not None,
                           "review_contexts": dict(sorted((review_contexts or {}).items()))})
        if error_callback is not None and self.dropped:
            error_callback(f"{len(self.dropped)} 条内容未能翻译：HTTP 502")
        if self.fail:
            raise NothingTranslatedError("全部请求失败：HTTP 503")
        answers = self.answers
        if term_session is not None:
            from engines.base_engine import TranslationEngine

            class Engine(TranslationEngine):
                engine_name = "test/mock"

                def translate_batch(self, batch, target_lang, system_prompt, source_lang="zh"):
                    return {t: answers.get(t, t) for t in batch}

            answers = term_session.wrap(Engine()).translate_batch(list(texts), "zh", "", source_lang="fr")
        if progress is not None:
            progress(len(texts), len(texts))
        out = {t: answers.get(t, t) for t in texts if t not in self.rejected and t not in self.dropped}
        return TranslationResults(
            out,
            review_accepted={t: "意思一致" for t in texts if t in self.accepted},
            rejected={t: "数字对不上" for t in texts if t in self.rejected},
            drafts={t: "只差一个词" for t in texts if t in self.drafts},
        )


class LanguageModel:
    """拿不准语种的那一路：译文 + 回报的语种。"""

    def __init__(self, answers: dict[str, tuple[str, str]]):
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, texts, glossary, progress=None, should_stop=None, error_callback=None, context="",
                 term_session=None):
        self.calls.append(list(texts))
        return {t: self.answers[t] for t in texts if t in self.answers}


ANSWERS_FR_ZH = {
    "Mur en béton armé": "加筋混凝土墙",             # 没采用「钢筋混凝土」→ 需复核
    "Poutre 30x60": "梁 30x50",                     # 数字对不上 → 照写、需复核
    "Escalier de secours": "疏散楼梯",                # 复查采用
    "Local technique": "技术用房",                   # 写最后一版
    "Gaine technique": "",                          # 复查没确认
    "Sortie de secours": "安全出口",                  # 接口放弃
    "Plancher haut du niveau": "顶层楼板",
    "passeport n° XY4070256": "护照编号 XB4070256",   # 关键信息对不上
    "Niveau R+1": "R+1 层",
    "Dalle pleine": "实心板",
    "Fondation superficielle": "浅基础",
}
TEXTS_FR = ["Coupe A-A", "Mur en béton armé", "Poutre 30x60", "Escalier de secours", "Local technique",
            "Gaine technique", "Sortie de secours", "Plancher haut du niveau", "passeport n° XY4070256",
            "Niveau R+1", "Dalle pleine", "Cote 12.50", "Fondation superficielle", "Escalier de secours"]


class DrawingFlowEquivalenceTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for patcher in (
            patch.object(tm_manager, "DB_PATH", self.root / "tm.db"),
            patch.object(tm_manager, "BACKUPS_DIR", self.root / "backups"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fresh_tm(self) -> None:
        path = self.root / "tm.db"
        if path.exists():
            path.unlink()
        tm_manager.init_db()
        tm_manager.insert_manual_entry_detailed("béton armé", "钢筋混凝土", "fr-zh")
        tm_manager.insert_manual_entry_detailed("Coupe A-A", "A-A 剖面", "fr-zh")

    def _run(self, model_factory, *, drawing: str, options: CadPipelineOptions, memory: str = "term",
             language=None, steps_reply: str | None = None, profile=None, glossary=None,
             smart: bool = False) -> dict:
        self._fresh_tm()
        model = model_factory()
        lang_model = language() if language is not None else None
        work = self.root / "work"
        if work.exists():
            import shutil

            shutil.rmtree(work)
        work.mkdir()
        source = work / "plan.dxf"
        source.write_text(drawing, encoding="utf-8")
        steps = _Steps(steps_reply) if steps_reply is not None else None
        term_memory = None
        memory_lookup = None
        if memory == "term":
            engine = SimpleNamespace(chat=lambda system, user: "")
            term_memory = DocumentTermMemory(TM_SETTINGS, target_lang=options.target_lang,
                                             lang_pairs=(f"{options.source_lang}-{options.target_lang}",),
                                             smart_mode=smart, engine_provider=lambda: engine, marked_in="cad_review")
        elif memory == "lookup":
            def memory_lookup(texts):
                return {"Coupe A-A": "A-A 剖面", "Cote 12.50": "标高 12.80", "Dalle pleine": None}

        progress: list[tuple] = []
        profile_calls: list[list[str]] = []

        def requester(texts, log, *, neighbor_rows=()):
            profile_calls.append([list(texts), list(neighbor_rows)])
            log("INFO", "已写好图纸说明")
            return profile(texts) if callable(profile) else ""

        pipeline = CadTranslationPipeline(
            converter=None,
            translator=model,
            language_translator=lang_model,
            memory_lookup=memory_lookup,
            term_memory=term_memory,
            quality_steps=steps,
            profile_requester=requester if profile is not None else None,
            progress=lambda p: progress.append((p.stage, p.done, p.total, p.percent, p.message, p.level)),
        )
        error = ""
        result = None
        try:
            result = pipeline.translate_file(source, work / "plan_out.dxf", options=options, glossary=glossary)
        except Exception as exc:  # noqa: BLE001 - the failure itself is compared
            error = f"{type(exc).__name__}: {exc}"
        finished = term_memory.finish() if term_memory is not None else None
        stored = sorted(tm_manager.lookup_batch(sorted(set(TEXTS_FR + list(ANSWERS_FR_ZH))),
                                                f"{options.source_lang}-{options.target_lang}").items())

        def norm(text: str) -> str:
            text = text.replace(str(work), "<work>")
            return re.sub(r"用时 \d+(\.\d+)? 秒", "用时 x 秒", text)

        out: dict = {
            "error": error,
            "progress": norm(json.dumps(progress, ensure_ascii=False)),
            "calls": json.dumps(model.calls, ensure_ascii=False),
            "language_calls": json.dumps(lang_model.calls if lang_model else None, ensure_ascii=False),
            "profile_calls": json.dumps(profile_calls, ensure_ascii=False),
            "memory": json.dumps(finished, ensure_ascii=False, default=str, sort_keys=True),
            "stored_tm": json.dumps(stored, ensure_ascii=False),
            "stored_sentences": json.dumps(steps.stored if steps else None, ensure_ascii=False, sort_keys=True),
            "repair_requests": steps.engine.calls if steps else None,
        }
        if result is not None:
            manifest = json.loads(result.manifest.read_text(encoding="utf-8"))
            report = json.loads(result.report.read_text(encoding="utf-8"))
            for item in (manifest, report):
                item.pop("timings", None)
                item.pop("source_sha256", None)
            out.update(
                output=(work / "plan_out.dxf").read_bytes(),
                manifest=norm(json.dumps(manifest, ensure_ascii=False, sort_keys=True)),
                report=norm(json.dumps(report, ensure_ascii=False, sort_keys=True)),
                summary=norm(result.summary.read_text(encoding="utf-8")),
                result=norm(json.dumps({
                    "stats": result.stats.__dict__, "unresolved": result.unresolved,
                    "term_review": result.term_review, "review_accepted": result.review_accepted,
                    "review_drafts": result.review_drafts, "quality_review": result.quality_review,
                }, ensure_ascii=False, sort_keys=True, default=str)),
            )
        return out

    def assertRuns(self, factory, **kwargs) -> dict:
        """跑一遍；同样的输入再跑一遍结果逐字节相同（假模型是确定性的）。"""
        first = self._run(factory, **kwargs)
        second = self._run(factory, **kwargs)
        self.assertEqual(first.keys(), second.keys())
        for key in first:
            self.assertEqual(first[key], second[key], key)
        return first

    @staticmethod
    def _units(out: dict) -> dict[str, dict]:
        return {u["source"]: u for u in json.loads(out["manifest"])["units"]}

    def test_every_branch_with_memory_session_and_quality_steps(self) -> None:
        repaired = json.dumps({"repaired": "上层楼板"})
        out = self.assertRuns(
            lambda: FakeModel(ANSWERS_FR_ZH, accepted={"Escalier de secours"}, drafts={"Local technique"},
                              rejected={"Gaine technique"}, dropped={"Sortie de secours"}),
            drawing=_dxf(*TEXTS_FR), options=CadPipelineOptions(source_lang="fr", target_lang="zh"),
            steps_reply=repaired, profile=lambda texts: "建筑施工图，楼层平面。",
            glossary={"Niveau R+1": "R+1 楼层", "Poutre 30x60": "梁 30x50"},
        )
        self.assertEqual(out["error"], "")
        units = self._units(out)
        # 场景真的走到了各个分支（防止假模型写错、没走到）
        self.assertEqual(units["Coupe A-A"]["translation"], "A-A 剖面")                      # 记忆库
        self.assertEqual(units["Niveau R+1"]["translation"], "R+1 楼层")                         # 术语表
        self.assertEqual(units["Poutre 30x60"]["status"], "review")
        self.assertEqual(units["Poutre 30x60"]["reason"], "译文中的数字与原文不一致：原文 60，译文 50")
        self.assertNotIn("Poutre 30x60", out["stored_sentences"])
        self.assertEqual(units["Gaine technique"]["reason"], "数字对不上")
        self.assertEqual(units["Sortie de secours"]["reason"], "未获得译文")
        self.assertIn("经复查意思一致", units["Escalier de secours"]["reason"])
        self.assertIn("复查未通过", units["Local technique"]["reason"])
        self.assertEqual(units["Mur en béton armé"]["status"], "review")
        self.assertIn("XY4070256", units["passeport n° XY4070256"]["reason"])
        self.assertIn("Dalle pleine", out["stored_sentences"])
        self.assertIn("建筑施工图", json.loads(out["calls"])[0]["context"])
        self.assertTrue(json.loads(out["calls"])[0]["review_contexts"])

    def test_residual_repair_comes_out_clean_or_not(self) -> None:
        answers = {"安装设备说明": "Instructions d'installation de 设备", "配电箱": "Coffret électrique",
                   "消防水泵房": "Local des pompes incendie"}
        drawing = _dxf("安装设备说明", "配电箱", "消防水泵房", "配电箱")
        options = CadPipelineOptions(source_lang="zh", target_lang="fr")
        good = self.assertRuns(lambda: FakeModel(answers), drawing=drawing, options=options,
                               steps_reply=json.dumps({"repaired": "Instructions d'installation de l'équipement"}))
        self.assertTrue(good["repair_requests"])
        self.assertTrue(self._units(good)["安装设备说明"]["translation"].endswith("l'équipement"))
        self.assertIn("配电箱", good["stored_sentences"])
        bad = self.assertRuns(lambda: FakeModel(answers), drawing=drawing, options=options,
                              steps_reply=json.dumps({"repaired": "还是中文"}))
        self.assertEqual(self._units(bad)["安装设备说明"]["status"], "review")
        self.assertNotIn("安装设备说明", bad["stored_sentences"])

    def test_memory_lookup_without_a_session(self) -> None:
        out = self.assertRuns(lambda: FakeModel(ANSWERS_FR_ZH), drawing=_dxf(*TEXTS_FR),
                              options=CadPipelineOptions(source_lang="fr", target_lang="zh"), memory="lookup",
                              steps_reply="")
        units = self._units(out)
        self.assertEqual(units["Coupe A-A"]["translation"], "A-A 剖面")
        self.assertNotEqual(units["Cote 12.50"]["translation"], "标高 12.80")  # 记忆库数字对不上，不用

    def test_key_info_without_a_memory_session(self) -> None:
        out = self.assertRuns(lambda: FakeModel(ANSWERS_FR_ZH), drawing=_dxf(*TEXTS_FR),
                              options=CadPipelineOptions(source_lang="fr", target_lang="zh"), memory="none")
        self.assertEqual(self._units(out)["passeport n° XY4070256"]["status"], "review")

    def test_uncertain_language_route(self) -> None:
        out = self.assertRuns(
            lambda: FakeModel({"PLAN DE MASSE": "SITE PLAN"}),
            language=lambda: LanguageModel({"SCALE 1:100": ("SCALE 1:100", "en"), "Section B": ("SECTION B", "fr"),
                                            "Vue en plan": ("Plan view 3", "fr")}),
            drawing=_dxf("PLAN DE MASSE", "SCALE 1:100", "Section B", "Vue en plan", "Coupe C", "The steel door"),
            options=CadPipelineOptions(source_lang="auto", target_lang="en"), memory="none",
        )
        self.assertNotEqual(out["language_calls"], "null")
        self.assertIn("已是目标语言", out["progress"])

    def test_french_typography_bilingual_and_mtext(self) -> None:
        answers = {"设备基坑": "Fosse d'équipement ?", "说明：": "Remarque:", "注意!": "Attention!",
                   "钢筋混凝土墙": "Mur en béton armé", "第一行\\P第二行": "Ligne une\\PLigne deux"}
        for mode in ("translation_only", "source_first"):
            out = self.assertRuns(
                lambda: FakeModel(answers),
                drawing=_dxf("设备基坑", "说明：", "注意!", mtext=("钢筋混凝土墙", "第一行\\P第二行")),
                options=CadPipelineOptions(source_lang="zh", target_lang="fr", display_mode=mode), memory="none",
            )
            self.assertEqual(out["error"], "")

    def test_every_request_fails(self) -> None:
        # 有记忆库给的译文：照样出图，其余未获得译文
        out = self.assertRuns(lambda: FakeModel(ANSWERS_FR_ZH, fail=True), drawing=_dxf(*TEXTS_FR),
                              options=CadPipelineOptions(source_lang="fr", target_lang="zh"))
        self.assertEqual(out["error"], "")
        self.assertEqual(self._units(out)["Dalle pleine"]["reason"], "未获得译文")
        # 一条都没有：整张图失败
        out = self.assertRuns(lambda: FakeModel(ANSWERS_FR_ZH, fail=True), drawing=_dxf("Dalle pleine"),
                              options=CadPipelineOptions(source_lang="fr", target_lang="zh"), memory="none")
        self.assertIn("NothingTranslatedError", out["error"])

    def test_nothing_to_send(self) -> None:
        out = self.assertRuns(lambda: FakeModel({}), drawing=_dxf("Coupe A-A", "12.50"),
                              options=CadPipelineOptions(source_lang="fr", target_lang="zh"))
        self.assertEqual(json.loads(out["calls"]), [])
        self.assertIn("无需调用模型", out["progress"])

    def test_flagged_short_words_are_not_saved_as_scene_entries(self) -> None:
        """「自动识别场景」下夹着原文、少了括号的短词都标了需复核，不能存成场景词条。"""
        answers = {"（甲）": "(A", "图乙": "Fig. 乙", "详图": "Détail"}
        body = "".join(f"0\nTEXT\n1\n{text}\n" for text in answers)
        out = self._run(
            lambda: FakeModel(answers), drawing=f"0\nSECTION\n2\nENTITIES\n{body}0\nENDSEC\n0\nEOF\n",
            options=CadPipelineOptions(source_lang="zh", target_lang="fr"), steps_reply="",
            profile=lambda texts: "建筑施工图说明", smart=True,
        )
        self.assertEqual(out["error"], "")
        with tm_manager._get_conn() as conn:
            notes = {row[0] for row in conn.execute("SELECT source_text FROM tm_entries WHERE note != ''")}
        self.assertEqual(notes, {"详图"})
        self.assertIn("Fig. 乙", out["manifest"])  # 译文照旧写出


def _drawing_rules():
    return [rule for rule in REGISTRY if rule.scope is DedupScope.DRAWING]


def test_drawing_rules_are_registered_in_drawing_order() -> None:
    assert check_registry() == []
    rules = _drawing_rules()
    assert [rule.id for rule in rules] == [
        "R1.16", "R3.2", "R5.9", "R5.6", "R6.2", "R6.10", "R6.14", "Q7", "R5.12", "R5.11", "R5.17", "R9.3", "R9.1",
    ]
    assert all(rule.position in DRAWING_POSITION_ORDER for rule in rules)
    # 图纸的规则只按走法挑，不写文件类型（例外清单不因为 CAD 变长）
    assert not any(rule.when.formats for rule in rules)
    assert {rule.hook for rule in rules} == {Hook.SELECT, Hook.CONTEXT, Hook.CHECK, Hook.FIX, Hook.MEMORY}


def test_drawing_step_sheet(monkeypatch) -> None:
    facts = TaskFacts(target_lang="fr", source_lang="zh", mode="translation_only", smart=False, fmt="cad")
    monkeypatch.delenv("TRANSLATOR_SWITCH_CAD_TARGET_LANGUAGE_CHECK", raising=False)
    monkeypatch.delenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", raising=False)
    assert step_sheet(facts, scope=DedupScope.DRAWING).ids() == [
        "R3.2", "R5.9", "R5.6", "R6.2", "R6.10", "R6.14", "Q7", "R5.12", "R5.11", "R5.17", "R9.3", "R9.1"]
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_TARGET_LANGUAGE_CHECK", "0")
    assert step_sheet(facts, scope=DedupScope.DRAWING).ids() == [
        "R3.2", "R5.9", "R5.6", "R6.2", "R6.14", "Q7", "R5.12", "R5.11", "R5.17", "R9.3", "R9.1"]
    bilingual = TaskFacts(target_lang="fr", source_lang="zh", mode="source_first", smart=False, fmt="cad")
    monkeypatch.delenv("TRANSLATOR_SWITCH_CAD_TARGET_LANGUAGE_CHECK", raising=False)
    assert step_sheet(bilingual, scope=DedupScope.DRAWING).ids() == [
        "R1.16", "R3.2", "R5.9", "R5.6", "R6.2", "R6.10", "R6.14", "Q7", "R5.12", "R5.11", "R5.17", "R9.3", "R9.1"]
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "0")
    assert step_sheet(bilingual, scope=DedupScope.DRAWING).ids() == [
        "R3.2", "R5.9", "R5.6", "R6.2", "R6.10", "R6.14", "Q7", "R5.12", "R5.11", "R5.17", "R9.3", "R9.1"]


if __name__ == "__main__":
    unittest.main()
