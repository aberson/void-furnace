"""Backfill ``label_transitions`` from gh event history.

Walks every open issue on the target repo, fetches its event stream
(``gh api repos/<owner>/<repo>/issues/<n>/events``), and writes one
``label_transitions`` row per ``labeled`` / ``unlabeled`` event.
Idempotent: a row with the same ``(issue_number, op, label,
transitioned_at)`` tuple is skipped on re-runs.

Usage:
    uv run python -m scripts.backfill_label_transitions --repo OWNER/NAME

Flags:
    --repo OWNER/NAME      Target repo (defaults to config.target_repo).
    --db PATH              Override SQLite path (defaults to config.db_path).
    --dry-run              Print what would be written; do not insert.

The script is intentionally module-level invocable so tests can pass
a ``gh_module`` stub via ``main(argv, gh_module=...)`` without spawning
``gh`` subprocesses.

Author role on backfilled rows is ``"backfill"``; ``run_id`` is
``None`` (the events stream has no concept of a factory run_id, only
a timestamp + actor).
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol

from void_furnace.config import Config
from void_furnace.state import State

logger = logging.getLogger(__name__)


class _GhCaller(Protocol):
    def list_open_issues(self, repo: str) -> list[dict[str, Any]]: ...
    def list_issue_label_events(self, repo: str, issue_number: int) -> list[dict[str, Any]]: ...


class _RealGh:
    """Thin wrapper around ``gh api`` for the two endpoints we need."""

    def list_open_issues(self, repo: str) -> list[dict[str, Any]]:
        # `gh api --paginate` follows the Link header; per_page=100 is the
        # max allowed. State filter excludes closed -- backfill targets
        # the live open queue; closed issues' label history is irrelevant
        # to the UI's "time in current state" calculation.
        out = self._gh_api_json(
            f"repos/{repo}/issues?state=open&per_page=100",
            paginate=True,
        )
        if not isinstance(out, list):
            return []
        # Pull requests share the issues endpoint -- filter them out so
        # the backfill keys on real issue numbers only. PRs have a
        # `pull_request` key in the issue JSON.
        return [item for item in out if isinstance(item, dict) and "pull_request" not in item]

    def list_issue_label_events(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        out = self._gh_api_json(
            f"repos/{repo}/issues/{issue_number}/events?per_page=100",
            paginate=True,
        )
        if not isinstance(out, list):
            return []
        return out

    def _gh_api_json(self, path: str, *, paginate: bool) -> Any:
        args = ["gh", "api", path]
        if paginate:
            args.insert(2, "--paginate")
        try:
            result = subprocess.run(args, check=True, capture_output=True, text=True, timeout=60)
        except subprocess.CalledProcessError as exc:
            logger.warning(
                "backfill.gh_api_failed",
                extra={"path": path, "rc": exc.returncode, "stderr": exc.stderr[:500]},
            )
            return None
        except subprocess.TimeoutExpired:
            logger.warning("backfill.gh_api_timeout", extra={"path": path})
            return None
        # `gh api --paginate` concatenates each page's JSON array. For
        # array responses, the concatenation is a sequence of `[...]`
        # blocks separated by newlines. Decode each one and flatten.
        text = result.stdout.strip()
        if not text:
            return []
        if text.startswith("["):
            decoder = json.JSONDecoder()
            idx = 0
            merged: list[Any] = []
            while idx < len(text):
                obj, end = decoder.raw_decode(text, idx)
                if isinstance(obj, list):
                    merged.extend(obj)
                else:
                    merged.append(obj)
                idx = end
                while idx < len(text) and text[idx] in (" ", "\n", "\r", "\t"):
                    idx += 1
            return merged
        return json.loads(text)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="backfill_label_transitions",
        description="Backfill label_transitions from gh event history.",
    )
    p.add_argument(
        "--repo",
        help=("Target repo (OWNER/NAME). Defaults to config.target_repo if available."),
    )
    p.add_argument(
        "--db",
        help="Path to state.db (defaults to config.db_path).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be inserted; do not write to the DB.",
    )
    return p.parse_args(argv)


def main(
    argv: list[str] | None = None,
    *,
    gh_module: _GhCaller | ModuleType | None = None,
) -> int:
    """Backfill entry point.

    ``gh_module`` is dependency-injected for testability. Production
    callers pass ``None`` and we instantiate ``_RealGh``.
    """
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _parse_args(argv)

    repo = args.repo
    db_path_str = args.db
    if repo is None or db_path_str is None:
        try:
            config = Config.from_env()
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "backfill.config_failed",
                extra={"error": str(exc)},
            )
            print(
                "Could not derive defaults from Config.from_env(); pass --repo and --db.",
                file=sys.stderr,
            )
            return 2
        if repo is None:
            repo = config.target_repo
        if db_path_str is None:
            db_path_str = str(config.db_path)

    db_path = Path(db_path_str)
    gh: _GhCaller = gh_module if gh_module is not None else _RealGh()  # type: ignore[assignment]

    issues = gh.list_open_issues(repo)
    logger.info("backfill.start", extra={"repo": repo, "n_issues": len(issues)})

    backfilled = 0
    seen_issues = 0
    # Open the State even on --dry-run: the table-create side effect is
    # desirable (operators run dry-run on a fresh substrate to preview
    # what'd be inserted, and we need the table to exist for the
    # existing-row check below).
    with State(db_path) as state:
        for issue in issues:
            number = issue.get("number")
            if not isinstance(number, int):
                continue
            seen_issues += 1
            events = gh.list_issue_label_events(repo, number)
            existing = {
                (r["op"], r["label"], r["transitioned_at"])
                for r in state.list_label_transitions(number)
            }
            for event in events:
                kind = event.get("event")
                if kind not in ("labeled", "unlabeled"):
                    continue
                label_obj = event.get("label")
                if not isinstance(label_obj, dict):
                    continue
                label = label_obj.get("name")
                ts = event.get("created_at")
                if not isinstance(label, str) or not isinstance(ts, str):
                    continue
                op = "add" if kind == "labeled" else "remove"
                key = (op, label, ts)
                if key in existing:
                    continue
                if args.dry_run:
                    print(f"[dry-run] would insert: issue={number} op={op} label={label} ts={ts}")
                    continue
                _insert_row(state, number, op, label, ts)
                existing.add(key)
                backfilled += 1

    logger.info(
        "backfill.done",
        extra={"repo": repo, "issues_scanned": seen_issues, "rows_written": backfilled},
    )
    if args.dry_run:
        print(f"[dry-run] scanned {seen_issues} issue(s); would write 0 rows (dry-run)")
    else:
        print(f"backfilled {backfilled} transitions across {seen_issues} issues")
    return 0


def _insert_row(state: State, issue_number: int, op: str, label: str, ts: str) -> None:
    """Direct INSERT bypassing ``record_label_transition``'s ``_now_iso``.

    Backfilled rows must carry the GitHub event's original timestamp,
    not "now" -- otherwise every backfilled row's age would show 0s.
    We INSERT directly with the historical ``transitioned_at``.

    Uses ``INSERT OR IGNORE`` so the schema's
    ``UNIQUE(issue_number, op, label, transitioned_at)`` constraint
    silently no-ops on duplicates. The pre-loop ``existing`` set in
    ``main`` remains an optimization (skips the SQL call entirely on
    re-runs), but correctness now lives at the schema level -- a
    running factory that inserts a matching row between our SELECT and
    our INSERT can no longer write a duplicate. This closes the TOCTOU
    race surfaced by the iter-1 review.
    """
    cur = state.conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "INSERT OR IGNORE INTO label_transitions "
            "(issue_number, op, label, role, run_id, transitioned_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (issue_number, op, label, "backfill", None, ts),
        )
        cur.execute("COMMIT")
    except sqlite3.Error as exc:
        try:
            cur.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        logger.warning(
            "backfill.insert_failed",
            extra={"issue_number": issue_number, "op": op, "label": label, "error": str(exc)},
        )


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
