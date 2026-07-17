# Operator UI

Walkthrough of the Streamlit operator UI at `http://127.0.0.1:8502`. Deployed as `void_furnace_ui.service` on the substrate. For non-UI operator commands, see [`operator.md`](operator.md).

The UI is read-mostly. The canonical write surface for issue submission and retro launching is the **operator-launcher** Streamlit app on `:8503` — see [`../../operator-launcher/`](../../operator-launcher/) and the [`submit-issue-target`](../../operator-launcher/catalog.yaml) / `retro-start` catalog entries. As of V2 Phase 2-late L5 (2026-05-27), the UI Operator page is Retro-launchpad-only — the Submit tab and its supporting code were deleted. The Health page exposes Pause/Resume as a break-glass action. Pages refresh on a configurable cadence except Operator, which is user-driven.

## Access

The UI binds to `127.0.0.1:8502` on the substrate. WSL2 forwards `127.0.0.1` to Windows automatically, so opening `http://localhost:8502` in a Windows browser hits it without any port-forwarding setup.

The UI is intentionally local-only (no LAN binding). Changing this would be a substrate config decision, not an operator action — see the workspace rule `dev/.claude/rules/security.md` § Pair unsafe configs with startup safety checks.

## Get it running

```powershell
# First-time start (or after substrate provisioning):
wsl -d Ubuntu -u root -- systemctl enable --now void_furnace_ui.service
```

```powershell
# Restart (after every deploy, to pick up new UI code):
wsl -d Ubuntu -u root -- systemctl restart void_furnace_ui.service
```

```powershell
# Is it running?
wsl -d Ubuntu -u root -- systemctl is-active void_furnace_ui.service
```

```powershell
# Live UI server logs (helpful if pages won't load)
# Run in PowerShell and keep it running on its own
# or the UI will close due to WSL idle-shutdown (issue #32).
wsl -d Ubuntu -u root -- journalctl -fu void_furnace_ui.service
```

The journalctl tail above doubles as a WSL-idle keep-alive — useful for short UI sessions where the operator doesn't want to also hold a factory-service tail open. Closing the tail lets WSL shut down idle, which closes the UI.

## Pages

The UI has three pages: **Flow** (the landing page at `/`), **Operator** (`/Operator`), and **Health** (`/Health`). The Operator page is the Retro launchpad; the Health page hosts the iteration aggregate table inline. Each is a separate Streamlit "multipage" route.

### Flow — landing page (`/`)

Served at the root URL so opening the UI lands directly on the work surface.

Flow page order, top to bottom:

1. **Pause banner** — `st.error` / `st.warning` when the factory is paused or the pause state mismatches systemctl; silent when running normally.
2. **Factory state machine** — graphviz diagram of the `factory:*` issue lifecycle as a live topology: per-node issue counts, occupied-node markers, and a recency-graded trail lighting the path the actively-worked issue took.
3. **Transparency section** — immediately below the diagram: three deployed-version caption lines (`Deployed: <short-sha> · harness: <version>` always; `Models:` per-role `provider:model_id` when the harness snapshot is available; `Runtime:` live llama.cpp params when llama-server is reachable — degrades gracefully) followed by a **Models & code per step** table mapping each dispatched action (triage / implement / validate / fix-pr / auto-merge) to the model role + provider + `model_id` and the `workflows/` module that runs it — read live from `harness/CURRENT`, so it tracks a `harness checkout` with no restart. `validate` shows one row per critic model (split-critic); `auto-merge` is mechanical (no model in the loop).
4. **Factory activity — recent ticks** — compact live feed of the last few tick decisions (dispatch / idle / paused) plus a heartbeat line when a long-running role (coder / validate) holds the lock.
5. **Per-issue stage view** — two layouts (below).

The autoresearch status indicator lives on the **Health** page (and `/Autoresearch`), not here. The deployed-version caption appears on all other pages (Operator, Health, Autoresearch) at the top of those pages; on the Flow page it is part of the transparency section below the diagram.

Below the activity feed is the per-issue stage view, with two layouts:

- **List view** (default) — table of all factory-managed issues with current `factory:*` label group (colored chip), age in current state, and current PR link if any.
- **Detail view** (click a row) — inline expander below the list showing the full label transition history, transcript tail of the active role, a PR Comments panel if a PR is linked, retry counters, and an Operator-overrides break-glass expander (escalate to needs-human).

The Flow detail view's PR Comments panel finds the linked PR via the coder's `**PR:** #N` comment on the issue, then pulls all PR comments newest-first. This is where the validator's verdict comments show up — useful for "why did this PR get NEEDS_FIX?"

Autorefresh: 15 seconds on the list-only view, 5 seconds when a detail expander is open (the live transcript tail benefits from the faster cadence).

### Operator — Retro launchpad (`/Operator`)

The page renders the Retro launchpad directly with NO tab strip. Issue submission lives on the operator-launcher's [`submit-issue-target`](../../operator-launcher/catalog.yaml) catalog entry on `:8503`; retro launching lives on the launcher's `retro-start` entry. The UI does not show copy-paste launch hints under ripe PRs — clicking the launcher's `retro-start` is one button click instead.

**Retro launchpad — two sections:**

- **Ripe for retro** — lists merged factory PRs on `void_furnace_calc` that are NOT cited in any past retro. The "ripe" detection uses `retro_inventory.py`'s subset comparison: `merged_pr_numbers - pr_numbers_cited_in_any_retro`. If a PR is mentioned in any retro's `## Context` section as `PR #<N>`, it's covered. Otherwise it's ripe. Each card shows the PR number, title, and merged_at.
- **Past retros** — lists `documentation/retrospectives/*.md` files, newest first, with an iteration filter chip.

The Operator page does NOT autorefresh. Use Ctrl+F5 if you want to pick up newly-merged PRs on the Retro section.

### Health — substrate health + iterations + pause/resume (`/Health`)

Substrate health at a glance + the per-iteration aggregate table + the Pause/Resume break-glass card. Sections, top to bottom:

- **Status banner** — green/red summary mirroring `scripts/_dashboard.sh`.
- **Factory timer** — systemd timer active/inactive + last heartbeat color-coded: green if heartbeat file written < 60s ago, yellow if 60-300s, red if > 300s or absent.
- **Cost** — `usd_signal` today + `usd_signal` for the open iteration (live-recomputed from `cost_ledger.jsonl`).
- **System Resources (live)** — CPU%/mem (psutil on the WSL VM) + GPU util/VRAM (nvidia-smi); all fields degrade to `N/A` when psutil or nvidia-smi are absent. Polls on the page's 30s autorefresh cadence (Phase OMR Step 12/13).
- **Last 10 ticks** — most recent 10 ticks from `ticks.jsonl`.
- **Iterations** — table of every `iteration_id` from the `iterations` SQLite table with columns for started/ended, wall clock, seed issues, PR/issue counts, escalations, `usd_signal`, tokens, governance sha, factory version, and score status (PROVISIONAL / FINAL / INVALID). Click a row to inline-expand the per-HI breakdown (HI-1 PASS / FAIL / N/A with substring evidence per `mission_artifacts.analyze_iteration`). The score column is populated by `void_furnace iteration score <id>`. Until the operator runs `score`, the row shows `PROVISIONAL`.
- **Operator actions** — Pause / Resume card. Pause disables `void_furnace.timer`; resume re-enables. Both require a reason and append to `operator_overrides.jsonl`.

Use this page as the "is the factory OK right now?" check before starting an iteration or after coming back from a break, and as the post-iteration scoring surface once `iteration score <id>` has run.

## Common gotchas

- **Page won't load / "connection refused":** UI service isn't running. Run the `systemctl enable --now` command above.
- **UI sidebar shows `/Submit`, `/Retro`, `/Flow`, `/Iterations` as separate pages:** substrate is on pre-collapse code. Run a deploy, then restart the UI service — the three-page layout (Flow landing + Operator + Health) should appear.
- **Numbers look stale on `/Health`:** Streamlit caches read-only data for 5-10s by design. Wait or hard-refresh (Ctrl+F5).
- **Browser shows raw HTML instead of UI:** the UI is single-page-app shaped; content loads via WebSocket after the initial HTML. If WebSocket is blocked (rare), pages stay blank.
- **Want to share the URL with someone on the same LAN:** you can't out of the box — the UI binds to `127.0.0.1` only. Changing this is a substrate config decision (security-by-default), not an operator action.

## When to use which page

- **Starting an iteration**: operator-launcher → `submit-issue-target` (file the seeds) → Flow landing page (watch them move) → Health (check cost).
- **Mid-iteration, factory stuck**: Flow landing (which issue?) → click a row for the inline detail (transcript tail + PR comments + overrides) → journalctl as final resort.
- **After an iteration ends**: Health → expand the iteration row (score + HI breakdown) → Operator → Retro tab (ripe PRs) → file a retro via `/target-retro`.
- **Routine check**: Health (heartbeat color is the at-a-glance answer).

## See also

- [`operator.md`](operator.md) for non-UI operator commands.
- [`monitoring.md`](monitoring.md) for the wider monitoring surface (SQLite queries, journalctl filtering).
- `src/void_furnace_ui/app.py` for the Streamlit entry point.
- `src/void_furnace_ui/services/` for the read-only service layer.
- `src/void_furnace_ui/pages/` for the page implementations.
