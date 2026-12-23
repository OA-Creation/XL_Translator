"""续译一打开就断：上次付过钱的回答已经在新记录里，再续不重付（假模型）。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from core import call_ledger, process_artifacts
from core.process_artifacts import ProcessArtifacts
from core.tm_manager import clear_entries
from core.translation_core import resume_ledger
from core.translation_core.resume_ledger import LEDGER_NAME, LedgerWriter, file_progress, load
from tests.test_resume_ledger_office import GONE, QUOTA, SENT, TEXTS, OfficeTaskCase


class StoppedRightAfterOpening(OfficeTaskCase):
    def _source(self, surface: str) -> Path:
        folder = self.tmp / f"src-{surface}"
        folder.mkdir()
        if surface == "excel":
            from openpyxl import Workbook

            book = Workbook()
            for row, text in enumerate(TEXTS, start=1):
                book.active.cell(row=row, column=1, value=text)
            book.save(folder / "a.xlsx")
        else:
            from docx import Document

            document = Document()
            for text in TEXTS:
                document.add_paragraph(text)
            document.save(folder / "a.docx")
        return folder

    def _check(self, surface: str, broken: str) -> None:
        source = self._source(surface)
        QUOTA["out"] = True
        self._run(surface, source)
        clear_entries()
        for _ in range(2):  # 连着断两次
            previous = self._previous(surface, source)
            with patch(broken, side_effect=RuntimeError("断了")):
                self._run(surface, source, resume_dir=previous["selected_dir"])
        QUOTA["out"] = False
        SENT.clear()
        self._run(surface, source, resume_dir=self._previous(surface, source)["selected_dir"])
        self.assertEqual([text for text in SENT if text in TEXTS], [GONE])

    def _previous(self, surface: str, source: Path) -> dict:
        """扫描照样弹「继续上次翻译」，段数和断之前一样。"""
        scanned = self.client.post("/api/sources/scan", json={"surface": surface, "path": str(source)}).json()
        previous = scanned["previous_output"]
        self.assertIsNotNone(previous, scanned)
        self.assertEqual((previous["ledger"]["done"], previous["ledger"]["left"]), (len(TEXTS) - 1, 1))
        return previous

    def test_excel(self) -> None:
        self._check("excel", "core.translation_core.task_flow.TaskCoreFlow.translate")

    def test_word(self) -> None:
        self._check("word", "core.translation_core.task_flow.TaskCoreFlow.translate")


@pytest.fixture
def output(tmp_path, monkeypatch):
    monkeypatch.setattr("settings.APP_DATA_DIR", tmp_path / "app")
    return tmp_path / "out"


def _open(output: Path, run: ProcessArtifacts):
    return resume_ledger.open_for_task(
        run.work_dir, kind="cad", surface="cad", target_lang="en", files=["a.dxf"], resume_output_dir=output
    )


def test_everything_is_carried_as_soon_as_the_record_opens(output):
    first = ProcessArtifacts.create("cad", output)
    writer = LedgerWriter(first.work_dir / LEDGER_NAME)
    writer.file("a.dxf", 4)
    for value in ("一", "二"):
        writer.answer("f", "问过两次", value, marked=("<g1>一</g1>", {}) if value == "一" else None, lang="en", eligible=True)
    writer.finals("f", {"定稿": "Final"}, {"定稿": ("m", 1)}, {"定稿": "sig"}, file="a.dxf")
    writer.hold("f", ["带标记"])
    first.finish("cancelled")
    before = load([first.work_dir / LEDGER_NAME])

    second = ProcessArtifacts.create("cad", output)
    with call_ledger.task_ledger() as ledger:
        ledger.attach(second.work_dir)
        _open(output, second)
    after = load([second.work_dir / LEDGER_NAME])
    assert (after.answers, after.finals, after.held, after.totals) == (
        before.answers, before.finals, before.held, before.totals)
    assert file_progress(second.work_dir / LEDGER_NAME) == {"a.dxf": (4, 1)}


@pytest.mark.parametrize("fails", ["write", "replace"])
def test_a_copy_that_cannot_be_written_never_replaces_the_old_record(output, monkeypatch, fails):
    first = ProcessArtifacts.create("cad", output)
    LedgerWriter(first.work_dir / LEDGER_NAME).answer("f", "a", "A")
    first.finish("cancelled")
    second = ProcessArtifacts.create("cad", output)
    with monkeypatch.context() as patched:
        if fails == "write":  # 任务那一行写得进，抄旧记录时磁盘满
            real = Path.open

            def full(path, *args, **kwargs):
                if path.name.startswith(LEDGER_NAME) and args[:1] == ("a",) and path.exists():
                    raise OSError(28, "No space left on device")
                return real(path, *args, **kwargs)

            patched.setattr(Path, "open", full)
        else:
            patched.setattr(Path, "replace", lambda *_args: (_ for _ in ()).throw(PermissionError("被占用")))
        with call_ledger.task_ledger() as ledger:
            ledger.attach(second.work_dir)
            writer, replay = _open(output, second)
    writer.answer("f", "b", "B")  # 这次不记，也不建出一份残缺的
    assert replay.take("f", "a")[0] == "A"
    assert not list(second.work_dir.glob(f"{LEDGER_NAME}*"))
    second.finish("cancelled")
    assert process_artifacts.latest_resumable(output, "cad", having=LEDGER_NAME) == first.work_dir


@pytest.mark.parametrize("status", ["cancelled", "failed", None])
def test_a_run_cut_before_its_record_exists_is_passed_over(output, status):
    """输出在同一个文件夹时，刚开始就断的那次还没有记录：要读更早那份，不能当成没有。"""
    first = ProcessArtifacts.create("excel", output)
    LedgerWriter(first.work_dir / LEDGER_NAME).answer("f", "a", "A")
    first.finish("cancelled")
    second = ProcessArtifacts.create("excel", output)
    if status:
        second.finish(status)
    assert process_artifacts.latest_resumable(output, "excel", having=LEDGER_NAME) == first.work_dir
    third = ProcessArtifacts.create("excel", output)
    third.finish("succeeded")
    assert process_artifacts.latest_resumable(output, "excel", having=LEDGER_NAME) is None


def test_void_keeps_answers_another_page_has_not_used_yet(tmp_path):
    old, new = LedgerWriter(tmp_path / "old.jsonl"), LedgerWriter(tmp_path / "new.jsonl")
    for value in ("第一页的", "第二页的"):
        old.answer("f", "a", value)
    replay = load([old.path])
    replay.carry(new)
    replay.settle("f", "a", replay.take("f", "a"))
    new.void("f", ["a"])
    replay.keep_unused(new, "f", ["a"])
    assert [entry[0] for entry in load([new.path]).answers["f"]["a"]] == ["第二页的"]
