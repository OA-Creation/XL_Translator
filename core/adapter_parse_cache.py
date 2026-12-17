"""Generic format-adapter parse cache helpers (neutral core module).

Built on :mod:`core.parse_cache` unified entry points (``get_or_compute``,
``code_fingerprint``, ``parser_version``). Lives outside format-specific
packages so :mod:`core.adapter_runner` stays format-isolated.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from loguru import logger

from core.parse_cache import (
    SharedParseCache,
    code_fingerprint,
    default_parse_cache,
    parse_cache_enabled,
    parser_version,
)
from translator_adapter import READ_BACK_OPTION, TextUnit

NS_ADAPTER_PARSE_FACTS = "adapter.parse_facts"
ADAPTER_PARSE_VER = "adapter-parse-v1"
ADAPTER_FACTS_SCHEMA = 1

# Generic adapter protocol options that only affect write-back (never extract output).
# Format-specific write-only options must be declared by each adapter (``manifest.write_only_options``).
# ``target_lang`` is NOT here: the adapter protocol lets ``extract`` see the target
# language (core/format_adapter.py), so an extension may skip units by it.
ADAPTER_WRITE_ONLY_OPTION_KEYS = frozenset(
    {
        "bilingual",
        READ_BACK_OPTION,
    }
)

ADAPTER_SDK_DIR = "translator_adapter"
_ADAPTER_DIR_SKIP = frozenset({"__pycache__", "samples", ".git"})
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _filtered_dir_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return [directory]
    return [
        item
        for item in sorted(directory.rglob("*"))
        if item.is_file()
        and not any(part in _ADAPTER_DIR_SKIP for part in item.relative_to(directory).parts)
    ]


def filter_adapter_extract_options(
    options: Mapping[str, Any] | None,
    *,
    extra_write_only: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Keep only parse/extract-relevant adapter options (strip write-only keys)."""
    if not options:
        return {}
    ignored = (
        ADAPTER_WRITE_ONLY_OPTION_KEYS | {str(key) for key in extra_write_only}
        if extra_write_only
        else ADAPTER_WRITE_ONLY_OPTION_KEYS
    )
    return {
        str(k): v
        for k, v in options.items()
        if str(k) not in ignored
    }


def adapter_parse_parser_ver(
    manifest_id: str,
    manifest_version: str,
    adapter_dir: Path,
    *,
    sdk_dir: Path | None = None,
) -> str:
    """Key over every file in the adapter folder plus the shared adapter SDK."""
    code_fp = code_fingerprint(_filtered_dir_files(Path(adapter_dir)))
    sdk_fp = code_fingerprint(_filtered_dir_files(sdk_dir or (_REPO_ROOT / ADAPTER_SDK_DIR)))
    return parser_version(
        ADAPTER_PARSE_VER,
        f"id={manifest_id}",
        f"ver={manifest_version}",
        f"code={code_fp}",
        f"sdk={sdk_fp}",
    )


def _decode_adapter_facts(raw: Any) -> dict[str, Any]:
    if (
        not isinstance(raw, dict)
        or raw.get("schema") != ADAPTER_FACTS_SCHEMA
        or not isinstance(raw.get("units"), list)
    ):
        raise ValueError(f"unexpected adapter.parse_facts payload (expected schema {ADAPTER_FACTS_SCHEMA})")
    return raw


def get_or_build_adapter_extract_facts(
    path: str | Path,
    *,
    manifest_id: str,
    manifest_version: str,
    adapter_dir: Path,
    options: Mapping[str, Any] | None,
    builder: Callable[[], list[dict[str, Any]]],
    allow_disk_cache: bool | None = None,
    cache: SharedParseCache | None = None,
    sdk_dir: Path | None = None,
    write_only_options: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Return cached ``adapter.parse_facts`` unit dicts for a cacheable adapter."""
    if not parse_cache_enabled():
        return builder()
    target_cache = cache if cache is not None else default_parse_cache()
    opts = filter_adapter_extract_options(options, extra_write_only=write_only_options)
    # File extension decides parser mode for multi-extension adapters (.txt/.md, .srt/.vtt/.ass);
    # keep only the lowercase suffix (never a path or filename).
    opts["_suffix"] = Path(path).suffix.lower()
    try:
        ver = adapter_parse_parser_ver(
            manifest_id, manifest_version, adapter_dir, sdk_dir=sdk_dir
        )
    except (OSError, TypeError, ValueError) as exc:
        logger.debug(f"[解析缓存] 构建适配器版本键失败（{manifest_id}）：{exc!r}")
        return builder()
    result = target_cache.get_or_compute(
        NS_ADAPTER_PARSE_FACTS,
        Path(path),
        ver,
        opts,
        lambda: {"schema": ADAPTER_FACTS_SCHEMA, "units": builder()},
        decode=_decode_adapter_facts,
        allow_disk_cache=allow_disk_cache,
    )
    return list(result["units"])


class CachedAdapterHost:
    """Thin AdapterHost proxy caching ``extract()`` under ``adapter.parse_facts`` (Tier A).

    - Skips adapters whose manifest declares ``cacheable = False`` (e.g. formats with their own cache).
    - Skips post-write readback calls (``_read_back=True``).
    - Skips synthetic/in-memory test hosts without an ``adapter.py`` file on disk.
    - Respects ``TRANSLATOR_PARSE_CACHE=0`` and registered disk policies.
    """

    def __init__(self, host: Any) -> None:
        self._host = host
        self.manifest = host.manifest

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)

    def scan(self, path: Path, options: Mapping[str, Any] | None = None) -> Any:
        return self._host.scan(path, options)

    def extract(self, path: Path, options: Mapping[str, Any] | None = None) -> list[TextUnit]:
        if not parse_cache_enabled():
            return self._host.extract(path, options)
        if options and options.get(READ_BACK_OPTION):
            return self._host.extract(path, options)
        manifest = self._host.manifest
        if not getattr(manifest, "cacheable", True):
            return self._host.extract(path, options)
        directory = getattr(self._host, "directory", None)
        adapter_py = Path(directory) / "adapter.py" if directory is not None else None
        if adapter_py is None or not adapter_py.is_file():
            return self._host.extract(path, options)
        if not Path(path).is_file():
            return self._host.extract(path, options)
        raw_units = get_or_build_adapter_extract_facts(
            path,
            manifest_id=str(manifest.id),
            manifest_version=str(manifest.version),
            adapter_dir=adapter_py.parent,
            options=options,
            builder=lambda: [unit.to_dict() for unit in self._host.extract(path, options)],
            write_only_options=getattr(manifest, "write_only_options", None),
        )
        return [TextUnit.from_dict(item) for item in raw_units]

    def write(
        self,
        path: Path,
        units: Any,
        mode: str,
        out_path: Path,
        options: Mapping[str, Any],
    ) -> Any:
        return self._host.write(path, units, mode, out_path, options)


def wrap_adapter_host(host: Any) -> Any:
    """Wrap ``host`` with ``adapter.parse_facts`` caching when enabled; return ``host`` when off."""
    return CachedAdapterHost(host) if parse_cache_enabled() else host


__all__ = [
    "ADAPTER_FACTS_SCHEMA",
    "ADAPTER_PARSE_VER",
    "ADAPTER_SDK_DIR",
    "ADAPTER_WRITE_ONLY_OPTION_KEYS",
    "CachedAdapterHost",
    "NS_ADAPTER_PARSE_FACTS",
    "adapter_parse_parser_ver",
    "filter_adapter_extract_options",
    "get_or_build_adapter_extract_facts",
    "wrap_adapter_host",
]
