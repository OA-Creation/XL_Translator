"""Reliable block metadata from built-in file adapters (flow 11b)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile, is_zipfile

import pytest

from core import adapter_parse_cache, pptx_text
from core.adapter_runner import AdapterTaskRunner
from core.format_adapter import BUNDLED_ADAPTERS_DIR, InProcessAdapterHost
from core.internal_switches import FILE_ADAPTER_BLOCKS, FILE_CONTEXT_PACK, env_name, is_enabled
from core.translation_core.job import FileJob
from core.translation_core.rules_text import file_context_pack, full_review, review_neighbours
from core.translation_core.user_flow import COLUMNS, STAGES, Text3, cell
from tests.test_file_context_pack import (
    _RecordingEngine,
    test_unicode_memory_hits_stay_out_of_both_pdf_reflow_requests as _check_pdf_memory,
)
from translator_adapter import MODE_TRANSLATION_ONLY, TextUnit, TranslatedUnit

OPTION = "_file_context_blocks"
FIXTURES = Path(__file__).parent / "fixtures" / "pptx"


@pytest.mark.parametrize("mark", ["\u034f", "\ufe0f", "\u0301", "\u115f", "\U000e0100"])
def test_invisible_marks_cannot_hide_codes_in_file_or_pdf_context(tmp_path: Path, mark: str) -> None:
    unsafe = f"请输入P{mark}I{mark}N码。"
    _check_pdf_memory(tmp_path, unsafe)
    for version, pack in ((1, False), (1, True), (2, True)):
        job = _job([TextUnit("a", "Far paragraph", block="b"), TextUnit("b", unsafe, block="b"),
                    TextUnit("c", "Target paragraph", block="b"), TextUnit("d", "Near paragraph", block="b")],
                   version=version)
        job.session = SimpleNamespace(hits={"Near paragraph": unsafe})
        with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "1", env_name(FILE_CONTEXT_PACK): str(int(pack))}):
            review_neighbours(job)
            file_context_pack(job)
        contexts = [job.review_contexts["Target paragraph"]]
        if pack:
            engine = _RecordingEngine()
            job.context_pack.wrap(engine).translate_batch(["Target paragraph"], "zh", job.prompt, source_lang="en")
            contexts.append(engine.calls[0][1])
        for context in contexts:
            assert "Near paragraph" in context
            assert unsafe not in context and "Far paragraph" not in context


@pytest.mark.parametrize("text", ["Ve\u0301rifier les ancrages.", "Vérifier les ancrages.", "تَحَقَّقْ مِنَ الرَّسْمِ."])
def test_accented_prose_keeps_original_marks_in_neighbours_and_memory(text: str) -> None:
    job = _job([TextUnit("a", text, block="b"), TextUnit("b", "Target paragraph", block="b"),
                TextUnit("c", "Known paragraph", block="b")])
    job.session = SimpleNamespace(hits={"Known paragraph": text})
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "1", env_name(FILE_CONTEXT_PACK): "1"}):
        review_neighbours(job)
        file_context_pack(job)
    for context in (job.review_contexts["Target paragraph"], job.context_pack.block(["Target paragraph"])):
        assert context.count(text) == 2


def _host(name: str) -> InProcessAdapterHost:
    return InProcessAdapterHost(BUNDLED_ADAPTERS_DIR / name)


def _job(units: list[TextUnit], *, version: int = 1) -> FileJob:
    shell = SimpleNamespace(
        host=SimpleNamespace(manifest=SimpleNamespace(adapter_api_version=version)),
        options={OPTION: True}, stop_event=Event(), source_lang="en", target_lang="fr",
        service=SimpleNamespace(engine=lambda: None), label="test", log=lambda *_args: None,
    )
    job = FileJob(shell=shell, index=0, item=None, path=Path("sample"), units=units)
    job.sent = {unit.id: unit.text for unit in units if not unit.locked}
    job.texts = list(dict.fromkeys(job.sent.values()))
    job.prompt = "Translate the text."
    return job


def _without_blocks(units: list[TextUnit]) -> list[dict]:
    return [{key: value for key, value in unit.to_dict().items() if key not in {"block", "parent"}}
            for unit in units]


def test_switch_is_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(env_name(FILE_ADAPTER_BLOCKS), raising=False)
    assert not is_enabled(FILE_ADAPTER_BLOCKS)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("version", [1, 2])
def test_runner_forwards_internal_extraction_option_only_when_enabled(tmp_path: Path, enabled: bool, version: int) -> None:
    host = _host("text")
    host.manifest.adapter_api_version = version
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): str(int(enabled))}):
        runner = AdapterTaskRunner([], host=host, service=None, source_root=tmp_path,
                                   output_dir=tmp_path, target_lang="fr", options={"custom": "kept"})
    assert runner._options == {"custom": "kept", "target_lang": "fr", **({OPTION: True} if enabled and version == 1 else {})}


def test_internal_option_is_part_of_the_parse_cache_key(tmp_path: Path) -> None:
    path = tmp_path / "sample.txt"
    path.write_text("First paragraph.\n\nSecond paragraph.\n")
    calls = []
    stored = {}

    class Cache:
        def get_or_compute(self, namespace, path, version, options, builder, **kwargs):
            key = tuple(sorted(options.items()))
            calls.append(key)
            if key not in stored:
                stored[key] = builder()
            return stored[key]

    host = adapter_parse_cache.CachedAdapterHost(_host("text"))
    with patch.object(adapter_parse_cache, "parse_cache_enabled", return_value=True), \
            patch.object(adapter_parse_cache, "default_parse_cache", return_value=Cache()):
        off = host.extract(path)
        on = host.extract(path, {OPTION: True})
        off_again = host.extract(path)
    assert calls[0] == calls[2] != calls[1]
    assert all(not unit.block for unit in off)
    assert all(unit.block for unit in on)
    assert off == off_again


@pytest.mark.parametrize("read_only", [False, True])
def test_pptx_blocks_follow_xml_bodies_and_parts(read_only: bool) -> None:
    path = FIXTURES / "mixed.pptx"
    host = _host("pptx")
    off = host.extract(path)
    on = host.extract(path, {OPTION: True, "_read_back": read_only})
    assert all(not unit.block and not unit.parent for unit in off)
    assert _without_blocks(off) == _without_blocks(on)
    assert all(unit.block.startswith(unit.parent + "#") for unit in on)
    bodies = defaultdict(list)
    for unit in on:
        bodies[(unit.parent, unit.block)].append(unit)
    assert any(len(units) > 1 for units in bodies.values())
    assert len({unit.parent for unit in on}) > 1
    table = [unit for unit in on if unit.kind == "table_cell"]
    assert len(table) >= 2
    assert len({unit.block for unit in table}) == len(table)
    notes = [unit for unit in on if "notesSlides/" in unit.parent]
    assert notes and all("notesSlides/" in unit.block for unit in notes)


def test_cached_and_uncached_pptx_metadata_agree() -> None:
    path = FIXTURES / "mixed.pptx"
    facts = pptx_text._build_pptx_parse_facts(path)
    cached = pptx_text._extract_units_from_facts(facts, translate_notes=True)
    uncached = pptx_text._extract_units_uncached(path, translate_notes=True)
    assert [asdict(unit) for unit in cached] == [asdict(unit) for unit in uncached]


@pytest.mark.parametrize("suffix", ["txt", "md"])
def test_long_paragraph_chunks_share_only_their_explicit_run(tmp_path: Path, suffix: str) -> None:
    first = "\n".join(f"The installer checks the {part} before proceeding. " * 8
                      for part in ("motor", "housing", "cable", "gear", "valve", "bearing"))
    second = "A separate paragraph describes the monitoring procedure."
    path = tmp_path / f"paragraphs.{suffix}"
    path.write_text(first + "\n\n" + second + "\n")
    host = _host("text")
    off = host.extract(path)
    on = host.extract(path, {OPTION: True})
    assert len(on) >= 3
    assert all(not unit.block for unit in off)
    assert _without_blocks(off) == _without_blocks(on)
    assert len({unit.block for unit in on[:-1]}) == 1
    assert on[-1].block != on[0].block
    job = _job(on)
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "1", env_name(FILE_CONTEXT_PACK): "1"}):
        review_neighbours(job)
        file_context_pack(job)
    # Added request context stays in the paragraph. Review still reads the whole document.
    assert second not in job.context_pack.block([on[0].text])
    assert second in job.review_contexts[on[-2].text]


@pytest.mark.parametrize("padding", ["", "\n\n"])
def test_plain_lines_without_paragraph_boundaries_remain_unblocked(tmp_path: Path, padding: str) -> None:
    path = tmp_path / "lines.txt"
    path.write_text(padding + "Some source words.\n" * 100 + padding)
    assert all(not unit.block for unit in _host("text").extract(path, {OPTION: True}))


def test_markdown_heading_list_and_table_boundaries_are_structural(tmp_path: Path) -> None:
    path = tmp_path / "structure.md"
    path.write_text("# Heading\nParagraph text.\n\n- First item.\n- Second item.\n\n| Key | Value |\n| --- | --- |\n| A | B |\n")
    units = [unit for unit in _host("text").extract(path, {OPTION: True}) if not unit.locked]
    assert len({unit.block for unit in units}) == len(units)
    assert all(unit.block for unit in units)


@pytest.mark.parametrize("name", ["lecture.vtt", "\u57f9\u8bad\u89c6\u9891.srt"])
def test_subtitle_metadata_and_timing_are_unchanged(name: str) -> None:
    host = _host("subtitle")
    path = BUNDLED_ADAPTERS_DIR / "subtitle" / "samples" / name
    assert host.extract(path) == host.extract(path, {OPTION: True})
    assert all(not unit.block for unit in host.extract(path, {OPTION: True}))


@pytest.mark.parametrize("key,relative", [
    ("text", "samples/windows_newlines.txt"),
    ("text", "samples/\u6280\u672f\u8bf4\u660e.md"),
    ("pptx", "../../tests/fixtures/pptx/mixed.pptx"),
])
def test_metadata_does_not_change_identity_writeback(tmp_path: Path, key: str, relative: str) -> None:
    host = _host(key)
    path = BUNDLED_ADAPTERS_DIR / key / relative
    units = host.extract(path, {OPTION: True})
    target = tmp_path / path.name
    host.write(path, [TranslatedUnit(unit.id, unit.text, unit.text) for unit in units],
               MODE_TRANSLATION_ONLY, target, {})
    if is_zipfile(path):
        with ZipFile(path) as original, ZipFile(target) as result:
            assert original.namelist() == result.namelist()
            assert {name: original.read(name) for name in original.namelist()} == {
                name: result.read(name) for name in result.namelist()}
    else:
        assert target.read_bytes() == path.read_bytes()


def test_added_context_filters_adapter_protection_and_cannot_cross_text_frames() -> None:
    units = _host("pptx").extract(FIXTURES / "mixed.pptx", {OPTION: True})
    job = _job(units)
    with patch.dict("os.environ", {env_name(FILE_CONTEXT_PACK): "1", env_name(FILE_ADAPTER_BLOCKS): "1"}):
        review_neighbours(job)
        file_context_pack(job)
    assert job.context_pack is not None
    assert job.review_contexts
    by_text = {unit.text: unit for unit in units}
    for text, context in job.review_contexts.items():
        for other in units:
            if other.text == text:
                continue
            if other.block != by_text[text].block or other.protected:
                assert other.text not in context
        assert "ppt/" not in context


def test_metadata_alone_uses_safe_neighbours_without_a_translation_context_pack() -> None:
    job = _job([TextUnit("a", "Distant paragraph", block="first"),
                TextUnit("b", "Previous paragraph", block="second"),
                TextUnit("c", "Target paragraph", block="second"),
                TextUnit("d", "Following paragraph", block="second")])
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "1", env_name(FILE_CONTEXT_PACK): "0"}):
        review_neighbours(job)
        file_context_pack(job)
    assert job.context_pack is None
    assert "Previous paragraph" in job.review_contexts["Target paragraph"]
    assert "Following paragraph" in job.review_contexts["Target paragraph"]
    assert "Distant paragraph" not in str(job.review_contexts)


@pytest.mark.parametrize("barrier", ["Protected secret", "MODEL_45", "00:01:02", "{placeholder}", "a + b"])
def test_metadata_alone_filters_protection_and_stops_at_barriers(barrier: str) -> None:
    job = _job([TextUnit("a", "Farther paragraph", block="same"),
                TextUnit("b", barrier, block="same", protected=["secret"] if barrier == "Protected secret" else []),
                TextUnit("c", "Target paragraph", block="same"),
                TextUnit("d", "Local paragraph", block="same")])
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "1", env_name(FILE_CONTEXT_PACK): "0"}):
        review_neighbours(job)
    context = job.review_contexts["Target paragraph"]
    assert "Local paragraph" in context
    assert "Farther paragraph" not in context
    assert barrier not in str(job.review_contexts)


def test_metadata_alone_excludes_ambiguous_repeated_sources() -> None:
    job = _job([TextUnit("a", "First meaning", block="a"),
                TextUnit("b", "Support", block="a"),
                TextUnit("c", "Other meaning", block="b"),
                TextUnit("d", "Support", block="b"),
                TextUnit("e", "Target paragraph", block="b"),
                TextUnit("f", "Local paragraph", block="b")])
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "1"}):
        review_neighbours(job)
    assert "Support" not in job.review_contexts
    assert "Support" not in str(job.review_contexts)
    assert "Other meaning" not in job.review_contexts["Target paragraph"]
    assert "Local paragraph" in job.review_contexts["Target paragraph"]


@pytest.mark.parametrize("blocks", [("", ""), ("first", "")])
def test_missing_blocks_keep_legacy_review_contexts(blocks: tuple[str, str]) -> None:
    job = _job([TextUnit("a", "First paragraph", block=blocks[0]),
                TextUnit("b", "Second paragraph", block=blocks[1])])
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "0"}):
        review_neighbours(job)
    before = job.review_contexts
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "1"}):
        review_neighbours(job)
    assert job.review_contexts == before


def test_external_v2_review_contexts_are_unchanged() -> None:
    job = _job([TextUnit("a", "First paragraph", block="a"),
                TextUnit("b", "Support", block="a"),
                TextUnit("c", "Other paragraph", block="b"),
                TextUnit("d", "Support", block="b")], version=2)
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "0"}):
        review_neighbours(job)
    before = job.review_contexts
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "1"}):
        review_neighbours(job)
    assert job.review_contexts == before


@pytest.mark.parametrize("enabled", [False, True])
def test_review_jobs_without_an_adapter_shell_keep_legacy_contexts(enabled: bool) -> None:
    job = SimpleNamespace(
        units=[TextUnit("a", "First paragraph", block="same"),
               TextUnit("b", "Second paragraph", block="same")],
        sent={"a": "First paragraph", "b": "Second paragraph"},
        texts=["First paragraph", "Second paragraph"],
        review_contexts=None,
    )
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): str(int(enabled))}):
        review_neighbours(job)  # type: ignore[arg-type]
    assert "Second paragraph" in job.review_contexts["First paragraph"]
    assert "First paragraph" in job.review_contexts["Second paragraph"]


@pytest.mark.parametrize("version,enabled", [(1, False), (1, True), (2, False), (2, True)])
def test_full_review_ignores_only_opted_in_v1_metadata(version: int, enabled: bool) -> None:
    blocks = ["a", "b"] if version == 2 or enabled else ["", ""]
    job = _job([TextUnit("a", "First paragraph", block=blocks[0], parent=blocks[0]),
                TextUnit("b", "Second paragraph", block=blocks[1], parent=blocks[1])], version=version)
    job.translations = {text: "Translated paragraph" for text in job.texts}
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): str(int(enabled))}), \
            patch("core.full_review_step.run_step") as run, \
            patch("core.full_review_step.report", return_value=None):
        full_review(job)
    places = [place for _, place in run.call_args.kwargs["unit_order"].entries()]
    expected = blocks if version == 2 else ["", ""]
    assert [place.block for place in places] == [(block,) for block in expected]
    assert [place.parent for place in places] == [(block,) for block in expected]


def test_review_help_changes_only_the_file_condition_with_the_switch() -> None:
    step = next(step for stage in STAGES for step in stage.steps if "R3.2" in step.ids)
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "0"}):
        off = {column.key: cell(step, column) for column in COLUMNS}
    with patch.dict("os.environ", {env_name(FILE_ADAPTER_BLOCKS): "1"}):
        on = {column.key: cell(step, column) for column in COLUMNS}
    assert off["file"] is True
    assert isinstance(on["file"], Text3)
    assert all(getattr(on["file"], lang) for lang in ("zh", "en", "fr"))
    assert {key: value for key, value in on.items() if key != "file"} == {
        key: value for key, value in off.items() if key != "file"}
