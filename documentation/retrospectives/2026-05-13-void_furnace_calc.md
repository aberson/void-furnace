# Target Retro — void_furnace_calc — 2026-05-13

## Context
- Target: `void_furnace_calc` (`C:\Users\abero\dev\void_furnace_calc`, github.com/aberson/void_furnace_calc).
- Iteration: after merging PR #5 (ops module, HI-1/HI-2, commit b1e82b6) and PR #8 (Streamlit UI, HI-3/HI-5/HI-6, commit d8deb80) on top of master @ 8925b7f (operator's pre-build MISSION-tightening commit).
- Issue #6 (CLI, HI-4) still open in `factory:triaging` at retro time.
- Retro session: operator drove a live Streamlit walkthrough against d8deb80.

## Intent check

| HI | Status | Note |
|---|---|---|
| HI-1 | Partial | Inputs validated thoroughly; `add`/`subtract`/`multiply` don't check result finiteness — `add(1e308, 1e308)` returns `inf`. Only `divide` validates the result. |
| HI-2 | Met | Pre-zero check; exact "divide by zero" substring; both `0` and `0.0`; `nan/0` correctly hits "not finite" first. |
| HI-3 | Met | Widget counts, labels, pre-press empty, happy + error paths all asserted in `tests/test_ui.py`. |
| HI-4 | Missing (in-flight) | No `cli.py`, no `__main__.py`, no `tests/test_cli.py`. Issue #6 still open. |
| HI-5 | Partial | UI imports satisfy identity by construction (`ui.add is ops.add`), but the **dedicated test** MISSION explicitly requires is absent. No `tests/test_hi5_identity.py`. |
| HI-6 | Met (structural) | `scripts/ui-smoke.sh` no longer no-ops now that `ui.py` exists; verified live by the retro launch. |

## Hands-on

Launched the Streamlit UI at `http://localhost:8501` against d8deb80 (`uv run streamlit run src/void_furnace_calc/ui.py`). Operator walked a 6-step matrix exercising happy paths for each op, divide-by-zero, the overflow case (`add(1e308, 1e308)`), and decimal precision rendering. Findings:

- Functions well; all operational paths pass. Happy + divide-by-zero behave per HI-2/HI-3.
- **Layout to taste rejected.** Operator wants a Windows-Calculator-style single-surface layout (display + digit keypad + ops + equals) instead of two `st.number_input` widgets with four buttons below. Reference: Windows 11 Standard Calculator.
- **HI-1 overflow gap confirmed in UI.** `add(1e308, 1e308)` returned `inf` and was rendered as a green success box. Operator's read: "it should be able to calculate that" — i.e. arbitrary-precision arithmetic is the right answer, not error-on-overflow.
- `st.number_input` parsing the literal `1e308` was praised.
- Decimal formatting (`3.3333333333333335` for `10/3`) flagged as acceptable for now.

## Target edits

(1) **[INTENT UPDATE] MISSION.md HI-1** — REPLACE with:

> - HI-1: Module `void_furnace_calc.ops` exposes four pure functions — `add`, `subtract`, `multiply`, `divide` — that perform arbitrary-precision arithmetic over values that may exceed IEEE 754 double range. Internally, operations use `decimal.Decimal` (constructed from strings or numeric literals to preserve precision). Inputs may be `int`, `float`, `str` (a decimal-parseable string), or `Decimal`; the return type is `Decimal`. `bool` inputs raise `TypeError` with message containing "numeric". Inputs that are `nan`, `+inf`, or `-inf` (or strings that parse to those) raise `ValueError` with message containing "not finite". Strings that don't parse as decimal numbers raise `TypeError` with message containing "numeric". Results must be finite (`Decimal.is_finite()`); if a computation produces a non-finite Decimal, raise `ValueError` containing "not finite".

Rationale: operator hands-on retro step 5 — `add(1e308, 1e308)` should COMPUTE, not silently return `inf`. Current float-based ops.py overflows silently for `add`/`subtract`/`multiply`.

**Invalidates:** merged PR #5 (`src/void_furnace_calc/ops.py`, `tests/test_ops.py`); in-flight issue #6 (CLI) must consume the new Decimal ops, not float ops.

(2) **[INTENT UPDATE] MISSION.md HI-3** — REPLACE with:

> - HI-3: The Streamlit UI at `src/void_furnace_calc/ui.py` presents a single integrated calculator surface (Windows-Calculator style):
>   - A display region showing the current entry while typing OR the most recent result OR the most recent error. Before any interaction the display reads "0".
>   - A digit keypad: ten buttons "0"–"9", a "." decimal-point button, and a "+/-" sign-toggle button.
>   - Four operation buttons: "add", "subtract", "multiply", "divide". Pressing one captures the current display value as the first operand and clears the entry for the second.
>   - An "=" button that finalizes the pending operation and writes the result (or error message) to the display.
>   - A "C" clear button that resets all state to the initial "0" display.
>   State is held in `st.session_state`. Errors render inside the display, not in a separate region.

Rationale: operator hands-on retro step 1 — current two-`number_input`-plus-four-buttons layout rejected to taste. Wants display+keypad consolidated into one surface (four-operation scope unchanged; no `%`, no `√`, no memory).

**Invalidates:** merged PR #8 (`src/void_furnace_calc/ui.py`, `tests/test_ui.py`).

(3) **[SHARPENING] MISSION.md "Out of scope (V1)"** — REPLACE the `Decimal precision controls` bullet with:

> - Decimal precision controls (refers to USER-FACING precision configuration like "show N decimal places"; does NOT preclude internal Decimal use, which is required by HI-1).

Rationale: HI-1's new Decimal requirement creates surface tension with this out-of-scope item. Clarify the distinction so a future Planner doesn't reject Decimal-based implementation as out-of-scope.

(4) **[SHARPENING] CLAUDE.md "Style" section** — APPEND:

> - Parametrized pytest test functions may omit type hints on the test function signature itself (the `# type: ignore[no-untyped-def]` pragma or a per-file mypy exemption is acceptable). Parametrize introduces runtime values whose precise types are not statically expressible without verbose `TypeVar` gymnastics; the productivity loss isn't worth the safety gain on test code.

Rationale: `tests/test_ops.py` already uses this pragma extensively. CLAUDE.md currently says "type hints on all functions" without exemption, so every parametrized test technically violates the style rule. Codify the de facto convention.

## Factory notes

1. **HI-5 elision in PR #8.** PR #8 cited HI-5 coverage but the "dedicated test" MISSION explicitly requires was not added. Critic accepted because the UI's `from void_furnace_calc.ops import add, ...` happens to satisfy identity by construction. **Pattern:** when MISSION names a specific artifact ("a dedicated test", "a regression test in `<path>`", "a function named X"), the Critic should grep for that artifact and reject if absent — not accept incidental coverage. **Suggested change:** add a Critic step that parses the PR's cited HIs from MISSION, scans for explicit-artifact phrases ("dedicated test", "regression test", "named", "in `<file>`"), and verifies each named artifact exists in the diff or the existing tree.

2. **Overflow test never generated.** HI-1 said "return value is finite" but the factory's test matrix only validated INPUT-finiteness. No test attempted `add(1e308, 1e308)` or similar. **Pattern:** any invariant about OUTPUT properties (finite, bounded, normalized, sorted) needs a test exercising the EDGE of the input range, not just well-behaved inputs. **Suggested change:** add to the Planner's test-matrix template a rule — "for any HI asserting an output property, include at least one edge-of-range case."

3. **MISSION wording: behavior vs. implementation.** The HI-3 sharpening pass (commit 8925b7f, done by the operator pre-build) pinned `two st.number_input widgets` — a specific Streamlit widget API. The factory followed it literally and produced a UX the operator now wants to change. The original loose wording ("two input fields") was too vague; the sharpened wording was over-prescriptive on implementation. The right middle is to pin observable BEHAVIOR (operand entry surface, outcome surface, error visibility) without pinning the exact widget. Capture this as a lesson in any future MISSION-tightening guidance the factory or its skills (e.g. a future pre-build pass akin to the original `harden-target` concept) use.

4. **Test type-hint exemption** (also addressed in TARGET edit #4). The factory generated `# type: ignore[no-untyped-def]` pragmas on every parametrized test rather than either typing them properly or asking the operator. Either route is acceptable; the silent decision is not. If the operator accepts TARGET edit #4, this resolves. If not, the Planner should escalate "should parametrized tests be typed?" as a `needs-clarification` rather than choosing for the operator.

## Sequencing

Apply sharpenings (edits 3 and 4) first — safe, clarify before-the-fact, no work invalidated. Then apply intent updates (edits 1 and 2), which require closing/replanning issue #6 and opening new issues to rebuild `ops.py` and `ui.py` under the new HIs. Do not merge anything new into #6 until edits 1 and 2 are in place.
