---
paths:
  - ".github/workflows/release.yml"
  - ".github/workflows/build-distributions.yml"
  - "docs/release-notes/**"
  - "docs/TAURI_DISTRIBUTION_WORKFLOW.md"
  - "docs/CHANGELOG.md"
  - "app_meta.py"
  - "scripts/run_release_env_tests.sh"
  - "scripts/pre_release_check.py"
  - "scripts/check_release_notes.py"
  - "scripts/build_*"
---

# Releases

Loaded when a matching file is read. The always-on rules are in `AGENTS.md`; this file holds the detail.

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
     and confirm that installed apps no longer see it. The latest version falls back to an older formal release only if one is still
     published; if none is, publish the last version again from its private copy first, then retract, or update checks fail and the
     README download link leads to no installer. Retracting also requires maple's confirmation.
   - `step=discard`: delete an unpublished draft and its tag so the same version number can be rebuilt; before deleting,
     preserve the original commit (an archive tag, or confirm it's already in main's history). A published release must be retracted first, likewise with
     maple's confirmation.
   - Step details are in the 「发版步骤」 ("Release steps") section of `docs/TAURI_DISTRIBUTION_WORKFLOW.md`.
