"""图纸类格式（CAD、PDF 矢量原位替换）共用的中立排版设置与缩放辅助。"""
from __future__ import annotations

from .fit import (
    DEFAULT_FIT_SETTINGS,
    DEFAULT_FIT_SETTINGS_ZH,
    DEFAULT_SCALE_RANGE,
    MIN_SCALE_RANGE,
    FitSettings,
    default_fit_settings,
    is_chinese_target,
    pick_scale,
    scale_parts,
    scale_splits,
)

__all__ = [
    "DEFAULT_FIT_SETTINGS",
    "DEFAULT_FIT_SETTINGS_ZH",
    "DEFAULT_SCALE_RANGE",
    "MIN_SCALE_RANGE",
    "FitSettings",
    "default_fit_settings",
    "is_chinese_target",
    "pick_scale",
    "scale_parts",
    "scale_splits",
]
