# test: HI-5 identity regression — cli.add is ops.add (etc.) — iter-2

## Hard invariants covered
- HI-5 (full — asserts the identity contract between consumers and the
  sole producer)

## Goal
Add a single test file that pins HI-5: `cli` and `ui` bind the four ops
symbols by **identity**, not just by name. Without this test, a future
refactor could re-introduce local wrappers in `cli.py` or `ui.py` and
all other gates would still pass while HI-5 silently broke.

## Depends on
Issues 1, 2, and 3 must be merged first. This issue ships test code
only — no production changes.

## File set (new)
- `tests/test_hi5_identity.py`

## test_hi5_identity.py
```python
import pytest

from void_furnace_calc import cli, ops, ui


@pytest.mark.parametrize("name", ["add", "subtract", "multiply", "divide"])
def test_cli_uses_ops_identity(name: str) -> None:
    # Two ways the CLI may bind ops symbols; either is acceptable for HI-5.
    via_dispatch = cli.DISPATCH[name] is getattr(ops, name)
    via_attr = getattr(cli, name, None) is getattr(ops, name)
    assert via_dispatch or via_attr, (
        f"cli.{name} / cli.DISPATCH[{name!r}] must be the same object as "
        f"ops.{name} (HI-5)."
    )


@pytest.mark.parametrize("name", ["add", "subtract", "multiply", "divide"])
def test_ui_uses_ops_identity(name: str) -> None:
    assert getattr(ui, name) is getattr(ops, name), (
        f"ui.{name} must be the same object as ops.{name} (HI-5)."
    )
```

## Why this matters
The producer-consumer rule in CLAUDE.md says `ops` is the sole producer
and `cli`/`ui` are consumers. Inlining math in a consumer (or wrapping
an ops function in a local def) makes the consumer's behavior diverge
from `ops` silently — a wrapper that drops the bool guard, for example,
would pass HI-1 in `test_ops.py` but fail it at the CLI surface.

Identity (`is`) is the cheapest possible producer-consumer assertion:
no wrapper survives it.

## Out of scope
- Any production code changes. If this test fails on merge, the bug is
  in cli.py or ui.py; fix there, not by relaxing this test.

## Acceptance
- All six gates pass.
- The four `cli` parametrize cases pass.
- The four `ui` parametrize cases pass.
- PR description cites HI-5.
