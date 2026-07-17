"""One-shot migration: stamp pre-Phase-M iteration rows with harness_version_id="v0".

Phase M Step M5 added the ``harness_version_id`` column to the
``iteration`` table (via additive ALTER, so existing rows surface NULL
on read). M6 backfills those NULL rows with the string ``"v0"`` so
Phase N's autoresearch loop can attribute pre-Phase-M outcomes to the
v0 (single-critic) harness snapshot just like post-M5 rows are stamped
with the active CURRENT version at ``iteration start`` time.

Usage::

    # Dry-run: count rows that WOULD update; print plan; exit 0.
    uv run python scripts/m6-backfill-iterations.py --dry-run

    # Real run:
    uv run python scripts/m6-backfill-iterations.py

Per ``dev/.claude/rules/substrate-invocation.md`` the operator runs
this from PowerShell after M6 deploys::

    wsl -d Ubuntu -u factory -- bash -lc 'cd /home/factory/void_furnace && \
        uv run python scripts/m6-backfill-iterations.py'

Idempotent: a re-run after a successful first run touches 0 rows
(the ``IS NULL`` predicate matches nothing the second time). Safe to
re-run if the operator is unsure whether the script already ran.

``--db PATH`` overrides the state DB path; defaults to
``Config.from_env().db_path`` (typically
``/var/lib/void_furnace/state/state.db``).
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from void_furnace.config import Config
from void_furnace.state import State

logger = logging.getLogger(__name__)

# Stamp value for pre-Phase-M iteration rows. The harness/v0/ snapshot
# (backfilled in Step M6) IS the single-critic shape the factory was
# running pre-Phase-M, so attributing those rows to "v0" matches what
# Phase N's autoresearch loop expects to find.
_BACKFILL_VERSION = "v0"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="m6-backfill-iterations",
        description=(
            f"Stamp pre-Phase-M iteration rows with harness_version_id={_BACKFILL_VERSION!r}."
        ),
    )
    p.add_argument(
        "--db",
        help="Path to state.db (defaults to Config.from_env().db_path).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Count rows that would update; print plan; exit without writing.",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Backfill entry point. Returns 0 on success, 2 on config/IO failure."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _parse_args(argv)

    db_path_str = args.db
    explicit_db = db_path_str is not None
    if db_path_str is None:
        try:
            config = Config.from_env()
        except Exception as exc:  # noqa: BLE001 -- surface to operator
            logger.error("m6_backfill.config_failed: %s", exc)
            print(
                "Could not derive default DB path from Config.from_env(); pass --db.",
                file=sys.stderr,
            )
            return 2
        db_path_str = str(config.db_path)
    db_path = Path(db_path_str)

    # M-4 (iter-2): when --db is provided explicitly, the path MUST
    # already exist on disk. Otherwise SQLite would silently create an
    # empty schema there, our SELECT would return 0 candidate rows, and
    # the script would print "no rows to update" + exit 0 -- a false
    # success against an operator's typo. The workspace memory file
    # `feedback_substrate_db_query_path.md` documents the prior
    # incident this defense prevents from recurring.
    #
    # The default-from-Config.from_env path is exempt because
    # ``State(...)`` running on a fresh substrate is part of the
    # normal "first deploy after M5" flow (M-6 covers the
    # additive-column migration there).
    if explicit_db and not db_path.exists():
        print(
            f"error: --db path does not exist: {db_path}",
            file=sys.stderr,
        )
        return 2

    # ``State(...)`` triggers ``_init_schema`` + the Phase A / M
    # additive ALTERs; that's exactly the right pre-flight to make sure
    # the ``harness_version_id`` column exists before we issue UPDATE.
    # On a fresh DB (operator running on a new substrate) the column
    # exists from the canonical _SCHEMA so the migration is a no-op
    # (0 rows match).
    with State(db_path) as state:
        cur = state.conn.cursor()
        # Count first so dry-run + real-run share the same "what would
        # change" surface. The count + UPDATE are independent statements;
        # a tick that lands between them is fine -- new rows from a tick
        # AFTER M5 already populate ``harness_version_id`` (it's set in
        # ``iteration_start``), so they cannot match ``IS NULL``.
        row = cur.execute(
            "SELECT COUNT(*) FROM iteration WHERE harness_version_id IS NULL"
        ).fetchone()
        candidate_count = int(row[0]) if row else 0

        if args.dry_run:
            print(
                f"[dry-run] would update {candidate_count} iteration row(s) at "
                f"{db_path} (harness_version_id <- {_BACKFILL_VERSION!r}); no write"
            )
            return 0

        if candidate_count == 0:
            print(
                f"no rows to update at {db_path}; "
                "harness_version_id is already populated on every iteration"
            )
            return 0

        # BEGIN IMMEDIATE matches the write-side convention used
        # throughout state.py; protects against a concurrent tick's
        # writes interleaving (the UPDATE itself is one statement,
        # but a write-lock pause + retry is the courteous fallback).
        try:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "UPDATE iteration SET harness_version_id = ? WHERE harness_version_id IS NULL",
                (_BACKFILL_VERSION,),
            )
            updated = cur.rowcount
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

        print(
            f"updated {updated} iteration row(s) at {db_path} "
            f"(harness_version_id <- {_BACKFILL_VERSION!r})"
        )
        return 0


if __name__ == "__main__":  # pragma: no cover -- exercised via tests
    sys.exit(main())
