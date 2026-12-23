"""复核译文记录写盘：Windows 上目标文件正被读取时换名被拒，短暂重试后写成。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from core.review_edit import store


def test_retries_when_the_target_is_briefly_locked(tmp_path, monkeypatch):
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError(13, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(store.os, "replace", flaky_replace)
    monkeypatch.setattr(store.time, "sleep", lambda _s: None)
    target = tmp_path / "ledger.json"
    store.write_json(target, {"a": 1})
    assert store.read_json(target) == {"a": 1}
    assert calls["n"] == 3


def test_gives_up_after_a_few_attempts(tmp_path, monkeypatch):
    def locked(src, dst):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(store.os, "replace", locked)
    monkeypatch.setattr(store.time, "sleep", lambda _s: None)
    with pytest.raises(PermissionError):
        store.write_json(tmp_path / "ledger.json", {"a": 1})


def test_reading_waits_for_a_swap_in_progress(tmp_path, monkeypatch) -> None:
    # 反过来：正好碰上换名时 Windows 拒绝读，不能当成没有译文记录
    path = tmp_path / "ledger.json"
    store.write_json(path, {"task_id": "t"})
    real_open, refused = Path.open, []

    def busy_open(self, *args, **kwargs):
        if len(refused) < 3:
            refused.append(self)
            raise PermissionError(13, "Permission denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(store.time, "sleep", lambda _s: None)
    monkeypatch.setattr(Path, "open", busy_open)
    assert store.read_json(path) == {"task_id": "t"}
    assert len(refused) == 3
