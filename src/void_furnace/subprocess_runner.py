"""Wraps `claude` subprocess invocations with the SIGTERM->SIGKILL kill chain.

KDD-13: every subprocess call uses `args=[...], shell=False`.

Token-usage extraction (verified Step 1.1 against claude CLI 2.1.138):
the CLI emits a JSON envelope when `--output-format json` is passed,
including a `usage` block with `input_tokens`, `output_tokens`,
`cache_read_input_tokens`. We parse that on success; on any parse
failure we fall back to a word-count×1.3 estimator so the budget gate
has a non-null signal from day one.

The `RoleResult.killed` flag is True iff the kill chain fired (SIGTERM
or SIGKILL), regardless of whether the child actually exited cleanly
afterwards. Raises `SubprocessUnkillable` only if both SIGTERM and
SIGKILL fail to terminate the child within their timeouts.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
from pathlib import Path

from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

logger = logging.getLogger(__name__)

# ANSI / CSI escape sequences. ``ollama run`` renders to a TTY even when its
# stdout is captured to a pipe, interleaving cursor-move / erase-line control
# codes (e.g. ``ESC[6D ESC[K``) into the response text. Left in place these can
# break line-anchored verdict regexes downstream -- the triage / validator
# parsers regex over ``RoleResult.stdout``. We strip them in the local-model
# capture path only; the claude path returns a JSON envelope and is unaffected.
# (Phase OSS Step 11 finding -- see
# documentation/investigations/open-model-benchmark.md.)
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def _strip_ansi(text: str) -> str:
    """Remove ANSI / CSI escape sequences from captured local-model output."""
    return _ANSI_ESCAPE_RE.sub("", text)


class SubprocessUnkillable(Exception):
    """Raised when a claude subprocess refuses both SIGTERM and SIGKILL."""


class LocalModelUnavailable(Exception):
    """Raised when the local-model runner cannot reach the configured
    ``ollama`` binary or model. Callers (R6 retro workflow) should
    catch this and emit a visible artifact (``retro_skipped.md``)
    rather than crashing iteration teardown.
    """


# Default kill-chain timing (overridable per call for tests).
DEFAULT_SIGTERM_GRACE_S: float = 30.0
DEFAULT_SIGKILL_GRACE_S: float = 5.0


def _estimate_tokens(text: str) -> int:
    """Rough token estimate: words × 1.3 for English text."""
    if not text:
        return 0
    return int(len(text.split()) * 1.3)


def _decode_envelope(stdout: str) -> dict[str, object] | None:
    """Parse claude's `--output-format json` envelope into a dict.

    Returns the decoded JSON object on success, or None if stdout is
    empty/non-JSON/not a dict. Tolerates a trailing log line by trying
    the last `{`-prefixed line as a fallback.
    """
    if not stdout.strip():
        return None
    try:
        obj = json.loads(stdout)
    except json.JSONDecodeError:
        # Some envelopes may include a trailing newline plus log lines;
        # try the last non-empty line.
        last = None
        for line in stdout.splitlines():
            line = line.strip()
            if line.startswith("{"):
                last = line
        if last is None:
            return None
        try:
            obj = json.loads(last)
        except json.JSONDecodeError:
            return None
    if not isinstance(obj, dict):
        return None
    return obj


def _usage_from_obj(obj: dict[str, object]) -> dict[str, int | str] | None:
    """Extract a normalized usage dict from a parsed envelope.

    Returns None if the envelope has no parseable `usage` block.
    """
    usage = obj.get("usage")
    if not isinstance(usage, dict):
        return None
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    cache = usage.get("cache_read_input_tokens", 0)
    # bool is a subclass of int, so reject bools explicitly: a stray
    # `True`/`False` in the envelope must NOT silently become 1/0 in the
    # cost ledger.
    if not (isinstance(inp, int) and not isinstance(inp, bool)):
        return None
    if not (isinstance(out, int) and not isinstance(out, bool)):
        return None
    cache_int = int(cache) if isinstance(cache, int) and not isinstance(cache, bool) else 0
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_tokens": cache_int,
        "source": "claude_json",
    }


def _parse_usage(stdout: str) -> dict[str, int | str] | None:
    """Try to parse claude's `--output-format json` envelope for usage.

    Returns a normalized dict on success, None on any parse failure.
    Preserved as a public-ish helper for back-compat with existing tests
    and callers that only care about usage extraction.
    """
    obj = _decode_envelope(stdout)
    if obj is None:
        return None
    return _usage_from_obj(obj)


def _parse_envelope(stdout: str) -> tuple[str | None, dict[str, int | str] | None]:
    """Return `(inner_result_text, usage_dict)` from a claude
    `--output-format json` envelope.

    Returns `(None, None)` on any parse failure (stdout is not JSON, not
    a dict, `is_error=True`, or H3 Inv 1 shape violation). When
    `is_error=True` the envelope's `result` field carries an error
    message rather than a model response, so callers want to fall back
    to the raw stdout (workflow parsers can then route via reject-bias)
    -- we therefore refuse to surface the inner result on the error
    path.

    H3 Invariant 1 (`subprocess_runner.envelope_shape_violation`):
    when `is_error=false` AND the envelope is missing both `result`
    and `usage` top-level keys, treat it as a parse failure too. Logs
    a structured WARNING so journalctl can spot the seam-bug shape
    (the V1 substrate bug where the JSON envelope was returned raw
    and workflow regex never matched).

    Returns `(text, usage)` when the envelope decodes cleanly. Either
    component may be None individually -- e.g. envelope with `result`
    but no parseable `usage` returns `(text, None)`; envelope with
    `usage` but no string `result` returns `(None, usage)`.
    """
    obj = _decode_envelope(stdout)
    if obj is None:
        return (None, None)
    is_error = obj.get("is_error")
    if is_error is True:
        # Treat as a parse failure: the raw envelope is what callers
        # want so they can detect the failure mode, not the inner
        # error-message string masquerading as a model response.
        return (None, None)
    # H3 Invariant 1: shape check. On is_error=False (or missing),
    # the envelope MUST have at least one of `result` / `usage`. An
    # envelope that has neither is malformed; surface the failure to
    # journalctl and fall back to raw stdout so workflow parsers can
    # route via reject-bias.
    if "result" not in obj and "usage" not in obj:
        logger.warning(
            json.dumps(
                {
                    "event": "subprocess_runner.envelope_shape_violation",
                    "reason": "envelope missing both `result` and `usage` keys",
                    "keys": sorted(str(k) for k in obj.keys()),
                }
            )
        )
        return (None, None)
    result = obj.get("result")
    inner: str | None = result if isinstance(result, str) else None
    usage = _usage_from_obj(obj)
    return (inner, usage)


DEFAULT_CLAUDE_ARGS: tuple[str, ...] = (
    "-p",
    "--output-format",
    "json",
    # bypassPermissions: auto-accept Write/Edit/Bash tool invocations.
    # Without this, claude in -p mode tries to prompt for permission to write
    # files, the prompt auto-rejects in non-interactive context, and claude
    # returns a "please grant the Write tool permission" message instead of
    # actually editing files. Triage and validator are read-only so don't
    # expose this; coder did on the first real run against issue #1
    # (run_id 01KR8A807MVG0EECRZWCZNHK2G, 2026-05-09). The bypass is safe
    # here: the factory is operator-trusted automation running against a
    # private target with a fix-attempts cap and a held-out critic.
    "--permission-mode",
    "bypassPermissions",
)


def run_role(
    role: str,
    prompt: str,
    cwd: Path,
    timeout_s: int,
    claude_bin: str = "/home/factory/.local/bin/claude",
    extra_args: list[str] | None = None,
    claude_args: list[str] | None = None,
    sigterm_grace_s: float = DEFAULT_SIGTERM_GRACE_S,
    sigkill_grace_s: float = DEFAULT_SIGKILL_GRACE_S,
    run_dir: RunDir | None = None,
) -> RoleResult:
    """Invoke `claude_bin` with prompt on stdin; enforce wall-clock timeout.

    Kill chain on timeout:
      1. SIGTERM (proc.terminate())
      2. wait `sigterm_grace_s`
      3. SIGKILL (proc.kill())
      4. wait `sigkill_grace_s`
      5. raise SubprocessUnkillable

    Returns a `RoleResult`. KDD-13: shell=False, args is a list.

    `claude_args` defaults to `["-p", "--output-format", "json"]` for the
    real `claude` CLI; tests pass `claude_args=[]` when invoking a stub
    interpreter that doesn't recognize those flags.

    `run_dir`: optional handle (H1 / master_plan.md:146-158) for
    persisting ``transcripts/<role>.log`` (raw stdout+stderr) and
    contributing the role's exit code to ``exit_codes.json``. When
    ``None`` the runner is a pure function over its kwargs -- legacy
    tests that don't care about on-disk persistence pass ``None``.
    Writes are best-effort: an ``OSError`` here is logged and swallowed
    so the role result reaches the caller regardless.

    On the SubprocessUnkillable path (both SIGTERM and SIGKILL refused),
    stdout/stderr are NOT captured: a kernel-level SIGKILL discards any
    in-flight output, and a last-ditch blocking `read()` could hang
    forever on a pipe FD inherited by an orphaned grandchild. Callers
    rely on the exception, not on captured output, in that case.
    """
    if claude_args is None:
        claude_args = list(DEFAULT_CLAUDE_ARGS)
    args = [claude_bin, *claude_args]
    if extra_args:
        args.extend(extra_args)

    started = time.monotonic()
    proc = subprocess.Popen(  # KDD-13: args list + shell=False
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd),
        shell=False,
        text=True,
        errors="replace",  # don't crash the kill chain on invalid UTF-8 mid-output
    )

    killed = False
    stdout = ""
    stderr = ""
    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=timeout_s)
        exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        killed = True
        # Step 1: SIGTERM
        proc.terminate()
        try:
            stdout, stderr = proc.communicate(timeout=sigterm_grace_s)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            # Step 2: SIGKILL
            proc.kill()
            try:
                stdout, stderr = proc.communicate(timeout=sigkill_grace_s)
                exit_code = proc.returncode
            except subprocess.TimeoutExpired as exc:
                # Refused both. Do NOT attempt a last-ditch read: a blocking
                # read on an inherited pipe FD can hang forever. The kernel
                # discarded the killed process's output anyway.
                raise SubprocessUnkillable(
                    f"claude subprocess {proc.pid} refused SIGTERM and SIGKILL "
                    f"after {sigterm_grace_s}s+{sigkill_grace_s}s"
                ) from exc

    duration_s = time.monotonic() - started

    # Parse the JSON envelope. If the inner `result` text is present we
    # surface IT to callers in place of the raw envelope -- workflow
    # parsers (triage's `parse_verdict`, validator's, etc.) regex over
    # this string. If the envelope fails to parse OR `is_error=True`,
    # we fall back to the raw stdout so callers can still detect the
    # failure mode and route via reject-bias.
    inner_text, parsed_usage = _parse_envelope(stdout)
    if inner_text is not None:
        effective_stdout = inner_text
    else:
        effective_stdout = stdout
        # Log the parse failure once for journalctl visibility (only
        # when stdout looked like it COULD have been an envelope --
        # i.e. non-empty and not the empty-success case).
        if stdout.strip():
            logger.warning(
                json.dumps(
                    {
                        "event": "subprocess_runner.envelope_parse_failed",
                        "role": role,
                        "stdout_len": len(stdout),
                    }
                )
            )

    if parsed_usage is not None:
        token_usage: dict[str, int | str] = parsed_usage
    else:
        # Estimator fallback so the budget gate has a non-null signal
        # from day one. Use the inner-result text when we have it
        # (output-token estimate matches what the model actually said);
        # otherwise estimate from the raw stdout.
        estimate_source = inner_text if inner_text is not None else stdout
        token_usage = {
            "input_tokens": _estimate_tokens(prompt),
            "output_tokens": _estimate_tokens(estimate_source),
            "cache_read_tokens": 0,
            "source": "estimated",
        }

    # Persist transcript + exit code into the run dir if one was passed.
    # Best-effort: filesystem failures must not block the return path.
    if run_dir is not None:
        try:
            run_dir.write_transcript(role, stdout, stderr)
        except OSError as exc:
            logger.warning(
                "subprocess_runner.transcript_write_failed",
                extra={"role": role, "run_id": run_dir.run_id, "error": str(exc)},
            )
        try:
            run_dir.update_exit_codes({role: exit_code})
        except OSError as exc:
            logger.warning(
                "subprocess_runner.exit_codes_write_failed",
                extra={"role": role, "run_id": run_dir.run_id, "error": str(exc)},
            )

    return RoleResult(
        stdout=effective_stdout,
        stderr=stderr,
        exit_code=exit_code,
        duration_s=duration_s,
        token_usage=token_usage,
        killed=killed,
    )


# R5: regex for Ollama's stderr token-count line. Ollama writes a verbose
# stats footer to stderr when --verbose is set, e.g.
#   prompt eval count:    27 token(s)
#   eval count:           42 token(s)
# We best-effort parse those numbers; absent them, we report
# ``source="ollama-unreported"`` so the cost ledger still knows the
# token-count source is non-Claude. Pattern is permissive: matches the
# integer immediately preceding ``token(s)`` after the relevant phrase.
_OLLAMA_PROMPT_TOKENS_RE = re.compile(r"prompt\s+eval\s+count\s*:\s*(\d+)\s*token", re.IGNORECASE)
_OLLAMA_EVAL_TOKENS_RE = re.compile(r"(?<!prompt\s)eval\s+count\s*:\s*(\d+)\s*token", re.IGNORECASE)


def _parse_ollama_token_counts(stderr: str) -> tuple[int, int] | None:
    """Best-effort parse of Ollama's stderr stats footer.

    Returns ``(prompt_tokens, eval_tokens)`` when both numbers parse,
    ``None`` otherwise. Ollama only writes these lines when invoked with
    ``--verbose``; without it (the default), stderr is typically empty
    and this returns ``None`` (callers fall back to ``ollama-unreported``).
    """
    prompt_match = _OLLAMA_PROMPT_TOKENS_RE.search(stderr)
    eval_match = _OLLAMA_EVAL_TOKENS_RE.search(stderr)
    if prompt_match is None or eval_match is None:
        return None
    try:
        return (int(prompt_match.group(1)), int(eval_match.group(1)))
    except (ValueError, IndexError):
        return None


def _check_ollama_available(model_bin: str) -> str:
    """Return the resolved absolute path of ``model_bin`` on PATH,
    or raise :class:`LocalModelUnavailable` if it cannot be reached.

    Two-step check:
      1. ``shutil.which(model_bin)`` resolves the binary on PATH.
         Returning the RESOLVED path matters on Windows: bare
         ``subprocess.run(["ollama", ...])`` goes through ``CreateProcess``
         which only honors ``.EXE`` PATH-extension semantics, NOT the
         full ``PATHEXT`` chain ``shutil.which`` uses (``.BAT``, ``.CMD``,
         etc.). A test fixture that ships a ``.bat`` shim wins
         ``shutil.which`` but loses ``CreateProcess`` to a real
         ``ollama.exe`` elsewhere on PATH. Passing the resolved path
         downstream keeps the two in sync.
      2. ``<resolved> list`` runs without raising and returns rc=0
         (i.e. Ollama is installed AND the daemon is reachable AND at
         least zero models are available without error).

    Decoding posture: ``subprocess.run(..., text=True, errors="replace")``
    so the probe never crashes on garbage bytes from a misbehaving real
    binary (CP1252 ↔ UTF-8 mismatch on Windows console output is the
    common offender).

    The error message includes an install hint so the upstream caller
    (R6 retro workflow) can surface it verbatim in ``retro_skipped.md``.
    """
    resolved = shutil.which(model_bin)
    if resolved is None:
        logger.warning(
            json.dumps(
                {
                    "event": "subprocess_runner.local_model_unavailable",
                    "reason": "binary_not_on_path",
                    "model_bin": model_bin,
                    "hint": "install via runbook §Ollama setup",
                }
            )
        )
        raise LocalModelUnavailable(
            f"local-model binary {model_bin!r} not found on PATH; install via runbook §Ollama setup"
        )
    try:
        probe = subprocess.run(  # KDD-13: args list + shell=False
            [resolved, "list"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
            shell=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        logger.warning(
            json.dumps(
                {
                    "event": "subprocess_runner.local_model_unavailable",
                    "reason": "list_probe_failed",
                    "model_bin": model_bin,
                    "resolved": resolved,
                    "error": str(exc),
                    "hint": "install via runbook §Ollama setup",
                }
            )
        )
        raise LocalModelUnavailable(
            f"local-model probe {model_bin!r} list failed ({exc!r}); "
            f"install via runbook §Ollama setup"
        ) from exc
    if probe.returncode != 0:
        logger.warning(
            json.dumps(
                {
                    "event": "subprocess_runner.local_model_unavailable",
                    "reason": "list_probe_nonzero",
                    "model_bin": model_bin,
                    "resolved": resolved,
                    "returncode": probe.returncode,
                    "hint": "install via runbook §Ollama setup",
                }
            )
        )
        raise LocalModelUnavailable(
            f"local-model probe {model_bin!r} list returned rc={probe.returncode}; "
            f"install via runbook §Ollama setup"
        )
    return resolved


def run_role_local(
    role: str,
    prompt: str,
    *,
    model_bin: str = "ollama",
    model_name: str = "llama3.1:8b",
    cwd: Path | None = None,
    timeout_s: int = 60,
    run_dir: RunDir | None = None,
) -> RoleResult:
    """Invoke a local model via Ollama. Mirror of :func:`run_role`.

    Returns a :class:`RoleResult` (same dataclass; ``token_usage`` is
    populated from Ollama's stderr stats footer when present, else
    flagged ``source="ollama-unreported"``). ``usd_signal`` accounting
    is the caller's responsibility via :mod:`cost`, which knows to
    mark any ``source`` starting with ``"ollama"`` with
    ``usd_signal=0`` (no API marginal cost).

    Raises:
        LocalModelUnavailable: when ``model_bin`` is missing on PATH
            OR ``model_bin list`` returns nonzero (model not pulled,
            daemon down, etc.). The exception's message includes an
            install hint: "install via runbook §Ollama setup". R6's
            retro workflow catches this and converts to a visible
            ``retro_skipped.md`` artifact rather than crashing
            iteration teardown.

    Args:
        role: role label for logging / RoleResult.role (e.g. "retro").
        prompt: the prompt body sent to ollama via stdin.
        model_bin: name of the Ollama binary on PATH (default "ollama").
        model_name: model identifier (default "llama3.1:8b"; operator
            can override via the ``VF_OVERRIDE_RETRO_MODEL`` env var
            consumed by :mod:`workflows.retro` -- the env var routes
            through ``RoleAssignment`` and the OllamaAdapter, not this
            function directly).
        cwd: working directory for the subprocess (None = current).
        timeout_s: subprocess timeout (default 60s; Ollama is fast).
        run_dir: optional :class:`RunDir` handle (mirrors :func:`run_role`)
            so the prompt / stdout / stderr land in ``runs/<id>/`` for
            the standard postmortem layout.
    """
    resolved = _check_ollama_available(model_bin)

    # Use the resolved absolute path (NOT the bare name) so Windows'
    # CreateProcess + .EXE-only PATH search agrees with shutil.which's
    # full PATHEXT search -- otherwise a test-only .bat shim wins the
    # probe but loses the run, while a real ollama.exe elsewhere on
    # PATH wins the run silently.
    args = [resolved, "run", model_name]
    started = time.monotonic()
    killed = False
    stdout = ""
    stderr = ""
    exit_code: int
    try:
        proc = subprocess.run(  # KDD-13: args list + shell=False
            args,
            input=prompt,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
            check=False,
            cwd=str(cwd) if cwd is not None else None,
            shell=False,
        )
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        exit_code = proc.returncode
    except subprocess.TimeoutExpired as exc:
        killed = True
        # subprocess.run on timeout will have killed the child; capture
        # whatever partial output Python collected before raising.
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        # No clean exit code on the timeout path; mirror the kill-chain
        # convention used elsewhere with -1.
        exit_code = -1

    # ``ollama run`` leaks TTY cursor-control escapes into captured stdout
    # (Phase OSS Step 11 finding). Strip them once here so BOTH the persisted
    # run-dir transcript and the returned RoleResult.stdout that downstream
    # verdict parsers consume are clean. stderr is left raw -- the token-count
    # parser is tuned to it and it is diagnostic-only.
    stdout = _strip_ansi(stdout)

    duration_s = time.monotonic() - started

    # Best-effort token-count parse from stderr; falls back to
    # ollama-unreported with zero counts so the ledger row still
    # serializes cleanly.
    parsed = _parse_ollama_token_counts(stderr)
    if parsed is not None:
        prompt_tokens, eval_tokens = parsed
        token_usage: dict[str, int | str] = {
            "input_tokens": prompt_tokens,
            "output_tokens": eval_tokens,
            "cache_read_tokens": 0,
            "source": "ollama-token-count",
        }
    else:
        token_usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "source": "ollama-unreported",
        }

    # Persist prompt + transcript + exit code into the run dir if one
    # was passed (mirrors run_role's best-effort policy).
    if run_dir is not None:
        try:
            run_dir.write_prompt(role, prompt)
        except OSError as exc:
            logger.warning(
                "subprocess_runner.prompt_write_failed",
                extra={"role": role, "run_id": run_dir.run_id, "error": str(exc)},
            )
        try:
            run_dir.write_transcript(role, stdout, stderr)
        except OSError as exc:
            logger.warning(
                "subprocess_runner.transcript_write_failed",
                extra={"role": role, "run_id": run_dir.run_id, "error": str(exc)},
            )
        try:
            run_dir.update_exit_codes({role: exit_code})
        except OSError as exc:
            logger.warning(
                "subprocess_runner.exit_codes_write_failed",
                extra={"role": role, "run_id": run_dir.run_id, "error": str(exc)},
            )

    return RoleResult(
        stdout=stdout,
        stderr=stderr,
        exit_code=exit_code,
        duration_s=duration_s,
        token_usage=token_usage,
        killed=killed,
    )
