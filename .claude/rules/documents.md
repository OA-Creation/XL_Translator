---
paths:
  - "**/*.md"
  - "scripts/check_docs.py"
---

# Documents (maple, 2026-12-05)

Loaded when a matching file is read. The always-on rules are in `AGENTS.md`; this file holds the detail.

A rule that no check enforces drifts, and a stale document misleads the next task. So:
- Current documents live at the top of `docs/` (and the root). Each one under `docs/` starts with a 「现行文档」 line saying
  what it covers and which code it describes. `docs/ARCHITECTURE.md` is the map: change it in the same PR when you move,
  add or remove a module, a folder or an entry point.
- A plan, audit, investigation or acceptance record moves to `docs/archive/` once its work is merged (`git mv`, never
  delete). Do not leave date-named records at the top of `docs/`.
- Do not write a new document when a line in an existing current one will do. What a table can take from the code is
  generated (`python scripts/check_docs.py --fix` rewrites 「界面文件速查」 from the first comment line of each
  `ui/src` file, so a new file there starts with one line saying what it is for).
- PR checks run `python scripts/check_docs.py --base origin/main`: every repository path a current document
  names must exist; generated tables must match the code; changing a file listed in its `LINKED` table without touching
  the linked document fails, unless a commit message carries a line `docs-ok: <reason>`.
- When you add a rule to this file, add the check that enforces it in the same PR where one is possible, and name the
  check next to the rule.
