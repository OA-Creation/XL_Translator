"""DWG → DXF conversions backed by the shared two-tier parse cache (L2 Tier B).

DWG 要先经外部转换器转成 DXF 才能读，一张图几秒到几分钟。启用共用解析缓存时，转换结果统一
存入 ``<APP_DATA_DIR>/cache/parse-v1/`` 的 ``cad.dxf_convert`` 命名空间（Tier B），经
:meth:`core.parse_cache.SharedParseCache.get_or_build_file_copy` 原子复制与 SingleFlight 去重：

- 缓存键仅包含源文件字节内容 SHA-256、转换器指纹（版本或可执行文件大小与修改时间）以及目标
  DXF 版本（支持默认的 ``ACAD2018`` 与老版本分栏拆分所需的 ``ACAD2007``），绝不写入源文件路径
  或文件名。
- 共用解析缓存默认开启；通过 ``TRANSLATOR_PARSE_CACHE=0`` 强制关闭时，通过唯一分派点 ``_backend()``
  回退到原有的 ``cad-dxf-v1`` 行为（相同目录、相同 ``path + size + mtime_ns`` 键、相同清理逻辑），
  保持与本改动前完全一致的旧行为。
- 缓存只是加速，读写出错一律降级为未命中，绝不阻塞翻译。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.cad import cad_parse_cache
from core import parse_cache

CACHE_DIRNAME = parse_cache.CACHE_DIRNAME
LEGACY_CACHE_DIRNAME = cad_parse_cache.LEGACY_CAD_CACHE_DIRNAME
CAD_DXF_CONVERT_NAMESPACE = "cad.dxf_convert"
CAD_CONV_VER = "cad-conv-1"
DEFAULT_DXF_VERSION = "ACAD2018"
DEFAULT_MAX_BYTES = parse_cache.TIER_B_MAX_BYTES
DEFAULT_MAX_AGE_SECONDS = parse_cache.TIER_B_TTL_SECONDS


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


def _safe_relative_path(value: str) -> Path | None:
    parts = [part for part in value.replace("\\", "/").split("/") if part]
    if not parts or any(part in (".", "..") for part in parts) or Path(value).is_absolute() or ":" in value:
        return None
    return Path(*parts)


def _configured_oda_executable() -> Path | None:
    """Resolve the active ODA executable path from app data without running discovery."""
    app_data = parse_cache.default_parse_cache_root().parent.parent
    oda_json = app_data / "plugins" / "cad-drawing-translator" / "oda.json"
    try:
        if oda_json.is_file():
            raw = json.loads(oda_json.read_text(encoding="utf-8")).get("path", "")
            if raw:
                candidate = Path(str(raw)).expanduser()
                if candidate.is_file():
                    return candidate
    except (OSError, ValueError, TypeError) as exc:
        logger.debug(f"[CAD] 读取 ODA 配置路径失败：{exc!r}")
    managed_root = app_data / "plugins" / "oda-converter"
    record_path = managed_root / "installed.json"
    try:
        if record_path.is_file():
            record = json.loads(record_path.read_text(encoding="utf-8"))
            if isinstance(record, dict):
                rel = _safe_relative_path(str(record.get("executable") or ""))
                if rel is not None:
                    managed = managed_root / rel
                    if not managed.is_symlink() and managed.is_file():
                        return managed
    except (OSError, ValueError, TypeError) as exc:
        logger.debug(f"[CAD] 读取托管 ODA 安装记录失败：{exc!r}")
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


def _copy_file_atomic(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(f".{destination.name}.{os.getpid()}.{uuid.uuid4().hex}.part")
    try:
        shutil.copyfile(source, tmp)
        os.replace(tmp, destination)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug(f"[CAD] 清理临时复制文件失败：{exc!r}")
        raise


class _LegacyDxfCacheBackend:
    """Legacy flat ``cad-dxf-v1`` backend (active when shared parse cache is off)."""

    def __init__(self, owner: CadDxfCache) -> None:
        self._owner = owner

    @property
    def root(self) -> Path:
        if self._owner._explicit_root is not None:
            return self._owner._explicit_root
        return cad_parse_cache.legacy_cad_cache_root()

    def key(
        self,
        source: Path,
        *,
        dxf_version: str,
        converter: Any,
        source_sha256: str | None,
    ) -> str | None:
        del dxf_version, converter, source_sha256
        try:
            stat = source.stat()
        except OSError as exc:
            logger.debug(f"[CAD] 计算旧版转换缓存键失败：{exc!r}")
            return None
        identity = f"{source.resolve()}\0{stat.st_size}\0{stat.st_mtime_ns}"
        return hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest()

    def _entry(self, source: Path) -> Path | None:
        cache_key = self.key(source, dxf_version=DEFAULT_DXF_VERSION, converter=None, source_sha256=None)
        return self.root / f"{cache_key}.dxf" if cache_key else None

    def lookup(
        self,
        source: Path,
        *,
        dxf_version: str,
        converter: Any,
        source_sha256: str | None,
    ) -> Path | None:
        del converter, source_sha256
        if normalize_dxf_version(dxf_version) != DEFAULT_DXF_VERSION:
            return None
        entry = self._entry(source)
        if entry is None or not entry.is_file():
            return None
        try:
            os.utime(entry)
        except OSError as exc:
            logger.debug(f"[CAD] 更新旧版缓存文件访问时间失败（忽略）：{exc!r}")
        return entry

    def hash_after_copy(self, destination: Path) -> str:
        del destination
        # The legacy path never reads the DXF hash; skip hashing.
        return ""

    def store(
        self,
        source: Path,
        dxf: str | Path,
        *,
        dxf_version: str,
        converter: Any,
        source_sha256: str | None,
    ) -> Path | None:
        del converter, source_sha256
        if normalize_dxf_version(dxf_version) != DEFAULT_DXF_VERSION:
            return None
        entry = self._entry(source)
        if entry is None:
            return None
        legacy_root = self.root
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
        self.prune()
        return entry

    def get_or_convert(
        self,
        source: Path,
        destination: Path,
        convert_fn: Callable[[Path, Path], Any],
        *,
        dxf_version: str,
        converter: Any,
        source_sha256: str | None,
        should_stop: Callable[[], bool] | None,
        stop_errors: tuple[type[BaseException], ...],
    ) -> tuple[bool, str]:
        del converter, source_sha256, should_stop, stop_errors
        if self._owner.copy_to(source, destination, dxf_version=dxf_version):
            return False, ""
        convert_fn(source, destination)
        self.store(source, destination, dxf_version=dxf_version, converter=None, source_sha256=None)
        return True, ""

    def prune(self) -> None:
        legacy_root = self.root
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
            if now - stat.st_mtime > self._owner.max_age_seconds:
                path.unlink(missing_ok=True)
                continue
            survivors.append((stat.st_mtime, stat.st_size, path))
        total = sum(size for _mtime, size, _path in survivors)
        for _mtime, size, path in sorted(survivors):
            if total <= self._owner.max_bytes:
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


class _SharedDxfCacheBackend:
    """Shared ``parse-v1`` Tier B backend using ``SharedParseCache.get_or_build_file_copy``."""

    def __init__(self, owner: CadDxfCache) -> None:
        self._owner = owner

    @property
    def _pc(self) -> parse_cache.SharedParseCache:
        return self._owner._parse_cache

    @property
    def root(self) -> Path:
        return self._pc.root

    def _parser_version(self, converter: Any = None) -> str:
        fp = converter_fingerprint(converter, resolve_default_oda=self._owner._resolve_default_oda)
        return f"{CAD_CONV_VER}:{fp}"

    @staticmethod
    def _opts(dxf_version: str) -> dict[str, str]:
        return {"dxf_version": normalize_dxf_version(dxf_version)}

    def key(
        self,
        source: Path,
        *,
        dxf_version: str,
        converter: Any,
        source_sha256: str | None,
    ) -> str | None:
        try:
            src_sha = source_sha256 or self._pc.hash_file(source)
        except OSError as exc:
            logger.debug(f"[CAD] 计算转换缓存键失败：{exc!r}")
            return None
        return self._pc.make_key(
            CAD_DXF_CONVERT_NAMESPACE,
            src_sha,
            self._parser_version(converter),
            self._opts(dxf_version),
        )

    def lookup(
        self,
        source: Path,
        *,
        dxf_version: str,
        converter: Any,
        source_sha256: str | None,
    ) -> Path | None:
        cache_key = self.key(
            source,
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )
        if cache_key is None:
            return None
        blob = self._pc.get_blob_path(cache_key)
        meta_key = self._pc.make_key(
            f"{CAD_DXF_CONVERT_NAMESPACE}.meta", cache_key, self._parser_version(converter), self._opts(dxf_version)
        )
        if blob is None:
            return None
        meta = self._pc.get_json(meta_key)
        try:
            if isinstance(meta, dict) and meta.get("dxf_sha256") not in (None, self._pc.hash_file(blob)):
                # 大小没变、内容坏了（写缓存时断电）：不丢掉重转的话，每次都会说用户的图纸损坏。
                self._pc.disk.invalidate_corrupt(cache_key, f"{CAD_DXF_CONVERT_NAMESPACE}: sha256 mismatch")
                return None
        except OSError as exc:
            logger.debug(f"[CAD] 核对缓存图纸失败，按未命中处理：{exc!r}")
            return None
        return blob

    def hash_after_copy(self, destination: Path) -> str:
        return self._pc.hash_file(destination)

    def store(
        self,
        source: Path,
        dxf: str | Path,
        *,
        dxf_version: str,
        converter: Any,
        source_sha256: str | None,
    ) -> Path | None:
        parser_ver = self._parser_version(converter)
        opts = self._opts(dxf_version)
        cache_key = self.key(
            source,
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )
        if cache_key is None:
            return None
        try:
            stored = self._pc.put_blob_file(
                cache_key,
                dxf,
                namespace=CAD_DXF_CONVERT_NAMESPACE,
                ext="dxf",
            )
            if stored is not None:
                meta_ns = f"{CAD_DXF_CONVERT_NAMESPACE}.meta"
                meta_key = self._pc.make_key(meta_ns, cache_key, parser_ver, opts)
                self._pc.put_json(
                    meta_key,
                    {"dxf_sha256": self._pc.hash_file(dxf)},
                    namespace=meta_ns,
                )
            return stored
        except OSError as exc:
            logger.warning(f"[CAD] 无法缓存转换后的图纸：{exc!r}")
            return None

    def get_or_convert(
        self,
        source: Path,
        destination: Path,
        convert_fn: Callable[[Path, Path], Any],
        *,
        dxf_version: str,
        converter: Any,
        source_sha256: str | None,
        should_stop: Callable[[], bool] | None,
        stop_errors: tuple[type[BaseException], ...],
    ) -> tuple[bool, str]:
        parser_ver = self._parser_version(converter)
        opts = self._opts(dxf_version)
        path_or_sha: str | Path = source_sha256 if source_sha256 else source
        self.lookup(source, dxf_version=dxf_version, converter=converter, source_sha256=source_sha256)  # 坏了的先丢掉

        def _build(dest: Path) -> dict[str, str]:
            convert_fn(source, dest)
            return {"dxf_sha256": self._pc.hash_file(dest)}

        try:
            hit, meta = self._pc.get_or_build_file_copy(
                CAD_DXF_CONVERT_NAMESPACE,
                path_or_sha,
                parser_ver,
                opts,
                destination,
                _build,
                ext="dxf",
                allow_disk_cache=True,
                should_stop=should_stop,
                stop_errors=stop_errors,
            )
        except parse_cache.SingleFlightCancelled as exc:
            if stop_errors:
                raise stop_errors[0]("任务已停止。") from exc
            raise

        dxf_sha = (
            str(meta["dxf_sha256"])
            if isinstance(meta, dict) and meta.get("dxf_sha256")
            else self._pc.hash_file(destination)
        )
        return (not hit), dxf_sha

    def prune(self) -> None:
        self._pc.prune()
        if self._owner._resolve_default_oda:
            legacy = cad_parse_cache.legacy_cad_cache_root()
            if legacy.exists() and not legacy.is_symlink():
                try:
                    shutil.rmtree(legacy)
                except OSError as exc:
                    logger.debug(f"[CAD] 清理旧版 DWG 缓存目录失败（忽略）：{exc!r}")


class CadDxfCache:
    """Content-addressed DWG → DXF conversion cache backed by ``SharedParseCache``.

    Dispatches once in :meth:`_backend` between the shared ``parse-v1`` backend and
    the legacy flat ``cad-dxf-v1`` backend when ``TRANSLATOR_PARSE_CACHE`` is off.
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
        self._legacy = _LegacyDxfCacheBackend(self)
        self._shared = _SharedDxfCacheBackend(self)

    def _backend(self) -> _SharedDxfCacheBackend | _LegacyDxfCacheBackend:
        return self._shared if parse_cache.parse_cache_enabled() else self._legacy

    @property
    def root(self) -> Path:
        return self._backend().root

    @property
    def parse_cache(self) -> parse_cache.SharedParseCache:
        return self._parse_cache

    def key(
        self,
        source: str | Path,
        *,
        dxf_version: str = DEFAULT_DXF_VERSION,
        converter: Any = None,
        source_sha256: str | None = None,
    ) -> str | None:
        """Build the cache key for ``source`` (content-hash only when parse cache is on)."""
        return self._backend().key(
            Path(source),
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )

    def lookup(
        self,
        source: str | Path,
        *,
        dxf_version: str = DEFAULT_DXF_VERSION,
        converter: Any = None,
        source_sha256: str | None = None,
    ) -> Path | None:
        """Return a cached DXF blob path to open/copy immediately, or ``None`` on miss."""
        return self._backend().lookup(
            Path(source),
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )

    def copy_to(
        self,
        source: str | Path,
        destination: str | Path,
        *,
        dxf_version: str = DEFAULT_DXF_VERSION,
        converter: Any = None,
        source_sha256: str | None = None,
    ) -> bool:
        """Copy the cached DXF for ``source`` into ``destination`` atomically."""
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
        """Atomically copy the cached DXF into ``destination`` and return its SHA-256 (or ``""`` on legacy)."""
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
            _copy_file_atomic(blob, dest)
            return self._backend().hash_after_copy(dest)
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
        """Atomically store a freshly converted DXF into L2 Tier B (or legacy cache when off)."""
        return self._backend().store(
            Path(source),
            dxf,
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
        )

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

        Returns ``(converted_by_this_call, dxf_sha256)``.
        """
        return self._backend().get_or_convert(
            Path(source),
            Path(destination),
            convert_fn,
            dxf_version=dxf_version,
            converter=converter,
            source_sha256=source_sha256,
            should_stop=should_stop,
            stop_errors=stop_errors,
        )

    def prune(self) -> None:
        self._backend().prune()


def default_cad_cache() -> CadDxfCache:
    """Return a :class:`CadDxfCache` backed by the process-wide ``SharedParseCache``."""
    return CadDxfCache(parse_cache_instance=parse_cache.default_parse_cache())
