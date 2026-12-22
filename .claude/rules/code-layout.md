---
paths:
  - "core/**"
  - "engines/**"
  - "api/**"
  - "cli/**"
  - "adapters/**"
  - "settings.py"
  - "settings_migrations.py"
  - "ui/src/views/workspace*.ts"
---

# Where code goes

Loaded when a matching file is read. The always-on rules are in `AGENTS.md`; this file holds the detail.

## Translation steps

Translation steps live in the unified core (2026-12-04):
- Every format (Excel, Word, PDF in-place, CAD, PPT, text, subtitles, installed extensions) runs the middle of a
  translation (memory, context, prompt, sending to the model, checks, repairs, whole-document passes, storing to memory)
  through `core/translation_core/`. The executors and format adapters only extract text, make format-only decisions and
  write back. See "统一翻译核心" in `docs/ARCHITECTURE.md`.
- **A new translation step (a check, a repair, a whole-document pass, a memory rule) is registered in
  `core/translation_core/registry.py`, with its code in `core/translation_core/rules_*.py`. Never add it to an executor**
  (`core/task_runner.py`, `core/word_task_runner.py`, `core/formats/cad/cad_translation.py`, `core/formats/pdf/pdf_vector/`, `core/adapter_runner.py`).
- Conditions in the registry use labels, constraints, output mode, target language and internal switches, not file types;
  a step that truly applies to one format only goes in `FORMAT_EXCEPTIONS` with the reason.
- A step that may change translations and is not yet finished and tested sits behind a switch in
  `core/internal_switches.py` (off) and goes on the pending list in `docs/VERIFICATION_BATCHES.md`; finished and tested
  steps are on by default.
- **翻译准确第一（maple, 2026-12-15）**：任何格式都不许为排版牺牲译文（不让模型改短/改写译文），放不下只缩字号，最小字号仍放不下就允许重叠并列「重叠需复核」。

## Large files and new parts

Where new code goes (maple, 2026-10-31):
- Some files are large: `core/formats/pdf/pdf_image_translation.py`, `core/word_task_runner.py`, `settings.py`, `core/task_runner.py`, `core/word_document.py`.
  There is no separate "split the big files" task. Splitting is worth it only for two things: a thread reading a huge file misses related code, and parallel threads collide on the same file.
- Split by independent parts, never by line count. A part is independent when changing it never touches the others: each PDF translation mode (in-place, to-Word, image), and in `settings.py` the old-data migration rules.
  A step-by-step main flow (most of `WordTaskRunner._run`) stays in one place; cutting it into many files only makes it harder to follow.
- When your change lands inside an independent part of a large file, first move that part into its own module with no behaviour change (tests green). Then make your change there. Keep the move and the change in separate commits.
- A new independent part (a new mode, a new format, a new group of settings) gets its own module from the start. The large file only gets the call into it.
- Known independent parts to move out when you touch them (maple, 2026-11-02):
  - `core/formats/pdf/pdf_image_translation.py`: done 2026-11-02 — in-place pages (`pdf_inplace_pages.py`), page generation / review attempts
    (`pdf_image_generation.py`) and single-page rerun / restore (`pdf_page_actions.py`) are mixins next to it; to-Word was already
    `pdf_word_segments.py`. Inside those mixins, module-level names of `pdf_image_translation` are read as `_pit.<name>`
    so test patches on the host module still apply; keep that pattern when adding code there.
  - `ui/src/views/workspace.ts`: done 2026-11-02 — the PDF route section, the resume / revision / start-blocked modals and the output-location section now live in `workspace-*.ts` next to it. New dialogs and sections of the workspace start in their own `workspace-*.ts` file.
  - `settings.py`: done 2026-11-02 — the old-data migration rules are in `settings_migrations.py`.
  - `core/word_task_runner.py`: done 2026-11-02 — the recovery / gap-fill pool is in `core/word_recovery_pool.py`. The main `_run` flow stays.
- Excel and Word twins: done 2026-11-02 for the parts that were word-for-word the same. `core/text_runner_shared.py`
  (`TextRunnerSharedMixin`) holds the document profile request, the source-language preflight, the ignored-coverage log and
  the process-record finish; both runners use it. It reads helpers as `self._runner_module().<name>` so patches on
  `core.task_runner.*` / `core.word_task_runner.*` still apply. What is left per runner is format-specific on purpose: the
  coverage-review report entries (cell vs paragraph wording; the judgement itself is already shared in `core/coverage_review.py`),
  Excel's post-preflight steps, text collection and file writing. When a fix touches one of those, check whether the other
  runner needs the same fix.
  The batch-translate function (`engines/base_engine.py` BatchTranslateMixin) and the concurrency-limit backoff
  (`core/api_scheduler.py` decide_concurrency_limit_hit) are already shared.
