"""修改记录坏了先留一份再重建；成品登记、重画状态暂时读不了时不当成没有。"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core import busy_files
from core.formats.cad import cad_review
from core.formats.pdf import pdf_reopen
from core.output_guard import Content, DeliveredOutputs
from core.review_edit import cleanup, store

BROKEN = [b"{not json", b"\xff\xfe\x00", b"[]", b'{"files": []}']


@pytest.fixture
def data(tmp_path, monkeypatch) -> Path:
    import settings

    monkeypatch.setattr(settings, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(busy_files, "_sleep", lambda _s: None)
    store.save_edits("t1", {"f": {"a": "A"}})
    return store.task_dir("t1")


def _copies(folder: Path) -> list[bytes]:
    return [path.read_bytes() for path in folder.glob("*.broken-*")]


@pytest.mark.parametrize("content", BROKEN)
def test_broken_edits_are_kept_before_they_are_replaced(data, content):
    path = data / store.EDITS_NAME
    path.write_bytes(content)
    assert store.load_edits("t1") == {} == store.load_edits("t1")
    store.save_edits("t1", {"f": {"b": "B"}})
    assert _copies(data) == [content]
    assert store.load_edits("t1") == {"f": {"b": "B"}}


@pytest.mark.parametrize("content", BROKEN)
def test_broken_drawing_edits_are_kept_too(tmp_path, content):
    batch = tmp_path / "manifest.json"
    (tmp_path / cad_review.EDITS_FILENAME).write_bytes(content)
    assert cad_review.load_edits(batch) == {}
    assert _copies(tmp_path) == [content]


def test_edits_that_cannot_be_kept_are_not_treated_as_empty(data, tmp_path, monkeypatch):
    def full(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(busy_files, "replace_file", full)
    (data / store.EDITS_NAME).write_bytes(b"{not json")
    with pytest.raises(store.RecordBusyError, match="备份"):
        store.load_edits("t1")
    (tmp_path / cad_review.EDITS_FILENAME).write_bytes(b"{not json")
    with pytest.raises(cad_review.CadReviewError, match="备份"):
        cad_review.load_edits(tmp_path / "manifest.json")
    assert (data / store.EDITS_NAME).read_bytes() == b"{not json"
    assert [path.name for path in data.iterdir()] == [store.EDITS_NAME]


def test_requests_that_meet_the_broken_edits_together_all_get_through(data):
    for round_number in range(30):
        content = b"{not json %d" % round_number
        (data / store.EDITS_NAME).write_bytes(content)
        together = threading.Barrier(4)

        def load(_index):
            together.wait(timeout=30)
            return store.load_edits("t1")

        with ThreadPoolExecutor(4) as pool:
            assert list(pool.map(load, range(4))) == [{}] * 4
        assert content in _copies(data)
    assert not list(data.glob(".*.tmp"))


@pytest.mark.parametrize("content", [None, b"", b"\0" * 64])
def test_nothing_is_kept_when_there_is_nothing(data, content):
    path = data / store.EDITS_NAME
    path.unlink() if content is None else path.write_bytes(content)
    assert store.load_edits("t1") == {} and _copies(data) == []


def test_the_copy_goes_with_the_task(data):
    (data / store.EDITS_NAME).write_bytes(b"{not json")
    store.load_edits("t1")
    assert cleanup._remove_files(data) and not data.exists()


def _refuse(monkeypatch, name: str) -> None:
    real = Path.read_bytes

    def read_bytes(self):
        if self.name == name:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


def test_a_locked_output_record_is_not_overwritten(tmp_path, monkeypatch):
    record = tmp_path / "delivered-outputs.json"
    first, second = Content(1, 1, "a"), Content(2, 2, "b")
    DeliveredOutputs(record).vouch(first)
    outputs = DeliveredOutputs(record)
    with monkeypatch.context() as patch:
        _refuse(patch, record.name)
        outputs.vouch(second)
    assert first in _written(record)
    outputs.vouch(Content(3, 3, "c"))  # 能读了以后，两边的都在
    assert _written(record) == {first, second, Content(3, 3, "c")}


def _written(record: Path) -> set[Content]:
    outputs = DeliveredOutputs(record)
    outputs._load()
    return outputs._written


def test_a_locked_redraw_state_is_not_taken_for_missing(data, monkeypatch):
    monkeypatch.setattr(store, "_BUSY_ATTEMPTS", 1)
    assert pdf_reopen.load("t1") is None
    pdf_reopen.state_path("t1").write_bytes(b"broken")
    assert pdf_reopen.load("t1") is None
    _refuse(monkeypatch, pdf_reopen.STATE_NAME)
    with pytest.raises(store.RecordBusyError):
        pdf_reopen.load("t1")
