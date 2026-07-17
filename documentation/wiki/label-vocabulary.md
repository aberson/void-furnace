# Label vocabulary

The 10 `factory:*` GitHub labels that drive the orchestrator's state machine. Single source of truth: [`src/void_furnace/labels.py`](../../src/void_furnace/labels.py). The AST regression guard at [`tests/test_labels.py`](../../tests/test_labels.py) forbids inline `"factory:..."` string literals outside `labels.py`.

## Quick reference

| Label | Group | Purpose | Set by | Removed by |
|---|---|---|---|---|
| `factory:triaging` | INTAKE | Operator filed a new seed issue; triage hasn't run yet. | Operator (or UI Submit page) | triage workflow (accept/reject) |
| `factory:accepted` | INTAKE | Triage said ACCEPT. Coder will pick it up next (via the readiness gate first, when `VF_READINESS_GATE=1`). | triage workflow, readiness gate (re-admit) | coder workflow (when starting implement) |
| `factory:refining` | INTAKE | **Reserved** (Phase RG). Intended transient "in the readiness gate" state; the shipped deterministic enrichment keeps issues at `accepted` for crash-safety, so this label is defined but not currently applied. | (reserved) | (reserved) |
| `factory:in-progress` | IN_FLIGHT | Coder is working on it or has opened a PR. | coder workflow | coder workflow (on PR open → needs-review), recovery (case 3/5/6) |
| `factory:needs-review` | IN_FLIGHT | PR is open and ready for validator. | coder workflow | validator workflow (verdict applied) |
| `factory:approved` | TERMINAL_OK | Validator said APPROVE. Auto-merge will close it. | validator workflow | auto-merge workflow (issue + PR closed) |
| `factory:needs-fix` | NEEDS_RETRY | Validator said NEEDS_FIX. Coder retries (up to FIX_BUDGET). | validator workflow | coder workflow (fix-pr → needs-review), recovery (case 3/6) |
| `factory:rejected` | TERMINAL_REJECTED | Triage or validator said REJECT. Terminal. | triage or validator workflow | (none — terminal) |
| `factory:needs-human` | ESCALATION | Recovery escalation. Operator decides next step. | recovery workflow (case 3/5/6) | operator (manual) |
| `factory:paused` | ESCALATION | Kill switch. Orchestrator skips this issue at every priority level. | operator (manual) | operator (manual) |

## Legal transitions

```
            triage           coder            validator      auto-merge
              │                │                  │              │
triaging ─────┴──► accepted ───┴──► in-progress  │              │
              │                                   │              │
              │                              ┌────┴────┐         │
              │                              ▼         │         │
              │                       needs-review ────┘         │
              │                              │                   │
              │                              ▼                   │
              │                  ┌───────────┴────────────┐      │
              │                  ▼                        ▼      │
              │             approved ────────────────► (merged)──┘
              │                                              ▲
              │             needs-fix ──► in-progress ───────┘
              │                                (loop, cap=2)
              │
              ▼
         rejected (terminal)

Any state:  paused  (kill switch; orchestrator skips)
            needs-human (escalation; operator decides)
```

Transitions NOT in the diagram are not legal. The orchestrator's picker honors the strict priority order (see [`factory-architecture.md`](factory-architecture.md) § "Priority order"); the recovery sweep is what flips an issue into `needs-human` when it gets stuck.

## Group semantics

The `LabelGroup` enum in `labels.py:LABEL_TO_GROUP` classifies the 10 labels into 6 lifecycle groups (plus a 7th UNLABELED group for transient gaps):

- **INTAKE** — `factory:triaging`, `factory:accepted`, `factory:refining` (reserved). Pre-coder phase.
- **IN_FLIGHT** — `factory:in-progress`, `factory:needs-review`. Coder/validator are actively touching the issue.
- **TERMINAL_OK** — `factory:approved`. Auto-merge will close.
- **NEEDS_RETRY** — `factory:needs-fix`. Coder will re-attempt.
- **TERMINAL_REJECTED** — `factory:rejected`. Terminal; operator can re-label if they disagree.
- **ESCALATION** — `factory:needs-human`, `factory:paused`. Operator-only resolution.
- **UNLABELED** — issue has no `factory:*` label. Transient mid-transition gap (e.g., remove succeeded but add failed) OR a genuinely fresh issue pre-triage. Distinct from INTAKE so the UI doesn't classify mid-iteration issues as ready-to-pick-up.

The operator UI's Flow page uses these groups to color stage chips. The Health page uses them to count "factory:in-flight" vs "factory:escalation" issues for at-a-glance status.

## Why these 10 labels

The label vocabulary is intentionally small. Each label maps to a concrete picker decision; adding a new label means adding a picker case. Two design constraints kept the count low:

1. **Each label must be a state the orchestrator can act on.** "Almost approved" or "fix pending review" don't make the picker do anything different — they collapse into existing states.
2. **Terminal states are deliberate.** `factory:rejected` is terminal because the validator's job is to produce a verdict, not to keep relitigating. `factory:approved` is terminal-pending-merge because auto-merge closes the issue. `factory:needs-human` is terminal-pending-operator because the recovery sweep already gave up.

The kill switch (`factory:paused`) and escalation (`factory:needs-human`) are the two operator-controlled labels. Everything else is factory-controlled; the operator can apply them manually but the factory will normalize on the next tick.

## The protected adjacent constants

`labels.py` also defines two `factory:`-prefix string constants that are NOT labels:

- `PR_TITLE_PREFIX = "factory: "` — used by `coder.py` to title PRs as `factory: <issue title>`.
- `VALIDATOR_MARKER_PREFIX = "factory:validator"` — used by `validator.py` for the HTML comment marker that makes verdict-posting idempotent on the same head SHA.

These live in `labels.py` so the AST regression guard doesn't trip on them in their consuming modules. They are NOT in `ALL_LABELS` or `LABEL_TO_GROUP` — they're namespace-shared prefixes, not labels.

## The AST guard

[`tests/test_labels.py`](../../tests/test_labels.py) walks every `.py` file under `src/void_furnace/` and asserts that no string literal starting with `"factory:"` appears outside `labels.py`. The walk skips module/class/function docstrings via a per-file id-set so docstrings can mention the labels freely.

To add a new label, the diff must touch BOTH `labels.py` (extend `ALL_LABELS` + `LABEL_TO_GROUP`) AND the AST guard's allowlist (if the guard's exclusions need updating — currently the guard exempts only docstrings + literals inside `labels.py` itself). Reviewers will see both files in the same PR.

To remove a label, the diff must touch `labels.py` + every consumer (`orchestrator.py`, `recovery.py`, the workflow modules). The grep-all-downstream-consumers rule from the workspace `dev/.claude/rules/code-quality.md` applies.

## Adding a label — concrete procedure

1. Edit `src/void_furnace/labels.py`: add the `Final[str]` constant, extend `ALL_LABELS`, extend `LABEL_TO_GROUP` with the appropriate `LabelGroup`.
2. Edit the orchestrator's picker (`orchestrator.pick_work()`) to handle the new state.
3. Edit the relevant workflow module(s) to emit the new label.
4. Run `uv run pytest tests/test_labels.py` to confirm the AST guard passes.
5. Update `.github/ISSUE_TEMPLATE/factory-bug.yml`'s dropdown if the new label is something operator-debug-relevant.
6. Update this page and [`tick-lifecycle.md`](tick-lifecycle.md)'s transition table.
7. File a plan step for the change — labels are state-machine surface, not free additions.

## See also

- [`tick-lifecycle.md`](tick-lifecycle.md) for which workflow flips which label.
- [`recovery-sweep.md`](recovery-sweep.md) for the cases that escalate to `needs-human`.
- [`factory-architecture.md`](factory-architecture.md) § "Priority order" for the picker decisions.
- `src/void_furnace/labels.py` for the source of truth.
- `tests/test_labels.py` for the AST guard.
