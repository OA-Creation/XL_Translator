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
from core.formats.pdf.pdf_image_translation import ImageModelUnavailableError, PdfFileItem, PdfImageTranslationRunner
from core.formats.pdf.pdf_models import PDF_MANIFEST_FILENAME, PdfPageRecord
from core.model_roles import SOURCE_INDEPENDENT
from core.formats.pdf.pdf_review_page_sync import out_of_step, review_of_reused_page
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
        "route_note": "换了方式", "route_review": True,
    }
    _translate(folder, "a.pdf")
    _change_page(folder, 2, lambda page: page.update(
        doubt, ocr_patch_review_items=[SPOT, "坏"]))
    calls, manifest, _ = _translate(folder, "a.pdf", resume=True)
    assert calls == 0
    page = manifest["files"][0]["pages"][1]
    assert {name: page[name] for name in doubt} == doubt
    assert manifest["files"][0]["status"] == "needs_review"


def _with_review(settings, level):
    settings.pdf.review_level = level
    role = settings.pdf_review_model_role
    role.source_role, role.cloud_provider, role.cloud_model = SOURCE_INDEPENDENT, "custom_openai", "review-model"
    role.cloud_base_url = "https://images.example/v1"
    return settings


@pytest.mark.parametrize("level, saved, kept", [
    ("standard", {"check_notes": [{"kind": "not_reviewed"}]}, ["not_reviewed"]),
    ("strict", {"check_notes": [{"kind": "no_review_model"}]}, ["no_review_model"]),
    ("standard", {}, ["not_reviewed"]),  # drawn while the review was off
    ("standard", {"review_enabled": True}, ["not_reviewed"]),  # the review was given up in a task that had no notes yet
    ("standard", {"review_enabled": True, "review_status": "passed"}, []),
    ("off", {"check_notes": [{"kind": "not_reviewed"}]}, []),
])
def test_a_page_that_was_never_reviewed_still_says_so(folder, monkeypatch, level, saved, kept):
    _translate(folder, "a.pdf")
    _change_page(folder, 2, lambda page: page.update(saved))
    plain = _pdf_settings
    monkeypatch.setitem(globals(), "_pdf_settings", lambda lang: _with_review(plain(lang), level))
    for _again in range(2):  # also when the continued task is continued
        calls, manifest, _ = _translate(folder, "a.pdf", resume=True)
        record = manifest["files"][0]
        assert calls == 0
        others = [] if level == "off" else ["not_reviewed"]  # drawn while the review was off
        assert [[note["kind"] for note in page["check_notes"]] for page in record["pages"]] == [others, kept, others]
        assert record["pages"][1]["review_status"] != "passed"


def test_a_page_that_was_never_reviewed_says_so_again_after_a_task_without_review(folder, monkeypatch):
    _translate(folder, "a.pdf")
    for number in (1, 2, 3):
        _change_page(folder, number, lambda page: page.update(review_enabled=True, review_status="passed"))
    _change_page(folder, 2, lambda page: page.update(check_notes=[{"kind": "not_reviewed"}], review_status="skipped"))
    _change_page(folder, 3, lambda page: page.update(review_enabled=False, review_status="skipped", inplace_written=4))  # a screenshot is never reviewed
    plain = _pdf_settings
    for level, kept in (("off", []), ("standard", ["not_reviewed"])):
        monkeypatch.setitem(globals(), "_pdf_settings", lambda lang, level=level: _with_review(plain(lang), level))
        calls, manifest, _ = _translate(folder, "a.pdf", resume=True)
        assert calls == 0
        assert [[note["kind"] for note in page["check_notes"]] for page in manifest["files"][0]["pages"]] == [[], kept, []]


FIX = {"source": "12", "value": "13", "printed": "21", "source_box": None, "box": [0.1, 0.1, 0.4, 0.2]}


def test_a_corrected_page_is_kept_with_its_corrections_and_doubts(folder):
    _translate(folder, "a.pdf")
    doubt = {"quality_flags": ["number_mismatch"], "quality_message": "数字不一致", "ocr_patch_review_items": [SPOT]}
    _change_page(folder, 2, lambda page: page.update(doubt, corrections=[FIX, "坏", {"value": 3}]))
    hooks = SimpleNamespace(ocr_reader=object(), translate=None)
    for _again in range(2):
        with patch("core.formats.pdf.pdf_image_ocr_patch.process_image_page_with_retries") as repair:
            calls, manifest, _ = _translate(folder, "a.pdf", resume=True, hooks=hooks)
        assert calls == 0
        repair.assert_not_called()  # it would write the number of the source back
        record = manifest["files"][0]
        assert {name: record["pages"][1][name] for name in doubt} == doubt
        assert record["pages"][1]["corrections"] == [FIX]
        assert record["status"] == "needs_review"
        assert record["reviews_attached"] == [2]


@pytest.mark.parametrize("damaged", [5, "坏", [None], [{"value": "13"}], [{**FIX, "box": [1, "2"]}],
                                     [{**FIX, "box": [1, 2, 3, 10 ** 400]}]])
def test_damaged_corrections_do_not_keep_a_page_or_stop_the_task(folder, damaged):
    _translate(folder, "a.pdf")
    _change_page(folder, 2, lambda page: page.update(corrections=damaged, quality_flags=["number_mismatch"]))
    calls, manifest, _ = _translate(folder, "a.pdf", resume=True)
    assert (calls, [page["corrections"] for page in manifest["files"][0]["pages"]]) == (1, [[], [], []])


def test_the_review_page_can_come_back_when_the_mark_is_taken_back(folder):
    _translate(folder, "a.pdf")
    _change_page(folder, 2, lambda page: page.update(checked=True, ocr_patch_review_items=[
        SPOT, {"kind": "number", "box_px": "坏", "src_box_px": [1, 2]}]))
    _, manifest, _ = _translate(folder, "a.pdf", resume=True)
    record = manifest["files"][0]
    assert (record["reviews_attached"], record["reviews_left_out"]) == ([], [2])
    pages = [SimpleNamespace(page_number=2, checked=False)]  # the mark is taken back
    assert out_of_step(SimpleNamespace(**{**record, "pages": pages}))


@pytest.mark.parametrize("lost", ["failed", "picture"])
def test_a_corrected_page_that_must_be_drawn_again_shows_the_corrections(folder, lost):
    _translate(folder, "a.pdf")

    def change(page):
        page["corrections"] = [FIX]
        if lost == "failed":
            _unfinished(page)
        else:
            page["translated_image_path"] = page["translated_image_path"].replace(".png", "_ocr_patched.png")

    _change_page(folder, 2, change)
    asked = []
    draw = _CountingImageClient.generate_page
    with patch.object(_CountingImageClient, "generate_page", lambda self, **kwargs: (
            asked.append(kwargs.get("review_feedback") or ""), draw(self, **kwargs))[1]):
        calls, manifest, _ = _translate(folder, "a.pdf", resume=True)
    assert calls == 1
    assert '"write": "13"' in asked[0]
    assert [page["corrections"] for page in manifest["files"][0]["pages"] if page["page_number"] == 2] == [[FIX]]


@pytest.mark.parametrize("end", ["stop", "fatal"])
def test_corrections_outlive_a_second_interruption(folder, monkeypatch, end):
    _translate(folder, "a.pdf")
    for number in (1, 3):
        _change_page(folder, number, _unfinished)
    _change_page(folder, 3, lambda page: page.update(corrections=[FIX]))

    settings_of = _pdf_settings

    def one_at_a_time(lang):
        settings = settings_of(lang)
        settings.pdf.page_generation_concurrency = 1
        return settings

    monkeypatch.setitem(globals(), "_pdf_settings", one_at_a_time)
    runners, asked = [], []
    start, draw = PdfImageTranslationRunner._run, _CountingImageClient.generate_page
    monkeypatch.setattr(PdfImageTranslationRunner, "_run", lambda self: (runners.append(self), start(self))[1])

    def generate_page(self, **kwargs):
        asked.append('"write": "13"' in (kwargs.get("review_feedback") or ""))
        if end == "stop" and len(asked) == 1:
            runners[-1].stop()  # page 1 is being drawn, page 3 has not started
        if end == "fatal" and len(asked) == 2:
            raise ImageModelUnavailableError("made-up: no balance")
        return draw(self, **kwargs)

    monkeypatch.setattr(_CountingImageClient, "generate_page", generate_page)
    with pytest.raises(IndexError):  # the task does not get done
        _translate(folder, "a.pdf", resume=True)
    assert asked == ([False] if end == "stop" else [False, True])
    asked.clear()
    _, manifest, _ = _translate(folder, "a.pdf", resume=True)
    record = manifest["files"][0]
    assert asked == [True]
    assert [page["corrections"] for page in record["pages"] if page["page_number"] == 3] == [[FIX]]
    assert record["corrections_waiting"] == {}


@pytest.mark.parametrize("damage", [
    {"pages": 5}, {"page_count": float("inf")}, {"corrections_waiting": [1]}, {"corrections_waiting": {"x": [FIX], "2": 5, "9" * 5000: [FIX]}},
])
def test_a_damaged_record_does_not_stop_the_task(folder, damage):
    _translate(folder, "a.pdf")
    path = _newest_manifest(folder)
    data = json.loads(path.read_text("utf-8"))
    data["files"][0].update(damage)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert _translate(folder, "a.pdf", resume=True)[1]["files"][0]["status"] == "completed"


def test_the_review_page_of_a_reused_page_lists_what_the_review_model_found():
    page = PdfPageRecord(page_number=2, source_image_path="source.png", file_name="a.pdf", translated_image_path="page.png",
                         ocr_patch_review_items=[SPOT], review_issues=[
                             {"type": "missing", "location": "表格", "problem": "缺一行",
                              "source_box": [1, 2, 3, 4], "box": "坏"},
                             {"type": "review_request_failed", "problem": "没连上"}])
    issues = review_of_reused_page(page)["issues"]
    assert [(item["id"], item["dst_text"], bool(item.get("from_model"))) for item in issues] == [(1, "", False), (2, "缺一行", True)]
    assert (issues[1]["src_bbox"], issues[1]["dst_bbox"]) == ([1, 2, 3, 4], None)
    page.ocr_patch_review_items = []
    assert len(review_of_reused_page(page)["issues"]) == 1
    page.review_issues = []
    assert review_of_reused_page(page) is None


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
