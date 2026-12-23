"""登记文件、记忆库暂时读不了（Windows 上被占用、磁盘一时出错）时，不能当成空的或坏的，再写回去盖掉用户的数据。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import extension_install_job as jobs
from api.app import create_app
from api.surfaces import all_surfaces, unregister_surface
from core import adapter_install, busy_files, tm_manager
from core.adapter_install import RegistryBusyError
from tests.test_adapter_install import KEY, isolated, make_package  # noqa: F401 - 夹具

OTHER = {"id": "other", "version": "2.0.0", "label": {"zh": "别的"}, "dir": "other/2.0.0-abc"}


@pytest.fixture
def registry(isolated: Path, monkeypatch) -> Path:  # noqa: F811 - 夹具
    monkeypatch.setattr(busy_files, "_is_windows", lambda: True)
    monkeypatch.setattr(busy_files, "_sleep", lambda _s: None)
    busy_files._read_gave_up.clear()
    path = isolated / "plugins" / "adapters" / "installed.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema": 1, "adapters": {"other": OTHER}}), encoding="utf-8")
    return path


def _lock(monkeypatch, path: Path, *, times: int | None = None, when=lambda: True) -> None:
    """``when()`` 为真时前 ``times`` 次读被拒；``None`` 是一直被拒。"""
    seen: list[int] = []

    def refuse(real):
        def read(self, *args, **kwargs):
            if self == path and when():
                seen.append(1)
                if times is None or len(seen) <= times:
                    raise PermissionError(13, "Permission denied", str(self))
            return real(self, *args, **kwargs)

        return read

    monkeypatch.setattr(Path, "read_bytes", refuse(Path.read_bytes))
    monkeypatch.setattr(Path, "read_text", refuse(Path.read_text))


def _installed(path: Path) -> dict[str, str]:
    return {key: value["version"] for key, value in json.loads(path.read_bytes())["adapters"].items()}


def _registered() -> set[str]:
    return {surface.key for surface in all_surfaces()}


def test_a_short_lock_keeps_the_other_extensions(registry, tmp_path, monkeypatch):
    package = make_package(tmp_path / "linetext")
    with monkeypatch.context() as patch:
        _lock(patch, registry, times=2)
        adapter_install.install(package, confirmed=True)
    assert _installed(registry) == {"other": "2.0.0", "linetext": "1.0.0"}


def test_a_lasting_lock_changes_nothing(registry, tmp_path, monkeypatch):
    package = make_package(tmp_path / "linetext")
    before = registry.read_bytes()
    with monkeypatch.context() as patch:
        _lock(patch, registry)
        with pytest.raises(RegistryBusyError):
            adapter_install.install(package, confirmed=True)
        with pytest.raises(RegistryBusyError):
            adapter_install.uninstall("other")
    assert registry.read_bytes() == before
    assert [path.name for path in registry.parent.iterdir()] == ["installed.json"]


def test_a_lock_right_after_installing_is_still_a_success(registry, tmp_path, monkeypatch):
    before = registry.read_bytes()
    with monkeypatch.context() as patch:
        real = Path.read_bytes
        _lock(patch, registry, when=lambda: real(registry) != before)
        jobs.install_and_activate(make_package(tmp_path / "linetext"), active_surfaces=frozenset)
    assert KEY in _registered() and _installed(registry) == {"other": "2.0.0", "linetext": "1.0.0"}


def test_an_uninstall_that_cannot_finish_keeps_the_type(registry, tmp_path, monkeypatch):
    jobs.install_and_activate(make_package(tmp_path / "linetext"), active_surfaces=frozenset)
    with monkeypatch.context() as patch:
        _lock(patch, registry, when=lambda: KEY not in _registered())
        # 清单同时也读不了：放回原来的类型，不靠再读磁盘。
        patch.setattr(adapter_install, "installed_adapters", lambda: pytest.fail("不该再读磁盘"))
        with pytest.raises(RegistryBusyError):
            jobs.uninstall_and_deactivate("linetext", active_surfaces=frozenset)
    assert KEY in _registered() and "linetext" in _installed(registry)


def test_the_app_starts_and_the_page_says_busy(registry, tmp_path, monkeypatch):
    adapter_install.install(make_package(tmp_path / "linetext"), confirmed=True)
    unregister_surface(KEY)
    with monkeypatch.context() as patch:
        _lock(patch, registry)
        with TestClient(create_app()) as client:
            listed = client.get("/api/extensions/installed")
            removed = client.post("/api/extensions/linetext/uninstall")
            preview = client.post("/api/extensions/preview", json={"path": str(tmp_path / "linetext")})
    for response in (listed, removed, preview):
        assert response.status_code == 409 and response.json()["reason"] == "extension_registry_busy"
        # 也可能是没有读取权限，等多久都没用：要写明文件在哪、怎么处理。
        assert str(registry) in response.json()["detail"] and "移走" in response.json()["detail"]
    assert _installed(registry) == {"other": "2.0.0", "linetext": "1.0.0"}


@pytest.fixture
def memory(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "tm.db"
    monkeypatch.setattr(tm_manager, "DB_PATH", path)
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", tmp_path / "backups")
    tm_manager.init_db()
    tm_manager.insert_manual_entry("墙体", "Mur", "zh-fr")
    return path


def test_a_memory_that_cannot_be_opened_for_a_moment_is_kept(memory):
    # 记忆库文件本身读得到，但 SQLite 打不开旁边的 -wal：真的 SQLITE_CANTOPEN。
    for sidecar in tm_manager.db_sidecar_paths(memory):
        sidecar.unlink(missing_ok=True)
    blocker = memory.with_name("tm.db-wal")
    blocker.mkdir()
    assert tm_manager.get_schema_status()["state"] == "unreadable"
    with pytest.raises(tm_manager.TmSchemaError, match="原样保留"):
        tm_manager.init_db()
    blocker.rmdir()
    tm_manager.init_db()
    assert tm_manager.count_entries() == 1
    assert not (memory.parent / "backups" / "tm").exists()


@pytest.mark.parametrize(
    ("name", "state"),
    [("SQLITE_IOERR_READ", "unreadable"), ("SQLITE_READONLY", "unreadable"), ("SQLITE_PROTOCOL", "unreadable"),
     ("SQLITE_ERROR", "unusable")],
)
def test_only_failed_access_counts_as_unreadable(memory, monkeypatch, name, state):
    def refuse(*_args, **_kwargs):
        error = sqlite3.OperationalError("boom")
        error.sqlite_errorcode = getattr(sqlite3, name)
        raise error

    monkeypatch.setattr(tm_manager.sqlite3, "connect", refuse)
    assert tm_manager._inspect_db()[0] == state


def test_running_out_of_memory_does_not_replace_the_memory(memory, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise MemoryError

    monkeypatch.setattr(tm_manager.sqlite3, "connect", refuse)
    assert tm_manager._inspect_db()[0] == "unreadable"


def test_moving_the_unreadable_registry_away_is_a_way_out(registry, tmp_path, monkeypatch):
    package = make_package(tmp_path / "linetext")
    with monkeypatch.context() as patch:
        _lock(patch, registry)
        with pytest.raises(RegistryBusyError):
            adapter_install.install(package, confirmed=True)
    registry.rename(registry.with_name("moved.json"))
    adapter_install.install(package, confirmed=True)
    assert _installed(registry) == {"linetext": "1.0.0"}


def test_a_memory_that_is_not_a_database_is_still_rebuilt(memory):
    for sidecar in tm_manager.db_sidecar_paths(memory):
        sidecar.unlink(missing_ok=True)
    memory.write_bytes(b"x" * 4096)
    assert tm_manager.get_schema_status()["state"] == "unusable"
