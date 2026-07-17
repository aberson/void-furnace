---
name: vf-check-ui
description: Screenshot every void_furnace operator UI page using Playwright and review each for visual issues, errors, missing widgets, or stale state. Detects whether the factory is running or paused and adapts review criteria to the Phase B break-glass surfaces. Invoke as "/vf-check-ui".
user-invocable: true
argument: No arguments required. Optional flags - `--pages <comma-separated>` to capture a subset (e.g. `--pages flow,health`); `--exercise <name>` to run an interactive exercise script from `exercises/` (e.g. `--exercise flow-select`).
---

# void_furnace UI Check

Screenshots every operator UI page using Playwright headless Chromium, then reviews each
screenshot for visual issues, errors, missing widgets, or stale data. Adapts review
criteria based on detected factory state (running / paused / mismatch).

Modeled on a lightweight capture-and-review skill pattern (capture screenshots, then review the result) — not a heavyweight UI-review-loop wrapper.

## When to use

- After deploying a UI change to verify the page server picked it up
- When the user reports UI issues and you need to see what they see (analogous to the M2 substrate UAT failure on 2026-05-25 that surfaced a row-selection bug)
- Verifying Phase B operator surfaces (pause banner, operator-overrides expander, pause/resume card) render correctly
- Quick visual smoke test before declaring a UI step done

## Prerequisites

- `void_furnace_ui.service` running on `127.0.0.1:8502` (or the URL you pass).
  Quick verify: `wsl -d Ubuntu -u root -- systemctl is-active void_furnace_ui.service` should return `active`.
- Playwright + Chromium installed somewhere reachable. The capture script defaults to
  a sibling project's `node_modules/` (if one is present) to avoid a per-skill install.
  If that path doesn't exist, install per-skill: `cd .claude/skills/vf-check-ui && npm install`.

## Procedure

### Step 1 - Detect factory state

Before capturing, probe the substrate to determine what Phase B state the banner
should reflect. This determines which review tier to apply.

```bash
# UI service alive?
wsl -d Ubuntu -u root -- systemctl is-active void_furnace_ui.service

# Timer state (the boolean is_factory_paused reads via sudo)
wsl -d Ubuntu -u root -- systemctl is-active void_furnace.timer

# Ledger state (the "why" the banner reads)
wsl -d Ubuntu -u factory -- tail -3 /var/lib/void_furnace/state/operator_overrides.jsonl 2>/dev/null
```

Map the results to a review tier:

| Tier | Conditions | Description |
|------|-----------|-------------|
| **T0: UI down** | `systemctl is-active void_furnace_ui.service` returns inactive/failed | Page server is not running; do NOT attempt capture. Report and stop. |
| **T1: Running** | UI up + timer `active` + no recent pause row in ledger | Factory is running normally. No banner expected on any page. |
| **T2: Paused** | UI up + timer `inactive` + most-recent ledger row is `action=pause` | Pause banner expected on ALL 3 pages with operator+ts+reason. |
| **T3: Paused (CLI)** | UI up + timer `inactive` + no ledger row (operator paused via shell, not UI) | Banner expected with "no JSONL record - paused via CLI" wording. |
| **T4: State mismatch (D6)** | UI up + timer `active` + ledger's latest is `action=pause` (more recent than any resume) | Banner expected with the mismatch-warning shape per plan §D6. |

If T0, paste the journalctl tail (`wsl -d Ubuntu -u root -- journalctl -fu void_furnace_ui.service --no-pager -n 30`) and stop.

### Step 2 - Capture screenshots

```bash
node ./.claude/skills/vf-check-ui/capture.mjs
```

Capture a subset:

```bash
node ./.claude/skills/vf-check-ui/capture.mjs --pages flow,health
```

Screenshots land in `.ui-check-evidence/<timestamp>/` (gitignored). Filenames:
`flow.png`, `operator.png`, `health.png`.

The script:
- Loads `http://127.0.0.1:8502/` then navigates via sidebar nav clicks (Streamlit's hash-route URLs are unreliable via direct goto).
- Waits for each page to settle (autorefresh kicks in at 5-15s on Flow/Health; capture happens BEFORE the first autorefresh).
- Captures fullPage screenshots at 1920x1080.

### Step 3 - Review each screenshot

Read each PNG via the Read tool. Apply the tier-specific review criteria below.

### Step 4 - Report

Output:

```text
**Factory state:** T1 (Running) - timer active, no recent pause row
**UI HEAD:** d2aa3fa (matches master? yes)

| Page | Status | Issues |
|------|--------|--------|
| Flow (`flow.png`) | OK | Title `Flow`, open-issue dataframe + selectbox, no banner |
| Operator (`operator.png`) | OK | Submit + Retro tabs render, no banner |
| Health (`health.png`) | OK | Pause/Resume card visible, `Running` status, button shape correct |
```

Flag any page with issues as `WARN` or `BROKEN` with a description.

### Step 5 - (Optional) Run an exercise

Exercises in `exercises/` drive interactive flows beyond static capture. Run with:

```bash
node ./.claude/skills/vf-check-ui/exercises/flow-select.mjs
```

Available exercises:

- **`flow-select.mjs`** - Click the first row on Flow, wait for detail expander to render, screenshot before+after. Surfaces the row-selection bug that broke M2 phase 1.
- **`health-pause.mjs`** - On Health, type a reason and click `Pause factory`, screenshot the result. Does NOT click `Resume` automatically - operator must un-pause via UI or shell after the test.

Each exercise:
- Outputs intermediate screenshots to `.ui-check-evidence/<timestamp>/exercise-<name>/`.
- Logs every action to stdout (clicked element, waited for, screenshot taken).
- Exits non-zero on a fundamental failure (selector not found, page never loaded).

Exercises are written to be safe for repeated runs against the live UI - they do NOT escalate real issues or trigger destructive operations without explicit prompts inline.

---

## Tier-specific review criteria

### T1: Running (factory normal)

The expected steady state. Page-level autorefresh ticking; no operator action surfaces should look unusual.

Captured pages map to the 3-page layout shipped at master `cee58f3` (page bodies)
and `4ed407f` (sidebar labels via `st.navigation`):

| File | URL | Sidebar label | Surface |
|------|-----|---------------|---------|
| `flow.png` | `/` | **Flow** | Flow (open-issue stage view + transcript tail) |
| `operator.png` | `/Operator` | **Operator** | Operator (Submit + Retro tabs) |
| `health.png` | `/Health` | **Health** | Health (tick scheduler + iterations + ticks + cost, all inline) |

| Page | Expected | Failure indicators |
|------|----------|-------------------|
| **Flow (`/`)** | Page title `Flow`, caption `N open issue(s)`, dataframe with columns `# / Title / Stage / Group / Active role / fix_attempts / Age / Status / Last tick`, "Open issue detail:" selectbox below. No pause banner. | Sidebar label reads `app` instead of `Flow` (= `st.navigation()` registration was reverted, or UI process is stale and serving pre-`4ed407f` code); page body shows the OLD cheat-sheet ("What you can do here: Submit / Flow / Retro / Health") instead of the dataframe (= UI process is stale, see "Common issues" -> "Sidebar new but body old"); blank page; Streamlit error trace; pause banner present (would indicate stale ledger or test pollution). |
| **Operator (`/Operator`)** | Templates sidebar + "Submit a new issue" tab (Title + Body Markdown + Labels with `factory:triaging` pre-selected + Advanced + Submit button) + "Retro launchpad" tab (ripe-for-retro browse + past-retro browse). No pause banner. | Pause banner present; either tab crashes; Submit form fields missing; Retro tab shows no entries when merged PRs exist. |
| **Health (`/Health`)** | "Factory timer" status (Running / Paused) + Cost section (usd_signal/usd_legacy with iteration_id labels) + Last 10 ticks table + Iterations table (inline, not a separate page anymore) + "Operator actions" section with Pause/Resume card. No pause banner. | Pause/Resume card missing; status shows `Paused` when timer is actually active (is_factory_paused mismatch); Iterations table empty when aggregates exist; pause banner present at top. |

**Key T1 checks:**
- Sidebar reads `Flow / Operator / Health` (NOT `app / Operator / Health` — that's pre-`4ed407f` and means the UI process is stale).
- Pause banner is absent from ALL 3 pages.
- Health's Pause/Resume card shows the `Pause factory` button (NOT the `Resume factory` button).
- Flow page body is the dataframe + selectbox, NOT a cheat-sheet bullet list.

### T2: Paused (via UI)

Operator clicked `Pause factory` from the UI. Banner is the load-bearing affordance now.

| Page | Expected | Failure indicators |
|------|----------|-------------------|
| **All 3 pages (Flow/Operator/Health)** | Red `st.error` banner at TOP of page: `⏸️ **Factory paused** by ``operator`` at <ts>. Reason: <reason>` | Banner missing on any page; banner shows wrong operator / ts / reason. |
| **Health** | Status now `Paused` + `Resume factory` button (NOT `Pause factory`). Status mismatch between banner and card is a bug. | Card still shows `Pause factory` (is_factory_paused returns wrong value); card status disagrees with banner. |
| **Flow / Operator** | Banner present; rest of page normal. Banner appears BEFORE the Flow title (or Operator tabs). | Banner missing on a sub-page (= banner not wired on that page); double banner. |

**Key T2 checks:**
- ALL 3 pages have the banner (this is the AST-guarded contract from `test_pages_lockdown.py::test_pause_banner_wired_on_all_pages`).
- Health card and banner agree on the boolean.

### T3: Paused (via CLI)

Operator paused via `wsl -u root -- systemctl disable --now void_furnace.timer` from a shell. The banner has no JSONL row to read from, so it renders the fallback shape.

| Page | Expected | Failure indicators |
|------|----------|-------------------|
| **All 3 pages (Flow/Operator/Health)** | Red banner: `⏸️ **Factory paused** (no JSONL record found - paused via CLI). Resume via the Health page.` | Banner missing; banner crashes; banner shows the normal `by <operator>` shape (would mean `latest_pause()` is returning stale data). |

### T4: State mismatch (D6)

Operator paused via UI then later resumed via shell. `is_factory_paused()` returns False (timer active) but JSONL's latest is a pause row.

| Page | Expected | Failure indicators |
|------|----------|-------------------|
| **All 3 pages (Flow/Operator/Health)** | Yellow `st.warning` banner: `⚠️ Pause state mismatch - JSONL says paused but systemctl says active. Last pause: <reason> (<ts>)` | Banner missing; renders the normal `Running` (no banner) shape; renders the `Paused` red banner when timer is actually active. |

---

## Common issues across all tiers

| Issue | Symptom | Likely cause |
|-------|---------|-------------|
| Page renders blank / Streamlit error trace | Capture shows error stack with `void_furnace_ui` import failures | UI service restarted but `uv sync --extra ui` not run; streamlit module missing in venv. |
| **Stale UI process (in-memory code lags disk)** | Substrate `git rev-parse HEAD` matches master AND `head app.py` on substrate shows the new code, BUT the rendered page shows older content (e.g. sidebar shows new layout but `/` body still shows the OLD cheat-sheet; or `app` sidebar label persists after `4ed407f`). | The systemd unit launches streamlit with `--server.fileWatcherType none` (production explicitly disables hot-reload — see comment in `systemd/void_furnace_ui.service`). `deploy.sh` restarts `void_furnace.service` (the factory) but NOT `void_furnace_ui.service`. After any UI code change, restart explicitly: `wsl -d Ubuntu -u root -- systemctl restart void_furnace_ui.service`. Detection: compare `systemctl show void_furnace_ui.service -p ExecMainStartTimestamp` to the substrate file's mtime — if file is newer than process start, process is stale. Caught 2026-05-26 during `4ed407f` deploy investigation. |
| Pause/Resume card missing on Health | T1+ but card not present | UI server has stale code; restart `void_furnace_ui.service` (see "Stale UI process" row above). Check deployed SHA against master with `git -C /home/factory/void_furnace rev-parse HEAD` (as factory user). |
| Banner missing on a sub-page only | Banner OK on Flow (landing) but absent from Operator/Health | A page's `main()` is not calling `render_pause_banner`. AST guard should catch this in tests; if it's hitting prod, the deployed SHA is older than the AST-test commit. |
| Flow row click does nothing | Click checkbox -> nothing renders -> checkbox un-checks itself | Row-selection state-clobber bug. Was fixed at master `150e831` (sync set-only, never pop). If still hitting it, deployed SHA is older OR Streamlit version regressed. |
| Pause-button enabled when reason empty | Type nothing -> button is clickable | UI's `disabled=not bool(reason.strip())` regressed. |
| "sudo: a password is required" in journalctl on pause click | Pause click attempts subprocess but sudo rejects | Sudoers extension (M1) not applied; rerun `extend-factory-sudoers.sh`. |
| `StreamlitSetPageConfigMustBeFirstCommandError` on Operator/Health | Page navigation crashes with set-page-config error | `pages/{1_Operator,2_Health}.py` accidentally re-introduced a `st.set_page_config(...)` call. Only one `set_page_config` is allowed per session under `st.navigation()`; the entry script `app.py` owns it. Page titles + icons come from the `st.Page(..., title=..., icon=...)` registration in `app.py`. |

---

## Plan history

- 2026-05-25: Created in response to M2 substrate UAT surfacing the Flow row-selection bug (master `150e831` fixed the sync; this skill exists so future surfaces of similar bugs can be diagnosed without a 30-minute back-and-forth). Modeled on a capture-and-review dashboard-check skill pattern.
- 2026-05-26: Updated for sidebar relabel (`app` -> `Flow`) shipped at master `4ed407f` via `st.navigation()` API. Added "Stale UI process" + "set-page-config" rows to common-issues table after a misdiagnosis where the rendered cheat-sheet body (pre-`00501ee`) was assumed to be source-of-truth — actual cause was a stale streamlit process holding pre-collapse `app.py` in memory because `deploy.sh` only restarts the factory, not the UI. Tier 1 expectations also corrected: pre-`00501ee` table described the OLD cheat-sheet body, not the post-collapse Flow surface.
