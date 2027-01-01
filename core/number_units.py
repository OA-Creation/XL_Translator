"""整段只有数字、符号和计量单位的文字（「62 MPa」「10–20 mm」「380 V / 50 Hz」）。

这种文字在哪种用拉丁字母写单位的语言里都一样，模型原样还回来就是对的，不算没翻、不标需复核。
单位表只收国际通用的符号，大小写照写；「3 pcs」「4 days」「5 rooms」「10 CV」里的是词或各国不同的缩写，
不在表里，照旧按没翻处理。只管「原样还回来算不算对」，不管送不送去翻（小数点写法可能要改，仍然要送）。
"""

from __future__ import annotations

import re

from core.text_language import LATIN_TARGET_LANGS
from core.zh_hant import lang_base

# 中日韩文里单位也直接写拉丁符号；俄文、阿拉伯文等有自己的写法（МПа），原样还回来不一定对。
_SYMBOL_TARGETS = LATIN_TARGET_LANGS | {"zh", "ja", "ko"}

_UNITS = (
    "km", "m", "dm", "cm", "mm", "μm", "nm", "ha",
    "t", "kg", "g", "mg", "μg", "L", "l", "dL", "mL", "ml",
    "h", "min", "s", "ms", "μs",
    "N", "kN", "MN", "Nm", "kNm", "Pa", "hPa", "kPa", "MPa", "GPa", "bar", "mbar",
    "J", "kJ", "MJ", "GJ", "W", "kW", "MW", "GW", "Wh", "kWh", "MWh", "GWh",
    "V", "kV", "mV", "A", "kA", "mA", "Ah", "VA", "kVA", "MVA", "var", "kvar", "Mvar",
    "Hz", "kHz", "MHz", "GHz", "Ω", "kΩ", "MΩ", "mΩ", "F", "μF", "nF", "pF",
    "K", "°C", "℃", "°F", "°", "mol", "lm", "lx", "cd", "dB", "%", "‰",
    # 图纸、设备表里常见的不规范大小写，只可能是单位。
    "Kg", "KG", "Kn", "KN", "Kpa", "KPa", "KPA", "Mpa", "MPA", "Kv", "KV", "Kw", "KW", "KVA", "HZ",
)
_UNIT = (
    "(?:" + "|".join(sorted(map(re.escape, _UNITS), key=len, reverse=True)) + r")"
    r"(?:\^?[-−]?[23]|[²³]|[⁻]?[¹²³])?(?![^\W\d_])"
)
_TOKEN_RE = re.compile(
    r"(?P<number>\d+(?:[.,' \u00a0\u2009\u202f]\d+)*)"
    rf"|(?P<unit>{_UNIT})"
    r"|(?P<join>\s*[/·⋅*]\s*\(?)"
    r"|(?P<space>\s+)"
    r"|(?P<sign>[≥≤<>=≈~±+\-−–—×xX,;:()\[\]φΦØ⌀])"
)
# 「1.500 kg」「1,000 kVA」：千分位还是小数，各国读法相反，换了语言不能原样留着。0 开头的
# （「0.125 mm」）只能是小数。
_GROUPED_RE = re.compile(r"(?<![\d.,])(?!0[.,])\d+[.,]\d{3}(?!\d)")
# 这几种语言的小数不用逗号，「0,6 MPa」原样留着是没改写法。
_DOT_DECIMAL_TARGETS = frozenset({"en", "zh", "ja", "ko"})


def is_measurement(text: str) -> bool:
    """整段只有数字、符号和计量单位，并且至少有一个数字。单位前面必须是数字，或者另一个单位加 /、·（kN/m²）。"""
    value = str(text or "").strip().replace("µ", "μ").replace("\u2126", "Ω")
    position, has_number, before = 0, False, ""
    while position < len(value):
        match = _TOKEN_RE.match(value, position)
        if match is None:
            return False
        kind = str(match.lastgroup)
        if kind == "unit" and before not in {"number", "unit+join"}:
            return False
        if kind == "number":
            has_number = True
        if kind != "space":
            before = "unit+join" if kind == "join" and before == "unit" else kind
        position = match.end()
    return has_number


def is_kept_measurement(source: str, translation: str | None, target_lang: str) -> bool:
    """「62 MPa」原样还回来：对的，不算没翻。数字写法可能要改的（千分位、小数逗号）不算。"""
    text = str(source or "").strip()
    target = lang_base(target_lang)
    return (
        text == str(translation or "").strip()
        and target in _SYMBOL_TARGETS
        and not _GROUPED_RE.search(text)
        and not (target in _DOT_DECIMAL_TARGETS and re.search(r"\d,\d", text))
        and is_measurement(text)
    )
