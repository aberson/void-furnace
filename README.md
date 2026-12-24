# void-furnace

void-furnace is an autonomous coding pipeline, a "dark factory", for engineers interested in unattended AI software development: a person files a GitHub issue on a separate target repository, and AI agents triage it, write the change, review it and merge it, with no human typing code in the loop.

```
                  ┌─────── one tick (every 10 minutes) ──────────┐
                  │                                              │
person files   ──►│ triaging ──► accepted ──► in-progress        │
issue             │      │                       │               │
                  │      │                       ▼               │
                  │      │            ┌─── coder writes diff     │
                  │      │            │                          │
                  │      │            ▼                          │
                  │      │    ┌─── holdout barrier ─────┐        │
                  │      │    │  (critic sees diff +    │        │
                  │      │    │   issue + tests +       │        │
                  │      │    │   governance only)      │        │
                  │      │    └─────────────────────────┘        │
                  │      │                       │               │
                  │      │                       ▼               │
                  │      │            critic verdict on PR       │
                  │      │                       │               │
                  │      ▼                       ▼               │
                  │ rejected                 approved ──► auto-merge
                  │ (terminal)               needs-fix ──► back to in-progress
                  │                          needs-human (escalation)
                  └──────────────────────────────────────────────┘
```

*One tick of the loop. It runs every 10 minutes; the critic judges the diff, the issue, the test output and the target's rules, and never sees what the coder said about its own work.*

**A recorded run:** in a five-tick session on 2026-05-15 the factory merged one pull request on the target calculator, accepted two new issues at triage, and handed one of them to a human after the coder twice produced no change, for $0.088 of metered usage ([write-up](postmortems/2026-05-15-phase-1.7-substrate-uat.md)). The target product it builds is public: [void-furnace-calc](https://github.com/aberson/void-furnace-calc).

> **Why does this exist?** One big prompt to one model would build a calculator faster. The calculator is only a benchmark; the loop around it is the product. See [why void-furnace](documentation/wiki/why-void-furnace.md).

## Install and run

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/). To install and run the tests (see Status: some fail on this public copy):

```text
git clone https://github.com/aberson/void-furnace
cd void-furnace
uv sync
uv run pytest -q
```

Running the factory itself needs a Linux host with systemd, a Claude subscription token and a GitHub token scoped to the target repository; the [runbook](documentation/runbook.md) covers setup.

## Status

**Works today:**

- The full loop on Claude: triage, coding, the held-out critic, auto-merge, a bounded fix loop that hands stuck issues to a human, a recovery sweep after crashes, and a pause switch.
- A local web dashboard for watching the factory, and per-run reports.

**Not finished:**

- A version that runs entirely on local open-weight models (served by llama.cpp) is built and has run end to end, but it is not the default: its coder does not yet reliably produce mergeable changes.
- A gate that predicts whether the coder can handle an issue is built but switched off by default, and the long measurement runs that would prove these changes are still to do.
- The automated checks do not pass on this public copy. Lint, format and type checks pass, but the tests that build real role prompts fail, because the public snapshot ships placeholder prompts in place of the real ones ([PROMPTS.md](PROMPTS.md)). The one CI run on this repository's `master` failed.

**About this public repository.** void-furnace is developed in a private repository. This repo is a curated snapshot of it with a single commit, so the day-to-day history and the factory's own pull requests are not visible here. The dated build log is in [documentation/build-history.md](documentation/build-history.md).

## Two repos

void_furnace operates on a **separate target repo** — the factory never touches its own code in the same iteration that touches the target's code, and the target repo never sees the factory's machinery. The separation is structural: different repos, different CI, different deploy lifecycle, different review surface.

| Repo | Purpose | Visibility |
|---|---|---|
| [`aberson/void-furnace`](https://github.com/aberson/void-furnace) (this repo) | Factory machinery: orchestrator, workflows, prompts, scripts, tests | Public (one-commit snapshot of the private development repo) |
| [`aberson/void-furnace-calc`](https://github.com/aberson/void-furnace-calc) | Target product: Python calculator (lib + CLI + Streamlit UI) | Public (one-commit snapshot) |

The target's three governance docs (`MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md`) are read-only from the factory side. The factory authenticates against the target via a fine-grained PAT scoped to that one repo. See [target separation](documentation/wiki/target-separation.md) for the full no-cross-touch model.

The protected-files allowlist enforces the no-cross-touch boundary at PR level: any coder PR that modifies the governance docs, the target's CI workflow, `ui-smoke.sh`, or the target's `pyproject.toml` is auto-rejected before the critic ever sees it. Only a person can change those files, by hand, with no factory involvement.

## What makes this different

The critic's prompt is constructed from the issue body, the unified diff, the test output, and the target repo's three governance docs — and nothing else. The coder's narration, PR description, planner notes, and tool transcript are structurally excluded. It is not possible for coder rhetoric to influence critic verdict, because the prompt-template function signature cannot accept those inputs. An AST regression guard locks the signature shape forever.

- **Holdout principle** — the critic never sees coder artifacts. Enforced by prompt-template construction with a function signature that literally cannot accept those inputs, plus `tests/test_holdout.py::test_signature_excludes_coder_artifacts` asserting the absence.
- **Three-doc constitution** — `MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md` in the target repo govern what the factory may build, how it operates, and what gates it runs verbatim. Precedence is MISSION > FACTORY_RULES > CLAUDE.
- **Protected files allowlist** — coder PRs are auto-rejected if they touch governance docs, CI config, `ui-smoke.sh`, or `pyproject.toml` deps in the target repo.
- **Recovery sweep** — every tick reconciles 6 enumerated inconsistency cases (stranded in-progress issue, unverdicted PR, exhausted fix budget, stale lock, role-attempt-cap exhaustion, stale needs-fix).
- **Runs on Claude today; open models are a future update (TBD)** — the live factory (`harness/CURRENT` = `v1`) runs its planner, coder, and critic on **Claude Sonnet 4.6** via **subscription OAuth** (`CLAUDE_CODE_OAUTH_TOKEN`, not a paid API key). This is the current, proven configuration — the factory's merged-PR track record was produced on v1. A future harness version (`v5` or later) will run the same loop on an **open-weight/local-model pipeline** (models served locally by llama.cpp — no paid API key and no subscription). That open runtime is built and has run end-to-end on the substrate with zero OAuth, but it is **not yet the default**: its coder quality is still being validated, so the live loop stays on Claude/v1 until the open pipeline is proven to ship clean, mergeable PRs.

## The autonomous coding loop

Each tick fires every 10 minutes and either advances one issue's state or runs a recovery sweep. The 9 `factory:*` labels are the state machine; the holdout barrier is the load-bearing safety property between coder and critic.

The diagram at the top of this page shows one tick.

The fix loop is bounded: after 2 fix attempts on the same PR, the orchestrator escalates the issue to `factory:needs-human` so the operator can decide. Recovery sweep catches mid-tick crashes; the kill switch (`factory:paused`) lets the operator stop work on any issue without killing the timer.

## Why a held-out critic

The point of the critic is to answer "is this change good?" — not "did the coder make a convincing case?". Separating those two questions means the critic's verdict is grounded in the diff, the test output, and the target's governance — not in coder narration. The wall:

```
 ┌─────────── critic subprocess receives ──────────┐ ┌─── critic NEVER sees ───┐
 │  issue body                                     │ │  PR description         │
 │  unified diff (gh pr diff)                      │ │  PR title               │
 │  pytest stdout/stderr                           │ │  commit message body    │
 │  ui-smoke stdout/stderr                         │ │  planner plan/notes     │
 │  gh pr checks                                   │ │  coder tool transcript  │
 │  CLAUDE.md gate list (verbatim)                 │ │  coder "summary of work"│
 │  FACTORY_RULES.md gate list (verbatim)          │ │                         │
 └─────────────────────────────────────────────────┘ └─────────────────────────┘
                       ▲                                            ▲
                       │              enforced by                   │
                       └──── prompt-template function signature ────┘
                              (compiler-checked + unit-tested)
```

`src/void_furnace/holdout.py` exposes the critic-prompt builder with a function signature that takes only the left-side inputs. Adding a right-side input would require changing the signature, which the AST guard test fails on. Future contributors cannot accidentally relax it.

The factory has two other AST-enforced invariants in the same shape: the 9 `factory:*` labels are defined exclusively in `src/void_furnace/labels.py` (so no inline label literal can drift); and the `src/void_furnace_ui/services/` modules are forbidden from importing `streamlit` (so the UI render layer cannot reach down past the service layer). The pattern is "make the dangerous thing impossible, then assert that impossibility in CI." Documentation is not a control; signatures and grammars are.

## Built with

Software the factory depends on. Thanks to the maintainers of each.

- [uv](https://github.com/astral-sh/uv) — Python package manager and runtime.
- [Claude Code CLI](https://docs.anthropic.com/en/docs/agents-and-tools/claude-code) + Claude Sonnet 4.6 — the LLM subprocess that plans, writes, and reviews.
- [Streamlit](https://streamlit.io/) — both the operator UI and the target product UI.
- [pytest](https://docs.pytest.org/) — test gate.
- [ruff](https://docs.astral.sh/ruff/) — lint + format gate.
- [mypy](https://mypy-lang.org/) — strict type gate.
- [GitHub Actions](https://docs.github.com/en/actions) — CI.
- [systemd](https://systemd.io/) — substrate timing on Ubuntu.
- [Ubuntu 24.04 LTS](https://ubuntu.com/) — substrate OS.
- [WSL2](https://learn.microsoft.com/windows/wsl/) — runs the Ubuntu substrate under Windows.

---

<details>
<summary><b>Stack</b></summary>

| Layer | Tool |
|---|---|
| Language | Python 3.12 |
| Package manager | uv |
| LLM | Claude Sonnet 4.6 via Claude Code CLI (live today — `harness/CURRENT` = v1). An open-weight/local-model pipeline via llama.cpp is a planned future update (harness `v5`+, TBD) |
| Auth | `CLAUDE_CODE_OAUTH_TOKEN` — subscription OAuth, not a paid API key (live today). The future open-model pipeline needs no API key and no subscription |
| State | SQLite (mutable) + JSONL (telemetry) |
| Runtime | systemd timer + service on Ubuntu 24.04 LTS |
| Host | WSL2 (Ubuntu 24.04 LTS under Windows 11) |
| Target product UI | Streamlit on port 8501 |
| Factory operator UI | Streamlit on port 8502 (`void_furnace_ui.service`, optional `--extra ui`) |

Full table with rationale: [master_plan.md § Stack](documentation/master_plan.md#stack).

</details>

<details>
<summary><b>Setup</b></summary>

```text
git clone https://github.com/aberson/void-furnace
cd void-furnace
uv sync
uv sync --extra ui   # optional — installs the operator UI deps
```

The factory expects `/etc/void_furnace/secrets.env` on the substrate (mode 0600) with `CLAUDE_CODE_OAUTH_TOKEN` and a GitHub fine-grained PAT. The full procedure (substrate provisioning, systemd-unit install, secret seeding, deploy lifecycle) lives in [documentation/runbook.md](documentation/runbook.md). Do not read or print secret values — see [SECURITY.md](SECURITY.md) for the rationale.

</details>

<details>
<summary><b>Operator UI</b></summary>

The Streamlit operator UI runs on the substrate at `http://127.0.0.1:8502`, served by `void_furnace_ui.service`. Three pages, each a separate `st.Page` route.

| Page (URL) | Shows |
|---|---|
| Flow (`/`) | Per-issue stage view of the 9 `factory:*` labels, current PR (if any), and transcript tail of the active role. List + inline detail expander. |
| Operator (`/Operator`) | Retro launchpad — ripe-for-retro merged PRs + past retrospectives. Read-only; issues are filed via the operator-launcher's `submit-issue-target` catalog entry on `:8503`. |
| Health (`/Health`) | Status banner, factory timer + heartbeat color, cost, last 10 ticks, per-iteration aggregate table (inline-expandable for HI breakdown), Pause/Resume break-glass card. |

The UI is **read-mostly**. The canonical write surface for issue submission and retro launching is the **operator-launcher** Streamlit app on `:8503` (24+ catalog entries; see `operator-launcher/run-launcher.ps1`). The UI Retro tab continues to list ripe-for-retro PRs and past retros, but no longer shows copy-paste launch hints — operators use the launcher's `retro-start` entry instead.

</details>

<details>
<summary><b>Usage</b></summary>

The five commands below are the **CI gate sequence** — `.github/workflows/ci.yml` runs them verbatim on every PR and push to `master`. Run them locally before pushing:

```text
uv sync                           # resolve + install into .venv
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy src                   # strict mode on src/ only
```

</details>

<details>
<summary><b>Project layout</b></summary>

```
src/void_furnace/         orchestrator, coder, critic, triage, state, recovery, holdout, labels
src/void_furnace_ui/      Streamlit operator UI: app.py + 5 pages + 8 service modules
tests/                    pytest suite (AST guards on holdout + labels)
scripts/                  deploy.sh, install-systemd.sh, reset-target.sh, _dashboard.sh
systemd/                  void_furnace.service + .timer + void_furnace_ui.service unit files
documentation/            master plan, feature plans, runbook, findings
documentation/wiki/       in-tree docs (the directory; not the GitHub-wiki feature)
documentation/retrospectives/   per-iteration target-product reviews
documentation/appendix/   plan-companion reference material
postmortems/              dated incident and test-run write-ups
seed-issues/              starter task templates the factory consumes
```

</details>

---

- Architecture: [documentation/master_plan.md](documentation/master_plan.md)
- Wiki: [documentation/wiki/](documentation/wiki/)
- Build history: [documentation/build-history.md](documentation/build-history.md)
- License: [MIT](LICENSE)
