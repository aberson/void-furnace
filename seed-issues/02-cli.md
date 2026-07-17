# cli: argparse dispatcher + python -m entry point — iter-2

## Hard invariants covered
- HI-4 (CLI invocation, exit codes, output streams)

(This PR must also bind its `ops` functions by identity so the identity
regression test in Issue 4 passes — see the requirements below — but it does
NOT create that test; Issue 4 owns it.)

## Goal
Add a CLI that dispatches to `void_furnace_calc.ops` via `python -m
void_furnace_calc <op> <a> <b>`.

## Depends on
Issue 1 (ops module) must be merged first.

## File set (new)
- `src/void_furnace_calc/cli.py`
- `src/void_furnace_calc/__main__.py`
- `tests/test_cli.py`

## cli.py requirements
- Use `argparse` with:
  - positional `op` with `choices=["add", "subtract", "multiply", "divide"]`
  - positional `a` with `type=float`
  - positional `b` with `type=float`
- Build a module-level `DISPATCH` dict that binds `ops` functions BY IDENTITY:
  ```python
  from void_furnace_calc import ops
  DISPATCH = {
      "add": ops.add,
      "subtract": ops.subtract,
      "multiply": ops.multiply,
      "divide": ops.divide,
  }
  ```
- Do NOT define local wrappers like `def add(a, b): return ops.add(a, b)` —
  that would break the import-by-identity requirement (`cli.add is ops.add`
  must hold; the identity test in Issue 4 asserts it).
- Also re-export the four names at module level for the identity test —
  `add = ops.add`, etc. — so `cli.add is ops.add` is true.
- `main()` parses argv, looks up `DISPATCH[op]`, calls it on `(a, b)`.
- On `ValueError` from ops: print `exc` (single line) to stderr,
  `sys.exit(1)`.
- On `TypeError` from ops: same — stderr, `sys.exit(1)`.
- argparse handles its own errors (invalid op, missing args, bad float
  parse) with its default `sys.exit(2)` behavior — do not catch
  `SystemExit`.
- On success: `print(result)` to stdout (default str, single trailing
  newline). No explicit `sys.exit(0)`.

## __main__.py requirements
Single line:
```python
from .cli import main; main()
```

## Test matrix (tests/test_cli.py)
Use `subprocess.run([sys.executable, "-m", "void_furnace_calc", ...],
capture_output=True, text=True)`. Do NOT call `cli.main()` in-process —
the test exercises the production entry point per the integration-test
rule.

- Each of the four ops on `(6, 2)`:
  - `returncode == 0`
  - stdout matches the Python default str of the expected result
    (e.g. `"8.0\n"` for add)
- `divide 1 0`:
  - `returncode == 1`
  - stderr contains `"divide by zero"`
- `add 1 abc` (non-numeric):
  - `returncode == 2` (argparse fails to parse `b` as float)
- `frobnicate 1 2` (invalid op):
  - `returncode == 2` (argparse choices)
- No args / one arg:
  - `returncode == 2`

## Out of scope
- UI (Issue 3).
- The identity assertions themselves are in Issue 4 — this PR just makes
  them pass.

## Acceptance
- HI-4 fully covered by the test matrix.
- The CLI binds its `ops` functions by identity (`cli.add is ops.add`); the
  identity regression test in Issue 4 will assert this once it lands.
- All six gates pass.
- PR description cites HI-4.
