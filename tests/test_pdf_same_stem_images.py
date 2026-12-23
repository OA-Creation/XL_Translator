"""同一批里只差扩展名的图片：每份记录指着自己的译图，过程页图也不互相覆盖。"""

import io
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image

import core.formats.pdf.pdf_image_translation as pdf_module
from core.formats.pdf.pdf_image_translation import (
    PDF_OUTPUT_STATE_COMPLETED,
    SOURCE_TYPE_IMAGE,
    PdfFileItem,
    PdfImageTranslationRunner,
)
from core.formats.pdf.pdf_page_snapshot import restored_page_image_path
from core.output_metadata import is_translation_output
from core.task_runner import LogMsg
from tests.test_pdf_image_translation import _drain_messages, _page_review_settings

COLORS = {"red": (255, 0, 0), "blue": (0, 0, 255), "green": (0, 128, 0)}


def _paint(path: Path, color: str) -> Path:
    kind = {".png": "PNG", ".jpg": "JPEG", ".webp": "WEBP", ".bmp": "BMP"}[path.suffix.lower()]
    Image.new("RGB", (1200, 1600), color).save(path, format=kind)
    return path


def _color(path: str | Path) -> str:
    with Image.open(path) as image:
        pixel = image.convert("RGB").getpixel((600, 800))
    return min(COLORS, key=lambda name: sum(abs(a - b) for a, b in zip(COLORS[name], pixel, strict=True)))


class EchoClient:
    """Answers with the picture it was given, so a translation shows whose source it came from."""

    def __init__(self) -> None:
        self.format = "PNG"
        self.calls = 0

    def generate_page(self, *, source_image_path, **_kwargs) -> bytes:
        self.calls += 1
        with Image.open(source_image_path) as image:
            buffer = io.BytesIO()
            image.convert("RGB").save(buffer, format=self.format)
        return buffer.getvalue()


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setattr("core.model_roles.get_key", lambda *a, **k: "secret")


def _runner(root: Path, images: dict[str, str], **options) -> PdfImageTranslationRunner:
    source_root = root / "images"
    source_root.mkdir(exist_ok=True)
    settings = _page_review_settings(root)
    settings.pdf.page_retry_attempts = 0
    items = [
        PdfFileItem(path=_paint(source_root / name, color), name=Path(name).stem, size_kb=1.0, page_count=1,
                    source_type=SOURCE_TYPE_IMAGE)
        for name, color in images.items()
    ]
    return PdfImageTranslationRunner(
        items, settings, source_root=source_root, image_client=EchoClient(), task_logger_enabled=False, **options)


def _outputs(runner: PdfImageTranslationRunner) -> list[Path]:
    records = [prepared.record for prepared in runner._prepared_files]
    assert [record.status for record in records] == [PDF_OUTPUT_STATE_COMPLETED] * len(records), [r.error for r in records]
    return [Path(record.translated_image_path) for record in records]


def _rerun(runner: PdfImageTranslationRunner, index: int) -> None:
    runner.rerun_page(relative_path=runner._prepared_files[index].record.relative_path, page_number=1)
    deadline = time.monotonic() + 20
    while runner.page_rerun_state()["active"]:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert runner.page_rerun_state()["error"] == ""


@pytest.mark.parametrize("images", [
    {"plan.png": "red", "plan.jpg": "blue"},
    {"plan.png": "red", "plan.jpg": "blue", "plan.webp": "green"},
    {"Plan.png": "red", "plan.jpg": "blue"},
])
def test_each_record_points_at_its_own_translation(tmp_path, images):
    runner = _runner(tmp_path, images)
    runner._run()
    outputs = _outputs(runner)
    assert [path.is_file() for path in outputs] == [True] * len(images)
    assert [_color(path) for path in outputs] == list(images.values())


def test_an_image_and_a_pdf_with_the_same_name_keep_their_own_pages(tmp_path):
    runner = _runner(tmp_path, {"plan.png": "red"})
    pdf = tmp_path / "images" / "PLAN.pdf"
    Image.new("RGB", (1224, 1584), "blue").save(pdf, format="PDF", resolution=144.0)
    runner._files.append(PdfFileItem(path=pdf, name="PLAN", size_kb=1.0, page_count=1))
    runner._settings.pdf.translation_route = "image"
    runner._run()
    pages = [prepared.record.pages[0] for prepared in runner._prepared_files]
    assert [_color(page.source_image_path) for page in pages] == ["red", "blue"]
    assert [_color(page.translated_image_path) for page in pages] == ["red", "blue"]


@pytest.mark.parametrize("first, second", [("PNG", "JPEG"), ("JPEG", "PNG")])
def test_redraw_in_another_format_leaves_the_other_file_alone(tmp_path, first, second):
    """plan.png's redraw may come back as the very format, and name, of plan.jpg's translation."""
    runner = _runner(tmp_path, {"plan.png": "red", "plan.jpg": "blue"})
    runner._run()
    before = _outputs(runner)
    client = runner._image_client
    client.format = "JPEG"
    _rerun(runner, 1)
    other = _outputs(runner)[1]
    assert other.suffix == ".jpg"
    for kind in (first, second):
        client.format = kind
        _rerun(runner, 0)
        mine, theirs = _outputs(runner)
        assert theirs == other and mine != other
        assert (_color(mine), _color(theirs)) == ("red", "blue")
        # Only the two current files stay: nothing orphaned, nothing copied aside.
        assert {p for p in other.parent.iterdir() if p.suffix in {".png", ".jpg"}} == {mine, theirs}
    assert before[0].parent == other.parent


def test_redraw_keeps_both_names(tmp_path):
    runner = _runner(tmp_path, {"plan.png": "red", "plan.jpg": "blue"})
    runner._run()
    before = _outputs(runner)
    for index in (0, 1, 0):
        _rerun(runner, index)
    assert _outputs(runner) == before
    assert [_color(path) for path in before] == ["red", "blue"]


def test_a_file_already_in_the_output_folder_is_neither_renamed_nor_replaced(tmp_path):
    out = tmp_path / "out_翻译输出_20261222_100000"
    out.mkdir()
    runner = _runner(tmp_path, {"plan.png": "red", "plan.jpg": "blue"}, batch_output_dir=str(out))
    mine = out / "plan_简体中文.png"
    mine.write_bytes(b"mine")
    runner._run()
    outputs = _outputs(runner)
    assert mine.read_bytes() == b"mine"
    assert [path.name for path in outputs] == ["plan_简体中文_R1.png", "plan_简体中文_R2.png"]
    assert [_color(path) for path in outputs] == ["red", "blue"]


@pytest.mark.parametrize("links", [True, False])
def test_a_name_taken_at_the_last_moment_is_skipped(tmp_path, monkeypatch, links):
    """Another task writes the chosen name between choosing it and delivering."""
    if not links:
        monkeypatch.setattr("core.formats.pdf.pdf_output_publish.os.link", _no_links)
    publish = pdf_module.publish_pdf_set
    taken: list[Path] = []

    def late(outputs, vouch=None):
        if not taken:
            taken.append(next(iter(outputs.values())))
            taken[0].write_bytes(b"theirs")
        return publish(outputs, vouch)

    monkeypatch.setattr(pdf_module, "publish_pdf_set", late)
    runner = _runner(tmp_path, {"plan.png": "red"})
    runner._run()
    (output,) = _outputs(runner)
    assert taken[0].read_bytes() == b"theirs" and output != taken[0]
    assert _color(output) == "red"
    assert is_translation_output(output) and runner._outputs.keep(output) is None


def _no_links(*_args):
    raise OSError("no hard links")


def test_two_tasks_delivering_into_one_folder_at_once(tmp_path):
    out = tmp_path / "out_翻译输出_20261222_100000"
    out.mkdir()
    colors = list(COLORS)
    runners = []
    for color in colors:
        (tmp_path / color).mkdir()
        runners.append(_runner(tmp_path / color, {"plan.png": color}, batch_output_dir=str(out)))
    with ThreadPoolExecutor(len(runners)) as pool:
        list(pool.map(lambda runner: runner._run(), runners))
    outputs = [_outputs(runner)[0] for runner in runners]
    assert len(set(outputs)) == len(colors)
    assert [_color(path) for path in outputs] == colors


def test_names_differing_only_in_case_do_not_loop(tmp_path, monkeypatch):
    """A disk that ignores case: the names on it are taken, though the revision count does not see them."""
    (tmp_path / "Plan_简体中文.png").write_bytes(b"1")
    (tmp_path / "Plan_简体中文_R1.png").write_bytes(b"2")
    names = {path.name.casefold() for path in tmp_path.iterdir()}
    monkeypatch.setattr(pdf_module.os.path, "lexists", lambda path: Path(path).name.casefold() in names)
    chosen = pdf_module.resolve_translated_image_path(
        tmp_path, "plan.jpg", "zh", _page_review_settings(tmp_path), output_suffix=".png")
    assert chosen.name == "plan_简体中文_R2.png"


@pytest.mark.parametrize("failing", ["red", "blue"])
def test_the_one_that_succeeds_keeps_its_own_pages_when_the_other_fails(tmp_path, failing):
    images = {"plan.png": "red", "plan.jpg": "blue"}
    runner = _runner(tmp_path, images)
    echo = runner._image_client.generate_page

    def generate(*, source_image_path, **options):
        if _color(source_image_path) == failing:
            raise RuntimeError("temporary image failure")
        return echo(source_image_path=source_image_path, **options)

    runner._image_client.generate_page = generate
    runner._run()
    records = {color: prepared.record for color, prepared in zip(images.values(), runner._prepared_files, strict=True)}
    (kept,) = [color for color in images.values() if color != failing]
    assert not records[failing].translated_image_path
    assert records[kept].status == PDF_OUTPUT_STATE_COMPLETED
    assert _color(records[kept].translated_image_path) == kept
    shown = runner.resolve_page_image_path(relative_path=records[kept].relative_path, page_number=1, kind="translated")
    assert shown and _color(shown) == kept
    other = runner.resolve_page_image_path(relative_path=records[failing].relative_path, page_number=1, kind="translated")
    assert other is None or _color(other) != kept


def _history_image(runner: PdfImageTranslationRunner, relative_path: str, kind: str) -> Path | None:
    record = {"task_id": "t", "state": "done", "surface": "pdf",
              "result": {"manifest_path": str(Path(runner._process_work_dir) / pdf_module.PDF_MANIFEST_FILENAME)}}
    return restored_page_image_path(record, relative_path=relative_path, page_number=1, kind=kind)


def test_history_after_a_restart_shows_each_file_its_own_pages(tmp_path):
    images = {"plan.png": "red", "plan.jpg": "blue"}
    runner = _runner(tmp_path, images)
    runner._run()
    for name, color in images.items():
        for kind in ("source", "translated"):
            assert _color(_history_image(runner, name, kind)) == color


def _as_older_version(runner: PdfImageTranslationRunner) -> None:
    """Put the pages where versions before this one kept them: one folder for all files with the same stem."""
    pages = Path(runner._process_work_dir) / "_pdf_pages"
    for kind in ("source_pages", "translated_pages"):
        for own in sorted((pages / kind / "_same_name").iterdir()):
            shutil.copytree(own, pages / kind / "plan", dirs_exist_ok=True)
        shutil.rmtree(pages / kind / "_same_name")


@pytest.mark.parametrize("older", [False, True])
def test_continuing_reuses_only_pages_known_to_be_the_files_own(tmp_path, older):
    images = {"plan.png": "red", "plan.jpg": "blue", "other.png": "green"}
    first = _runner(tmp_path, images)
    first._run()
    if older:
        _as_older_version(first)
        # Old records still open.
        assert _history_image(first, "plan.png", "translated") is not None
    second = _runner(tmp_path, images, resume_output_dir=str(first._finished_output_dir))
    second._run()
    assert [_color(path) for path in _outputs(second)] == list(images.values())
    assert second._image_client.calls == (2 if older else 0)
    told = [message.message for message in _drain_messages(second, LogMsg) if "上次有同名文件" in message.message]
    assert [message.split("]")[0] for message in told] == (["[plan.png", "[plan.jpg"] if older else [])


def test_ordinary_names_keep_their_page_folder(tmp_path):
    runner = _runner(tmp_path, {"plan.png": "red", "other.jpg": "blue"})
    runner._run()
    assert [prepared.translated_pages_dir.relative_to(runner._process_work_dir).as_posix()
            for prepared in runner._prepared_files] == ["_pdf_pages/translated_pages/plan", "_pdf_pages/translated_pages/other"]


SAME_EXTENSION = [
    pytest.param(("a:b.png", "a_b.png"), marks=pytest.mark.skipif(os.name == "nt", reason="no colon in Windows names")),
    pytest.param(("Plan.png", "plan.png"), marks=pytest.mark.skipif(
        sys.platform in {"win32", "darwin"}, reason="one file on a disk that ignores case")),
]


@pytest.mark.parametrize("names", SAME_EXTENSION)
def test_names_that_clash_with_the_same_extension_are_kept_apart(tmp_path, names):
    images = dict(zip(names, ("red", "blue"), strict=True))
    first = _runner(tmp_path, images)
    first._run()
    assert [_color(path) for path in _outputs(first)] == ["red", "blue"]
    for name, color in images.items():
        assert _color(_history_image(first, name, "translated")) == color
    second = _runner(tmp_path, images, resume_output_dir=str(first._finished_output_dir))
    second._run()
    assert [_color(path) for path in _outputs(second)] == ["red", "blue"]
    assert second._image_client.calls == 0


@pytest.mark.parametrize("names", [
    ("Plan.png", "plan.png", "plan.jpg", "PLAN.pdf", "sub/plan.png"),
    pytest.param(("a:b.png", "a_b.png", "sub/a_b.png"), marks=pytest.mark.skipif(
        os.name == "nt", reason="Windows reads a: as a drive letter, so no file there can have this name")),
])
def test_no_two_files_share_a_working_folder_on_a_disk_that_ignores_case(tmp_path, names):
    names = [Path(name) for name in names]
    clashing = pdf_module.same_stem_files(names)
    assert clashing == {name.as_posix() for name in names[:-1]}
    folders = [str(folder).casefold() for name in names
               for folder in pdf_module.resolve_pdf_page_archive_dirs(tmp_path, name, separate=name.as_posix() in clashing)]
    assert len(set(folders)) == len(folders)
    runner = _runner(tmp_path, {"x.png": "red"})
    runner._same_stem_files = clashing
    copies = {str(runner._source_copy_path(name, tmp_path)).casefold() for name in names}
    assert len(copies) == len(names)
