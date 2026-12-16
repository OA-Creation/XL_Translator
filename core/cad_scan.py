"""CAD 拖入/扫描阶段的 1 秒静默体检探针（天正/自定义代理实体检测）。

扫描 .dxf（以及已在缓存中转好的工作 .dxf）时，以流式行读取方式快速探测
``ACAD_PROXY_ENTITY`` 与天正/专业软件自定义对象特征（``TCH_*`` / ``TD_*``）。
检出后仅给出温和的非阻断提醒，绝不弹窗拦路或阻塞正常图纸翻译。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from core import cad_parse_cache

PROXY_ENTITY_WARNING = (
    "检出自定义代理对象（如天正构件），若其内部文字未翻出，建议先在原软件执行「图形导出 (T3)」后再翻译"
)

_BINARY_DXF_SENTINEL = b"AutoCAD Binary DXF"
_CUSTOM_CLASS_CODES = frozenset({"0", "1", "2", "100"})
_CUSTOM_PREFIXES = ("TCH_", "TD_")
_MAX_RECORDED_MARKERS = 12


@dataclass(frozen=True)
class CadProxyProbeResult:
    """单张图纸的代理实体快速体检结果。"""

    has_proxy: bool = False
    proxy_entity_count: int = 0
    tarch_marker_count: int = 0
    markers: tuple[str, ...] = ()
    checked: bool = False
    note: str = ""


def _is_custom_proxy_marker(value_upper: str) -> bool:
    if value_upper == "ACDBPROXYENTITY":
        return True
    return any(value_upper.startswith(prefix) for prefix in _CUSTOM_PREFIXES)


def scan_dxf_proxy_entities(
    path: str | Path,
    *,
    max_bytes: int = 32 * 1024 * 1024,
) -> CadProxyProbeResult:
    """流式快速扫描 DXF 文件中的自定义代理对象（ACAD_PROXY_ENTITY / TCH_ / TD_）。"""
    target = Path(path)
    if not target.is_file():
        return CadProxyProbeResult(has_proxy=False, checked=False)

    try:
        with target.open("rb") as raw:
            head = raw.read(32)
            if head.startswith(_BINARY_DXF_SENTINEL):
                data = head + raw.read(max(0, max_bytes - len(head)))
                upper = data.upper()
                proxy_count = upper.count(b"ACAD_PROXY_ENTITY")
                markers: list[str] = []
                if proxy_count:
                    markers.append("ACAD_PROXY_ENTITY")
                tarch_count = 0
                for prefix_bytes, label in ((b"TCH_", "TCH_"), (b"TD_", "TD_")):
                    hits = upper.count(prefix_bytes)
                    if hits:
                        tarch_count += hits
                        markers.append(label)
                has_proxy = proxy_count > 0 or tarch_count > 0
                return CadProxyProbeResult(
                    has_proxy=has_proxy,
                    proxy_entity_count=proxy_count,
                    tarch_marker_count=tarch_count,
                    markers=tuple(markers[:_MAX_RECORDED_MARKERS]),
                    checked=True,
                    note=PROXY_ENTITY_WARNING if has_proxy else "",
                )
    except OSError as exc:
        logger.debug(f"[CAD 体检] 无法读取 {target}：{exc!r}")
        return CadProxyProbeResult(has_proxy=False, checked=False)

    proxy_count = 0
    tarch_count = 0
    markers_list: list[str] = []
    markers_seen: set[str] = set()
    bytes_read = 0

    def _record_marker(name: str) -> None:
        if name not in markers_seen and len(markers_list) < _MAX_RECORDED_MARKERS:
            markers_seen.add(name)
            markers_list.append(name)

    try:
        with target.open("r", encoding="utf-8", errors="ignore") as handle:
            while bytes_read < max_bytes:
                code_line = handle.readline()
                if not code_line:
                    break
                value_line = handle.readline()
                if not value_line:
                    break
                bytes_read += len(code_line) + len(value_line)
                code = code_line.strip()
                if code not in _CUSTOM_CLASS_CODES:
                    continue
                value = value_line.strip()
                if not value:
                    continue
                upper_val = value.upper()
                if code == "0" and upper_val == "ACAD_PROXY_ENTITY":
                    proxy_count += 1
                    _record_marker("ACAD_PROXY_ENTITY")
                elif _is_custom_proxy_marker(upper_val):
                    tarch_count += 1
                    _record_marker(value)
    except OSError as exc:
        logger.debug(f"[CAD 体检] 扫描 DXF 代理实体失败 {target}：{exc!r}")
        return CadProxyProbeResult(has_proxy=False, checked=False)

    has_proxy = proxy_count > 0 or tarch_count > 0
    return CadProxyProbeResult(
        has_proxy=has_proxy,
        proxy_entity_count=proxy_count,
        tarch_marker_count=tarch_count,
        markers=tuple(markers_list),
        checked=True,
        note=PROXY_ENTITY_WARNING if has_proxy else "",
    )


def _decode_proxy_probe(raw: list[Any]) -> CadProxyProbeResult:
    return CadProxyProbeResult(
        has_proxy=bool(raw[0]),
        proxy_entity_count=int(raw[1]),
        tarch_marker_count=int(raw[2]),
        markers=tuple(str(m) for m in raw[3]),
        checked=bool(raw[4]),
        note=str(raw[5]),
    )


cad_parse_cache.register_proxy_probe_codec(_decode_proxy_probe)


def probe_cad_proxy(path: str | Path, *, cache: Any = None) -> CadProxyProbeResult:
    """对 .dxf 直接秒级体检；对 .dwg 如已有转换缓存工作 .dxf 则同步体检。"""
    target = Path(path)
    suffix = target.suffix.lower()
    parse_cache_instance = cad_parse_cache.resolve_parse_cache(cache) if cache is not None else None
    if suffix == ".dxf":
        return cad_parse_cache.get_or_build_cad_proxy_probe(
            target,
            probe_fn=scan_dxf_proxy_entities,
            unchecked_factory=lambda: CadProxyProbeResult(has_proxy=False, checked=False),
            parse_cache_instance=parse_cache_instance,
        )
    if suffix == ".dwg" and cache is not None:
        lookup = getattr(cache, "lookup", None) or getattr(cache, "get", None)
        if callable(lookup):
            try:
                cached = lookup(target)
            except Exception as exc:  # noqa: BLE001 - cache lookup is best-effort
                logger.debug(f"[CAD 体检] 读取 DWG 转换缓存失败 {target}：{exc!r}")
                cached = None
            if isinstance(cached, (str, Path)):
                cached_path = Path(cached)
                if cached_path.is_file():
                    return cad_parse_cache.get_or_build_cad_proxy_probe(
                        cached_path,
                        probe_fn=scan_dxf_proxy_entities,
                        unchecked_factory=lambda: CadProxyProbeResult(has_proxy=False, checked=False),
                        parse_cache_instance=parse_cache_instance,
                    )
    return CadProxyProbeResult(has_proxy=False, checked=False)
