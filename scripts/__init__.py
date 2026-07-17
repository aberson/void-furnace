"""Operator-facing scripts.

Most files in this directory are bash; ``backfill_label_transitions.py``
is the first Python operator script and lives here so the existing
``scripts/`` layout stays a single discovery surface. Importable
under ``from scripts.backfill_label_transitions import main`` from
inside the repo (pytest's rootdir is the repo root) but NOT shipped
in the ``void_furnace`` / ``void_furnace_ui`` packages.
"""
