"""「复核译文」 writes a page where it is now, after comparison pages came and went, or not at all."""
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.formats.pdf import pdf_reopen
from core.formats.pdf.pdf_vector import find_cjk_font
from core.formats.pdf.review_edit import output_slots, pdf_rewrite
from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name
from core.output_guard import DeliveredOutputs
from core.review_edit import number_redraw, store
from core.review_edit.number_choices import Changes, recover_interrupted
from core.review_edit.rewrite import RewriteError
from tests import test_review_edit_pdf_rewrite as base

fitz = pytest.importorskip("fitz")
pytestmark = pytest.mark.skipif(not find_cjk_font(), reason="no CJK font on this machine")
TASK = "slots"
FIRST = {"Plan de toiture": "屋面平面图", "Chambre froide positive": "冷藏间", "Escalier de secours": "疏散楼梯"}
THIRD = {"Mur coupe feu": "防火墙大样", "Local technique principal": "主设备机房", "Cuve de stockage": "储水箱"}


def four_pages(path):
    """Text, scan, text, scan."""
    with fitz.open() as doc:
        for labels in (FIRST, None, THIRD, None):
            width, height = base.A2 if labels else base.A4
            page = doc.new_page(width=width, height=height)
            if labels:
                page.draw_line((40, 200), (width - 40, 200), color=(1, 0, 0))
                for i, label in enumerate(labels):
                    page.insert_text((60, 120 + 30 * i), label, fontsize=14)
            else:
                pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), 0)
                pix.clear_with(200)
                page.insert_image(page.rect, pixmap=pix)
        doc.save(path)


class Task(base.PdfReviewRewriteTests):
    __test__ = False


@pytest.fixture
def task(monkeypatch):
    monkeypatch.setenv(env_name(SCAN_NUMBER_CONFIRM), "1")
    case = Task()
    case.setUp()
    labels = {**FIRST, **THIRD}
    try:
        runner, prepared, *_ = case._run_mixed_pdf_task(
            task_id=TASK, write_source=four_pages, bilingual=True,
            translate=lambda texts, _prompt: {text: labels.get(text, text) for text in texts})
        runner._settings.pdf.image_review_pages = True
        yield SimpleNamespace(case=case, runner=runner, record=prepared.record,
                              manager=SimpleNamespace(live_pdf_runner=lambda _task: runner))
    finally:
        case.tearDown()
        case.doCleanups()


def rerun(task, page, *, doubts):
    """Generate one scanned page again. With doubts, its new image gets a comparison page."""
    runner, record = task.runner, task.record
    process = runner._process_prepared_pages

    def generate(prepared, **kwargs):
        process(prepared, **kwargs)
        if doubts:
            new = next(p for p in record.pages if p.page_number == page)
            runner.__dict__.setdefault("_image_page_reviews", {})[str(record.source_path), page] = {
                "source_page": page, "label": "", "src_image": new.source_image_path, "dst_image": new.translated_image_path,
                "attempts": 1, "issues": [{"id": 1, "severity": "error", "src_bbox": None, "src_uncertain": True,
                                           "dst_bbox": None, "src_text": "A", "dst_text": "B"}]}

    with patch.object(runner, "_process_prepared_pages", generate), patch("core.model_roles.get_key", return_value="x"):
        runner.rerun_page(relative_path=record.relative_path, page_number=page)
        runner._rerun_thread.join()
    return runner._rerun_error


def track(task, *numbers):
    """As after a number redraw of these pages: each change is one, with everything put back on failure."""
    task.runner._restore_numbers = lambda *_args: False
    task.runner._number_changes = Changes(TASK)
    task.runner.__dict__["_number_versions"] = {(task.record.relative_path, number) for number in numbers}


def edit(task, text, source="Mur coupe feu"):
    key, row = base._find_row(store.load_ledger(TASK), source)
    store.save_edits(TASK, {key: {row["key"]: text}})
    return pdf_rewrite.rewrite(TASK, task_manager=task.manager)


def pages(path):
    with fitz.open(path) as doc:
        return ["".join(page.get_text().split()) for page in doc]


def outputs(task):
    return [Path(getattr(task.record, name)) for name in ("translated_pdf_path", "compressed_pdf_path", "bilingual_pdf_path")]


def check(task, count, slot, text):
    """The text of page 3 is there once, in its own place, in every output."""
    for path in outputs(task):
        shown = pages(path)
        assert [i for i, page in enumerate(shown) if text in page] == [min(slot, 2) if path == outputs(task)[2] else slot]
        assert "防火墙大样" not in "".join(shown) and "屋面平面图" in shown[0]
    assert len(pages(outputs(task)[0])) == count


@pytest.mark.parametrize("tracked", [False, True])
def test_a_rewrite_follows_comparison_pages_that_come_go_and_return(task, tracked):
    if tracked:
        track(task, 2, 4)
    assert rerun(task, 2, doubts=True) == ""
    edit(task, "防火墙甲")
    check(task, 5, 3, "防火墙甲")
    assert rerun(task, 2, doubts=False) == ""
    assert rerun(task, 4, doubts=True) == ""  # as many pages as before, in other places
    edit(task, "防火墙乙")
    check(task, 5, 2, "防火墙乙")
    task.runner.restore_previous_page(relative_path=task.record.relative_path, page_number=2)
    edit(task, "防火墙丙")
    check(task, 6, 3, "防火墙丙")


def as_made_by_v11_4_2(task):
    """No digests, no record of what was written, and nothing left to regenerate a page with."""
    path = output_slots.replay_path(TASK)
    replay = json.loads(path.read_text(encoding="utf-8"))
    for entry in replay["files"].values():
        del entry["output_digest"], entry["compressed_digest"]
    store.write_json(path, replay)
    store.delivered_path(TASK).unlink()
    pdf_reopen.forget(TASK)
    task.manager.live_pdf_runner = lambda _task: None


@pytest.mark.parametrize("old_version", [False, True])
def test_a_record_that_is_out_of_step_is_refused_with_what_can_still_be_done(task, old_version):
    assert rerun(task, 2, doubts=True) == ""
    old = output_slots.replay_path(TASK).read_bytes()
    rerun(task, 2, doubts=False)
    rerun(task, 4, doubts=True)
    output_slots.replay_path(TASK).write_bytes(old)  # same number of pages: only the text can tell
    if old_version:
        as_made_by_v11_4_2(task)
    before = [path.read_bytes() for path in outputs(task)]
    for source in ("Mur coupe feu", "Plan de toiture"):
        with pytest.raises(RewriteError, match="第 3 页的译文不在记录的位置.*旧版软件.*重新翻译这个文件.*导出 Excel.*没有改动") as refused:
            edit(task, "改过", source)
        assert "手动改过" not in str(refused.value)
        assert ("重新生成一次再试" in str(refused.value)) is not old_version
    assert [path.read_bytes() for path in outputs(task)] == before
    if not old_version:
        assert rerun(task, 4, doubts=True) == ""
        edit(task, "防火墙甲")
        check(task, 5, 2, "防火墙甲")


def test_a_healthy_old_task_is_rewritten_by_its_text_every_time(task):
    as_made_by_v11_4_2(task)
    for text in ("防火墙甲", "防火墙乙"):
        edit(task, text)
        check(task, 4, 2, text)
        entry, = json.loads(output_slots.replay_path(TASK).read_text(encoding="utf-8"))["files"].values()
        assert not {"output_digest", "compressed_digest"} & set(entry)


@pytest.mark.parametrize("copy", [0, 1])
def test_a_file_let_through_by_its_text_is_not_trusted_afterwards(task, copy):
    """An earlier version is put back. The page that is out of place has no text to compare, so it must stay refused."""
    rerun(task, 2, doubts=True)
    earlier = task.case.root / "earlier.pdf"
    shutil.copy2(outputs(task)[copy], earlier)
    rerun(task, 2, doubts=False)
    rerun(task, 4, doubts=True)
    ledger = store.load_ledger(TASK)
    for row in ledger["files"][0]["rows"]:
        if row["page"] == 3:
            row["origin"], row["kept"] = "ocr", True
    store.update_ledger(TASK, ledger)
    shutil.copy2(earlier, outputs(task)[copy])  # with its time, so it is known as written here
    edit(task, "屋面甲", "Plan de toiture")
    before = pages(outputs(task)[copy])
    assert "屋面甲" in before[0]
    if copy == 0:
        with pytest.raises(RewriteError, match="第 3 页"):
            edit(task, "防火墙甲")
    else:
        assert any("压缩版" in line and "没有更新" in line for line in edit(task, "防火墙甲").log_lines)
        assert "防火墙甲" in pages(outputs(task)[0])[2]
    assert pages(outputs(task)[copy]) == before


def test_an_unreadable_compressed_copy_does_not_hold_up_the_other(task):
    outputs(task)[1].write_bytes(b"broken")
    assert any("压缩版" in line and "没有更新" in line for line in edit(task, "防火墙甲").log_lines)
    assert outputs(task)[1].read_bytes() == b"broken" and "防火墙甲" in pages(outputs(task)[0])[2]


def test_a_record_that_cannot_be_updated_ends_rewrites_not_the_rerun(task):
    with patch.object(output_slots, "write_json", side_effect=OSError(28, "disk full")):
        assert rerun(task, 2, doubts=True) == ""
    before = [path.read_bytes() for path in outputs(task)]
    with pytest.raises(RewriteError):
        edit(task, "防火墙甲")
    assert [path.read_bytes() for path in outputs(task)] == before


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("tracked", [False, True])
def test_killed_around_the_update_of_the_record(task, tracked, after):
    if tracked:
        track(task, 2)
    roots = [store.task_dir(TASK), outputs(task)[0].parent]
    before = [path.read_bytes() for path in outputs(task)]
    update, died = task.runner._save_output_slots, []

    def die(*args):
        if after:
            update(*args)
        for i, root in enumerate(roots):  # what a process killed here leaves behind
            shutil.copytree(root, task.case.root / f"kill{i}")
        died.append(True)
        raise OSError("stop")

    with patch.object(task.runner, "_save_output_slots", die):
        rerun(task, 2, doubts=True)
    assert died
    for i, root in enumerate(roots):
        shutil.rmtree(root)
        shutil.copytree(task.case.root / f"kill{i}", root)
    with patch.object(number_redraw, "owner_alive", return_value=False):
        recover_interrupted()
    task.manager.live_pdf_runner = lambda _task: None
    if tracked:
        assert [path.read_bytes() for path in outputs(task)] == before
    if tracked or after:
        edit(task, "防火墙甲")
        check(task, 4 if tracked else 5, 2 if tracked else 3, "防火墙甲")
    else:
        with pytest.raises(RewriteError, match="现在有 5 页，记录是 4 页.*中断") as refused:
            edit(task, "防火墙甲")
        assert "重新生成一次再试" not in str(refused.value)


def test_a_task_opened_again_keeps_its_record_in_step(task):
    runner = task.runner
    runner._save_output_slots = runner._output_slots_path = None
    pdf_reopen.saved_run(TASK).install(runner)
    task.record = runner._prepared_files[0].record
    assert rerun(task, 2, doubts=True) == ""
    entry, = json.loads(output_slots.replay_path(TASK).read_text(encoding="utf-8"))["files"].values()
    assert entry["output_page_count"] == 5 and entry["pages"]["3"]["output_page_index"] == 3


def places(**slots):
    return {"pages": {number[1:]: {"output_page_index": slot} for number, slot in slots.items()}}


def test_an_untouched_output_is_written_without_comparing_any_text(task):
    with patch.object(output_slots, "misplaced_page", side_effect=AssertionError):
        edit(task, "防火墙甲")
        edit(task, "防火墙乙")  # the update itself renews what is on record
        assert rerun(task, 2, doubts=True) == ""
        edit(task, "防火墙丙")
    check(task, 5, 3, "防火墙丙")


def test_words_kept_in_the_picture_are_not_looked_for():
    rows = {"a": {"page": 1, "translation": "屋面总图"}, "b": {"page": 2, "translation": "总长 3260 毫米，见图 615"}}
    rows |= {f"n{n}": {"page": 1, "source": n, "translation": n, "kept": True, "origin": "ocr"} for n in ("3260", "615")}
    output = ["屋面总图", "总长 3260 毫米，见图 615"]
    assert output_slots.misplaced_page(output, places(p1=0, p2=1), rows, {}, [1]) is None
    rows["a"]["origin"], rows["a"]["applied"] = "ocr", store.KEEP_SOURCE  # nothing of this page is left to find
    assert output_slots.misplaced_page(["", output[1]], places(p1=0, p2=1), rows, {}, [1]) == 1


def test_a_heading_repeated_on_an_unrecorded_page_is_no_proof():
    rows, output = {"a": {"page": 2, "translation": "结构设计"}}, ["", "结构设计", "结构设计 防火墙大样", ""]
    assert output_slots.misplaced_page(output, places(p2=1), rows, {}, [2]) is None
    assert output_slots.misplaced_page(output, places(p2=2), rows, {}, [2]) == 2
    assert output_slots.misplaced_page(["结构设计", "结构设计"], places(p2=1), rows, {}, [2]) == 2, "a draw is refused"


def test_an_older_compressed_copy_is_left_alone_and_said_to_be_old(task):
    assert rerun(task, 2, doubts=True) == ""
    compressed, runner = outputs(task)[1], task.runner
    build = runner._build_pdf_set

    def without_compressed(prepared, *args):
        build(prepared, *args)
        return False, False

    kept = compressed.read_bytes()
    with patch.object(runner, "_build_pdf_set", without_compressed), \
         patch.object(DeliveredOutputs, "remove", side_effect=PermissionError("open")):
        rerun(task, 2, doubts=False)
        rerun(task, 4, doubts=True)  # as many pages as the old copy
    compressed.write_bytes(kept)
    for text in ("防火墙甲", "防火墙乙"):
        assert any("压缩版" in line and "没有更新" in line for line in edit(task, text).log_lines)
        assert compressed.read_bytes() == kept
        assert text in pages(outputs(task)[0])[2]


def test_a_page_order_changed_by_hand_is_refused_and_named(task):
    with fitz.open(outputs(task)[0]) as doc:
        doc.move_page(2, 0)
        moved = doc.tobytes()
    outputs(task)[0].write_bytes(moved)
    with pytest.raises(RewriteError, match="手动改过.*放回原处.*重新翻译这个文件.*没有改动"):
        edit(task, "防火墙甲")
    assert outputs(task)[0].read_bytes() == moved


def test_an_undo_left_over_is_finished_before_the_records_are_read(task):
    track(task, 2)
    changes = task.runner._number_changes
    path = output_slots.replay_path(TASK)
    backup = path.with_name(f".{path.name}.{'0' * 32}.before-numbers")
    shutil.copy2(path, backup)
    changes.begin(task.record.relative_path, 2, {path: backup}, set())
    path.write_text(path.read_text(encoding="utf-8").replace('"output_page_count": 4', '"output_page_count": 9'), encoding="utf-8")
    edit(task, "防火墙甲")
    check(task, 4, 2, "防火墙甲")
