"""PDF 原位替换续译：「写最后一版」「复查后采用」的标记和原因，要和一次跑完时一样。"""

from __future__ import annotations

from core.formats.pdf.pdf_vector.classify import page_format
from core.text_translation_service import TranslationResults
from core.translation_core import resume_ledger
from core.translation_core.page_flow import PageCoreFlow
from core.translation_core.page_job import PageJob
from tests.app_data_isolation import IsolatedAppDataTestCase

ANSWERS = {"Concrete slab": "混凝土楼板", "Steel reinforcement": "钢筋", "Foundation beam": "基础梁"}
DRAFTS = {"Steel reinforcement": "复查意见：术语不对"}
ACCEPTED = {"Foundation beam": "意思一致"}
ONE_PAGE = [list(ANSWERS)]
#: 有标记的句子排在后一页：中断可以落在它之前或之后。
TWO_PAGES = [["Concrete slab"], ["Steel reinforcement", "Foundation beam"]]


class Stop(Exception):
    pass


class TestResumeKeepsReviewFlags(IsolatedAppDataTestCase):
    def run_task(self, name, pages, previous=None, *, stop_at=None, takes_resend=False):
        """跑一遍任务；``stop_at`` 是第几页的请求被取消（页码从 0 起）。返回 (标记, 问过模型的句子)。"""
        path = self.app_data_dir / f"{name}.jsonl"
        writer = resume_ledger.LedgerWriter(path)
        replay = resume_ledger.load([previous]) if previous else None
        asked: list[str] = []
        marks = []
        for number, texts in enumerate(pages):

            def translate(batch, prompt, number=number, **extra):
                if number == stop_at:
                    raise Stop("任务已停止")
                asked.extend(batch)
                return TranslationResults(
                    {t: ANSWERS[t] for t in batch},
                    drafts={t: DRAFTS[t] for t in batch if t in DRAFTS},
                    review_accepted={t: ACCEPTED[t] for t in batch if t in ACCEPTED},
                )

            if takes_resend:
                translate.resends_unchanged = True
            rows = [{"id": f"{number}-{i}", "source_text": t, "model_input": t, "decision": "translate",
                     "origin": "native"} for i, t in enumerate(texts)]
            PageCoreFlow().translate(PageJob(
                rows=rows, to_model=list(rows), translate=translate, profile_fn=None, source_lang="en",
                target_lang="zh", resume_writer=writer, resume_replay=replay, resume_file="sample.pdf",
                fmt=page_format("en", "zh"),
            ))
            marks += [(r["source_text"], r["decision"], r["decision_reason"], r.get("review_note"),
                       r.get("translation")) for r in rows]
        return path, marks, asked

    def flags(self, marks):
        # 没标记的行续译后来源记成 resume / model_translation，两者都不提示用户。
        return [(s, d, "model_translation" if why == "resume" else why, note, t) for s, d, why, note, t in marks]

    def check(self, pages, *stops, takes_resend=False):
        _, whole, _ = self.run_task("whole", pages, takes_resend=takes_resend)
        previous = None
        for i, stop_at in enumerate(stops):
            previous, _, _ = self.run_task(f"run{i}", pages, previous, stop_at=stop_at, takes_resend=takes_resend)
        _, resumed, asked = self.run_task("last", pages, previous, takes_resend=takes_resend)
        self.assertEqual(self.flags(resumed), self.flags(whole))
        return asked

    def test_flags_are_present_in_one_run(self):
        _, marks, _ = self.run_task("whole", ONE_PAGE)
        self.assertEqual(
            {(s, why, note) for s, _d, why, note, _t in marks if note},
            {("Steel reinforcement", "model_review_draft", "复查意见：术语不对"),
             ("Foundation beam", "model_review_accepted", "意思一致")},
        )

    def test_interrupted_after_flagged_sentences(self):
        for takes_resend in (False, True):
            with self.subTest(takes_resend=takes_resend):
                asked = self.check(ONE_PAGE, None, takes_resend=takes_resend)
                # 没标记的照旧不再付费；有标记的重新问，标记由这次的复查给出。
                self.assertEqual(sorted(asked), ["Foundation beam", "Steel reinforcement"])

    def test_interrupted_before_flagged_sentences(self):
        self.check(TWO_PAGES, 1)

    def test_interrupted_twice(self):
        self.check(TWO_PAGES, None, None)
        self.check(TWO_PAGES, 1, None)

    def test_cancelled_while_resuming(self):
        self.check(TWO_PAGES, None, 1)

    def test_flagged_on_one_page_clean_on_a_later_one(self):
        """同一句前一页标了、后一页没标：后一页的回答不能在续译时顶到前一页上。"""
        def run(name, previous=None):
            path = self.app_data_dir / f"{name}.jsonl"
            writer = resume_ledger.LedgerWriter(path)
            replay = resume_ledger.load([previous]) if previous else None
            marks = []
            for number in (0, 1):

                def translate(batch, prompt, number=number, **extra):
                    return TranslationResults(
                        {t: ANSWERS[t] for t in batch}, drafts={t: "不对" for t in batch} if number == 0 else {}
                    )

                rows = [{"id": str(number), "source_text": "Concrete slab", "model_input": "Concrete slab",
                         "decision": "translate", "origin": "native"}]
                PageCoreFlow().translate(PageJob(
                    rows=rows, to_model=list(rows), translate=translate, profile_fn=None, source_lang="en",
                    target_lang="zh", resume_writer=writer, resume_replay=replay, resume_file="sample.pdf",
                    fmt=page_format("en", "zh"),
                ))
                marks.append(rows[0]["decision_reason"])
            return path, marks

        first, whole = run("first")
        _, resumed = run("second", first)
        self.assertEqual(resumed, whole)

    def test_old_ledger_without_flags_still_resumes(self):
        """旧版进度文件里只有回答、没有标记：照常续译，不重新问。"""
        old = self.app_data_dir / "old.jsonl"
        path, _, _ = self.run_task("probe", [["Concrete slab"]])
        fp = resume_ledger.load([path]).finals.popitem()[0]
        writer = resume_ledger.LedgerWriter(old)
        for source, translation in ANSWERS.items():
            writer.answer(fp, source, translation)
        _, marks, asked = self.run_task("resumed", ONE_PAGE, old)
        self.assertEqual(asked, [])
        self.assertEqual({m[1] for m in marks}, {"write"})
