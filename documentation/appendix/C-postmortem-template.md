# Appendix C — Postmortem template

> Master plan: [`../master_plan.md`](../master_plan.md)

Used by [Step 3.3](../archive/plans/phase-3-reproducibility.md#step-33-iteration-synthesis-postmortem-v1-done-when-sign-off) for V1 sign-off.

Cadence: per-iteration (one postmortem covering both V1 iterations 1+2 in the same doc). Per-PR notes live in PR comments only — that's a documented limitation; finer-grained postmortems are a V2 concern.

```markdown
# void_furnace iteration <N> postmortem (<YYYY-MM-DD>)

## Iteration metadata
- iteration_id: <from SQLite via `void_furnace iteration list`>
- started_at / ended_at:
- seed issues: [#1, #2, #3]
- total `usd_signal` (synthesized rate-card, NOT a real bill — subscription is flat-fee):
- total wall-clock:

## Per-issue timeline
| Issue | triage→accepted | accepted→PR | PR→approved | merged |
|---|---|---|---|---|

## What worked
-

## What broke / gotchas
-

## Prompt edits between iterations
- triage.md:
- coder.md:
- critic.md:

## Rule edits between iterations (target repo)
- MISSION.md:
- FACTORY_RULES.md:
- CLAUDE.md:

## Unprompted V2 backlog ideas
-

## Sign-off
- M<N> UAT verdict:
- LLM judge verdict:
- Iteration result: PASS / PARTIAL / FAIL
```
