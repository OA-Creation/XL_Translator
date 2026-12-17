"""插件「过旧」的判断：装好的那一套文件和当前清单不同，也算过旧（以前只比 MANIFEST_VERSION）。

复现：只把 BabelDOC 等上游版本升上去、没给 MANIFEST_VERSION 加一时，已装旧版的用户在插件页看不到「更新」。
"""
from __future__ import annotations

import json

import pytest

from core.formats.pdf import babeldoc_component as babeldoc_component
from core.formats.pdf import babeldoc_component_install as babeldoc_installer
from core.component_download import RemoteFile, files_fingerprint, manifest_fingerprint, record_outdated
from tests.test_babeldoc_component import _fake_sources


def _file(name: str, sha: str) -> RemoteFile:
    return RemoteFile(name, (f"https://x.test/{name}",), 1, sha)


def test_fingerprint_changes_when_any_file_changes_and_ignores_order():
    a, b = _file("babeldoc-0.7.1.whl", "aa"), _file("dep.whl", "bb")
    assert files_fingerprint([a, b]) == files_fingerprint([b, a])
    assert files_fingerprint([a, b]) != files_fingerprint([_file("babeldoc-0.8.2.whl", "cc"), b])
    assert files_fingerprint([a, b]) != files_fingerprint([_file("babeldoc-0.7.1.whl", "zz"), b])
    assert manifest_fingerprint([]) == manifest_fingerprint([])


def test_record_outdated_rules():
    assert record_outdated({"version": "1", "fingerprint": "f1"}, "1", "f1") is False
    assert record_outdated({"version": "1", "fingerprint": "f1"}, "1", "f2") is True
    assert record_outdated({"version": "1", "fingerprint": "f1"}, "2", "f1") is True
    # 加指纹之前写的记录：只比编号，不让每个老用户都重装一遍
    assert record_outdated({"version": "1"}, "1", "f2") is False
    assert record_outdated({"version": "1"}, "2", "f2") is True


@pytest.fixture
def hermetic(monkeypatch, tmp_path):
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path / "app-data"))
    numpy_site = tmp_path / "pdf-component" / "site-packages"
    numpy_site.mkdir(parents=True)
    monkeypatch.setattr(babeldoc_component, "numpy_site_dir", lambda: numpy_site)
    monkeypatch.setattr(babeldoc_component, "probe_in_subprocess", lambda *args: (True, "0.7.1", ""))
    return tmp_path


def test_babeldoc_upstream_bump_without_manifest_version_marks_install_outdated(hermetic, monkeypatch):
    _fake_sources(monkeypatch)
    info = babeldoc_installer.install()
    assert info["outdated"] is False
    record = json.loads((babeldoc_installer.component_root() / "installed.json").read_text(encoding="utf-8"))
    assert record["fingerprint"] == babeldoc_installer.fingerprint()
    # 清单里换了一个 wheel（上游升级），MANIFEST_VERSION 没动
    newer = (_file("babeldoc-0.8.2.whl", "new"),)
    monkeypatch.setattr(babeldoc_installer, "wheel_files", lambda: newer)
    assert babeldoc_installer.installed_info()["outdated"] is True


def test_babeldoc_record_without_fingerprint_compares_babeldoc_version(hermetic, monkeypatch):
    """0.7.1 时装的（记录里没有指纹）：BabelDOC 版本号和清单不同就算过旧，0.7.1 → 0.8.2 时用户会收到提示。"""
    _fake_sources(monkeypatch)
    babeldoc_installer.install()
    path = babeldoc_installer.component_root() / "installed.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("fingerprint")
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(babeldoc_installer, "BABELDOC_VERSION", data["babeldoc"])
    assert babeldoc_installer.installed_info()["outdated"] is False
    monkeypatch.setattr(babeldoc_installer, "BABELDOC_VERSION", "9.9.9")
    assert babeldoc_installer.installed_info()["outdated"] is True


@pytest.mark.parametrize("module_name", ["pdf_component_install", "ppocr_component_install", "ocr_component_install"])
def test_every_installer_records_and_compares_the_fingerprint(module_name, monkeypatch, tmp_path):
    import importlib
    import inspect

    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path / "app-data"))
    module = importlib.import_module(f"core.formats.pdf.{module_name}")
    assert '"fingerprint": fingerprint()' in inspect.getsource(module.install)
    record = {"version": module.MANIFEST_VERSION, "fingerprint": "something-else"}
    current = module.fingerprint()
    assert record_outdated(record, module.MANIFEST_VERSION, current) is bool(current)
