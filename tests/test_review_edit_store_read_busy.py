"""复核记录暂时读不了（Windows 上正被替换、被杀毒扫描）不等于没有记录：重试，还不行就报占用，绝不盖掉用户的修改。"""

from __future__ import annotations

import pickle
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api.review_edit_service import ReviewEditService
from core.formats.pdf.review_edit import pdf_ledger
from core.review_edit import store

TASK = "busy-task"
LOADERS = {
    store.LEDGER_NAME: store.load_ledger,
    store.REPLAY_NAME: store.load_replay,
    store.EDITS_NAME: store.load_edits,
    store.ASKS_NAME: store.load_asks,
    pdf_ledger.PDF_REPLAY_NAME: pdf_ledger.load_pdf_replay,
}


@pytest.fixture(autouse=True)
def records(tmp_path, monkeypatch):
    monkeypatch.setattr("settings.APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(store, "time", SimpleNamespace(sleep=lambda _s: None))
    row = {"source": "屋面", "translation": "Roof", "review": True, "count": 1}
    ledger = {
        "files": [{"key": "f", "name": "a.docx", "path": "a.docx", "rows": [{**row, "key": "r1"}, {**row, "key": "r2"}]}],
        "rewritable": True, "surface": "word", "target_lang": "en",
    }
    store.save_ledger(TASK, ledger, {"request": {"source_lang": "zh"}})
    store.save_edits(TASK, {"f": {"r1": "Roofing"}})
    store.save_asks(TASK, {"f\0r9": {"state": "ready", "translation": "Deck"}})
    store.write_json(store.task_dir(TASK) / pdf_ledger.PDF_REPLAY_NAME, {"files": {}})


def lock(monkeypatch, name: str, times: int | None = None) -> dict[str, int]:
    """前 ``times`` 次读 ``name`` 被拒；``None`` 是一直被拒。"""
    real, seen = Path.read_bytes, {"n": 0}

    def read_bytes(self):
        if self.name == name:
            seen["n"] += 1
            if times is None or seen["n"] <= times:
                raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    return seen


def service() -> ReviewEditService:
    tasks = SimpleNamespace(task_status=lambda _id: {"terminal": True, "surface": "word", "state": "done"}, review_rewrite_sources=[])
    return ReviewEditService(tasks, None)


@pytest.mark.parametrize("name", LOADERS)
def test_a_short_lock_is_waited_out(name, monkeypatch):
    expected = LOADERS[name](TASK)
    seen = lock(monkeypatch, name, times=2)
    assert expected is not None
    assert LOADERS[name](TASK) == expected
    assert seen["n"] == 3


@pytest.mark.parametrize("name", LOADERS)
def test_a_lasting_lock_is_reported_not_read_as_empty(name, monkeypatch):
    lock(monkeypatch, name)
    with pytest.raises(store.RecordBusyError):
        LOADERS[name](TASK)


@pytest.mark.parametrize("name", LOADERS)
@pytest.mark.parametrize("content", [None, b"", b"{not json", b"\xff\xfe\x00"])
def test_missing_or_damaged_still_means_no_record(name, content):
    path = store.task_dir(TASK) / name
    if content is None:
        path.unlink()
    else:
        path.write_bytes(content)
    assert not LOADERS[name](TASK)


def test_optional_files_are_still_treated_as_absent_when_locked(tmp_path, monkeypatch):
    store.write_json(tmp_path / "writeback.json", {"a": 1})
    lock(monkeypatch, "writeback.json")
    assert store.read_json(tmp_path / "writeback.json") is None


@pytest.mark.parametrize("name", [store.EDITS_NAME, store.ASKS_NAME, store.LEDGER_NAME])
def test_saving_one_edit_never_wipes_the_others(name, monkeypatch):
    edits, asks = store.load_edits(TASK), store.load_asks(TASK)
    with monkeypatch.context() as patch:
        lock(patch, name)
        with pytest.raises(store.RecordBusyError):
            service().save(TASK, "f", "r2", "Roof cover")
    assert (store.load_edits(TASK), store.load_asks(TASK)) == (edits, asks)


def test_changing_one_ask_never_wipes_the_others(monkeypatch):
    with monkeypatch.context() as patch:
        lock(patch, store.ASKS_NAME)
        with pytest.raises(store.RecordBusyError):
            service().asks.settle(TASK, "f", "r1", accept=False)
    assert "f\0r9" in store.load_asks(TASK)


def test_an_edit_already_saved_is_not_reported_as_failed(monkeypatch):
    lock(monkeypatch, store.REPLAY_NAME)
    assert service().save(TASK, "f", "r2", "Roof cover")["pending"] == 2


def test_update_says_the_records_are_busy(monkeypatch):
    lock(monkeypatch, store.EDITS_NAME)
    editor = service()
    editor._run_rewrite(TASK)
    assert "占用" in editor._rewrites[TASK]["message"]


def test_page_and_summary_say_busy_instead_of_no_record(monkeypatch):
    from api.app import create_app

    app = create_app()
    app.state.review_edit = service()
    lock(monkeypatch, store.LEDGER_NAME)
    with TestClient(app) as client:
        page = client.get(f"/api/tasks/{TASK}/review-edit")
        summary = client.get(f"/api/tasks/{TASK}/review-edit/summary").json()
    assert (page.status_code, page.json()["reason"]) == (409, "review_record_busy")
    assert "占用" in page.json()["detail"]
    assert not summary["available"] and "占用" in summary["reason"]


@pytest.mark.timeout(60)
def test_reading_while_another_thread_replaces_the_file(tmp_path, monkeypatch):
    """真读真写：Windows 上两边会互相挡，谁都不能把对方看成「没有记录」。"""
    monkeypatch.setattr(store, "time", time)  # 用真的等待
    path = tmp_path / "concurrent" / store.LEDGER_NAME
    store.write_json(path, {"n": -1, "rows": ["x" * 200] * 200})
    errors: list[BaseException] = []

    def write() -> None:
        try:
            for n in range(150):
                store.write_json(path, {"n": n, "rows": ["x" * 200] * 200})
        except BaseException as exc:  # noqa: BLE001 - 交给主线程断言
            errors.append(exc)

    writer = threading.Thread(target=write)
    writer.start()
    seen = []
    while writer.is_alive():
        seen.append(store.read_json(path, raise_busy=True))
        time.sleep(0.005)  # 界面轮询也有间隔；一刻不停地读会让 Windows 上的写一直插不进来
    writer.join()
    assert not errors
    assert seen and None not in seen


def test_replay_that_cannot_be_unpickled_is_not_busy():
    (store.task_dir(TASK) / store.REPLAY_NAME).write_bytes(pickle.dumps(["not a dict"]))
    assert store.load_replay(TASK) is None
