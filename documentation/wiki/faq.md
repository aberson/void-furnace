# FAQ

Questions a curious reader would ask after skimming the README. Answers favor primary-source pointers over paraphrase — the wiki page or source file referenced is the authoritative version.

## Why a held-out critic?

The critic's job is to answer "is this change good?" — not "did the coder make a convincing case?". If the critic could see the coder's PR description, commit message, or tool transcript, it would be biased by coder rhetoric. Holding those artifacts back forces the verdict to ground in the diff, the test output, and the target's governance — the actual evidence.

The enforcement is structural: the prompt-construction function in `src/void_furnace/holdout.py` has a parameter set that physically cannot include coder artifacts. An AST regression test ensures the signature stays minimal forever. See [`glossary.md` § Holdout](glossary.md#holdout-aka-holdout-principle-holdout-barrier-kdd-2) and [`holdout-principle.md`](holdout-principle.md).

## Why not just one Claude pass?

One pass would conflate "write the code" and "decide whether the code is good." The factory's design splits those into separate subprocesses with different prompts, different context windows, and different exit conditions. Critic verdicts are decisions about the diff; coder outputs are diffs.

The single-pass alternative would also break the audit trail. Each role's `runs/<run_id>/transcripts/<role>.log` is a discrete artifact the operator can replay. A single pass would merge planner + coder + critic into one transcript with no clear boundary between "thinking about the work" and "judging the work."

## What stops the factory from going off-rails?

Six structural controls, in roughly the order they fire:

1. **The kill switch.** The `factory:paused` label stops all work on that issue without killing the timer or the orchestrator. The operator can pause any issue at any time.
2. **The fix-loop bound.** After 2 fix attempts on the same PR, the orchestrator escalates the issue to `factory:needs-human` instead of looping forever.
3. **The protected-files allowlist.** Coder PRs that touch governance docs, CI, or `pyproject.toml` deps in the target repo are auto-rejected pre-critic.
4. **The held-out critic.** Even if the coder writes a convincing PR description, the critic doesn't see it.
5. **The recovery sweep.** Six enumerated inconsistency cases get reconciled every tick — stranded `in-progress` issues, orphan PRs, exhausted budgets, stale locks.
6. **The substrate UAT requirement.** No phase ships until it's been exercised end-to-end against the live WSL2 substrate. Unit tests are necessary but not sufficient (see [`.claude/rules/substrate-testing.md`](../../.claude/rules/substrate-testing.md)).

## Why is the target a separate repo?

Two reasons.

First, structural separation. The factory machinery (orchestrator, prompts, workflows) and the target product (the calculator) have orthogonal release cadences and reviewers. Mixing them in one repo would mean every factory PR also touches the target's review surface, and vice versa.

Second, the holdout boundary. The factory authenticates against the target via a fine-grained PAT scoped to that one repo. The factory cannot accidentally read its own implementation while reviewing a target PR. The git history boundary is the same boundary as the holdout.

See [`target-separation.md`](target-separation.md) for the full no-cross-touch model.

## What auth does the factory use? (subscription OAuth today; open models later)

**What runs today:** the live harness (`harness/CURRENT` = `v1`) runs every role — planner, coder, critic — on **Claude Sonnet 4.6** via subscription OAuth (`CLAUDE_CODE_OAUTH_TOKEN`, not a paid API key). This is the proven, current path.

**Future update (TBD):** a later harness version (`v5` or higher) will run the same loop on an **open-weight/local-model pipeline** (models served locally by llama.cpp — no paid API key and no subscription). That runtime is built and has run end-to-end on the substrate with zero OAuth, but it is not yet the default: `CURRENT` stays `v1` until the open pipeline is proven to produce clean, mergeable PRs. `harness checkout v5` is the switch once that gate clears.

Why OAuth (not a paid API key) for the bridge: the factory ticks every 10 minutes whether or not it has work to do. With API-key billing, no-op ticks would still cost a small amount per call (auth check, model probe). With subscription OAuth, the operator already pays a flat monthly fee and the marginal cost of a tick is zero — and the open-model target drives the per-tick cost toward zero on the production substrate without depending on any subscription.

This matters most during development — during a soak test, the factory might fire 100 no-op ticks before producing one real verdict. Subscription billing makes that experimentation cheap.

The trade-off: OAuth tokens expire and need rotation; API keys are stable. The factory has a token-rotation runbook entry (see [`SECURITY.md`](../../SECURITY.md) and the substrate setup).

## Why systemd timer, not cron?

Three reasons. First, systemd handles lockfile semantics cleanly via `RuntimeMaxSec` and unit dependencies — cron would need a wrapper script. Second, journalctl is the right log surface for a daemon-shaped workload; cron writes to syslog by default, which is harder to follow with `-f` tailing. Third, the project already needs systemd for the operator UI (`void_furnace_ui.service`) — adding a separate scheduler would be one more moving part.

The trade-off is portability — systemd doesn't run on macOS or BSD. The project deliberately scopes to Ubuntu 24.04 LTS to avoid that conversation.

## What's the budget per iteration?

There isn't a hard cap. Each iteration's `cost_ledger.jsonl` accumulates `usd_signal` per tick; the operator monitors it via the Health page in the UI. The first substrate UAT ran 5 ticks at $0.088 total synthesized cost (see [`postmortems/2026-05-15-phase-1.7-substrate-uat.md`](../../postmortems/2026-05-15-phase-1.7-substrate-uat.md)). A full iteration is currently in the $1–10 range.

Phase 1.5 originally proposed a per-issue cost ceiling. The operator decided against it — the right defense against runaway cost is the fix-loop bound + role_attempts cap (Phase 1.5 H2), not a hard $ cap. Operator intent is to revisit this if subscription OAuth ever becomes per-call billing.

## What happens when the critic disagrees with the coder?

The critic verdict is one of: APPROVE, REJECT, NEEDS_FIX. On REJECT, the PR closes without merging and the issue moves to `factory:rejected` (terminal). On NEEDS_FIX, the issue moves back to `factory:needs-fix` and the coder gets another attempt — up to the 2-attempt cap.

The critic's verdict is final per attempt; there's no escalation path for "coder disagrees with critic." If the operator wants to override a REJECT, they can manually re-label the issue.

## Can the factory rewrite its own code?

Not yet. The V2 self-improvement direction (see [`project-history.md`](project-history.md)) sketches a path where the factory proposes mutations to its own skills via retro processing. Phase 1.8 includes partial V2 Phase D scope (R6 retro proposes mutations) gated by operator-approve + free local-model resolution. The end state would be a factory that improves its own pipeline between generations.

Until then, every change to factory code goes through the same manual plan → review → build process the operator uses for any other code.

## What does "Gen-1" mean?

Generation 1 is the iteration that started 2026-05-20 against the new Decimal HI-1 + single-surface HI-3 governance on `void_furnace_calc`. It's `iteration_id=2` in the SQLite ledger; the historical baseline is `iteration_id=1` = Gen-0.

The "generation" framing is the V2 lens. Each generation is one self-contained build attempt; under V2's self-improvement direction, future generations would be produced by factory-side mutations, not operator-side governance changes.

## Where do retros go?

`documentation/retrospectives/` holds per-iteration target-product reviews. Each retro is a dated markdown file (e.g. `2026-05-13-void_furnace_calc.md`) that cites the merged PRs it covers and proposes governance edits.

The Streamlit UI's Retro page surfaces both "past retros" (read from the directory) and "ripe for retro" (merged factory PRs not yet cited in any retro). The `/target-retro` skill walks the operator through producing one. See [`operator.md`](operator.md) for when to file a retro.

## How do I file a seed issue?

Open the Streamlit operator UI at `http://127.0.0.1:8502`, navigate to the Submit page, pick a template from `seed-issues/*.md`, edit the body, and submit. The UI uses `gh issue create --body-file` so the operator's draft never round-trips through stdout.

Alternatively, from a PowerShell shell with `gh` authenticated against `void_furnace_calc`:

```powershell
gh issue create -R aberson/void_furnace_calc --title "<title>" --body-file <path>
```

The factory picks up the issue on the next tick once it has the `factory:triaging` label (which the UI applies automatically; from `gh`, the operator needs to apply it manually).

## What's the difference between `documentation/plans/` and `documentation/wiki/`?

Plans are forward-looking: "here's what we're going to build, why, and how." Each plan has build steps that become GitHub issues; `/build-phase` walks the plan and dispatches `/build-step` per row. Plans go stale once shipped — they're a snapshot of intent, not a maintenance surface.

The wiki is backward-looking: "here's how the shipped factory actually works." It updates as the implementation changes. The plan tells you why a thing was built; the wiki tells you how to operate or modify it.

When the two disagree, the wiki is wrong — the implementation is the source of truth and the wiki should be updated to match.
