"""Python Playwright screenshot-capture wrapper for the VL UI-judge.

Phase OMR Step 9 (OMR9): this module ships the *pure capture* half of the
visual UI-judge (the judge itself lands in Step 10). It launches the
built ``void_furnace_calc`` Streamlit app and captures full-page PNG(s)
that Step 10's vision-language model will look at and judge against
``MISSION.md``.

Two layers, so the pure-capture part is unit-testable WITHOUT launching a
real Streamlit server:

- :func:`capture_pages` -- given an ALREADY-RUNNING base URL, drive a
  headless chromium to screenshot each page path to full-page PNGs.
- :func:`launch_and_capture` -- spawn ``streamlit run <app>`` as a
  subprocess, poll the port until it serves, call :func:`capture_pages`,
  and ALWAYS tear down the streamlit subprocess (process-tree kill).

The Streamlit quirks are ported VERBATIM from the proven node capture
skill ``.claude/skills/vf-check-ui/capture.mjs`` (each one cost a real
debugging session):

1. ``page.goto(..., wait_until="domcontentloaded")`` -- NOT
   ``networkidle``. Streamlit's autorefresh websocket keeps the network
   busy indefinitely, so ``networkidle`` would always time out.
2. wait for ``[data-testid="stSidebar"]`` then ``[data-testid="stMain"]``
   -- the sidebar is rendered server-side from ``pages/*.py``, so its
   presence confirms the app hydrated. Both waits TOLERATE absence
   (a single-page app has no sidebar; an error page has no main) -- we
   capture anyway so the operator/judge sees what loaded.
3. settle timeout AFTER the waits -- give the initial render +
   autorefresh registration time, and snapshot BEFORE the first
   autorefresh fires.
4. the critical full-page trick: Streamlit's scroll container is an inner
   element, NOT ``document.body`` -- so Playwright's ``full_page=True``
   only captures up to ``body.scrollHeight`` and silently truncates the
   tail. We read ``stMain``'s ``scrollHeight`` via ``page.evaluate`` and,
   if it exceeds the viewport height, resize the viewport to that height
   + a margin before ``page.screenshot(full_page=True)``.

RETURN-VALUE CONTRACT (the "Done when" defensiveness): both functions
DEGRADE GRACEFULLY and never crash the Step-10 judge caller. The contract
is **return ``[]``, do not raise**, on every expected failure mode:

- :func:`launch_and_capture` -- streamlit never becomes ready, the
  streamlit binary is missing, or any capture/launch exception -> log a
  structured warning and return ``[]``. The streamlit subprocess is
  torn down in a ``finally`` regardless.
- :func:`capture_pages` -- a missing browser (``playwright install``
  not run), a goto timeout, or any Playwright error -> log a structured
  warning and return whatever PNGs were captured before the failure
  (``[]`` if none).

:class:`CaptureError` is defined for callers that WANT to opt into an
exception (it is never raised by the two public functions on the
graceful-degrade path) -- it exists so a future strict caller has a
single catchable type. The Step-10 judge uses the return-``[]`` contract
and supplies its own fail-safe verdict default when the list is empty.

KDD-13 subprocess discipline: :func:`launch_and_capture` spawns a
streamlit subprocess AND (via Playwright) a chromium browser. Both are
bounded -- the streamlit launch by ``ready_timeout_s`` and an always-run
teardown (POSIX process-group SIGTERM->SIGKILL via the shared
:func:`~void_furnace.models._agentic_tools._kill_process_tree`); the
browser by ``timeout_ms`` / ``settle_ms`` and an always-run
``browser.close()``. No orphaned streamlit or chromium on the substrate.

SUBSTRATE NOTE: the chromium browser binary must be installed on the
substrate with ``playwright install chromium`` (the ``playwright`` Python
package alone ships no browser). That install is the operator/substrate
portion of this step (Step 2-class operator work), NOT performed here --
capture degrades gracefully (returns ``[]`` + warns) when the browser is
absent, so the dev box (no chromium) and CI stay green.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any

from void_furnace.models._agentic_tools import _BASH_KILL_GRACE_S, _kill_process_tree

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

# Defaults ported from capture.mjs. The viewport is the node skill's
# 1920x1080; the settle is its 2000 ms per-page wait; the goto timeout is
# its 20000 ms. The tall-page margin matches capture.mjs's +40 px.
_DEFAULT_VIEWPORT: tuple[int, int] = (1920, 1080)
_DEFAULT_SETTLE_MS: int = 2000
_DEFAULT_TIMEOUT_MS: int = 20000
_TALL_PAGE_MARGIN_PX: int = 40
# Brief repaint pause after a viewport resize (capture.mjs waits 300 ms
# for Streamlit to repaint at the new height before the screenshot).
_RESIZE_REPAINT_MS: int = 300

# Defaults for the launch layer. ``ready_timeout_s`` bounds the
# port-readiness poll (Streamlit cold-start on the substrate is a few
# seconds; 45 s leaves headroom without hanging a failed launch forever).
_DEFAULT_PORT: int = 8599
_DEFAULT_READY_TIMEOUT_S: float = 45.0
# Poll interval while waiting for the streamlit port to serve.
_READY_POLL_INTERVAL_S: float = 0.5
# Per-GET timeout for the readiness probe (a serving Streamlit answers
# instantly; a not-yet-bound port raises immediately, so this only caps a
# hung-socket edge case).
_READY_GET_TIMEOUT_S: float = 2.0


class CaptureError(Exception):
    """A single catchable type for capture failures.

    The two public functions (:func:`capture_pages`,
    :func:`launch_and_capture`) DO NOT raise this on their graceful-degrade
    path -- they return ``[]`` and log a structured warning instead (see
    the module docstring's RETURN-VALUE CONTRACT). ``CaptureError`` exists
    so a future strict caller that wants exceptions has one clear type to
    catch, rather than a bare ``Exception`` from Playwright internals.
    """


def _path_to_filename(page_path: str) -> str:
    """Map a Streamlit page path (``"/"`` / ``"/Health"``) to a PNG stem.

    ``"/"`` -> ``"root"``; ``"/Health"`` -> ``"Health"``; nested or
    trailing-slash paths collapse to a single ``_``-joined stem so two
    distinct paths never collide on one filename.
    """
    stem = page_path.strip("/").replace("/", "_")
    return stem if stem else "root"


def _capture_one_page(
    page: Any,
    base_url: str,
    page_path: str,
    out_path: Path,
    *,
    viewport: tuple[int, int],
    settle_ms: int,
    timeout_ms: int,
) -> None:
    """Capture ONE page to ``out_path``. Ports the capture.mjs sequence.

    Raises on a hard Playwright failure (goto timeout, screenshot error);
    the caller (:func:`capture_pages`) catches per-page so one bad page
    does not abort the others.
    """
    width, height = viewport
    # Reset the viewport before each page so a prior page's tall-page
    # resize does not bleed into this navigation (capture.mjs resets too).
    page.set_viewport_size({"width": width, "height": height})

    url = base_url.rstrip("/") + page_path
    # domcontentloaded (NOT networkidle): Streamlit's autorefresh
    # websocket keeps the network active and would time out networkidle.
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

    # Wait for the sidebar then the main column. Both TOLERATE absence
    # (a single-page calc UI may have no sidebar; an error page no main)
    # -- capture anyway so the judge sees what loaded.
    for selector in ('[data-testid="stSidebar"]', '[data-testid="stMain"]'):
        try:
            page.wait_for_selector(selector, timeout=timeout_ms)
        except Exception as exc:  # noqa: BLE001 -- tolerate absence; capture anyway
            logger.debug(
                "ui_capture: selector %s absent on %s (%s); capturing anyway",
                selector,
                url,
                type(exc).__name__,
            )

    # Settle: give the initial render + autorefresh registration time and
    # snapshot BEFORE the first autorefresh fires.
    page.wait_for_timeout(settle_ms)

    # Full-page trick: Streamlit's scroll container is stMain, NOT
    # document.body, so plain full_page truncates the tail. Read stMain's
    # scrollHeight and, if it exceeds the viewport, resize to it + margin.
    main_height = page.evaluate(
        "() => { const m = document.querySelector('[data-testid=\"stMain\"]');"
        " return m ? m.scrollHeight : 0; }"
    )
    if isinstance(main_height, (int, float)) and main_height > height:
        page.set_viewport_size({"width": width, "height": int(main_height) + _TALL_PAGE_MARGIN_PX})
        # Give Streamlit a tick to repaint at the new height.
        page.wait_for_timeout(_RESIZE_REPAINT_MS)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(out_path), full_page=True)


def capture_pages(
    url: str,
    out_dir: str | Path,
    *,
    pages: Sequence[str] = ("/",),
    viewport: tuple[int, int] = _DEFAULT_VIEWPORT,
    settle_ms: int = _DEFAULT_SETTLE_MS,
    timeout_ms: int = _DEFAULT_TIMEOUT_MS,
) -> list[Path]:
    """Screenshot each ``pages`` path of an ALREADY-RUNNING Streamlit app.

    :param url: base URL of a running Streamlit server (e.g.
        ``"http://127.0.0.1:8599"``).
    :param out_dir: directory the PNGs are written to (created if absent).
    :param pages: Streamlit page paths to capture (``"/"`` is the landing
        page; ``"/Health"`` etc. for multipage apps).
    :param viewport: ``(width, height)`` of the initial browser viewport.
    :param settle_ms: post-hydration settle before each screenshot.
    :param timeout_ms: per-goto / per-selector timeout.
    :returns: the list of written PNG :class:`~pathlib.Path` s, in
        ``pages`` order. On a MISSING BROWSER (``playwright install`` not
        run) or any Playwright launch failure, returns ``[]`` and logs a
        structured warning. A per-page capture failure is logged and
        skipped -- the PNGs captured before it are still returned.

    NEVER raises on the documented degrade path (see module docstring).
    """
    out_dir = Path(out_dir)
    try:
        # Imported lazily so the module imports (and the rest of the
        # judges package + the test suite) without the optional
        # ``playwright`` extra installed. The Step-10 judge degrades
        # gracefully when this import fails.
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001 -- optional dep absent -> degrade
        logger.warning(
            "judges.ui_capture.capture_pages: playwright not importable "
            "(install the 'playwright' extra): %s: %s",
            type(exc).__name__,
            exc,
        )
        return []

    written: list[Path] = []
    try:
        with sync_playwright() as pw:
            # launch() raises if the chromium BINARY is missing (the
            # extra is installed but ``playwright install chromium`` was
            # not run) -- caught below so capture degrades to [].
            browser = pw.chromium.launch(headless=True)
            try:
                width, height = viewport
                page = browser.new_page(viewport={"width": width, "height": height})
                for page_path in pages:
                    out_path = out_dir / f"{_path_to_filename(page_path)}.png"
                    try:
                        _capture_one_page(
                            page,
                            url,
                            page_path,
                            out_path,
                            viewport=viewport,
                            settle_ms=settle_ms,
                            timeout_ms=timeout_ms,
                        )
                        written.append(out_path)
                    except Exception as exc:  # noqa: BLE001 -- one bad page != abort all
                        logger.warning(
                            "judges.ui_capture.capture_pages: failed to capture %s: %s: %s",
                            page_path,
                            type(exc).__name__,
                            exc,
                        )
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001 -- missing browser / launch failure -> degrade
        logger.warning(
            "judges.ui_capture.capture_pages: chromium launch failed "
            "(run 'playwright install chromium' on the substrate): %s: %s",
            type(exc).__name__,
            exc,
        )
        return written
    return written


def _poll_until_serving(port: int, ready_timeout_s: float) -> bool:
    """Poll ``http://127.0.0.1:<port>/`` until it returns ANY HTTP response.

    Returns ``True`` once the port serves (any HTTP status, including 4xx
    -- we only need the server bound + answering), ``False`` if it never
    comes up within ``ready_timeout_s``. A connection refused / not-yet-
    bound port raises ``URLError`` and we retry; an ``HTTPError`` (e.g.
    404) means the server IS serving, so we treat it as ready.
    """
    deadline = monotonic() + ready_timeout_s
    probe_url = f"http://127.0.0.1:{port}/"
    while monotonic() < deadline:
        try:
            with urllib.request.urlopen(  # noqa: S310 -- fixed loopback URL
                probe_url, timeout=_READY_GET_TIMEOUT_S
            ):
                return True
        except urllib.error.HTTPError:
            # Server answered with an HTTP error status -> it IS serving.
            return True
        except (urllib.error.URLError, OSError):
            # Not bound yet / connection refused -> keep polling.
            sleep(_READY_POLL_INTERVAL_S)
    return False


def launch_and_capture(
    app_script: str | Path,
    *,
    cwd: str | Path,
    out_dir: str | Path,
    port: int = _DEFAULT_PORT,
    pages: Sequence[str] = ("/",),
    ready_timeout_s: float = _DEFAULT_READY_TIMEOUT_S,
    viewport: tuple[int, int] = _DEFAULT_VIEWPORT,
    settle_ms: int = _DEFAULT_SETTLE_MS,
    timeout_ms: int = _DEFAULT_TIMEOUT_MS,
) -> list[Path]:
    """Launch ``streamlit run <app_script>``, capture its pages, tear down.

    :param app_script: path to the Streamlit app entrypoint (``.py``).
    :param cwd: working directory the streamlit subprocess runs in (the
        cloned target repo for the calc UI).
    :param out_dir: directory the PNGs are written to.
    :param port: localhost port streamlit binds (``--server.port``).
    :param pages: Streamlit page paths to capture (forwarded to
        :func:`capture_pages`).
    :param ready_timeout_s: max seconds to wait for the port to serve.
    :param viewport: forwarded to :func:`capture_pages`.
    :param settle_ms: forwarded to :func:`capture_pages`.
    :param timeout_ms: forwarded to :func:`capture_pages`.
    :returns: the captured PNG paths from :func:`capture_pages`, or ``[]``
        if streamlit never becomes ready / the streamlit binary is missing
        / any launch exception. The streamlit subprocess is ALWAYS torn
        down (process-tree kill) before returning.

    NEVER raises on the documented degrade path (see module docstring).
    """
    out_dir = Path(out_dir)
    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(app_script),
        "--server.headless",
        "true",
        "--server.port",
        str(port),
        "--server.address",
        "127.0.0.1",
    ]
    proc: subprocess.Popen[str] | None = None
    try:
        try:
            proc = subprocess.Popen(  # noqa: S603 -- fixed argv, no shell
                cmd,
                cwd=str(cwd),
                # DEVNULL, not PIPE: streamlit's output (startup banner +
                # per-request access logs + the calc app's prints) is never
                # read here, and over the multi-second capture window an
                # unread PIPE can fill the OS buffer and DEADLOCK streamlit
                # mid-serve (and leave the child unreaped at teardown).
                # Discarding at the OS level removes both risks; teardown's
                # _kill_process_tree + wait() then reaps cleanly.
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                # POSIX: put streamlit + its children in a fresh process
                # group so teardown signals the whole tree (no-op kwarg on
                # Windows). Mirrors _agentic_tools._tool_run_bash.
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            # streamlit module / python not launchable -> degrade.
            logger.warning(
                "judges.ui_capture.launch_and_capture: could not launch streamlit: %s: %s",
                type(exc).__name__,
                exc,
            )
            return []

        if not _poll_until_serving(port, ready_timeout_s):
            logger.warning(
                "judges.ui_capture.launch_and_capture: streamlit did not serve on "
                "port %d within %.1fs; tearing down and returning []",
                port,
                ready_timeout_s,
            )
            return []

        return capture_pages(
            f"http://127.0.0.1:{port}",
            out_dir,
            pages=pages,
            viewport=viewport,
            settle_ms=settle_ms,
            timeout_ms=timeout_ms,
        )
    except Exception as exc:  # noqa: BLE001 -- never crash the judge caller
        logger.warning(
            "judges.ui_capture.launch_and_capture: unexpected failure: %s: %s",
            type(exc).__name__,
            exc,
        )
        return []
    finally:
        # ALWAYS tear down the streamlit subprocess -- process-tree kill so
        # no orphaned streamlit (or its inner tornado workers) survive on
        # the substrate. Reuses the shared POSIX process-group discipline.
        if proc is not None and proc.poll() is None:
            _kill_process_tree(proc)
            try:
                proc.wait(timeout=_BASH_KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                pass
