"""每周插件上游检查（scripts/component_upstream_check.py）和 BabelDOC 清单生成脚本的升版本保护。不联网。"""
from __future__ import annotations

import pytest

from scripts import babeldoc_component_manifest as generator
from scripts import component_upstream_check as check


@pytest.fixture
def fake_upstream(monkeypatch):
    latest = {"babeldoc": "0.9.0", "onnxruntime": "9.9.9", "numpy": "9.9.9", "tesseract": "5.5.3"}

    def pypi(name):
        return latest.get(name, "0.0.1")

    monkeypatch.setattr(check, "_pypi_latest", pypi)
    monkeypatch.setattr(check, "_conda_latest", lambda name: latest[name])
    return latest


def test_reads_pins_from_every_component_manifest():
    pinned = {(component, name): version for component, name, version in check._pinned()}
    from core.formats.pdf.babeldoc_component_manifest import BABELDOC_VERSION
    from core.formats.pdf.ppocr_component_install import ONNXRUNTIME_VERSION

    assert pinned[("段落重排组件", "babeldoc")] == BABELDOC_VERSION
    assert pinned[("文字识别组件（PP-OCR）", "onnxruntime")] == ONNXRUNTIME_VERSION
    assert ("PDF 处理组件", "pymupdf") in pinned
    assert ("PDF 处理组件", "pdf2docx") in pinned


def test_newer_held_and_current(fake_upstream):
    rows = {row["package"]: row for row in check.check()}
    assert rows["babeldoc"]["status"] == "newer"
    assert rows["onnxruntime"]["status"] == "held" and "macOS 12" in rows["onnxruntime"]["note"]
    assert rows["numpy"]["status"] == "held"
    assert rows["pymupdf"]["status"] == "current"   # 上游比我们旧（假数据 0.0.1）也不算新版
    assert rows["tesseract"]["status"] == "current"


def test_tesseract_is_held_because_no_user_can_install_it(fake_upstream):
    fake_upstream["tesseract"] = "9.9.9"
    row = {row["package"]: row for row in check.check()}["tesseract"]
    assert row["status"] == "held" and "PP-OCR" in row["note"]


def test_a_hold_on_one_version_ends_with_the_next(fake_upstream):
    fake_upstream["rapidocr"] = "3.10.1"
    assert {row["package"]: row for row in check.check()}["rapidocr"]["status"] == "held"
    fake_upstream["rapidocr"] = "3.10.2"
    assert {row["package"]: row for row in check.check()}["rapidocr"]["status"] == "newer"


def test_one_lookup_failing_does_not_stop_the_rest(monkeypatch, fake_upstream):
    def pypi(name):
        if name == "rapidocr":
            raise OSError("boom")
        return fake_upstream.get(name, "0.0.1")

    monkeypatch.setattr(check, "_pypi_latest", pypi)
    rows = {row["package"]: row for row in check.check()}
    assert rows["rapidocr"]["status"] == "error"
    assert rows["babeldoc"]["status"] == "newer"
    assert "没查到" in check.markdown(list(rows.values()))


def test_pypi_latest_skips_prereleases_and_yanked(monkeypatch):
    releases = {"1.0.0": [{"yanked": False}], "1.2.0": [{"yanked": True}], "1.3.0rc1": [{"yanked": False}],
                "1.1.0": [{"yanked": False}], "1.4.0": []}
    monkeypatch.setattr(check, "_get_json", lambda url: {"releases": releases})
    assert check._pypi_latest("x") == "1.1.0"


def test_generator_refuses_when_babeldoc_changes_a_hand_filled_asset():
    model = "doclayout_yolo_docstructbench_imgsz1024.onnx"
    size, sha256, sha3 = generator.ASSET_SHA256[model]
    assert generator._hand_filled(model, sha3) == (size, sha256)
    with pytest.raises(SystemExit, match="ASSET_SHA256"):
        generator._hand_filled(model, "0" * 64)


def test_generator_version_bump_rewrites_only_the_constant(tmp_path, monkeypatch):
    script = tmp_path / "gen.py"
    script.write_text('X = 1\nBABELDOC_VERSION = "0.8.2"\nY = "BABELDOC_VERSION = 1"\n', encoding="utf-8")
    monkeypatch.setattr(generator, "__file__", str(script))
    monkeypatch.setattr(generator, "BABELDOC_VERSION", "0.8.2")
    generator._set_babeldoc_version("0.9.0")
    assert script.read_text(encoding="utf-8") == 'X = 1\nBABELDOC_VERSION = "0.9.0"\nY = "BABELDOC_VERSION = 1"\n'
    assert generator.BABELDOC_VERSION == "0.9.0"
    with pytest.raises(SystemExit):
        generator._set_babeldoc_version("latest; rm -rf /")
