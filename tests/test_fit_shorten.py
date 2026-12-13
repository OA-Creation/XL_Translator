"""放不下的短标签请模型按字数改短（core.fit_shorten）：只收不超上限、数字代号一个不少的。"""
from __future__ import annotations

import json

from core.fit_shorten import BATCH, ShortenItem, check_shortened, parse_reply, shorten_to_fit

PUMP = ShortenItem("3号提升泵", "Pompe de relevage n° 3", 17)


def _reply(*texts: str) -> str:
    return json.dumps({"items": [{"id": number, "text": text} for number, text in enumerate(texts, 1)]})


def test_parse_reply_reads_the_items_and_ignores_what_it_cannot_read():
    assert parse_reply("好的：\n" + _reply("Pompe relev. n° 3") + "\n") == {1: "Pompe relev. n° 3"}
    assert parse_reply("not json") == {}
    assert parse_reply('{"items": [{"id": "1", "text": "x"}, {"id": 2, "text": ""}, 5]}') == {}


def test_check_accepts_a_shorter_version_that_keeps_every_number():
    assert check_shortened(PUMP, "Pompe relev. n° 3") == ""


def test_check_rejects_too_long_not_shorter_and_lost_or_added_numbers():
    assert "超过上限" in check_shortened(PUMP, "Pompe de relevage no 3")
    assert "没有变短" in check_shortened(ShortenItem("泵", "Pompe", 10), "Pompe")
    assert "少了数字" in check_shortened(PUMP, "Pompe relevage")
    assert "多出了数字" in check_shortened(PUMP, "Pompe n° 3 DN100")
    assert check_shortened(PUMP, "  ") == "空的"


def test_only_checked_answers_come_back():
    items = [PUMP, ShortenItem("标题栏", "Bloc titre du projet", 10)]
    sent: list[tuple[str, str]] = []

    def send(system: str, user: str) -> str:
        sent.append((system, user))
        return _reply("Pompe relev. n° 3", "Bloc titre du projet")

    assert shorten_to_fit(items, target_lang="fr", send=send) == {"3号提升泵": "Pompe relev. n° 3"}
    system, user = sent[0]
    assert "法文" in system and "max_chars" in system
    assert json.loads(user)["items"][1] == {"id": 2, "source": "标题栏", "current": "Bloc titre du projet", "max_chars": 10}


def test_a_failed_request_keeps_the_old_translations_and_batches_go_on():
    items = [ShortenItem(f"标签{n}", f"Étiquette numéro {n}", 14) for n in range(BATCH + 1)]
    calls = [0]

    def send(system: str, user: str) -> str:
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("timeout")
        return _reply("Étiq. n° " + str(BATCH))

    assert shorten_to_fit(items, target_lang="fr", send=send) == {f"标签{BATCH}": f"Étiq. n° {BATCH}"}
    assert calls[0] == 2


def test_stop_before_the_first_request_sends_nothing():
    def send(system: str, user: str) -> str:
        raise AssertionError("should not be called")

    assert shorten_to_fit([PUMP], target_lang="fr", send=send, should_stop=lambda: True) == {}
