"""图纸里旁边已有的译文，规则层与第 2 层模型核对结果之间的衔接（CAD 排版：已有译文三层识别）。

maple 2026-12-14 确认的三层方案：

1. 规则先判（免费，:func:`core.cad_layout_units.find_existing_translations`）：上下紧贴的一对、编号块按
   「编号 + 条数」整块配对、一列单行旁边的一整段。能确定的直接跳过；
2. 拿不准的交给文本模型（登记在统一核心接入点① ``R1.16``，``core.translation_core.rules_drawing``，
   提示词与分批协议在 :mod:`core.translation_core.pair_check`）：规则只看得出挨得近的（整段对照、只对上
   前几条的编号块），和紧贴着、数字或长度对不上的一对，把原文 A 和旁边的外文 B 成对发给「统一与复核」的
   模型（没配就用文本翻译模型），问「B 里是不是已经有 A 的译文」，一次批量问几十对；
3. 看图只做兜底：文字本身读不出来（乱码还原不了）、或拆得太碎的少数区域。老编码乱码现在已能按 GBK 还原
   （第 2 步），体检样图和已知真图里还没有要看图的情形，先不做。

模型答不上（请求失败、回答解析不出来）的，按规则那一层的结果办，不因为模型出错多翻或少翻。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from core.formats.cad.cad_layout_units import ExistingTranslation
from core.translation_core.pair_check import (
    BATCH_PAIRS,
    MAX_CANDIDATE_CHARS,
    Judge,
    PairCheck,
    PairCheckResult,
    build_request,
    check_pairs,
    parse_answer,
)


def checks_for(
    existing: dict[str, ExistingTranslation], unsure: Sequence[ExistingTranslation],
) -> list[PairCheck]:
    """要问的：规则跳过了但拿不准的（整段对照、只对上前几条的编号块），加上紧贴着但对不上的一对。"""
    checks = [
        PairCheck(item.unit_id, item.source, item.partner, "review")
        for item in existing.values() if not item.confident
    ]
    checks += [
        PairCheck(item.unit_id, item.source, item.partner, "near")
        for item in unsure if item.unit_id not in existing
    ]
    return checks


def apply_pair_check_result(
    existing: dict[str, ExistingTranslation],
    unsure: Sequence[ExistingTranslation],
    result: PairCheckResult | None,
) -> dict[str, ExistingTranslation]:
    """把核心第 2 层核对结果合并回规则层的已有译文表（不调模型）。

    模型说是的变成有把握（不再列复核）、跳过；规则跳过但模型说不是的拿回来翻译；
    紧贴着、规则没认而模型说是的也跳过。没有核对结果（``None``）原样返回。
    """
    if result is None:
        return existing
    updated: dict[str, ExistingTranslation] = {}
    for unit_id, item in existing.items():
        if item.confident or unit_id not in result.rejected:
            confident = item.confident or unit_id in result.confirmed
            updated[unit_id] = ExistingTranslation(item.unit_id, item.source, item.partner, confident)
    for item in unsure:
        if item.unit_id in result.confirmed and item.unit_id not in updated:
            updated[item.unit_id] = ExistingTranslation(item.unit_id, item.source, item.partner, True)
    return updated


def apply_model_check(
    existing: dict[str, ExistingTranslation],
    unsure: Sequence[ExistingTranslation],
    judge: Judge | None,
    *,
    source_lang: str,
    target_lang: str,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[dict[str, ExistingTranslation], PairCheckResult | None]:
    """问完以后的已有译文：供直接传 ``judge`` 的单测调用；主流程经统一核心 ``R1.16`` 交接。"""
    checks = checks_for(existing, unsure)
    if judge is None or not checks:
        return existing, None
    result = judge(checks, source_lang=source_lang, target_lang=target_lang, should_stop=should_stop)
    if result is None:
        return existing, None
    return apply_pair_check_result(existing, unsure, result), result


#: 旧记录没记是图上哪一处，或图纸重新转换后编号变了，分不清这一处当时翻没翻：照翻，不让译文悄悄消失。
PAIR_UNKNOWN_REVIEW = "原图旁边已有外文，记录里看不出这一处上次翻没翻，已按要翻的处理，请核对"


@dataclass(frozen=True)
class RecordedPairs:
    """上次翻译时认定「原图旁边已有译文、不翻」的结果；对照表重新写回时照它来，不再判断一遍。

    ``units`` 是逐处记下的（图上原样的字、判断结果）；旧记录没有（``None``），只能从跳过的原文（``skipped``）和已送翻的文字（``sent``）推出来。
    """

    units: tuple[tuple[str, ExistingTranslation], ...] | None
    skipped: tuple[str, ...]
    sent: frozenset[str]

    @classmethod
    def from_manifest(cls, manifest: Mapping[str, Any]) -> RecordedPairs:
        """逐张清单里的记录；连跳过的原文都没记的，是还不会跳过的版本（v11.3 及以前）翻的：每一处都翻过。"""
        skipped = manifest.get("existing_translation_skipped") or []
        units = manifest.get("existing_translation_units")
        return cls(
            units=tuple(
                (
                    str(item["text"]),
                    ExistingTranslation(str(item["unit_id"]), str(item["source"]), str(item["translation"]), bool(item["confident"])),
                )
                for item in units
            ) if isinstance(units, list) else None,
            skipped=tuple(map(str, skipped)),
            sent=frozenset(
                str(unit.get("unit_id") or "").removeprefix("merge:")
                for unit in manifest.get("units") or [] if isinstance(unit, dict)
            ),
        )

    def settle(
        self, existing: Mapping[str, ExistingTranslation], unsure: Sequence[ExistingTranslation], texts: Mapping[str, str],
    ) -> tuple[dict[str, ExistingTranslation], set[str]]:
        """``(不翻的, 看不出上次翻没翻的 unit_id)``；``texts`` 是图上待翻译的各处 ``{unit_id: 原文}``。"""
        if self.units is not None:
            return self._settle_places(self.units, {**{item.unit_id: item for item in unsure}, **existing}, texts)
        maybe: dict[str, list[ExistingTranslation]] = {}
        for item in {**{item.unit_id: item for item in unsure}, **existing}.values():
            if item.unit_id not in self.sent:
                maybe.setdefault(item.source, []).append(item)
        counts = Counter(self.skipped)
        kept: dict[str, ExistingTranslation] = {}
        unknown: set[str] = set()
        for source, items in maybe.items():
            if len(items) <= counts[source]:
                kept.update((item.unit_id, item) for item in items)
            elif counts[source]:
                unknown.update(item.unit_id for item in items)
        return kept, unknown

    @staticmethod
    def _settle_places(
        units: Sequence[tuple[str, ExistingTranslation]], near: Mapping[str, ExistingTranslation], texts: Mapping[str, str],
    ) -> tuple[dict[str, ExistingTranslation], set[str]]:
        """先按编号对；DWG 重新转换后编号会变，对不上的再按图上的字、旁边的译文找回是哪几处。"""
        kept = {item.unit_id: item for text, item in units if texts.get(item.unit_id) == text}
        moved: dict[str, list[ExistingTranslation]] = {}
        for text, item in units:
            if texts.get(item.unit_id) != text:
                moved.setdefault(text, []).append(item)
        places: dict[str, list[str]] = {}
        for unit_id, text in texts.items():
            if text in moved and unit_id not in kept:
                places.setdefault(text, []).append(unit_id)
        unknown: set[str] = set()
        for text, found in places.items():
            items = moved[text]
            if len(found) > len(items):
                partners = {item.partner for item in items}
                beside = [unit_id for unit_id in found if unit_id in near and near[unit_id].partner in partners]
                if len(beside) != len(items):
                    unknown.update(found)
                    continue
                found = beside
            by_partner = {item.partner: item for item in items}
            for unit_id, item in zip(found, items):
                match = by_partner.get(near[unit_id].partner, item) if unit_id in near else item
                kept[unit_id] = replace(match, unit_id=unit_id)
        return kept, unknown


__all__ = [
    "PAIR_UNKNOWN_REVIEW",
    "RecordedPairs",
    "BATCH_PAIRS",
    "MAX_CANDIDATE_CHARS",
    "Judge",
    "PairCheck",
    "PairCheckResult",
    "apply_model_check",
    "apply_pair_check_result",
    "build_request",
    "check_pairs",
    "checks_for",
    "parse_answer",
]
