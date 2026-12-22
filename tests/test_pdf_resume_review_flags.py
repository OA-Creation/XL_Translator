"""PDF 原位替换续译：「写最后一版」「复查后采用」的标记和原因，要和一次跑完时一样。"""

from __future__ import annotations

import json

from core import engine_dispatcher
from core.formats.pdf.pdf_image_translation import _with_stop
from core.formats.pdf.pdf_vector.classify import page_format
from core.text_translation_service import TextTranslationService, TranslationResults
from core.translation_core import resume_ledger
from core.translation_core.page_flow import PageCoreFlow
from core.translation_core.page_job import PageJob
from engines.base_engine import TranslationEngine
from settings import AppSettings
from tests.app_data_isolation import IsolatedAppDataTestCase

SLAB, STEEL, BEAM = "Concrete slab", "Steel reinforcement", "Foundation beam"
ANSWERS = {SLAB: "混凝土楼板", STEEL: "钢筋", BEAM: "基础梁"}
KINDS = ("drafts", "review_accepted")
#: 有标记的句子排在后一页：中断可以落在它之前或之后。
PAGES = [{SLAB: None}, {STEEL: "drafts", BEAM: "review_accepted"}]


class Stop(Exception):
    pass


def translate_page(number, texts, translate, writer=None, replay=None):
    rows = [{"id": f"{number}-{i}", "source_text": t, "model_input": t, "decision": "translate", "origin": "native"}
            for i, t in enumerate(texts)]
    PageCoreFlow().translate(PageJob(
        rows=rows, to_model=list(rows), translate=translate, profile_fn=None, source_lang="en", target_lang="zh",
        resume_writer=writer, resume_replay=replay, resume_file="sample.pdf", memory_location=f"sample 第 {number + 1} 页",
        fmt=page_format("en", "zh"),
    ))
    # 没标记的行续译后来源记成 resume，和 model_translation 一样都不提示用户。
    return [(r["source_text"], r["decision"], r["decision_reason"].replace("resume", "model_translation"),
             r.get("review_note"), r.get("translation")) for r in rows]


class TestResumeKeepsReviewFlags(IsolatedAppDataTestCase):
    def run_task(self, name, pages, previous=None, *, stop_at=None, takes_resend=False):
        """跑一遍任务，``pages`` 每页是 {原文: 标记}；从第 ``stop_at`` 页起的请求都被取消。

        返回 (进度文件, 每行的结果, 问过模型的 (页, 原文))。"""
        self.runs = getattr(self, "runs", 0) + 1
        path = self.app_data_dir / f"{self.runs}-{name}.jsonl"  # 记录是追加写的，每次任务一份新的
        writer = resume_ledger.LedgerWriter(path)
        replay = resume_ledger.load([previous]) if previous else None
        asked, marks = [], []
        for number, page in enumerate(pages):

            def translate(batch, prompt, number=number, page=page, **extra):
                if stop_at is not None and number >= stop_at:
                    raise Stop("任务已停止")
                asked.extend((number, text) for text in batch)
                return TranslationResults(
                    {t: ANSWERS[t] for t in batch},
                    **{kind: {t: f"{kind} {t}" for t in batch if page[t] == kind} for kind in KINDS},
                )

            if takes_resend:
                translate.resends_unchanged = True
            marks += translate_page(number, page, translate, writer, replay)
        return path, marks, asked

    def check(self, pages, *stops, **options):
        """按 ``stops`` 连续中断几次，再续译到底，结果要和一次跑完一样。返回最后一次问过的句子。"""
        _, whole, _ = self.run_task("whole", pages, **options)
        previous = None
        for i, stop_at in enumerate(stops):
            previous, _, _ = self.run_task(f"run{i}", pages, previous, stop_at=stop_at, **options)
        _, resumed, asked = self.run_task("last", pages, previous, **options)
        self.assertEqual(resumed, whole)
        return asked

    def test_flags_are_present_in_one_run(self):
        _, marks, _ = self.run_task("whole", PAGES)
        self.assertEqual([m[1:4] for m in marks], [
            ("write", "model_translation", None),
            ("write", "model_review_draft", f"drafts {STEEL}"),
            ("write", "model_review_accepted", f"review_accepted {BEAM}"),
        ])

    def test_interrupted_before_or_after_flagged_page(self):
        for takes_resend in (False, True):
            for stop_at in (0, 1, None):
                with self.subTest(takes_resend=takes_resend, stop_at=stop_at):
                    asked = self.check(PAGES, stop_at, takes_resend=takes_resend)
                    # 没标记的不再付费；有标记的重新问，标记由这次的复查给出。
                    self.assertEqual((0, SLAB) in asked, stop_at == 0)
                    self.assertEqual({t for n, t in asked if n == 1}, {STEEL, BEAM})

    def test_interrupted_twice_or_cancelled_while_resuming(self):
        for stops in ((None, None), (1, None), (None, 1), (1, 1), (0, 1)):
            with self.subTest(stops=stops):
                self.check(PAGES, *stops)

    def test_same_sentence_flagged_on_only_one_page(self):
        """同一句在一页没标记、在另一页有标记：两页续译后各和一次跑完时一样。"""
        for kind in KINDS:
            for pages in ([{SLAB: None}, {SLAB: kind}], [{SLAB: kind}, {SLAB: None}],
                          [{SLAB: None}, {SLAB: kind}, {SLAB: None}]):
                for stops in ((None,), (None, None), (None, 1), (len(pages) - 1, 1), (None, 0)):
                    if len(pages) == 2 and stops[0] == 1 and pages[0][SLAB] is None:
                        continue  # 有标记的那页还没问过，见 test_repeat_not_reached_yet_reuses_clean_answer
                    with self.subTest(kind=kind, pages=pages, stops=stops):
                        self.check(pages, *stops)

    def test_only_flagged_sentences_are_asked_again(self):
        """重复 5 页的普通句子和只有一页带标记的句子：续译只重新问后者。"""
        pages = [{SLAB: None, STEEL: "drafts" if n == 2 else None} for n in range(5)]
        asked = self.check(pages, None)
        self.assertEqual(asked, [(n, STEEL) for n in range(5)])

    def test_repeat_not_reached_yet_reuses_clean_answer(self):
        """上次停下时后一页还没问过：同一句直接用前一页检查通过的定稿，不重新问。"""
        pages = [{SLAB: None}, {SLAB: None}, {SLAB: None}]
        self.assertEqual(self.check(pages, 1), [])

    def test_flagged_sentences_are_not_counted_as_done(self):
        path, _, _ = self.run_task("whole", [{SLAB: None, STEEL: None}, {SLAB: "drafts", STEEL: None}])
        self.assertEqual(resume_ledger.file_progress(path), {"sample.pdf": (2, 1)})

    def test_old_ledger_without_flags_still_resumes(self):
        """旧版进度文件没有标记信息：照常续译，不重新问。"""
        old = self.app_data_dir / "old.jsonl"
        probe, _, _ = self.run_task("probe", [{SLAB: None}])
        (fp,) = resume_ledger.load([probe]).finals
        writer = resume_ledger.LedgerWriter(old)
        writer.finals(fp, {SLAB: ANSWERS[SLAB]})
        writer.answer(fp, STEEL, ANSWERS[STEEL])
        writer.answer(fp, BEAM, ANSWERS[BEAM])
        _, marks, asked = self.run_task("resumed", PAGES, old)
        self.assertEqual(asked, [])
        self.assertEqual([m[4] for m in marks], list(ANSWERS.values()))


LONG_SOURCE = "Concrete slab thickness and reinforcement spacing shall follow the structural drawings"
SHORT_ANSWER = "楼板"


class _ShortThenReviewed(TranslationEngine):
    """译文明显偏短（长度异常）；复查一律判意思一致。``on_translate`` 在交回译文时调用。"""

    def __init__(self, on_translate=lambda: None):
        self.translated = self.reviews = 0
        self.on_translate = on_translate

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.translated += 1
        self.on_translate()
        return {t: SHORT_ANSWER for t in texts}

    def chat(self, system, user):
        self.reviews += 1
        items = json.loads(user)["items"]
        return json.dumps({"results": [{"id": i["id"], "verdict": "equivalent", "reason": "意思一致"} for i in items]})


class TestStoppedBeforeReview(IsolatedAppDataTestCase):
    def run_once(self, name, previous=None, *, stop=False):
        stopped = []
        engine = _ShortThenReviewed(lambda: stopped.append(1) if stop else None)
        service = TextTranslationService(AppSettings(), surface_key="pdf", rate_surface="pdf_text",
                                         target_lang="zh", source_lang="en")
        service.engine = lambda: engine
        service.strong_retry = lambda: None

        def translate(texts, prompt, should_stop=None, extra_check=None):
            return service.translate(texts, prompt=prompt, should_stop=should_stop, extra_check=extra_check)

        path = self.app_data_dir / f"{name}.jsonl"
        marks = translate_page(0, [LONG_SOURCE], _with_stop(translate, lambda: bool(stopped)),
                               resume_ledger.LedgerWriter(path),
                               resume_ledger.load([previous]) if previous else None)
        return path, marks, engine

    def test_unreviewed_length_anomaly_is_reviewed_on_resume(self):
        self.assertTrue(engine_dispatcher.length_anomaly(LONG_SOURCE, SHORT_ANSWER))
        _, whole, engine = self.run_once("whole")
        self.assertEqual((whole[0][2], engine.reviews), ("model_review_accepted", 1))

        first, stopped, engine = self.run_once("first", stop=True)
        # 停止后这句照样带着译文交回，只是没复查过。
        self.assertEqual((stopped[0][4], stopped[0][2], engine.reviews), (SHORT_ANSWER, "model_translation", 0))
        self.assertFalse(resume_ledger.load([first]).finals)

        _, resumed, engine = self.run_once("second", first)
        self.assertEqual(resumed, whole)
