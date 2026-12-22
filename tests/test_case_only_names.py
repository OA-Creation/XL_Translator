"""区分大小写的源文件夹（如 WSL）里只差大小写的文件：各记各的。

Windows 上 ``Path`` 相等和 ``os.path.normcase`` 不分大小写；这里在 Linux 上换成同样的规则。
"""

import os
import posixpath
from pathlib import Path, PurePosixPath

import pytest

from core.file_progress import file_progress_id
from core.formats.pdf.pdf_image_translation import _resume_manifest_files
from core.formats.pdf.pdf_task_report import same_stem_files
from core.source_layout import SourceLayout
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
