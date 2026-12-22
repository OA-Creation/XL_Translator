"""区分大小写的源文件夹（如 WSL）里只差大小写的文件：各记各的。

Windows 上 ``Path`` 相等和 ``os.path.normcase`` 不分大小写；这里在 Linux 上换成同样的规则。
"""

import os
import posixpath
import time
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

import settings as app_settings
from api.pdf_reopen import rebuild_task
from api.task_manager import ApiTask, TranslationTaskManager
from core.file_progress import file_progress_id
from core.formats.pdf import pdf_reopen
from core.formats.pdf.pdf_image_translation import _resume_manifest_files
from core.formats.pdf.pdf_task_report import same_stem_files
from core.formats.pdf.review_edit.pdf_rewrite import _build_detached_result_patch
from core.model_api_identity import TaskApiContext
from core.source_layout import SourceLayout
from core.task_history import TaskHistoryStore
from tests.test_pdf_same_stem_images import _color, _outputs, _rerun, _runner

IMAGES = {"Plan.png": "red", "plan.png": "blue"}


@pytest.fixture
def windows_rules(tmp_path, monkeypatch):
    (tmp_path / "Probe").touch()
    if os.name == "nt" or (tmp_path / "probe").exists():
        pytest.skip("需要区分大小写的磁盘和 POSIX 的 Path")
    flavour = getattr(PurePosixPath, "_flavour", None)
    if hasattr(flavour, "casefold_parts"):  # Python 3.11
        monkeypatch.setattr(flavour, "casefold", str.lower, raising=False)
        monkeypatch.setattr(flavour, "casefold_parts", lambda parts: [part.lower() for part in parts])
    else:  # 3.12 起
        monkeypatch.setattr(PurePosixPath, "_str_normcase", property(lambda self: str(self).lower()), raising=False)
    monkeypatch.setattr(posixpath, "normcase", lambda path: os.fspath(path).lower())
    monkeypatch.setattr("core.model_roles.get_key", lambda *a, **k: "secret")
    assert Path("A") == Path("a")


def test_each_file_keeps_its_own_record_translation_and_id(tmp_path, windows_rules):
    runner = _runner(tmp_path, IMAGES)
    runner._run()
    outputs = _outputs(runner)
    records = [prepared.record for prepared in runner._prepared_files]
    assert [record.relative_path for record in records] == list(IMAGES)
    assert [_color(path) for path in outputs] == list(IMAGES.values())
    assert len({str(path) for path in outputs}) == 2
    # 过程文件在不分大小写的磁盘上也不能撞名；成品交付用独占创建，撞名会改号。
    assert len({record.source_copy_path.casefold() for record in records}) == 2
    assert len({str(prepared.translated_pages_dir).casefold() for prepared in runner._prepared_files}) == 2
    assert len({file_progress_id(record.source_path) for record in records}) == 2
    for index in (1, 0):
        _rerun(runner, index)
    assert [_color(path) for path in _outputs(runner)] == list(IMAGES.values())


def test_folders_differing_only_in_case(tmp_path, windows_rules):
    paths = []
    for folder in ("Dir", "dir"):
        (tmp_path / folder).mkdir()
        paths.append(tmp_path / folder / "a.png")
        paths[-1].touch()
    layout = SourceLayout(paths, tmp_path)
    assert [layout.relative(path).as_posix() for path in paths] == ["Dir/a.png", "dir/a.png"]
    assert len(same_stem_files(layout.relative(path) for path in paths)) == 2
    assert file_progress_id(paths[0]) != file_progress_id(paths[1])


def test_an_ordinary_file_keeps_its_old_id(tmp_path, windows_rules):
    """旧任务记录里存的是不分大小写的编号。"""
    path = tmp_path / "Plan.png"
    path.touch()
    lowered = file_progress_id(str(path).lower())
    assert file_progress_id(path) == lowered


def test_an_old_manifest_with_a_repeated_path_reuses_neither():
    entries = [{"relative_path": "Plan.png"}, {"relative_path": "Plan.png"}, {"relative_path": "b.png"}]
    assert list(_resume_manifest_files({"files": entries})) == ["b.png"]


@pytest.fixture
def start(tmp_path, windows_rules, monkeypatch):
    """像软件那样开始一个图片任务；``during`` 在第一次调用模型时执行。"""
    monkeypatch.setattr(app_settings, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr("api.task_manager.task_api_context_for_page", lambda *a, **k: TaskApiContext(frozenset(), {}))
    managers = []

    def manager():
        managers.append(TranslationTaskManager(history_store=TaskHistoryStore(tmp_path / "history.json")))
        return managers[-1]

    def run(images, during=lambda: None):
        runner = _runner(tmp_path, images)
        generate = runner._image_client.generate_page

        def generate_page(**kwargs):
            if not runner._image_client.calls:
                during()
            return generate(**kwargs)

        runner._image_client.generate_page = generate_page
        tasks = manager()
        monkeypatch.setattr(tasks, "_validate_preflight", lambda *a, **k: None)
        monkeypatch.setattr(tasks, "_scan", lambda *a, **k: list(runner._files))
        monkeypatch.setattr(tasks, "_build_runner", lambda **k: runner)
        task_id = tasks.start_task(surface="pdf", source_path=str(runner._source_root))["task_id"]
        task = tasks._tasks[task_id]
        deadline = time.monotonic() + 30
        while not task.terminal:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        return task

    yield SimpleNamespace(run=run, manager=manager)
    for item in managers:
        item.shutdown()


@pytest.mark.parametrize("change", ["twin deleted", "twin added", "folder unreadable"])
def test_ids_do_not_change_while_the_task_runs(tmp_path, start, monkeypatch, change):
    folder = tmp_path / "images"
    during = {
        "twin deleted": lambda: (folder / "Plan.png").unlink(),  # 第一份已经读完
        "twin added": lambda: (folder / "plan.png").touch(),
        "folder unreadable": lambda: monkeypatch.setattr("os.listdir", refuse),
    }[change]
    listdir = os.listdir

    def refuse(path="."):
        if str(path) == str(folder):
            raise PermissionError(path)
        return listdir(path)

    images = {"Plan.png": "red"} if change == "twin added" else {"Plan.png": "red", "PLAN.png": "blue"}
    seen = {}

    def note_and_change():
        seen.update({str(folder / name): file_progress_id(folder / name) for name in images})
        during()

    task = start.run(images, note_and_change)
    assert {path: file_id for file_id, path in task.file_sources.items()} == seen
    assert [entry["state"] for entry in task.file_progress.values()] == ["generated"] * len(images)
    assert [entry["file_id"] for entry in task.result["file_results"]] == list(seen.values())


def test_an_old_record_keeps_its_ids_when_a_twin_has_appeared(tmp_path, start):
    task = start.run({"Plan.png": "red"})
    old_id = next(iter(task.file_progress))
    for prepared in task.runner._prepared_files:
        del prepared.record.__dict__["file_id"]  # 更新前存盘的状态里没有编号
    pdf_reopen.save(task.runner, task.task_id)
    (tmp_path / "images" / "plan.png").touch()
    assert file_progress_id(tmp_path / "images" / "Plan.png") != old_id

    manager = start.manager()
    reopened = rebuild_task(manager, ApiTask, task.task_id, "Plan.png")
    assert reopened.file_sources == {old_id: str(tmp_path / "images" / "Plan.png")}
    reopened.runner._prepared_files[0].record.document_kind = "scan"
    reopened.runner._rewrite_finished_report(extra_elapsed_sec=0)
    manager._apply_page_action_patch(reopened, reopened.runner.result_patch())
    assert [entry["file_id"] for entry in reopened.result["file_results"]] == [old_id]
    entry, = reopened.file_progress.values()
    assert entry["state"] == "generated" and entry["result"]["document_kind"] == "scan"


def test_a_text_rewrite_after_restart_finds_the_file_by_its_output():
    """重算的编号和记录里的不同，同名文件又不止一份时，按译文位置认。"""
    files = [{"key": key, "name": "Plan.pdf", "path": f"/{key}/Plan.pdf", "output_path": f"/out/{key}.pdf"} for key in "ab"]
    result = {"file_results": [
        {"file_id": f"old-{item['key']}", "name": "Plan.pdf", "output": item["output_path"], "status": "needs_review"}
        for item in files], "issues": [{"file_key": "b"}]}
    patch = _build_detached_result_patch(result, {"files": files}, page_stats_by_file={})
    assert [item["status"] for item in patch["file_results"]] == ["completed", "needs_review"]
