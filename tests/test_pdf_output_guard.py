"""Every write or delete of a delivered PDF, picture or Word copy first keeps what somebody else put there."""
from __future__ import annotations

import errno
import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.formats.pdf import pdf_image_translation as pdf
from core.formats.pdf import pdf_output_publish
from core.formats.pdf.pdf_output_publish import publish_pdf_set
from core import output_guard
from core.output_guard import Content, DeliveredOutputs, replace_output
from core.output_metadata import build_translation_metadata, is_translation_output, write_translation_metadata
from tests.test_pdf_image_translation import _page_review_settings, _png_bytes


def copies(path: Path) -> list[bytes]:
    return [p.read_bytes() for p in path.parent.glob(f"{path.stem}_重画前_*{path.suffix}")]


def write(outputs, target: Path, content: bytes) -> None:
    staged = target.with_name(".staged")
    staged.write_bytes(content)
    replace_output(outputs, staged, target, {"application": "XL_Translator"})


def test_only_foreign_content_is_copied(tmp_path):
    outputs, target = DeliveredOutputs(), tmp_path / "a.pdf"
    write(outputs, target, b"one")
    write(outputs, target, b"two")
    assert copies(target) == []
    target.write_bytes(b"2wo")  # the same length
    write(outputs, target, b"three")
    target.write_bytes(b"edited")
    outputs.remove(target)
    assert sorted(copies(target)) == [b"2wo", b"edited"] and not target.exists()


def test_nothing_is_replaced_or_deleted_when_no_copy_can_be_made(tmp_path, monkeypatch):
    outputs, target = DeliveredOutputs(), tmp_path / "a.pdf"
    target.write_bytes(b"notes")

    def full(source, copy):
        Path(copy).write_bytes(b"no")
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(output_guard.shutil, "copy2", full)
    with pytest.raises(OSError):
        write(outputs, target, b"new")
    with pytest.raises(OSError):
        outputs.remove(target)
    assert target.read_bytes() == b"notes" and copies(target) == []


def test_a_file_that_is_being_saved_is_copied_once_it_is_complete(tmp_path, monkeypatch):
    outputs, target = DeliveredOutputs(), tmp_path / "a.pdf"
    target.write_bytes(b"half")
    copy2, saved = output_guard.shutil.copy2, []

    def copy_during_save(source, copy):
        copy2(source, copy)
        if not saved:
            saved.append(target.write_bytes(b"half and the rest"))

    monkeypatch.setattr(output_guard.shutil, "copy2", copy_during_save)
    write(outputs, target, b"new")
    assert copies(target) == [b"half and the rest"]


@pytest.mark.parametrize("damage", [None, b"{", b'{"written": [1], "kept": 5}'])
def test_the_record_survives_a_restart_and_a_damaged_one_means_unknown(tmp_path, damage):
    record = tmp_path / "task" / "delivered.json"
    outputs, target = DeliveredOutputs(), tmp_path / "a.pdf"
    write(outputs, target, b"one")
    outputs.bind(record)
    if damage:
        record.write_bytes(damage)
    write(DeliveredOutputs(record), target, b"two")
    assert copies(target) == ([b"one"] if damage else [])
    write(outputs, target, b"three")  # the instance of the loaded task sees what the other one wrote
    assert len(copies(target)) == (1 if damage else 0)


@pytest.mark.parametrize("links", [True, False])
def test_first_delivery_is_recorded_as_written_not_as_found(tmp_path, monkeypatch, links):
    if not links:
        def unsupported(*args):
            raise OSError(errno.ENOTSUP, "no hard links")
        monkeypatch.setattr(os, "link", unsupported)
    outputs = DeliveredOutputs()
    staged, targets = [tmp_path / ".1", tmp_path / ".2"], [tmp_path / "a.pdf", tmp_path / "a.docx"]
    for path in staged:
        path.write_bytes(b"ours")
    assert publish_pdf_set(dict(zip(staged, targets, strict=True)), outputs.vouch)
    for path in staged:
        path.unlink()
    assert [outputs.keep(path) for path in targets] == [None, None]
    targets[0].write_bytes(b"ours, with notes")
    outputs.remove(targets[0])
    assert copies(targets[0]) == [b"ours, with notes"]


def test_a_modification_time_that_settles_on_close_is_still_ours(tmp_path, monkeypatch):
    """Without hard links the output is copied; Windows sets its modification time when the file is closed."""
    def unsupported(*args):
        raise OSError(errno.ENOTSUP, "no hard links")

    opened = Path.open

    @contextmanager
    def settle_on_close(path):
        with opened(path, "xb") as handle:
            yield handle
        info = path.stat()
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000))

    monkeypatch.setattr(os, "link", unsupported)
    monkeypatch.setattr(Path, "open", lambda path, mode="r", *args, **kwargs: (
        settle_on_close(path) if mode == "xb" else opened(path, mode, *args, **kwargs)))
    outputs, staged, target = DeliveredOutputs(), tmp_path / ".1", tmp_path / "a.pdf"
    staged.write_bytes(b"ours")
    assert publish_pdf_set({staged: target}, outputs.vouch)
    assert outputs.keep(target) is None


def deliver_by_copy(tmp_path, monkeypatch):
    """Publish one marked file where hard links are not available. Returns what is needed to look at the result."""
    def unsupported(*args):
        raise OSError(errno.ENOTSUP, "no hard links")

    monkeypatch.setattr(os, "link", unsupported)
    outputs, staged, target = DeliveredOutputs(), tmp_path / ".1", tmp_path / "a.pdf"
    staged.write_bytes(b"ours")
    write_translation_metadata(staged, build_translation_metadata(surface="pdf", source_path="s.pdf", target_lang="en"))
    return outputs, staged, target


def test_a_copied_output_is_marked_before_it_has_any_content(tmp_path, monkeypatch):
    outputs, staged, target = deliver_by_copy(tmp_path, monkeypatch)
    copyfileobj, seen = pdf_output_publish.shutil.copyfileobj, []

    def look_first(src, dst, *args):
        seen.append((target.stat().st_size, is_translation_output(target)))
        copyfileobj(src, dst, *args)

    monkeypatch.setattr(pdf_output_publish.shutil, "copyfileobj", look_first)
    assert publish_pdf_set({staged: target}, outputs.vouch)
    assert seen == [(0, True)]
    assert target.read_bytes() == b"ours" and is_translation_output(target)
    assert outputs.keep(target) is None


def test_a_mark_that_counts_as_a_write_is_not_taken_for_an_edit(tmp_path, monkeypatch):
    """Windows sets the modification time when an attribute is written."""
    outputs, staged, target = deliver_by_copy(tmp_path, monkeypatch)
    marked = []

    def mark(path, metadata):
        assert write_translation_metadata(path, metadata)
        os.utime(path, ns=(1, 1))
        marked.append(path)
        return True

    monkeypatch.setattr(pdf_output_publish, "write_translation_metadata", mark)
    assert publish_pdf_set({staged: target}, outputs.vouch)
    assert marked == [target] and outputs.keep(target) is None


def test_a_disk_without_file_attributes_still_gets_the_output(tmp_path, monkeypatch):
    outputs, staged, target = deliver_by_copy(tmp_path, monkeypatch)
    monkeypatch.setattr(pdf_output_publish, "write_translation_metadata", lambda *args: False)
    assert publish_pdf_set({staged: target}, outputs.vouch)
    assert target.read_bytes() == b"ours" and not is_translation_output(target)
    assert outputs.keep(target) is None


def runner_for(tmp_path):
    source = tmp_path / "source.png"
    source.write_bytes(_png_bytes(40, 40))
    return pdf.PdfImageTranslationRunner(
        [pdf.PdfFileItem(path=source, name="source", size_kb=1, page_count=1, source_type=pdf.SOURCE_TYPE_IMAGE)],
        _page_review_settings(tmp_path), source_root=tmp_path, task_logger_enabled=False)


def test_clearing_outputs_before_the_task_goes_on_keeps_edits(tmp_path):
    """Ended while paused, then resumed while the files were being written: finished ones are made again."""
    runner = runner_for(tmp_path)
    record = pdf.PdfFileRecord(name="a", source_path="a", relative_path="a", source_type="pdf", source_copy_path="a")
    paths = [tmp_path / name for name in ("a.pdf", "a_small.pdf", "a_both.pdf")]
    for path in paths:
        write(runner._outputs, path, b"ours")
    paths[0].write_bytes(b"notes")
    record.translated_pdf_path, record.compressed_pdf_path, record.bilingual_pdf_path = map(str, paths)
    runner._clear_generated_pdf_outputs([SimpleNamespace(record=record)])  # type: ignore[list-item]
    assert [copies(path) for path in paths] == [[b"notes"], [], []]
    assert not any(path.exists() for path in paths)


def test_picture_that_changes_format_does_not_replace_a_file_of_the_same_name(tmp_path):
    runner = runner_for(tmp_path)
    prepared = runner._prepare_pdf_files(output_dir=tmp_path / "out", app_managed=False)[0]
    images = [tmp_path / "page.png", tmp_path / "page.jpg"]
    for image in images:
        image.write_bytes(_png_bytes(40, 40))
        prepared.record.pages = [pdf.PdfPageRecord(page_number=1, status="success", source_image_path="",
                                                   file_name="source", translated_image_path=str(image))]
        if image.suffix == ".jpg":
            first = Path(prepared.record.translated_image_path)
            first.write_bytes(b"edited")
            foreign = first.with_suffix(".jpg")
            foreign.write_bytes(b"holiday")
        runner._finalize_file_record(prepared, should_assemble=True)
        assert prepared.record.status == pdf.PDF_OUTPUT_STATE_COMPLETED, prepared.record.error
    assert Path(prepared.record.translated_image_path) == foreign
    assert copies(foreign) == [b"holiday"] and copies(first) == [b"edited"] and not first.exists()


def test_a_long_name_still_gets_a_copy(tmp_path):
    target = tmp_path / ("图" * 80 + ".pdf")
    target.write_bytes(b"one")
    outputs = DeliveredOutputs()
    first = outputs.keep(target)
    target.write_bytes(b"two!")
    second = outputs.keep(target)
    assert first is not None and second is not None
    assert (first.read_bytes(), second.read_bytes(), target.read_bytes()) == (b"one", b"two!", b"two!")


def test_word_copy_added_by_a_later_redraw_is_recorded(tmp_path, monkeypatch):
    runner = runner_for(tmp_path)
    runner._settings.pdf.also_save_word = True
    docx = tmp_path / "work.docx"
    docx.write_bytes(b"word")
    record = pdf.PdfFileRecord(name="a", source_path="a", relative_path="a", source_type="pdf", source_copy_path="a")
    record.word_segments = [{"status": "done", "docx_path": str(docx), "first_page": 1, "last_page": 1}]
    prepared = SimpleNamespace(item=SimpleNamespace(path="a"), translated_pdf_path=tmp_path / "a.pdf")
    runner._document_kinds["a"] = SimpleNamespace(pages=[])  # type: ignore[assignment]
    target = tmp_path / "a.docx"
    for edited in (None, b"my wording"):
        if edited:
            target.write_bytes(edited)
        for _ in range(2):
            runner._save_word_copy(record, prepared)  # type: ignore[arg-type]
            assert target.read_bytes() == b"word" and record.translated_docx_path == str(target)
        assert copies(target) == ([edited] if edited else [])
    record.translated_docx_path = ""
    runner._save_word_copy(record, prepared)  # type: ignore[arg-type]
    assert record.translated_docx_path == "", "a file that is not ours is never replaced"


SAME = 1_700_000_000_000_000_000


def put(path: Path, content: bytes) -> None:
    """Every write in these tests ends in the same tick of the clock."""
    path.write_bytes(content)
    os.utime(path, ns=(SAME, SAME))


def deliver(outputs, target: Path, content: bytes) -> None:
    staged = target.with_name(".staged")
    put(staged, content)
    replace_output(outputs, staged, target)


@pytest.mark.parametrize("restart", [False, True])
def test_two_edited_files_of_the_same_size_and_time_are_both_copied(tmp_path, restart):
    record, paths = tmp_path / "record.json", [tmp_path / "a.pdf", tmp_path / "b.pdf"]
    outputs = DeliveredOutputs(record)
    for path, content in zip(paths, (b"edit A", b"edit B"), strict=True):
        put(path, content)
        outputs = DeliveredOutputs(record) if restart else outputs
        outputs.keep(path)
    assert [copies(path) for path in paths] == [[b"edit A"], [b"edit B"]]
    assert [DeliveredOutputs(record).keep(path) for path in paths] == [None, None]


@pytest.mark.parametrize("first", ["replaced", "linked", "copied"])
def test_an_edit_of_the_same_size_and_time_as_the_delivery_is_copied(tmp_path, monkeypatch, first):
    outputs, target = DeliveredOutputs(), tmp_path / "a.pdf"
    if first == "replaced":
        deliver(outputs, target, b"ours")
    else:
        if first == "copied":
            monkeypatch.setattr(os, "link", lambda *args: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "no links")))
        put(tmp_path / ".1", b"ours")
        assert publish_pdf_set({tmp_path / ".1": target}, outputs.vouch)
        (tmp_path / ".1").unlink()
    assert outputs.keep(target) is None
    put(target, b"mine")
    deliver(outputs, target, b"next")
    assert copies(target) == [b"mine"] and target.read_bytes() == b"next"


def test_an_edit_right_after_the_replacement_is_never_recorded_as_ours(tmp_path, monkeypatch):
    outputs, target, replace = DeliveredOutputs(), tmp_path / "a.pdf", os.replace

    def replace_and_edit(source, path):
        replace(source, path)
        put(Path(path), b"mine")

    monkeypatch.setattr(os, "replace", replace_and_edit)
    deliver(outputs, target, b"ours")
    monkeypatch.undo()
    outputs.remove(target)
    assert copies(target) == [b"mine"]


def test_a_copy_only_counts_while_it_still_holds_the_same_content(tmp_path):
    outputs, target = DeliveredOutputs(), tmp_path / "a.pdf"
    put(target, b"edit")
    copy = outputs.keep(target)
    assert copy is not None and outputs.keep(target) is None
    put(copy, b"else")
    assert outputs.keep(target) is not None
    assert sorted(copies(target)) == [b"edit", b"else"]


def test_a_result_made_from_an_edited_file_is_only_as_safe_as_the_copy_of_what_was_read(tmp_path):
    outputs, target, staged = DeliveredOutputs(), tmp_path / "a.pdf", tmp_path / ".staged"
    deliver(outputs, target, b"ours")
    ours = Content.of(target)
    put(target, b"mine")
    for base, content, known in ((ours, b"new1", True), (Content.of(target), b"new2", False)):
        put(staged, content)
        outputs.carry_over(Content.of(staged), base)
        assert (outputs.keep(staged) is None) is known
        for copy in tmp_path.glob("*_重画前_*"):
            copy.unlink()


def test_content_is_read_only_when_size_and_time_match(tmp_path, monkeypatch):
    outputs, target, read = DeliveredOutputs(), tmp_path / "a.pdf", []
    deliver(outputs, target, b"ours")
    digest = output_guard.content_digest
    monkeypatch.setattr(output_guard, "content_digest", lambda path: read.append(path.name) or digest(path))
    assert outputs.keep(target) is None and read == ["a.pdf"]
    read.clear()
    put(target, b"longer than ours")
    copy2 = output_guard.shutil.copy2
    monkeypatch.setattr(output_guard.shutil, "copy2", lambda *args: (copy2(*args), read.append("copied")))
    assert outputs.keep(target) is not None and read[0] == "copied"


def test_a_file_whose_content_cannot_be_checked_is_copied_or_left_alone(tmp_path, monkeypatch):
    outputs, target, digest = DeliveredOutputs(), tmp_path / "a.pdf", output_guard.content_digest
    deliver(outputs, target, b"ours")
    calls = []

    def fails_once(path):
        calls.append(path)
        return "" if len(calls) == 1 else digest(path)

    monkeypatch.setattr(output_guard, "content_digest", fails_once)
    assert outputs.keep(target) is not None and copies(target) == [b"ours"]
    monkeypatch.setattr(output_guard, "content_digest", lambda path: "")
    with pytest.raises(OSError):
        outputs.remove(target)
    assert target.read_bytes() == b"ours" and copies(target) == [b"ours"]


def test_a_record_without_digests_means_unknown(tmp_path):
    record, target = tmp_path / "record.json", tmp_path / "a.pdf"
    put(target, b"ours")
    record.write_text(json.dumps({"written": [[4, SAME]], "kept": [[4, SAME, str(target), 4]]}), encoding="utf-8")
    assert DeliveredOutputs(record).keep(target) is not None
    assert DeliveredOutputs(record).keep(target) is None


def test_a_save_while_the_earlier_copy_is_checked_is_noticed(tmp_path, monkeypatch):
    outputs, target, digest = DeliveredOutputs(), tmp_path / "a.pdf", output_guard.content_digest
    put(target, b"edit1")
    copy = outputs.keep(target)
    saved = []

    def save_meanwhile(path):
        result = digest(path)
        if path == copy and not saved:
            saved.append(target.write_bytes(b"a later edit"))
        return result

    monkeypatch.setattr(output_guard, "content_digest", save_meanwhile)
    outputs.remove(target)
    assert saved and sorted(copies(target)) == [b"a later edit", b"edit1"]


@pytest.mark.parametrize("links", [True, False])
def test_an_edit_before_the_first_delivery_is_recorded_is_copied(tmp_path, monkeypatch, links):
    outputs, staged, target = DeliveredOutputs(), tmp_path / ".1", tmp_path / "a.pdf"
    put(staged, b"ours")
    link, utime = os.link, os.utime

    def edit():
        target.write_bytes(b"mine")
        utime(target, ns=(SAME, SAME))

    def link_and_edit(source, path):
        if not links:
            raise OSError(errno.ENOTSUP, "no links")
        link(source, path)
        edit()

    def settle_and_edit(path, **times):
        utime(path, **times)
        edit()

    monkeypatch.setattr(os, "link", link_and_edit)
    monkeypatch.setattr(os, "utime", settle_and_edit)
    assert publish_pdf_set({staged: target}, outputs.vouch)
    monkeypatch.undo()
    outputs.remove(target)
    assert copies(target) == [b"mine"]


def test_content_that_changes_while_it_is_read_is_not_recognised(tmp_path, monkeypatch):
    target, digest = tmp_path / "a.pdf", output_guard.content_digest
    put(target, b"ours")

    def read_then_change(path):
        result = digest(path)
        path.write_bytes(b"changed")
        return result

    monkeypatch.setattr(output_guard, "content_digest", read_then_change)
    assert Content.of(target).digest == ""


def test_a_file_that_is_swapped_while_it_is_checked_is_checked_again(tmp_path, monkeypatch):
    outputs, target, digest = DeliveredOutputs(), tmp_path / "a.pdf", output_guard.content_digest
    deliver(outputs, target, b"ours")
    swapped, is_file = [], Path.is_file

    def move_away(path):
        result = digest(path)
        if not swapped:
            swapped.append(path.rename(tmp_path / "away"))
        return result

    def put_in_place(path):
        if path == target and swapped and not is_file(path):
            target.write_bytes(b"new version")
        return is_file(path)

    monkeypatch.setattr(output_guard, "content_digest", move_away)
    monkeypatch.setattr(Path, "is_file", put_in_place)
    assert outputs.keep(target) is not None
    monkeypatch.undo()
    assert copies(target) == [b"new version"]


@pytest.mark.parametrize("moment", ["before copying", "after copying"])
def test_a_file_that_is_swapped_while_it_is_copied_is_copied_again(tmp_path, monkeypatch, moment):
    outputs, target, copy2 = DeliveredOutputs(), tmp_path / "a.pdf", output_guard.shutil.copy2
    put(target, b"edit")
    swapped, is_file = [], Path.is_file

    def copy_and_move_away(source, copy):
        if swapped:
            return copy2(source, copy)
        if moment == "after copying":
            copy2(source, copy)
        swapped.append(target.rename(tmp_path / "away"))
        if moment == "before copying":
            copy2(source, copy)

    def put_in_place(path):
        if path == target and swapped and not is_file(path):
            target.write_bytes(b"new version")
        return is_file(path)

    monkeypatch.setattr(output_guard.shutil, "copy2", copy_and_move_away)
    monkeypatch.setattr(Path, "is_file", put_in_place)
    assert outputs.keep(target) is not None
    monkeypatch.undo()
    assert copies(target) == [b"new version"]


@pytest.mark.parametrize("known", [True, False])
def test_a_file_that_was_taken_away_during_the_check_is_not_taken_for_missing(tmp_path, monkeypatch, known):
    """The other program's new version may arrive the moment after, and would then be replaced without a copy."""
    outputs, target, digest = DeliveredOutputs(), tmp_path / "a.pdf", output_guard.content_digest
    (deliver(outputs, target, b"ours") if known else put(target, b"edit"))

    def move_away(path):
        result = digest(path)
        if target.exists():
            target.rename(tmp_path / "away")
        return result

    monkeypatch.setattr(output_guard, "content_digest", move_away)
    with pytest.raises(OSError, match="正在被其他程序写入"):
        outputs.keep(target)
    assert copies(target) == []
    assert outputs.keep(target) is None, "a file that was gone from the start needs no copy"
