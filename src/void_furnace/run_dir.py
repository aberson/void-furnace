"""Run-directory artifact writer (H1 / master_plan.md:146-158).

Ownership contract (LOAD-BEARING -- do not relax without updating
master_plan.md and `cost.py`):

  - This module exclusively owns ``meta.json``, ``prompts/`` (one file
    per role), ``transcripts/`` (one ``.log`` per role), and
    ``exit_codes.json`` inside ``runs/<run_id>/``.
  - ``cost.py`` (``CostLedger.record``) exclusively owns ``cost.json``.
  - There are NO shared files between the two writers, so the atomic
    ``open + os.replace`` pattern below cannot contend with the cost
    ledger's writes.
  - ``clone/`` is owned by the coder + validator workflows (fresh git
    clone per run, KDD-7); this module never touches it.

POSIX-only assumption (documented for substrate-tier readers):

  - The run-dir tree lives at ``/var/lib/void_furnace/runs/`` on the
    WSL2 substrate. The atomic-update pattern below uses
    ``os.replace(tmp, target)`` which is POSIX-atomic on the SAME
    filesystem. Tests use ``pytest``'s ``tmp_path`` fixture so they pass
    on Windows hosts too, but production correctness assumes Linux
    filesystem semantics.

Mid-run vs complete-run state (recovery contract):

  - ``meta.json`` is written at ``init()`` time with the four
    start-fields populated (``run_id``, ``issue_number``, ``role``,
    ``started_at``); the end-fields (``ended_at``, ``exit_code``,
    ``killed``, ``duration_s``) are filled in at ``finalize()`` time.
  - Mid-run readers (recovery sweep case 1) see ``ended_at is None``
    and interpret that as a stranded run.
  - ``exit_codes.json`` is mid-run-tolerant: keys appear only after
    their step completes. ``update_exit_codes`` is an atomic merge --
    it reads the existing file (if any), updates the supplied keys, and
    re-writes atomically.

KDD-13: this module does no subprocess work. The substrate concerns are
filesystem-only.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# Separator inserted between stdout and stderr in transcripts/<role>.log.
# Chosen to be: (a) trivially unambiguous in a tail / grep; (b) not a
# substring that claude or our own log-formatter would emit.
_TRANSCRIPT_SEPARATOR = "\n----- STDERR -----\n"


def _utc_now_iso() -> str:
    """Return the current UTC instant in ISO8601 format (Z-suffix style)."""
    return datetime.now(UTC).isoformat()


def _atomic_write_text(target: Path, text: str) -> None:
    """Write ``text`` to ``target`` atomically (POSIX rename semantics).

    Writes to ``<target>.tmp`` in the same directory, then ``os.replace``
    to the final name. ``os.replace`` is atomic on POSIX same-filesystem
    operations -- the recovery sweep cannot observe a half-written
    ``meta.json`` mid-rename. On ``os.replace`` failure (e.g. ENOSPC,
    EPERM mid-call), the ``.tmp`` sidecar is unlinked so it doesn't
    linger as orphan litter for the next recovery sweep.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.replace(tmp, target)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_json(target: Path, obj: dict[str, Any]) -> None:
    _atomic_write_text(target, json.dumps(obj, indent=2, sort_keys=True) + "\n")


def _read_json_safe(path: Path) -> dict[str, Any]:
    """Read a JSON object file, returning ``{}`` on any failure.

    Used by the merge paths so that a missing or partially-corrupted
    file does not break the next update.
    """
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("run_dir.read_failed", extra={"path": str(path), "error": str(exc)})
        return {}
    if not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning(
            "run_dir.parse_failed",
            extra={"path": str(path), "error": str(exc)},
        )
        return {}
    if not isinstance(obj, dict):
        return {}
    return obj


@dataclass(frozen=True)
class RunDir:
    """Handle to a single ``runs/<run_id>/`` directory.

    Construct via :func:`init` (which writes the initial ``meta.json``);
    do NOT instantiate directly in workflow code unless you're certain
    the directory already exists.
    """

    path: Path
    run_id: str

    # ------------------------------------------------------------------
    # File-path properties (so workflow code never reaches into the
    # internals)
    # ------------------------------------------------------------------

    @property
    def meta_path(self) -> Path:
        return self.path / "meta.json"

    @property
    def exit_codes_path(self) -> Path:
        return self.path / "exit_codes.json"

    @property
    def prompts_dir(self) -> Path:
        return self.path / "prompts"

    @property
    def transcripts_dir(self) -> Path:
        return self.path / "transcripts"

    def prompt_path(self, role: str) -> Path:
        return self.prompts_dir / f"{role}.txt"

    def transcript_path(self, role: str) -> Path:
        return self.transcripts_dir / f"{role}.log"

    # ------------------------------------------------------------------
    # Writers
    # ------------------------------------------------------------------

    def write_prompt(self, role: str, text: str) -> None:
        """Persist the exact prompt sent to ``role``'s subprocess.

        Written BEFORE the subprocess invocation so the prompt survives
        any crash. One file per role under ``prompts/``. Routed through
        :func:`_atomic_write_text` so a partial write cannot leave a
        half-formed prompt for a recovery-sweep reader.
        """
        _atomic_write_text(self.prompt_path(role), text)

    def write_transcript(self, role: str, stdout: str, stderr: str) -> None:
        """Persist raw stdout+stderr for ``role``'s subprocess.

        Concatenated with a clear separator marker between the two
        streams (see ``_TRANSCRIPT_SEPARATOR``). One ``.log`` per role
        under ``transcripts/``. Written after the subprocess returns.
        """
        target = self.transcript_path(role)
        target.parent.mkdir(parents=True, exist_ok=True)
        body = stdout + _TRANSCRIPT_SEPARATOR + stderr
        target.write_text(body, encoding="utf-8")

    def update_exit_codes(self, mapping: dict[str, int]) -> None:
        """Atomically merge ``mapping`` into ``exit_codes.json``.

        Existing keys are preserved unless overwritten in ``mapping``;
        new keys are added. Validator workflows call this once per gate
        plus once for the validator role itself.

        Atomic write of the file, not atomic read-modify-write across
        concurrent processes. The contract is single-writer-per-run_id
        (one role workflow per run); callers are expected to honor it.
        """
        existing = _read_json_safe(self.exit_codes_path)
        for k, v in mapping.items():
            existing[k] = int(v)
        _atomic_write_json(self.exit_codes_path, existing)

    def finalize(
        self,
        *,
        ended_at: str | None = None,
        exit_code: int | None = None,
        killed: bool = False,
        duration_s: float | None = None,
    ) -> None:
        """Atomically merge end-of-run fields into ``meta.json``.

        Reads the existing meta (written by :func:`init`), overlays the
        provided fields, and re-writes atomically. Missing kwargs
        default to ``None`` / ``False`` so callers can finalize partial
        state if they need to (e.g. validator's NO_LINKED_ISSUE path
        which returns before any subprocess invocation).

        Atomic write of the file, not atomic read-modify-write across
        concurrent processes. The contract is single-writer-per-run_id
        (one role workflow per run); callers are expected to honor it.
        """
        existing = _read_json_safe(self.meta_path)
        if ended_at is None:
            ended_at = _utc_now_iso()
        existing["ended_at"] = ended_at
        existing["exit_code"] = exit_code
        existing["killed"] = bool(killed)
        existing["duration_s"] = duration_s
        _atomic_write_json(self.meta_path, existing)

    def update_meta(self, fields: dict[str, Any]) -> None:
        """Atomically merge caller-supplied ``fields`` into ``meta.json``.

        Read-overlay-write with the same POSIX-atomic discipline as
        :meth:`finalize`, but for arbitrary forensic keys the workflow
        wants durable in ``meta.json`` mid-run rather than at finalize
        time. Used by the coder to persist ``tick_start_sha`` (the head it
        began a fix from) + ``coder_no_diff`` (the H3 no-diff marker) so a
        LATER tick can cheaply detect a stale-feedback repeat (an unchanged
        PR head that already produced no_diff) without re-running the
        subprocess -- see ``workflows.coder._prior_no_diff_attempt_on_head``.

        Single-writer-per-run_id contract applies (one role workflow per
        run); callers own their run's meta. Start/end fields written by
        :func:`init` / :meth:`finalize` are preserved unless a key here
        overwrites them.
        """
        existing = _read_json_safe(self.meta_path)
        existing.update(dict(fields))
        _atomic_write_json(self.meta_path, existing)


def init(
    runs_dir: Path,
    run_id: str,
    issue_number: int,
    role: str,
    *,
    started_at: str | None = None,
    iteration_id: int | None = None,
) -> RunDir:
    """Create ``runs_dir / run_id`` and write the initial ``meta.json``.

    Idempotent on re-entry: if ``meta.json`` already exists we OVERWRITE
    only the start-fields (``run_id``, ``issue_number``, ``role``,
    ``started_at``, ``iteration_id``) and preserve any end-fields the
    previous call wrote. This matches the validator workflow's
    CI-pending re-tick pattern -- each tick gets a fresh ``run_id`` per
    KDD-7, but a buggy retry MUST not lose ``ended_at`` from a prior
    finalize.

    Creates ``prompts/`` and ``transcripts/`` subdirs eagerly so writes
    later in the workflow don't race ``mkdir -p`` with the cost ledger
    (cost.py also calls ``mkdir(parents=True, exist_ok=True)`` on the
    run dir, but never on the subdirs).

    The ``runs_dir`` parameter name matches ``Config.runs_dir`` and
    ``cost.CostLedger``'s vocabulary -- the same Path object is passed
    around the codebase, so the API uses one consistent name.

    ``iteration_id`` (V2 Phase A) is the open-iteration id read by the
    orchestrator at tick start; ``None`` means the tick was running
    without an enclosing iteration. Unlike cost.py's ledger row (which
    OMITS the field when None), meta.json always carries the key so
    downstream readers (flow_state, recovery sweep) don't have to
    special-case missing keys -- same convention as the other start
    fields above.
    """
    if started_at is None:
        started_at = _utc_now_iso()
    run_path = runs_dir / run_id
    run_path.mkdir(parents=True, exist_ok=True)
    (run_path / "prompts").mkdir(parents=True, exist_ok=True)
    (run_path / "transcripts").mkdir(parents=True, exist_ok=True)

    handle = RunDir(path=run_path, run_id=run_id)
    existing = _read_json_safe(handle.meta_path)
    existing.update(
        {
            "run_id": run_id,
            "issue_number": int(issue_number),
            "role": role,
            "started_at": started_at,
            "iteration_id": int(iteration_id) if iteration_id is not None else None,
        }
    )
    # First-write defaults for end-fields so consumers don't have to
    # special-case missing keys; finalize() overwrites them on completion.
    existing.setdefault("ended_at", None)
    existing.setdefault("exit_code", None)
    existing.setdefault("killed", False)
    existing.setdefault("duration_s", None)
    _atomic_write_json(handle.meta_path, existing)
    return handle


def load(runs_dir: Path, run_id: str) -> RunDir | None:
    """Return a ``RunDir`` handle for an existing run-dir.

    Returns ``None`` if ``meta.json`` is missing -- the canonical check
    for "this directory was created by ``init``" (vs. an arbitrary path
    masquerading as a run dir).
    """
    run_path = runs_dir / run_id
    if not (run_path / "meta.json").exists():
        return None
    return RunDir(path=run_path, run_id=run_id)


def read_meta(runs_dir: Path, run_id: str) -> dict[str, Any]:
    """Read ``runs/<run_id>/meta.json`` as a dict, or ``{}`` if absent.

    Convenience for recovery.py and any other read-only consumer that
    doesn't need a ``RunDir`` handle.
    """
    return _read_json_safe(runs_dir / run_id / "meta.json")


__all__ = ["RunDir", "init", "load", "read_meta"]
