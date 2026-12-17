"""Tests for adapter parse cache boundary tightening (Task B2, #706 R2 items 3 & 4).

Covers:
- PPTX post-write readback (``_read_back=True``) reads from cache when present
  and skips L2 writes on miss (0 extra L2 entries for translated outputs).
- Generic ``core/adapter_parse_cache.py`` strips only protocol-level write-only
  keys (``bilingual``, ``_read_back``); adapter-specific write-only options
  (such as PPTX ``layout_mode``, ``spacing``) are declared on the adapter's
  manifest (``write_only_options``) so third-party adapters using the same names
  in ``extract()`` are not mis-cached.
- ``CachedAdapterHost`` uses ``manifest.cacheable`` instead of hardcoding
  ``manifest.id == "pptx"``; ``adapters/pptx/adapter.json`` declares
  ``cacheable: false`` and ``write_only_options: ["layout_mode", "spacing"]``.
- ``CachedAdapterHost.extract`` short-circuits on line 1 when
  ``parse_cache_enabled()`` is False.
- ``TRANSLATOR_PARSE_CACHE=0`` produces byte-identical PPTX output and matches
  ``main`` behaviour.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

# Enforce isolated app data dir before importing any project module.
_APP_DATA_ENV = os.environ.get("TRANSLATOR_APP_DATA_DIR", "").strip()
_REAL_APP_DATA = (Path.home() / "Library" / "Application Support" / "Translator").resolve()
if not _APP_DATA_ENV or Path(_APP_DATA_ENV).resolve() == _REAL_APP_DATA:
    raise RuntimeError(
        "TRANSLATOR_APP_DATA_DIR must be set to an isolated temporary directory before importing project code"
    )

from core import adapter_parse_cache, pptx_text  # noqa: E402
from core.adapter_parse_cache import (  # noqa: E402
    ADAPTER_WRITE_ONLY_OPTION_KEYS,
    CachedAdapterHost,
    filter_adapter_extract_options,
)
from core.adapter_runner import AdapterTaskRunner  # noqa: E402
from core.format_adapter import (  # noqa: E402
    BUNDLED_ADAPTERS_DIR,
    AdapterManifestError,
    InProcessAdapterHost,
    load_manifest,
    parse_manifest,
)
from core.parse_cache import (  # noqa: E402
    clear_all_parse_caches,
    default_parse_cache,
    set_parse_cache_enabled,
)
from core.text_translation_service import TextTranslationService  # noqa: E402
from settings import AppSettings, EngineSettings  # noqa: E402
from tests.app_data_isolation import IsolatedAppDataTestCase  # noqa: E402
from tests.test_adapter_runner import _drain, _item  # noqa: E402
from tests.test_office_parse_cache import (  # noqa: E402
    PPT_MIXED_FIXTURE,
    _DeterministicFakeEngine,
    _ooxml_parts,
)
from translator_adapter import READ_BACK_OPTION, TextUnit  # noqa: E402
from core.task_runner_messages import DoneMsg  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
PPTX_ADAPTER_DIR = BUNDLED_ADAPTERS_DIR / "pptx"
TEXT_ADAPTER_DIR = BUNDLED_ADAPTERS_DIR / "text"
SUBTITLE_ADAPTER_DIR = BUNDLED_ADAPTERS_DIR / "subtitle"
ECHO_ADAPTER_DIR = REPO_ROOT / "tests" / "fixtures" / "adapters" / "echo"


def _base_manifest(**overrides: object) -> dict[str, object]:
    data = json.loads((ECHO_ADAPTER_DIR / "adapter.json").read_text(encoding="utf-8"))
    data.update(overrides)
    return data


def _write_custom_adapter(
    directory: Path,
    *,
    adapter_id: str,
    cacheable: bool | None = None,
    write_only_options: list[str] | None = None,
    adapter_body: str,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, object] = _base_manifest(id=adapter_id)
    if cacheable is not None:
        manifest["cacheable"] = cacheable
    if write_only_options is not None:
        manifest["write_only_options"] = write_only_options
    (directory / "adapter.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (directory / "adapter.py").write_text(adapter_body, encoding="utf-8")
    return directory


class _AdapterCacheBase(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        set_parse_cache_enabled(True)
        clear_all_parse_caches()

    def tearDown(self) -> None:
        try:
            clear_all_parse_caches()
        finally:
            set_parse_cache_enabled(False)
            self._tmp.cleanup()
            super().tearDown()


class AdapterManifestCacheFieldsTests(unittest.TestCase):
    """Manifest optional caching fields preserve backward compatibility and validate cleanly."""

    def test_defaults_keep_existing_manifests_compatible(self) -> None:
        for directory in (TEXT_ADAPTER_DIR, SUBTITLE_ADAPTER_DIR, ECHO_ADAPTER_DIR):
            manifest = load_manifest(directory)
            self.assertTrue(manifest.cacheable)
            self.assertEqual(manifest.write_only_options, [])

    def test_pptx_manifest_declares_non_cacheable_and_write_only_options(self) -> None:
        manifest = load_manifest(PPTX_ADAPTER_DIR)
        self.assertFalse(manifest.cacheable)
        self.assertEqual(manifest.write_only_options, ["layout_mode", "spacing"])

    def test_write_only_options_deduplicates_and_rejects_invalid_values(self) -> None:
        manifest = parse_manifest(_base_manifest(write_only_options=["layout_mode", "spacing", "layout_mode"]))
        self.assertEqual(manifest.write_only_options, ["layout_mode", "spacing"])

        with self.assertRaises(AdapterManifestError):
            parse_manifest(_base_manifest(write_only_options="layout_mode"))
        with self.assertRaises(AdapterManifestError):
            parse_manifest(_base_manifest(write_only_options=["Bad-Key"]))


class AdapterParseCacheBoundaryTests(_AdapterCacheBase):
    """Boundary tightening in core/adapter_parse_cache.py (#706 R2 item 4)."""

    def test_generic_layer_has_no_pptx_references_or_pptx_option_keys(self) -> None:
        self.assertEqual(ADAPTER_WRITE_ONLY_OPTION_KEYS, frozenset({"bilingual", READ_BACK_OPTION}))
        self.assertNotIn("layout_mode", ADAPTER_WRITE_ONLY_OPTION_KEYS)
        self.assertNotIn("spacing", ADAPTER_WRITE_ONLY_OPTION_KEYS)

        source = (REPO_ROOT / "core" / "adapter_parse_cache.py").read_text(encoding="utf-8")
        self.assertNotIn("pptx", source.lower())

    def test_third_party_adapter_layout_mode_and_spacing_affect_cache_key_unless_declared(self) -> None:
        # Adapter whose extract() depends on layout_mode and spacing, and does NOT list them as write_only_options.
        adapter_code = (
            "from pathlib import Path\n"
            "from translator_adapter import OutputFile, TextUnit\n"
            "def extract(path, options=None):\n"
            "    opts = options or {}\n"
            "    tag = f\"{opts.get('layout_mode', '')}:{opts.get('spacing', '')}\"\n"
            "    body = Path(path).read_text(encoding='utf-8').strip()\n"
            "    return [TextUnit(id='u1', text=f'{body}|{tag}')]\n"
            "def write(path, units, mode, out_path, options):\n"
            "    return OutputFile(path=str(out_path))\n"
        )
        adapter_dir = _write_custom_adapter(
            self.work / "third_party_extract_opts",
            adapter_id="tp_extract_opts",
            adapter_body=adapter_code,
        )
        src = self.work / "sample.txt"
        src.write_text("hello", encoding="utf-8")

        host = InProcessAdapterHost(adapter_dir)
        cached = CachedAdapterHost(host)

        u_fit = cached.extract(src, {"target_lang": "fr", "layout_mode": "fit", "spacing": "2pt"})
        u_fixed = cached.extract(src, {"target_lang": "fr", "layout_mode": "fixed", "spacing": "2pt"})
        u_spaced = cached.extract(src, {"target_lang": "fr", "layout_mode": "fit", "spacing": "8pt"})

        self.assertEqual(u_fit[0].text, "hello|fit:2pt")
        self.assertEqual(u_fixed[0].text, "hello|fixed:2pt")
        self.assertEqual(u_spaced[0].text, "hello|fit:8pt")
        self.assertEqual(default_parse_cache().disk.entry_count(), 3)

    def test_adapter_declared_write_only_options_are_ignored_in_cache_key(self) -> None:
        adapter_code = (
            "from pathlib import Path\n"
            "from translator_adapter import OutputFile, TextUnit\n"
            "def extract(path, options=None):\n"
            "    return [TextUnit(id='u1', text=Path(path).read_text(encoding='utf-8').strip())]\n"
            "def write(path, units, mode, out_path, options):\n"
            "    return OutputFile(path=str(out_path))\n"
        )
        adapter_dir = _write_custom_adapter(
            self.work / "declared_write_only",
            adapter_id="declared_write_only",
            write_only_options=["layout_mode", "spacing"],
            adapter_body=adapter_code,
        )
        src = self.work / "sample.txt"
        src.write_text("hello", encoding="utf-8")

        host = InProcessAdapterHost(adapter_dir)
        extract_calls = 0
        real_extract = host.extract

        def _counting_extract(path: Path, options=None):
            nonlocal extract_calls
            extract_calls += 1
            return real_extract(path, options)

        with patch.object(host, "extract", side_effect=_counting_extract):
            cached = CachedAdapterHost(host)
            first = cached.extract(src, {"target_lang": "fr", "layout_mode": "fit", "spacing": "2pt"})
            second = cached.extract(src, {"target_lang": "fr", "layout_mode": "fixed", "spacing": "6pt"})
            self.assertEqual(first, second)
            self.assertEqual(extract_calls, 1)
            self.assertEqual(default_parse_cache().disk.entry_count(), 1)

        pptx_manifest = load_manifest(PPTX_ADAPTER_DIR)
        self.assertEqual(
            filter_adapter_extract_options(
                {"target_lang": "fr", "bilingual": True, "layout_mode": "fit", "spacing": "2pt"},
                extra_write_only=pptx_manifest.write_only_options,
            ),
            {"target_lang": "fr"},
        )

    def test_cached_host_uses_manifest_cacheable_flag_not_manifest_id(self) -> None:
        adapter_code = (
            "from pathlib import Path\n"
            "from translator_adapter import OutputFile, TextUnit\n"
            "def extract(path, options=None):\n"
            "    return [TextUnit(id='u1', text=Path(path).read_text(encoding='utf-8').strip())]\n"
            "def write(path, units, mode, out_path, options):\n"
            "    return OutputFile(path=str(out_path))\n"
        )
        src = self.work / "doc.txt"
        src.write_text("payload", encoding="utf-8")

        # 1) Custom non-pptx adapter with cacheable=False bypasses CachedAdapterHost cache.
        uncacheable_dir = _write_custom_adapter(
            self.work / "custom_nocache",
            adapter_id="custom_nocache",
            cacheable=False,
            adapter_body=adapter_code,
        )
        host_no = InProcessAdapterHost(uncacheable_dir)
        calls_no = 0
        real_no = host_no.extract

        def _count_no(path: Path, options=None):
            nonlocal calls_no
            calls_no += 1
            return real_no(path, options)

        with patch.object(host_no, "extract", side_effect=_count_no):
            cached_no = CachedAdapterHost(host_no)
            cached_no.extract(src, {"target_lang": "fr"})
            cached_no.extract(src, {"target_lang": "fr"})
        self.assertEqual(calls_no, 2)
        self.assertEqual(default_parse_cache().disk.entry_count(), 0)

        # 2) Synthetic adapter with id=="pptx" and cacheable=True IS cached (no id=="pptx" hardcoding).
        synthetic_pptx_dir = _write_custom_adapter(
            self.work / "synthetic_pptx",
            adapter_id="pptx",
            cacheable=True,
            adapter_body=adapter_code,
        )
        host_yes = InProcessAdapterHost(synthetic_pptx_dir)
        calls_yes = 0
        real_yes = host_yes.extract

        def _count_yes(path: Path, options=None):
            nonlocal calls_yes
            calls_yes += 1
            return real_yes(path, options)

        with patch.object(host_yes, "extract", side_effect=_count_yes):
            cached_yes = CachedAdapterHost(host_yes)
            cached_yes.extract(src, {"target_lang": "fr"})
            cached_yes.extract(src, {"target_lang": "fr"})
        self.assertEqual(calls_yes, 1)
        self.assertEqual(default_parse_cache().disk.entry_count(), 1)

    def test_cached_host_extract_short_circuits_immediately_when_cache_disabled(self) -> None:
        src = self.work / "notes.txt"
        src.write_text("第一行。\n", encoding="utf-8")
        sentinel = [TextUnit(id="s1", text="raw")]

        class _StrictHost:
            manifest = load_manifest(TEXT_ADAPTER_DIR)
            directory = TEXT_ADAPTER_DIR

            def __init__(self) -> None:
                self.calls = 0

            def extract(self, path: Path, options=None) -> list[TextUnit]:
                self.calls += 1
                return sentinel

        raw_host = _StrictHost()
        cached = CachedAdapterHost(raw_host)

        set_parse_cache_enabled(False)
        with patch.object(
            adapter_parse_cache,
            "get_or_build_adapter_extract_facts",
            side_effect=AssertionError("must not enter cache helper when parse cache is off"),
        ):
            result = cached.extract(src, {"target_lang": "fr"})

        # Exact same object returned directly without dict/TextUnit round-trip or cache calls.
        self.assertIs(result, sentinel)
        self.assertEqual(raw_host.calls, 1)
        self.assertEqual(default_parse_cache().disk.entry_count(), 0)


class PptxReadBackCacheTests(_AdapterCacheBase):
    """PPTX post-write readback skips L2 writes while still reading cache hits (#706 R2 item 3)."""

    def test_pptx_read_back_skips_l2_write_on_miss_and_reads_on_hit(self) -> None:
        deck = self.work / "sample.pptx"
        shutil.copyfile(PPT_MIXED_FIXTURE, deck)
        host = InProcessAdapterHost(PPTX_ADAPTER_DIR)

        # 1) Uncached file with _read_back=True: parses directly, writes 0 entries to L2.
        units_miss = host.extract(deck, {"target_lang": "fr", READ_BACK_OPTION: True})
        self.assertGreater(len(units_miss), 0)
        self.assertEqual(default_parse_cache().disk.entry_count(), 0)

        # 2) Normal extract populates 1 L2 entry.
        units_normal = host.extract(deck, {"target_lang": "fr"})
        self.assertEqual(units_miss, units_normal)
        self.assertEqual(default_parse_cache().disk.entry_count(), 1)

        # 3) After clearing L1 memory, _read_back=True hits L2 with 0 zip opens and still 1 L2 entry.
        default_parse_cache().clear_memory()
        open_calls = 0
        real_open = pptx_text._open

        def _counting_open(path: Path):
            nonlocal open_calls
            open_calls += 1
            return real_open(path)

        with patch.object(pptx_text, "_open", side_effect=_counting_open):
            units_hit = host.extract(deck, {"target_lang": "fr", READ_BACK_OPTION: True})
        self.assertEqual(open_calls, 0)
        self.assertEqual(units_hit, units_normal)
        self.assertEqual(default_parse_cache().disk.entry_count(), 1)

    def _run_pptx_translation(self, src: Path, out_dir: Path) -> Path:
        host = InProcessAdapterHost(PPTX_ADAPTER_DIR)
        settings = AppSettings(
            target_lang="fr",
            source_lang="zh",
            engine=EngineSettings(provider="openai", model="fake"),
        )
        service = TextTranslationService(
            settings,
            surface_key="ext:pptx",
            rate_surface="word",
            target_lang="fr",
            source_lang="zh",
        )
        with (
            patch("core.engine_dispatcher.build_role_engine", return_value=_DeterministicFakeEngine()),
            patch("core.tm_manager.lookup_batch", return_value={}),
            patch("core.tm_manager.insert_batch", return_value=0),
        ):
            runner = AdapterTaskRunner(
                [_item(src)],
                host=host,
                service=service,
                source_root=src.parent,
                output_dir=out_dir,
                target_lang="fr",
                source_lang="zh",
                bilingual=False,
                options={"translate_notes": True, "layout_mode": "fit", "spacing": "2pt"},
                label="PPT",
            )
            runner.start()
            messages = _drain(runner, timeout=60)
        done = next(m for m in messages if isinstance(m, DoneMsg))
        self.assertTrue(done.file_results[0]["success"], done.file_results[0])
        return Path(done.file_results[0]["output_path"])

    def test_pptx_end_to_end_readback_writes_no_output_entry_and_matches_cache_off(self) -> None:
        deck = self.work / "deck.pptx"
        shutil.copyfile(PPT_MIXED_FIXTURE, deck)

        # Cache OFF baseline
        set_parse_cache_enabled(False)
        out_off = self._run_pptx_translation(deck, self.work / "out_off")
        self.assertTrue(out_off.is_file())
        self.assertEqual(default_parse_cache().disk.entry_count(), 0)

        # Cache ON: source deck gets 1 L2 adapter.parse_facts entry; post-write readback of
        # translated output must NOT write a 2nd L2 entry.
        set_parse_cache_enabled(True)
        clear_all_parse_caches()
        out_on = self._run_pptx_translation(deck, self.work / "out_on")
        self.assertTrue(out_on.is_file())
        self.assertEqual(default_parse_cache().disk.entry_count(), 1)
        self.assertEqual(_ooxml_parts(out_off), _ooxml_parts(out_on))

        # Verify output is actually translated and valid zip.
        with zipfile.ZipFile(out_on) as zf:
            self.assertGreater(len(zf.namelist()), 0)


if __name__ == "__main__":
    unittest.main()
