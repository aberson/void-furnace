"""Pure-Python services backing the Phase 1.7 operator UI pages.

Each module exposes frozen dataclasses + a single public function (or a
small handful) that take a `Config` + a `GhRunner` (or relevant paths
in tests) and return immutable result types. Functions NEVER raise on
partial-state inputs (empty state.db, missing JSONL, empty runs/, GH
404) -- each absence is a real substrate condition during fresh deploys
or paused-factory windows.
"""
