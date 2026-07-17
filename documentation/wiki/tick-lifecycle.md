# Tick lifecycle

One tick: from systemd timer fire to lockfile release. The atomic unit of factory operation. Fires every 10 minutes on the production substrate (`void_furnace.timer`).

## Sequence

```
systemd void_furnace.timer fires (every 10 min)
        │
        ▼
void_furnace.service starts (Type=simple, factory user, EnvironmentFile=secrets.env)
        │
        ▼
orchestrator.tick() runs
        │
        ├─► acquire file lock at /var/lib/void_furnace/lock/tick.lock
        │       │
        │       └─► if already held: log + exit 0 (another tick is running)
        │
        ├─► start heartbeat daemon thread (writes tick.heartbeat every 30s)
        │
        ├─► run recovery sweep (see recovery-sweep.md)
        │       │
        │       └─► may flip labels, delete stale locks, escalate to needs-human
        │
        ├─► pick work via the priority order:
        │       1. auto-merge (any approved PR ready?)
        │       2. fix-pr (any needs-fix with budget remaining?)
        │       3. validate (any needs-review without verdict?)
        │       4. implement (any accepted with no PR?)
        │       5. triage (any triaging?)
        │
        ├─► if picked: dispatch the role's workflow
        │       │
        │       └─► see "role dispatch" below
        │
        ├─► persist: state.db rows (label_transitions, fix_attempts++ as applicable)
        │       │
        │       └─► append cost ledger + iteration aggregates
        │
        ├─► stop heartbeat thread
        │
        └─► release lock
        
end of tick
```

## Role dispatch

When the picker chooses a role, `orchestrator.tick()` calls the role's workflow module. Each role:

1. Allocates a `run_id` (ULID) and a `runs/<run_id>/` directory.
2. Eagerly writes `meta.json` (run_id, role, target_repo, issue_number, factory_version, governance_sha, started_at, iteration_id).
3. Constructs the role's prompt by reading the issue / PR / target governance / pytest output / etc. **Critic's prompt is constructed via `holdout.build_critic_prompt()` — see [`holdout-principle.md`](holdout-principle.md).**
4. Spawns `claude -p` via `subprocess_runner.run_role(...)`. Captures `--output-format json` envelope + parses verdict.
5. Writes the role's `transcripts/<role>.log` + `prompts/<role>.txt` + `exit_codes.json` + `cost.json`.
6. Mutates labels via `gh` (and records the transition in `state.label_transitions`).
7. Posts an issue comment summarizing the role's verdict + cost.
8. Returns control to `orchestrator.tick()`.

## What labels the roles transition

| Role | From label | To label | Side effects |
|---|---|---|---|
| triage | `factory:triaging` | `factory:accepted` (ACCEPT) or `factory:rejected` (REJECT) | Posts issue comment. Increments `role_attempts.count` on parse failure. |
| coder (implement) | `factory:accepted` | `factory:in-progress` → `factory:needs-review` (on PR) or `factory:needs-fix` (on coder.no_diff) | Opens or pushes-to PR. Increments `fix_attempts.count` on failure. |
| coder (fix-pr) | `factory:needs-fix` | `factory:in-progress` → `factory:needs-review` | Pushes to existing branch (bug #50 fix). |
| validator | `factory:needs-review` | `factory:approved` (APPROVE), `factory:needs-fix` (NEEDS_FIX), or `factory:rejected` (REJECT) | Posts PR comment + HTML marker. Idempotent on same head SHA. |
| auto-merge | `factory:approved` | issue + PR closed | Merges PR via `gh pr merge`. |
| recovery | various (see [`recovery-sweep.md`](recovery-sweep.md)) | `factory:needs-human` (DLQ) | Cleans up stranded state. |

## Run-directory layout

After a tick fires a role, `runs/<run_id>/` contains:

```
runs/<run_id>/
├── meta.json             # {run_id, role, target_repo, issue_number, factory_version,
│                         #  governance_sha, started_at, ended_at, iteration_id, ...}
├── prompts/
│   └── <role>.txt        # full prompt sent to claude
├── transcripts/
│   └── <role>.log        # claude -p stdout (including the JSON envelope)
├── exit_codes.json       # {role: int, gh: int|null, pytest: int|null}
└── cost.json             # {input_tokens, output_tokens, usd_signal, model}
```

Filenames are stable. Tools that need to replay a tick (forensics, retro_inventory, mission_artifacts) read these paths directly. Phase 1.5 H1 consolidated this layout under `run_dir.RunDir`; before H1, multiple modules each wrote their own version of `meta.json`.

## Telemetry side effects

Each tick (whether role-dispatching or no-op) writes:

- One row to `state.db:label_transitions` per label add/remove (or zero on no-op tick).
- One row to `state.db:fix_attempts` UPSERT if the coder ran.
- One row to `state.db:role_attempts` UPSERT if triage/validator failed parse.
- One line to `telemetry/cost_ledger.jsonl` per role invocation.
- One row to `state.db:iteration_aggregates` UPSERT per tick (re-derived from cost_ledger + label_transitions; see `iterations.py`).
- One line to `telemetry/iterations.jsonl` per iteration-aggregate change.

The heartbeat file `tick.heartbeat` updates every 30s while the tick is mid-run; it does NOT persist past lock release.

## No-op ticks

If the picker finds nothing and the sweep finds nothing to fix, the tick is a no-op:

- No `runs/<run_id>/` directory created.
- No `cost_ledger.jsonl` entry (the cost is zero — no claude call fired).
- One `label_transitions` row if the sweep flipped a label, otherwise zero.
- One heartbeat update at tick start, deleted at lock release.

No-op ticks are the normal idle state of the factory. The operator sees them as "factory:running, no work queued" in the UI Health page.

## Tick failure modes

The recovery sweep handles inter-tick recovery. Within a tick, several failure modes can occur:

- **Lockfile already held.** Another tick is mid-run. Current tick logs and exits 0; systemd doesn't retry. Next scheduled fire picks up normally.
- **Heartbeat thread crash.** Daemon thread; orchestrator continues without it. UI shows the tick as "no heartbeat" which downgrades the indicator color.
- **gh CLI failure (network, auth).** Role workflow logs the gh error to `transcripts/<role>.log`, increments `role_attempts.count`, exits the tick. Next tick's sweep escalates if `count >= ROLE_ATTEMPT_CAP`.
- **claude subprocess timeout.** `subprocess_runner` enforces a timeout. On timeout, the role logs the partial output + exits with timeout signal. Next tick re-picks the same work if labels weren't transitioned.
- **systemd `Type=simple` kill at WSL2 6.6 idle.** Known substrate quirk; the tick is killed mid-run. Next tick's recovery sweep (case 4 stale lock) reclaims the lockfile, and the orphaned `runs/<run_id>/` is left on disk for forensics.

## See also

- [`factory-architecture.md`](factory-architecture.md) for the module map underlying the tick.
- [`recovery-sweep.md`](recovery-sweep.md) for the 6 cases the sweep handles.
- [`label-vocabulary.md`](label-vocabulary.md) for the legal transitions.
- [`holdout-principle.md`](holdout-principle.md) for how the validator's prompt is constructed.
- The actual code: `src/void_furnace/orchestrator.py:tick`.
