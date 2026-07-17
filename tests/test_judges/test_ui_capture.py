"""Tests for void_furnace.judges.ui_capture (Phase OMR Step 9).

Three tiers, matching the build-step brief:

1. UNIT (capture_pages logic, NO real browser): a fake
   ``playwright.sync_api.sync_playwright`` is patched into the module
   namespace so the test asserts the ported capture.mjs CALL SEQUENCE --
   domcontentloaded goto, the stSidebar/stMain waits, the settle, the
   scrollHeight evaluate -> viewport-resize-WHEN-tall, the
   screenshot(full_page=True) per page -- and the returned PNG path list.
   The tall vs short ``page.evaluate`` height drives the resize-fires /
   resize-does-not-fire assertions.

2. UNIT (defensive): ``launch_and_capture`` when the streamlit port never
   serves -> returns [] per the return-[] contract AND tears the
   subprocess down (terminate/kill called). The subprocess is mocked so
   no real streamlit launches.

3. REAL SMOKE (skip-if-unavailable): writes a trivial 1-line streamlit
   app to tmp, calls ``launch_and_capture``, asserts a PNG was produced --
   but SKIPS when chromium is not installed (module-level probe), so the
   dev-box gate (no chromium) stays green. Runs on the substrate after
   ``playwright install chromium``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from void_furnace.judges import ui_capture

# ---------------------------------------------------------------------
# Fake Playwright object graph -- records the call sequence
# ---------------------------------------------------------------------


class _FakePage:
    """Records every capture call so a test can assert the ported sequence.

    ``evaluate`` returns whatever height was injected at construction time,
    so a test can drive the tall-page (resize fires) vs short-page (resize
    does not fire) branch.
    """

    def __init__(self, evaluate_height: int) -> None:
        self._evaluate_height = evaluate_height
        self.calls: list[tuple[str, Any]] = []
        self.viewport_sizes: list[dict[str, int]] = []
        self.goto_kwargs: list[dict[str, Any]] = []
        self.waited_selectors: list[str] = []
        self.screenshot_paths: list[str] = []

    def set_viewport_size(self, size: dict[str, int]) -> None:
        self.viewport_sizes.append(dict(size))
        self.calls.append(("set_viewport_size", dict(size)))

    def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        self.goto_kwargs.append({"url": url, "wait_until": wait_until, "timeout": timeout})
        self.calls.append(("goto", {"url": url, "wait_until": wait_until}))

    def wait_for_selector(self, selector: str, *, timeout: int) -> None:
        self.waited_selectors.append(selector)
        self.calls.append(("wait_for_selector", selector))

    def wait_for_timeout(self, ms: int) -> None:
        self.calls.append(("wait_for_timeout", ms))

    def evaluate(self, _expr: str) -> int:
        self.calls.append(("evaluate", None))
        return self._evaluate_height

    def screenshot(self, *, path: str, full_page: bool) -> None:
        # Write a real (empty) file so the returned Path exists on disk,
        # mirroring what the real screenshot does.
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"")
        self.screenshot_paths.append(path)
        self.calls.append(("screenshot", {"path": path, "full_page": full_page}))


class _FakeBrowser:
    def __init__(self, page: _FakePage) -> None:
        self._page = page
        self.closed = False

    def new_page(self, *, viewport: dict[str, int]) -> _FakePage:
        self._page.calls.append(("new_page", dict(viewport)))
        return self._page

    def close(self) -> None:
        self.closed = True
        self._page.calls.append(("browser.close", None))


class _FakeChromium:
    def __init__(self, browser: _FakeBrowser) -> None:
        self._browser = browser

    def launch(self, *, headless: bool) -> _FakeBrowser:
        return self._browser


class _FakePlaywrightCtx:
    def __init__(self, page: _FakePage) -> None:
        self.chromium = _FakeChromium(_FakeBrowser(page))


class _FakeSyncPlaywright:
    """Context-manager returned by the patched ``sync_playwright()``."""

    def __init__(self, page: _FakePage) -> None:
        self._ctx = _FakePlaywrightCtx(page)

    def __enter__(self) -> _FakePlaywrightCtx:
        return self._ctx

    def __exit__(self, *exc: object) -> bool:
        return False


def _patch_playwright(monkeypatch: pytest.MonkeyPatch, page: _FakePage) -> None:
    """Patch ``playwright.sync_api.sync_playwright`` so the lazy import
    inside ``capture_pages`` resolves to our fake."""
    import sys
    import types

    fake_module = types.ModuleType("playwright.sync_api")
    fake_module.sync_playwright = lambda: _FakeSyncPlaywright(page)  # type: ignore[attr-defined]
    pkg = types.ModuleType("playwright")
    monkeypatch.setitem(sys.modules, "playwright", pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_module)


# ---------------------------------------------------------------------
# (1) capture_pages -- call sequence + tall-page resize
# ---------------------------------------------------------------------


def test_capture_pages_drives_the_ported_sequence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Tall page (height 5000 > 1080 viewport) -> resize MUST fire.
    page = _FakePage(evaluate_height=5000)
    _patch_playwright(monkeypatch, page)

    result = ui_capture.capture_pages(
        "http://127.0.0.1:8599",
        tmp_path,
        pages=("/",),
    )

    # Returned the one written PNG, and it exists on disk.
    assert result == [tmp_path / "root.png"]
    assert result[0].exists()

    # goto used domcontentloaded (NOT networkidle) at the page URL.
    assert page.goto_kwargs[0]["wait_until"] == "domcontentloaded"
    assert page.goto_kwargs[0]["url"] == "http://127.0.0.1:8599/"

    # Both Streamlit selectors were waited for, sidebar BEFORE main.
    assert page.waited_selectors == [
        '[data-testid="stSidebar"]',
        '[data-testid="stMain"]',
    ]

    # The settle (2000 ms default) fired.
    assert ("wait_for_timeout", 2000) in page.calls

    # scrollHeight was read via evaluate.
    assert ("evaluate", None) in page.calls

    # Exactly one full-page screenshot, at the root path.
    assert page.screenshot_paths == [str(tmp_path / "root.png")]
    assert ("screenshot", {"path": str(tmp_path / "root.png"), "full_page": True}) in page.calls

    # Browser was closed.
    assert any(c[0] == "browser.close" for c in page.calls)


def test_capture_pages_resize_fires_when_main_is_tall(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    page = _FakePage(evaluate_height=5000)  # tall
    _patch_playwright(monkeypatch, page)

    ui_capture.capture_pages("http://127.0.0.1:8599", tmp_path, pages=("/",))

    # The tall-page resize sets the viewport to scrollHeight + margin (40).
    resize_sizes = [s for s in page.viewport_sizes if s["height"] == 5000 + 40]
    assert resize_sizes == [{"width": 1920, "height": 5040}]


def test_capture_pages_resize_does_not_fire_when_main_is_short(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    page = _FakePage(evaluate_height=500)  # short (< 1080 viewport)
    _patch_playwright(monkeypatch, page)

    ui_capture.capture_pages("http://127.0.0.1:8599", tmp_path, pages=("/",))

    # No viewport was resized to the (small) scrollHeight + margin: every
    # set_viewport_size is the base 1080 reset, never 540.
    assert page.viewport_sizes, "expected at least one set_viewport_size call"
    assert all(s["height"] == 1080 for s in page.viewport_sizes)


def test_capture_pages_multipage_returns_one_png_per_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    page = _FakePage(evaluate_height=500)
    _patch_playwright(monkeypatch, page)

    result = ui_capture.capture_pages(
        "http://127.0.0.1:8599",
        tmp_path,
        pages=("/", "/Health"),
    )

    assert result == [tmp_path / "root.png", tmp_path / "Health.png"]
    # Two gotos, one per page, each domcontentloaded.
    assert [g["url"] for g in page.goto_kwargs] == [
        "http://127.0.0.1:8599/",
        "http://127.0.0.1:8599/Health",
    ]


def test_capture_pages_partial_success_when_one_page_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A per-page capture failure is logged and skipped; capture_pages
    returns the PNGs captured BEFORE the failure (a PARTIAL list, distinct
    from []). Step 10's judge distinguishes partial from empty, so this
    documented contract is load-bearing."""

    class _FailSecondScreenshotPage(_FakePage):
        def screenshot(self, *, path: str, full_page: bool) -> None:
            # Page 1 (root) succeeds; page 2 (Health) raises mid-capture.
            if len(self.screenshot_paths) >= 1:
                raise RuntimeError("simulated per-page capture failure")
            super().screenshot(path=path, full_page=full_page)

    page = _FailSecondScreenshotPage(evaluate_height=500)
    _patch_playwright(monkeypatch, page)

    result = ui_capture.capture_pages(
        "http://127.0.0.1:8599",
        tmp_path,
        pages=("/", "/Health"),
    )

    # Only the first page's PNG is returned -- partial, not [] and not both.
    assert result == [tmp_path / "root.png"]
    assert (tmp_path / "root.png").exists()
    assert not (tmp_path / "Health.png").exists()
    # The browser was still closed despite the mid-loop failure.
    assert any(c[0] == "browser.close" for c in page.calls)


def test_capture_pages_returns_empty_when_playwright_not_importable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import builtins

    real_import = builtins.__import__

    def _no_playwright(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "playwright.sync_api" or name.startswith("playwright"):
            raise ImportError("no playwright")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_playwright)

    # Degrades to [] (does NOT raise) when the optional extra is absent.
    assert ui_capture.capture_pages("http://127.0.0.1:8599", tmp_path) == []


def test_capture_pages_returns_empty_when_chromium_launch_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    page = _FakePage(evaluate_height=500)

    class _ExplodingChromium:
        def launch(self, *, headless: bool) -> Any:
            raise RuntimeError("Executable doesn't exist; run 'playwright install'")

    class _ExplodingCtx:
        chromium = _ExplodingChromium()

    class _ExplodingPW:
        def __enter__(self) -> _ExplodingCtx:
            return _ExplodingCtx()

        def __exit__(self, *exc: object) -> bool:
            return False

    import sys
    import types

    fake_module = types.ModuleType("playwright.sync_api")
    fake_module.sync_playwright = lambda: _ExplodingPW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_module)

    # Missing-browser launch failure -> [] (no crash), nothing written.
    assert ui_capture.capture_pages("http://127.0.0.1:8599", tmp_path) == []
    assert not page.screenshot_paths


# ---------------------------------------------------------------------
# (2) launch_and_capture -- defensive teardown when port never serves
# ---------------------------------------------------------------------


class _FakeProc:
    """A fake subprocess.Popen that never exits on its own; records the
    teardown calls (terminate/kill via _kill_process_tree's Windows branch,
    or wait)."""

    def __init__(self) -> None:
        self.pid = 4242
        self.terminated = False
        self.killed = False
        self._polls = 0

    def poll(self) -> int | None:
        # Always "still running" so the finally block tears it down.
        return None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        return 0


def test_launch_and_capture_returns_empty_and_tears_down_when_never_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_proc = _FakeProc()

    # Mock Popen so no real streamlit launches.
    monkeypatch.setattr(
        ui_capture.subprocess,
        "Popen",
        lambda *a, **k: fake_proc,
    )
    # Readiness poll always fails within the (short) timeout.
    monkeypatch.setattr(ui_capture, "_poll_until_serving", lambda port, t: False)

    # Capture the teardown: force the Windows branch of _kill_process_tree
    # (proc.kill()) so the test is platform-independent -- patch the symbol
    # the module imported.
    killed: dict[str, bool] = {"called": False}

    def _fake_kill(proc: Any) -> None:
        killed["called"] = True
        proc.kill()

    monkeypatch.setattr(ui_capture, "_kill_process_tree", _fake_kill)

    app = tmp_path / "app.py"
    app.write_text("import streamlit as st\n", encoding="utf-8")

    result = ui_capture.launch_and_capture(
        app,
        cwd=tmp_path,
        out_dir=tmp_path / "out",
        ready_timeout_s=0.1,
    )

    assert result == []
    assert killed["called"] is True
    assert fake_proc.killed is True


def test_launch_and_capture_returns_empty_when_streamlit_binary_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _boom(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("streamlit not found")

    monkeypatch.setattr(ui_capture.subprocess, "Popen", _boom)

    app = tmp_path / "app.py"
    app.write_text("import streamlit as st\n", encoding="utf-8")

    # Launch failure -> [] (no crash); nothing to tear down.
    assert (
        ui_capture.launch_and_capture(
            app, cwd=tmp_path, out_dir=tmp_path / "out", ready_timeout_s=0.1
        )
        == []
    )


def test_launch_and_capture_calls_capture_pages_when_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_proc = _FakeProc()
    monkeypatch.setattr(ui_capture.subprocess, "Popen", lambda *a, **k: fake_proc)
    monkeypatch.setattr(ui_capture, "_poll_until_serving", lambda port, t: True)
    monkeypatch.setattr(ui_capture, "_kill_process_tree", lambda proc: proc.kill())

    captured_args: dict[str, Any] = {}

    def _fake_capture(url: str, out_dir: Any, **kwargs: Any) -> list[Path]:
        captured_args["url"] = url
        captured_args["out_dir"] = out_dir
        captured_args["pages"] = kwargs.get("pages")
        return [Path(out_dir) / "root.png"]

    monkeypatch.setattr(ui_capture, "capture_pages", _fake_capture)

    app = tmp_path / "app.py"
    app.write_text("import streamlit as st\n", encoding="utf-8")

    result = ui_capture.launch_and_capture(
        app,
        cwd=tmp_path,
        out_dir=tmp_path / "out",
        port=8599,
        pages=("/", "/Health"),
        ready_timeout_s=0.1,
    )

    assert result == [tmp_path / "out" / "root.png"]
    # Forwarded the localhost base URL + pages to capture_pages.
    assert captured_args["url"] == "http://127.0.0.1:8599"
    assert captured_args["pages"] == ("/", "/Health")
    # Subprocess still torn down even on the happy path.
    assert fake_proc.killed is True


# ---------------------------------------------------------------------
# (3) Real smoke -- skip when chromium is not installed
# ---------------------------------------------------------------------


def _chromium_available() -> bool:
    """True iff the playwright extra AND a chromium binary are installed.

    Used to SKIP the real smoke on boxes without ``playwright install
    chromium`` (the dev box, CI) -- it must NOT fail the gate there. The
    smoke runs on the substrate after the browser install (Step 2-class
    operator work).
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return False
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            browser.close()
        return True
    except Exception:
        return False


@pytest.mark.skipif(
    not _chromium_available(),
    reason="chromium not installed (run 'playwright install chromium'); "
    "real smoke runs on the substrate only",
)
def test_real_smoke_captures_a_png_of_a_trivial_streamlit_app(tmp_path: Path) -> None:
    app = tmp_path / "trivial_app.py"
    app.write_text(
        "import streamlit as st\nst.title('omr9 smoke')\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "shots"
    result = ui_capture.launch_and_capture(
        app,
        cwd=tmp_path,
        out_dir=out_dir,
        port=8597,
        pages=("/",),
        ready_timeout_s=60.0,
    )

    assert result, "expected at least one PNG from the real Streamlit capture"
    png = result[0]
    assert png.exists()
    assert png.stat().st_size > 0
