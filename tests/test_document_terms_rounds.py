"""长文档的统一用词按规模加量（细则第十一节 Q3）：每 3 万折算字多定一轮，最多 6 轮，
后一轮带上前几轮已定的词；不到 3 万折算字、或开关关着时和以前完全一样。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import document_terms as dt
from core import tm_manager
from core.document_terms import (
    MAX_CANDIDATES,
    MAX_TWO_CHAR_CANDIDATES,
    TermCandidate,
    TermPicker,
    build_pick_request,
    find_recurring_term_rounds,
    find_recurring_terms,
    term_rounds,
)
from core.term_session import TaskTermSession
from engines.base_engine import TranslationEngine

TM_SETTINGS = SimpleNamespace(
    apply_in_sentences=True,
    term_retry_attempts=2,
    term_batch_budget=20,
    auto_save_short_scene=False,
    local_scene_candidates=False,
)

# 拼词用的字：都不在 document_terms 的虚词表里。
_CHARS = "钢梁柱板墙桩基槽缝泵阀管罐池塔架索锚栓螺焊铆盖闸井渠堤坝涵隧拱桁檩椽瓦砖砌浆砂碎"


def _many_terms_document(count: int = 420) -> tuple[list[str], list[str]]:
    """``count`` 个编出来的四字词，每个出现在 3 到 5 段里、两头接的都是标点。"""
    size = len(_CHARS)
    terms: list[str] = []
    step = 0
    while len(terms) < count:
        # 每个词的四个字都不同，前两个字的组合也各不相同（免得两个字的片段也反复出现）。
        a, b = divmod(step, size)
        step += 1
        if a == b or a >= size:
            continue
        c, d = (a + b + 1) % size, (a * 3 + b * 5 + 2) % size
        if len({a, b, c, d}) < 4:
            continue
        terms.append(_CHARS[a] + _CHARS[b] + _CHARS[c] + _CHARS[d])
    paragraphs: dict[int, list[str]] = {}
    for index, word in enumerate(terms):
        for k in range(3 + index % 3):
            paragraphs.setdefault((index * 5 + k * 37) % 300, []).append(word)
    texts = [f"第{number}项：" + "，".join(words) + "。" for number, words in sorted(paragraphs.items())]
    return texts, terms


class RoundCountTests(unittest.TestCase):
    def test_one_round_per_30000_folded_chars_up_to_six(self) -> None:
        self.assertEqual(term_rounds([]), 1)
        self.assertEqual(term_rounds(["字" * 30_000]), 1)
        self.assertEqual(term_rounds(["字" * 15_000, "字" * 15_001]), 2)
        self.assertEqual(term_rounds(["字" * 90_001]), 4)
        self.assertEqual(term_rounds(["字" * 1_000_000]), 6)
        # 拉丁文字每 3 个字符折 1 个字：9 万个字母才 3 万折算字。
        self.assertEqual(term_rounds(["a" * 90_000]), 1)
        self.assertEqual(term_rounds(["a" * 90_003]), 2)

    def test_bench_can_shrink_the_round_size(self) -> None:
        with patch.dict("os.environ", {dt.ROUND_CHARS_ENV: "5000"}):
            self.assertEqual(term_rounds(["字" * 12_000]), 3)
        for bad in ("0", "-5", "abc"):
            with patch.dict("os.environ", {dt.ROUND_CHARS_ENV: bad}):
                self.assertEqual(term_rounds(["字" * 12_000]), 1)


class CandidateRoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self.texts, self.terms = _many_terms_document()

    def test_first_round_is_exactly_the_old_candidates(self) -> None:
        old = find_recurring_terms(self.texts)
        rounds = find_recurring_term_rounds(self.texts, rounds=3)
        self.assertEqual(rounds[0], old)
        self.assertEqual(len(old), MAX_CANDIDATES)

    def test_later_rounds_continue_down_the_list(self) -> None:
        rounds = find_recurring_term_rounds(self.texts, rounds=6)
        self.assertGreaterEqual(len(rounds), 3)
        sources = [item.source for chunk in rounds for item in chunk]
        self.assertEqual(len(sources), len(set(sources)))
        for chunk in rounds:
            self.assertLessEqual(len(chunk), MAX_CANDIDATES)
            self.assertLessEqual(sum(1 for item in chunk if len(item.source) <= 2), MAX_TWO_CHAR_CANDIDATES)
        # 编出来的词全找到了，按出现段数从多到少排在各轮里。
        self.assertEqual(set(self.terms) - set(sources), set())
        first, last = rounds[0], rounds[-1]
        self.assertGreaterEqual(min(item.texts for item in first), max(item.texts for item in last))

    def test_stops_when_nothing_is_left(self) -> None:
        rounds = find_recurring_term_rounds(self.texts, rounds=6)
        self.assertLess(len(rounds), 6)  # 420 个词分不满 6 轮
        self.assertEqual(find_recurring_term_rounds([], rounds=3), [])

    def test_excluded_terms_stay_out_of_every_round(self) -> None:
        banned = set(self.terms[::4])
        rounds = find_recurring_term_rounds(self.texts, rounds=6, exclude=lambda term: term in banned)
        sources = {item.source for chunk in rounds for item in chunk}
        self.assertEqual(sources & banned, set())


class _ScriptedEngine(TranslationEngine):
    """按顺序给出几轮的回答，记下每轮收到的提示词。"""

    engine_name = ""

    def __init__(self, name: str, replies: list[object]) -> None:
        self.engine_name = name
        self.replies = list(replies)
        self.requests: list[tuple[str, str]] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        raise AssertionError("not used")

    def chat(self, system, user):
        self.requests.append((system, user))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _reply(**terms: str) -> str:
    return json.dumps({source: {"译法": target, "场景": "建筑施工"} for source, target in terms.items()}, ensure_ascii=False)


ROUNDS = [
    [TermCandidate("伸缩缝", 9, "池壁设一道伸缩缝"), TermCandidate("预埋件", 8, "预埋件应固定牢靠")],
    [TermCandidate("伸缩缝止水带", 4, "伸缩缝止水带居中"), TermCandidate("检修孔", 4, "池顶设检修孔")],
    [TermCandidate("沉降观测", 3, "沉降观测点")],
]


class PickRoundsTests(unittest.TestCase):
    def _picker(self, primary, fallback):
        logs: list[tuple[str, str]] = []
        picker = TermPicker(
            primary=(lambda: primary) if primary is not None else None,
            fallback=fallback,
            target_language="英语",
            target_is_cjk=False,
            log=lambda level, message: logs.append((level, message)),
        )
        return picker, logs

    def test_later_rounds_carry_the_decided_terms(self) -> None:
        cleaner = _ScriptedEngine("cleaner", [
            _reply(伸缩缝="expansion joint", 预埋件="embedded part"),
            _reply(伸缩缝止水带="expansion joint waterstop", 预埋件="cast-in item"),  # 重复定的不收
            _reply(沉降观测="settlement monitoring"),
        ])
        translator = _ScriptedEngine("translator", [])
        picker, logs = self._picker(cleaner, translator)
        terms = picker.pick_rounds(ROUNDS, profile="水池结构说明")
        self.assertEqual(
            [(term.source, term.target) for term in terms],
            [("伸缩缝", "expansion joint"), ("预埋件", "embedded part"),
             ("伸缩缝止水带", "expansion joint waterstop"), ("沉降观测", "settlement monitoring")],
        )
        self.assertEqual(len(cleaner.requests), 3)
        self.assertEqual(translator.requests, [])
        # 第一轮的请求和一轮定完时的请求一字不差。
        self.assertEqual(cleaner.requests[0], build_pick_request(ROUNDS[0], profile="水池结构说明", target_language="英语"))
        system2, user2 = cleaner.requests[1]
        self.assertIn("前几轮已经定下的词", system2)
        self.assertIn("- 伸缩缝 → expansion joint", user2)
        self.assertIn("- 预埋件 → embedded part", user2)
        self.assertIn("伸缩缝止水带 ｜ 4 段", user2)
        self.assertNotIn("伸缩缝 ｜ 9 段", user2)
        _system3, user3 = cleaner.requests[2]
        self.assertIn("- 伸缩缝止水带 → expansion joint waterstop", user3)
        self.assertEqual(logs[-1][0], "INFO")
        self.assertIn("4 个词", logs[-1][1])
        self.assertIn("分 3 轮", logs[-1][1])

    def test_a_failed_round_keeps_what_earlier_rounds_decided(self) -> None:
        cleaner = _ScriptedEngine("cleaner", [_reply(伸缩缝="expansion joint"), RuntimeError("down")])
        translator = _ScriptedEngine("translator", ["not json"])
        picker, logs = self._picker(cleaner, translator)
        terms = picker.pick_rounds(ROUNDS, profile="")
        self.assertEqual([term.source for term in terms], ["伸缩缝"])
        self.assertEqual(len(cleaner.requests), 2)
        self.assertEqual(len(translator.requests), 1)
        self.assertTrue(any(level == "WARN" and "第 2 轮未能确定译法" in message for level, message in logs))
        self.assertIn("分 2 轮", logs[-1][1])

    def test_cleaner_failing_once_is_not_asked_again(self) -> None:
        cleaner = _ScriptedEngine("cleaner", [RuntimeError("401")])
        translator = _ScriptedEngine("translator", [_reply(伸缩缝="expansion joint"), _reply(检修孔="manhole"), "{}"])
        picker, logs = self._picker(cleaner, translator)
        terms = picker.pick_rounds(ROUNDS, profile="")
        self.assertEqual([term.source for term in terms], ["伸缩缝", "检修孔"])
        self.assertEqual((len(cleaner.requests), len(translator.requests)), (1, 3))
        self.assertEqual(picker.engine_name, "translator")
        self.assertIn("文本翻译模型", logs[-1][1])

    def test_nothing_decided_when_the_first_round_fails(self) -> None:
        picker, logs = self._picker(None, _ScriptedEngine("translator", [RuntimeError("down")]))
        self.assertEqual(picker.pick_rounds(ROUNDS, profile=""), [])
        self.assertEqual(logs[-1][0], "WARN")
        self.assertIn("按常规方式继续翻译", logs[-1][1])

    def test_stop_between_rounds(self) -> None:
        translator = _ScriptedEngine("translator", [_reply(伸缩缝="expansion joint")])
        picker, _logs = self._picker(None, translator)
        asked: list[int] = []

        def should_stop() -> bool:
            asked.append(1)
            return len(asked) > 1

        terms = picker.pick_rounds(ROUNDS, profile="", should_stop=should_stop)
        self.assertEqual([term.source for term in terms], ["伸缩缝"])
        self.assertEqual(len(translator.requests), 1)

    def test_single_round_is_the_old_call(self) -> None:
        translator = _ScriptedEngine("translator", [_reply(伸缩缝="expansion joint")])
        picker, logs = self._picker(None, translator)
        terms = picker.pick_rounds(ROUNDS[:1], profile="说明")
        self.assertEqual([term.source for term in terms], ["伸缩缝"])
        self.assertEqual(translator.requests, [build_pick_request(ROUNDS[0], profile="说明", target_language="英语")])
        self.assertNotIn("轮", logs[-1][1])


class _CountingPicker(TermPicker):
    def __init__(self) -> None:
        super().__init__(primary=None, fallback=None, target_language="英语", target_is_cjk=False)
        self.calls: list[int] = []

    def __call__(self, candidates, *, profile, log=None):
        self.calls.append(1)
        return [dt.DocumentTerm(source=candidates[0].source, target="first")]

    def pick_rounds(self, rounds, *, profile, log=None, should_stop=lambda: False):
        self.calls.append(len(rounds))
        return [dt.DocumentTerm(source=chunk[0].source, target=f"round {i}") for i, chunk in enumerate(rounds, 1)]


class SessionRoundTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for patcher in (
            patch.object(tm_manager, "DB_PATH", root / "tm.db"),
            patch.object(tm_manager, "BACKUPS_DIR", root / "backups"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        tm_manager.init_db()
        self.texts, _terms = _many_terms_document()

    def _add(self) -> tuple[int, _CountingPicker]:
        session = TaskTermSession(TM_SETTINGS, target_lang="en", smart_mode=True)
        session.resolve({text: {"zh-en"} for text in self.texts}, profile="说明")
        picker = _CountingPicker()
        return session.add_document_terms(self.texts, picker), picker

    def test_short_document_asks_once(self) -> None:
        added, picker = self._add()  # 这份文档不到 3 万折算字
        self.assertEqual((added, picker.calls), (1, [1]))

    def test_long_document_asks_in_rounds(self) -> None:
        with patch.object(dt, "ROUND_FOLDED_CHARS", 3000):
            added, picker = self._add()
        self.assertEqual(picker.calls, [3])  # 420 个词：150 + 150 + 120
        self.assertEqual(added, 3)


if __name__ == "__main__":
    unittest.main()
