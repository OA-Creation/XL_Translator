---
paths:
  - "core/**"
  - "engines/**"
  - "docs/VERIFICATION_BATCHES.md"
  - "tests/quality_bench/**"
---

# Batched verification and performance

Loaded when a matching file is read. The always-on rules are in `AGENTS.md`; this file holds the detail.

## Batched verification

Per-PR checks and batched verification (maple, 2026-12-03):
Expensive checks are no longer repeated for every PR. Each PR runs the cheap, fast checks and merges; the expensive ones
run once per batch of 3–5 merged changes as "before this batch vs after". Procedure, the pending-switch list and the batch
log are in `docs/VERIFICATION_BATCHES.md`.
- Every PR: PR checks green, at least one dynamic test tied to the change (hard rule 2), an independent review
  (`AGENTS.md` §2 「Review」), and for changes that should not touch translations, byte-identical output under the
  fake model. Then merge (`AGENTS.md` §2 says what still needs maple).
- Switches only let unfinished work merge in pieces (maple, 2026-12-21): a change that may alter translations and is
  not yet finished and tested merges behind an internal switch that is **off**, and the same PR adds the switch to the
  pending list in `docs/VERIFICATION_BATCHES.md`. Finished and tested work is on by default.
  `TM_FUZZY_EXAMPLES` and `SUBSCRIPTION_ACCOUNTS_ENABLED` stay off. Main's default translations are always measured ones.
  Author threads still run tuning experiments themselves on the dev half (`small=1` or their own queue group), but no
  longer run the final holdout judgement; the batch does.
- Batches: once 3–5 switches are pending, or 24 hours after the first one, the batch thread (one fixed thread, named by
  the coordinator, because the quality bench has one main queue slot) runs `e0` for `batch-<n>-off` and `batch-<n>-on` at
  the same time and compares on the holdout half. Not worse → one PR turns the whole batch on. Worse → rerun once at the
  same time (the relay model is sometimes unstable for hours); if still worse, run one group per switch with only that
  switch off to find the cause, keep that one off and hand it back, turn the rest on.
- At most one change per batch that cannot sit behind a switch; the batch compares it by `app_ref` (main before vs after),
  and a confirmed regression reverts its PR.
- Speed numbers, the unsigned test package and the startup bench run once per batch. Their macOS part runs on maple's Mac
  (`mac-ci-turn`), not on a GitHub cloud Mac; the Windows part runs on GitHub runners (the manual workflows
  are Windows-only unless `macos` is ticked; see `.claude/rules/ci.md`). maple's Mac handover list follows the
  L3 rules in `.claude/rules/ci.md`.
- Verified on their own, never inside a batch (an error hits every format or user data, cannot be switched off, and
  would be hard to tell apart in a batch):
  - storage formats and old-data migration (`settings.json`, `keys.json`, `tm.db`, task history, `settings_migrations.py`);
  - release, updater, signing, packaging and dependency lockfiles (an unsigned test build: macOS on maple's Mac, Windows on GitHub runners);
  - the global request and scheduling layer: concurrency and rate limits, the batch-translate function, transport and
    streaming, the unified core's main flow (its own quality-bench run, with a same-time control);
  - the prompt-cache optimisation (quality bench plus ledger comparison of hit rate and tokens);
  - changes to the quality bench itself (re-run the baseline on main before the next batch).
- Not batched before a release: the full quality bench (E7, three passes against the previous release), all platform
  builds, an empty handover list and an empty pending-switch list.
- Real-machine timing (maple's experience): on mains power, lid open and screen unlocked, nothing else compiling;
  discard and rerun an obviously abnormal pass (e.g. a first load far slower than usual); alternate before and after,
  several passes, report the median.

## Performance changes

Performance changes (maple, 2026-12-02):
- A speed-up may be merged without a measured improvement when all four hold: there is a clear reason it is faster
  (written in the PR: what work is skipped, what lookup or complexity changes), all tests pass, there is no confirmed
  slowdown, and the code is not harder to maintain (extra cache invalidation points, branches and switches count as cost).
- Translation quality is unchanged as the red line: a speed-up that does not touch translations proves it with
  byte-identical output under the fake model; a change that may affect translations ships behind a switch that is off
  by default and is proven not worse by the next batch (see "Batched verification" above).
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
