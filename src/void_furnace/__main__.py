"""Module entrypoint: `python -m void_furnace ...`."""

from __future__ import annotations

import sys

from void_furnace.main import main

if __name__ == "__main__":
    sys.exit(main())
