"""中性包 core.drawing 的导出、缩放档位行为与旧路径重导出兼容测试。"""
from __future__ import annotations

from core.formats.cad import cad_geometry, cad_layout
from core import drawing
from core.drawing import (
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


def test_core_drawing_reexports_match_cad_layout_and_geometry() -> None:
    for name in (
        "FitSettings",
        "DEFAULT_FIT_SETTINGS",
        "DEFAULT_FIT_SETTINGS_ZH",
        "DEFAULT_SCALE_RANGE",
        "MIN_SCALE_RANGE",
        "default_fit_settings",
        "is_chinese_target",
        "scale_parts",
        "pick_scale",
        "scale_splits",
    ):
        assert getattr(cad_layout, name) is getattr(drawing, name)
    for name in ("scale_parts", "pick_scale", "scale_splits"):
        assert getattr(cad_geometry, name) is getattr(drawing, name)


def test_fit_settings_and_scale_helpers_behave_consistently() -> None:
    assert DEFAULT_SCALE_RANGE == (0.5, 1.0)
    assert MIN_SCALE_RANGE == (0.3, 1.0)
    assert is_chinese_target("zh") is True
    assert is_chinese_target("zh-Hant") is True
    assert is_chinese_target("cn") is True
    assert is_chinese_target("fr") is False
    assert default_fit_settings("zh") == DEFAULT_FIT_SETTINGS_ZH
    assert default_fit_settings("en") == DEFAULT_FIT_SETTINGS

    assert FitSettings(0.6, 0.9).normalized() == FitSettings(0.6, 0.6)
    assert FitSettings(2.0, 0.1).normalized() == FitSettings(1.0, 0.3)
    assert FitSettings("bad", None).normalized() == FitSettings(0.7, 0.4)  # type: ignore[arg-type]
    assert FitSettings(0.75, 0.5).tiers() == [0.75, 0.65, 0.55, 0.5]

    assert scale_parts(0.8) == (1.0, 0.8)
    assert scale_parts(0.7) == (1.0, 0.7)
    height_scale, width_scale = scale_parts(0.49)
    assert abs(height_scale - 0.7) < 1e-9 and width_scale == 0.7
    assert pick_scale(0.82, DEFAULT_FIT_SETTINGS_ZH) == (0.8, True)
    assert pick_scale(0.2, DEFAULT_FIT_SETTINGS) == (0.4, False)
    assert scale_splits(0.7, True) == [(1.0, 0.7), (0.7, 1.0)]
    assert scale_splits(0.7, False) == [(0.7, 1.0)]
