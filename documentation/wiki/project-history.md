# Project history

A narrative timeline of how void_furnace evolved. The dated bullets in the README's "Story so far" section are the headline; this page expands each milestone into a paragraph with the surrounding context.

This is intentionally a curated narrative, not an exhaustive log. For exhaustive: git log, postmortems, retrospectives.

## Q4 2025 — Initial plan-init

The project started with a plan, not code. The operator wanted an autonomous loop that could build a small but real product end-to-end — the question was what shape the loop should take. The first plan committed to three commitments that became KDDs:

- A **held-out critic**. The verdict-producing subprocess would not see anything the coder said about its own work. This was the load-bearing safety property — everything else falls out of it.
- A **three-doc constitution** for any target repo: `MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md`. Precedence MISSION > FACTORY_RULES > CLAUDE. Operator-controlled; the factory never edits them.
- **Subscription OAuth, not API key**. The factory ticks on a timer whether or not it has work; per-call billing would punish that pattern. Flat-fee subscription makes no-op ticks free.

The substrate was chosen at the same time: WSL2 + Ubuntu 24.04 LTS + systemd timer, running under Windows 11. Simple, boring, well-understood components.

## 2026-05-09 — V1 manifest complete

All 12 code-only build steps shipped across Phases 0, 1, and 2. The first end-to-end tick fires. No real target work yet — the factory is built and the substrate is ready, but the target repo (`void_furnace_calc`) hasn't been seeded with real issues.

This is the "code is plausibly correct" milestone. 176 unit tests pass. 4-pass code review (correctness, bugs, test quality, style) green on every shipped step. Mypy strict on `src/`. Ruff clean. Format clean.

The operator believes the factory works. The substrate has not yet been exercised.

## 2026-05-11 — Substrate UAT surfaces 4 substrate-only bugs

Tier 1 substrate UAT runs on the live WSL2 substrate for the first time. Four bugs surface that all 176 unit tests + 4-pass code review missed:

1. `deploy.sh`'s `git pull` against the private repo URL hangs in non-interactive context.
2. The `subprocess_runner` returns the raw `--output-format json` envelope; workflow verdict-parsers regex-scan the envelope and never match.
3. `claude -p`'s default permission mode prompts before Write/Edit/Bash; non-interactive context auto-rejects; coder writes silently fail.
4. `Type=oneshot` + systemd 255 + WSL2 6.6 kills the tick at 14-17s with no log.

All four bugs live in the seam between the Python factory and its environment (real `gh`, real `claude`, real `systemd`). Unit tests mocked that seam; code review read the code but didn't run it.

The rule that came out of this is at [`.claude/rules/substrate-testing.md`](../../.claude/rules/substrate-testing.md): "all gates green + 4-pass PASS" is a necessary but not sufficient condition for declaring a phase shippable. The sufficient condition is "ran end-to-end against the real substrate." No exceptions.

## 2026-05-13 — Phase 1.5 V1 hardening + target retro edits

Phase 1.5 ships 4 of 6 steps in one day:

- H1 — run-dir schema reconciliation (consolidated `runs/<run_id>/` ownership in a new `run_dir.py` module).
- H2 — recovery sweep extended from 4 to 6 cases (added role-attempt-cap escalation + stale-needs-fix). Dropped the `tick_singleton` table; lockfile is the sole tick-overlap guard.
- H3 — invariant assertions + tick heartbeat (`tick.heartbeat` written every 30s by a daemon thread).
- H4 — triage pre-flight (`PR_SIZE_CAP_LINES` dedup; oversized-issue rejection before claude is called).

Same day, the operator applies two retro target edits to `void_furnace_calc`:

- HI-1 — `void_furnace_calc.ops` switches from `float` to arbitrary-precision `Decimal`. The original `float` ops overflowed silently on `add(1e308, 1e308)`.
- HI-3 — UI switches from a multi-tab layout to a single-surface Windows-Calculator-style screen.

These two edits **invalidate the previously-merged factory PRs #5, #8, #9** on the target. The code stays on master but no longer satisfies the rewritten HIs. The next iteration (Gen-1) will start fresh against the new governance.

## 2026-05-14 — Phase 1.6 critic + triage hardening

P1 lands: deterministic MISSION-named artifact pre-flight in the validator. If `MISSION.md` says the target must produce a file at path `X`, the validator checks for `X` before calling the critic. If `X` doesn't exist, verdict is REJECT without consuming a critic call.

P2 lands: triage edge-of-range acceptance-test rule. Issues whose acceptance criteria sit at the edge of a numeric range (e.g., "0 ≤ x ≤ 100") get explicit edge-case test generation.

Both ship code-complete that day. Substrate UAT for 1.5 + 1.6 combined is deferred to the next night.

## 2026-05-15 — Phase 1.7 Operator UI + first substrate UAT PASS

Phase 1.7 ships a 5-page Streamlit operator UI: Submit, Flow, Retro, Iterations, Health. Deployed as `void_furnace_ui.service` on `127.0.0.1:8502`. The UI is read-mostly; the Submit page is the only write surface, and it uses `gh issue create --body-file` to avoid stdout round-trips.

Same night, Tier 1 substrate UAT for Phases 1.5 + 1.6 + 1.7 combined runs against live WSL2 + systemd. PASS on all four pages. 5 ticks fire across the UAT. PR #11 on `void_furnace_calc` merges via auto-merge. Total factory cost: $0.088 synthesized.

Two pre-existing factory bugs surface during the live-tick portion: the `deploy.sh --extra ui` bootstrap gap (one-shot) and the systemd timer `NextElapseUSecMonotonic=infinity` after long pauses. Both filed as low-priority follow-ups; neither blocks the phase.

This is the project's first real "the factory shipped a target PR autonomously" moment.

## 2026-05-20 — Bug #50 / #51 fix + Gen-1 launch + V2 Phase A

Two days of dense work. Earlier, Gen-0's first attempt against the new HI-1 / HI-3 governance produced **11 zombie PRs on a single stuck issue** — the coder workflow always created a new PR for every fix-pr retry instead of pushing to the existing branch (bug #50). The orchestrator's picker also didn't exclude issues already labeled `factory:needs-human` (bug #51). The combination produced a runaway loop.

Commit `d51573f` fixes both: one PR per issue with retries pushing to the existing branch, and orchestrator picker excludes `needs-human` issues. Closes 8 sites of label-flip-without-state-record. 532 passing tests + 1 POSIX-only skip after the fix.

Same day, Gen-1 (iteration_id=2) launches: target reset, 4 fresh seed issues filed against the new HI-1 + HI-3 governance, timer enabled.

Also same day, V2 Phase A code lands: per-iteration aggregation, hard-invariant scoring, 5-gate verdicts, new Iterations page in the UI, `iteration_aggregates` SQLite table, post-PR analyzer in `mission_artifacts.py`, AST guardrail test for KDD-2 safety.

## 2026-05-21 — Phase 1.8 plan + Phase G plan

Two plans land in one day.

**Phase 1.8 Reliability Hardening** (umbrella issue #54, 12 step issues #53/#55-#65) sets the next code goal: "factory consistently produces mergeable PRs," not "working calculator." Gen-1's backfill showed the same non-convergent loops as Gen-0, even after #50/#51 fixed. R1 adds loop-bound enforcement; R2 adds workflow-level checkpoints; R6 introduces retro-proposed mutations (partial V2 Phase D scope, gated by operator-approve + free local-model availability).

**Phase G GitHub presence buildout** (umbrella issue #66, 12 step issues #67-#78) — this plan. Aim: bring the repo surface up to a presentable state (README, wiki, LICENSE, badges, screenshots) while staying private throughout. The eventual public visibility flip is explicitly out-of-scope and remains an operator-only step after Phase G commits land.

Both plans run in parallel; Phase G's G8 wait depends on Phase 1.8's R1 landing + Gen-1 producing at least one merged factory PR.

## Where this points

The project's near-term direction is Phase 1.8 R1-R9 (reliability) shipping while Phase G's G0-G7 (presentation) ships in parallel. The wait at Phase G's G8 forces a synchronization: the visual story (screenshots, hero block, live CI badge) needs a working factory to capture. After G8 lifts, G9 captures, G10 wires the README, G11 sets repo settings — and the eventual visibility-flip review begins.

The longer-term direction is V2 self-improvement, sketched but not committed. The expectation is that V2 starts after Phase 1.8 + Phase G both ship and Gen-1 closes out cleanly.
