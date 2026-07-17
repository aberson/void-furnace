# void_furnace wiki

In-tree documentation for the factory. The plan documents at [`../plans/`](../archive/plans/) are authoritative for *what to build and why*; the [README](../../README.md) is the outside-the-tent intro; this wiki is for *how it actually works and how to operate it*.

This is a directory of markdown files, not the GitHub-hosted wiki feature. The hosted wiki is intentionally disabled — keeping everything in-tree means changes flow through the same review and CI as code.

## Two layers, one machine

void_furnace runs a single autonomous loop with a held-out critic between the coder and the verdict. The substrate underneath is a systemd timer firing every 10 minutes; the pipeline on top is Triage → Coder → Critic → Auto-merge.

```
┌──────────────────────────────────────────────────────────────────┐
│  SUBSTRATE LAYER                                                  │
│  systemd timer (10 min cadence) + lockfile + recovery sweep       │
│                                                                   │
│       fire ─► acquire lock ─► sweep ─► pick work ─► dispatch ─►   │
│                                                          │        │
│                                                          ▼        │
│  ┌────────────────────────────────────────────────────────────┐   │
│  │  PIPELINE LAYER                                            │   │
│  │  Claude subprocesses gated by labels + holdout barrier     │   │
│  │                                                            │   │
│  │  triage ─► coder ─► [holdout wall] ─► critic ─► auto-merge │   │
│  │                                                            │   │
│  └────────────────────────────────────────────────────────────┘   │
│                                                          │        │
│       release lock ◄─ write transcripts ◄────────────────┘        │
└──────────────────────────────────────────────────────────────────┘
                              observed by
                                   │
                                   ▼
                   ┌───────────────────────────────┐
                   │   Streamlit operator UI       │
                   │   127.0.0.1:8502              │
                   │                               │
                   │   Submit / Flow / Retro /     │
                   │   Iterations / Health         │
                   └───────────────────────────────┘
```

The wiki pages below explain each layer separately, then the operator workflow that drives them, then the deeper why.

## Pages

### Start here

- [`why-void-furnace.md`](why-void-furnace.md) — what the project is actually betting on (the loop, not the calculator), what a one-shot prompt cannot give you, and how to use it as a scoping question when planning.
- [`glossary.md`](glossary.md) — the project's terms in one place: holdout, KDD, run, tick, iteration, generation, governance_sha, role_attempts, factory_version, usd_signal, the 9 `factory:*` labels.
- [`faq.md`](faq.md) — questions a curious reader would ask. Why a held-out critic? Why not one Claude pass? Why is the target a separate repo? Why systemd timer not cron?
- [`project-history.md`](project-history.md) — narrative timeline of how the project evolved. From the initial plan-init through V1 manifest, substrate UATs, target retro edits, V2 Phase A.

### Pipeline architecture

- [`factory-architecture.md`](factory-architecture.md) — system overview. Module map, role priority, what one tick decides. *(Built out in Phase G Step G4.)*
- [`holdout-principle.md`](holdout-principle.md) — the safety property + how `holdout.py` enforces it structurally + what happens if a coder tries to slip artifacts past it. *(Built out in G4.)*
- [`tick-lifecycle.md`](tick-lifecycle.md) — one tick from timer-fire to lockfile-release. *(Built out in G4.)*
- [`label-vocabulary.md`](label-vocabulary.md) — the 9 `factory:*` labels, source-of-truth in `src/void_furnace/labels.py`. *(Built out in G4.)*
- [`recovery-sweep.md`](recovery-sweep.md) — the 6 cases the sweep handles every tick. *(Built out in G4.)*
- [`factory-profiles.md`](factory-profiles.md) — the named factory configurations (**robust** vs **local-only**), how the `FactoryProfile` is assembled from the harness inputs, and the load-time drift guard. *(Phase FP.)*

### Operations

- [`operator.md`](operator.md) — operator playbook. When to file a seed issue. When to escalate. When to reset target. When to file a retro.
- [`operator-ui.md`](operator-ui.md) — the Streamlit UI walkthrough. *(Built out in Phase G Step G5.)*
- [`developer.md`](developer.md) — local development: setup, running a tick manually, reading transcripts. *(Built out in G5.)*
- [`substrate.md`](substrate.md) — WSL2 / Ubuntu / systemd specifics. PowerShell `wsl -d Ubuntu -u root` invocation pattern. *(Built out in G5.)*
- [`monitoring.md`](monitoring.md) — which signals to watch + how. *(Built out in G5.)*
- [`deploying.md`](deploying.md) — `scripts/deploy.sh` lifecycle, rollback, where logs land. *(Built out in Phase G Step G6.)*
- [`testing.md`](testing.md) — quality-gate hierarchy, substrate tier model. *(Built out in G6.)*
- [`troubleshooting.md`](troubleshooting.md) — common errors + fixes.

### Target product

- [`target-separation.md`](target-separation.md) — why void_furnace and void_furnace_calc are separate repos. The factory-machinery vs. target-product distinction. *(Built out in G6.)*

## Conventions

- All substrate commands are written as PowerShell + `wsl -d Ubuntu -u <user> -- bash ...`. The `sudo`-from-inside-WSL pattern is avoided; see [`../../.claude/rules/substrate-invocation.md`](../../.claude/rules/substrate-invocation.md).
- Every actionable command in this wiki is a complete copy-paste-able line. Bare script names are not presented as imperatives.
- Read-only diagnostics (`journalctl -fu …`, `gh issue list …`) can run from any shell.
- Cross-links use relative paths. External links use absolute URLs.

## See also

- The [master plan](../master_plan.md) is the authoritative architectural reference.
- [`documentation/plans/`](../archive/plans/) holds one plan per build phase; each plan's build steps become GitHub issues via `/repo-sync`.
- [`documentation/investigations/`](../archive/investigations/) holds one-off deep dives that feed plans.
- [`documentation/retrospectives/`](../retrospectives/) holds per-iteration target-product reviews.
- [`postmortems/`](../../postmortems/) holds dated incident and UAT writeups.
