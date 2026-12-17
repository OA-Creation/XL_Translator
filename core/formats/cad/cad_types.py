"""Pure frozen data types shared across CAD parsing, scanning, and parse caching.

Zero-dependency leaf module so ``core.cad_parse_cache`` can serialize and
deserialize ``.cadpack`` entries directly without import-order side effects or
circular imports with ``core.cad_translation`` / ``core.cad_scan``.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CadTextRun:
    """A translatable run inside an entity, excluding MTEXT controls.

    ``parts``：一句话被换字体、下划线这类格式代码切成几段时（「平面{\\fSimSun;图}」），
    几段合成一个 run 送去翻译，写回时译文放在第一段，其余几段清空，格式代码照留。
    空着表示整个 ``start:end`` 就是一段。
    """

    start: int
    end: int
    text: str
    parts: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class CadTextUnit:
    """One logical text entity and the DXF record positions it occupies."""

    unit_id: str
    entity_type: str
    record_indices: tuple[int, ...]
    original: str
    plain_text: str
    visible: bool = True
    metadata: bool = False
    runs: tuple[CadTextRun, ...] = ()
    # 尺寸标注 *D 匿名图块里显示的那份文字：不单独送翻译，跟着这里记的替代文字（原样，含 <>）的译文改
    # （见 derive_dimension_translations）。空字符串表示普通文字。
    derived_from: str = ""


@dataclass(frozen=True)
class CadProxyProbeResult:
    """单张图纸的代理实体快速体检结果。"""

    has_proxy: bool = False
    proxy_entity_count: int = 0
    tarch_marker_count: int = 0
    markers: tuple[str, ...] = ()
    checked: bool = False
    note: str = ""


__all__ = [
    "CadProxyProbeResult",
    "CadTextRun",
    "CadTextUnit",
]
