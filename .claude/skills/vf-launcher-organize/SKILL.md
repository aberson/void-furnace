---
name: vf-launcher-organize
description: Terse periodic maintenance pass on operator-launcher/catalog.yaml — split over-stuffed or mixed-concern categories, merge singletons, flag dead one-off entries for removal, check hygiene (observability tag, confirm on destructive ops, PowerShell brace-doubling, accurate descriptions), validate, and commit. Use when the launcher catalog has drifted or grown and needs a tidy. Invoke as "/vf-launcher-organize".
user-invocable: true
argument: No arguments. Optional `--dry-run` to print findings without applying.
---

# vf-launcher-organize

Terse maintenance pass on `operator-launcher/catalog.yaml`. Run periodically as the
catalog grows. Goal: coherent categories, no dead weight, valid + safe entries.

## 1. Survey

Dump entries by category (id | confirm | observability | title):

```bash
uv run python -X utf8 -c "from void_furnace_launcher.catalog import load_catalog; import pathlib,collections; cat=load_catalog(pathlib.Path('operator-launcher/catalog.yaml')); by=collections.defaultdict(list); [by[e.category].append(e) for e in cat.entries]; print('TOTAL',len(cat.entries)); [(print(f'== {c} ({len(v)})'),[print('  ', 'C' if e.confirm else ' ', e.id, '|', e.observability, '|', e.title) for e in v]) for c,v in sorted(by.items())]"
```

## 2. Categories

- **Split** a category that mixes distinct concerns or exceeds ~12 entries
  (precedent: "Run factory" was split into operate-controls vs the destructive
  "Cleanup & reset" group).
- **Merge** a singleton category (1 entry) into the nearest sibling.
- A NEW category needs an icon in `src/void_furnace_launcher/app.py`
  `_CATEGORY_ICONS` (else it falls back to ⚙).
- Reassign an entry's category by editing ONLY its `category:` line — preserve
  all other formatting. A line-scoped Python pass keyed by `id` is safest; a
  YAML load+dump round-trip reflows the whole file and loses comments.

## 3. Removals — FLAG, don't auto-delete

Candidates: completed-phase UAT one-offs (`uat-*`, `mlu*`, phase-prefixed
`t1-*` / `m-*` for shipped phases), duplicates, superseded entries. Surface them
as a list and delete only on operator confirm — many are still live tools (e.g.
the pre-filled test seed is used routinely).

### 3a. History cross-reference (never-run + shipped-phase candidates)

Cross-reference the catalog against the launcher's run log
(`operator-launcher/.run-history.yaml`, capped at the last 1000 runs) to surface
archival candidates. Two signals, both FLAG-ONLY — surface for operator review,
never auto-delete:

- **Never-run:** a catalog `id` that appears in NO history row. Either dead
  weight or a genuinely-rare break-glass tool that has (correctly) never been
  needed — the operator decides.
- **Shipped-phase:** entries whose `tags:` (or category / `id` prefix) name a
  phase that has already shipped (e.g. `Phase OMR`, `t1-*` / `m-*` / `uat-*`).
  Their UAT window has closed — propose archival. (`/package-uat` stamps a
  phase/issue tag on every entry it creates precisely so this sweep can find
  them.)

```bash
uv run python -X utf8 -c "from void_furnace_launcher.catalog import load_catalog; import pathlib,yaml; cat=load_catalog(pathlib.Path('operator-launcher/catalog.yaml')); h=pathlib.Path('operator-launcher/.run-history.yaml'); rows=yaml.safe_load(h.read_text(encoding='utf-8')) if h.exists() else []; ran={r.get('id') for r in (rows or []) if isinstance(r,dict)}; never=[e.id for e in cat.entries if e.id not in ran]; print('NEVER-RUN ('+str(len(never))+'):'); [print('  ',e.id,'  tags=',list(e.tags)) for e in cat.entries if e.id in never]"
```

A never-run entry is a *candidate*, not a verdict — pair the list with the
shipped-phase read and let the operator confirm each archival, same as §3.

## 4. Hygiene

- Valid `observability` (one of `ALLOWED_OBSERVABILITY`); `description` accurate
  (no stale facts — e.g. "10-min tick" after the cadence changed).
- `confirm: true` on irreversible ops (delete / force-push / shutdown);
  `false` is fine for reversible ones (close, list).
- Literal PowerShell braces doubled `{{` / `}}` (the runner runs `format_map`
  on every command); `{name}` only when there's a matching `arguments` entry.
- Target gh ops → Windows-side `gh`; substrate ops → `wsl -d Ubuntu -u root`.
  See `dev/.claude/rules/windows-shell.md`.
- **Wiki sync.** Every entry needs a plain-language bullet in
  `documentation/wiki/launcher-commands.md` (the ⓘ-tooltip source), shaped
  `` - **<Title>** (`<id>`) — <explanation> ``. Add one for any new entry and
  fix the title/id of any renamed one. The `test_bundled_wiki_covers_every_catalog_entry`
  guard fails if a catalog id has no wiki bullet.

## 5. Validate

```bash
uv run pytest tests/test_void_furnace_launcher/ -q
```

Plus, for any new/edited entry: `load_catalog(...)` loads, `entry.validate()`
passes, and `substitute_args(entry.command, sample_args)` resolves to valid
PowerShell (proves the brace-doubling and that placeholders match `arguments`).

## 6. Commit

Scoped commit of `operator-launcher/catalog.yaml` (+ `app.py` if
`_CATEGORY_ICONS` changed, + the skill if edited). No deploy needed — the
Windows-side launcher reads the repo catalog directly; the operator just
refreshes the launcher.
