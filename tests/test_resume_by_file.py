"""几份文件的译文放在同一个文件夹（默认「直接放回源文件夹」）：接着翻时按文件找上次的记录（假模型）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import settings as settings_module
from core import call_ledger, process_artifacts
from core.formats.cad.cad_translation import CadPipelineOptions
from core.formats.cad.cad_task_runner import CadTaskRunner
from core.ledger_resume_detection import detect_ledger_previous_output
from core.output_metadata import build_translation_metadata, write_translation_metadata
from core.process_artifacts import ProcessArtifacts
from core.tm_manager import clear_entries
from core.translation_core import resume_ledger
from core.translation_core.resume_ledger import LEDGER_NAME, LedgerWriter
from tests.test_103_w7_preflight_resume import _CountingTranslator, _minimal_dxf
from tests.test_resume_ledger_office import SENT, TEXTS, OfficeTaskCase

OTHER = ["另外一份文件的内容。"]


class AnotherFileInTheSameFolder(OfficeTaskCase):
    """a 停在半路，又翻完了同一个文件夹里的 b：接着翻 a，付过钱的句子一句都不再问。"""

    def setUp(self) -> None:
        super().setUp()
        saved = settings_module.load_settings()
        saved.excel_output.output_mode = saved.word_output.output_mode = "source_folder"
        settings_module.save_settings(saved)

    def _check(self, surface: str, kind: str, suffix: str) -> None:
        first, second = self.tmp / f"a{suffix}", self.tmp / f"b{suffix}"
        for path, texts in ((first, TEXTS), (second, OTHER)):
            if surface == "excel":
                from openpyxl import Workbook

                book = Workbook()
                for row, text in enumerate(texts, start=1):
                    book.active.cell(row=row, column=1, value=text)
                book.save(path)
            else:
                from docx import Document

                document = Document()
                for text in texts:
                    document.add_paragraph(text)
                document.save(path)
        folder = self._output_dir(self._run(surface, first))
        self.assertEqual(Path(folder).resolve(), self.tmp.resolve())  # Windows 的临时目录可能是短路径写法
        self._crash(folder, kind, keep_files=True)
        for path in self.tmp.glob(f"a_*{suffix}"):  # 停下时译文还没写出来
            path.unlink()
        self._run(surface, second)
        clear_entries()
        SENT.clear()
        self._run(surface, first, resume_dir=folder)
        self.assertEqual([text for text in SENT if text in TEXTS], [])

    def test_excel(self) -> None:
        self._check("excel", "excel", ".xlsx")

    def test_word(self) -> None:
        self._check("word", "word", ".docx")


@pytest.fixture
def output(tmp_path, monkeypatch):
    monkeypatch.setattr("settings.APP_DATA_DIR", tmp_path / "app")
    folder = tmp_path / "out"
    folder.mkdir()
    return folder


def _file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _past(output: Path, files: list[Path], status: str | None, answer: str = "", target: str = "en") -> Path:
    run = ProcessArtifacts.create("adapter", output)
    writer = LedgerWriter(run.work_dir / LEDGER_NAME)
    writer.task(surface="text", target_lang=target, files=map(str, files))
    for path in files:
        writer.file(str(path), 2)
        writer.finals("f", {f"{path}": answer or path.stem}, file=str(path))
    if status:
        run.finish(status)
    return run.work_dir


def _run(output: Path, *files: Path, target: str = "en") -> Path | None:
    return process_artifacts.latest_resumable(output, "adapter", having=LEDGER_NAME, files=files, target_lang=target)


def _scan(*files: Path):
    return detect_ledger_previous_output("text", [SimpleNamespace(path=path) for path in files])


@pytest.mark.parametrize("status", ["cancelled", None])
def test_only_a_later_run_of_the_same_file_ends_its_record(output, status):
    a, b = _file(output / "a.txt", "甲"), _file(output / "b.txt", "乙")
    stopped = _past(output, [a], status)
    _past(output, [b], "succeeded")
    assert (_run(output, a), _run(output, b)) == (stopped, None)
    found = _scan(a, b)
    assert found is not None and found["ledger"]["run"] == stopped.name
    assert [item["status"] for item in found["files"]] == ["partial", "none"]
    _past(output, [a], "succeeded")
    assert _run(output, a) is None
    assert _scan(a, b) is None


def test_the_scan_never_offers_a_run_that_will_not_be_read(output):
    a, b = _file(output / "a.txt", "甲"), _file(output / "b.txt", "乙")
    stopped = _past(output, [a], "cancelled")
    empty = ProcessArtifacts.create("adapter", output)
    LedgerWriter(empty.work_dir / LEDGER_NAME).task(surface="text", target_lang="en", files=[str(b)])
    empty.finish("cancelled")
    assert _run(output, a, b) == empty.work_dir
    assert _scan(a, b) is None
    found = _scan(a)
    assert found is not None and found["ledger"]["run"] == _run(output, a).name == stopped.name


def test_same_name_in_another_folder_is_another_file(output):
    one, two = _file(output / "1/a.txt", "甲"), _file(output / "2/a.txt", "乙")
    _past(output, [one], "cancelled")
    assert _run(output, two) is None
    assert _scan(two) is None


def test_a_copy_does_not_end_the_record(output):
    a, copy = _file(output / "a.txt", "甲"), _file(output / "copy.txt", "甲")
    stopped = _past(output, [a], "cancelled")
    _past(output, [copy], "succeeded")
    assert _run(output, a) == stopped


def test_a_moved_file_is_known_by_its_content(output):
    a = _file(output / "a.txt", "甲")
    stopped = _past(output, [a], "cancelled")
    moved = a.rename(output / "moved.txt")
    assert _run(output, moved) == stopped
    # 换成一样大小的别的内容：不是同一份。
    _file(moved, "乙")
    assert _run(output, moved) is None


def test_an_ended_record_stays_ended_when_other_files_come_along(output):
    a, b, c = (_file(output / f"{name}.txt", name) for name in "abc")
    _past(output, [a], "cancelled")
    _past(output, [a, b], "succeeded")
    assert _run(output, a, c) is None


@pytest.mark.parametrize("damaged", ["", '{"k":"ta', '{"k":"task","surface":"text","target":"en","files":[null]}\n'])
def test_a_damaged_newer_record_does_not_hide_the_file(output, damaged):
    a, b = _file(output / "a.txt", "甲"), _file(output / "b.txt", "乙")
    stopped = _past(output, [a], "cancelled")
    broken = _past(output, [b], "cancelled")
    (broken / LEDGER_NAME).write_text(damaged, encoding="utf-8")
    assert _run(output, a) == stopped


def test_old_record_without_stamps_is_matched_by_path_only(output):
    a = _file(output / "a.txt", "甲")
    with patch("core.process_artifacts.content_stamps", return_value=None):
        stopped = _past(output, [a], "cancelled")
    assert _run(output, a) == stopped
    assert _run(output, a.rename(output / "moved.txt")) is None


def test_another_target_language_neither_matches_nor_ends_it(output):
    a = _file(output / "a.txt", "甲")
    stopped = _past(output, [a], "cancelled")
    _past(output, [a], "succeeded", target="fr")
    assert (_run(output, a), _run(output, a, target="fr")) == (stopped, None)
    found = _scan(a)
    assert found is not None and found["target_lang"] == "en"


def test_files_stopped_in_different_runs_use_the_latest_and_release_only_that(output):
    a, b = _file(output / "a.txt", "甲"), _file(output / "b.txt", "乙")
    only_a = _past(output, [a], "cancelled")
    both = _past(output, [a, b], "cancelled")
    with call_ledger.task_ledger():
        run = ProcessArtifacts.create("adapter", output)
        _, replay = resume_ledger.open_for_task(
            run.work_dir, kind="adapter", surface="text", target_lang="en", files=[a, b], resume_output_dir=output
        )
        assert replay is not None
        assert set(replay.totals) == {str(a), str(b)}
        run.finish("succeeded")
    assert _run(output, a, b) is None
    assert process_artifacts._read_metadata(both)["superseded_by"] == run.work_dir.name
    # 文件不完全相同的那次不解除保护，不会被自动清理。
    assert process_artifacts._read_metadata(only_a)["resumable"]


@pytest.mark.parametrize("taken", ["marker", "checkpoint"])
def test_finished_drawing_is_reused_after_another_drawing_in_the_same_folder(output, taken):
    words = {"总平面图": "Site plan", "设计说明": "Design notes"}
    options = CadPipelineOptions(source_lang="zh", target_lang="en", display_mode="translation")

    def run(name: str, *, resume: bool = False, changed: CadPipelineOptions = options) -> list[list[str]]:
        source = output / name
        if not source.exists():
            source.write_text(_minimal_dxf(*words), encoding="utf-8")
        model = _CountingTranslator(words)
        CadTaskRunner(
            [SimpleNamespace(path=source, name=name, format="dxf")], source_root=output, output_dir=output,
            translator=model, options=changed, resume_output_dir=output if resume else None,
        )._run()
        return model.calls

    assert run("a.dxf") and run("b.dxf")
    assert run("a.dxf", resume=True) == []
    # 成品的位置后来给了 b：不能把 b 的译图当成 a 的。
    newest = process_artifacts.find_process_dirs(output, "cad")[0] / ".cad-checkpoint.json"
    (entry,) = json.loads(newest.read_text("utf-8"))["files"].values()
    if taken == "marker":
        assert write_translation_metadata(entry["output_path"], build_translation_metadata(
            surface="cad", source_path=output / "b.dxf", target_lang="en"))
    else:
        run("b.dxf", resume=True)
        newest = process_artifacts.find_process_dirs(output, "cad")[0] / ".cad-checkpoint.json"
        data = json.loads(newest.read_text("utf-8"))
        data["files"][str((output / "b.dxf").resolve())]["output_path"] = entry["output_path"]
        newest.write_text(json.dumps(data), encoding="utf-8")
    assert run("a.dxf", resume=True)
    # 这张最近一次用的是别的设置：不沿用更早那份。
    other = CadPipelineOptions(source_lang="zh", target_lang="fr", display_mode="translation")
    assert run("a.dxf", changed=other)
    assert run("a.dxf", resume=True)
