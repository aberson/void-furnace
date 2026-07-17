"""AST guards on the UI page files.

Three invariants enforced statically:

1. `pages/1_Operator.py` must NOT import `streamlit_autorefresh` -- the
   Retro launchpad is operator-driven (F5-when-curious cadence) and any
   autorefresh would interrupt the operator while reading a retro.
2. No UI .py file may reference `st.secrets` -- the
   `.streamlit/secrets.toml` mechanism would create a duplicate token
   surface alongside `/etc/void_furnace/secrets.env` (banned by
   `.claude/rules/secrets-handling.md`). All config flows through env
   vars from the systemd `EnvironmentFile=`.
3. `.streamlit/secrets.toml` must not exist on disk in the repo
   (catches accidental commits).
"""

from __future__ import annotations

import ast
from pathlib import Path


def _repo_root() -> Path:
    """Resolve `<repo>/` relative to this test file (ascend twice)."""
    here = Path(__file__).resolve()
    return here.parent.parent.parent


def _ui_dir() -> Path:
    return _repo_root() / "src" / "void_furnace_ui"


def _all_ui_py_files() -> list[Path]:
    """Every .py file under `src/void_furnace_ui/` (recursive)."""
    return sorted(_ui_dir().rglob("*.py"))


def test_operator_page_no_autorefresh() -> None:
    """`pages/1_Operator.py` MUST NOT import `streamlit_autorefresh`.

    The Retro launchpad is operator-driven (F5-when-curious cadence);
    retros and merged-PR sets change rarely enough that an autorefresh
    would interrupt the operator while reading. Walks the AST for both
    `import streamlit_autorefresh` and `from streamlit_autorefresh
    import ...` shapes.
    """
    operator_path = _ui_dir() / "pages" / "1_Operator.py"
    assert operator_path.is_file(), f"expected Operator page at {operator_path}"

    source = operator_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(operator_path))

    offenders: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "streamlit_autorefresh":
                    offenders.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            if module == "streamlit_autorefresh":
                offenders.append((node.lineno, f"from {node.module} import ..."))

    assert offenders == [], (
        f"pages/1_Operator.py must not import streamlit_autorefresh "
        f"(Retro launchpad is operator-driven). Offenders: {offenders}"
    )


def test_health_page_imports_autorefresh() -> None:
    """`pages/2_Health.py` MUST import `streamlit_autorefresh`.

    The Health page hosts the iteration summary table (formerly its own
    `/Iterations` page) and the live timer/heartbeat/cost panels. A
    Health page that silently dropped the autorefresh import would
    leave operators staring at stale heartbeat ages. This 1-import
    floor is the cheap part of the contract; reviewers verify cadence.
    """
    health_path = _ui_dir() / "pages" / "2_Health.py"
    assert health_path.is_file(), f"expected Health page at {health_path}"

    source = health_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(health_path))

    imports_autorefresh = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "streamlit_autorefresh":
                    imports_autorefresh = True
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            if module == "streamlit_autorefresh":
                imports_autorefresh = True

    assert imports_autorefresh, (
        "pages/2_Health.py must import streamlit_autorefresh "
        "(30s page-level refresh for heartbeat + iteration summary)."
    )


def test_no_streamlit_secrets_attribute_access() -> None:
    """No UI .py file may reach `streamlit.secrets` by ANY syntactic shape."""
    _streamlit_aliases = {"st", "streamlit"}

    offenders: list[tuple[str, int, str]] = []
    for py_file in _all_ui_py_files():
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        rel = str(py_file.relative_to(_repo_root()))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in _streamlit_aliases
                and node.attr == "secrets"
            ):
                offenders.append((rel, node.lineno, f"{node.value.id}.secrets"))
            elif isinstance(node, ast.ImportFrom):
                module = (node.module or "").split(".")[0]
                if module == "streamlit":
                    for alias in node.names:
                        if alias.name == "secrets":
                            offenders.append((rel, node.lineno, "from streamlit import secrets"))

    assert offenders == [], (
        f"UI .py files must not reference `streamlit.secrets` in any shape "
        f"(use env vars + `Config.from_env()` instead). Offenders: {offenders}"
    )


def test_app_main_calls_render_list_view_exactly_once() -> None:
    """`app.py::main()` MUST call `_render_list_view` exactly once.

    Regression guard for the duplicate-element-key crash from 2026-05-20:
    the inline-expand refactor (commit 4f1f2f9) moved the list-view call
    to the top of `main()` but a sibling `else: _render_list_view(stages)`
    from the old if/else (list OR detail) structure registered the
    dataframe widget twice and Streamlit 1.57 raised
    StreamlitDuplicateElementKey on key='flow_list_table'. The guard
    now targets `app.py` since Flow IS the landing page.
    """
    app_path = _ui_dir() / "app.py"
    assert app_path.is_file(), f"expected app.py at {app_path}"

    source = app_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(app_path))

    main_func: ast.FunctionDef | None = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            main_func = node
            break
    assert main_func is not None, "app.py must define `def main()`"

    list_view_calls: list[int] = []
    for node in ast.walk(main_func):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_render_list_view"
        ):
            list_view_calls.append(node.lineno)

    assert len(list_view_calls) == 1, (
        f"app.py::main() must call _render_list_view exactly once "
        f"(got {len(list_view_calls)} at lines {list_view_calls}). "
        f"A second call registers the dataframe widget twice and triggers "
        f"StreamlitDuplicateElementKey on the no-selection page-load path."
    )


def test_operator_page_has_no_launch_cmd() -> None:
    """`pages/1_Operator.py` MUST NOT reference a ``launch_cmd`` name.

    L4 (Phase 2-late) deleted the per-PR ``st.code(launch_cmd, ...)``
    block from ``_render_retro_tab`` because the operator-launcher's
    ``retro-start`` catalog entry (shipped in L3) supersedes the
    copy-paste hint. This guard walks the AST for any
    ``Name(id="launch_cmd")`` occurrence — either an assignment target
    or a value reference — and asserts zero. Cleanest single-rule
    expression of "the launch_cmd codepath is gone" that also catches
    a partial revert (e.g. someone re-introduces the assignment without
    the ``st.code`` call, or vice versa).
    """
    operator_path = _ui_dir() / "pages" / "1_Operator.py"
    assert operator_path.is_file(), f"expected Operator page at {operator_path}"

    source = operator_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(operator_path))

    offenders: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "launch_cmd":
            offenders.append((node.lineno, "Name(id='launch_cmd')"))

    assert offenders == [], (
        f"pages/1_Operator.py must not reference `launch_cmd` (L4 removed "
        f"the per-PR `st.code(launch_cmd, ...)` block — operator launches "
        f"retros via the operator-launcher's `retro-start` entry now). "
        f"Offenders: {offenders}"
    )


def test_no_streamlit_secrets_toml_on_disk() -> None:
    """`.streamlit/secrets.toml` must not exist in the repo."""
    repo = _repo_root()
    secrets_path = repo / ".streamlit" / "secrets.toml"
    assert not secrets_path.exists(), (
        f".streamlit/secrets.toml must not exist (creates a duplicate "
        f"token surface alongside /etc/void_furnace/secrets.env). "
        f"Found at: {secrets_path}"
    )


# (page_name, is_app_py) — the Flow surface lives in app.py post-collapse;
# every other page sits under pages/. AST guards below treat app.py via
# its own path (no pages/ prefix).
_BANNER_PAGES: tuple[tuple[str, bool], ...] = (
    ("app.py", True),
    ("1_Operator.py", False),
    ("2_Health.py", False),
)


def test_pause_banner_wired_on_all_pages() -> None:
    """All user-facing pages MUST import + call ``render_pause_banner``.

    The Phase B `_banner.py` docstring claims "banner visible on every
    page", but a refactor could silently drop the call from one page
    and the operator would only notice when the next pause failed to
    surface. AST guard catches the regression statically:

    1. The page must IMPORT ``render_pause_banner`` (either as
       ``from void_furnace_ui._banner import render_pause_banner`` or
       as ``from void_furnace_ui import _banner`` -- the former is the
       project convention, asserted directly).
    2. The page's ``main()`` function body must contain at least one
       ``Call`` node whose func is ``Name('render_pause_banner')``.
    """
    missing: list[tuple[str, str]] = []
    for page_name, is_app_py in _BANNER_PAGES:
        page_path = _ui_dir() / page_name if is_app_py else _ui_dir() / "pages" / page_name
        assert page_path.is_file(), f"expected page at {page_path}"
        source = page_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(page_path))

        imports_banner = False
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module == "void_furnace_ui._banner":
                    for alias in node.names:
                        if alias.name == "render_pause_banner":
                            imports_banner = True
        if not imports_banner:
            missing.append(
                (page_name, "no `from void_furnace_ui._banner import render_pause_banner`")
            )
            continue

        main_func: ast.FunctionDef | None = None
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "main":
                main_func = node
                break
        if main_func is None:
            missing.append((page_name, "no `def main()` at module top level"))
            continue

        call_count = 0
        for node in ast.walk(main_func):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "render_pause_banner"
            ):
                call_count += 1
        if call_count < 1:
            missing.append((page_name, "main() does not call render_pause_banner(...)"))

    assert missing == [], (
        "Every UI page must import + invoke render_pause_banner inside "
        "main() so the factory-paused state is visible regardless of "
        f"which page the operator entered. Offenders: {missing}"
    )


def test_operator_page_has_no_submit_tab() -> None:
    """No `_render_submit_tab` def + no `VOID_FURNACE_UI_SUBMIT_TAB` env-var ref.

    L5 (Phase 2-late) deleted the UI Submit tab entirely — issues are now
    filed via the operator-launcher's ``submit-issue-target`` catalog entry
    on `:8503`. This guard catches accidental re-introduction by walking
    the AST for:

    1. Any ``FunctionDef`` named ``_render_submit_tab``.
    2. Any reference to the env var ``VOID_FURNACE_UI_SUBMIT_TAB`` (string
       constant in the source, picked up via ``ast.Constant`` walk).
    """
    operator_path = _ui_dir() / "pages" / "1_Operator.py"
    assert operator_path.is_file(), f"expected Operator page at {operator_path}"

    source = operator_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(operator_path))

    offenders: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_render_submit_tab":
            offenders.append((node.lineno, "FunctionDef(_render_submit_tab)"))
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value == "VOID_FURNACE_UI_SUBMIT_TAB"
        ):
            offenders.append((node.lineno, "Constant('VOID_FURNACE_UI_SUBMIT_TAB')"))

    assert offenders == [], (
        f"pages/1_Operator.py must not define `_render_submit_tab` nor reference "
        f"`VOID_FURNACE_UI_SUBMIT_TAB` (L5 removed the Submit tab entirely — operator "
        f"files issues via the launcher's `submit-issue-target` entry). "
        f"Offenders: {offenders}"
    )
