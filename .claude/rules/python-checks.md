---
paths:
  - "**/*.py"
---

# Rules the PR checks enforce on Python code

Loaded when a matching file is read. The always-on rules are in `AGENTS.md`; this file holds the detail.

### Silent excepts

Silent excepts (maple, 2026-11-02):
- A caught error must leave at least one log line (`logger.debug` is enough). `except …: pass` and `except …: continue`
  with nothing else are not allowed in new code. When ignoring is truly right, say why on that line: `# noqa: S110 <reason>`.
- PR checks run `scripts/check_silent_excepts.py`: across the changed business-code files, the count may not go up.
  Old ones in files you touch are worth fixing on the way, but not required.

### Type errors

Type errors (maple, 2026-11-02):
- PR checks run `scripts/check_type_errors.py` (pyright): across the changed business-code files, the error count may not go up.
  The project has about 700 old ones; fix them in files you touch when it is cheap. A real false positive gets
  `# pyright: ignore[<rule>]` on that line. Run it locally with `python scripts/check_type_errors.py origin/main`.

### Import cycles

Import cycles (cola, 2026-12-16):
- PR checks run `scripts/check_import_cycles.py`: imports inside functions count as dependencies (`if TYPE_CHECKING:`
  ones do not). The edges inside import cycles and the total number of function-level imports may only go down
  (`scripts/import_cycles_baseline.json`). Do not add a function-level import to get around a cycle; move the shared
  type or helper to a lower module. After you remove some, run `python scripts/check_import_cycles.py --update-baseline`.

### Format isolation

Format isolation (maple, 2026-12-16):
- PR checks run `scripts/check_format_isolation.py`: imports inside functions count (`if TYPE_CHECKING:` ones do not).
  Three rules are ratcheted against `scripts/format_isolation_baseline.json` (counts may only go down): (1) neutral
  core (`core/translation_core/` and shared core modules) may not import format modules; (2) CAD, PDF, Office and
  bundled adapters may not import one another (move shared helpers to a neutral module); (3) outside a format (including
  `api/` and `cli/`), callers may only import the format's public entry and may not import `_private` names from format
  modules. Cross-module `_private` imports within the same format are tracked separately and ratcheted downward as well.
  After removing violations, run `python scripts/check_format_isolation.py --update-baseline`.
