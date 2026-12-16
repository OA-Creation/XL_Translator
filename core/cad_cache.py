"""DWG → DXF conversions backed by the shared two-tier parse cache (L2 Tier B).

DWG 要先经外部转换器转成 DXF 才能读，一张图几秒到几分钟。默认启用共用解析缓存时，转换
结果统一存入 ``<APP_DATA_DIR>/cache/parse-v1/`` 的 ``cad.dxf_convert`` 命名空间（Tier B）：

- 缓存键仅包含源文件字节内容 SHA-256、转换器指纹（版本或可执行文件大小与修改时间）以及目标
  DXF 版本（支持默认的 ``ACAD2018`` 与老版本分栏拆分所需的 ``ACAD2007``），绝不写入源文件路径
  或文件名：移动、重命名或复制图纸仍可命中，改写内容或升级转换工具自动失效。
- 环境变量 ``TRANSLATOR_PARSE_CACHE=0`` 时，新解析缓存旁路，DWG→DXF 转换缓存回退到原有的
  ``cad-dxf-v1`` 行为（相同目录、相同 ``path + size + mtime_ns`` 键、相同清理逻辑，不删除旧目录），
  保持与本 PR 前完全一致的旧行为。
- 缓存只是加速，读写出错一律降级为未命中，绝不阻塞翻译。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from core import parse_cache

CACHE_DIRNAME = parse_cache.CACHE_DIRNAME
LEGACY_CACHE_DIRNAME = parse_cache.LEGACY_CAD_CACHE_DIRNAME
CAD_DXF_CONVERT_NAMESPACE = "cad.dxf_convert"
CAD_CONV_VER = "cad-conv-1"
DEFAULT_DXF_VERSION = "ACAD2018"
DEFAULT_MAX_BYTES = parse_cache.TIER_B_MAX_BYTES
DEFAULT_MAX_AGE_SECONDS = parse_cache.TIER_B_TTL_SECONDS

_COPY_CHUNK_BYTES = 1024 * 1024


def normalize_dxf_version(dxf_version: str | None) -> str:
    value = str(dxf_version or DEFAULT_DXF_VERSION).strip().upper()
    return value or DEFAULT_DXF_VERSION


def _executable_fingerprint(executable: str | Path | None) -> str | None:
    if not executable:
        return None
    try:
        stat = Path(executable).expanduser().stat()
    except OSError as exc:
        logger.debug(f"[CAD] 读取转换器可执行文件状态失败：{exc!r}")
        return None
    return f"oda:{stat.st_size}:{stat.st_mtime_ns}"


def _configured_oda_executable() -> Path | None:
    """Resolve the active ODA executable path from app data without running discovery."""
    import settings as settings_module

    oda_json = Path(settings_module.APP_DATA_DIR) / "plugins" / "cad-drawing-translator" / "oda.json"
    try:
        if oda_json.is_file():
            raw = json.loads(oda_json.read_text(encoding="utf-8")).get("path", "")
            if raw:
                candidate = Path(str(raw)).expanduser()
                if candidate.is_file():
                    return candidate
    except (OSError, ValueError, TypeError) as exc:
        logger.debug(f"[CAD] 读取 ODA 配置路径失败：{exc!r}")
    try:
        from core.oda_component_install import installed_executable

        managed = installed_executable()
        if managed is not None and managed.is_file():
            return managed
    except Exception as exc:  # noqa: BLE001 - best-effort converter fingerprint lookup
        logger.debug(f"[CAD] 查询托管 ODA 可执行文件失败：{exc!r}")
    return None


def converter_fingerprint(
    converter: Any = None,
    *,
    resolve_default_oda: bool = False,
) -> str:
    """Return a path-free fingerprint for the converter (size + mtime_ns or version)."""
    if converter is not None:
        explicit = getattr(converter, "fingerprint", None)
        if isinstance(explicit, str) and explicit.strip():
            return f"conv:{explicit.strip()}"
        executable = getattr(converter, "executable", None)
        if executable is not None:
            fp = _executable_fingerprint(executable)
            if fp is not None:
                return fp
            return "oda:unverified"
        version = getattr(converter, "version", None)
        if isinstance(version, str) and version.strip():
            return f"conv:{version.strip()}"
        return "default"
    if resolve_default_oda:
        configured = _configured_oda_executable()
        if configured is not None:
            fp = _executable_fingerprint(configured)
            if fp is not None:
                return fp
    return "default"


def _copy_file_with_sha256(source: Path, destination: Path) -> str:
    """Copy ``source`` to ``destination`` in 1 MiB chunks while computing its SHA-256."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with source.open("rb") as src_handle, destination.open("wb") as dst_handle:
        while True:
            chunk = src_handle.read(_COPY_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            dst_handle.write(chunk)
    return digest.hexdigest()


class CadDxfCache:
    """Content-addressed DWG → DXF conversion cache backed by ``SharedParseCache``.

    When ``TRANSLATOR_PARSE_CACHE=0``, falls back to the legacy flat ``cad-dxf-v1``
    behaviour (same root, ``path + size + mtime_ns`` key, and prune policy).
    """

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
        parse_cache_instance: parse_cache.SharedParseCache | None = None,
    ) -> None:
        self.max_bytes = max_bytes
        self.max_age_seconds = max_age_seconds
        self._explicit_root: Path | None = Path(root) if root is not None else None
        if parse_cache_instance is not None:
            self._parse_cache = parse_cache_instance
            self._resolve_default_oda = True
        elif root is None:
            self._parse_cache = parse_cache.default_parse_cache()
            self._resolve_default_oda = True
        else:
            tier_b_cap = max(1, int(max_bytes))
            disk = parse_cache.DiskParseStore(
                root=Path(root),
                tier_b_max_bytes=tier_b_cap,
                tier_b_max_entry_bytes=min(parse_cache.TIER_B_MAX_ENTRY_BYTES, tier_b_cap),
                tier_b_ttl_seconds=max_age_seconds,
            )
            self._parse_cache = parse_cache.SharedParseCache(disk=disk)
            self._resolve_default_oda = False

    def _legacy_root(self) -> Path:
        if self._explicit_root is not None:
            return self._explicit_root
        return parse_cache.legacy_cad_cache_root()

    @property
    def root(self) -> Path:
        if not parse_cache.parse_cache_enabled():
            return self._legacy_root()
        return self._parse_cache.root

    @property
    def parse_cache(self) -> parse_cache.SharedParseCache:
        return self._parse_cache

    def _parser_version(self, converter: Any = None) -> str:
        fp = converter_fingerprint(converter, resolve_default_oda=self._resolve_default_oda)
        return f"{CAD_CONV_VER}:{fp}"

    # ── Legacy cad-dxf-v1 path (active only when TRANSLATOR_PARSE_CACHE=0) ────

    @staticmethod
    def _legacy_key(source: Path) -> str | None:
        try:
            stat = source.stat()
        except OSError as exc:
            logger.debug(f"[CAD] 计算旧版转换缓存键失败：{exc!r}")
            return None
        identity = f"{source.resolve()}\0{stat.st_size}\0{stat.st_mtime_ns}"
        return hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest()

    def _legacy_entry(self, source: Path) -> Path | None:
        key = self._legacy_key(source)
        return self._legacy_root() / f"{key}.dxf" if key else None

    def _legacy_lookup(self, source: Path, *, dxf_version: str) -> Path | None:
        if normalize_dxf_version(dxf_version) != DEFAULT_DXF_VERSION:
            return None
        entry = self._legacy_entry(source)
        if entry is None or not entry.is_file():
            return None
        try:
            os.utime(entry)
        except OSError as exc:
            logger.debug(f"[CAD] 更新旧版缓存文件访问时间失败（忽略）：{exc!r}")
        return entry

    def _legacy_store(self, source: Path, dxf: str | Path, *, dxf_version: str) -> Path | None:
        if normalize_dxf_version(dxf_version) != DEFAULT_DXF_VERSION:
            return None
        entry = self._legacy_entry(source)
        if entry is None:
            return None
        legacy_root = self._legacy_root()
        temporary: str | None = None
        try:
            legacy_root.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=legacy_root, suffix=".part")
            os.close(handle)
            shutil.copyfile(dxf, temporary)
            os.replace(temporary, entry)
        except OSError as exc:
            logger.warning(f"[CAD] 无法缓存转换后的图纸：{exc!r}")
            if temporary:
                Path(temporary).unlink(missing_ok=True)
            return None
        self._legacy_prune()
        return entry

    def _legacy_prune(self) -> None:
        legacy_root = self._legacy_root()
        try:
            entries = [path for path in legacy_root.glob("*.dxf") if path.is_file()]
        except OSError as exc:
            logger.debug(f"[CAD] 扫描旧版缓存目录失败（忽略）：{exc!r}")
            return
        now = time.time()
        survivors: list[tuple[float, int, Path]] = []
        for path in entries:
            try:
                stat = path.stat()
            except OSError as exc:
                logger.debug(f"[CAD] 读取旧版缓存文件状态失败（跳过）：{exc!r}")
                continue
            if now - stat.st_mtime > self.max_age_seconds:
                path.unlink(missing_ok=True)
                continue
            survivors.append((stat.st_mtime, stat.st_size, path))
        total = sum(size for _mtime, size, _path in survivors)
        for _mtime, size, path in sorted(survivors):
            if total <= self.max_bytes:
                break
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug(f"[CAD] 淘汰旧版缓存文件失败（跳过）：{exc!r}")
                continue
            total -= size
        for leftover in legacy_root.glob("*.part"):
            try:
                if now - leftover.stat().st_mtime > 3600:
                    leftover.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug(f"[CAD] 清理旧版残留 .part 文件失败（忽略）：{exc!r}")

    # ── Unified API ───────────────────────────────────────────────────────────

    def key(
        self,
        source: str | Path,
        *,
        dxf_version: str = DEFAULT_DXF_VERSION,
        converter: Any = None,
        source_sha256: str | None = None,
    ) -> str | None:
        """Build the cache key for ``source`` (content-hash only when parse cache is on)."""
        src = Path(source)
        if not parse_cache.parse_cache_enabled():
            return self._legacy_key(src)
        try:
            src_sha = source_sha256 or self._parse_cache.hash_file(src)
        except OSError as exc:
            logger.debug(f"[CAD] 计算转换缓存键失败：{exc!r}")
            return None
        return self._parse_cache.make_key(
            CAD_DXF_CONVERT_NAMESPACE,
            src_sha,
            self._parser_version(converter),
            {"dxf_version": normalize_dxf_version(dxf_version)},
        )

    def lookup(
        self,
        source: str | Path,
        *,
        dxf_version: str = DEFAULT_DXF_VERSION,
        converter: Any = None,
        source_sha256: str | None = None,
    ) -> Path | None:
        """Return a cached DXF blob path to open/copy immediately, or ``None`` on miss.

        Callers must open or copy the returned path right away and never retain it
        across later operations (a concurrent ``prune()`` may unlink it).
        """
        src = Path(source)
        if not parse_cache.parse_cache_enabled():
            return self._legacy_lookup(src, dxf_version=dxf_version)
        cache_key = self.key(
            src,
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )
        if cache_key is None:
            return None
        return self._parse_cache.get_blob_path(cache_key)

    def copy_to(
        self,
        source: str | Path,
        destination: str | Path,
        *,
        dxf_version: str = DEFAULT_DXF_VERSION,
        converter: Any = None,
        source_sha256: str | None = None,
    ) -> bool:
        """Copy the cached DXF for ``source`` into ``destination`` immediately."""
        return (
            self.copy_to_with_hash(
                source,
                destination,
                dxf_version=dxf_version,
                converter=converter,
                source_sha256=source_sha256,
            )
            is not None
        )

    def copy_to_with_hash(
        self,
        source: str | Path,
        destination: str | Path,
        *,
        dxf_version: str = DEFAULT_DXF_VERSION,
        converter: Any = None,
        source_sha256: str | None = None,
    ) -> str | None:
        """Copy the cached DXF into ``destination`` and return the copied DXF's SHA-256."""
        blob = self.lookup(
            source,
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )
        if blob is None:
            return None
        dest = Path(destination)
        try:
            return _copy_file_with_sha256(blob, dest)
        except OSError as exc:
            logger.debug(f"[CAD] 复制缓存 DXF 失败，按未命中回退：{exc!r}")
            dest.unlink(missing_ok=True)
            return None

    def store(
        self,
        source: str | Path,
        dxf: str | Path,
        *,
        dxf_version: str = DEFAULT_DXF_VERSION,
        converter: Any = None,
        source_sha256: str | None = None,
    ) -> Path | None:
        """Atomically store a freshly converted DXF into L2 Tier B (or legacy cache if switch=0)."""
        src = Path(source)
        if not parse_cache.parse_cache_enabled():
            return self._legacy_store(src, dxf, dxf_version=dxf_version)
        cache_key = self.key(
            src,
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )
        if cache_key is None:
            return None
        try:
            return self._parse_cache.put_blob_file(
                cache_key,
                dxf,
                namespace=CAD_DXF_CONVERT_NAMESPACE,
                ext="dxf",
            )
        except OSError as exc:
            logger.warning(f"[CAD] 无法缓存转换后的图纸：{exc!r}")
            return None

    def get_or_convert(
        self,
        source: str | Path,
        destination: str | Path,
        convert_fn: Callable[[Path, Path], Any],
        *,
        dxf_version: str = DEFAULT_DXF_VERSION,
        converter: Any = None,
        source_sha256: str | None = None,
        should_stop: Callable[[], bool] | None = None,
        stop_errors: tuple[type[BaseException], ...] = (),
    ) -> tuple[bool, str]:
        """Populate ``destination`` from cache or run ``convert_fn`` under SingleFlight.

        Returns ``(converted_by_this_call, dxf_sha256)``. When ``TRANSLATOR_PARSE_CACHE=0``
        SingleFlight and ``parse-v1`` are bypassed and the legacy ``cad-dxf-v1`` lookup/store
        path is used instead; a fresh conversion there returns ``""`` as the hash (unused).

        ``stop_errors`` are the caller's own "task stopped" exceptions. When the leader's
        conversion raises one, it becomes :class:`parse_cache.SingleFlightCancelled` so other
        tasks waiting on the same drawing retry instead of being stopped too.
        """
        src = Path(source)
        dest = Path(destination)
        if not parse_cache.parse_cache_enabled():
            legacy_sha = self.copy_to_with_hash(src, dest, dxf_version=dxf_version)
            if legacy_sha is not None:
                return False, legacy_sha
            convert_fn(src, dest)
            self._legacy_store(src, dest, dxf_version=dxf_version)
            # The legacy path never uses the hash; skip re-reading a possibly huge DXF.
            return True, ""

        cache_key = self.key(
            src,
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )
        if cache_key is None:
            convert_fn(src, dest)
            return True, self._hash_direct(dest)

        hit_sha = self.copy_to_with_hash(
            src,
            dest,
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )
        if hit_sha is not None:
            return False, hit_sha

        ran_here = False

        def _build() -> str:
            nonlocal ran_here
            # Re-check after winning leadership in case a previous leader just finished.
            existing_blob = self._parse_cache.get_blob_path(cache_key)
            if existing_blob is not None:
                try:
                    return self._parse_cache.hash_file(existing_blob)
                except OSError as exc:
                    logger.debug(f"[CAD] 复用刚生成的缓存 DXF 失败，改由本线程转换：{exc!r}")
            with tempfile.TemporaryDirectory(prefix="xl-cad-sf-") as tmp_dir:
                staged = Path(tmp_dir) / "converted.dxf"
                try:
                    convert_fn(src, staged)
                except stop_errors as exc:
                    raise parse_cache.SingleFlightCancelled(str(exc)) from exc
                ran_here = True
                dxf_sha = self._hash_direct(staged)
                try:
                    self._parse_cache.put_blob_file(
                        cache_key,
                        staged,
                        namespace=CAD_DXF_CONVERT_NAMESPACE,
                        ext="dxf",
                    )
                except OSError as exc:
                    # The DXF is already converted; a cache write failure must not fail the task.
                    logger.debug(f"[CAD] 转换好的 DXF 写入解析缓存失败，本次照常使用：{exc!r}")
                # Copy into caller's destination before the temp dir is cleaned up
                # so even when L2 rejects a huge/low-disk entry, the leader succeeds.
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(staged, dest)
                return dxf_sha

        built_sha = self._parse_cache.singleflight.do(
            f"{CAD_DXF_CONVERT_NAMESPACE}:{cache_key}",
            _build,
            should_stop=should_stop,
        )
        if ran_here and dest.is_file():
            return True, built_sha

        copied_sha = self.copy_to_with_hash(
            src,
            dest,
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )
        if copied_sha is not None:
            return False, copied_sha

        # Rare fallback: leader skipped disk write (low disk / entry over cap) or blob pruned.
        convert_fn(src, dest)
        return True, self._hash_direct(dest)

    @staticmethod
    def _hash_direct(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(_COPY_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    def prune(self) -> None:
        if not parse_cache.parse_cache_enabled():
            self._legacy_prune()
            return
        self._parse_cache.prune()
        if self._resolve_default_oda:
            legacy = parse_cache.legacy_cad_cache_root()
            if legacy.exists() and not legacy.is_symlink():
                try:
                    shutil.rmtree(legacy)
                except OSError as exc:
                    logger.debug(f"[CAD] 清理旧版 DWG 缓存目录失败（忽略）：{exc!r}")


def default_cad_cache() -> CadDxfCache:
    """Return a :class:`CadDxfCache` backed by the process-wide ``SharedParseCache``."""
    return CadDxfCache(parse_cache_instance=parse_cache.default_parse_cache())
