"""Needs-human triage judge operator CLI (Phase J Step 3) + VL UI judge CLI
(Phase OMR Step 10) + governance-compliance judge CLI (Phase OMR Step 11).

Wires three idempotent sweeps into operator-facing subcommands:

- ``void_furnace triage-judge run`` -- the J3 needs-human triage sweep
  (:func:`void_furnace.judges.triage_judge.sweep`).
- ``void_furnace ui-judge run`` -- the OMR10 VL UI judge sweep
  (:func:`void_furnace.judges.ui_visual_judge.sweep`).
- ``void_furnace governance-judge run`` -- the OMR11 governance-compliance sweep
  (:func:`void_furnace.judges.governance_compliance.sweep`).

All three are registered at the top-level argparse tree via
:func:`register_subparsers`.

Dependency injection seams:

- ``_github`` -- the real github module (or a fake in tests).
- ``_sweep`` -- the J3 triage sweep entry point.
- ``_ui_sweep`` -- the OMR10 UI judge sweep entry point.
- ``_governance_sweep`` -- the OMR11 governance sweep entry point.
- ``_model_client_factory`` -- threaded into all sweeps.
- ``_harness_root`` -- resolves harness/ for the J5 false-reject backlog.

Exit codes:
    0 -- success
    2 -- operator error (reserved)
    1 -- internal error (sweep raised, IO)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from void_furnace import github as _github_module
from void_furnace.config import Config
from void_furnace.cost import CostLedger
from void_furnace.harness import loader as _harness_loader
from void_furnace.judges import governance_compliance as _governance_compliance
from void_furnace.judges import triage_judge as _triage_judge
from void_furnace.judges import ui_visual_judge as _ui_visual_judge
from void_furnace.state import State

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------- #
# Dependency-injection seams
#
# Tests monkeypatch the *module-level* names so cmd_run routes through
# stubs without an explicit factory kwarg per call. Production code never
# touches these globals -- the defaults are the real implementations.
#
#   _github                -- the real github module (fake gh in tests).
#   _sweep                 -- the J3 sweep entry point.
#   _model_client_factory  -- threaded into the sweep -> classify so a test
#                             can inject canned verdicts; None -> classify's
#                             production default (Sonnet 4.6 via OAuth).
#   _harness_root          -- resolves the harness/ dir for the J5
#                             false-reject backlog. Honors VF_HARNESS_DIR
#                             so the integration test stays hermetic
#                             (points it at a tmp dir, never the real repo).
# --------------------------------------------------------------------- #


_github: Any = _github_module
_sweep: Callable[..., dict[str, int]] = _triage_judge.sweep
_ui_sweep: Callable[..., dict[str, int]] = _ui_visual_judge.sweep
_governance_sweep: Callable[..., dict[str, int]] = _governance_compliance.sweep
_model_client_factory: Callable[[], Any] | None = None
_harness_root: Callable[[], Path] = _harness_loader.harness_root


def _print_err(msg: str) -> None:
    """Emit an operator-facing error line to stderr."""
    print(f"error: {msg}", file=sys.stderr)


# --------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------- #


def cmd_run(_args: argparse.Namespace) -> int:
    """Run one idempotent needs-human triage sweep over the target repo.

    Builds the runtime :class:`Config`, opens the state store, and invokes
    the J3 sweep (classify + persist a verdict per un-triaged
    ``factory:needs-human`` issue; idempotent on unchanged PR heads). The
    per-outcome counts are printed as a JSON object on stdout so the
    launcher / Health page can parse them.

    ROUTING (J4/J5): mis_scope verdicts post a re-scope comment; false_reject
    verdicts write a holdout-safe finding to the ``harness/false_rejects/``
    backlog (resolved via :data:`_harness_root`, which honors
    ``VF_HARNESS_DIR`` so the integration test points it at a tmp dir).
    Returns 1 on any internal error so a failed sweep surfaces a non-zero
    exit.
    """
    config = Config.from_env()
    config.ensure_dirs()
    ledger = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
    false_reject_backlog_dir = _harness_root() / "false_rejects"

    try:
        with State(config.db_path) as state:
            counts = _sweep(
                state,
                _github,
                config.target_repo,
                model_client_factory=_model_client_factory,
                cost_ledger=ledger,
                false_reject_backlog_dir=false_reject_backlog_dir,
            )
    except Exception as exc:  # noqa: BLE001 -- surface any internal failure to the operator
        _print_err(f"triage-judge sweep failed: {exc}")
        logger.warning("judges.cli.sweep_failed", extra={"error": str(exc)})
        return 1

    print(json.dumps(counts))
    return 0


# --------------------------------------------------------------------- #
# ui-judge run (Phase OMR Step 10)
# --------------------------------------------------------------------- #


def cmd_ui_judge_run(_args: argparse.Namespace) -> int:
    """Run one idempotent VL UI judge sweep over recently-merged PRs.

    Builds the runtime :class:`Config`, opens the state store, and invokes
    the OMR10 sweep (gather screenshots -> classify -> persist a ui_verdict
    per un-judged merged PR; idempotent on unchanged PR heads).

    ``target_repo_path`` is resolved from ``VF_TARGET_REPO_PATH`` env var,
    falling back to a sibling ``void_furnace_calc`` directory next to
    ``config.repo_root``. ``MISSION.md`` is read from
    ``target_repo_path/MISSION.md``.

    Screenshot output is stored under
    ``config.runs_dir / "ui-judge-screenshots"``.

    The per-outcome counts are printed as a JSON object on stdout so the
    launcher / Health page can parse them. Returns 1 on any internal error.
    """
    import os

    config = Config.from_env()
    config.ensure_dirs()
    ledger = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)

    # Resolve target repo path. Prefer explicit env override; fall back to
    # the sibling directory next to repo_root (the standard substrate layout:
    # /home/factory/void_furnace_calc adjacent to /home/factory/void_furnace).
    target_repo_path_str = os.environ.get("VF_TARGET_REPO_PATH", "")
    if target_repo_path_str:
        target_repo_path = Path(target_repo_path_str)
    else:
        target_repo_path = config.repo_root.parent / "void_furnace_calc"

    mission_path = target_repo_path / "MISSION.md"
    out_dir_root = config.runs_dir / "ui-judge-screenshots"

    try:
        with State(config.db_path) as state:
            counts = _ui_sweep(
                state,
                _github,
                config.target_repo,
                target_repo_path=target_repo_path,
                mission_path=mission_path,
                out_dir_root=out_dir_root,
                model_client_factory=_model_client_factory,
                cost_ledger=ledger,
            )
    except Exception as exc:  # noqa: BLE001 -- surface any internal failure to the operator
        _print_err(f"ui-judge sweep failed: {exc}")
        logger.warning("judges.cli.ui_sweep_failed", extra={"error": str(exc)})
        return 1

    print(json.dumps(counts))
    return 0


# --------------------------------------------------------------------- #
# governance-judge run (Phase OMR Step 11)
# --------------------------------------------------------------------- #


def cmd_governance_judge_run(_args: argparse.Namespace) -> int:
    """Run one idempotent governance-compliance sweep over recently-merged PRs.

    Builds the runtime :class:`Config`, opens the state store, and invokes
    the OMR11 sweep (gather diff -> classify -> persist a governance_verdict
    per un-judged merged PR; idempotent on unchanged PR heads).

    ``target_repo_path`` is resolved from ``VF_TARGET_REPO_PATH`` env var,
    falling back to a sibling ``void_furnace_calc`` directory next to
    ``config.repo_root``. ``FACTORY_RULES.md`` and ``MISSION.md`` are read
    from ``target_repo_path``.

    The per-outcome counts are printed as a JSON object on stdout so the
    launcher / Health page can parse them. Returns 1 on any internal error.
    """
    import os

    config = Config.from_env()
    config.ensure_dirs()
    ledger = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)

    # Resolve target repo path. Prefer explicit env override; fall back to
    # the sibling directory next to repo_root (the standard substrate layout:
    # /home/factory/void_furnace_calc adjacent to /home/factory/void_furnace).
    target_repo_path_str = os.environ.get("VF_TARGET_REPO_PATH", "")
    if target_repo_path_str:
        target_repo_path = Path(target_repo_path_str)
    else:
        target_repo_path = config.repo_root.parent / "void_furnace_calc"

    try:
        with State(config.db_path) as state:
            counts = _governance_sweep(
                state,
                _github,
                config.target_repo,
                target_repo_path=target_repo_path,
                model_client_factory=_model_client_factory,
                cost_ledger=ledger,
            )
    except Exception as exc:  # noqa: BLE001 -- surface any internal failure to the operator
        _print_err(f"governance-judge sweep failed: {exc}")
        logger.warning("judges.cli.governance_sweep_failed", extra={"error": str(exc)})
        return 1

    print(json.dumps(counts))
    return 0


# --------------------------------------------------------------------- #
# Parser registration
# --------------------------------------------------------------------- #


def register_subparsers(parent: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach judge subcommand groups + their ``run`` sub-subcommands.

    Registers:
    - ``triage-judge run`` -- J3 needs-human triage sweep
    - ``ui-judge run`` -- OMR10 VL UI judge sweep
    - ``governance-judge run`` -- OMR11 governance-compliance sweep

    Called from :func:`void_furnace.main.build_parser` next to the
    ``autoresearch`` / ``harness`` / ``benchmark`` subparsers.
    """
    tj_p = parent.add_parser(
        "triage-judge",
        help="Needs-human triage judge: classify + persist a verdict per escalation",
    )
    tj_sub = tj_p.add_subparsers(dest="subcmd", required=True)

    run = tj_sub.add_parser(
        "run",
        help=(
            "Run one idempotent sweep: classify + persist a triage verdict for every "
            "un-triaged factory:needs-human issue (no routing -- that arrives in J4/J5)"
        ),
    )
    run.set_defaults(func=cmd_run)

    # Phase OMR Step 10: VL UI judge
    uj_p = parent.add_parser(
        "ui-judge",
        help="VL UI judge: screenshot the calc UI and judge layout/usability vs MISSION",
    )
    uj_sub = uj_p.add_subparsers(dest="subcmd", required=True)

    ui_run = uj_sub.add_parser(
        "run",
        help=(
            "Run one idempotent sweep: gather screenshots + classify + persist a "
            "ui_verdict for every recently-merged PR that lacks one"
        ),
    )
    ui_run.set_defaults(func=cmd_ui_judge_run)

    # Phase OMR Step 11: governance-compliance judge
    gj_p = parent.add_parser(
        "governance-judge",
        help=(
            "Governance-compliance judge: evaluate PR diffs vs FACTORY_RULES.md / "
            "MISSION.md / protected-files allowlist"
        ),
    )
    gj_sub = gj_p.add_subparsers(dest="subcmd", required=True)

    gov_run = gj_sub.add_parser(
        "run",
        help=(
            "Run one idempotent sweep: gather diff + classify + persist a "
            "governance_verdict for every recently-merged PR that lacks one"
        ),
    )
    gov_run.set_defaults(func=cmd_governance_judge_run)


__all__ = ["cmd_governance_judge_run", "cmd_run", "cmd_ui_judge_run", "register_subparsers"]
