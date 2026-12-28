"""``.hint`` is the 15px round「?」badge, not a text style.

Output-location notes once reused ``el("div", "hint")`` for whole sentences;
the badge's fixed width squeezed them into one character per line. Badges
must come from ``createHintBadge``; small explanatory text uses ``.rp-note``.
"""

import re
from pathlib import Path

UI = Path(__file__).parents[1] / "ui" / "src"
BADGE = "hint"
CLASS_LIST = rf'"(?:[^"]*\s)?{BADGE}(?:\s[^"]*)?"'
PATTERNS = [
    re.compile(rf"\bel\(\s*\"\w+\"\s*,\s*{CLASS_LIST}"),
    re.compile(rf"className\s*[:=]\s*{CLASS_LIST}"),
    re.compile(rf"classList\.(?:add|toggle)\(\s*\"{BADGE}\""),
    re.compile(rf"class={CLASS_LIST}"),
]
# Places that build the「?」itself: the factory and the prompt-anatomy「?」button.
ALLOWED = {
    "components.ts": "export function createHintBadge(",
    "views/prompt-anatomy.ts": 'button.textContent = "?";',
}


def test_badge_class_only_comes_from_create_hint_badge():
    offenders = []
    for path in sorted(UI.rglob("*.ts")):
        source = path.read_text(encoding="utf-8")
        rel = path.relative_to(UI).as_posix()
        if rel in ALLOWED:
            assert ALLOWED[rel] in source, f"{rel}: allowlisted badge builder moved"
            continue
        for number, line in enumerate(source.splitlines(), 1):
            if any(p.search(line) for p in PATTERNS):
                offenders.append(f"{rel}:{number}: {line.strip()}")
    assert not offenders, "use createHintBadge() for「?」and .rp-note for text:\n" + "\n".join(offenders)


def test_badge_has_one_look():
    """Pages may only move the badge (margin); its size, colour and border live in app.css."""
    rule = re.compile(r"([^{}]*\.(?:hint|prompt-anatomy-toggle)(?![\w-])[^{}]*)\{([^{}]*)\}")
    offenders = []
    for path in sorted(UI.rglob("*.css")):
        source = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)
        for selector, body in rule.findall(source):
            if selector.strip() == ".hint":
                continue
            props = {part.split(":")[0].strip() for part in body.split(";") if part.strip()}
            extra = props - {"margin", "margin-left", "margin-right", "pointer-events"}
            if "prompt-anatomy-toggle" in selector:  # a real <button>: reset the browser look, keep the focus ring
                extra -= {"background", "padding", "font-family", "cursor", "outline", "outline-offset"}
            if extra:
                offenders.append(f"{path.relative_to(UI).as_posix()}: {selector.strip()}: {sorted(extra)}")
    assert not offenders, "the「?」badge has one look, in app.css .hint:\n" + "\n".join(offenders)
