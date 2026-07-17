# lib: implement add/sub/mul/div + tests

## Goal

Implement four pure arithmetic functions in `src/void_furnace_calc/lib.py` that satisfy MISSION.md HI-1, HI-2, and HI-5.

## Acceptance criteria

- `src/void_furnace_calc/lib.py` exposes four functions with these exact signatures (Python 3.12 type hints):
  ```python
  def add(a: float, b: float) -> float: ...
  def subtract(a: float, b: float) -> float: ...
  def multiply(a: float, b: float) -> float: ...
  def divide(a: float, b: float) -> float: ...
  ```
- Each function is a **pure** function — no I/O, no global mutation, no logging.
- `divide(a, 0)` raises `ValueError` whose message contains the substring `"divide by zero"` (HI-2). Never returns `inf` or `nan`.
- `tests/test_lib.py` covers each function:
  - At least one positive case per op (e.g. `add(2, 3) == 5`)
  - `divide(1, 0)` raises `ValueError` with the documented message
  - At least one negative-input case per op (e.g. `add(-1, 1) == 0`)
- All 6 CLAUDE.md gates pass: `uv sync`, `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src`, `bash scripts/ui-smoke.sh` (the smoke still no-ops because `ui.py` doesn't exist yet — that's correct).

## Out of scope (per MISSION.md)

- CLI (separate issue)
- UI (separate issue)
- Operations beyond the four listed
- Decimal precision controls
