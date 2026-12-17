"""CAD 与 PDF 原位替换共用的字号缩放设置与比例拆分辅助。

纯标准库、零格式依赖的中立模块：供 CAD 排版、PDF 矢量原位写回、`settings.py` 与 `api/`
共享同一套缩放档位（默认比例 → 每档降 0.1 → 最小比例）与先收字宽再降字高的拆法。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Protocol

# 默认比例之后每档再缩多少。
_SCALE_STEP = 0.1
# 设置的取值范围（界面同样限制，这里兜底旧数据和手改的 settings.json）。
DEFAULT_SCALE_RANGE = (0.5, 1.0)
MIN_SCALE_RANGE = (0.3, 1.0)
# 整体缩放（字高缩放 × 字宽缩放）不小于 0.7 时只收字宽，字高不变，和旁边的文字、
# 标注线还对得齐；再多才开始降字高，字宽停在原来的 0.7。
_WIDTH_ONLY_SCALE = 0.7


class _HasTiers(Protocol):
    def tiers(self) -> list[float]: ...


def _parse_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def is_chinese_target(target_lang: str) -> bool:
    """目标语言是不是中文（简体、繁体都算）。"""
    return str(target_lang or "").strip().lower().startswith(("zh", "cn"))


@dataclass(frozen=True)
class FitSettings:
    """放不下时缩到多少：先到 ``default_scale``，再按 0.1 一档降到 ``min_scale``。"""

    default_scale: float = 0.7
    min_scale: float = 0.4

    def normalized(self) -> "FitSettings":
        default = min(max(_parse_float(self.default_scale, 0.7), DEFAULT_SCALE_RANGE[0]), DEFAULT_SCALE_RANGE[1])
        minimum = min(max(_parse_float(self.min_scale, 0.4), MIN_SCALE_RANGE[0]), default)
        return FitSettings(round(default, 2), round(minimum, 2))

    def tiers(self) -> list[float]:
        """从大到小的各档整体缩放比例，第一档是默认比例，最后一档是最小比例。"""
        settings = self.normalized()
        tiers = [settings.default_scale]
        current = settings.default_scale
        while current - _SCALE_STEP > settings.min_scale + 1e-9:
            current = round(current - _SCALE_STEP, 2)
            tiers.append(current)
        if tiers[-1] > settings.min_scale + 1e-9:
            tiers.append(settings.min_scale)
        return tiers


# 两套默认比例，按目标语言自动套用（2026-10-13 用 4 张真实图纸实测，见 PR 说明）：
# * 中文译成外文：译文普遍是原文的三四倍宽，同一张图里要缩的字成百上千，先统一缩到 0.7，
#   同一张图里缩过的字大小一致；再往下最多到 0.4；降到 0.3 也只多放下约一成，字却小得难认。
# * 外文译成中文：只有百分之几的译文比原文宽，多是「C → 丙」「N° → 序号」这类只长两三成的，
#   刚好放下要 0.8 上下。初始比例取 1.0：不预先统一缩小，放不下时从原字号起每次缩 0.1，
#   缩到刚好放下为止，整张图的观感和原图一致。最小比例同样 0.4：
#   双语时新增的中文行要挤进原文和下一行之间，提高到 0.5，放不下的行会从约四成升到六成多。
DEFAULT_FIT_SETTINGS = FitSettings(0.7, 0.4)
DEFAULT_FIT_SETTINGS_ZH = FitSettings(1.0, 0.4)


def default_fit_settings(target_lang: str) -> FitSettings:
    """目标语言对应的那套默认比例。"""
    return DEFAULT_FIT_SETTINGS_ZH if is_chinese_target(target_lang) else DEFAULT_FIT_SETTINGS


def scale_parts(scale: float) -> tuple[float, float]:
    """``(字高缩放, 字宽缩放)``，两者相乘等于 ``scale``：先收字宽，收到 0.7 再降字高。

    CAD 排版与 PDF 原位替换写回译文共用同一套拆法。"""
    if scale >= _WIDTH_ONLY_SCALE:
        return 1.0, scale
    return scale / _WIDTH_ONLY_SCALE, _WIDTH_ONLY_SCALE


def pick_scale(fit: float, settings: _HasTiers) -> tuple[float, bool]:
    """按档位挑整体缩放比例：``(比例, 是否放得下)``。

    ``fit`` 是刚好放下需要的比例。能放下的最大一档就是答案；连最小比例都放不下时
    停在最小比例。
    """
    tiers = settings.tiers()
    for tier in tiers:
        if tier <= fit + 1e-9:
            return tier, True
    return tiers[-1], False


def scale_splits(scale: float, can_narrow: bool) -> list[tuple[float, float]]:
    """整体缩放 ``scale`` 可以怎么拆成 ``(字高比例, 压窄比例)``：先试和单行文字一样先压窄的拆法
    （字高不变，和旁边对得齐），横向放得下、竖向放不下（双语多一行、折行）时再试只降字高。"""
    splits = [scale_parts(scale)] if can_narrow else []
    if (scale, 1.0) not in splits:
        splits.append((scale, 1.0))
    return splits
