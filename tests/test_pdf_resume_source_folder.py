"""PDF 译文放回源文件夹（默认）时接着翻：画好的页直接用，不再请求图像模型（假模型数次数）。"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core import process_artifacts
from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner
from core.formats.pdf.pdf_models import PDF_MANIFEST_FILENAME
from core.resume_detection import detect_previous_output
from core.task_runner import DoneMsg, LogMsg
from tests.test_pdf_resume import (
    _CountingImageClient,
    _drain_all,
    _pdf_settings,
    _png_bytes,
    _tree_fingerprint,
    _write_source_pdf,
)

PAGES = 3


@pytest.fixture(autouse=True)
def _own_app_data(tmp_path, monkeypatch):
    monkeypatch.setattr(process_artifacts, "APP_DATA_DIR", tmp_path / "app-data")


@pytest.fixture
def folder(tmp_path) -> Path:
    root = tmp_path / "docs"
    root.mkdir()
    return root


def _translate(root: Path, *names: str, resume: bool = False, lang: str = "en", hooks: object = None) -> tuple[int, dict, str]:
    """返回（请求图像模型几次, 这次的清单, 日志）。"""
    for name in names:
        if not (root / name).exists():
            _write_source_pdf(root / name, PAGES)
    settings = _pdf_settings(lang)
    settings.pdf_output.output_mode = "source_folder"
    client = _CountingImageClient(_png_bytes(1200, 1600))
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=root / name, name=Path(name).stem, size_kb=1.0, page_count=PAGES) for name in names],
        settings, source_root=root, image_client=client, task_logger_enabled=False,
        resume_output_dir=str(root) if resume else None, page_text_hooks=hooks,
    )
    with patch("core.model_roles.get_key", return_value="secret"):
        runner._run()
    messages = _drain_all(runner)
    done = [item for item in messages if isinstance(item, DoneMsg)][-1]
    assert Path(done.output_dir) == root
    logs = "\n".join(item.message for item in messages if isinstance(item, LogMsg))
    return client.calls, json.loads(Path(done.manifest_path).read_text(encoding="utf-8")), logs


def _newest_manifest(root: Path) -> Path:
    return process_artifacts.find_process_dirs(root, "pdf")[0] / PDF_MANIFEST_FILENAME


def _change_page(root: Path, number: int, change: Callable[[dict], None]) -> None:
    path = _newest_manifest(root)
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data["files"][0]["pages"][number - 1])
    path.write_text(json.dumps(data), encoding="utf-8")


def _unfinished(page: dict) -> None:
    page.update(status="placeholder", placeholder=True)


def _scan(root: Path, *names: str, lang: str = "en") -> dict | None:
    return detect_previous_output(
        "pdf", [{"path": str(root / name)} for name in names], [root], None, lang, output_mode="source_folder"
    )


def test_only_the_missing_page_is_drawn_again(folder):
    assert _translate(folder, "a.pdf")[0] == PAGES
    _change_page(folder, 2, _unfinished)
    found = _scan(folder, "a.pdf")
    assert found is not None
    assert (found["summary"]["partial"], found["summary"]["page_done"], found["summary"]["page_total"]) == (1, 2, 3)
    previous = _newest_manifest(folder).parent
    before = {**_tree_fingerprint(previous), **_tree_fingerprint(folder)}
    calls, manifest, _ = _translate(folder, "a.pdf", resume=True)
    assert calls == 1
    assert [page["status"] for page in manifest["files"][0]["pages"]] == ["success"] * PAGES
    assert Path(manifest["files"][0]["translated_pdf_path"]).is_file()
    after = {**_tree_fingerprint(previous), **_tree_fingerprint(folder)}
    assert {name: after[name] for name in before if name != process_artifacts.METADATA_FILENAME} == {
        name: value for name, value in before.items() if name != process_artifacts.METADATA_FILENAME}
    # 再接着翻：带过来的页也算画好的。
    assert _translate(folder, "a.pdf", resume=True)[0] == 0


def test_pages_drawn_before_any_output_was_written_are_offered(folder):
    _, manifest, _ = _translate(folder, "a.pdf")
    Path(manifest["files"][0]["translated_pdf_path"]).unlink()
    _change_page(folder, 3, _unfinished)
    found = _scan(folder, "a.pdf")
    assert found is not None and found["summary"]["page_done"] == 2
    _write_source_pdf(folder / "b.pdf", PAGES)
    assert _scan(folder, "b.pdf") is None


def test_each_file_continues_its_own_latest_run(folder):
    _translate(folder, "a.pdf")
    _change_page(folder, 1, _unfinished)
    _translate(folder, "b.pdf")
    _change_page(folder, 2, _unfinished)
    _change_page(folder, 3, _unfinished)
    _translate(folder, "c.pdf")
    _translate(folder, "a.pdf", lang="fr")
    found = _scan(folder, "a.pdf", "b.pdf")
    assert found is not None and [item["page_done"] for item in found["files"]] == [2, 1]
    assert _translate(folder, "a.pdf", "b.pdf", resume=True)[0] == 1 + 2


def test_changed_source_is_translated_in_full(folder):
    _translate(folder, "a.pdf")
    source = folder / "a.pdf"
    source.write_bytes(source.read_bytes().replace(b"%PDF-1.7", b"%PDF-1.6", 1) + b"\n")
    found = _scan(folder, "a.pdf")
    assert found is not None and found["summary"]["diverged"] == 1
    calls, _, logs = _translate(folder, "a.pdf", resume=True)
    assert calls == PAGES
    assert "无法确认源文件与上次一致" in logs


def test_no_previous_run_translates_in_full(folder):
    calls, _, logs = _translate(folder, "a.pdf", resume=True)
    assert calls == PAGES
    assert "无法读取上次输出文件夹中的进度记录" in logs


SPOT = {"kind": "number", "text": "12", "reason": "数字需核对", "box_px": [1, 2, 3, 4]}


@pytest.mark.parametrize("doubt", [
    {"quality_flags": ["number_mismatch"], "quality_message": "数字不一致", "ocr_patch_review_items": [SPOT]},
    {"review_status": "failed", "review_issues": [{"message": "缺一行"}]},
    {"status": "emergency_normalized", "emergency_ratio_normalized": True, "error": "比例已修正"},
])
def test_a_page_marked_fine_is_kept_with_its_mark(folder, doubt):
    _translate(folder, "a.pdf")
    _change_page(folder, 2, lambda page: page.update(doubt))
    assert _scan(folder, "a.pdf")["summary"]["page_done"] == 2  # 没看过的疑点页照旧重画
    _change_page(folder, 2, lambda page: page.update(checked=True))
    calls, manifest, _ = _translate(folder, "a.pdf", resume=True)
    assert calls == 0
    page = manifest["files"][0]["pages"][1]
    assert page["checked"] is True
    assert {name: page[name] for name in doubt} == doubt
    assert manifest["files"][0]["status"] != "needs_review"


def test_open_doubts_stay_on_a_reused_page(folder):
    doubt = {
        "ocr_patch_review_items": [SPOT], "inplace_untranslated": 3, "inplace_overflow": 1, "inplace_answered": 5,
        "inplace_review_items": [{"kind": "untranslated", "text": "句子", "reason": "未获得译文"}],
        "route_note": "换了方式", "route_review": True, "corrections": [{"source": "12", "text": "13"}],
    }
    _translate(folder, "a.pdf")
    _change_page(folder, 2, lambda page: page.update(
        doubt, ocr_patch_review_items=[SPOT, "坏"]))
    calls, manifest, _ = _translate(folder, "a.pdf", resume=True)
    assert calls == 0
    page = manifest["files"][0]["pages"][1]
    assert {name: page[name] for name in doubt} == doubt
    assert manifest["files"][0]["status"] == "needs_review"


def test_a_page_marked_fine_is_not_repaired_again(folder):
    _translate(folder, "a.pdf")
    _change_page(folder, 2, lambda page: page.update(
        checked=True, quality_flags=["number_mismatch"], quality_message="数字不一致", ocr_patch_review_items=[SPOT]))
    approved = Path(json.loads(_newest_manifest(folder).read_text("utf-8"))["files"][0]["pages"][1]["translated_image_path"])
    hooks = SimpleNamespace(ocr_reader=object(), translate=None)
    with patch("core.formats.pdf.pdf_image_ocr_patch.process_image_page_with_retries") as repair:
        _, manifest, _ = _translate(folder, "a.pdf", resume=True, hooks=hooks)
    repair.assert_not_called()
    page = manifest["files"][0]["pages"][1]
    assert Path(page["translated_image_path"]).read_bytes() == approved.read_bytes()
    assert (page["checked"], page["ocr_patch_review_items"]) == (True, [SPOT])


def test_a_missing_approved_picture_is_drawn_again(folder):
    _translate(folder, "a.pdf")
    _change_page(folder, 2, lambda page: page.update(
        checked=True, translated_image_path=page["translated_image_path"].replace(".png", "_ocr_patched.png")))
    assert _translate(folder, "a.pdf", resume=True)[0] == 1


@pytest.mark.parametrize("pages", [
    [], 5, ["坏"], [{"status": []}], [{"status": "success", "quality_flags": 1}],
], ids=["none", "number", "text", "status", "flags"])
def test_a_later_run_without_usable_pages_does_not_hide_the_finished_ones(folder, pages):
    _translate(folder, "a.pdf")
    _change_page(folder, 2, _unfinished)
    first = _newest_manifest(folder)
    _translate(folder, "a.pdf")
    path = _newest_manifest(folder)
    assert path != first
    data = json.loads(path.read_text("utf-8"))
    data["files"][0].update(status="failed", pages=pages)
    path.write_text(json.dumps(data), encoding="utf-8")
    found = _scan(folder, "a.pdf")
    assert found is not None and found["summary"]["page_done"] == 2
    assert _translate(folder, "a.pdf", resume=True)[0] == 1


def test_an_approved_picture_is_found_after_the_store_moved(folder, tmp_path, monkeypatch):
    _translate(folder, "a.pdf")
    page = json.loads(_newest_manifest(folder).read_text("utf-8"))["files"][0]["pages"][1]
    drawn = Path(page["translated_image_path"])
    patched = drawn.with_name("page_0002_ocr_patched.png")
    drawn.rename(patched)
    _change_page(folder, 2, lambda page: page.update(checked=True, translated_image_path=str(patched)))
    shutil.move(tmp_path / "app-data", tmp_path / "moved")
    monkeypatch.setattr(process_artifacts, "APP_DATA_DIR", tmp_path / "moved")
    assert _translate(folder, "a.pdf", resume=True)[0] == 0


def test_old_package_inside_the_source_folder_is_not_used(folder):
    """旧版把清单和页图存在输出文件夹里：扫描和执行都不用它。"""
    _translate(folder, "a.pdf")
    process = _newest_manifest(folder).parent
    shutil.copytree(process / "_pdf_pages", folder / "_pdf_pages")
    shutil.copy2(process / PDF_MANIFEST_FILENAME, folder / PDF_MANIFEST_FILENAME)
    _change_page(folder, 2, _unfinished)
    assert _scan(folder, "a.pdf")["summary"]["page_done"] == 2
    shutil.rmtree(process)
    assert _scan(folder, "a.pdf")["summary"]["page_done"] is None
    calls, _, logs = _translate(folder, "a.pdf", resume=True)
    assert calls == PAGES
    assert "与本次重叠" in logs
