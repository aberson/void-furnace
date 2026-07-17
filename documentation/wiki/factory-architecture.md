# Factory architecture

System overview. Reads the implementation; if anything here disagrees with `src/void_furnace/`, the code wins and this page should be updated.

For deeper architectural commitments (KDDs), see [`../master_plan.md`](../master_plan.md). For the operational view (one tick, one run, one iteration), see [`tick-lifecycle.md`](tick-lifecycle.md). For the safety property, see [`holdout-principle.md`](holdout-principle.md).

## What the factory does

Every 10 minutes a systemd timer fires `void_furnace.service`. The service runs one **tick**: acquire a lockfile, run the recovery sweep, pick the highest-priority work item, dispatch the appropriate Claude subprocess role, write telemetry, release the lockfile. The tick either advances one issue's state through the 9-label state machine, or sweeps inconsistencies, or no-ops if nothing's queued.

The factory operates exclusively on a separate target repo (`void_furnace_calc`). Issues filed there with the `factory:triaging` label become work items. The factory never modifies its own code in the same tick that modifies the target's code; the two repos are physically and logically distinct.

## Module map

The factory's Python lives under `src/void_furnace/`. The operator UI lives under `src/void_furnace_ui/` (separate package, separate systemd unit).

| Module | Responsibility |
|---|---|
| `orchestrator.py` | Top-level tick loop. Picks work, dispatches roles, owns the lockfile + heartbeat. |
| `coder.py` | Coder workflow. Invokes `claude -p` against the target's code surface; produces a unified diff. |
| `validator.py` (a.k.a. critic) | Validator/critic workflow. Reads the diff + test output + target governance only. Verdict: APPROVE / NEEDS_FIX / REJECT. |
| `triage.py` | Triage workflow. Reads new issues; produces ACCEPT / REJECT verdict against `FACTORY_RULES.md`. |
| `auto_merge.py` | Auto-merge workflow. Reads the validator verdict and PR CI state; merges if both green. |
| `recovery.py` | The 6-case recovery sweep. Runs once per tick before role dispatch. |
| `holdout.py` | Critic-prompt construction. Function signature is the structural enforcement of [`holdout-principle.md`](holdout-principle.md). |
| `labels.py` | Single source of truth for the 9 `factory:*` labels. AST-guarded; see [`label-vocabulary.md`](label-vocabulary.md). |
| `state.py` | SQLite wrapper. Tables: `fix_attempts`, `role_attempts`, `per_target_lock`, `label_transitions`, `iteration_aggregates`, `triage_verdicts` (Phase J), `ui_verdicts` (Phase OMR Step 10), `governance_verdicts` (Phase OMR Step 11). |
| `run_dir.py` | Filesystem layout for `runs/<run_id>/`. Owns `meta.json`, `prompts/`, `transcripts/`, `exit_codes.json`. |
| `cost.py` | Per-tick cost accounting. Writes `cost.json` per run; aggregates to `telemetry/cost_ledger.jsonl`. |
| `iterations.py` | Iteration-level aggregation. Reads cost ledger + label transitions + retro inventory; writes `iteration_aggregates` SQLite + `telemetry/iterations.jsonl`. |
| `mission_artifacts.py` | Post-PR analyzer. Walks `MISSION.md` hard invariants; produces PASS / FAIL / N/A per HI. AST guardrail prevents KDD-2 violations. |
| `subprocess_runner.py` | Wraps `claude -p` invocation. Handles `--output-format json` envelope parsing, exit-code capture, permission-mode flags. |
| `gh.py` | Wrapper around `gh` CLI. Issue/PR list, label add/remove, comment, body fetch. |
| `policy.py` | Single source of truth for `PROTECTED_FILES` + `DECISION_SUBPROCESS_UNKILLABLE`. |
| `judges/` (package) | Factory judges. Three judges shipped: (1) **needs-human triage judge** (Phase J) — holdout-safe Sonnet 4.6 organ that classifies each `factory:needs-human` escalation into `false_reject` / `mis_scope` / `genuine`, routes it, and annotates the Flow detail view; modules: `needs_human_triage.py`, `context.py`, `triage_judge.py`, `false_reject_backlog.py`, `cli.py`; CLI: `void_furnace triage-judge run`. (2) **VL UI-judge** (Phase OMR Step 10) — Playwright screenshots the built calculator; VL model judges layout/usability vs MISSION; `ui_verdicts` table; `void_furnace ui-judge run`. (3) **Governance-compliance judge** (Phase OMR Step 11) — judges whether a PR honors `FACTORY_RULES.md`/`MISSION.md`/the protected-files allowlist; `governance_verdicts` table; `void_furnace governance-judge run`. All three follow the Phase-J template (holdout-safe `gather` → `classify` → idempotent `sweep` keyed on `(issue, head_sha)`). `ui_capture.py` is a shared Playwright screenshot wrapper used by the VL UI-judge. |
| `iteration_report.py` | Iteration report generator. `assemble()` queries `state.db` + `cost_ledger.jsonl` + live `gh` calls (best-effort, degrades to "unavailable" offline); `render()` produces a Markdown summary with a per-iteration summary table and per-issue sections (label timeline, verdict snippets, PR diff stats, retry count, cost). `list_iterations_summary()` renders a selection table for the `--list` flag. Pure render functions — no I/O. |
| `forensics.py` | Run-directory forensics: rebuild a tick's timeline from `runs/<run_id>/` artifacts. |
| `main.py` | CLI entry point: `void_furnace tick`, `void_furnace iteration current/aggregate/score/report`, `void_furnace doctor`. |

The operator UI (`src/void_furnace_ui/`) is a Streamlit app with 8 pure-Python service modules (`services/`) and 5 page files (`pages/`). The services are AST-forbidden from importing streamlit; the pages read from services and render. See [`operator-ui.md`](operator-ui.md).

## Priority order — what one tick decides

The orchestrator's picker checks role candidates in this order each tick. The first match wins; everything else waits for the next tick.

1. **`auto-merge`** — any open PR labeled `factory:approved` with green CI? Merge it, close the issue.
2. **`fix-pr`** — any open PR labeled `factory:needs-fix` with the linked issue's `fix_attempts.count < FIX_BUDGET`? Run the coder against the fix prompt, push to the existing branch.
3. **`validate`** — any open PR labeled `factory:needs-review` whose head SHA doesn't have a validator comment yet? Run the validator.
4. **`readiness`** *(Phase RG — only when `VF_READINESS_GATE=1`; dark by default)* — any `factory:accepted` issue with no readiness verdict for its current spec-hash? Run the deterministic readiness gate: escalate INTRACTABLE/BLOCKED to `factory:needs-human`, auto-enrich ENRICHABLE (append the annotation clause + re-admit), TRACTABLE records a verdict so `implement` picks it up next tick. Zero model calls.
5. **`implement`** — any issue labeled `factory:accepted` with no open PR linked (and, when the gate is on, already judged TRACTABLE)? Run the coder.
6. **`triage`** — any issue labeled `factory:triaging`? Run the triage.

Issues labeled `factory:paused` or `factory:needs-human` are skipped at every level. The recovery sweep (which runs before the picker) is what surfaces stuck issues into those escalation states.

The strict priority means closing-out moves win over starting-new. If three PRs are mid-flight, the factory will finish them before picking up a fresh triaging issue.

## Holdout barrier between coder and critic

The coder writes a diff and opens a PR. The validator reads the diff and a constrained context, and emits a verdict. The set of inputs the validator can see is **not the same** as what the coder produces. Specifically:

```
 ┌─────────── validator sees ──────────────────┐ ┌─── validator NEVER sees ───┐
 │  issue body                                 │ │  PR description (coder)    │
 │  unified diff (gh pr diff)                  │ │  PR title (coder)          │
 │  pytest stdout/stderr                       │ │  commit message body       │
 │  ui-smoke stdout/stderr                     │ │  planner plan/notes        │
 │  gh pr checks                               │ │  coder tool transcript     │
 │  target CLAUDE.md gate list (verbatim)      │ │  coder summary of work     │
 │  target FACTORY_RULES.md gate list          │ │                            │
 │  target MISSION.md (verbatim)               │ │                            │
 └─────────────────────────────────────────────┘ └────────────────────────────┘
```

The wall is in code: `src/void_furnace/holdout.py` exposes `build_critic_prompt(...)` with a parameter set that physically cannot include coder artifacts. An AST regression test asserts the parameter set never grows to include them. See [`holdout-principle.md`](holdout-principle.md) for the full rationale.

## State surface

The factory's state lives in three places, each with a different semantics:

- **SQLite** at `/var/lib/void_furnace/state/state.db` (production) or `var/state/state.db` (development). Mutable; reflects current truth. Tables: `fix_attempts`, `role_attempts`, `per_target_lock`, `label_transitions`, `iteration_aggregates`. WAL mode + `busy_timeout=5000` for concurrent read access by the UI.
- **Filesystem** at `runs/<run_id>/`. Append-only artifacts per role invocation: `meta.json`, `prompts/<role>.txt`, `transcripts/<role>.log`, `exit_codes.json`, `cost.json`. Once written, never modified.
- **JSONL telemetry** at `telemetry/cost_ledger.jsonl` and `telemetry/iterations.jsonl`. Append-only events for aggregation queries.

GitHub itself is also a state surface (labels, comments, PR bodies). The factory reads from GitHub but treats it as eventually-consistent; SQLite + filesystem hold the authoritative copies of factory-side state.

## Locking

One tick at a time. The orchestrator acquires a file-system lock under `/var/lib/void_furnace/lock/tick.lock` at the top of `tick()` and releases at the end. If a tick is killed mid-run, the next tick's recovery sweep picks up the orphaned state (cases 1 + 4).

The lockfile path is also where the tick writes a heartbeat (`tick.heartbeat`) every 30s via a daemon thread. The operator UI's Health page reads the heartbeat to color the current-tick indicator green/yellow/red.

## CLI surface

The factory exposes a thin CLI at `void_furnace`:

- `void_furnace tick` — run one tick (mostly used by the systemd unit).
- `void_furnace doctor` — substrate health check: lockfile readable? state.db reachable? gh authenticated? claude OAuth valid? Exit non-zero on any failure.
- `void_furnace iteration current` — print the current `iteration_id` and its in-flight summary.
- `void_furnace iteration aggregate <id>` — re-aggregate one iteration's row.
- `void_furnace iteration score <id>` — re-run the 5-gate scoring + HI analyzer.
- `void_furnace iteration report [--id N] [--list]` — generate a Markdown iteration report (written to cwd as `iteration-report-<id>.md`); `--list` prints a selection table instead.

The CLI runs as the `factory` user via `systemd-run --uid=factory ... -p EnvironmentFile=/etc/void_furnace/secrets.env` so secrets flow through systemd's EnvironmentFile rather than the calling shell.

## Where to read next

- One tick in detail: [`tick-lifecycle.md`](tick-lifecycle.md).
- The 9 labels + transitions: [`label-vocabulary.md`](label-vocabulary.md).
- Why the critic is held out: [`holdout-principle.md`](holdout-principle.md).
- What recovery sweep cleans up: [`recovery-sweep.md`](recovery-sweep.md).
- Operator commands: [`operator.md`](operator.md).
