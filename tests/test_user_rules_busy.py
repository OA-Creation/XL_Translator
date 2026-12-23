"""「我的规则」文件暂时读写不了（Windows 上被占用）时原样不动并报占用；只有内容真的坏了才挪走备份。"""

from __future__ import annotations

import os
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from core import busy_files, tm_manager
from core.review_edit import store as review_store
from core.user_rules import service, store
from core.user_rules.model import KIND_KEEP, MODE_EQUALS, Match, Pack, Rule
from tests import test_review_ask as ask_base


def busy(name: str, *, times: int | None = None, replacing: bool = False) -> ExitStack:
    """按 Windows 处理；前 ``times`` 次读（或换名）``name`` 被拒，``None`` 是一直被拒。不真的等。"""
    owner, attribute = (os, "replace") if replacing else (Path, "read_bytes")
    real, seen = getattr(owner, attribute), []

    def refuse(first, *args):
        if Path(args[0] if replacing else first).name == name:
            seen.append(1)
            if times is None or len(seen) <= times:
                raise PermissionError(13, "Permission denied", name)
        return real(first, *args)

    stack = ExitStack()
    stack.enter_context(patch.object(owner, attribute, refuse))
    stack.enter_context(patch.object(busy_files, "_is_windows", lambda: True))
    stack.enter_context(patch.object(busy_files, "_sleep", lambda _s: None))
    stack.callback(busy_files._read_gave_up.clear)
    return stack


def _pack(name: str) -> Pack:
    return Pack(name=name, rules=[Rule(kind=KIND_KEEP, name="图号", match=Match(MODE_EQUALS, "A-101"))])


@pytest.fixture
def library(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(store, "get_app_data_dir", lambda: tmp_path)
    store.save([_pack("我的规则")])
    return tmp_path / store.FILE_NAME


def _names() -> list[str]:
    return [pack.name for pack in store.load().packs]


def test_a_short_lock_is_waited_out(library):
    with busy(store.FILE_NAME, times=2):
        assert _names() == ["我的规则"]
    with busy(store.FILE_NAME, times=2, replacing=True):
        store.save([_pack("新的")])
    assert _names() == ["新的"]


@pytest.mark.parametrize("replacing", [False, True])
def test_a_lasting_lock_leaves_the_library_alone(library, replacing):
    before, document = library.read_bytes(), service.export([])["document"]
    with busy(store.FILE_NAME, replacing=replacing), pytest.raises(store.RulesBusyError, match="占用"):
        service.import_packs(document)
    assert library.read_bytes() == before
    assert [path.name for path in library.parent.iterdir()] == [store.FILE_NAME]


@pytest.mark.parametrize("content", [b"", b"{not json", b"\xff\xfe\x00", b"[]"])
def test_a_damaged_library_is_set_aside(library, content):
    library.write_bytes(content)
    loaded = store.load()
    assert loaded.packs == []
    assert Path(loaded.recovered_from).read_bytes() == content


def test_a_damaged_library_that_cannot_be_set_aside_is_not_replaced(library):
    library.write_bytes(b"{not json")
    real = os.replace

    def refuse(source, target):
        if Path(source) == library:
            raise PermissionError(13, "Permission denied")
        real(source, target)

    with patch.object(os, "replace", refuse), pytest.raises(store.RulesBusyError):
        store.load()
    assert library.read_bytes() == b"{not json"


def test_a_missing_library_is_empty(library):
    library.unlink()
    assert store.load() == store.Library()


def test_an_import_already_saved_is_not_reported_as_failed(library):
    document, real = service.export([])["document"], store.save
    stack = ExitStack()

    def save(packs):
        real(packs)
        stack.enter_context(busy(store.FILE_NAME))

    with stack, patch.object(store, "save", save):
        assert len(service.import_packs(document)["packs"]) == 2


def test_a_locked_hit_count_keeps_the_other_rules(library):
    store.record_last_hits([{"id": "r1", "hits": 3}])
    with busy(store.STATS_FILE_NAME):
        assert store.load_last_hits() == {}
        store.record_last_hits([{"id": "r2", "hits": 1}])
    assert store.load_last_hits()["r1"]["hits"] == 3


def test_the_page_says_busy(library):
    from api.app import create_app

    with TestClient(create_app()) as client, busy(store.FILE_NAME):
        response = client.get("/api/user-rules")
    assert (response.status_code, response.json()["reason"]) == (409, "user_rules_busy")


class SettleTests(ask_base.ReviewAskEndToEndTests):
    # 只借用准备步骤，不重跑父类的用例。
    test_full_flow = test_cancel_and_revert = test_model_failure_is_retryable = None

    def test_ticked_terms_and_rules_can_be_saved_again_and_undone_again(self) -> None:
        task_id = self._task()
        file_key, row = self._row(self._page(task_id), ask_base.SOURCE)
        body = {"file": file_key, "key": row["key"], "request": "栏杆都译成 guardrail，CIVISAFE 别翻"}
        self.client.post(f"/api/tasks/{task_id}/review-edit/ask", json=body)
        row = self._wait(task_id, ask_base.SOURCE, lambda item: (item.get("ask") or {}).get("state") == "ready")
        ids = {item["kind"]: item["id"] for item in row["ask"]["suggestions"]}
        picks = [{"id": ids[kind], "scope": "项目"} for kind in ("memory", "keep")]
        body = {"file": file_key, "key": row["key"], "accept": True, "picks": picks}
        url = f"/api/tasks/{task_id}/review-edit/ask"

        store.save([_pack("我的规则")])
        for replacing in (False, True):
            with self.subTest(replacing=replacing):
                with busy(store.FILE_NAME, replacing=replacing):
                    response = self.client.post(f"{url}/settle", json=body)
                self.assertEqual((response.status_code, response.json()["reason"]), (409, "user_rules_busy"))
                self._assert_nothing_saved(task_id)
        # 规则已存、删这条时才失败：规则也要撤掉，不然重试会存成两份。
        with patch.object(review_store, "save_asks", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(PermissionError):
                self.client.app.state.review_edit.asks.settle(task_id, file_key, row["key"], accept=True, picks=picks)
        self._assert_nothing_saved(task_id)

        self.assertEqual(self.client.post(f"{url}/settle", json=body).json(), {"saved": {"memory": 1, "rules": 1}})
        self.assertEqual(review_store.load_asks(task_id), {})
        with busy(store.FILE_NAME):
            self.assertEqual(self.client.post(f"{url}/undo-saved").status_code, 409)
        self.assertEqual(self.client.post(f"{url}/undo-saved").status_code, 200)
        self.assertEqual(_names(), ["我的规则"])
        self.assertIsNone(tm_manager.find_entry("栏杆", "zh-fr"))

    def test_a_failed_save_keeps_the_earlier_undo_and_leaves_no_second_copy(self) -> None:
        task_id = self._task()
        self._page(task_id)
        asks = self.client.app.state.review_edit.asks
        earlier = tm_manager.insert_manual_entry_detailed("上一条", "avant", "zh-fr")
        assert earlier.changed
        entry = tm_manager.find_entry("上一条", "zh-fr")
        asks._saved[task_id] = [{"type": "tm_new", "id": entry["id"]}]
        file_key, row = self._row(self._page(task_id), ask_base.SOURCE)
        body = {"file": file_key, "key": row["key"], "request": "栏杆都译成 guardrail，CIVISAFE 别翻"}
        self.client.post(f"/api/tasks/{task_id}/review-edit/ask", json=body)
        row = self._wait(task_id, ask_base.SOURCE, lambda item: (item.get("ask") or {}).get("state") == "ready")
        picks = [{"id": item["id"], "scope": "项目"} for item in row["ask"]["suggestions"]]
        held = review_store.load_asks(task_id)
        locked = ExitStack()

        def save_asks(*_args):  # 规则已经存好，删这条时失败，自动撤回时规则又正好被占用
            locked.enter_context(busy(store.FILE_NAME))
            raise PermissionError(13, "Permission denied")

        with locked, patch.object(review_store, "save_asks", save_asks), self.assertRaises(store.RulesBusyError):
            asks.settle(task_id, file_key, row["key"], accept=True, picks=picks)
        self.assertEqual(asks.undo_saved(task_id), {"undone": 1})
        self.assertIsNone(tm_manager.find_entry("上一条", "zh-fr"))
        asks.settle(task_id, file_key, row["key"], accept=True, picks=picks)
        self.assertEqual(sum(len(pack.rules) for pack in store.load().packs), 1)
        # 没撤完就关了软件：重开后不记得要先撤，重试也不能多出一条。
        review_store.save_asks(task_id, held)
        asks._saved.clear()
        self.assertEqual(asks.settle(task_id, file_key, row["key"], accept=True, picks=picks)["saved"]["rules"], 1)
        self.assertEqual(sum(len(pack.rules) for pack in store.load().packs), 1)

    def _assert_nothing_saved(self, task_id: str) -> None:
        self.assertEqual(len(review_store.load_asks(task_id)), 1)
        self.assertEqual(_names(), ["我的规则"])
        self.assertIsNone(tm_manager.find_entry("栏杆", "zh-fr"))
