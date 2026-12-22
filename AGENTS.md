# Agent Instructions

This project enables "self-test after changes, before delivery" by default. Claude Code reads this file only while the repository has no CLAUDE.md; do not add one without moving these rules into it.

## 0. Read this first

Open only what your change needs. `docs/ARCHITECTURE.md` maps every folder and says which file to edit for each
kind of change. The files in `.claude/rules/` load by themselves when you read a matching file; other agents open them
from this table.

| You are changing | Read first | Then |
| --- | --- | --- |
| Anything | Hard rules below, §1 (self-test), §2 (how work is done) | the row below that matches |
| Finding the code for a feature | `docs/ARCHITECTURE.md` 「目录速查」「改什么去哪里」 | the files it names |
| A translation step (check, repair, whole-document pass, memory rule) | §3, `.claude/rules/code-layout.md`, `docs/ARCHITECTURE.md` 「统一翻译核心」 | `core/translation_core/registry.py` |
| A file format, a new translation page, an extension | `docs/ADDING_A_TRANSLATION_PAGE.md`, `docs/EXTENSIONS.md` | `docs/ARCHITECTURE.md` 「类型描述符与通用路径」 |
| Something that may change translations | §2, `docs/VERIFICATION_BATCHES.md`, `.claude/rules/verification-batches.md` | `core/internal_switches.py` |
| Speed | §4, `.claude/rules/verification-batches.md` | `docs/TRANSLATION_UPGRADE_DESIGN_2026-12-02.md` section 0.6 |
| Saved data (`settings.json`, `keys.json`, `tm.db`, task history) | §5 | `settings_migrations.py` |
| The interface | `.claude/rules/interface.md`, `docs/UI_DESIGN.md` (tokens, shared components, motion, wording), `docs/UI_TEXT_FIT.md`, `ui/src/i18n/GLOSSARY.md` | `docs/ARCHITECTURE.md` 「界面文件速查」, `ui/src/components.ts`, `ui/src/styles/tokens.css` |
| A document | §11, `.claude/rules/documents.md` | `scripts/check_docs.py` |
| Words shown to users about results | `CONTEXT.md` | |
| Tests, CI, runners | §1, §6, `.claude/rules/ci.md`, `agent/testing/README.md` | `.github/workflows/pr-checks.yml` |
| A release | §8, `.claude/rules/release.md`, `docs/TAURI_DISTRIBUTION_WORKFLOW.md` | `docs/release-notes/` |
| Command line or MCP | `docs/MCP.md` | `docs/ARCHITECTURE.md` 「命令行与 MCP 入口」 |

Everything under `docs/archive/` is a record of the code at that time. Do not change code because of it.

### Hard rules: privacy and data

- Tests involving `settings.json`, `keys.json`, the TM database, temp directories or the user directory are isolated first
  (hard rule 4 below).
- Test data is public or synthetic. maple's own and client files never go to the runners, to a model API or into the repository;
  samples such as `fb28_notes.pdf` stay in the thread's container and are never committed.
- The repository is public: never commit keys, client names, or anyone's private data.
- While maple uses the Mac: no pop-ups, nothing that takes the foreground, none of maple's real data.
  `/Users/Shared/MomentsLab` and the `momentsowner` / `momentspartner` accounts belong to Moments; leave them alone.
- The shared Mac queue scripts (`/usr/local/libexec/maple-mac-ci/`, `/tmp/maple-mac-ci.d`) are shared with Moments and
  Lantern and maintained only by Lantern: never edit them or install another runner there.
- Releases, spending money, speaking to anyone outside, and deleting maple's files need maple's confirmation. Saved data stays readable (§5).

## 1. Self-test before delivery

Read the entry points first: `agent/README.md`, `agent/SELF_TESTING_PLAYBOOK.md`, `agent/testing/README.md`.

Hard rules:
1. Before delivering any code change, you must run `powershell -ExecutionPolicy Bypass -File .\quality_gate.ps1`.
   In a Linux cloud container without PowerShell, install `pwsh`, or run the same `python -m ruff check` command on the targets the PR checks use.
2. After static checks pass, you must also run at least 1 dynamic test directly related to this change.
3. Always prefer `./.venv/bin/python3`; don't mix in the system Python. The first-time bootstrap may only be used to create `.venv`.
4. Tests involving `settings.json`, `keys.json`, the TM database, temp directories, or the user directory must be isolated first.
5. Dynamic test artifacts all go under `.runtime\self-tests\<task-slug>\`.
6. For Tauri/vanilla TypeScript UI changes, prefer running the `ui/` TypeScript build and the `src-tauri/` Rust check, and verify by launching the dev shell with isolated app data; add screenshots or DOM state assertions when needed.
7. If testing can't be completed, state explicitly before delivery what wasn't run, why it was blocked, and the scope of the risk.

## 2. How work is done (maple, 2026-12-22)

Where this section and an older rule disagree, this section wins; what maple says later wins over it.

### Models

Three levels only: Sonnet medium → Opus low → Opus high. No Opus medium, no Sonnet high, no advisor, no opusplan.
Code is written with Opus low by default, also when in doubt.

| Work | Model and effort |
| --- | --- |
| Writing code; sync, data, privacy, concurrency, cross-module and unknown-cause bugs | Opus low |
| New screens, mock-ups, CAD and spatial layout; planning, splitting tasks, coordination | Opus low |
| Only these: a spelled-out fix (under 200 lines), adding tests, wording and docs, moving code, screenshot comparison, long documents; also repeated checking, operating apps and web pages | Sonnet medium |
| Ordinary PR review | Opus low |
| High-risk PR review | Opus high, in a separate thread |

- Escalate when must-fix findings remain after review (for Sonnet: after the first one), or the same test still fails after
  two fixes: stop, write what was tried, and hand over to a new Opus low thread (no model switch inside a thread). If Opus
  low fails once too, Opus high finds the root cause. Privacy or cross-module work failing two rounds: new approach, no more patching.
- The coordinator states model and effort when it opens a thread. For the coordinator itself only the model can be chosen: Opus.

### One theme, one PR

- A theme is one thing that can be accepted and reverted together: one branch, one PR.
- A PR opens at 300–500 changed lines and stays within 800 after review fixes (tests included; lock files, generated files
  and string tables not counted). If it will not fit, split first. Pure moves, deletions and docs are exempt.
- Under 300 lines, merge with others of the same theme (same page, module, cause or review, one kind of test fix); if there
  are none, open it alone. Never wait to fill one, never mix unrelated things.
- Keep apart: high-risk and ordinary changes; things maple must decide and things he need not; unrelated themes; pure
  moves and behaviour changes.
- No stacked PRs (two levels at most). Themes that change the same file queue up. `core/internal_switches.py`, `docs/VERIFICATION_BATCHES.md` and
  `docs/ARCHITECTURE.md` are conflict hotspots: PRs touching them are queued one after another.
- A third fix of the same problem within 72 hours: stop patching, open an Opus low thread to find the root cause, then fix
  it once. PDF image-page problems get a root-cause check before any change.

### Task card (written by the coordinator, one screen)

Goal in maple's words; files that may and may not change; done criteria and test commands; edge cases one by one (cancel,
retry, stale results, simultaneous events, offline, recovery after restart, empty data, old data); for interface work the
approved mock-up and the states to screenshot; where similar code lives.

### Running a thread

- Choose the model at the start and keep it; rules and task card go first. Write, self-test, review and fix within about an hour.
- Small changes continue in the same thread, each with its own PR. After over an hour idle, open a new thread instead, with
  the task card, the PR link and the list to fix.
- No repeated status checks: open the PR, subscribe to its events, turn on auto-merge (ordinary PRs), end the turn.
  Waiting for a Mac result works the same way.
- Write full logs to files; search first. Test and fix review findings, then push once. Merge `main` in only for a real conflict.
- Report to the coordinator in four items: result, PR, what was not verified, who must do what (it relays no logs).

### Review

- Every PR is reviewed, and never by its author. For an ordinary PR the writing thread starts a fresh read-only `reviewer`
  agent (`.claude/agents/reviewer.md`): save the task card and `git diff origin/main...HEAD` to two temporary files, give it
  only those two paths, and paste its result into the PR unchanged.
- High-risk PRs (sync and sharing, database or saved-data format and migration, backup / restore, import / export,
  deletion, secrets and privacy, signing and release, changes to test thresholds or CI): the coordinator opens a separate
  Opus high thread to review, and reads the full diff before enqueuing. The author does not turn on auto-merge.
- At most one full review and one re-review of the fixes. More than 5 must-fix findings, or a failed re-review: escalate.
- A review reports only errors, data loss, leaks and departures from the task card, not style.

### What every PR needs

- PR checks green, at least one dynamic test tied to the change (hard rule 2), the review above, and for changes that
  should not touch translations, byte-identical output under the fake model.
- Then merge without asking, sync work included. maple still confirms releases, tags, spending, speaking outside, deleting
  his files and interface design changes (new screens or product shape, look, colours, wording direction). If a permission
  blocks the merge, do not work around it: tell the coordinator.
- Switches only let unfinished work merge in pieces (maple, 2026-12-21): work that is not finished and tested stays
  behind an off switch; finished and tested work is on by default. `TM_FUZZY_EXAMPLES` and
  `SUBSCRIPTION_ACCOUNTS_ENABLED` stay off. A change that may alter translations is tested by the batch
  (`.claude/rules/verification-batches.md`, `docs/VERIFICATION_BATCHES.md`).
- Never change or delete an existing test, or add a `skip`, just to get green; if a test and the requirement really conflict,
  stop and report. A legitimate change to an existing test has its reason written in the PR.
- Leave one line in the PR when it merges: `model/effort | lines at open | total lines | must-fix in first review | review rounds | must-fix count | threads | escalated`.

### How a PR gets into main: the merge queue

`main` is protected with a merge queue. Nobody pushes to `main` or uses the plain merge button. When a PR is ready, turn on
squash auto-merge: `gh api -X PUT repos/OA-Creation/XL_Translator/pulls/{n}/ccr/auto_merge -f merge_method=squash`.
The only required check is `CI passed`. If the queue removes the PR, fix it on the branch and turn auto-merge on again;
the coordinator looks once an hour, with one command, for PRs the queue dropped. Details: `.claude/rules/ci.md`.

PR checks only let these improve: silent excepts, type errors, import cycles, format isolation (`.claude/rules/python-checks.md`).
For common engineering problems (CI speed, conflicts, syncing, caching, performance), look up the established practice first,
recommend it, and write it and its source into the PR and any hand-over (maple, 2026-12-06).

## 3. Where code goes

- A new translation step is registered in `core/translation_core/registry.py`, with its code in
  `core/translation_core/rules_*.py`, never in an executor (`tests/test_architecture_rules.py`).
- **翻译准确第一（maple, 2026-12-15）**：任何格式都不许为排版牺牲译文（不让模型改短/改写译文），放不下只缩字号，最小字号仍放不下就允许重叠并列「重叠需复核」。
- A new independent part gets its own module; split large files by independent parts, never by line count.
- Interface code follows `docs/UI_DESIGN.md`: tokens, shared components, every string fits in Chinese, English and French.

Details: `.claude/rules/code-layout.md`, `.claude/rules/interface.md`.
§4 Performance: translation quality is the red line; merge conditions are in `.claude/rules/verification-batches.md`.

## 5. Old data compatibility

Legacy data compatibility rules (in effect since V9.2.1):
- Every schema bump must be able to read old data: additive changes are auto-filled and stamped with the version; breaking changes require an explicit migration + automatic backup before migrating.
- "Refuse to write and offer no way out" is never allowed under any circumstances. If it can't be read, back up the old file, create a usable new one, and tell the user in the UI where the backup is — never stop at an error and freeze.
- Before release, run an upgrade check against the previous version's real data directory.
- Scope: `settings.json`, `keys.json`, `tm.db`, task history, and any persisted data later written into `APP_DATA_DIR`.
- This rule supersedes the pre-V9.2.1 convention of "not distributed, so no legacy compatibility at all."

## 6. Where tests run

- Every check runs in the cheapest place that can prove it: the cloud Linux container first, then maple's Mac, and GitHub
  runners as listed in `.claude/rules/ci.md`.
- Compiling uses only cloud Linux and maple's Mac; GitHub's cloud Macs are not used day to day (maple, 2026-12-22), the
  batch's macOS test package and timing included. Formal releases still build in GitHub cloud (§8); Windows uses GitHub runners.
  Never add a `macos-*` or self-hosted Mac job to `pr-checks.yml` or the merge queue.
- On the Mac: compile, unit tests, simulators and VMs only, through `mac-ci-turn <command>` (3 slots on the whole machine),
  headless, in an isolated `git worktree`. Real-window GUI tests run only inside a Tart VM, never on the host, unless maple
  starts a local UI test session himself.
- A PR that needs a Mac check gets one, on the final commit after review fixes. Details: `.claude/rules/mac.md`.
§7 CI downloads: anything a workflow downloads on every run is cached (`.claude/rules/ci.md`).

## 8. Releases

Tagging, publishing, promoting and retracting each need maple's confirmation in the conversation first, and go through
`.github/workflows/release.yml`; formal packages are never built locally. Read `.claude/rules/release.md` before any step.

8. Before tagging: `bash scripts/run_release_env_tests.sh`, and `python scripts/pre_release_check.py` with its
   `界面总览.png` sent to maple. A release build never starts while a Mac hand-over item is pending.
9. The workflow makes a draft Release; publish only after hand-written notes replace the 「整理中」 placeholder.

## 9. GitHub sync
- Remote: `https://github.com/OA-Creation/XL_Translator` (confirm with `git remote -v` before pushing), default branch `main`.
  Work on a branch, open a PR, merge through the queue (§2). Never push to `main`.
- Don't create new GitHub repositories or initialize one elsewhere; if the directory isn't a Git repository, ask first.

## 10. Collaboration habits

以功能目标为准；有备选方案时列出取舍并附推荐。写最少的能工作的代码，不做没人要求的抽象；校验、错误处理、安全、无障碍、数据丢失防护和真实边界情况不得削减。回复结论优先。全文见 `agent/COLLABORATION.md`。

## 11. Documents (maple, 2026-12-05)
Current documents live at the top of `docs/`; change `docs/ARCHITECTURE.md` in the same PR that moves, adds or removes a
module or entry point; finished records move to `docs/archive/` (`git mv`, never delete). `python scripts/check_docs.py
--base origin/main` enforces it. A new rule comes with the check that enforces it where possible. Details:
`.claude/rules/documents.md`.
