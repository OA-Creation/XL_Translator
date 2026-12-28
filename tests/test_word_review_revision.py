"""复查意见带进重译改稿（maple 2026-12-01，法文合同：2 段三轮没过、整段保留法文）。

* 复查不通过时按清单给出类型、原文片段、修改建议；
* 先复查再重试，重试在上一稿上改，带上历轮意见；复查也看得到历轮意见；
* 轮数用完仍不过：写入最后一版译文、标需复核，最后一条意见写进报告；
* 同一段不再同时报「重译后仍未获得有效译文」和「输出文档仍存在未译源文」。

文本全部自造。
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.residual_repair import build_feedback_note  # noqa: E402
from core.translation_review import (  # noqa: E402
    ReviewItem,
    ReviewProblem,
    _parse_verdicts,
    _review_batch,
    build_review_prompt,
    retranslation_hint,
)
from core.word_document import WordFileItem, WordSegment  # noqa: E402
from core.word_quality_report import _append_post_write_coverage_issues  # noqa: E402
from core.word_recovery_pool import _SemanticArbitrationResult, _WordRecoveryPool  # noqa: E402
from core.word_task_runner import WordTaskRunner  # noqa: E402
from tests import test_phase5_word_contracts as _contracts  # noqa: E402
from tests.app_data_isolation import IsolatedAppDataTestCase  # noqa: E402
from tests.test_audit_word_hang_fix import _ChatStubEngine, _retry_settings, _run_pool_with_timeout  # noqa: E402

SOURCE = "Le béton sera dosé à 350 kg de ciment, appliqué sur les 4 côtés."
DRAFT = "混凝土水泥用量 kg，四边施工。"  # 漏了 350：数字规则不过，交给复查
OBJECTION_1 = "漏了 350 和每立方米"


class ReviewChecklistTests(unittest.TestCase):
    def test_prompt_asks_for_the_checklist_and_structured_problems(self) -> None:
        prompt = build_review_prompt()
        for word in ("数字", "单位", "否定", "并列", "义务主体", "条件范围", "漏译", "problems", "suggestion",
                     "earlier_findings"):
            self.assertIn(word, prompt)

    def test_problems_are_parsed_into_the_objection(self) -> None:
        raw = json.dumps({"results": [{
            "id": "1", "verdict": "not_equivalent", "reason": "漏了每立方米",
            "problems": [{"type": "单位", "source": "dosé à 350 kg", "suggestion": "每立方米掺 350 kg"},
                         {"type": "奇怪", "source": "x", "suggestion": ""}, "bad"],
        }]})
        verdict = _parse_verdicts(raw, {"1"})["1"]
        self.assertEqual(verdict.problems[0], ReviewProblem("单位", "dosé à 350 kg", "每立方米掺 350 kg"))
        self.assertEqual(verdict.problems[1].kind, "其他")
        self.assertEqual(
            verdict.objection,
            "漏了每立方米；[单位] 原文「dosé à 350 kg」，建议：每立方米掺 350 kg；[其他] 原文「x」",
        )

    def test_equivalent_verdict_carries_no_problems(self) -> None:
        raw = json.dumps({"results": [{"id": "1", "verdict": "equivalent", "reason": "一致",
                                       "problems": [{"type": "单位", "source": "a", "suggestion": "b"}]}]})
        self.assertEqual(_parse_verdicts(raw, {"1"})["1"].problems, ())

    def test_review_sees_earlier_findings(self) -> None:
        seen: list[dict] = []

        class Engine:
            engine_name = "openai/fake"

            def chat(self, system, user):
                seen.append(json.loads(user))
                return json.dumps({"results": [{"id": "1", "verdict": "equivalent", "reason": "已改正"}]})

        _review_batch(
            Engine(), [ReviewItem("1", SOURCE, DRAFT, "数字", history=(OBJECTION_1,))],
            source_lang="fr", target_lang="zh", system_prompt="p", api_scheduler=None,
            should_stop=None, error_callback=None, context_label="t",
        )
        self.assertEqual(seen[0]["items"][0]["earlier_findings"], [OBJECTION_1])


class RevisionHintTests(unittest.TestCase):
    def test_a_real_draft_is_revised_not_retranslated(self) -> None:
        hint = retranslation_hint(DRAFT, [OBJECTION_1, "还是漏了每立方米"], source=SOURCE)
        self.assertIn("正确的部分不动", hint)
        self.assertIn(f"上一次的译文：{DRAFT}", hint)
        self.assertIn(f"- {OBJECTION_1}\n- 还是漏了每立方米", hint)

    def test_an_echo_is_translated_in_full(self) -> None:
        hint = retranslation_hint("Pump", "没有翻译", source="Pump")
        self.assertIn("重新完整翻译", hint)
        self.assertNotIn("正确的部分不动", hint)
        self.assertIn("- 没有翻译", hint)

    def test_feedback_note_no_longer_says_chinese(self) -> None:
        note = build_feedback_note(["第"])
        self.assertIn("原文片段", note)
        self.assertNotIn("不得出现任何中文字符", note)


def _pool(**kwargs) -> _WordRecoveryPool:
    return _WordRecoveryPool(
        engine=_ChatStubEngine(), target_lang="zh", retry_prompt="retry",
        retry_batch_settings=_retry_settings(), retry_attempts=kwargs.pop("attempts", 3), source_lang="fr",
        api_scheduler=None, concurrency=3, should_stop=lambda: False, enable_semantic=True, **kwargs,
    )


class RevisionPoolTests(unittest.TestCase):
    def _run(self, retry_answers, verdicts):
        """重译依次答 retry_answers；复查依次给 verdicts。返回 (outcome, 重译提示词, 复查收到的历轮意见)。"""
        prompts: list[str] = []
        histories: list[tuple[str, ...]] = []
        lock = threading.Lock()
        answers = list(retry_answers)
        verdict_queue = list(verdicts)

        def _retry(texts, engine, target_lang, prompt, *args, **kwargs):
            with lock:
                prompts.append(prompt)
                answer = answers.pop(0) if len(answers) > 1 else answers[0]
            return {text: answer for text in texts}

        def _review(engine, source, candidate, **kwargs):
            with lock:
                histories.append(tuple(kwargs.get("history") or ()))
                return verdict_queue.pop(0) if len(verdict_queue) > 1 else verdict_queue[0]

        pool = _pool()
        with patch("core.word_recovery_pool.translate_word_texts", _retry), patch(
            "core.word_recovery_pool._run_semantic_arbitration", _review
        ):
            pool.add_candidate(SOURCE, DRAFT)
            pool.start()
            finished, outcome, error = _run_pool_with_timeout(pool)
        self.assertTrue(finished)
        self.assertIsNone(error)
        return outcome, prompts, histories

    def test_every_retry_revises_the_draft_with_all_earlier_objections(self) -> None:
        second = "混凝土每立方米水泥用量 kg，四边施工。"
        third = "混凝土每立方米水泥用量 kg，四边均施工。"
        outcome, prompts, histories = self._run(
            [second, third, "混凝土每立方米掺水泥 kg，四边施工。"],
            [
                _SemanticArbitrationResult("not_equivalent", OBJECTION_1),
                _SemanticArbitrationResult("not_equivalent", "[数字] 原文「350 kg」，建议：350 kg"),
                _SemanticArbitrationResult("not_equivalent", "仍漏 350"),
            ],
        )
        # 三轮重译，每一轮都在复查意见回来之后才发，且在上一稿上改
        self.assertEqual(len(prompts), 3)
        self.assertIn(f"上一次的译文：{DRAFT}", prompts[0])
        self.assertIn(OBJECTION_1, prompts[0])
        self.assertIn(f"上一次的译文：{second}", prompts[1])
        self.assertIn(f"- {OBJECTION_1}\n- [数字] 原文「350 kg」，建议：350 kg", prompts[1])
        # 复查看得到前几轮的意见
        self.assertEqual(histories[0], ())
        self.assertEqual(histories[1], (OBJECTION_1,))
        # 轮数用完仍不过：交回最后一版和最后一条意见，不再整段保留原文
        self.assertEqual(outcome.unresolved_sources, [SOURCE])
        self.assertEqual(outcome.draft_translations[SOURCE], "混凝土每立方米掺水泥 kg，四边施工。")
        self.assertEqual(outcome.draft_objections[SOURCE], "仍漏 350")

    def test_revision_that_passes_the_rules_is_used(self) -> None:
        fixed = "混凝土每立方米掺 350 kg 水泥，四边施工。"
        outcome, prompts, _ = self._run(
            [fixed], [_SemanticArbitrationResult("not_equivalent", OBJECTION_1)]
        )
        self.assertEqual(len(prompts), 1)
        self.assertEqual(outcome.accepted_translations[SOURCE], fixed)
        self.assertEqual(outcome.draft_translations, {})

    def test_no_draft_when_the_review_never_answered(self) -> None:
        outcome, _, _ = self._run([DRAFT + "x"], [_SemanticArbitrationResult("uncertain", "", answered=False)])
        self.assertEqual(outcome.unresolved_sources, [SOURCE])
        self.assertEqual(outcome.draft_translations, {})


class DraftRunnerTests(IsolatedAppDataTestCase):
    def test_last_draft_is_written_marked_and_reported_with_the_objection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.docx"
            Document().save(source)
            prepared = SimpleNamespace(
                path=source, method="编号预处理：Python 兜底", temp_paths=(),
                fallback_messages=(), labels_seen=0, labels_prepended=0,
                conversion_method="not_required", conversion_fidelity="not_required",
                numbering_method="python_conservative", numbering_fallback_messages=(),
            )
            settings = _contracts.WordTaskResultContractTests._settings()
            settings.target_lang = "zh"
            runner = WordTaskRunner(
                [WordFileItem(path=source, name=source.name, size_kb=1.0)],
                settings, source_root=root, source_lang="fr",
            )

            def translate(texts, *_args, **kwargs):
                callback = kwargs.get("candidate_callback")
                for item in texts:
                    if callback is not None:
                        callback(item, DRAFT)
                return {item: DRAFT for item in texts}

            with ExitStack() as stack:
                writer = _contracts.WordTaskResultContractTests._runner_patches(
                    self, stack, root=root, prepared_by_path={source: prepared}
                )
                coverage = stack.enter_context(
                    patch("core.word_task_runner._append_post_write_coverage_issues", return_value=0)
                )
                stack.enter_context(patch("core.word_task_runner.build_engine", return_value=_ChatStubEngine()))
                stack.enter_context(patch(
                    "core.word_task_runner.extract_word_segments",
                    return_value=[WordSegment(source=SOURCE, kind="paragraph", location="body.paragraph[0]")],
                ))
                stack.enter_context(patch(
                    "core.word_task_runner.tm_manager.lookup_batch",
                    side_effect=lambda texts, *a, **k: {item: None for item in texts},
                ))
                stack.enter_context(patch("core.word_task_runner.translate_word_texts", side_effect=translate))
                stack.enter_context(patch(
                    "core.word_recovery_pool.translate_word_texts",
                    lambda texts, *a, **k: {item: DRAFT for item in texts},
                ))
                stack.enter_context(patch(
                    "core.word_recovery_pool._run_semantic_arbitration",
                    lambda *a, **k: _SemanticArbitrationResult("not_equivalent", OBJECTION_1),
                ))
                runner._run()

            self.assertEqual(writer.call_args.kwargs["translations"][SOURCE], DRAFT)
            self.assertIn(SOURCE, writer.call_args.kwargs["review_marks"])
            issues = writer.call_args.kwargs.get("issues") or coverage.call_args.kwargs["issues"]
            problems = [issue["problem"] for issue in issues if issue.get("severity") == "needs_review"]
            self.assertIn(f"复查未通过：{OBJECTION_1}", problems)
            self.assertNotIn("重译后仍未获得有效译文", problems)
            self.assertIn(SOURCE, coverage.call_args.kwargs["pre_reported_source_texts"])


class CoverageDedupTests(unittest.TestCase):
    def test_paragraph_already_reported_is_not_reported_again_as_untranslated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.docx"
            document = Document()
            document.add_paragraph(SOURCE)
            document.add_paragraph("La pompe doit être arrêtée avant toute intervention.")
            document.save(path)
            issues: list[dict] = []
            count = _append_post_write_coverage_issues(
                issues=issues, file_name="out.docx", output_path=path, target_lang="zh", source_lang="fr",
                pre_reported_source_texts={SOURCE},
            )
            self.assertEqual(count, 2)
            snippets = [issue["snippet"] for issue in issues if issue["problem"] == "输出文档仍存在未译源文"]
            self.assertEqual(len(snippets), 1)
            self.assertTrue(snippets[0].startswith("La pompe"))


if __name__ == "__main__":
    unittest.main()
