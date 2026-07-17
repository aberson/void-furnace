"""Subprocess-wrapper service driving Phase B break-glass UI buttons.

Three operator write-actions:

* :func:`escalate_issue` — compose ``gh`` helpers to flip an issue's
  ``factory:*`` label to ``factory:needs-human``, post a justification
  comment, and append an audit row to
  :class:`~void_furnace.operator_overrides.OperatorOverridesLedger`.
* :func:`pause_factory` / :func:`resume_factory` — invoke
  ``sudo /bin/systemctl disable|enable --now void_furnace.timer`` and
  append a pause / resume audit row.
* :func:`is_factory_paused` — boolean read of
  ``systemctl is-active void_furnace.timer``. Systemctl is the source
  of truth for "is the factory paused"; the ledger is for the "why".
  Uses ``is-active`` not ``is-enabled`` because the existing factory
  sudoers grants NOPASSWD on ``is-active`` only; ``disable --now`` /
  ``enable --now`` flip both flags together, so the observable boolean
  is equivalent for pause/resume semantics.

**Plan deviation (documented).** ``documentation/archive/plans/phase-break-glass-controls.md``
§B2 said "extend ``github.py`` with ``comment_issue``". That helper
already exists under the name :func:`void_furnace.github.comment`
(``src/void_furnace/github.py`` line 295), so this service reuses
the existing function and the plan's text was slightly mis-stated.
No new wrapper added — fewer near-duplicate helpers, one canonical
``comment()`` callsite.

**KDD-13.** All subprocess invocations use ``args=[...]`` list with
``shell=False``. The caller-controlled ``reason`` string flows ONLY
into the GitHub comment body (Markdown-quoted) and the ledger row
(JSON-encoded by :func:`json.dumps`); never into a subprocess arg.

**Whitespace-bypass mitigation** (plan §9 Risks). Reason validation
runs at the service entry point BEFORE any subprocess call, in
addition to the ledger's own validator. Empty / whitespace-only
reasons raise ``ValueError`` before any GitHub state changes.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime

from void_furnace import github
from void_furnace.operator_overrides import (
    OperatorOverridesLedger,
    validate_reason,
)

logger = logging.getLogger(__name__)


_TERMINAL_LABELS: frozenset[str] = frozenset(
    {
        "factory:needs-human",
        "factory:approved",
        "factory:closed",
    }
)


@dataclass(frozen=True, kw_only=True)
class EscalateResult:
    """Successful escalation record.

    ``comment_url`` is currently always ``None`` because
    :func:`void_furnace.github.comment` does not return the comment
    URL. Surfaced as an optional field so a future github-helper
    extension can populate it without breaking the dataclass shape.
    """

    issue_number: int
    repo: str
    prev_label: str
    new_label: str
    comment_url: str | None
    ledger_row_ulid: str


@dataclass(frozen=True, kw_only=True)
class PauseResult:
    """Successful pause record.

    ``systemctl_action`` is the literal verb invoked (``"disable"``).
    Mirroring :class:`ResumeResult` for symmetric introspection.
    """

    ledger_row_ulid: str
    systemctl_action: str


@dataclass(frozen=True, kw_only=True)
class ResumeResult:
    """Successful resume record (``systemctl_action="enable"``)."""

    ledger_row_ulid: str
    systemctl_action: str


class OperatorActionError(Exception):
    """Base class for operator-action failures."""


class EscalateError(OperatorActionError):
    """``gh`` helper failed, OR the ledger write failed AFTER GitHub state had already changed."""


class PauseError(OperatorActionError):
    """``sudo systemctl disable --now void_furnace.timer`` failed."""


class ResumeError(OperatorActionError):
    """``sudo systemctl enable --now void_furnace.timer`` failed."""


class GhUnavailable(OperatorActionError):
    """``gh`` binary is not on PATH (or ``gh_bin`` doesn't resolve)."""


class SystemctlUnavailable(OperatorActionError):
    """``sudo`` or ``systemctl`` binary is not on PATH."""


class InvalidLabelTransitionError(OperatorActionError):
    """Caller tried to escalate an issue whose current label is already terminal."""


def _format_escalation_comment(reason: str) -> str:
    """Build the Markdown comment body for an escalation.

    Pure function for easier testability. ``reason`` is embedded
    verbatim — the ledger and the GitHub comment both render
    operator-supplied text. No subprocess interpolation.
    """
    iso_ts = datetime.now(UTC).isoformat()
    return (
        "## Operator override: escalated to needs-human\n"
        "\n"
        f"**Reason:** {reason}\n"
        "\n"
        f"_Posted via void_furnace operator UI by `operator` at {iso_ts}._\n"
    )


def escalate_issue(
    *,
    repo: str,
    issue_number: int,
    current_label: str,
    reason: str,
    ledger: OperatorOverridesLedger,
    gh_bin: str = "gh",
) -> EscalateResult:
    """Flip an issue's ``factory:*`` label to ``factory:needs-human``.

    Order of operations:

    1. Reject empty / whitespace-only ``current_label`` (raises
       :class:`InvalidLabelTransitionError` BEFORE any subprocess call --
       defense-in-depth for the page-side unlabeled-issue guard).
    2. Reject already-terminal labels (raises
       :class:`InvalidLabelTransitionError` BEFORE any subprocess call).
    3. Validate ``reason`` (raises :class:`ValueError` via the ledger's
       :func:`validate_reason`, before any subprocess call).
    4. ``shutil.which(gh_bin)`` — raises :class:`GhUnavailable` early.
    5. ``github.add_label(repo, issue_number, "factory:needs-human")``.
    6. ``github.remove_label(repo, issue_number, current_label)``.
    7. ``github.comment(repo, issue_number, <markdown body>)``.
    8. ``ledger.record_escalation(...)``. If THIS raises (e.g. disk
       full / read-only fs) AFTER GitHub state has already changed,
       wrap in :class:`EscalateError` with a "ledger append failed
       AFTER github state change" marker so the UI can surface the
       drift.

    Args:
        repo: ``<owner>/<repo>`` slug, e.g. ``aberson/void_furnace_calc``.
        issue_number: Issue number on ``repo``.
        current_label: The ``factory:*`` label the issue is currently in
            (e.g. ``factory:triaging``). Used to compute the
            ``remove_label`` call and persisted as ``prev_label`` on
            the ledger row.
        reason: Non-empty justification text. Persisted to the ledger
            and rendered into the GitHub comment body.
        ledger: :class:`OperatorOverridesLedger` instance to append the
            audit row to.
        gh_bin: Path to or name of the ``gh`` binary. Resolved via
            :func:`shutil.which`; if unavailable, raises
            :class:`GhUnavailable` BEFORE invoking any helper.

    Returns:
        :class:`EscalateResult` on success.

    Raises:
        InvalidLabelTransitionError: ``current_label`` is empty /
            whitespace-only, OR is one of the already-terminal states.
        ValueError: ``reason`` is empty / whitespace-only.
        GhUnavailable: ``gh`` not on PATH.
        EscalateError: any of the three ``gh`` calls exited non-zero,
            OR the ledger append failed after GitHub state changed.
    """
    # Defense-in-depth: reject empty/whitespace ``current_label`` BEFORE
    # any subprocess call. The page-side guard (Flow.py) also short-
    # circuits unlabeled issues to the "no actions available" branch,
    # but this raise protects future callers that bypass the page (the
    # empty string would otherwise pass the _TERMINAL_LABELS check and
    # crash mid-way on ``github.remove_label(repo, n, "")``, leaving
    # the issue in a partial state: ``factory:needs-human`` added but
    # the empty remove_label failure aborts before the comment + ledger
    # append).
    if not current_label.strip():
        raise InvalidLabelTransitionError(f"cannot escalate from empty label {current_label!r}")

    if current_label in _TERMINAL_LABELS:
        raise InvalidLabelTransitionError(
            f"cannot escalate from {current_label!r} (already terminal)"
        )

    # Validate reason BEFORE any subprocess call. The ledger's
    # ``record_escalation`` validates again, but failing fast keeps
    # GitHub state unchanged when the operator submits an empty
    # reason. Whitespace-bypass mitigation per plan §9.
    validate_reason(reason)

    if shutil.which(gh_bin) is None:
        raise GhUnavailable(f"gh binary not on PATH (looked for {gh_bin!r})")

    new_label = "factory:needs-human"
    try:
        github.add_label(repo, issue_number, new_label)
    except subprocess.TimeoutExpired as exc:
        raise EscalateError(f"gh add-label timed out: {exc}") from exc
    except subprocess.CalledProcessError as exc:  # pragma: no cover (defensive)
        raise EscalateError(f"gh add-label failed (exit {exc.returncode}): {exc.stderr}") from exc
    except github.GhError as exc:
        raise EscalateError(f"gh add-label failed: {exc}") from exc

    try:
        github.remove_label(repo, issue_number, current_label)
    except subprocess.TimeoutExpired as exc:
        raise EscalateError(f"gh remove-label timed out: {exc}") from exc
    except subprocess.CalledProcessError as exc:  # pragma: no cover (defensive)
        raise EscalateError(
            f"gh remove-label failed (exit {exc.returncode}): {exc.stderr}"
        ) from exc
    except github.GhError as exc:
        raise EscalateError(f"gh remove-label failed: {exc}") from exc

    body = _format_escalation_comment(reason)
    try:
        github.comment(repo, issue_number, body)
    except subprocess.TimeoutExpired as exc:
        raise EscalateError(f"gh comment timed out: {exc}") from exc
    except subprocess.CalledProcessError as exc:  # pragma: no cover (defensive)
        raise EscalateError(f"gh comment failed (exit {exc.returncode}): {exc.stderr}") from exc
    except github.GhError as exc:
        raise EscalateError(f"gh comment failed: {exc}") from exc

    try:
        row = ledger.record_escalation(
            issue_number=issue_number,
            repo=repo,
            prev_label=current_label,
            reason=reason,
        )
    except (OSError, ValueError) as exc:
        # GitHub state HAS already changed at this point. Log loudly
        # and surface the drift to the UI -- the operator needs to
        # know the audit trail is incomplete.
        logger.warning(
            "operator_actions.ledger_append_failed_after_github_change",
            extra={
                "repo": repo,
                "issue_number": issue_number,
                "error": str(exc),
            },
        )
        raise EscalateError(f"ledger append failed AFTER github state change: {exc}") from exc

    return EscalateResult(
        issue_number=issue_number,
        repo=repo,
        prev_label=current_label,
        new_label=new_label,
        comment_url=None,
        ledger_row_ulid=row.ulid,
    )


def _run_systemctl(
    *,
    action: str,
    sudo_bin: str,
    systemctl_bin: str,
    timeout_s: int,
) -> subprocess.CompletedProcess[str]:
    """Run ``sudo -n <systemctl_bin> <action> --now void_furnace.timer``.

    Caller passes ``action="disable"`` (pause) or ``"enable"`` (resume).
    Pre-flight :func:`shutil.which` checks raise
    :class:`SystemctlUnavailable` BEFORE subprocess.run is reached.
    """
    if shutil.which(sudo_bin) is None:
        raise SystemctlUnavailable(f"sudo binary not on PATH (looked for {sudo_bin!r})")
    if shutil.which(systemctl_bin) is None:
        raise SystemctlUnavailable(f"systemctl binary not at {systemctl_bin!r}")

    args = [
        sudo_bin,
        "-n",
        systemctl_bin,
        action,
        "--now",
        "void_furnace.timer",
    ]
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=timeout_s,
    )


def pause_factory(
    *,
    reason: str,
    ledger: OperatorOverridesLedger,
    sudo_bin: str = "sudo",
    systemctl_bin: str = "/bin/systemctl",
    timeout_s: int = 10,
) -> PauseResult:
    """Disable the ``void_furnace.timer`` systemd unit.

    Order: validate reason → ``shutil.which`` check → ``sudo -n
    /bin/systemctl disable --now void_furnace.timer`` → ledger append.

    ``-n`` makes ``sudo`` fail fast (exit 1) if no password is cached.
    The Phase B0 sudoers entry should make this a no-prompt call.

    Returns:
        :class:`PauseResult` with the ledger row's ULID and the literal
        ``"disable"`` action verb.

    Raises:
        ValueError: ``reason`` is empty / whitespace-only.
        SystemctlUnavailable: ``sudo`` or ``systemctl`` not on PATH.
        PauseError: ``systemctl disable`` exited non-zero or timed out.
    """
    validate_reason(reason)

    try:
        result = _run_systemctl(
            action="disable",
            sudo_bin=sudo_bin,
            systemctl_bin=systemctl_bin,
            timeout_s=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise PauseError(f"sudo systemctl disable timed out after {timeout_s}s: {exc}") from exc

    if result.returncode != 0:
        raise PauseError(
            f"sudo systemctl disable failed (exit {result.returncode}): {result.stderr.strip()}"
        )

    row = ledger.record_pause(reason=reason)
    return PauseResult(
        ledger_row_ulid=row.ulid,
        systemctl_action="disable",
    )


def resume_factory(
    *,
    reason: str,
    ledger: OperatorOverridesLedger,
    sudo_bin: str = "sudo",
    systemctl_bin: str = "/bin/systemctl",
    timeout_s: int = 10,
) -> ResumeResult:
    """Enable the ``void_furnace.timer`` systemd unit.

    Mirror of :func:`pause_factory` with ``action="enable"``.
    """
    validate_reason(reason)

    try:
        result = _run_systemctl(
            action="enable",
            sudo_bin=sudo_bin,
            systemctl_bin=systemctl_bin,
            timeout_s=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise ResumeError(f"sudo systemctl enable timed out after {timeout_s}s: {exc}") from exc

    if result.returncode != 0:
        raise ResumeError(
            f"sudo systemctl enable failed (exit {result.returncode}): {result.stderr.strip()}"
        )

    row = ledger.record_resume(reason=reason)
    return ResumeResult(
        ledger_row_ulid=row.ulid,
        systemctl_action="enable",
    )


def is_factory_paused(
    *,
    sudo_bin: str = "sudo",
    systemctl_bin: str = "/bin/systemctl",
    timeout_s: int = 5,
) -> bool:
    """Return ``True`` iff ``void_furnace.timer`` is not active.

    Maps to ``sudo -n <systemctl_bin> is-active void_furnace.timer``:

    * Exit 0 → timer active (running, scheduled) → return ``False`` (NOT paused).
    * Exit non-zero → timer inactive OR sudo/systemctl unavailable OR
      timeout → return ``True`` (assume paused).

    Uses ``is-active`` (not ``is-enabled``) because the existing factory
    sudoers grants NOPASSWD on ``is-active`` only. ``systemctl disable
    --now <timer>`` clears both ``is-enabled`` AND ``is-active``; the
    inverse is true for ``enable --now``. So both verbs answer the same
    question for our pause/resume semantics, and using ``is-active``
    avoids extending sudoers further.

    **Source-of-truth contract** (plan §D6). When the JSONL ledger and
    ``systemctl`` disagree, this function — i.e. ``systemctl`` — is the
    boolean source of truth. The JSONL is for the "why" (operator
    reason). Callers should render the boolean from THIS function and
    the most-recent reason from :meth:`OperatorOverridesLedger.latest_pause`.

    **Fail direction** (assume-paused on uncertainty). Any
    :class:`OSError` (covers ``FileNotFoundError`` / ``PermissionError``)
    or :class:`subprocess.SubprocessError` (covers ``TimeoutExpired`` /
    ``CalledProcessError``) returns ``True`` — the UI banner can warn
    separately if it needs to distinguish "definitely paused" from
    "we don't know". Default "assume paused" prevents the banner from
    saying "factory running" when in fact we couldn't tell —
    safer-for-banner direction.
    """
    try:
        if shutil.which(sudo_bin) is None or shutil.which(systemctl_bin) is None:
            return True
        args = [
            sudo_bin,
            "-n",
            systemctl_bin,
            "is-active",
            "void_furnace.timer",
        ]
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "operator_actions.is_factory_paused.subprocess_error",
            extra={"error": str(exc)},
        )
        return True
    # exit 0  -> enabled  -> NOT paused -> False
    # exit !=0 -> disabled -> paused     -> True
    return result.returncode != 0
