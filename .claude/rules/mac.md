---
paths:
  - "src-tauri/**"
  - "scripts/app_icon/**"
  - "scripts/*macos*"
  - "scripts/*.command"
  - "*.command"
  - "packaging/macos/**"
---

# Working on maple's Mac

Loaded when a matching file is read. The always-on rules are in `AGENTS.md`; this file holds the detail.

## Local fast dev and merge mode

Local fast dev & merge mode (maple, 2026-12-10, PR #589; replaces the old self-hosted `macci` runner workflow):
- **0 GitHub Mac CI for routine PRs**: daily GitHub Mac CI (both the old `macci` self-hosted runners
  `xl-translator-mac-build` / `xl-translator-mac-window` and cloud `macos-*` jobs in `pr-checks.yml`, `app-icon.yml`
  and `oda-focus-probe.yml`) is paused. Routine PRs and the merge queue run GitHub Linux / Windows fast checks only
  (summarized by `CI passed`), then merge via `auto-merge` (squash) once green.
- **macOS checks run on maple's MacBook, not in GitHub's queue (maple, 2026-12-14)**: when a change needs a macOS
  check (macOS build, icon assets, macOS-only behaviour), a Claude Code session on maple's MacBook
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
- **Real-window UI tests**: real-window / foreground-stealing GUI tests run only inside a Tart VM, never on the host Mac,
  unless maple starts a local UI test session himself (next section).
- **Formal releases always build in GitHub cloud**: never build formal release packages locally on the Mac. After maple
  confirms, trigger `.github/workflows/release.yml` (or push a stable `vX.Y.Z` tag) to run
  `.github/workflows/build-distributions.yml` on GitHub cloud runners (`macos-15` Developer ID signing & notarization +
  `windows-latest` NSIS packaging).
- **Shared Mac guard & host boundaries**: the scripts on the Mac (`/usr/local/libexec/maple-mac-ci/`,
  `/tmp/maple-mac-ci.d`) are shared with Moments and Lantern and maintained only by Lantern — never edit them or install
  another runner here. While maple uses the Mac: no pop-ups, nothing that takes the foreground, none of maple's real data.
  `/Users/Shared/MomentsLab` and the `momentsowner` / `momentspartner` accounts belong to Moments; leave them alone.
  Retina screenshots are 4–7 MB each: shrink them before uploading.

## Local Tauri UI testing

Wrap-up for local Tauri UI testing (only when the owner explicitly starts a local UI test session on their own Mac —
real-window / foreground-stealing GUI tests otherwise run only inside a Tart VM; cloud threads verify by
the tiers above):
- Whenever you've locally modified `ui/`, `src-tauri/`, the Tauri startup path, or code that affects UI state, after self-testing you must proactively shut down old `Translator` / `tauri dev` / `api.launcher` processes, then start a fresh process from the current source.
- On macOS, from the repo root run `cd src-tauri && ../ui/node_modules/.bin/tauri dev` with an isolated `TRANSLATOR_APP_DATA_DIR` set.
- After launch you must confirm the new process's PID, start time, launch path, and sidecar health check, to make sure it isn't the old `/Applications/Translator.app` install or a stale in-memory process.
- This step belongs only to the local test-delivery flow. Unless the user explicitly asks, don't commit, push, or upload to the cloud just because of recording or performing this local testing rule.
