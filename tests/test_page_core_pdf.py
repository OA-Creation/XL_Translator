"""工作包 5.4：PDF 原位替换每一页的翻译由统一核心「每页去重」的走法驱动。

接入时（5.4）假模型下新旧两条流程每一行的去留和译文、页面摘要、送给模型的请求、记忆库里存下的东西、
写出的 PDF 都逐字节相同；旧流程在 5.6 删掉了，这里留下各个场景，钉住每个分支都还走得到：
记忆库整段命中、「始终采用」的词条没采用、模型原样还回（再问一次）、括号注原文、没拿到译文、复查没确认、
复查采用、写最后一版、数字和比较符号对不上、译文夹着原文、文档说明、相邻文字、法文排印、请求失败。
"""

from __future__ import annotations

import copy
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import fitz

from core import tm_manager
from core.term_session import DocumentTermMemory
from core.text_translation_service import TranslationResults
from core.translation_core.hooks import PAGE_POSITION_ORDER, DedupScope, Hook
from core.translation_core.registry import REGISTRY, TaskFacts, check_registry, step_sheet
from tests._pdf_id_norm import strip_pdf_id

TM_SETTINGS = SimpleNamespace(
    apply_in_sentences=True,
    term_retry_attempts=2,
    term_batch_budget=20,
    auto_save_short_scene=True,
    local_scene_candidates=False,
)


def _row(i: int, text: str, *, origin: str = "native", **extra) -> dict:
    x = 40 + (i % 3) * 180
    y = 40 + (i // 3) * 30
    return {"id": i, "source_text": text, "origin": origin, "bbox_px": [x, y, x + 160, y + 20],
            "display_rotation": 0, "ocr_score": extra.pop("ocr_score", None), **extra}


class FakeModel:
    """按原文给译文的假模型；记下每一次请求。``mode`` 决定复查结果怎么交回。"""

    def __init__(self, answers: dict[str, str], *, accepted=(), drafts=(), rejected=(), fail=False, again=None,
                 rich=True) -> None:
        self.answers = answers
        self.accepted, self.drafts, self.rejected = set(accepted), set(drafts), set(rejected)
        self.fail = fail
        self.again = dict(again or {})
        self.calls: list[tuple] = []
        self.rich = rich

    def __call__(self, texts, prompt, should_stop=None, term_session=None, request_callback=None,
                 error_callback=None, resend_unchanged=None, stats=None, source_lang=None, extra_check=None):
        checks = {t: extra_check(t, self.answers.get(t, t)) for t in texts} if extra_check else {}
        self.calls.append((list(texts), prompt, term_session is not None, source_lang, checks,
                           resend_unchanged is not None))
        if self.fail:
            raise RuntimeError("HTTP 503 upstream busy")
        answers = self.answers
        if term_session is not None:
            # 记忆库词条：经会话包过的引擎问一遍（和应用里 term_session.wrap 一样附词条、核对、落账）。
            from engines.base_engine import TranslationEngine

            class Engine(TranslationEngine):
                engine_name = "test/mock"

                def translate_batch(self, batch, target_lang, system_prompt, source_lang="zh"):
                    return {t: answers.get(t, t) for t in batch}

            answers = term_session.wrap(Engine()).translate_batch(list(texts), "zh", prompt, source_lang="fr")
        out = {}
        for t in texts:
            if t in self.rejected:
                continue
            value = answers.get(t, t)
            if resend_unchanged is not None and value == t and resend_unchanged(t, value):
                value = self.again.get(t, value)
            out[t] = value
        return TranslationResults(
            out,
            review_accepted={t: "意思一致" for t in texts if t in self.accepted},
            rejected={t: "数字对不上" for t in texts if t in self.rejected},
            drafts={t: "只差一个词" for t in texts if t in self.drafts},
        )


class PlainModel(FakeModel):
    """不收 resend_unchanged / extra_check / source_lang 的翻译钩子（第三方接口那种）：走再问一次的老路。"""

    def __call__(self, texts, prompt, term_session=None):  # type: ignore[override]
        return super().__call__(texts, prompt, term_session=term_session)


ANSWERS_FR_ZH = {
    "Coupe A-A": "A-A 剖面",
    "Mur en béton armé": "加筋混凝土墙",          # 没采用「钢筋混凝土」→ 列复核
    "Fondation superficielle": "浅基础",
    "Poutre 30x60": "梁 30x50",                  # 数字对不上
    "Hauteur ≥ 2,50 m": "高度 2,50 m",            # 比较符号对不上
    "SOCIETE GENERALE": "SOCIETE GENERALE",      # 原样还回 → 再问一次仍原样 → 保留原文
    "MARIANNE LOUISE": "玛丽安娜·路易丝(MARIANNE LOUISE)",  # 括号注原文 → 保留原文
    "Plancher haut": "Plancher 上部",             # 夹着原文 → 复核（中文目标：有汉字算过）
    "Escalier de secours": "疏散楼梯",              # 复查采用
    "Local technique": "技术用房",                 # 写最后一版
    "Gaine technique": "",                        # 复查没确认（不在结果里）
    "Sortie": "出口",
    "Niveau R+1": "R+1 层",
    "Dalle pleine": "实心板",
}


class PageFlowEquivalenceTests(unittest.TestCase):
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
        for name in ("tm.db",):
            path = self.root / name
            if path.exists():
                path.unlink()
        tm_manager.init_db()
        tm_manager.insert_manual_entry_detailed("béton armé", "钢筋混凝土", "fr-zh")
        tm_manager.insert_manual_entry_detailed("Coupe A-A", "A-A 剖面", "fr-zh")

    def _rows(self) -> list[dict]:
        texts = list(ANSWERS_FR_ZH) + ["COUPE A-A", "  Sortie ", "12.50", "HA12", "Coupe  A-A"]
        rows = [_row(i, t) for i, t in enumerate(texts)]
        # OCR 读出来的：学到的短词不存进记忆库
        rows.append(_row(len(rows), "Dalle pleine", origin="ocr", ocr_score=0.95))
        return rows

    def _run(self, model_factory, *, memory=True, profile=None, target_lang="zh", source_lang="fr",
             rows=None):
        from core.formats.pdf.pdf_vector.classify import classify_and_translate

        self._fresh_tm()
        model = model_factory()
        engine = SimpleNamespace(chat=lambda system, user: "")
        mem = None
        if memory:
            mem = DocumentTermMemory(TM_SETTINGS, target_lang=target_lang, lang_pairs=(), smart_mode=False,
                                     engine_provider=lambda: engine, marked_in="pdf_pages")
        rows = copy.deepcopy(rows if rows is not None else self._rows())
        logs: list[tuple[str, str]] = []
        summary = classify_and_translate(
            rows, translate=model, profile=profile, source_lang=source_lang, memory=mem,
            memory_file=self.root / "plan.pdf", memory_location="plan.pdf 第 1 页",
            log=lambda level, message: logs.append((level, message)), target_lang=target_lang,
        )
        stored = sorted(tuple(r) for r in tm_manager.lookup_batch(
            [r["source_text"] for r in rows], f"{source_lang}-{target_lang}").items())
        finished = mem.finish() if mem is not None else None
        return {
            "rows": json.dumps(rows, ensure_ascii=False),
            "summary": json.dumps(summary, ensure_ascii=False),
            "calls": json.dumps(model.calls, ensure_ascii=False, default=str),
            "logs": logs,
            "stored": stored,
            "memory": json.dumps(finished, ensure_ascii=False, default=str, sort_keys=True),
        }

    def assertRuns(self, factory, **kwargs) -> dict:
        """跑一遍；同样的输入再跑一遍结果逐字节相同（假模型是确定性的）。"""
        first = self._run(factory, **kwargs)
        second = self._run(factory, **kwargs)
        for key in first:
            self.assertEqual(first[key], second[key], key)
        return first

    def test_every_branch_with_the_apps_translate_hook(self) -> None:
        out = self.assertRuns(lambda: FakeModel(
            ANSWERS_FR_ZH, accepted={"Escalier de secours"}, drafts={"Local technique"}, rejected={"Gaine technique"},
            again={"SOCIETE GENERALE": "SOCIETE GENERALE"},
        ))
        rows = {r["source_text"]: r for r in json.loads(out["rows"])}
        # 场景真的走到了各个分支（防止假模型写错、没走到）
        self.assertEqual(rows["Coupe A-A"]["translation_source"], "memory")
        self.assertEqual(rows["Poutre 30x60"]["decision_reason"], "numeric_mismatch")
        self.assertEqual(rows["Hauteur ≥ 2,50 m"]["decision_reason"], "operator_mismatch")
        self.assertEqual(rows["SOCIETE GENERALE"]["decision_reason"], "retained_by_model")
        self.assertEqual(rows["MARIANNE LOUISE"]["decision_reason"], "retained_by_model")
        self.assertEqual(rows["Escalier de secours"]["decision_reason"], "model_review_accepted")
        self.assertEqual(rows["Local technique"]["decision_reason"], "model_review_draft")
        self.assertEqual(rows["Gaine technique"]["decision_reason"], "check_failed")
        self.assertIn("term_review", rows["Mur en béton armé"])

    def test_the_old_retry_path_for_a_plain_translate_hook(self) -> None:
        out = self.assertRuns(lambda: PlainModel(ANSWERS_FR_ZH, again={"SOCIETE GENERALE": "兴业银行"}))
        self.assertGreater(json.loads(out["summary"])["retried_unchanged"], 0)

    def test_document_profile_and_no_memory(self) -> None:
        self.assertRuns(lambda: FakeModel(ANSWERS_FR_ZH), memory=False,
                        profile=lambda texts: "建筑施工图，楼层平面。")

    def test_a_failing_profile_and_a_failing_request(self) -> None:
        def broken(_texts):
            raise RuntimeError("HTTP 500")

        out = self.assertRuns(lambda: FakeModel(ANSWERS_FR_ZH, fail=True), profile=broken)
        rows = json.loads(out["rows"])
        self.assertTrue(any(r["decision_reason"] == "model_missing" for r in rows))
        self.assertTrue(json.loads(out["summary"])["errors"])

    def test_french_typography(self) -> None:
        answers = {"设备基坑": "Fosse d'équipement ?", "说明：": "Remarque:", "注意!": "Attention!",
                   "钢筋 HRB400": "Armature HRB400"}
        rows = [_row(i, t) for i, t in enumerate(answers)]
        out = self.assertRuns(lambda: FakeModel(answers), rows=rows, source_lang="zh", target_lang="fr")
        self.assertIn("\u00a0?", out["rows"])

    def test_nothing_to_send_and_no_translate_hook(self) -> None:
        self.assertRuns(lambda: FakeModel({}), rows=[_row(0, "12.50"), _row(1, "HA12")])
        from core.formats.pdf.pdf_vector.classify import classify_and_translate

        rows = self._rows()
        classify_and_translate(rows, translate=None, source_lang="fr", target_lang="zh")
        self.assertTrue(any(r["decision_reason"] == "model_missing" for r in rows))


class PageFlowWholePageTests(unittest.TestCase):
    """整页走一遍（读字、翻译、擦字、写回、自检）：同样的输入两遍写出的 PDF 和逐行记录逐字节相同，译文写进去了。"""

    def _page(self, path: Path) -> None:
        doc = fitz.open()
        page = doc.new_page(width=842, height=595)
        lines = ["COUPE A-A", "Mur en béton armé", "Poutre 30x60", "Hauteur ≥ 2,50 m", "SOCIETE GENERALE",
                 "Escalier de secours", "Local technique", "Niveau R+1", "HA12", "12.50"]
        for i, text in enumerate(lines):
            page.insert_text((60 + (i % 2) * 380, 80 + (i // 2) * 60), text, fontsize=14, fontname="helv")
        page.draw_rect(fitz.Rect(40, 40, 800, 560), color=(0, 0, 0))
        doc.save(path, deflate=True, no_new_id=True)

    def _run(self, name: str, root: Path) -> tuple[bytes, str]:
        from core.formats.pdf.pdf_vector import translate_page_inplace

        model = FakeModel(ANSWERS_FR_ZH | {"COUPE A-A": "A-A 剖面"}, accepted={"Escalier de secours"},
                          drafts={"Local technique"})
        work = root / name
        res = translate_page_inplace(root / "source.pdf", 0, work, translate=model, source_lang="fr",
                                     target_lang="zh")
        self.assertTrue(res.ok, res.error)
        manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
        manifest.get("summary", {}).pop("seconds", None)
        text = json.dumps({"rows": manifest["rows"], "summary": manifest["summary"], "calls": model.calls},
                          ensure_ascii=False, default=str)
        # 文件标识（/ID）每次保存随机生成，不算内容
        pdf = strip_pdf_id(Path(res.output_pdf).read_bytes())
        return pdf, re.sub(r"/(first|second)/", "/", text)

    def test_whole_page_output_is_identical(self) -> None:
        from core.formats.pdf.pdf_vector.fonts import find_cjk_font

        if not find_cjk_font():
            self.skipTest("no CJK font on this machine: in place cannot write Chinese")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._page(root / "source.pdf")
            first_pdf, first_rows = self._run("first", root)
            second_pdf, second_rows = self._run("second", root)
            self.assertEqual(first_rows, second_rows)
            self.assertEqual(first_pdf, second_pdf)
            self.assertIn("剖面", first_rows)
            with fitz.open(stream=first_pdf, filetype="pdf") as doc:
                self.assertIn("剖面", doc[0].get_text())


def _page_rules():
    return [rule for rule in REGISTRY if rule.scope is DedupScope.PAGE]


def test_page_rules_are_registered_in_page_order() -> None:
    assert check_registry() == []
    rules = _page_rules()
    assert [rule.id for rule in rules] == ["P4.1", "P3.1", "R3.2P", "R7.1", "R5.8", "R5.9", "R5.11", "R6.13", "Q7", "R5.12", "R9.5"]
    assert all(rule.position in PAGE_POSITION_ORDER for rule in rules)
    # 每页的规则只按走法挑，不写文件类型（例外清单不因为 PDF 变长）
    assert not any(rule.when.formats for rule in rules)
    assert {rule.hook for rule in rules} == {Hook.PROMPT, Hook.CONTEXT, Hook.CHECK, Hook.FIX, Hook.MEMORY}


def test_page_step_sheet_has_typography_only_for_languages_with_a_pack() -> None:
    facts = TaskFacts(target_lang="fr", source_lang="zh", mode="", smart=False)
    assert "Q7" in step_sheet(facts, scope=DedupScope.PAGE).ids()
    assert "Q7" not in step_sheet(TaskFacts("th", "zh", "", False), scope=DedupScope.PAGE).ids()


if __name__ == "__main__":
    unittest.main()
