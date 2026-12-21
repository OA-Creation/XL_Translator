# Agent Instructions

This project enables "self-test after changes, before delivery" by default.

## 0. Read this first: where to look for what you are changing

Open only what your change needs. `docs/ARCHITECTURE.md` maps every folder and says which file to edit for each
kind of change, so nobody has to read the whole repository first.

| You are changing | Read first | Then |
| --- | --- | --- |
| Anything | §1 (self-test), §2 (what every PR needs) | the row below that matches |
| Finding the code for a feature | `docs/ARCHITECTURE.md` 「目录速查」「改什么去哪里」 | the files it names |
| A translation step (check, repair, whole-document pass, memory rule) | §3, `docs/ARCHITECTURE.md` 「统一翻译核心」 | `core/translation_core/registry.py` |
| A file format, a new translation page, an extension | `docs/ADDING_A_TRANSLATION_PAGE.md`, `docs/EXTENSIONS.md` | `docs/ARCHITECTURE.md` 「类型描述符与通用路径」 |
| Something that may change translations | §2, `docs/VERIFICATION_BATCHES.md` | `core/internal_switches.py` |
| Speed | §4 | `docs/TRANSLATION_UPGRADE_DESIGN_2026-12-02.md` section 0.6 |
| Saved data (`settings.json`, `keys.json`, `tm.db`, task history) | §5 | `settings_migrations.py` |
| The interface | `docs/UI_DESIGN.md` (tokens, shared components, motion, wording), `docs/UI_TEXT_FIT.md`, `ui/src/i18n/GLOSSARY.md` | `docs/ARCHITECTURE.md` 「界面文件速查」, `ui/src/components.ts`, `ui/src/styles/tokens.css` |
| A document | §11 | `scripts/check_docs.py` |
| Words shown to users about results | `CONTEXT.md` | |
| Tests, CI, runners | §1, §6, §7, `agent/testing/README.md` | `.github/workflows/pr-checks.yml` |
| A release | §8, `docs/TAURI_DISTRIBUTION_WORKFLOW.md` | `docs/release-notes/` |
| Command line or MCP | `docs/MCP.md` | `docs/ARCHITECTURE.md` 「命令行与 MCP 入口」 |

Everything under `docs/archive/` (old audits, finished plans, acceptance records, mock-ups) is a record of the code at that
time. Do not change code because of it; check the current code. §11 says how documents are kept current.

## 1. Self-test before delivery

Read the entry points first:
- `agent/README.md`
- `agent/SELF_TESTING_PLAYBOOK.md`
- `agent/testing/README.md`

Hard rules:
1. Before delivering any code change, you must run `powershell -ExecutionPolicy Bypass -File .\quality_gate.ps1`.
   In a Linux cloud container without PowerShell, install `pwsh`, or run the same `python -m ruff check` command on the targets the PR checks use.
2. After static checks pass, you must also run at least 1 dynamic test directly related to this change.
3. Always prefer `./.venv/bin/python3`; don't mix in the system Python. The first-time bootstrap may only be used to create `.venv`.
4. Tests involving `settings.json`, `keys.json`, the TM database, temp directories, or the user directory must be isolated first.
5. Dynamic test artifacts all go under `.runtime\self-tests\<task-slug>\`.
6. For Tauri/vanilla TypeScript UI changes, prefer running the `ui/` TypeScript build and the `src-tauri/` Rust check, and verify by launching the dev shell with isolated app data; add screenshots or DOM state assertions when needed.
7. If testing can't be completed, state explicitly before delivery what wasn't run, why it was blocked, and the scope of the risk.

## 2. What every PR needs, and batched verification

Per-PR checks and batched verification (maple, 2026-12-03):
Expensive checks are no longer repeated for every PR. Each PR runs the cheap, fast checks and merges; the expensive ones
run once per batch of 3–5 merged changes as "before this batch vs after". Procedure, the pending-switch list and the batch
log are in `docs/VERIFICATION_BATCHES.md`.
- Every PR: PR checks green, at least one dynamic test tied to the change (hard rule 2), and for changes
  that should not touch translations, byte-identical output under the fake model. Then merge (only product decisions
  go to maple first). An independent review (one round, Opus) is only for sync, data-structure, privacy and secrets changes
  (maple, 2026-12-08); everything else is not reviewed.
- Who does what (maple, 2026-12-08): the thread that writes the code runs unit tests, type check and lint, pushes the branch
  and stops: no waiting for CI, no screenshots, no review. A separate check thread (Sonnet) opens the PR, enqueues it,
  reads failures, fixes small problems and merges; mechanical waiting and re-runs go to Haiku. A one-or-two-file fix may be
  pushed, opened and enqueued by the author thread. Screenshot comparison is sampled: per batch, the 2–3 most changed
  screens, one phone and one desktop each, not every change in both languages, themes and before/after.
  A problem the check thread cannot fix goes back to the author thread.
- A change that may alter translations merges behind an internal switch that is **off by default**, and the same PR adds
  the switch to the pending list in `docs/VERIFICATION_BATCHES.md`. Main's default translations are always measured ones.
  Author threads still run tuning experiments themselves on the dev half (`small=1` or their own queue group), but no
  longer run the final holdout judgement; the batch does.
- Batches: once 3–5 switches are pending, or 24 hours after the first one, the batch thread (one fixed thread, named by
  the coordinator, because the quality bench has one main queue slot) runs `e0` for `batch-<n>-off` and `batch-<n>-on` at
  the same time and compares on the holdout half. Not worse → one PR turns the whole batch on. Worse → rerun once at the
  same time (the relay model is sometimes unstable for hours); if still worse, run one group per switch with only that
  switch off to find the cause, keep that one off and hand it back, turn the rest on.
- At most one change per batch that cannot sit behind a switch; the batch compares it by `app_ref` (main before vs after),
  and a confirmed regression reverts its PR.
- Speed numbers, the unsigned test package (`build-distributions.yml`) and the startup bench run once per batch. maple's
  Mac handover list follows the L3 rules below.
- Verified on their own, never inside a batch (an error hits every format or user data, cannot be switched off, and
  would be hard to tell apart in a batch):
  - storage formats and old-data migration (`settings.json`, `keys.json`, `tm.db`, task history, `settings_migrations.py`);
  - release, updater, signing, packaging and dependency lockfiles (an unsigned test build on the runners);
  - the global request and scheduling layer: concurrency and rate limits, the batch-translate function, transport and
    streaming, the unified core's main flow (its own quality-bench run, with a same-time control);
  - the prompt-cache optimisation (quality bench plus ledger comparison of hit rate and tokens);
  - changes to the quality bench itself (re-run the baseline on main before the next batch).
- Not batched before a release: the full quality bench (E7, three passes against the previous release), all platform
  builds, an empty handover list and an empty pending-switch list.
- Real-machine timing (maple's experience): on mains power, lid open and screen unlocked, nothing else compiling;
  discard and rerun an obviously abnormal pass (e.g. a first load far slower than usual); alternate before and after,
  several passes, report the median.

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

### How a PR gets into main: the merge queue (2026-12-06; updated 2026-12-10)

The repository lives at `OA-Creation/XL_Translator` and `main` is protected by the ruleset `protect-main` with a merge
queue. Nobody pushes to `main` directly any more, and nobody merges a PR with the plain merge button or `pulls/{n}/merge`.
- **Local fast dev & merge mode (2026-12-10, PR #589)**: routine PRs and the merge queue run **0 GitHub Mac runners**
  (the old `macci` self-hosted runners and daily cloud Mac PR checks are paused; see §6). Develop locally in isolated
  `git worktree` directories and run heavy builds / headless unit tests via `mac-ci-turn <command>` (never popping GUI
  windows). On GitHub, PRs run Linux / Windows fast checks only (Python, real model, Windows file names, UI TypeScript),
  summarized by the single required check `CI passed` (re-actors/alls-green pattern: one required check, so adding or
  removing a check never needs a ruleset change).
- Checks that only matter when certain files change are groups in `pr-checks.yml`, one path list each in
  `.github/ci-paths/<group>.txt` (its `#@ when:` line says `pr` or `queue`). Never put a workflow-level `paths:` filter on
  a check `CI passed` depends on: GitHub leaves a required check skipped that way "pending" and the queue stalls, while a
  job skipped by `if:` counts as passed. The `changes` job (dorny/paths-filter + `scripts/ci_scope.py`) decides:
  - fast groups (app icon source-vs-generator check on Ubuntu — recompiling `Assets.car` is done locally via isolated
    worktree + `mac-ci-turn`; dependency audit) run on the PR;
  - slow groups (UI text fit, ODA focus on Windows, Windows exit, Windows full tests) run once, in the queue. To see
    one early, run `pr-checks.yml` by hand on the branch (`workflow_dispatch` runs every group);
  - a group that already passed on a commit whose files under its paths are identical is marked passed and not run again
    (fkirc/skip-duplicate-actions idea): merging `main` into the branch, or a docs-only commit, does not rerun unchanged
    groups, and the queue skips them unless `main` changed those files since. The proof is the check run
    `Ran and passed: <group>`.
- Merge `main` into a branch only to resolve a conflict. The queue already tests every PR on top of the latest `main`;
  merging it just to stay current reruns checks for nothing.
- When a PR is ready under the rules above, put it in the queue:
  `gh api -X PUT repos/OA-Creation/XL_Translator/pulls/{n}/ccr/auto_merge -f merge_method=squash`.
  GitHub waits for the PR's checks, adds it to the queue, tests it on top of the latest `main` together with the PRs ahead
  of it, and merges (squash) only if that combined result passes. No need to merge `main` into the branch first.
- If the queue removes the PR (checks failed on the combined result), fix it on the branch and enable auto-merge again.
- Threads whose session still points at the old `KlaraGraff/XL_Translator` address can `git push`, but must ask the
  thread on the new address to open PRs, read checks and queue merges.

### Common engineering problems: look up the established practice first (maple, 2026-12-06)

For CI speed, parallel development and conflicts, syncing, caching, performance and the like, first look up how the
industry solves it (official docs, widely used actions or libraries), recommend that, and only then build. Write the
practice and its source into the PR description and into any instruction handed to another thread. Do not invent a
home-grown scheme when an established one fits.

## 3. Where code goes

### Translation steps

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
- A step that may change translations sits behind a switch in `core/internal_switches.py` (off by default) and goes on
  the pending list in `docs/VERIFICATION_BATCHES.md`.
- **翻译准确第一（maple, 2026-12-15）**：任何格式都不许为排版牺牲译文（不让模型改短/改写译文），放不下只缩字号，最小字号仍放不下就允许重叠并列「重叠需复核」。

### Large files and new parts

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

### The interface (maple, 2026-12-05)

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

## 4. Performance changes

Performance changes (maple, 2026-12-02):
- A speed-up may be merged without a measured improvement when all four hold: there is a clear reason it is faster
  (written in the PR: what work is skipped, what lookup or complexity changes), all tests pass, there is no confirmed
  slowdown, and the code is not harder to maintain (extra cache invalidation points, branches and switches count as cost).
- Translation quality is unchanged as the red line: a speed-up that does not touch translations proves it with
  byte-identical output under the fake model; a change that may affect translations ships behind a switch that is off
  by default and is proven not worse by the next batch (see "Per-PR checks and batched verification").
- Measuring happens once per batch, not in each PR (maple, 2026-12-03): the PR states the reason it is faster and shows
  byte-identical output; the batch measures before vs after. The measuring rules below apply to that batch run.
- Measuring: run each scenario at least 5 times before and after (at least 3 when one run takes over a minute), on the same
  machine, alternating; report the median, fastest and slowest, and the change in percent, not one absolute number.
  When the data is too small to show a difference, scale the synthetic data up (10x, 100x) and check how time grows
  when the data doubles.
- A median slower than the slowest "before" run is only a suspected slowdown: measure another round; it is confirmed
  only when both rounds are slower. A confirmed slowdown found by a batch is traced to its change, which is switched
  off or reverted.
- Be careful with large or risky changes (several modules, data or storage format, caches that need invalidation) whose
  gain is only theoretical and does not show even on scaled-up data: do not merge, or merge behind a switch that is off
  by default, and record the numbers.
- The "stop after two attempts without a measured improvement" rule only decides whether to keep digging; finished changes
  that meet the four conditions above are still merged.
- Details in section 0.6 of `docs/TRANSLATION_UPGRADE_DESIGN_2026-12-02.md`.

## 5. Old data compatibility

Legacy data compatibility rules (in effect since V9.2.1):
- Every schema bump must be able to read old data: additive changes are auto-filled and stamped with the version; breaking changes require an explicit migration + automatic backup before migrating.
- "Refuse to write and offer no way out" is never allowed under any circumstances. If it can't be read, back up the old file, create a usable new one, and tell the user in the UI where the backup is — never stop at an error and freeze.
- Before release, run an upgrade check against the previous version's real data directory.
- Scope: `settings.json`, `keys.json`, `tm.db`, task history, and any persisted data later written into `APP_DATA_DIR`.
- This rule supersedes the pre-V9.2.1 convention of "not distributed, so no legacy compatibility at all."

## 6. Where tests run

### Verification tiers

Verification tiers (maple, 2026-11-28):
Every check runs in the cheapest, fastest place that can prove it, and moves to a later tier only when the earlier one truly cannot.
L3 is maple's Mac, driven by the standing local-verification thread (remote control), and only for what tiers 1 and 2 cannot do.
1. The thread's own cloud container or local Mac isolated `git worktree` (via `mac-ci-turn <command>`, 1–5 min, zero
   external downloads, headless only — never popping GUI windows): `quality_gate.ps1` (or its ruff command), pytest with
   isolated app data, the fake-model end-to-end CLI tests (`tests/fixtures/cli_engine.py`), the `ui/` type check and build,
   the Node tests, the UI text fit check (Playwright), and `cargo test` / `cargo check` in `src-tauri/`. Word, Excel and
   PDF output can be pre-checked by converting it with headless LibreOffice and reading the result.
2. GitHub hosted runners:
   - Routine PR and merge-queue checks (`pr-checks.yml`) run on **Linux (`ubuntu-latest`) and Windows (`windows-latest`)
     only** (0 GitHub Mac CI; manual `shared-oda-install`, `shared-component-install` and `shared-socks-proxy` checks
     also run on `windows-latest` only).
   - Formal release builds (`release.yml` / version tag push → `build-distributions.yml`) and on-demand manual unsigned
     test packages / `startup-bench.yml` run on GitHub cloud `macos-15` (Apple silicon, Developer ID signing &
     notarization for formal releases) and `windows-latest` (x64 NSIS packaging) — never build formal release packages
     locally.
   - The full pytest suite also runs on Windows (`.github/workflows/windows-tests.yml`): nightly, and with every test package and formal
     release (a formal release waits for it), and in the merge queue when its own workflow changes. Not on each PR. A failed nightly run opens or comments on the issue
     「Windows 完整测试失败（每晚定时）」; whoever sees it open fixes it first. A test that truly only applies to macOS or
     Linux is skipped on Windows with the reason in the skip message, never to make the run green. A weekly dependency audit
     (`.github/workflows/dependency-audit.yml`) runs pip-audit on `constraints-release-py311.txt` and `npm audit` in `ui/`;
     it also runs on PRs that change those files (`.github/ci-paths/dependency-audit.txt`), and a failed weekly run opens or updates 「依赖有已公开漏洞（每周检查）」 in the private feedback repository. A weekly
     component check (`.github/workflows/component-updates.yml`) opens a BabelDOC upgrade PR or the issue 「插件上游有新版本（每周检查）」;
     treat those PRs like any dependency change (verified alone, needs-mac-check). The real-model check
     (`live-model` in `pr-checks.yml`) translates a tiny synthetic workbook and document with a real model; it reads the
     `ANTHROPIC_API_KEY` Actions secret, never runs for pull requests from forks, and skips with a notice when the secret is missing.
3. maple's handover list (only what no runner can do): real Microsoft Word and Excel behaviour (accepting or rejecting revisions,
   updating a table of contents, column alignment and images as Word draws them), maple's own files and drawings, and the upgrade
   check against the previous version's real data directory. Real-window / foreground-stealing GUI tests are paused on the
   host Mac until a Tart VM environment is ready. Updating from the previous installed version through the app is not
   checked on each release (maple, 2026-11-30): `release.yml` already confirms `releases/latest`, `latest.json` and the updater
   signature key. It goes on the list only when a release changes the updater, signing or packaging code. Before an item goes on the list, try a substitute (synthetic data, a runner, LibreOffice);
   it goes on the list only when none can prove it.
- Items go to the local-verification thread as handover notes, as they come. When 3 or more are waiting, or one has waited
  over 15 minutes without starting, the coordinator opens a second local session (not when quota is used up); it takes only
  items that need no test-build window and no Word/Excel. The local thread sends back anything tiers 1 or 2 could verify.
  Each entry says what tiers 1 and 2 already verified, with a link to the run or PR as evidence; the check itself, written so maple
  can mark it pass or fail; and where any file it needs is. A PR that leaves items for the list keeps the `needs-mac-check` label.
- **A release build never starts while any handover item is pending:** when maple asks for a new release, send the whole pending
  list first, however short, and build (`release.yml` `step=tag`) only after every item has passed.
- Test data is public or synthetic. maple's own and client files never go to the runners, to a model API or into the repository;
  samples such as `fb28_notes.pdf` stay in the thread's container and are never committed.
- CI caches follow "CI download caching" below. A new cache is accepted after two runs where the second hits the cache, with
  both times in the PR.

### Local fast dev & merge mode on maple's Mac (formerly "maple's Mac as a runner")

Local fast dev & merge mode (maple, 2026-12-10, PR #589; replaces the old self-hosted `macci` runner workflow):
- **0 GitHub Mac CI for routine PRs**: daily GitHub Mac CI (both the old `macci` self-hosted runners
  `xl-translator-mac-build` / `xl-translator-mac-window` and cloud `macos-*` jobs in `pr-checks.yml`, `app-icon.yml`
  and `oda-focus-probe.yml`) is paused. Routine PRs and the merge queue run GitHub Linux / Windows fast checks only
  (summarized by `CI passed`), then merge via `auto-merge` (squash) once green.
- **macOS checks run on maple's MacBook, not in GitHub's queue (maple, 2026-12-14)**: when a change needs a macOS
  check (macOS build, icon assets, macOS-only behaviour), a Claude Code session on maple's MacBook (`OAMacBook-Pro`)
  pulls the PR branch into an isolated worktree, runs it there through `mac-ci-turn`, and reports the result on the PR
  or task. Local pass + `CI passed` green is enough to merge. Never add a `macos-*` or self-hosted Mac job to
  `pr-checks.yml` / the merge queue, and never make one a required check; macOS jobs on GitHub run only by hand
  (`workflow_dispatch`) or for a release (`build-distributions.yml`).
- **Local parallel dev & queued headless checks**: develop in parallel using isolated `git worktree` directories on the
  Mac, and run heavy builds, checks and headless unit tests through `mac-ci-turn <command>` (1–5 min, zero external
  downloads; `--wait 600` gives up after 10 minutes with exit code 75; whole-machine timings use
  `mac-ci-turn --alone <command>`). Local tasks must stay headless and **never pop GUI windows or steal foreground focus**.
  (Need to recompile `Assets.car` / refresh icon renders? Run `scripts/app_icon/macos_icon_previews.sh` locally in an
  isolated worktree via `mac-ci-turn`.)
- **Real-window UI tests**: real-window / foreground-stealing GUI tests are paused on the host Mac and will move into a
  Tart VM once that environment is ready.
- **Formal releases always build in GitHub cloud**: never build formal release packages locally on the Mac. After maple
  confirms, trigger `.github/workflows/release.yml` (or push a stable `vX.Y.Z` tag) to run
  `.github/workflows/build-distributions.yml` on GitHub cloud runners (`macos-15` Developer ID signing & notarization +
  `windows-latest` NSIS packaging).
- **Shared Mac guard & host boundaries**: the scripts on the Mac (`/usr/local/libexec/maple-mac-ci/`,
  `/tmp/maple-mac-ci.d`) are shared with Moments and Lantern and maintained only by Lantern — never edit them or install
  another runner here. While maple uses the Mac: no pop-ups, nothing that takes the foreground, none of maple's real data.
  `/Users/Shared/MomentsLab` and the `momentsowner` / `momentspartner` accounts belong to Moments; leave them alone.
  Retina screenshots are 4–7 MB each: shrink them before uploading.

### Local Tauri UI testing on maple's Mac

Wrap-up for local Tauri UI testing (only when the owner explicitly starts a local UI test session on their own Mac —
real-window / foreground-stealing GUI tests are otherwise paused on the host Mac pending Tart VM; cloud threads verify by
the tiers above):
- Whenever you've locally modified `ui/`, `src-tauri/`, the Tauri startup path, or code that affects UI state, after self-testing you must proactively shut down old `Translator` / `tauri dev` / `api.launcher` processes, then start a fresh process from the current source.
- On macOS, from the repo root run `cd src-tauri && ../ui/node_modules/.bin/tauri dev` with an isolated `TRANSLATOR_APP_DATA_DIR` set.
- After launch you must confirm the new process's PID, start time, launch path, and sidecar health check, to make sure it isn't the old `/Applications/Translator.app` install or a stale in-memory process.
- This step belongs only to the local test-delivery flow. Unless the user explicitly asks, don't commit, push, or upload to the cloud just because of recording or performing this local testing rule.

## 7. CI download caching

CI download caching (maple, 2026-11-28):
- Anything a workflow downloads again on every run is cached: pip / npm (setup-python / setup-node `cache:`), cargo
  (`Swatinem/rust-cache`), the Playwright browser (`actions/cache`, key = OS + Playwright version), test assets and datasets.
- Key = OS + lockfile hash (assets: version number or URL hash), with `restore-keys` as a fallback. Fixed large assets go
  in our own Release or `actions/cache`, not fetched from the internet each run.
- When you add a commonly used asset or tool download to a workflow, add its cache in the same PR.
- Not cached on purpose: the one-click install checks (`oda-install`, `component-install`), whose job is to test the real
  download; and formal release builds (tag), which always compile from scratch.

## 8. Releases

8. Before tagging a release, you must run `bash scripts/run_release_env_tests.sh` (about 8 seconds when warm).
   Not required for everyday changes. The build machine runs Python 3.11 without Microsoft Office, and dev machines
   usually differ on both — an all-green `.venv` doesn't mean the build machine will pass: code that depends on object
   lifetimes (typically using `id()` as an identity) can behave in exactly opposite ways under different versions'
   memory allocators, and any test that actually launches Excel will silently pass on a local machine with Office installed.
   V9.1.0 tripped on each of these once before this was discovered.
   Also before tagging (maple, 2026-12-05): run `python scripts/pre_release_check.py` in a cloud container. It runs every
   rule check in one go (ruff, documents, interface rules, word list, architecture rules, type check, text fit, popups)
   and writes `界面总览.png`, one picture of every page and dialog. Every item must be green, and the picture goes to maple
   with the release request so he can scan the whole interface for anything that looks out of place. `--quick` checks
   the interface in Chinese only (about 4 minutes) and is enough for a look during development, not for a release.
9. After tagging, the workflow produces a **draft Release**, not a published one. Only after the body has been hand-written
   to replace the 「整理中」 ("being prepared") placeholder is it formally published (draft cleared). The order must never be reversed: a draft isn't publicly visible, so if writing the notes is interrupted halfway,
   nobody sees a half-finished version; if you publish first and fill in the body afterward, then in the meantime what hangs on Latest is a single
   line 「发布说明整理中」 ("release notes being prepared"), with no guarantee it ever gets filled in. V9.2.0 was exposed like this for 11 minutes.
   Don't stitch it together from `docs/CHANGELOG.md` — the changelog is written for developers, and copying it over produces
   a pile of jargon. How to write it:
   - The reader is an ordinary user. One bold heading per item, followed by one or two sentences of "how it was before, how it is now."
     Terms like connection pool, SSE, TM, anchor, DISPIMG are always replaced with plain language or dropped entirely.
   - Chinese first, English after, matched item by item.
   - End with downloads: one line per platform with the filename, plus a one-sentence install hint.
   - Signing and notarization status must be checked against the actual result of that build (whether the `Configure Developer
     ID` step in the macOS job was skipped or success) — never copied from the previous version. The old notes for V8.1.0 and V8.0.1
     said `formal-release`, but the actual builds were neither signed nor notarized.
10. Tagging and formal publishing both use `.github/workflows/release.yml` (workflow_dispatch);
   don't build formal release packages locally on the Mac, and don't ask a local machine to push tags or run `gh release edit` on your behalf. Formal releases always build in GitHub cloud (`build-distributions.yml`: cloud `macos-15` Developer ID signing & notarization + `windows-latest` NSIS packaging). `step=tag` waits until the handover list is empty (see Verification tiers). Cloud sessions can't push tags or edit
   Releases, but they can trigger this workflow; every step requires maple's confirmation in the conversation first.
   - `step=tag`: tags `v{version}` on main and triggers the formal build. It requires the PR checks for main's current commit
     to have passed (Python 3.11 + locked dependencies, no Office — the cloud equivalent of item 8);
     run the local `run_release_env_tests.sh` as well when possible.
   - `step=publish`: the body lives in `docs/release-notes/v{version}.md` and is merged into main first.
     The workflow first validates the body, then replaces the draft body, reads it back to compare, then clears the draft — fixed order;
     finally it confirms that the latest version installed apps see (`releases/latest`, `latest.json`) has switched over.
   - `step=prerelease`: same checks and body replacement as publish, but the release goes out marked Pre-release: visible and
     downloadable on the releases page, while `releases/latest`, `latest.json` and the README download link stay on the previous
     formal release (installed apps get no update prompt) and no feedback emails are sent. Use it to let specific users try a build.
     `step=promote` later turns it into the formal release (Latest, confirms both endpoints switched, then sends feedback emails);
     both need maple's confirmation, and promoting needs its own.
   - `step=notes`: revise the body after publishing; `step=retract`: revert to draft (no artifacts deleted, tag untouched),
     and confirm the latest version has fallen back to the previous formal release. Retracting also requires maple's confirmation.
   - `step=discard`: delete an unpublished draft and its tag so the same version number can be rebuilt; before deleting,
     preserve the original commit (an archive tag, or confirm it's already in main's history). A published release must be retracted first, likewise with
     maple's confirmation.
   - Step details are in the 「发版步骤」 ("Release steps") section of `docs/TAURI_DISTRIBUTION_WORKFLOW.md`.

## 9. GitHub sync and reusing these rules

GitHub sync rules:
- This project's remote repository: `https://github.com/OA-Creation/XL_Translator`
- Default branch: `main`
- Don't create new GitHub repositories; unless the user explicitly asks, don't create unrelated branches either.
- If the current directory isn't a Git repository, remind the user to confirm the working directory first; don't initialize one somewhere else on your own.
- After finishing changes and passing self-tests, run in order: `git status`, `git add ...`, `git commit -m "<message>"`, `git push origin main`.
- Before pushing, confirm `git remote -v` points to `https://github.com/OA-Creation/XL_Translator.git`.

When reusing this rule set in a new project, prefer copying the root `AGENTS.md` and the entire `agent/` directory, then adapt `quality_gate.ps1` and the dynamic test scripts to the new project's actual structure.

## 10. General collaboration habits (moved from `agent.md`)

适用于所有项目的 agent 协作规则；项目级文件可覆盖其中任意条目。

#### 兼容策略

旧数据兼容按 `AGENTS.md` 的「Legacy data compatibility rules」（V9.2.1 起生效）：本项目已经对外发布，
`settings.json`、`keys.json`、`tm.db`、任务历史改结构时必须能读旧数据，破坏性改动要迁移加自动备份。

#### 方案判断

**以功能目标为准，不机械执行指定实现路径。**

- 存在备选方案时，列出各方案与关键取舍——**即使优劣差异不明显也要展开**，用户希望从方案讨论中学习，不要为省篇幅跳过。
- 在复杂度、可靠性、维护成本或体验上明显更优的方案，默认采用；用户明确指定实现路径时按指定执行。
- 每个方案给出定位与关键得失即可，讨论要有信息量，但不堆砌背景。

#### 克制开发

**写最少的能工作的代码。动手前自问：资深工程师会不会说这是过度设计？**（本节改编自 [ponytail-lite](https://github.com/ilindaniel/ponytail-lite)）

先读任务和涉及的代码、端到端理解真实流程，然后按顺序过决策阶梯，**停在第一个成立的档位**：

| # | 自问 | 成立则 |
| --- | --- | --- |
| 1 | 这东西真的需要存在吗？ | 不做（YAGNI） |
| 2 | 代码库里已有吗？ | 复用现有 helper 或模式 |
| 3 | 标准库能做吗？ | 用标准库 |
| 4 | 平台原生特性覆盖吗？ | 用原生特性 |
| 5 | 已装的依赖能解决吗？ | 用现有依赖 |
| 6 | 一行能搞定吗？ | 就写一行 |
| 7 | 都不行 | 写最小可工作实现 |

硬规则：

- 不做没人要求的抽象；不加可避免的依赖；不搭"以后可能用"的脚手架。
- 优先删除而非新增；直白优于炫技；文件越少越好；理解问题后，最短可工作 diff 获胜。
- 修 bug 修根因不修症状：改共享函数前先 grep 所有调用方，在公共路径上一次修对。
- 复杂需求先交付精简版，并在同一回复中说明砍掉了什么；用户坚持要完整版就直接做，不再争论。

**不可偷懒的部分：** 校验、错误处理、安全、无障碍、数据丢失防护和真实边界情况不得削减；不理解的代码不许提交——小 diff 不等于免于理解。

#### 回复风格

**结论优先、最少充分信息；多项内容优先用 Markdown 表格组织。**

| 场景 | 要求 |
| --- | --- |
| 设计对齐 | 只保留结论、关键规则、例外和下一步 |
| 多项规则或对比 | 用表格；表头简短，每格只写一个要点 |
| 简单问题 | 直接回答，不强行使用表格 |
| 方案取舍讨论 | 允许充分展开备选与取舍，不受篇幅默认值限制 |
| 重点信息 | 用粗体标出结论、条件和阈值 |
| 篇幅 | 默认一段结论加一张表；需保留边界条件、风险或待决问题时再补充 |

不复述背景、不重复观点、不展开显而易见的推理。

## 11. Documents (maple, 2026-12-05)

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
