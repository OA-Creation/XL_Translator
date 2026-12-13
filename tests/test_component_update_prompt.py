"""打开软件时的「组件可更新」提示（ui/src/plugin-update-toast.ts）用到的后端：哪些组件装着旧版、只更新这几项。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api import pdf_components_plugin as plugin


@pytest.fixture
def components(monkeypatch):
    """pdf 已是最新，babeldoc 装着旧版，ocr 没装。"""
    infos = {
        "pdf": {"installed": True, "outdated": False},
        "babeldoc": {"installed": True, "outdated": True},
        "ocr": {"installed": False, "outdated": False},
    }
    for item, installer in (("pdf", plugin.pdf_installer), ("babeldoc", plugin.babeldoc_installer),
                            ("ocr", plugin.ocr_installer)):
        monkeypatch.setattr(installer, "installed_info", lambda item=item: dict(infos[item]))
    monkeypatch.setattr(plugin, "missing_items", lambda: ["babeldoc", "ocr"])
    monkeypatch.setattr(plugin, "_item_files", lambda item: (object(),))
    monkeypatch.setattr(plugin, "_item_size", lambda item: {"pdf": 100, "babeldoc": 500, "ocr": 40}[item])
    monkeypatch.setattr(plugin, "_item_running", lambda: "")
    installed: list[str] = []
    monkeypatch.setattr(plugin, "_install_item", lambda item, *, progress, cancel: installed.append(item))
    yield infos, installed
    plugin._ONLY_OUTDATED = False


def test_only_installed_old_versions_count_as_outdated(components):
    infos, _installed = components
    assert plugin.outdated_items() == ["babeldoc"]
    # 没装的不算「可更新」：提示不能变成劝人装新组件
    infos["ocr"]["outdated"] = True
    assert plugin.outdated_items() == ["babeldoc"]


def test_status_lists_outdated_items_and_their_download_size(components):
    status = plugin.status()
    assert status["outdated"] == ["babeldoc"]
    assert status["outdated_bytes"] == 500
    assert status["missing"] == ["babeldoc", "ocr"]


def test_updating_installs_only_the_outdated_items(components, monkeypatch):
    _infos, installed = components
    started: list[int] = []
    monkeypatch.setattr(plugin._JOB, "start", lambda total: started.append(total) or {"running": True})
    plugin.start_install(only_outdated=True)
    assert started == [500]
    plugin._install_all()
    assert installed == ["babeldoc"]          # 没装过的文字识别组件不顺带装

    installed.clear()
    plugin.start_install()                    # 扩展页「全部安装」照旧装上所有缺的
    plugin._install_all()
    assert installed == ["babeldoc", "ocr"]


def test_nothing_to_update_is_one_sentence(components):
    infos, _installed = components
    infos["babeldoc"]["outdated"] = False
    with pytest.raises(ValueError, match="都已是最新版本"):
        plugin.start_install(only_outdated=True)


def test_install_all_route_takes_only_outdated(components, monkeypatch):
    from api.app import create_app

    calls: list[bool] = []
    monkeypatch.setattr(plugin, "start_install", lambda *, only_outdated=False: calls.append(only_outdated) or {})
    client = TestClient(create_app())
    assert client.post("/api/plugins/pdf-components/install-all", json={"only_outdated": True}).status_code == 200
    assert client.post("/api/plugins/pdf-components/install-all", json={}).status_code == 200
    assert calls == [True, False]
