# Iteration Report

## What This Feature Does

Adds a `void_furnace iteration report` subcommand that generates a human-readable
Markdown summary of a single factory run (iteration). The report has a summary
table above the fold and per-issue detail sections below it, following the same
three-section shape as `src/void_furnace/benchmark/report.py`. Each issue section
shows the full triage → coder → validator → merge/reject timeline with verdict
snippets, PR diff stats, retry count, cost, and terse GitHub links. A `--list` flag
prints a selection table of all iterations so the operator can pick which one to
report on by ID.

**Why:** The Flow page shows live state but nothing persists after an iteration ends.
The operator has no quick way to review what happened across all issues in a run —
what succeeded, what escalated, why the validator kept failing — without digging into
`gh`, `state.db`, or raw transcripts separately.

## Existing Context

- **CLI** (`src/void_furnace/main.py`): `argparse` tree; subcommands registered via
  `.add_parser()` + `.set_defaults(func=...)`. An `iteration` sub-parser already
  exists with `start / end / list / aggregate / score`. The new `report` sub-command
  goes in the same group.
- **`forensics.py`**: per-issue diagnostic command. Has private helpers
  `_fetch_prs_for_issue`, `_fetch_pr_diff`, `_count_diff_lines`, `_cost_for_issue`
  that perform the same gh calls + cost math needed here. These will be re-implemented
  (not imported) in the new module to avoid coupling two unrelated commands.
- **`benchmark/report.py`**: the canonical in-codebase render pattern. Pure
  `render(data) -> str` function; CLI handler does all I/O and calls `render()`.
  `iteration_report.py` follows this pattern exactly.
- **`state.py`**: key query methods — `iteration_get(id)`, `iteration_list()`,
  `list_label_transitions(issue_number)`, `list_escalation_reasons(issue_number)`.
  All confirmed present.
- **`cost.py`** + `cost_ledger.jsonl`: JSONL rows keyed by `iteration_id`, `run_id`,
  `role`, `provider`, `model_id`, `usd_signal`. `CostLedger` not used directly;
  the report reads the JSONL file directly (same as `forensics._cost_for_issue`).

## Scope

**In:**
- `void_furnace iteration report [--id N] [--list]`
- Per-issue sections: full label-transition timeline, verdict snippets (120 char
  truncation), PR diff stats, retry count, escalation reason, per-role cost
- Summary table: iteration metadata + aggregate outcomes
- `--list` flag: human-readable selection table (not the existing `iteration list`
  JSON output)
- Launcher buttons: "Iteration report (latest)" and "Iteration report (list)"
- Output: `iteration-report-<id>.md` written to cwd; path printed to stdout

**Out:**
- JSON sidecar (data already in SQLite; no consumer needs a file today)
- `--stdout` content-to-stdout (print path only; operator opens the file)
- Streamlit UI page (follow-on if the file proves useful)
- Transcript excerpts from `/var/lib/void_furnace/runs/` (adds substrate
  dependency; verdict snippets from `state.db` are sufficient)

## Impact Analysis

| File | Change Type | Reason | Verified |
|------|-------------|--------|----------|
| `src/void_furnace/main.py` | extend | add `iteration report` sub-command + argparse wiring | grep `add_parser` — confirmed `iteration` sub-parser exists at line 843 |
| `src/void_furnace/iteration_report.py` | create | new render + assemble module | new file |
| `tests/test_iteration_report.py` | create | unit tests for assemble + render | new file |
| `operator-launcher/catalog.yaml` | extend | two new launcher buttons | confirmed pattern at line 951 |
| `src/void_furnace/forensics.py` | none | helpers re-implemented in new module; no change to forensics | `_fetch_prs_for_issue` line 259, `_count_diff_lines` line 336 confirmed private; no callers outside forensics |

No shared constants or function signatures are changed.

## New Components

**`src/void_furnace/iteration_report.py`**

Three public functions:

- `assemble(state, cost_ledger_path, iteration_id, repo) -> dict` — queries
  `state.db` + `cost_ledger.jsonl` + live `gh` calls; returns a structured dict
  with iteration metadata and a list of per-issue records. Gh calls are
  best-effort; failures are recorded as `"unavailable"` strings rather than
  raising so the report degrades gracefully when offline.

  Return dict schema (contract between Step 1 and Step 2):
  ```python
  {
    "iteration_id": int,
    "started_at": str,          # ISO 8601
    "ended_at": str | None,     # None if still open
    "harness_version_id": str | None,
    "seed_issues": list[int],
    "is_open": bool,
    "issues": [                 # one entry per seed issue
      {
        "number": int,
        "title": str,           # from gh; "unavailable" if gh failed
        "outcome": str,         # final label: "merged"/"needs-human"/"rejected"/"in-progress"
        "pr_number": int | None,
        "diff_insertions": int,
        "diff_deletions": int,
        "diff_files": int,
        "retries": int,         # fix_attempts count
        "cost_usd": float,
        "provider": str,        # provider of last coder run; "unavailable" if unknown
        "model_id": str,
        "escalation_reason": str | None,
        "transitions": [        # from list_label_transitions, oldest-first
          {"op": str, "label": str, "role": str | None, "transitioned_at": str}
        ],
        "triage_verdict": str | None,      # first 120 chars of triage reasoning
        # validator_verdicts removed (#221): validator verdicts live in
        # PR-comment markers, never persisted to SQLite — no such report section.
      }
    ],
    "totals": {
      "merged": int, "escalated": int, "rejected": int,
      "total_usd": float, "total_retries": int,
    }
  }
  ```

- `render(data: dict) -> str` — pure function; takes the assembled dict and
  returns a Markdown string. No I/O. Follows `benchmark/report.py`'s pattern.

- `list_iterations_summary(state) -> str` — renders the `--list` selection table
  from `state.iteration_list()`; pure function.

**`tests/test_iteration_report.py`**

Unit tests covering:
- `assemble()` with a mock `State` + a temp `cost_ledger.jsonl` — asserts correct
  per-issue structure, cost aggregation, and graceful gh-unavailable path
- `render()` with a minimal assembled dict — asserts summary table present, each
  seed issue has a section, verdict snippets truncated at 120 chars, GitHub links
  formed correctly
- `list_iterations_summary()` — asserts table rows match iteration_list output

## Design Decisions

**Anchor to seed_issues, not iteration time window.** Triage-judge sweeps and
fix-pr retries can land label transitions after an iteration's formal `ended_at`.
Anchoring to `iteration.seed_issues` and pulling all `list_label_transitions` rows
for those issue numbers captures the complete story regardless of timing.
Trade-off: if the same issue number appears in two iterations (possible after a
target reset that reuses issue numbers), both iterations' transitions show up. A
header note warns when this is detected; it is rare enough not to warrant a more
complex solution.

**Re-implement the four forensics helpers rather than importing them.** The helpers
are private (`_` prefix), belong to `forensics.py`'s internal contract, and are
small enough (20–40 lines each) that duplication is safer than creating a hidden
coupling between two unrelated commands. If a third consumer appears, extract to a
shared `gh_queries.py` then.

**`--list` is a flag on `iteration report`, not a new sub-command.** Consistent
with argparse flags for mode-switching on the same logical command. The existing
`void_furnace iteration list` (JSON output) is unchanged.

**Default selection: most recently started iteration (open or ended).** If open,
the report header carries a visible warning banner. The `--list` flag lets the
operator discover all iteration IDs easily. No `--all` flag for now — the file
per-iteration model means operators accumulate reports by running the command
multiple times if they want a history.

**Output file in cwd.** Operators typically run CLI commands from the project root
or a convenient directory. Writing to cwd + printing the path matches the benchmark
report's convention and lets the operator open it immediately.

## Build Steps

<!-- autofix-applied: 2026-06-07 -->
### Step 1: Assemble + render module

- **Status:** DONE (2026-06-07)
- **Problem:** Create `src/void_furnace/iteration_report.py` with `assemble()`,
  `render()`, and `list_iterations_summary()`. The module queries `state.db` via
  existing `State` methods, reads `cost_ledger.jsonl`, and makes live `gh` calls
  for PR diff stats. `render()` is a pure function producing Markdown in the
  summary-table + per-issue-sections shape. Tests cover happy path, gh-unavailable
  degradation, and verdict truncation.
- **Type:** code
- **Issue:** #208
- **Flags:** --reviewers code
- **Produces:** `src/void_furnace/iteration_report.py`, `tests/test_iteration_report.py`
- **Done when:** `uv run pytest tests/test_iteration_report.py -q` passes; `uv run mypy src` clean
- **Depends on:** none

<!-- autofix-applied: 2026-06-07 -->
### Step 2: CLI wiring

- **Status:** DONE (2026-06-07)
- **Problem:** Add `iteration report [--id N] [--list]` sub-command to
  `src/void_furnace/main.py`. Handler calls `Config.from_env()` for `db_path`,
  `cost_ledger_path`, and `target_repo` (same pattern as all existing iteration
  subcommands). Resolves iteration ID (default = most recent), calls `assemble()` +
  `render()` or `list_iterations_summary()`, writes `iteration-report-<id>.md` to
  cwd, prints the path. CLI integration test goes in `tests/test_main.py` (existing
  file); unit tests for assemble/render edge cases go in `tests/test_iteration_report.py`.
- **Type:** code
- **Issue:** #209
- **Flags:** --reviewers code
- **Produces:** updated `src/void_furnace/main.py`, integration test added to `tests/test_main.py`
- **Done when:** `uv run void_furnace iteration report --list` exits 0 and prints a table;
  `uv run void_furnace iteration report --id N` writes a file; tests pass
- **Depends on:** Step 1

<!-- autofix-applied: 2026-06-07 -->
### Step 3: Launcher buttons

- **Status:** DONE (2026-06-07)
- **Problem:** Add two entries to `operator-launcher/catalog.yaml` under a new
  `category: Iteration report` group: "Iteration report (latest)" runs
  `void_furnace iteration report` via `wsl -d Ubuntu -u factory -- bash -lc`
  and prints the path; "Iteration report (select)" runs `--list` so the
  operator can pick an ID and re-run with `--id N`.
- **Type:** code
- **Issue:** #210
- **Flags:** --reviewers code
- **Produces:** updated `operator-launcher/catalog.yaml`
- **Done when:** launcher tests pass; buttons appear in the UI after reload
- **Depends on:** Step 2

## Risks and Open Questions

| Item | Risk | Mitigation |
|------|------|-----------|
| gh rate limit during report generation | Report stalls if making many `gh pr diff` calls for large iterations | Best-effort pattern already in forensics.py; cap at 20 PRs per report and note truncation |
| Substrate-only `state.db` | `uv run void_furnace iteration report` on Windows has no real iteration data | Tests use temp DBs; the command itself is substrate-only in practice — document in Step 3 launcher description |
| Issue-number reuse across resets | Two iterations sharing a seed issue number produces a mixed timeline | Detected at assemble-time; header banner warns operator |

## Testing Strategy

- **Unit tests** (`tests/test_iteration_report.py`): mock `State` via `sqlite3` temp DB;
  write a minimal `cost_ledger.jsonl` fixture; mock `subprocess.run` for gh calls.
  Assert structure, not exact rendered text (brittle). Assert that `gh` failure
  produces `"unavailable"` rather than raising.
- **Integration test** (`tests/test_main.py` or `tests/test_iteration_report.py`):
  create a real temp `state.db`, insert one iteration row + two label-transition rows,
  invoke `main()` via `subprocess` or argparse parser, assert exit 0 and file written.
- **Existing tests**: `uv run pytest -q` full suite must stay green; no existing tests
  touch `main.py`'s `iteration` subparser in ways that would conflict.
- **Not sufficient alone**: the command makes live `gh` calls; correctness of link
  URLs and diff stats is only verifiable on the substrate with a real iteration.
  Step 3's launcher button is the end-to-end smoke gate.
