---
name: package-uat
description: Package a multi-step UAT or operator procedure as clickable entries in operator-launcher/catalog.yaml, then return a numbered walkthrough naming each button in click order with pass/fail criteria. Use when a procedure (a rule file section, a runbook sequence, a chat-described list of substrate steps) will be run more than once and benefits from one-click execution per step instead of copy-pasting commands. Invoke as "/package-uat".
user-invocable: true
argument: No arguments required. Operator describes the procedure in conversation (paste it, or point at a doc/section). Skill asks at most two short questions if needed (category name + step prefix), otherwise proceeds.
---

# package-uat

Turn a written procedure into clickable launcher entries plus a click-by-click walkthrough.

## When to use

- A rule file or runbook says "run these N commands in order" and the operator runs it more than once.
- A phase plan defines a Manual UAT section and you want top-to-bottom button clicks instead of command paste.
- A multi-step substrate procedure (e.g. doctor → fire tick → tail journal → verify state) needs to become muscle-memory.

## When NOT to use

- One-off command. A single command is just a launcher entry; edit [`operator-launcher/catalog.yaml`](../../../operator-launcher/catalog.yaml) directly.
- Pure-information procedures ("read this doc, check that dashboard"). Not a launcher fit.

## Inputs

A procedure, either:
- Pasted in conversation (already numbered or prose describing steps).
- Pointer to a doc section ("the Tier 1 procedure in `.claude/rules/substrate-testing.md`").

Plus, if not stated:
1. Category name (e.g. `Tier 1 substrate smoke`, `Phase 2-late UAT`).
2. Step prefix for titles (e.g. `T1` → produces `T1.1`, `T1.2`, ...).

Default the prefix to a short code derived from the category (first word's first letter + first digit if any). Ask only when not obvious. Do not ask any other questions — pick reasonable defaults and proceed.

## Output

1. Entries appended at the bottom of [`operator-launcher/catalog.yaml`](../../../operator-launcher/catalog.yaml) under the new category.
2. Walkthrough message: numbered list naming each button title verbatim in click order, with pass/fail criteria per step. If any click must happen out of catalog order (e.g. a `journalctl -f` tail opens BEFORE the action it watches), call that out loudly in the walkthrough.

No new doc. Catalog descriptions ARE the per-step doc; the walkthrough message is the orchestration overview.

## Catalog entry shape

```yaml
- id: <prefix-lower>-<N>-<slug>             # t1-3-status-baseline
  icon: <one emoji>                          # 🩺 📋 📊 👇 📜 ✅ 🛑 🔄 🚢 🔍 etc.
  title: '<Prefix>.<N>: <terse imperative>'  # 'T1.3: Status snapshot - baseline'
  description: '<1-3 sentences. Include a PASS line; if a FAIL mode maps to a known regression, name it.>'
  category: <category name verbatim>
  tags: ['<phase-or-issue>']                 # REQUIRED - e.g. ['Phase OMR', '#194'] - lets vf-launcher-organize flag shipped-phase entries for archival
  observability: <one of: flow | health | filesystem | subprocess-output | substrate-state-change | none-by-design>  # REQUIRED on every entry (see Hard rules) - classifies what the step lets the operator observe
  command: '<one-line PowerShell - see Command patterns>'
  keep_open: true       # default - operator sees the output
  confirm: false        # default; true ONLY when destructive AND no arguments (see Hard rules)
  arguments:            # only if the command needs operator input
  - name: <NAME>
    hint: <one-line hint>
```

YAML quoting: single-quoted scalar, inner single quotes doubled (`''`). Example:

```yaml
command: 'wsl -d Ubuntu -u root -- bash -lc ''cd /home/factory/void_furnace && uv run void_furnace status'''
```

## Command patterns

Pick the matching pattern based on what the step needs to do.

| Need | Pattern |
|---|---|
| Factory user + `/etc/void_furnace/secrets.env` (any `uv run void_furnace <subcmd>` that hits gh / claude / state.db) | `wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace <CMD>'` |
| Root, no secrets (`systemctl`, `journalctl`, deploy.sh, install-systemd.sh) | `wsl -d Ubuntu -u root -- <bash command>` |
| `gh` against a remote repo | `gh -R aberson/<repo> <subcmd>` (PowerShell-native; no wsl) |
| `gh` with field-shaping | `foreach ($i in (gh ... --json <fields> \| ConvertFrom-Json)) { "$($i.field) ..." }` — see jq trap + empty-array trap below |
| Pure PowerShell | the PowerShell expression as-is |

**jq trap:** `gh ... -q '<jq expression>'` from PowerShell breaks with `unknown arguments [...]; please quote all values that have spaces`. PS's native-command arg layer parses embedded `"` and `\(...)` inside the jq string before handing off to `gh.exe`. Workaround: drop `-q`, fetch `--json <fields>`, parse with `ConvertFrom-Json`, format with the `foreach` keyword. See `dev/.claude/rules/windows-shell.md` § gh / jq.

**Empty-array trap:** prefer the `foreach ($x in (cmd | ConvertFrom-Json))` keyword form over `@(cmd | ConvertFrom-Json).ForEach({...})`. When `gh` returns `[]` (zero matches), `ConvertFrom-Json` emits one empty array, and `@(...)` wraps THAT as a 1-element array containing the empty array — so `.ForEach()` iterates once with `$_` bound to an empty collection, producing a garbage line with all fields blank (e.g. `ISSUE  []`). The `foreach` keyword enumerates the array elements directly and produces zero lines for an empty result. `| ForEach-Object` would also work but the rule still warns against it for PS 5.1 array-flattening edge cases.

When in doubt about whether secrets are needed: if the underlying command makes network calls to GitHub or Anthropic, or reads/writes `/var/lib/void_furnace/`, use the factory+secrets pattern. See [`.claude/rules/substrate-invocation.md`](../../rules/substrate-invocation.md).

## Hard rules

These are enforced automatically by the validator (see Validation loop below). Listed here for the writer agent's prompt context — produce candidates that satisfy them up front.

1. **Args + `confirm: true` silently no-ops** (open bug #114). Any entry with `arguments:` MUST set `confirm: false`. If the step is both destructive and argument-bearing, surface destructive-ness in the description text instead. *(Validator gate 2.)*
2. **Append only.** Never reorder existing entries; operator muscle-memory depends on stable position. *(Enforced by the orchestrator at append time, not the per-entry validator.)*
3. **ASCII in `command:` fields.** Em-dashes / fancy quotes mangle across the PS → wsl → bash quote-and-escape boundary. UTF-8 in `description:` and `title:` is fine. *(Validator gate 1.)*
4. **Literal `{` or `}` must be escaped as `{{` `}}`.** The launcher's `substitute_args` uses Python `str.format_map`; any unescaped `{` not part of a declared `{name}` placeholder raises. *(Validator gate 3.)*
5. **PowerShell parser must accept the command.** No unterminated strings, no orphan braces, no `<NAME>` sentinels that PS reads as operators. *(Validator gate 4.)*
6. **No `gh -q '<jq>'` from PowerShell** — use `@(gh ... --json X | ConvertFrom-Json).ForEach({{...}})` instead. PS native-arg layer splits embedded `"` and `\(...)`. *(Validator gate 5.)*
7. **No MSYS `/c/...` paths** passed to `gh.exe` or other Windows-native binaries. *(Validator gate 6.)*
8. **Secrets discipline.** Per [`.claude/rules/secrets-handling.md`](../../rules/secrets-handling.md), no entry may dump bytes from `/etc/void_furnace/secrets.env`. Use effect tests (`uv run void_furnace doctor`) for auth checks. *(Not gated by the validator — orchestrator-enforced via prompt + review.)*
9. **Every entry MUST declare an `observability:` field** from the 6-category set: `flow`, `health`, `filesystem`, `subprocess-output`, `substrate-state-change`, `none-by-design`. The launcher's runtime `CommandEntry.validate()` and `validate.ps1` gate 7 both reject any entry that omits it (or uses an out-of-set value) — the entry fails to load. Pick the category for what the step lets the operator observe (e.g. a `doctor`/`status` health check → `health`; a `journalctl -f` tail → `flow`; a state-mutating tick → `substrate-state-change`; a no-output trigger → `none-by-design`). *(Validator gate 7.)*
10. **PyYAML parse-check the final file before declaring done.** Per-entry validation does not catch yaml-level damage from concatenated edits. *(Orchestrator post-step.)*
11. **Every NEW entry MUST carry a phase/issue `tags:` value.** Tag each entry with the originating phase and/or issue (e.g. `['Phase OMR', '#194']`). This is what makes a shipped-phase UAT one-off findable later: `/vf-launcher-organize` cross-references `.run-history.yaml` against these tags to flag entries from shipped phases as archival candidates. An untagged one-off is invisible to that sweep and lingers in the catalog forever. *(Not gated by the validator — orchestrator-enforced via prompt + review.)*

## Validation loop (writer + evaluator + orchestrator)

Per-step generate-and-verify with a hard cap of N=3 attempts. The user-picked literal-three-roles framing maps to:

- **Writer**: an Agent sub-agent (subagent_type `general-purpose`). Fresh context per attempt. Sole job: emit one candidate `command:` string for the given step spec. On retry, receives the previous attempt + the evaluator's error verbatim and tries again.
- **Evaluator**: an Agent sub-agent. Fresh context. Sole job: shell out to [`validate.ps1`](validate.ps1) with the candidate as JSON, return the single PASS / FAIL line.
- **Orchestrator**: this skill's body (the calling Claude turn). Drives the loop, decides accept / retry / escalate, never produces or evaluates a command itself.

Two Agent calls per attempt; up to 6 per step in the worst case. If 3 attempts fail, the orchestrator surfaces the trio of candidates + errors to the operator and asks whether to skip the step or fix manually — the orchestrator does NOT proceed silently.

### Writer agent prompt template

Spawn via the Agent tool with this prompt (filling the placeholders):

```
You are the WRITER agent in a generate-and-verify loop for void_furnace
operator-launcher catalog entries. Produce ONE PowerShell command string
for the entry's `command:` YAML field. Output the string on a single line.
No prose. No markdown fences. No YAML wrapping.

STEP SPEC
- Intent: <one sentence, what this step does>
- Needs factory user + /etc/void_furnace/secrets.env: <yes | no>
- Arguments declared (if any): <NAME1 (hint1), NAME2 (hint2) | none>
- Confirm flag: <true | false>

COMMAND PATTERNS (pick one)
- Factory + secrets: wsl -d Ubuntu -u root -- systemd-run --uid=factory --gid=factory --pipe --collect --quiet -p EnvironmentFile=/etc/void_furnace/secrets.env bash -lc 'cd /home/factory/void_furnace && uv run void_furnace <CMD>'
- Root, no secrets: wsl -d Ubuntu -u root -- <bash command>
- gh: gh -R aberson/<repo> <subcmd>
- gh with JSON shaping: foreach ($i in (gh ... --json <fields> | ConvertFrom-Json)) {{ "..." }}  (NOT @(...).ForEach({{...}}) — wraps empty results into a bogus 1-element array)
- Pure PowerShell: as-is

HARD RULES (enforced by validator)
- ASCII only in the command string.
- Literal { or } not part of a {name} placeholder must be escaped as {{ }}.
- gh -q '<jq>' is BANNED (PS native-arg layer breaks it). Use ConvertFrom-Json.
- No POSIX /c/... paths to gh.exe.
- If arguments are declared, confirm must be false.

YAML QUOTING
- Single-quoted scalar. Inner single quote = ''. Example:
  bash -lc 'cd /home/factory/void_furnace && uv run void_furnace status'
  encodes as: bash -lc ''cd /home/factory/void_furnace && uv run void_furnace status''
  Emit the DECODED command, not the YAML-encoded form. The orchestrator handles YAML encoding.

PREVIOUS ATTEMPT (if this is a retry — otherwise this section is "none"):
<previous-candidate or "none">

EVALUATOR ERROR (if this is a retry — otherwise "none"):
<evaluator-error or "none">
```

### Evaluator agent prompt template

```
You are the EVALUATOR agent. Verdict only. Do not propose fixes. Do not
explain. Output the single line the validator prints (PASS or FAIL: ...).

Run exactly:
  $json = '<JSON_PAYLOAD>'
  $json | powershell.exe -NoProfile -File c:\Users\abero\dev\void_furnace\.claude\skills\package-uat\validate.ps1

JSON_PAYLOAD shape:
  {"command": "<candidate>", "arguments": [<arg-name-strings>], "confirm": <true|false>}

If running the validator itself errors (not a FAIL verdict — an actual
script crash), output: FAIL: validator-crash: <one-line stderr>
```

### Orchestrator behavior (this skill body)

```
For each step:
    attempt = 0
    candidate = "none"
    error = "none"
    while attempt < 3:
        candidate = spawn Writer(step_spec, candidate, error)
        verdict = spawn Evaluator(candidate, args, confirm)
        if verdict starts with "PASS":
            accept; record candidate; break
        error = verdict           # full "FAIL: gate=... <reason>"
        attempt += 1
    if not accepted:
        surface to operator: step name + all 3 (candidate, error) tuples
        ask: skip this step, or fix manually before continuing?
```

### Validator manual invocation (for debugging)

```powershell
$json = @{ command = "<cmd>"; arguments = @("ID"); confirm = $false } | ConvertTo-Json -Compress
$json | powershell.exe -NoProfile -File c:\Users\abero\dev\void_furnace\.claude\skills\package-uat\validate.ps1
```

Output is one line: `PASS` or `FAIL: gate=<gate-name> <reason>`. Six gates: `ascii`, `confirm-args`, `format_map`, `ps-parse`, `gh-q-jq`, `msys-path`. See [`validate.ps1`](validate.ps1) for the source.

## Procedure

1. Read the procedure source. Identify discrete steps. A "step" is one PowerShell window worth of work — a single `wsl` invocation or `gh` call.
2. If category and prefix not stated, ask the two questions in **Inputs** above. Otherwise proceed.
3. For each step:
   a. Decide spec: icon, title, description (with PASS line + any FAIL mode worth naming), `keep_open` (default `true`), `confirm` (default `false`), `arguments` (if needed). These are operator-judgment fields; the writer/evaluator loop covers the `command:` field only.
   b. Run the **Validation loop** above to produce a validated `command:` string.
4. Compose the final YAML block (apply YAML quoting: single-quoted scalar, inner `'` doubled). Append at the bottom of [`operator-launcher/catalog.yaml`](../../../operator-launcher/catalog.yaml).
5. File-level parse-check:
   ```powershell
   python -c "import yaml; d=yaml.safe_load(open('c:/Users/abero/dev/void_furnace/operator-launcher/catalog.yaml',encoding='utf-8')); print('entries:',len(d),'cats:',sorted({e['category'] for e in d}))"
   ```
   The new category name must appear in the output. If parse fails, fix and re-check; do not declare done.
6. Emit the walkthrough message:
   - One numbered click per line, each naming the button title verbatim (so the operator can find it in the launcher's text filter).
   - Per click: 1 sentence of intent + 1 line of PASS criteria + (if applicable) "FAIL surfaces as <known-regression-name>; stop here".
   - If clicks must happen out of catalog order, lead the affected step with a bold callout.
   - End with where to record the result (e.g. `runs/<procedure>-<YYYYMMDD>/report.md`) if the procedure is a release gate.

## Don't

- Don't restart the launcher; `catalog.yaml` hot-reloads on save.
- Don't ask the operator to confirm before appending — append, parse-check, then show them. (The validation loop's escalation after 3 failed attempts is the only operator-interrupt path.)
- Don't invoke other skills.
- Don't write a separate runbook doc unless the operator explicitly asks. The catalog descriptions plus the walkthrough message are the deliverable.
- Don't include em-dashes, smart quotes, or any non-ASCII in `command:` field text. (Validator catches it, but skip the round-trip.)

**Role discipline (don't blur the loop roles):**
- The orchestrator (this skill body) must NOT write candidate commands itself; that is the writer's job.
- The orchestrator must NOT skip the evaluator on a "looks fine" candidate.
- The orchestrator must NOT post-edit the writer's output before sending to the evaluator. If the candidate is wrong, surface it as the evaluator's verdict and let the writer try again with the error.
- The writer must NOT explain its choice or wrap output in markdown — just the command string.
- The evaluator must NOT propose fixes — just emit `PASS` or `FAIL: <reason>`.

## Example: the T1.2 regression

The 2026-05-27 packaging of Tier 1 substrate smoke produced six entries (`t1-1-doctor` through `t1-6-status-verify`) under a new `Tier 1 substrate smoke` category, plus a walkthrough that called out T1.5's journal-tail must open BEFORE T1.4's tick fire so the operator watches the tick live.

T1.2 (`target-flow`) went through two pre-loop failures that the validator now catches automatically:

| Attempt | Candidate (abridged) | Failure | Caught by |
|---|---|---|---|
| 1 | `gh -R ... -q '.[] \| "\(.number) ..."'` | PS native-arg layer split the jq string at embedded `"` and `\(...)` | validator `gate=gh-q-jq` |
| 2 | `@(gh ...).ForEach({ "ISSUE $($_.number) ..." })` | Launcher's `substitute_args` (Python `format_map`) read the literal `{` as a placeholder open | validator `gate=format_map` |
| 3 | `@(gh ...).ForEach({{ "ISSUE $($_.number) ..." }})` | Empty-array trap: on 0 issues, `@(empty_array)` wraps as 1-element array, `.ForEach()` iterates once with `$_`=empty, prints `ISSUE  []` | runtime (operator click) |
| 4 | `foreach ($i in (gh ...)) {{ "ISSUE $($i.number) ..." }}` | clean | PASS |

The first two attempts parsed cleanly at the PowerShell parser level — only the heuristic and format_map gates catch them. The third was YAML-clean, format_map-clean, AND parser-clean — caught only when the operator clicked T1.2 and saw a phantom blank issue line. Layers 1-3 (YAML, format_map, parser) and gates 5-6 (gh-q-jq, msys) are all static; **runtime semantics like empty-collection wrapping require either (a) safe-exec in the evaluator, or (b) operator-eyes-on after deploy**. The current loop ships (b); (a) is a candidate evolution if this class recurs.
