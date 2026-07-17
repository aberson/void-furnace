# Recovery sweep

The factory's mid-tick reconciliation pass. Runs once per tick before the picker. Cleans up enumerated inconsistency cases — state shapes that the picker can't act on but the factory shouldn't ignore.

Six cases. Each case has a detection predicate and an action. The sweep is **idempotent**: calling it repeatedly with no new state is a no-op. Implementation at [`src/void_furnace/recovery.py`](../../src/void_furnace/recovery.py). The constants `FIX_BUDGET=2`, `ROLE_ATTEMPT_CAP=2`, `STALE_NEEDS_FIX_HOURS=24` live at module top so tests can monkeypatch them.

## The 6 cases

### Case 1 — Stranded `in-progress` issue

- **Detection:** Issue labeled `factory:in-progress` with no open PR linked to it.
- **Action:** Remove `factory:in-progress`. The picker now sees the issue as `accepted` (if that label is still there) or untouched (if it isn't) and re-decides on the next tick.
- **Why it exists:** A coder workflow can be killed mid-run (substrate idle-shutdown, lockfile race, claude timeout) after it has applied `in-progress` but before it has opened a PR. Without case 1, the issue would sit `in-progress` forever and the picker would skip it because there's no PR to validate.
- **History:** Phase 1 V1 manifest.

### Case 2 — Unverdicted PR (detection only)

- **Detection:** PR labeled `factory:needs-review` with no validator comment for the current head SHA.
- **Action:** None — detection-only. The next tick's picker re-dispatches the validator workflow, which posts a verdict comment.
- **Why it exists:** A validator workflow can be killed mid-run after applying `needs-review` but before posting its verdict comment. The next tick re-runs the validator; this case is documented so the operator understands the "validator should have run by now" delay is normal.
- **History:** Phase 1 V1 manifest.

### Case 3 — Exhausted fix budget

- **Detection:** Issue with `fix_attempts.count >= FIX_BUDGET` (= 2).
- **Action:** Apply `factory:needs-human` (coder DLQ). Also remove `factory:in-progress` to clear the IN_FLIGHT marker (bug #51 fix). Record both label transitions.
- **Why it exists:** A coder that fails twice on the same issue is probably stuck in a way that more attempts won't fix. Escalating to `needs-human` puts the operator in the loop. The operator can re-label to retry, edit the issue body, or close.
- **History:** Phase 1 V1 manifest. Bug #51's fix (2026-05-20) added the `factory:in-progress` removal so the picker stops re-dispatching.

### Case 4 — Stale lock

- **Detection:** SQLite `per_target_lock` row with `expires_at` in the past.
- **Action:** DELETE the row.
- **Why it exists:** Locks are taken by workflows for the duration of an operation. A killed workflow leaves a stale lock; subsequent ticks should clean it up rather than waiting for a heuristic timeout. The 30-minute default expiry is `expires_at` — past that, the lock is presumed dead.
- **History:** Phase 1 V1 manifest.

### Case 5 — Role-attempt-cap exhaustion (per-role DLQ)

- **Detection:** Issue with `role_attempts.count >= ROLE_ATTEMPT_CAP` (= 2) for triage or validator role.
- **Action:** Apply `factory:needs-human`. Remove `factory:in-progress` if present. Record label transitions.
- **Why it exists:** Triage and validator can silent-loop on a poison issue (e.g., a malformed body that crashes the parser). Without case 5, the loops would consume `usd_signal` until the daily cap killed the whole factory. Case 5 caps re-attempts at 2 per role per issue, then escalates.
- **History:** Phase 1.5 H2 (2026-05-13). Closes the silent-loop gap that V1 left open.

### Case 6 — Stale `needs-fix` (no PR, idle > 24h)

- **Detection:** Issue labeled `factory:needs-fix` whose `role_attempts.last_attempt_at` for the coder is older than `STALE_NEEDS_FIX_HOURS` (= 24), AND the issue has no open PR linked.
- **Action:** Apply `factory:needs-human`. Remove `factory:needs-fix` (so the picker doesn't keep re-dispatching). Record transitions.
- **Why it exists:** A `needs-fix` issue should have an open PR the coder is iterating on. Without one — e.g., because the original PR was closed manually — the issue is stuck. After 24h of idle, escalate.
- **History:** Phase 1.5 H2 (2026-05-13).

## Idempotency

The sweep is safe to run multiple times in a row. Each case either has a detection predicate that goes false after the action (cases 1, 3, 4, 5, 6) or is detection-only (case 2). Re-running on already-cleaned state is a no-op.

This matters because the sweep runs at the start of every tick — there's no way to "skip" it. If a tick aborts mid-sweep, the next tick re-runs from the start.

## Detection cost

The sweep makes two `gh` API calls (one for `list_issues_by_label` per label state of interest, one for `get_pr_for_issue` per candidate) and several SQLite queries per case. Total wall-clock is sub-second on a healthy factory; longer if `gh` rate limits.

On a no-op tick, the sweep finds zero candidates and the orchestrator proceeds to the picker (which also finds nothing). The lockfile holds for ~1-2 seconds total.

## Why these 6 and not more

Each case has a triggering bug or operational pain. New cases get added when a new failure mode shows up in soak testing:

- Cases 1-4 came out of V1 substrate UAT. Recovery had to clean up the 4 substrate-only bugs from 2026-05-11.
- Case 5 came out of Phase 1.5 design review. The silent-loop failure mode was hypothetical at V1 ship time but the H2 designer wanted it bounded before it bit.
- Case 6 came out of operator experience with iter-1 stuck issues. The 24h idle threshold is conservative; it can be tightened later.

Adding a case requires a plan step. The pattern is: identify the inconsistency shape, write a detection predicate, write an action, add a regression test that demonstrates both the bug and the fix, then land the recovery case + the test in one PR.

## Logging

Each case logs a structured event when it fires:

- `recovery.case1_stranded_in_progress: removed factory:in-progress from issue #<N>`
- `recovery.case3_exhausted_fix_budget: escalated #<N> to factory:needs-human (fix_attempts=<count>)`
- `recovery.case5_role_attempt_cap: escalated #<N> to factory:needs-human (role=<r>, count=<count>)`
- ...and so on.

The operator UI Health page surfaces the most recent recovery events. Operators investigating a stuck issue can grep journalctl for the issue number to see the recovery history.

## See also

- [`tick-lifecycle.md`](tick-lifecycle.md) for where the sweep runs in the tick sequence.
- [`label-vocabulary.md`](label-vocabulary.md) for the legal label transitions the sweep makes.
- [`factory-architecture.md`](factory-architecture.md) for the picker priorities that interact with the sweep's outputs.
- `src/void_furnace/recovery.py` — the implementation. Module docstring lists all 6 cases.
- `tests/test_recovery.py` — one test per case, including the bug-#51 regression tests.
