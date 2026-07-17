# cli: argparse-based `calc <op> <a> <b>` command

## Goal

Implement `src/void_furnace_calc/cli.py` per MISSION.md HI-4 + HI-5.

## Acceptance criteria

- `cli.py` exposes a `main()` function and a `__main__` guard.
- Invocation: `uv run python -m void_furnace_calc.cli <op> <a> <b>` where `<op>` is one of `add | subtract | multiply | divide` and `<a> <b>` are numeric.
- Imports the four functions from `void_furnace_calc.lib` (HI-5: shared implementation; the CLI **must not** duplicate any arithmetic).
- On success: writes the numeric result to stdout, exits 0.
- On error: writes a structured error message to stderr, exits non-zero.
  - Unknown op → exit non-zero, stderr mentions the op name.
  - Non-numeric input → exit non-zero, stderr mentions parsing.
  - Divide-by-zero → catches `ValueError` from `lib.divide`, surfaces to stderr, exits non-zero. The stderr message contains `"divide by zero"`.
- Add `[project.scripts]` entry in `pyproject.toml`: `calc = "void_furnace_calc.cli:main"`. Note: this is an addition under `[project]`, not a modification of `[project.dependencies]`, so it is permitted by FACTORY_RULES.md's protected-files rule.
- `tests/test_cli.py` covers each verdict path:
  - Each op happy path: `("add", 2, 3) → "5"` on stdout, exit 0.
  - Unknown op → exit non-zero, stderr mentions the op.
  - Non-numeric input → exit non-zero.
  - `divide 1 0` → exit non-zero, stderr contains `"divide by zero"`.
- All 6 CLAUDE.md gates pass.

## Depends on

Issue 1 (lib) must be merged first — this CLI imports from `void_furnace_calc.lib`.

## Out of scope (per MISSION.md)

- UI (separate issue)
- Interactive REPL
- Operation history / undo
