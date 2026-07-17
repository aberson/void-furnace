---
name: vf-check-launcher
description: Screenshot the void_furnace operator-launcher Streamlit app using Playwright and review for rendering issues, missing catalog entries, broken filters, and run/edit panel regressions. Exercises drive the search/filter, run-with-args, and edit/add flows without spawning real PowerShell windows. Invoke as "/vf-check-launcher".
user-invocable: true
argument: No arguments required. Optional flags - `--states <comma-separated>` to capture a subset (e.g. `--states default,filtered`); `--exercise <name>` to run an interactive script from `exercises/` (e.g. `--exercise search-filter`).
---

# operator-launcher UI Check

Screenshots the operator-launcher Streamlit app and reviews each capture for visual
issues, missing catalog rows, broken filters, or stale run/edit panel state. The
launcher is a single-page Streamlit app on the Windows side (port 8503 by default),
so this skill captures STATE variants instead of page-nav variants.

Modeled on the sibling [`vf-check-ui`](../vf-check-ui/SKILL.md) skill — same Playwright
capture-and-review shape, adapted for a single-page Windows-hosted UI with no
factory-state coupling.

## When to use

- After editing `operator-launcher/catalog.yaml` to confirm the UI re-reads it correctly
- After modifying [`src/void_furnace_launcher/app.py`](../../../src/void_furnace_launcher/app.py) (grid layout, filter logic, run panel, edit form)
- Verifying that a freshly-added or edited catalog entry round-trips via the UI's `+ Add command` / `✏ Edit` form
- Quick visual smoke test before shipping a launcher change
- Reproducing operator-reported bugs ("the gh-issue-view command doesn't show its argument field")

## Prerequisites

- Launcher running at `http://127.0.0.1:8503` (or whatever URL you pass via `VF_LAUNCHER_URL`).
  Verify with the Step 1 probe below; it should return `200`. If `down`, start it via
  [`operator-launcher/run-launcher.ps1`](../../../operator-launcher/run-launcher.ps1) from a fresh PowerShell window.
- Playwright + Chromium installed. The capture script tries `vf-check-launcher/node_modules/`
  first, then falls back to the sibling `vf-check-ui/node_modules/` install — so if
  vf-check-ui already works, this skill works without a separate `npm install`.
  If neither exists: `cd .claude/skills/vf-check-launcher && npm install`.

## Procedure

### Step 1 - Confirm the launcher is up

```powershell
try { (Invoke-WebRequest http://127.0.0.1:8503 -UseBasicParsing -TimeoutSec 2).StatusCode } catch { "down" }
```

If `down`, the launcher isn't running. Start it:

```powershell
cd c:\Users\abero\dev\void_furnace\operator-launcher
.\run-launcher.ps1 -SkipBrowser
```

Wait ~5s for Streamlit to bind, re-probe. If still down, check the launcher window's
last lines for a stack trace (catalog.yaml syntax error is the most common cause).

### Step 2 - Capture screenshots

```powershell
node ./.claude/skills/vf-check-launcher/capture.mjs
```

Capture a subset of states:

```powershell
node ./.claude/skills/vf-check-launcher/capture.mjs --states default,filtered
```

Available states (all captured by default):

| State | What it shows |
|-------|---------------|
| `default` | Fresh load, no filter, all catalog entries visible |
| `filtered` | Search box has text (`substrate`), filtered subset |
| `run-args` | Run panel open on an arg-bearing entry — argument form visible |
| `add-form` | `+ Add command` sidebar button clicked, blank Add form visible |

Screenshots land in `.ui-check-evidence/<timestamp>/launcher-<state>.png` (gitignored).

### Step 3 - Review each screenshot

Read each PNG via the Read tool. Apply the review criteria below.

### Step 4 - Report

```
**Launcher URL:** http://127.0.0.1:8503 (up)
**Catalog HEAD:** master/cee58f3 (operator-launcher unchanged since ship commit d902c52)
**Entries in catalog.yaml:** 22

| State | Status | Evidence | Issues |
|-------|--------|----------|--------|
| default | OK | `.ui-check-evidence/<timestamp>/launcher-default.png` | All 22 rows visible, sticky header, category icons present |
| filtered | OK | `.ui-check-evidence/<timestamp>/launcher-filtered.png` | Search `substrate` narrows to 7 rows; count chip updates to "7 of 22 commands" |
| run-args | WARN | `.ui-check-evidence/<timestamp>/launcher-run-args.png` | Argument form for `gh-issue-view-target` opens but `N` field has no placeholder |
| add-form | OK | `.ui-check-evidence/<timestamp>/launcher-add-form.png` | Blank form, all fields present, Save + Cancel + (no Delete on add) |
```

Every per-state row MUST cite the specific screenshot its verdict was read from in the
`Evidence` column, using the exact captured path `.ui-check-evidence/<timestamp>/launcher-<state>.png`
(review-proof: a verdict with no per-row screenshot citation is unproven and fails review).

Flag any state with issues as `WARN` or `BROKEN` with a description.

The `run-args` row's Issues cell MUST cover BOTH an arg-bearing entry (label/placeholder
per ArgSpec) AND a `confirm: true` entry: confirm the `⚠ This command is marked
destructive` warning and `Yes, I'm sure` checkbox appear and that spawn is blocked until
the box is checked. A missing warning or an auto-checked checkbox is a `WARN`/`BROKEN`.

### Step 5 - (Optional) Run an exercise

Exercises drive interactive flows beyond static capture. Each one outputs
intermediate screenshots + an `actions.json` log.

```powershell
node ./.claude/skills/vf-check-launcher/exercises/search-filter.mjs
node ./.claude/skills/vf-check-launcher/exercises/run-and-edit.mjs
```

Available exercises:

- **`search-filter.mjs`** — Type into search box, verify the count chip updates and
  visible row count narrows. Then click a category radio, verify same. Then clear
  both, verify all rows return. Surfaces filter regressions (`_filter` logic, search
  reset, category state).
- **`run-and-edit.mjs`** — Click ▶ on an arg-bearing entry, verify the argument
  form renders with the correct field names; click Cancel (NOT Spawn) to avoid
  popping a real PowerShell window. Then click ✏ on a confirm-flagged entry, verify
  Edit form pre-fills with the entry's existing values; click Cancel. Then click
  `+ Add command`, verify blank form renders; click Cancel. Catches run/edit panel
  regressions without side effects.

Exercises are written to be **safe for repeated runs against the live launcher** —
they NEVER click the actual Spawn / Save / Delete buttons. Use the
`--with-spawn` flag on `run-and-edit.mjs` if you want to drive a real (read-only)
spawn through to completion.

---

## Review criteria

### S1: Default load (no filter, no panels open)

The expected steady state.

| Element | Expected | Failure indicators |
|---------|----------|--------------------|
| Sidebar title | `🚀 operator-launcher` | Title missing or shows raw `:rocket:` (emoji not rendered) |
| Sidebar count | `22 commands · catalog.yaml` (or matches actual entry count) | Count is `0 commands` (catalog YAML didn't parse); count off from `(Get-Content catalog.yaml | Select-String '^- id:').Count` |
| Sidebar search box | Empty `search` text input | Missing entirely; pre-populated with stale value |
| Sidebar category radio | `(all)` selected; one entry per category present in catalog | Categories missing; radio shows `None` |
| Main count caption | `22 of 22 commands` | Counts disagree (filter state leaked from a prior session) |
| Sticky header row | Visible labels `title`, `command` (and empty columns for ▶, icon, ✏) | Header missing; header scrolls away with content (sticky CSS broken) |
| Row count | One row per catalog entry, in catalog.yaml file order | Rows missing; rows duplicated |
| Per row | ▶ button, category icon (🐙 / 🛠 / 📡 / 🌀 / ⚙), bold title, monospace command preview, ✏ button | Any column blank; command preview shows raw YAML instead of first line; emojis render as `?` |
| Streamlit chrome | Top toolbar absent or minimal (headless config); no `Deploy` / `Manage app` buttons | Welcome splash visible (`--server.headless true` regressed) |

### S2: Filtered (search OR category)

| Element | Expected | Failure indicators |
|---------|----------|--------------------|
| Count caption | `N of 22 commands` where N < 22 | Count unchanged (`_filter` not invoked); count = 0 when match expected |
| Visible rows | Only entries whose `id/title/description/command/category/tags` contain the search needle (case-insensitive) | Entries visible that shouldn't match; matching entries missing |
| Category radio | Only the chosen category's rows visible | Category radio + search both applied but rows from other categories still leak through |
| Empty-state message | If 0 matches: `No commands match. Add one with the sidebar button, or clear the search.` | Empty state missing; blank gray area instead |

### S3: Run panel open

| Element | Expected | Failure indicators |
|---------|----------|--------------------|
| Heading | `Run · <icon> <title>` | Heading shows raw id instead of title |
| Code block | The full command rendered as `language="powershell"` syntax-highlighted block | Command shown as plain text; multi-line command collapsed to one line |
| Args form (if entry has `arguments`) | One text input per `ArgSpec`, label = arg name, placeholder = arg hint, value = default | Inputs missing; placeholder shows hint+default concatenated; submit button disabled when form is blank but the entry has defaults |
| `Spawn PowerShell window` submit button | Visible and enabled when args fillable | Button shows as `Submit` (default label leaked); button always disabled |
| Confirm checkbox (if entry has `confirm: true`) | `⚠ This command is marked destructive` warning + `Yes, I'm sure` checkbox; spawn blocked until checked | Warning missing; checkbox auto-checks; spawn fires without confirmation |
| Cancel button | Visible (for entries with arguments only — see `_render_run_panel`); clicking it pops `run_state_key` from session and reruns | Cancel missing on arg entries (leaving the operator stranded if they opened by mistake) |

### S4: Edit / Add form

| Element | Expected | Failure indicators |
|---------|----------|--------------------|
| Heading | `Add command` (for new) or `Edit · <title>` (for existing) | Heading shows raw form key |
| `id` input | Empty (add) or pre-filled with entry's id (edit) | Edit form blank — pre-fill broken |
| `icon` / `title` / `description` / `category` / `tags` / `command` / `arguments` inputs | All present, pre-filled on edit | Any input missing; arguments encoded incorrectly (should be `name|hint|default` per line) |
| `keep_open` / `confirm` checkboxes | Pre-filled from entry on edit; default `true`/`false` on add | Wrong default; pre-fill broken |
| `Save` + `Cancel` buttons (always) | Visible | Either missing |
| `Delete this command` button | Visible ONLY on edit (not add) | Appears on add form (would orphan a Delete with no target) |

---

## Common issues

| Issue | Symptom | Likely cause |
|-------|---------|--------------|
| Launcher won't start | `run-launcher.ps1` exits with `app.py not found` | Repo root resolution broken — script assumes layout `operator-launcher/run-launcher.ps1` + `src/void_furnace_launcher/app.py`. Verify cwd and the `RepoRoot` resolution at script line 81-83. |
| Catalog count is 0 | Sidebar shows `0 commands · catalog.yaml` | YAML syntax error or schema mismatch. Run `uv run python -c "from void_furnace_launcher.catalog import load_catalog, default_catalog_path; print(len(load_catalog(default_catalog_path()).entries))"` from the project root for a clean error. |
| Search/filter doesn't narrow | Type `substrate` and row count stays at 22 | `_filter` not being called; session_state mismatch. Check the `query_key` / `category_key` plumbing in `_bootstrap_session_state`. |
| Argument form blank | Open run panel for `gh-issue-view-target`, the `N` field has no label / placeholder | `ArgSpec` parsing regressed in `catalog.py`. Run `uv run pytest tests/test_void_furnace_launcher -q` for unit-level confirmation. |
| Edit form pre-fill blank | Click ✏ on an entry, all fields are empty | `seed = entry or CommandEntry(...)` defaulted to the empty seed — the entry id passed in `st.session_state[edit_key]` isn't matching any `catalog.find(id)` result. Likely a stale id after a rename. |
| Add form has a Delete button | `+ Add command` -> form shows Delete | The `entry is None` branch in `_render_edit_form` regressed; Delete should only render when editing an existing entry. |
| Confirm checkbox not appearing | Open run panel for a `confirm: true` entry, no warning shown | YAML field name mismatch (`confirm:` vs the schema's expected name); `entry.confirm` is False even when YAML says True. |
| Spawn button always disabled | Type in arg field, button stays disabled | Streamlit's `disabled=` regression — typing into `st.text_input` should trigger rerun + re-evaluate disabled state. |
| Row click does nothing | Click ▶, no Run panel appears below | `st.session_state[run_state_key]` not being set on click; `_render_row` button on_click handler regressed. |
| Stale row after edit | Edit an entry, click Save, the old row remains | `st.cache_data.clear()` not called; check `_save_and_rerun` invocation. |

---

## Plan history

- 2026-05-26: Created for the operator-launcher Streamlit app (shipped at master `d902c52`). Mirrors `vf-check-ui` shape but adapted for a single-page Windows-hosted UI with no factory-state coupling. Exercises avoid spawning real PowerShell windows by default (Cancel paths) but support `--with-spawn` for the full round-trip.
