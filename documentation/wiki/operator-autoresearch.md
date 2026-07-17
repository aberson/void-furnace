# Operator autoresearch

Phase N's autonomous harness self-improvement loop. The factory proposes a harness mutation (a prompt edit or model swap), runs it through Phase M's benchmark + compare CLIs under hard budget guardrails, and either promotes it (advances `harness/CURRENT`), defers it for operator review, or rejects it. Operator-triggered only at v1; no autonomous timer fires the loop.

For the operator workflow (which buttons to click in what order) see [`../runbook.md` § Autoresearch operator workflow](../runbook.md#autoresearch-operator-workflow). This page covers the architecture, guardrails, and audit-trail layout.

## What it is

Phase M shipped the **substrate** for self-improvement — filesystem-snapshotted harness versions under `harness/<vN>/`, `void_furnace benchmark`, `void_furnace harness compare`, and a JSON-backed lineage DAG. The manual loop worked but every promotion cost operator wall-clock: propose a mutation, click benchmark, read the diff, decide.

Phase N is the autonomous layer on top. A mutation **proposer** reads context (recent retros + lineage outcomes + cost ledger + last 10 rejected proposals), drafts a candidate `harness/vM/` directory and an `Improvement` audit record, then hands the candidate to a **promotion gate** that runs validation → benchmark → compare → budget check and decides PROMOTE / DEFER / REJECT. The PROMOTE path atomically updates `harness/CURRENT`; the DEFER queue surfaces in the operator UI for human review; the REJECT path records rationale and feeds it back to the next proposal cycle so the proposer doesn't re-propose mutations the gate already rejected.

The long-term direction: V2 Phase 3 (judges + governance auto-PR) closes the loop on the *target-product* side; Phase N closes it on the *factory-machinery* side.

## Proposer cadence

**v1: operator-triggered only.** Click **Run autoresearch propose** in the operator-launcher to fire one cycle. No systemd timer. No event-driven trigger. No wall-clock cadence.

Why: proposer quality is unknown — Phase M's 50-minute soak didn't exercise an autonomous proposal cycle. Operator-triggered keeps wall-clock + budget bounded by operator attention. After the first 5 successful promotions (proposer-quality validated empirically), a follow-on phase adds autonomous trigger modes.

The operator-trigger discipline does NOT mean every cycle must be operator-shepherded mid-flight. The proposer runs unattended once invoked — the operator returns when the spawned PowerShell window finishes (typically 5-15 min) and clicks **Autoresearch status** to see the verdict.

## Judge config

**v1: N=1 judge, model = `anthropic_cli/claude-sonnet-4-6`.**

The promotion gate invokes `benchmark.runner.run_benchmark` for each role the mutation touches, with a single judge per (role, prompt). The judge model is the Phase M default — Claude Sonnet 4.6 via subscription OAuth, so per-judge marginal cost is $0 (KDD-11). At v1 the judge model is an explicit constant in `src/void_furnace/autoresearch/promotion_gate.py`; a follow-on phase can promote it to a per-harness `[roles.judge]` slot in `models.toml` if the operator wants per-harness judge choice.

**Escalation to N=3** is documented in the N11 follow-up + N12 UAT exit criteria. Bias risk from N=1 is real but acceptable at v1 given the operator-trigger + DEFER-on-marginal semantics — the operator catches biased single-judge verdicts in the DEFER queue.

## Budget guardrails

**Hard cap: $5/day.** Auto-pause on exceed.

`daily_spent()` sums `usd_signal` from `cost_ledger.jsonl` rows where `autoresearch_iteration_id IS NOT NULL` AND `ts > now - 24h` (UTC). Per-proposal cost is also estimated upfront; the promotion gate rejects pre-flight if `daily_spent() + estimated_cycle_cost > 5.00`. On the rejection it writes `autoresearch_lock(holder="operator-paused", ...)` so subsequent cycles return REJECT(operator-paused) without spending.

Why $5: conservative anchor to thin soak data. Per [Phase M's 50-minute soak](../archive/soak/2026-05-29-phase-m-v1.md), triage costs ~$0.005/run; rough per-cycle estimate is $2-$6 (proposer free under OAuth + benchmark $0.16-$1.50 + compare $1.50-$4 depending on roles). $5/day covers ~1 cycle/day or ~2-3 cheap cycles/day. N11 Soak-then-tune captures real cycle costs from the first live run and files a follow-up issue with revised caps if the conservative default is over/under by >2x.

**Recovery:**
- **Wait** for UTC midnight; `daily_spent()` falls; click **Resume autoresearch**.
- **Manual override** — click **Resume autoresearch** any time to clear the lock regardless of `daily_spent()`.

See [`../runbook.md` § Budget-pause recovery](../runbook.md#budget-pause-recovery) for the substrate commands.

## Audit trail

Three durable surfaces. Filesystem-only by design (per D5 — `harness/vN/` is the on-disk source of truth; no SQLite mirror for harness config at v1).

| Surface | Location | What's there |
|---|---|---|
| Improvement records | `harness/improvements/<ULID>.md` | One markdown file per proposal regardless of verdict. Frontmatter carries the `Improvement` dataclass; body has Rationale + Concrete change + Files touched + Principle IDs + Outcome (appended by the promotion gate). |
| Lineage edges | `harness/lineage.json` | Every PROMOTE / REJECT / DEFER appends an edge with `harness_origin="autoresearch"`, `outcome ∈ {promoted, rejected, deferred}`, `improvement_title`, and `improvement_record_path` pointing to the markdown above. |
| Cost rows | `/var/lib/void_furnace/telemetry/cost_ledger.jsonl` | Rows from autoresearch cycles carry `autoresearch_iteration_id`. Field is absent on pre-N3 rows + on factory-iteration rows (they carry `iteration_id` instead — never both populated in the same row). |
| Autoresearch iterations | `state.db:autoresearch_iteration` table | One row per cycle: `id`, `started_at`, `ended_at`, `status`, `total_usd`. |

Browse the DEFERRED queue via the operator UI `/Autoresearch` page on `:8502`. The page is read-only — approve/reject actions live in the operator-launcher (`:8503`) per the V2 "UI = observation, launcher = action" invariant from Phase 2.

## Holdout invariant boundaries

The KDD-2 holdout property — critic subprocess receives only the 6 holdout inputs (issue body, diff, pytest output, ui smoke output, ci status, gates) — is enforced structurally by `build_critic_prompt`'s kwarg-only signature in [`src/void_furnace/holdout.py`](../../src/void_furnace/holdout.py). Phase N's autoresearch can mutate the critic prompt's *content* (the markdown inside `harness/<vN>/prompts/critic.md`) but cannot relax the structural enforcement.

Three layers of defense, each independent:

1. **Write-surface constraint.** The proposer's permitted write surface is `harness/vM/**` + `harness/improvements/<id>.md` only. It cannot touch `holdout.py`, `tests/test_holdout.py`, or any autoresearch loop code (`src/void_furnace/autoresearch/*.py`). Enforced by `validation.py`'s file-path check before any benchmark spend.

2. **Critic-prompt content banlist.** `validation.py` rejects any candidate harness whose `critic.md` contains case-insensitive substrings known to socially engineer the critic into accepting leaky reasoning — `coder transcript`, `coder rationale`, `planner notes`, `summary of work`, `pr description`, `commit message`, `self-review`, `author's note`, etc. The full list lives in `validation.py` and grows when new attack vectors are discovered.

3. **Holdout test re-run.** Before promotion, `validation.py` runs `tests/test_holdout.py` against the candidate harness (subprocess invocation with `VF_HARNESS_DIR` override pointing at the proposed `harness/vM/`). If the byte-identity assertion fails (because a banned token slipped past the banlist), the test catches it as the final safety net.

All three must PASS for the promotion gate to proceed to benchmark + compare. A failure at any layer writes a lineage edge with `outcome="rejected"` and skips the (expensive) benchmark + compare phase.

## Recursion is out of scope at v1

The proposer cannot mutate its own loop — not the proposer prompt, not the promotion-gate logic, not the budget caps, not the validation banlist. The write-surface constraint enforces this structurally. Revisit only if the operator explicitly opts in after the first N successful promotions.

## See also

- [`../runbook.md` § Autoresearch operator workflow](../runbook.md#autoresearch-operator-workflow) — substrate commands + decision tree + budget-pause recovery + rollback procedure.
- [`../plans/v2-phase-n-autoresearch.md`](../archive/plans/v2-phase-n-autoresearch.md) — Phase N plan (scope, design decisions, build steps N0-N12).
- [`../archive/v2-self-improving-factory.md`](../archive/v2-self-improving-factory.md) — V2 spine (Phase N is the factory-machinery counterpart to Phase 3's target-side judges + governance auto-PR).
- [`holdout-principle.md`](holdout-principle.md) — KDD-2 holdout invariant in detail.
- [`operator-ui.md`](operator-ui.md) — operator UI walkthrough (the `/Autoresearch` page registered in app.py navigation).
- [`operator.md`](operator.md) — daily commands reference.
- Phase N step issues on GitHub: [#130 N0](https://github.com/aberson/void_furnace/issues/130) through [#142 N12](https://github.com/aberson/void_furnace/issues/142); umbrella [#129](https://github.com/aberson/void_furnace/issues/129).
