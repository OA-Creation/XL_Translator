"""CAD 修改记录暂时读不了（Windows 上正被替换、被扫描）时，不能当成没有，更不能接着写回去盖掉其余修改。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api.cad_review_service import CadReviewService
from api.review_edit_service import ReviewEditService
from core.formats.cad import cad_review
from core.formats.cad.cad_review import (
    EDITS_FILENAME,
    CadReviewError,
    clear_applied_edits,
    load_edits,
    load_review,
    rewrite_files,
    save_edits,
)
from core.review_edit import memory as review_memory
from core.review_edit.store import RecordBusyError
from tests.test_cad_review import _run_task, _texts, _Tasks

EDITS = {"墙体拆除图": "Démolition", "天花图": "Faux plafond"}


@pytest.fixture
def batch(tmp_path, monkeypatch) -> Path:
    batch = _run_task(tmp_path, monkeypatch)
    monkeypatch.setattr(cad_review, "time", SimpleNamespace(sleep=lambda _s: None))
    save_edits(batch, _key(batch), {"墙体拆除图": EDITS["墙体拆除图"]})
    return batch


def _key(batch: Path) -> str:
    return load_review(batch)["files"][0]["key"]


def _lock(monkeypatch, name: str = EDITS_FILENAME, *, times: int | None = None, when=lambda: True) -> None:
    """``when()`` 为真时前 ``times`` 次读被拒；``None`` 是一直被拒。"""
    real, seen = Path.read_text, []

    def read_text(self, *args, **kwargs):
        if self.name == name and when():
            seen.append(1)
            if times is None or len(seen) <= times:
                raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)


def test_a_short_lock_keeps_the_other_edits(batch, monkeypatch):
    key = _key(batch)
    _lock(monkeypatch, times=2)
    save_edits(batch, key, {"天花图": EDITS["天花图"]})
    assert load_edits(batch) == {key: EDITS}


def test_a_lasting_lock_writes_nothing(batch, monkeypatch):
    key = _key(batch)
    with monkeypatch.context() as patch:
        _lock(patch)
        with pytest.raises(CadReviewError, match="占用"):
            save_edits(batch, key, {"天花图": EDITS["天花图"]})
        with pytest.raises(CadReviewError, match="占用"):
            clear_applied_edits(batch, [{"key": key, "ok": True, "applied": ["天花图"]}])
        with pytest.raises(CadReviewError, match="占用"):
            rewrite_files(batch, [key], converter=None)
    assert load_edits(batch) == {key: {"墙体拆除图": EDITS["墙体拆除图"]}}


def test_a_locked_record_is_not_called_damaged(batch, monkeypatch):
    _lock(monkeypatch, batch.name)
    with pytest.raises(CadReviewError, match="占用"):
        load_review(batch)


@pytest.mark.parametrize("content", [None, b"", b"{not json", b"\xff\xfe\x00", b"[]"])
def test_missing_or_damaged_edits_still_mean_no_edits(batch, content):
    path = batch.parent / EDITS_FILENAME
    if content is None:
        path.unlink()
    else:
        path.write_bytes(content)
    assert load_edits(batch) == {}


def test_a_lock_after_the_drawing_is_written_is_told_and_can_be_retried(batch, tmp_path, monkeypatch):
    key, output = _key(batch), tmp_path / "results" / load_review(batch)["files"][0]["output_name"]
    service = CadReviewService(_Tasks(batch))
    written = _after_first_write(monkeypatch)
    with monkeypatch.context() as patch:
        _lock(patch, when=lambda: bool(written))
        service._run_rewrite("t1", batch, [key], None)
    done, failed = service._rewrites["t1"]["results"]
    assert done["ok"] and not failed["ok"] and failed["message"].startswith("图纸已更新")
    assert "Démolition" in _texts(output)
    assert load_edits(batch) == {key: {"墙体拆除图": EDITS["墙体拆除图"]}}

    service._run_rewrite("t1", batch, [key], None)
    [again] = service._rewrites["t1"]["results"]
    assert again["ok"] and load_edits(batch) == {}
    assert "Démolition" in _texts(output)


def _after_first_write(monkeypatch) -> list:
    """记下写过的记录文件；配合 ``_lock(when=...)`` 模拟「刚写好就被占用」。"""
    real, written = cad_review._write_json, []

    def write_json(path, payload):
        real(path, payload)
        written.append(path)

    monkeypatch.setattr(cad_review, "_write_json", write_json)
    return written


def test_a_lock_right_after_saving_still_reaches_the_memory(batch, monkeypatch):
    remembered = []
    monkeypatch.setattr(review_memory, "remember", lambda pairs, **kw: remembered.append((list(pairs), kw["target_lang"])) or 1)
    key, tasks = _key(batch), _Tasks(batch)
    tasks.payload["state"] = "done"
    service = ReviewEditService(tasks, CadReviewService(tasks))
    written = _after_first_write(monkeypatch)
    with monkeypatch.context() as patch:
        _lock(patch, when=lambda: bool(written))
        assert service.save("t1", key, "天花图", EDITS["天花图"])["pending"] == 2
    [(pairs, target)] = remembered
    assert [pair[:2] for pair in pairs] == [("天花图", EDITS["天花图"])]
    assert pairs[0][2] and target == cad_review.memory_context(batch)["target_lang"] != ""
    assert load_edits(batch) == {key: EDITS}
    assert service.save("t1", key, "天花图", "")["pending"] == 1
    assert service.replace_term_in_task("t1", "Démolition", "Dépose")["pending"] == 1


def test_a_locked_new_record_leaves_the_drawing_alone(batch, tmp_path, monkeypatch):
    key, output = _key(batch), tmp_path / "results" / load_review(batch)["files"][0]["output_name"]
    before, real = output.read_bytes(), Path.read_text

    def read_text(self, *args, **kwargs):
        if self.suffix == ".json" and "xl-cad-rewrite-" in str(self):
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read_text)
        [result] = rewrite_files(batch, [key], converter=None)
    assert not result["ok"] and "占用" in result["message"]
    assert output.read_bytes() == before
    [again] = rewrite_files(batch, [key], converter=None)
    assert again["ok"] and "Démolition" in _texts(output)


def test_a_record_that_cannot_be_written_says_the_drawing_is_updated(batch, tmp_path, monkeypatch):
    key, output = _key(batch), tmp_path / "results" / load_review(batch)["files"][0]["output_name"]

    def refuse(path, payload):
        raise PermissionError(13, "Permission denied", str(path))

    with monkeypatch.context() as patch:
        patch.setattr(cad_review, "_write_json", refuse)
        [result] = rewrite_files(batch, [key], converter=None)
    assert not result["ok"] and result["message"].startswith("图纸已更新")
    assert "Démolition" in _texts(output)
    assert load_edits(batch) == {key: {"墙体拆除图": EDITS["墙体拆除图"]}}


@pytest.mark.parametrize("which", ["edits", "batch", "file"])
def test_a_busy_drawing_record_is_not_answered_as_unavailable(batch, monkeypatch, which):
    """答成「打不开」的话界面会记住，「复核译文」按钮就不见了。"""
    from api.app import create_app

    file_manifest = Path(json.loads(batch.read_text(encoding="utf-8"))["files"][0]["manifest_path"])
    app = create_app()
    tasks = _Tasks(batch)
    app.state.review_edit = ReviewEditService(tasks, CadReviewService(tasks))
    url = "/api/tasks/t1/review-edit/summary"
    with TestClient(app) as client:
        assert client.get(url).json()["available"]
        with monkeypatch.context() as patch:
            _lock(patch, {"edits": EDITS_FILENAME, "batch": batch.name, "file": file_manifest.name}[which])
            answer = client.get(url)
        assert (answer.status_code, answer.json()["reason"]) == (409, "review_record_busy")
        assert "占用" in answer.json()["detail"]
        file_manifest.write_text("{", encoding="utf-8")
        damaged = client.get(url)
    assert damaged.status_code == 200 and not damaged.json()["available"]


def test_broken_edits_without_a_copy_are_not_answered_as_unavailable(batch, monkeypatch):
    def full_disk(_path, _content):
        raise OSError(28, "No space left on device")

    edits = batch.parent / EDITS_FILENAME
    edits.write_bytes(b"{not json")
    tasks = _Tasks(batch)
    service = ReviewEditService(tasks, CadReviewService(tasks))
    with monkeypatch.context() as patch:
        patch.setattr(cad_review, "keep_broken", full_disk)
        with pytest.raises(RecordBusyError, match="备份"):
            service.summary("t1")
    assert edits.read_bytes() == b"{not json"
    assert service.summary("t1")["available"]
