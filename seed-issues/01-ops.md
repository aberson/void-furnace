# ops: implement add/subtract/multiply/divide on Decimal arbitrary precision

## Hard invariants covered
- HI-1 (signatures, accepted input types, parse + finite guards, Decimal return)
- HI-2 (divide-by-zero raises ValueError with "divide by zero" message)

## Goal
Create `src/void_furnace_calc/ops.py` as the sole source of truth for math.
Four pure functions: `add`, `subtract`, `multiply`, `divide`. All arithmetic
uses `decimal.Decimal` so values exceeding IEEE 754 double range
(e.g. `add(1e308, 1e308)`) compute exactly instead of returning `inf`.

## File set (new)
- `src/void_furnace_calc/ops.py`
- `tests/test_ops.py`

## Signatures
```python
from decimal import Decimal

Numeric = int | float | str | Decimal

def add(a: Numeric, b: Numeric) -> Decimal: ...
def subtract(a: Numeric, b: Numeric) -> Decimal: ...
def multiply(a: Numeric, b: Numeric) -> Decimal: ...
def divide(a: Numeric, b: Numeric) -> Decimal: ...
```

## Required behavior

Each function is pure: no I/O, no global mutation, no logging.

**Input validation runs BEFORE arithmetic, per operand, in this order:**

1. `bool` is rejected first — `isinstance(x, bool)` check must come BEFORE
   the type-allowlist check, because `bool` is a subclass of `int`. Raise
   `TypeError` whose message contains the substring `"numeric"`.
2. Type not in `(int, float, str, Decimal)` → `TypeError` containing
   `"numeric"`.
3. Convert to `Decimal`:
   - `int` / `Decimal` → use directly.
   - `float` → `Decimal(str(x))` (preserves the value as typed, not the IEEE
     754 binary expansion: `Decimal(str(0.1)) == Decimal("0.1")` exactly).
   - `str` → `Decimal(x)`. Wrap in `try / except decimal.InvalidOperation`;
     on `InvalidOperation`, raise `TypeError` containing `"numeric"` (NOT
     `ValueError`, and `decimal.InvalidOperation` must NOT propagate).
4. After parse, if `not value.is_finite()` (NaN / Infinity / -Infinity, e.g.
   from `"NaN"`, `"Infinity"`, `float("inf")`, `Decimal("NaN")`), raise
   `ValueError` containing `"not finite"`.

**Then, for `divide` only:**

5. After both operands pass steps 1–4, if `b == 0` (`Decimal(0)` equality),
   raise `ValueError` containing the lowercase substring `"divide by zero"`.
   This check must run AFTER both operands' finite checks, so
   `divide("NaN", 0)` raises `"not finite"`, not `"divide by zero"`.

**Then:**

6. Perform the arithmetic on the two `Decimal` operands.
7. If the result is not finite (`not result.is_finite()`), raise `ValueError`
   containing `"not finite"`. (Defensive; with the default Decimal context
   and finite-checked inputs this is unlikely but possible at the edge of
   Decimal's exponent range.)

Return value is always a `Decimal` (when no exception is raised).

## Test matrix (tests/test_ops.py)

Use pytest; parametrize where natural. Tests may omit type hints per the
CLAUDE.md § Style exemption for parametrized tests.

**Happy paths** — for each of the four ops (`a=6, b=2` unless noted):
- `int + int`: `add(2, 3) == Decimal(5)`.
- `int + float`: `add(2, 0.5) == Decimal("2.5")`.
- `float + float` (canary for the str-conversion path):
  `add(0.1, 0.2) == Decimal("0.3")`. Under `Decimal(0.1)` this would fail
  with `Decimal("0.3000000000000000166533453693…")`.
- `str + str`: `add("1.5", "2.5") == Decimal(4)`.
- `Decimal + Decimal`: `add(Decimal("1.5"), Decimal("2.5")) == Decimal(4)`.
- Each op returns `Decimal` (`isinstance(result, Decimal)`).

**Type rejection (`bool`)** — for each op, with `True` and `False` as either
operand: `TypeError`, message contains `"numeric"`.

**Type rejection (other)** — for each op, with `None`, `[]`, `()` as either
operand: `TypeError`, message contains `"numeric"`.

**Non-parseable str** — for each op, with `"abc"`, `"1.2.3"`, `""` as either
operand: `TypeError` (NOT `ValueError`, NOT `decimal.InvalidOperation`),
message contains `"numeric"`.

**Non-finite inputs** — for each op, with each of: `float("nan")`,
`float("inf")`, `float("-inf")`, `"NaN"`, `"Infinity"`, `"-Infinity"`,
`Decimal("NaN")`, `Decimal("Infinity")` as either operand: `ValueError`,
message contains `"not finite"`.

**Divide by zero** — `divide(1, 0)`, `divide(1, 0.0)`, `divide(1, "0")`,
`divide(1, Decimal(0))`, `divide(-3.5, 0)`: each raises `ValueError`,
message contains `"divide by zero"`.

**Divide by zero ordering** — `divide(float("nan"), 0)` raises
`ValueError "not finite"` (NOT `"divide by zero"`).

**Extreme magnitude (retro-flagged regression — 2026-05-13)** —
- `add(1e308, 1e308) == Decimal("2E+308")` — finite, computed, NOT `inf`.
  This is the case the operator hands-on retro identified.
- `multiply(Decimal("1e500"), Decimal("1e500")) == Decimal("1E+1000")` —
  finite, beyond IEEE 754 range entirely.
- `divide(1, "1e-300")` returns a finite `Decimal`. Iter-1 framed this as
  a float-underflow regression; with Decimal there is no underflow at this
  magnitude, but the test still asserts `result.is_finite()` so a future
  precision-loss regression would surface here.

## Out of scope
- CLI (Issue 2).
- UI (Issue 3).
- HI-5 identity test (Issue 4).
- User-facing precision configuration ("show N decimal places") — per
  MISSION § Out of scope.
- Any operation beyond add/subtract/multiply/divide.

## Acceptance
- HI-1 and HI-2 fully covered by the test matrix above.
- All six gates pass (`uv sync`, `pytest -q`, `ruff check`, `ruff format
  --check`, `mypy src`, `bash scripts/ui-smoke.sh`).
- The smoke still no-ops correctly because `ui.py` doesn't exist yet.
- PR description cites HI-1 and HI-2.
