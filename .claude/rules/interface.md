---
paths:
  - "ui/**"
  - "docs/UI_DESIGN.md"
  - "docs/UI_TEXT_FIT.md"
---

# The interface (maple, 2026-12-05)

Loaded when a matching file is read. The always-on rules are in `AGENTS.md`; this file holds the detail.

- Read `docs/UI_DESIGN.md` before writing interface code. Three rules: use the tokens in `ui/src/styles/tokens.css`, never
  literal colours, durations or font weights; use the shared components in `ui/src/components.ts` (dialogs, menus,
  dropdowns, buttons, toasts), never a second copy inside a page; every string fits in Chinese, English and French.
- A button that waits for a result shows a busy state at once and cannot be clicked twice. Things of one kind move the
  same way (`docs/UI_DESIGN.md` section 四).
- PR checks run `scripts/check_ui_rules.py`: per style file, the count of literal values, page-level `@keyframes` and
  page-level backdrops may not go up (`scripts/ui_rules_baseline.json`; run `--update` after you reduce them).
- An interface shape the document does not cover goes to maple with pictures first; then add the decision to the document.
- `tests/test_architecture_rules.py` guards the rule above for translation steps: code outside `core/translation_core/`
  may not start importing its `rules_*` modules.

## Comparing screenshots with the approved mock-up

1. After self-testing, take screenshots with a fixed window size, data, language and theme (this web interface: Playwright in the cloud).
2. Call the `ui-check` agent; per batch compare only the 2–3 most changed screens.
3. Fix, take them again, check again, and only then call the reviewer. Put the mock-up, the screenshots and the difference table in the PR.
4. Animation, gestures, scrolling and focus cannot be judged from still screenshots: use consecutive frames, an interface test or a real machine.
