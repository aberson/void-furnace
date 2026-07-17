---
name: vf-check-e2e
description: End-to-end check of void_furnace operator surfaces. Orchestrates vf-check-launcher + vf-check-ui plus cross-surface assertions to verify both Windows-side launcher (:8503) and WSL-side operator UI (:8502) agree with substrate ground truth — same factory state, same open-issue count, same iteration_id. Invoke as "/vf-check-e2e".
user-invocable: true
argument: No arguments required. Optional flags - `--launcher-only` / `--ui-only` to skip a surface; `--no-cross` to skip cross-surface assertions; `--skip-exercises` to capture only static states (faster).
---

# void_furnace End-to-End Operator Surface Check

Runs both `/vf-check-launcher` and `/vf-check-ui` in one pass, then verifies the two
surfaces agree with the substrate's ground truth (gh, systemd, sqlite, factory CLI).
The skill's premise: each operator surface is a *derivative view* of factory state.
A green surface that disagrees with the substrate is a silent-drift bug — exactly the
kind of failure a unified check catches that per-surface checks miss.

## When to use

- After a UI or launcher change to confirm BOTH surfaces still render and that they
  still agree with each other + with substrate.
- Before declaring a Phase done if that phase touched either operator surface.
- When the operator reports "UI and launcher disagree" — this is the diagnostic.
- After Phase 2 ships (launcher write actions) — verifies the action-surface and
  observation-surface stayed consistent.

## Composition

This skill **does not duplicate** capture logic from the upstream skills. It invokes
their `capture.mjs` scripts directly, then adds:

1. A factory-state probe (reused from `/vf-check-ui` Step 1).
2. A cross-surface ground-truth probe (NEW — substrate gh/systemd/CLI queries).
3. Cross-surface assertions comparing the captured PNGs + ground truth.
4. A unified `e2e-report.md` synthesizing both surfaces' findings.

Upstream skills:
- [`vf-check-launcher`](../vf-check-launcher/SKILL.md) — 4 launcher states, single-page Windows UI
- [`vf-check-ui`](../vf-check-ui/SKILL.md) — 3 UI pages (app/Operator/Health), WSL-served Streamlit, factory-state tiers T0-T4

## Prerequisites

- Launcher reachable at `http://127.0.0.1:8503`. See `vf-check-launcher` §Prerequisites for the up-check + start command.
- UI reachable at `http://127.0.0.1:8502`. See `vf-check-ui` §Prerequisites for the up-check + start command.
- `gh` CLI available + authenticated (`gh auth status` returns OK).
- `wsl -d Ubuntu` available (cross-surface probes use factory user via wsl).
- Playwright + Chromium reachable per either upstream skill's install path.

Quick combined up-check:

```powershell
$ui = try { (Invoke-WebRequest http://127.0.0.1:8502 -UseBasicParsing -TimeoutSec 2).StatusCode } catch { "down" }
$launcher = try { (Invoke-WebRequest http://127.0.0.1:8503 -UseBasicParsing -TimeoutSec 2).StatusCode } catch { "down" }
"UI=$ui Launcher=$launcher"
```

Expected: `UI=200 Launcher=200`. If either is `down`, start it per the upstream skill's
instructions before continuing.

## Procedure

### Step 1 - Detect factory state (tier T0-T4)

Probe both surfaces' health + the operator-overrides ledger. **Run as root**, not
factory — operator_overrides.jsonl may not be readable by factory. Surface errors
explicitly (do NOT swallow with `2>/dev/null` — that's how the first validation run
mis-classified T4 as T1 because a permission error was hidden):

```bash
wsl -d Ubuntu -u root -- systemctl is-active void_furnace_ui.service || true
wsl -d Ubuntu -u root -- systemctl is-active void_furnace.timer || true
wsl -d Ubuntu -u root -- bash -c 'tail -3 /var/lib/void_furnace/state/operator_overrides.jsonl 2>&1 || echo "(empty or unreadable)"'
```

Trailing `|| true` on systemctl is required — `is-active` returns non-zero for
`inactive`, which would otherwise cancel parallel tool calls. The `bash -c` wrapper
on the tail keeps the path opaque to host Git Bash (which would otherwise MSYS-mangle
`/var/lib/...` into `C:/Program Files/Git/var/lib/...`).

Map to T0-T4 per the table in `vf-check-ui` §Step 1 — **critical**: if the tail
returns a `paused` row that's more recent than any `resume` row AND timer is active,
that's T4 (state mismatch), and the UI should be showing a yellow warning banner.

If tier is **T0 (UI down)**, do NOT proceed to UI capture — report and stop. Launcher
capture may still run (launcher is independent of UI), but cross-surface assertions
against UI are skipped.

### Step 2 - Ground-truth probe (cross-surface baseline)

Capture substrate ground truth ONCE so both surfaces can be compared against the same
snapshot. Run together — these are read-only.

**Use Windows-side `gh.exe`, not WSL-side `gh`.** The WSL-side `gh` has no auth in
either root's or factory's shell (the token lives in `/etc/void_furnace/secrets.env`
and is only injected via systemd `EnvironmentFile=`, not loaded into login shells).
Windows-side `gh.exe` is operator-authenticated and works for read-only queries.

```powershell
# C1 ground truth — open issue count on target (Windows-side gh.exe)
gh issue list -R aberson/void_furnace_calc --state open --json number | ConvertFrom-Json | Measure-Object | Select-Object -ExpandProperty Count
```

```bash
# C2 ground truth — timer state
wsl -d Ubuntu -u root -- systemctl is-active void_furnace.timer || true

# C3 ground truth (a) — current iteration via factory CLI
wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && uv run void_furnace iteration current 2>&1 || echo "no-iteration"'

# C3 ground truth (b) — max iteration_aggregate via sqlite3 (bash -c wrapper to avoid MSYS path mangling)
wsl -d Ubuntu -u root -- bash -c \
  'sqlite3 /var/lib/void_furnace/state/state.db "SELECT MAX(iteration_id) FROM iteration_aggregates;" 2>&1 || echo "no-aggregates"'
```

```powershell
# C5 ground truth — catalog YAML entry count
(Get-Content c:/Users/abero/dev/void_furnace/operator-launcher/catalog.yaml | Select-String '^- id:').Count
```

Record the five values as the **ground-truth snapshot**:

| Field | Source | Captured value |
|---|---|---|
| open_issue_count | `gh.exe` (Windows) | (record) |
| timer_state | `systemctl is-active` | active / inactive |
| current_iteration_id | `void_furnace iteration current` | (record or "no-iteration") |
| max_iteration_aggregate | `sqlite3 state.db` | (record or "no-aggregates") |
| catalog_yaml_count | YAML count | (record) |

### Step 3 - Capture launcher (unless `--ui-only`)

Delegate to the upstream capture script:

```powershell
node ./.claude/skills/vf-check-launcher/capture.mjs
```

Optional exercises (skip if `--skip-exercises`):

```powershell
node ./.claude/skills/vf-check-launcher/exercises/search-filter.mjs
```

Note the launcher evidence dir from the script's stdout (form: `.ui-check-evidence/<ts>/`).
Filenames: `launcher-default.png`, `launcher-filtered.png`, `launcher-run-args.png`, `launcher-add-form.png`.

### Step 4 - Capture UI (unless `--launcher-only`, skip on tier T0)

Delegate to the upstream capture script:

```bash
node ./.claude/skills/vf-check-ui/capture.mjs
```

Optional exercises (skip if `--skip-exercises`):

```bash
node ./.claude/skills/vf-check-ui/exercises/flow-select.mjs
```

Note the UI evidence dir from the script's stdout (form: `.ui-check-evidence/<ts>/`). The
UI surface section of the report MUST report an `.ui-check-evidence/<ts>/`-style path on its
`**Evidence:**` line — never `(none)`, never blank. If the script did not print a dir (UI
capture skipped, UI down, or capture failed), the UI surface section is STILL rendered (with
status `UI down - capture skipped` in its rows), and its `**Evidence:**` line falls back to
the launcher evidence dir from Step 3 — which always exists and is where the report is
co-located. Both the Launcher-surface and UI-surface sections therefore always report an
evidence dir path.
Note these filenames: `flow.png` (legacy name; captures the landing/`app` page at `/`),
`operator.png` (Submit + Retro tabs), `health.png` (Health + inline iterations + ticks).

### Step 5 - Per-surface review

Apply the upstream skills' review criteria to each captured PNG:

- **Launcher PNGs** → apply `vf-check-launcher` §Review criteria S1-S4
- **UI PNGs** → apply `vf-check-ui` §Tier-specific review criteria for the detected tier

Record per-surface OK / WARN / BROKEN status per capture, with one-line issue
descriptions. Do NOT synthesize a combined report yet — Step 6 adds cross-surface
findings on top.

### Step 6 - Cross-surface assertions (skip if `--no-cross`)

Compare ground truth (Step 2) against what each surface displayed (Steps 3-4). For
each assertion, note PASS / FAIL / SKIP and the evidence.

#### Assertion C1: Landing-page red-flag chip renders cleanly

The 3-page UI does NOT render a Flow-style open-issue list to compare against
`gh issue list` directly. What it does render on the landing/`app` page is a red-flag
chip from `_render_banner` showing `needs-human: N · paused: N · unkillable (24h): N`.

- **UI evidence**: red-flag chip visible on `flow.png` (landing page) with three numeric values
- **Pass**: chip renders with three integer values; no NaN, no error trace, no blank-where-a-number-should-be
- **Fail modes**: chip missing entirely (`_render_banner` crashed); chip shows NaN or
  string error; chip rows entirely absent (red-flag summarizer broken)
- **Skip**: tier T0
- **Note**: the deeper semantic check (which chip count == which gh query?) is its own investigation — the red-flag definitions span open + closed issues across labels and time-windows, and aren't a like-for-like with `gh issue list --state open` alone. Track as a separate defect if values look wrong.

#### Assertion C2: UI Health timer status == ground-truth systemctl

- **Ground truth**: `timer_state` from Step 2 (active / inactive)
- **UI evidence**: Pause/Resume card status on `health.png` ("Running" vs "Paused")
- **Pass**: `active` ↔ "Running" and "Pause factory" button visible; `inactive` ↔ "Paused" and "Resume factory" button visible
- **Fail modes**: state mismatch (D6 bug — the warning banner should already be present if so; if it isn't, that's a separate bug)
- **Skip**: tier T0

#### Assertion C3: UI Health iteration display == ground-truth iteration

- **Ground truth**: `current_iteration_id` or `max_iteration_aggregate` from Step 2
- **UI evidence**: iteration display on `health.png` (and `flow.png` if shown there)
- **Pass**: UI shows the same iteration_id as ground truth
- **Fail modes**: UI shows a stale iteration_id (cached DB read; UI not restarted after deploy)
- **Skip**: tier T0; or ground truth returned "no-iteration" AND UI shows no iteration (both empty — vacuous PASS)

#### Assertion C4: UI Flow factory-state banner consistent with tier

- **Ground truth**: tier from Step 1
- **UI evidence**: presence/shape of pause banner on every captured UI page (`flow.png`, `operator.png`, `health.png`)
- **Pass**: tier T1 → no banner on any page; T2/T3/T4 → banner present on ALL captured
  pages with the tier-specific shape per `vf-check-ui` §Tier-specific review criteria
- **Fail modes**: banner missing on a subset of pages (page-wiring regression); banner shape wrong for the tier
- **Skip**: tier T0

#### Assertion C5: Launcher catalog reachability

- **Ground truth**: catalog entry count from
  `(Get-Content c:/Users/abero/dev/void_furnace/operator-launcher/catalog.yaml | Select-String '^- id:').Count`
- **Launcher evidence**: row count visible on `launcher-default.png` + count chip text
- **Pass**: counts match
- **Fail modes**: launcher row count is 0 (YAML didn't parse); count chip text disagrees with visible rows
- **Skip**: `--launcher-only` was not set AND launcher capture was skipped

#### Assertion C6: Action-surface vs observation-surface contract (post-Phase 2 only)

- **Premise**: after Phase 2 lands, Submit + Retro tabs in UI are hidden; launcher has `submit-issue` + `retro-start` entries.
- **Launcher evidence**: launcher-default.png shows `submit-issue` + `retro-start` entries visible
- **UI evidence**: `operator.png` shows NO Submit form and NO Retro launch form (read-only "ripe for retro" browse + past-retro browse only)
- **Pass**: both conditions hold
- **Fail modes**: UI tabs still wired (Phase 2 incomplete or feature flag flipped); launcher entries missing (Phase 2 partially shipped)
- **Skip**: pre-Phase 2 (today); the assertion is documented here so Phase 2 ships with the e2e check ready

### Step 7 - Synthesize unified e2e-report.md

Write a single report combining both surfaces' findings + cross-surface assertions.
Save to a path the operator can find easily — recommend writing to the launcher's
evidence dir (the one created in Step 3) as `e2e-report.md`, so it's co-located
with the screenshots.

#### Report template

```markdown
# void_furnace E2E Surface Check

**Run:** <ISO timestamp>
**Factory state tier:** T1 (Running) — or T0/T2/T3/T4 per Step 1

## Ground-truth snapshot (Step 2)

| Field | Value |
|---|---|
| Open issues on target | <N> |
| Timer state | active / inactive |
| Current iteration_id | <N> or no-iteration |
| Max iteration_aggregate | <N> |

## Launcher surface (`vf-check-launcher`)

**Evidence:** `<launcher-evidence-dir>`

| State | Status | Issues |
|---|---|---|
| default | OK | <details> |
| filtered | OK | <details> |
| run-args | WARN | <details> |
| add-form | OK | <details> |

## UI surface (`vf-check-ui`)

**Evidence:** `<ui-evidence-dir, or the launcher evidence dir from Step 3 if UI capture was skipped/down>`
**Tier:** T1 (Running)

| Page | Status | Issues |
|---|---|---|
| Flow | OK | <details> |
| Operator | OK | <details> |
| Health | OK | <details> |

## Cross-surface assertions

| ID | Assertion | Status | Evidence |
|---|---|---|---|
| C1 | Landing red-flag chip renders cleanly | PASS | needs-human: 3 · paused: 0 · unkillable (24h): 0 |
| C2 | UI Health timer status == systemctl | PASS | Both active / "Running" |
| C3 | UI iteration display == ground truth | PASS | Both = 2 |
| C4 | UI banner consistent with tier T1 | PASS | No banner on any UI page (expected for T1) |
| C5 | Launcher catalog count matches YAML | PASS | Both = 23 |
| C6 | Action/observation contract (post-Phase 2) | SKIP | Pre-Phase 2 |

## Verdict

<one-line summary: ALL PASS, or N WARN / M FAIL with the operator's next action>
```

Where the unified report should be written:

```powershell
$reportPath = (Resolve-Path "<launcher-evidence-dir>/e2e-report.md").Path
```

The final output MUST print the **absolute** path of `e2e-report.md` — resolve the
relative `.ui-check-evidence/<ts>/` evidence dir to its full filesystem path (e.g.
`C:\Users\abero\dev\void_furnace\operator-launcher\.ui-check-evidence\<ts>\e2e-report.md`)
and state that absolute path on the last line so the operator can open it directly.

---

## Plan history

- 2026-05-26: Created as Phase 1 of the V2 self-improving-factory plan (since folded into [`master_plan.md`](../../../documentation/master_plan.md)). Orchestrates `vf-check-launcher` + `vf-check-ui` and adds cross-surface assertions that catch UI-vs-launcher drift the per-surface skills miss. Assertion C6 stubbed for post-Phase 2 (launcher write actions); will activate once Phase 2 ships.
