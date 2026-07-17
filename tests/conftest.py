# pytest configuration — fixtures live here as the project grows.

import sys
from pathlib import Path

# Make ``scripts/`` importable from tests (``from scripts.backfill_label_transitions
# import main``). The package layout has ``src/void_furnace`` + ``src/void_furnace_ui``
# wired via hatch's `packages` setting, but operator-facing scripts live at the repo
# root under ``scripts/`` and are NOT shipped in the wheel. Adding the repo root to
# sys.path here makes ``scripts`` importable for test purposes without polluting the
# distribution.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
