# operator-launcher

Windows-side Streamlit app for double-click-launching the PowerShell commands you
already use from the operator runbook. Each catalog entry has an icon, title,
short description, the command (with optional `{name}` placeholders), and a few
behavior flags (`keep_open`, `confirm`). Clicking **Run ▶** opens a fresh
PowerShell window and runs the command there.

## Why it exists

The current operator UI runs as the `factory` user inside WSL2 and cannot
spawn `powershell.exe`. This launcher runs as a Windows process so it CAN —
which makes it the natural home for "every recipe in the operator wiki" plus
substrate commands like `wsl -d Ubuntu -u root -- ...`. One catalog, two
command shapes.

## Start it

Run [`run-launcher.ps1`](run-launcher.ps1) from a Windows PowerShell session
(modeled on [`scripts/start-factory.ps1`](../scripts/start-factory.ps1)). The
script verifies `uv` is on PATH, queues the browser open with a 3s delay so
Streamlit has time to bind, and hands control to `uv run --extra ui streamlit
run …` on port 8503. Closing the window kills the server.

```powershell
.\run-launcher.ps1                       # default: port 8503, opens browser
.\run-launcher.ps1 -SkipBrowser          # if the tab is already open
.\run-launcher.ps1 -Port 8510            # collision avoidance
```

The existing operator UI on port 8502 is unaffected — they can both be open.

### Desktop shortcut

PowerShell scripts don't run on double-click by default. Create a Windows
shortcut whose target is:

```text
powershell.exe -ExecutionPolicy Bypass -File "C:\Users\abero\dev\void_furnace\operator-launcher\run-launcher.ps1"
```

Set "Start in" to `C:\Users\abero\dev\void_furnace\operator-launcher`. Drag the
shortcut to Desktop or the Start menu.

## Add / edit commands

Two paths:

1. **In-UI:** sidebar **+ Add command** button, fill the form, **Save**. The
   form writes back to `catalog.yaml`. Same form pre-filled if you click
   ✏ on a card.

2. **By hand:** open `catalog.yaml` in any editor. The UI re-reads the file
   every ~2 seconds. The schema is documented in
   [`src/void_furnace_launcher/catalog.py`](../src/void_furnace_launcher/catalog.py)
   and matches the seeded examples — copy the closest one.

### Field reference

| field | required | notes |
|---|---|---|
| `id` | yes | kebab-case, unique. Used as the run-history key. |
| `icon` | no | one emoji renders best (`🚀`, `📋`, etc.). |
| `title` | yes | shown as the card header. |
| `description` | no | one-line subtitle (truncated to ~90 chars in the card). |
| `category` | no, default `Misc` | drives the sidebar chip filter. |
| `tags` | no | freeform, comma-separated; search matches against these too. |
| `command` | yes | multi-line OK. `{name}` placeholders prompt the operator before run. |
| `arguments` | only if command has placeholders | list of `{name, hint, default}`. Names must match the `{placeholders}` in `command`. |
| `keep_open` | default `true` | passes `-NoExit` to PowerShell. Set `false` for fire-and-forget like `Start-Process http://...`. |
| `confirm` | default `false` | yes/no checkbox before run, for destructive commands like `reset-target.sh`. |

## Argument substitution

Commands with `{N}` placeholders prompt for the value before running:

```yaml
- id: gh-issue-view-target
  command: |
    gh issue view {N} -R aberson/void_furnace_calc --comments
  arguments:
    - name: N
      hint: issue number
```

Click **Run ▶** → text field appears → type `35` → click **Spawn PowerShell
window** → a new PowerShell window opens running
`gh issue view 35 -R aberson/void_furnace_calc --comments`.

## Where state lives

- `catalog.yaml` — the catalog. Checked into git.
- `.run-history.yaml` — last 200 runs (timestamp + final command + args).
  Gitignored. Drives "ran 3m ago" labels.

## Tests

```powershell
uv run pytest tests/test_void_furnace_launcher -q
```

The runner spawn-path is not tested directly (it'd open real PowerShell
windows); the argv-building function is. Catalog round-trip + validation is
unit-tested.
