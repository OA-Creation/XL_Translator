"""「我的规则」页用的操作：读、存、测试、范围检查、导入导出。接口层（api/routes/user_rules.py）只转一手。"""

from __future__ import annotations

import time
from typing import Any

from core.user_rules import store
from core.user_rules.model import (
    KIND_CHECK,
    KIND_KEEP,
    KIND_REQUIRE,
    MAX_PACKS,
    MAX_RULES_PER_PACK,
    MODE_PATTERN,
    MODE_REGEX,
    Pack,
    Rule,
    RuleError,
    compile_match,
    document,
    new_id,
    packs_from_document,
    validate_pack,
    validate_rule,
)
from core.user_rules.samples import SAMPLES

#: 范围检查：命中内置示例超过这个比例（或这么多条）就提醒。
WIDE_RATIO = 0.2
WIDE_MIN = 12
MAX_TEST_CHARS = 5000
MAX_SHOWN = 8


def error_payload(exc: RuleError) -> dict[str, str]:
    return {"message": exc.message, "field": exc.field, "rule_name": exc.rule_name}


def view(library: store.Library | None = None) -> dict[str, Any]:
    """刚存完的直接给 ``library``：再读一遍要是读不了，会把已经存好的报成失败，用户重试就导入两份。"""
    library = library or store.load()
    return {
        "available": True,
        "packs": [pack.to_dict() for pack in library.packs],
        "recovered_from": library.recovered_from,
        "last_task": store.load_last_hits(),
        "enabled_count": enabled_count(library.packs),
    }


def enabled_count(packs: list[Pack]) -> int:
    return sum(1 for pack in packs if pack.enabled for rule in pack.rules if rule.enabled)


def save(raw_packs: Any) -> dict[str, Any]:
    if not isinstance(raw_packs, list):
        raise RuleError("规则库内容无法识别。")
    packs = [Pack.from_dict(item) for item in raw_packs]
    store.save(packs)
    return view(store.Library(packs))


# ── 测试 ──


def _rule_matches(rule: Rule, text: str) -> list[tuple[int, int]]:
    pattern = compile_match(rule.match)
    if rule.kind == KIND_KEEP and rule.match.mode in (MODE_PATTERN, MODE_REGEX):
        stripped = text.strip()
        found = pattern.fullmatch(stripped)
        if not found:
            return []
        offset = text.find(stripped)
        return [(offset, offset + len(stripped))]
    return [(m.start(), m.end()) for m in pattern.finditer(text) if m.end() > m.start()]


def test(raw_rule: Any, sample: str) -> dict[str, Any]:
    """「测试」：示例文字逐行看，返回每行命中的位置。保留原文按整行判断。"""
    rule = Rule.from_dict(raw_rule)
    try:
        validate_rule(rule)
    except RuleError as exc:
        return {"ok": False, "error": error_payload(exc), "lines": [], "count": 0}
    lines = []
    count = 0
    started = time.perf_counter()
    for line in str(sample or "")[:MAX_TEST_CHARS].splitlines():
        spans = _rule_matches(rule, line)
        count += len(spans)
        lines.append({"text": line, "spans": [list(span) for span in spans]})
    if time.perf_counter() - started > 1.0:
        return {"ok": False, "error": {"message": "匹配耗时过长，请简化匹配内容。", "field": "match", "rule_name": ""}, "lines": [], "count": 0}
    return {"ok": True, "lines": lines, "count": count}


def range_check(raw_rule: Any) -> dict[str, Any]:
    """「范围检查」：拿内置示例试一遍，命中太多时界面提醒「规则匹配范围过大」。

    附加要求、核对只影响命中的那几批，不提醒。"""
    rule = Rule.from_dict(raw_rule)
    validate_rule(rule)
    if rule.kind in (KIND_REQUIRE, KIND_CHECK):
        return {"too_wide": False, "too_short": False, "matched": 0, "total": len(SAMPLES), "examples": []}
    hit = [text for text in SAMPLES if _rule_matches(rule, text)]
    # 只写了一个字的「包含」几乎处处命中（示例里不一定碰得到，比如「的」）。
    single = rule.match.mode == "contains" and len(rule.match.value.strip()) <= 1
    too_wide = single or len(hit) >= WIDE_MIN or len(hit) >= len(SAMPLES) * WIDE_RATIO
    return {"too_wide": too_wide, "too_short": single, "matched": len(hit), "total": len(SAMPLES), "examples": hit[:MAX_SHOWN]}


# ── 导入导出 ──


def export(pack_ids: list[str] | None) -> dict[str, Any]:
    packs = store.load().packs
    chosen = [pack for pack in packs if not pack_ids or pack.id in pack_ids]
    if not chosen:
        raise RuleError("没有可导出的规则包。")
    out = []
    for pack in chosen:
        copy = Pack.from_dict(pack.to_dict())
        # 导出的是规则本身；在本机是否启用、何时导入，不带出去。
        copy.enabled = True
        copy.imported = False
        copy.imported_at = ""
        out.append(copy)
    name = chosen[0].name if len(chosen) == 1 else "我的规则"
    return {"document": document(out), "file_name": f"{name}.xltrules"}


def _read(raw_document: Any) -> list[Pack]:
    packs = packs_from_document(raw_document)
    if not packs:
        raise RuleError("规则包文件里没有规则包。")
    for pack in packs:
        validate_pack(pack)
    return packs


def import_preview(raw_document: Any) -> dict[str, Any]:
    try:
        packs = _read(raw_document)
    except RuleError as exc:
        return {"ok": False, "error": error_payload(exc), "packs": []}
    rows = [{"name": pack.name, "rules": [rule.to_dict() for rule in pack.rules]} for pack in packs]
    return {"ok": True, "packs": rows}


def _unique_name(name: str, taken: set[str]) -> str:
    if name not in taken:
        return name
    index = 2
    while f"{name}（{index}）" in taken:
        index += 1
    return f"{name}（{index}）"


def import_packs(raw_document: Any) -> dict[str, Any]:
    """导入为新的规则包：默认不启用；同名时加编号，不覆盖原有规则。"""
    incoming = _read(raw_document)
    library = store.load()
    if len(library.packs) + len(incoming) > MAX_PACKS:
        raise RuleError(f"最多 {MAX_PACKS} 个规则包。")
    taken = {pack.name for pack in library.packs}
    stamp = time.strftime("%Y-%m-%d %H:%M")
    for pack in incoming:
        pack.id = new_id()
        pack.name = _unique_name(pack.name, taken)
        taken.add(pack.name)
        pack.enabled = False
        pack.imported = True
        pack.imported_at = stamp
        for rule in pack.rules[:MAX_RULES_PER_PACK]:
            rule.id = new_id()
        library.packs.append(pack)
    store.save(library.packs)
    return view(store.Library(library.packs))
