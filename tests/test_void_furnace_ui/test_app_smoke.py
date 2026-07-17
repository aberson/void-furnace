"""Load-bearing integration smoke for the Streamlit app.

Launches a real `streamlit run app.py` subprocess against a fixture
state tree + fake `gh` on PATH, polls each page URL until 200, and
shuts the process down. This is the "pipeline can complete one real
cycle without crashing" gate mandated by
`.claude/rules/code-quality.md § New components require an integration
test through the production caller`.

The test SKIPs cleanly in the default `uv sync` env (no streamlit
installed); it requires `uv sync --extra ui`.

Note: Streamlit serves an SPA shell on every multipage route, so per-page
content scraping isn't possible from the initial HTML response (content
loads via JS websocket). The assertion is liveness + "streamlit" marker --
this is the "didn't crash on the route" gate, not page-content verification.
Per-page render verification would require Streamlit's AppTest framework
(different test style); deferred as known coverage gap.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import IO
from urllib.error import URLError
from urllib.request import urlopen

import pytest

# Module-level import-skip: when running under the lean `uv sync` env
# without streamlit, importorskip raises Skipped and the whole file is
# excluded from the run. Cleaner than a per-test guard.
pytest.importorskip("streamlit")

# Hard cap on Streamlit boot time. On a cold WSL2 VM start Streamlit
# typically reports "You can now view your Streamlit app" within ~3-6s;
# 30s is generous for slow Windows AV scans.
_BOOT_TIMEOUT_S: float = 30.0

# Poll interval while waiting for `/` to return 200.
_POLL_INTERVAL_S: float = 0.5


def _find_free_port() -> int:
    """Bind to port 0 to let the OS pick a free port, then close.

    Race-y by definition (another process could grab the port before
    Popen does), but the window is small and Streamlit will fail-fast
    with an "address in use" if it loses the race -- the test would
    then surface that as a non-200 readiness timeout.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _seed_state_db(db_path: Path) -> None:
    """Create state.db with the production schema + 1 row per relevant table.

    Schema mirrors `src/void_furnace/state.py:_SCHEMA` byte-for-byte (kept
    in sync via `test_run_dir_schema.py` for the production tables) so a
    schema migration upstream doesn't silently break the smoke fixture.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    schema = """
    CREATE TABLE IF NOT EXISTS per_target_lock (
        issue_number INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL,
        role TEXT NOT NULL,
        acquired_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS fix_attempts (
        issue_number INTEGER PRIMARY KEY,
        count INTEGER NOT NULL DEFAULT 0,
        last_pr_number INTEGER,
        last_attempt_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS role_attempts (
        issue_number INTEGER NOT NULL,
        role TEXT NOT NULL,
        count INTEGER NOT NULL DEFAULT 0,
        last_attempt_at TEXT NOT NULL,
        PRIMARY KEY (issue_number, role)
    );
    CREATE TABLE IF NOT EXISTS iteration (
        iteration_id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        seed_issues TEXT NOT NULL,
        notes TEXT
    );
    """
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(schema)
        conn.execute(
            "INSERT INTO per_target_lock "
            "(issue_number, run_id, role, acquired_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                99,
                "01HXXXTESTULID",
                "coder",
                "2026-05-15T00:00:00+00:00",
                "2026-05-15T00:30:00+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO fix_attempts "
            "(issue_number, count, last_pr_number, last_attempt_at) "
            "VALUES (?, ?, ?, ?)",
            (99, 0, None, "2026-05-15T00:00:00+00:00"),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module")
def smoke_env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Path]]:
    """One-time tmpdir fixture: state.db + runs/ + telemetry + repo_root.

    Module-scoped so the (expensive) Streamlit launch only happens once.
    A fresh tmp_path is created here; the autouse `_block_real_gh`
    fixture from `conftest.py` still applies per-test.
    """
    root = tmp_path_factory.mktemp("smoke")
    state_dir = root / "state"
    runs_dir = root / "runs"
    telemetry_dir = root / "telemetry"
    lock_dir = root / "lock"
    repo_root = root / "repo"

    for d in (state_dir, runs_dir, telemetry_dir, lock_dir, repo_root):
        d.mkdir(parents=True, exist_ok=True)

    # ── state.db ─────────────────────────────────────────────────
    _seed_state_db(state_dir / "state.db")

    # ── runs/<id>/ tree with meta + transcript ─────────────────
    run_dir = runs_dir / "01HXXXTESTULID"
    (run_dir / "transcripts").mkdir(parents=True, exist_ok=True)
    (run_dir / "meta.json").write_text(
        json.dumps(
            {
                "started_at": "2026-05-15T00:00:00+00:00",
                "role": "coder",
                "issue_number": 99,
            }
        ),
        encoding="utf-8",
    )
    # 5 fake lines, no trailing newline -> tail_transcript reports
    # partial_final=True. Exercises that path.
    (run_dir / "transcripts" / "coder.log").write_text(
        "line1\nline2\nline3\nline4\nline5", encoding="utf-8"
    )

    # ── telemetry/ ─────────────────────────────────────────────
    (telemetry_dir / "ticks.jsonl").write_text(
        json.dumps(
            {
                "ts": "2026-05-15T00:00:00+00:00",
                "issue_number": 99,
                "action": "dispatch",
                "decision": "coder",
                "duration_ms": 12345,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    today_iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    (telemetry_dir / "cost_ledger.jsonl").write_text(
        json.dumps(
            {
                "ts": today_iso,
                "role": "coder",
                "input_tokens": 1000,
                "output_tokens": 500,
                "usd_signal": 0.0123,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # ── repo_root: seed-issues + retrospectives ──────────────
    seed_dir = repo_root / "seed-issues"
    seed_dir.mkdir(exist_ok=True)
    (seed_dir / "99-test.md").write_text("# Test seed\n\nBody text", encoding="utf-8")

    retros_dir = repo_root / "documentation" / "retrospectives"
    retros_dir.mkdir(parents=True, exist_ok=True)
    (retros_dir / "2026-05-15-smoke_target.md").write_text(
        "# Smoke retro\n\n## Context\n- PR #1 cited here.\n",
        encoding="utf-8",
    )

    yield {
        "root": root,
        "state_dir": state_dir,
        "runs_dir": runs_dir,
        "telemetry_dir": telemetry_dir,
        "lock_dir": lock_dir,
        "repo_root": repo_root,
    }


def _wait_for_url(url: str, timeout_s: float) -> None:
    """Poll `url` until it returns 200 OR `timeout_s` elapses.

    Raises `TimeoutError` on failure. Uses urllib (stdlib) so no extra
    test dep is required.
    """
    deadline = time.monotonic() + timeout_s
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = urlopen(url, timeout=2.0)  # noqa: S310 -- localhost in test
            if resp.status == 200:
                return
        except (URLError, OSError, ConnectionResetError) as exc:
            last_exc = exc
        time.sleep(_POLL_INTERVAL_S)
    raise TimeoutError(f"{url} did not return 200 within {timeout_s}s (last: {last_exc!r})")


def _reader_thread(
    stream: IO[str],
    sink: list[str],
    stop_event: threading.Event,
) -> threading.Thread:
    """Read `stream` in chunks until EOF or `stop_event` is set.

    Why a thread: `uv run streamlit run` spawns a nested process tree
    (uv -> streamlit -> python). The Popen handle is on `uv`, but
    `proc.stderr` is the pipe inherited by the grandchild Python web
    server. On Windows, terminating `uv` orphans the grandchild and
    leaves the pipe open -- a blocking `proc.stderr.read()` in a finally
    block then hangs forever waiting for an EOF that never arrives.
    Draining concurrently into a list keeps stderr available without
    blocking shutdown.
    """

    def _run() -> None:
        try:
            while not stop_event.is_set():
                chunk = stream.read(4096)
                if not chunk:
                    return
                sink.append(chunk)
        except (OSError, ValueError):
            return

    t = threading.Thread(target=_run, daemon=True, name="smoke-stderr-reader")
    t.start()
    return t


def _kill_proc_tree(proc: subprocess.Popen[str]) -> None:
    """Tree-kill `proc` and its descendants. Windows uses taskkill /T.

    POSIX path relies on the caller having spawned `proc` with
    `start_new_session=True` so `os.killpg` can signal the whole group.
    Capped final wait -- if the process truly refuses to die, we move
    on rather than hang the test.
    """
    if proc.poll() is not None:
        return
    if sys.platform.startswith("win"):
        # Skip .terminate() entirely: TerminateProcess on the `uv` parent
        # leaves streamlit + python orphaned. taskkill /T walks the
        # process tree.
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
            shell=False,
            timeout=10,
        )
    else:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    # Final reap. If it didn't die after a tree-kill, something is
    # very wrong but we don't want to wedge the test runner.
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def test_streamlit_smoke(smoke_env: dict[str, Path]) -> None:
    """Launch app.py via `uv run streamlit run`, hit every page, shutdown.

    The Streamlit SPA shell is the same on every URL; page-specific
    content loads via JS websocket. So the assertion is liveness +
    "streamlit" marker in the body, not content scrape. This is the
    "didn't crash on the route" gate.
    """
    repo_root = Path(__file__).resolve().parent.parent.parent
    app_path = repo_root / "src" / "void_furnace_ui" / "app.py"
    assert app_path.is_file(), f"missing app.py at {app_path}"

    fixture_bin = Path(__file__).resolve().parent / "fixtures" / "bin"
    assert fixture_bin.is_dir(), f"missing fixtures/bin at {fixture_bin}"

    port = _find_free_port()
    env = dict(os.environ)
    # Prepend the fake-gh dir to PATH so the launched Streamlit (and the
    # services it imports) resolve `gh` to the fixture before any real
    # binary on the host. `os.pathsep` is `;` on Windows, `:` on POSIX.
    env["PATH"] = str(fixture_bin) + os.pathsep + env.get("PATH", "")
    env["VF_STATE_DIR"] = str(smoke_env["state_dir"])
    env["VF_RUNS_DIR"] = str(smoke_env["runs_dir"])
    env["VF_TELEMETRY_DIR"] = str(smoke_env["telemetry_dir"])
    env["VF_LOCK_DIR"] = str(smoke_env["lock_dir"])
    env["VF_REPO_ROOT"] = str(smoke_env["repo_root"])
    env["VF_TARGET_REPO"] = "aberson/void_furnace_calc"
    # Belt-and-suspenders for real-gh safety, mirrors conftest._block_real_gh.
    env["GH_TOKEN"] = ""

    args = [
        "uv",
        "run",
        "streamlit",
        "run",
        str(app_path),
        "--server.headless",
        "true",
        "--server.port",
        str(port),
        "--server.address",
        "127.0.0.1",
        "--browser.gatherUsageStats",
        "false",
    ]

    popen_kwargs: dict[str, object] = {
        "args": args,
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "shell": False,
        "cwd": str(repo_root),
    }
    # POSIX: put the child in its own process group so os.killpg can
    # tree-kill it. On Windows this is a no-op (taskkill /T handles
    # the tree directly).
    if not sys.platform.startswith("win"):
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(**popen_kwargs)  # type: ignore[arg-type]

    captured_stderr: list[str] = []
    stop_reader = threading.Event()
    # Start draining stderr immediately so it never accumulates in the
    # pipe buffer (a full pipe would deadlock the subprocess).
    assert proc.stderr is not None
    stderr_reader = _reader_thread(proc.stderr, captured_stderr, stop_reader)

    try:
        # Wait for the root URL to respond. If the proc has already
        # exited, the reader thread will have drained stderr -- read
        # `captured_stderr` directly.
        try:
            _wait_for_url(f"http://127.0.0.1:{port}/", _BOOT_TIMEOUT_S)
        except TimeoutError as exc:
            pytest.fail(
                f"Streamlit did not become ready: {exc}\n--- stderr ---\n{''.join(captured_stderr)}"
            )

        # Hit every page URL. Streamlit serves the same SPA shell on
        # every multipage route, so the assertion is 200 + "streamlit"
        # marker in body -- the page-specific HTML loads later via JS
        # over a websocket we don't speak.
        #
        # Post-collapse routes: `/` is Flow (landing), `/Operator` hosts
        # the Submit + Retro tabs, `/Health` hosts the iterations table
        # alongside the old health panels.
        for page in ("", "/Operator", "/Health"):
            url = f"http://127.0.0.1:{port}{page}"
            try:
                resp = urlopen(url, timeout=10.0)  # noqa: S310 -- localhost
            except (URLError, OSError) as exc:
                pytest.fail(f"page {page!r} request failed: {exc!r}")
            assert resp.status == 200, f"{page!r} returned {resp.status}"
            body = resp.read().decode("utf-8", errors="replace")
            assert "streamlit" in body.lower(), (
                f"page {page!r}: response body missing 'streamlit' marker; "
                f"first 200 chars: {body[:200]!r}"
            )
    finally:
        _kill_proc_tree(proc)
        # Signal the reader to stop and wait briefly; if it's still
        # alive after 3s (e.g. the pipe handle was leaked into an
        # orphan), give up rather than hanging the test.
        stop_reader.set()
        stderr_reader.join(timeout=3)

    # Assert no Traceback / Exception in stderr (clean shutdown).
    full_stderr = "".join(captured_stderr)
    # Streamlit prints harmless banners + the "Stopping..." line on
    # terminate; we only flag uncaught Python exceptions.
    bad_markers = ("Traceback (most recent call last)", "Uncaught app exception")
    found_bad = [m for m in bad_markers if m in full_stderr]
    assert not found_bad, (
        f"Streamlit subprocess emitted unclean stderr markers: {found_bad}\n"
        f"--- stderr ---\n{full_stderr}"
    )
