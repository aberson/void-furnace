"""AppTest coverage for the Flow-page factory-profile caption (Phase FP Step 5).

Renders ``app._render_profile_summary`` through ``streamlit.testing.v1.AppTest``
(the same importlib-load harness the other Flow AppTests use: stub the state
collectors before exec_module so the page's ``main()`` never reaches the real
substrate, then invoke the helper under test directly). Points the loader at a
copy of the real v1 / v5 harness and asserts the profile caption carries the
name + provider class + judges-per-validate-step for each -- the Step 5
Done-when ("caption + judge-count annotation render for a v1 and v5 snapshot").
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REPO_HARNESS = _REPO_ROOT / "harness"
_APP_PATH = _REPO_ROOT / "src" / "void_furnace_ui" / "app.py"


def _seed_current(tmp_path: Path, version: str) -> Path:
    harness_dir = tmp_path / "harness"
    shutil.copytree(_REPO_HARNESS / version, harness_dir / version)
    (harness_dir / "CURRENT").write_text(f"{version}\n", encoding="utf-8")
    return harness_dir


def _install_state_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the page module's substrate paths at tmp_path (see graphical-view test)."""
    for name, var in (
        ("state", "VF_STATE_DIR"),
        ("runs", "VF_RUNS_DIR"),
        ("telemetry", "VF_TELEMETRY_DIR"),
        ("lock", "VF_LOCK_DIR"),
    ):
        d = tmp_path / name
        d.mkdir()
        monkeypatch.setenv(var, str(d))
    monkeypatch.setenv("VF_TARGET_REPO", "aberson/void_furnace_calc")


def _build_script() -> str:
    app_path = str(_APP_PATH).replace("\\", "/")
    return f"""
import importlib.util
from pathlib import Path

from void_furnace_ui.services import flow_state

# Stub the collectors BEFORE exec_module so the page's main() (run at import via
# st.navigation) doesn't reach the real state.db / gh substrate.
flow_state.collect_issue_stages = lambda *a, **k: ()
flow_state.collect_recent_completions = lambda *a, **k: ()

spec = importlib.util.spec_from_file_location("app_under_test", Path(r"{app_path}"))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# Invoke the helper under test directly (the Step 5 profile caption).
mod._render_profile_summary()
"""


@pytest.mark.parametrize(
    ("version", "name", "provider_class", "judges_phrase"),
    [
        ("v1", "robust", "paid", "2 judge"),
        ("v5", "local-only", "local", "1 judge"),
    ],
)
def test_profile_caption_renders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    name: str,
    provider_class: str,
    judges_phrase: str,
) -> None:
    _install_state_dirs(monkeypatch, tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(_seed_current(tmp_path, version)))

    at = AppTest.from_string(_build_script())
    at.run(timeout=20)

    assert not at.exception, at.exception
    captions = [c.value for c in at.caption]
    assert any(
        name in c and provider_class in c and judges_phrase in c and "Factory profile" in c
        for c in captions
    ), captions


def test_undeclared_profile_caption_renders_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An undeclared/fallback harness renders the caption with ``(undeclared)``.

    Covers the app-layer ``name or "(undeclared)"`` substitution the data-builder
    test can't reach: an empty harness dir -> missing CURRENT -> fallback snapshot
    (``name=None``) -> the caption must show the placeholder, not crash.
    """
    _install_state_dirs(monkeypatch, tmp_path)
    empty = tmp_path / "harness"
    empty.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(empty))

    at = AppTest.from_string(_build_script())
    at.run(timeout=20)

    assert not at.exception, at.exception
    captions = [c.value for c in at.caption]
    assert any("Factory profile" in c and "(undeclared)" in c for c in captions), captions
