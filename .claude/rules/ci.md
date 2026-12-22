---
paths:
  - ".github/**"
  - "scripts/ci_scope.py"
  - "tests/**"
---

# CI, merge queue and where tests run

Loaded when a matching file is read. The always-on rules are in `AGENTS.md`; this file holds the detail.

## How a PR gets into main: the merge queue

The repository lives at `OA-Creation/XL_Translator` and `main` is protected by the ruleset `protect-main` with a merge
queue. Nobody pushes to `main` directly any more, and nobody merges a PR with the plain merge button or `pulls/{n}/merge`.
- **Local fast dev & merge mode (2026-12-10, PR #589)**: routine PRs and the merge queue run **0 GitHub Mac runners**
  (the old `macci` self-hosted runners and daily cloud Mac PR checks are paused; see `.claude/rules/mac.md`). Develop locally in isolated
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
- When a PR is ready under `AGENTS.md` §2 (review included), put it in the queue:
  `gh api -X PUT repos/OA-Creation/XL_Translator/pulls/{n}/ccr/auto_merge -f merge_method=squash`.
  GitHub waits for the PR's checks, adds it to the queue, tests it on top of the latest `main` together with the PRs ahead
  of it, and merges (squash) only if that combined result passes. No need to merge `main` into the branch first.
- If the queue removes the PR (checks failed on the combined result), fix it on the branch and enable auto-merge again.
- Threads whose session still points at the old `KlaraGraff/XL_Translator` address can `git push`, but must ask the
  thread on the new address to open PRs, read checks and queue merges.

## Verification tiers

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
   - Formal release builds (`release.yml` / version tag push → `build-distributions.yml`) run on GitHub cloud `macos-15`
     (Apple silicon, Developer ID signing & notarization) and `windows-latest` (x64 NSIS packaging) — never build formal
     release packages locally. Day to day no GitHub cloud Mac is used (maple, 2026-12-22): the macOS part of unsigned test
     packages and startup timing runs on maple's Mac (`mac-ci-turn`), the Windows part on GitHub runners.
     A manual run of `startup-bench.yml` or `build-distributions.yml` is Windows-only by default; its `macos` input adds
     the cloud macOS job, for the rare case that needs one. Releases always build both and ignore that input.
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
   check against the previous version's real data directory. Real-window / foreground-stealing GUI tests run only inside a
   Tart VM, never on the host Mac, unless maple starts a local UI test session himself. Updating from the previous installed version through the app is not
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

## CI download caching

CI download caching (maple, 2026-11-28):
- Anything a workflow downloads again on every run is cached: pip / npm (setup-python / setup-node `cache:`), cargo
  (`Swatinem/rust-cache`), the Playwright browser (`actions/cache`, key = OS + Playwright version), test assets and datasets.
- Key = OS + lockfile hash (assets: version number or URL hash), with `restore-keys` as a fallback. Fixed large assets go
  in our own Release or `actions/cache`, not fetched from the internet each run.
- When you add a commonly used asset or tool download to a workflow, add its cache in the same PR.
- Not cached on purpose: the one-click install checks (`oda-install`, `component-install`), whose job is to test the real
  download; and formal release builds (tag), which always compile from scratch.
