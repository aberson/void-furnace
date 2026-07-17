# Prompts

The factory's role prompts (`coder`, `critic`, `retro`, `triage`) are the
project's core IP. In this **public** repository they ship as clearly-marked
**stubs**, not the real prompts.

## Why the real prompts are not here

This repo is a curated, history-free **public snapshot** of a private origin
repository. The public-snapshot builder
(`scripts/build-public-snapshot.py`) excludes the real prompt bytes from the
export and writes a placeholder in their place. Every stub begins with the
marker:

```
<!-- STUB PROMPT — real prompt lives in the private origin. See PROMPTS.md. -->
```

If a prompt file in this repo starts with that line, it is a stub: it is
syntactically valid (the harness loader reads it without error) but carries
no real prompt content. The real prompts live only in the private origin.

The canonical stub sources are kept in this repo under
`snapshot-stubs/prompts/<role>.md`, one per role; the builder reads them when
it stubs the snapshot.

## Where prompts are loaded from

Prompt loading is defined by `src/void_furnace/harness/loader.py`. Live
prompts load from the **active harness version**:

```
harness/<CURRENT>/prompts/<role>.md
```

`harness/CURRENT` is a one-line pointer naming the active version (e.g.
`v1`). The roles that have a prompt file are:

```
PROMPT_ROLES = coder, critic, retro, triage
```

(The `models.toml` role slots are a superset: `replay` and the two
`validator_*` slots reuse the critic prompt; `retro` reads its own prompt.)

A second copy lives at `src/void_furnace/prompts/<role>.md`. This is the **R8
catastrophe fallback**: `loader.current()` loads it via `importlib.resources`
only when `harness/CURRENT` is missing, empty, or points at a directory that
does not exist on disk. Both locations are stubbed in the public snapshot.

`harness_root()` resolves the harness directory in this order:

1. `VF_HARNESS_DIR` (environment variable) — used directly if set.
2. `VF_REPO_ROOT` (environment variable) + `harness`.
3. The compiled-in default `/home/factory/void_furnace/harness`.

## How to supply your own prompts

To run the factory you must replace the stubs with your own prompts. There
are two supported ways:

### (a) Point `VF_HARNESS_DIR` at your own harness directory

Set `VF_HARNESS_DIR` to a directory that contains a version subdirectory with
your prompts and a `models.toml`:

```
<your-harness-dir>/
  CURRENT                       # one line: the version name, e.g. v1
  <version>/
    prompts/
      coder.md
      critic.md
      retro.md
      triage.md
    models.toml                 # role -> provider/model_id assignments
    manifest.json               # optional; loader tolerates its absence
```

```
export VF_HARNESS_DIR=/path/to/your-harness
```

The loader reads `<version>/prompts/<role>.md` for each of the four
`PROMPT_ROLES` and the `models.toml` in the same version directory. This
leaves the in-tree stub files untouched.

### (b) Replace the in-tree stub files directly

Overwrite the stub files in place with your own prompt content:

```
harness/<version>/prompts/<role>.md
```

for each of `coder`, `critic`, `retro`, `triage`. If you rely on the R8
catastrophe fallback, also replace the bundled copies at
`src/void_furnace/prompts/<role>.md` (the loader keeps the two in sync as a
byte-identity invariant in the private origin).

Either way, the loader's resolution and role set are unchanged — only the
prompt bodies are yours.
