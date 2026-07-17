"""Streamlit app: searchable table of commands that spawn PowerShell windows.

Run via ``operator-launcher/run-launcher.ps1`` on Windows.

Layout:
- Sidebar: search box + category chips. Command changes (add / edit / remove)
  are made by hand-editing ``operator-launcher/catalog.yaml`` (the UI re-reads
  it every ~2s).
- Main: a table of rows (▶ | icon | title | ⓘ | command). Clicking Run (▶) on
  a row with arguments opens an inline form below the table; clicking Run
  without arguments fires immediately (after optional confirm modal).
"""

from __future__ import annotations

import html
import tempfile
import time
from pathlib import Path

import streamlit as st

from void_furnace_launcher.catalog import (
    Catalog,
    CommandEntry,
    default_catalog_path,
    default_help_path,
    load_catalog,
    load_command_help,
)
from void_furnace_launcher.runner import (
    record_run,
    spawn_powershell,
    substitute_args,
)

# Column ratios for the table: ▶ | icon (=category) | title | ⓘ | command.
# Category text was dropped — the icon now IS the category, with the
# sidebar acting as the icon→category legend. The narrow ⓘ column sits
# between title and command (width borrowed from command) and shows a
# plain-language hover tooltip from documentation/wiki/launcher-commands.md.
_ROW_RATIOS = [3, 2, 10, 1, 18]
_TITLE_TRUNCATE = 60
# Set high — the command column uses CSS ellipsis to cap visible width;
# the full string lives in the hover tooltip.
_CMD_TRUNCATE = 250

# One canonical icon per category. Unknown categories fall back to the
# row's own icon, then to a default gear. Add entries here when you add
# a category in catalog.yaml.
_CATEGORY_ICONS: dict[str, str] = {
    "Run factory": "🏭",
    "Cleanup & reset": "🧹",
    "Iterations": "🌀",
    "GitHub": "🐙",
    "Deploy & UI": "🚢",
    "Diagnostics": "📡",
    "Local models": "🦙",
    "Harness & benchmarks": "⚖️",
    "Autoresearch": "🧬",
    "Misc": "⚙",
}
_DEFAULT_CATEGORY_ICON = "⚙"

# Tighten the default Streamlit page padding + row spacing + button
# chrome so the table fits ~3-4 more rows on screen and the icon-only
# buttons stop looking chunky. Targets both legacy and newer selectors
# so it survives Streamlit version bumps.
_CUSTOM_CSS = """
<style>
/* Page-level padding — shave the giant top margin. */
.block-container,
[data-testid="stMainBlockContainer"] {
    padding-top: 1rem !important;
    padding-bottom: 1rem !important;
    padding-left: 1rem !important;
    padding-right: 0.5rem !important;
}

/* Compress vertical gap between rows (each row = one stHorizontalBlock). */
[data-testid="stVerticalBlock"] {
    gap: 0.25rem !important;
}

/* Tighten the horizontal gap between columns within a row so title
   doesn't sit in a wide moat between play and command. */
[data-testid="stHorizontalBlock"] {
    gap: 0.5rem !important;
}

/* Drop element-container bottom margin so rows nest tightly. */
[data-testid="stElementContainer"] {
    margin-bottom: 0 !important;
}

/* Icon-only buttons — small, square-ish, centered in their column. */
.stButton > button {
    padding: 0.15rem 0.5rem !important;
    min-height: 1.7rem !important;
    line-height: 1 !important;
    font-size: 0.95rem !important;
}
[data-testid="stColumn"] .stButton {
    display: flex;
    justify-content: center;
}

/* Sticky table header: the first horizontal block in the main content
   area is the column-label row, so anchor it to the top on scroll.
   `top: 3rem` clears Streamlit's fixed "Deploy / ⋮" chrome bar; without
   it the header gets hidden under the toolbar. */
[data-testid="stMainBlockContainer"] [data-testid="stHorizontalBlock"]:first-of-type {
    position: sticky;
    top: 3rem;
    background: var(--background-color, #0e1117);
    z-index: 10;
    padding-top: 0.6rem;
    padding-bottom: 0.6rem;
    border-bottom: 2px solid rgba(128, 128, 128, 0.4);
    margin-bottom: 0.25rem;
}
</style>
"""

# Inline-styled command cell: monospace, single-line, ellipsis at the
# column boundary. Full command shows up as a native browser tooltip.
_CMD_CELL_STYLE = (
    "white-space:nowrap;"
    "overflow:hidden;"
    "text-overflow:ellipsis;"
    "font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;"
    "font-size:0.85rem;"
)


def _sweep_stale_tempfiles(
    temp_dir: Path | None = None,
    *,
    max_age_seconds: int = 3600,
) -> int:
    """Best-effort cleanup of orphan ``vf-launcher-*.md`` tempfiles.

    :func:`void_furnace_launcher.runner.prepare_args` writes
    ``vf-launcher-*.md`` files via ``tempfile.NamedTemporaryFile(delete=False)``
    and relies on the spawned PowerShell template's ``Remove-Item`` finally
    block to clean up. When the operator force-kills the PowerShell window
    before that finally runs, the file is orphaned in ``%TEMP%`` and
    accumulates over time (bug #92). Called at module load by
    :func:`_bootstrap` so the leak stays bounded roughly across operator
    sessions.

    ``temp_dir`` defaults to ``tempfile.gettempdir()``; pass an explicit
    directory in tests. Any matching file whose ``now - mtime`` exceeds
    ``max_age_seconds`` (default 3600 — well past any legitimate in-flight
    PowerShell window where the operator is still mid-edit) is unlinked.
    Returns the count of files successfully unlinked.

    Per-file errors (permission denied, vanished between scan and unlink,
    a matching path that turns out to be a directory) are swallowed — this
    is a best-effort housekeeping pass, not a correctness guarantee.
    """
    if temp_dir is None:
        temp_dir = Path(tempfile.gettempdir())
    if not temp_dir.exists():
        return 0

    now = time.time()
    unlinked = 0
    try:
        candidates = list(temp_dir.glob("vf-launcher-*.md"))
    except OSError:
        return 0

    for path in candidates:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if now - mtime <= max_age_seconds:
            continue
        try:
            path.unlink()
        except OSError:
            continue
        unlinked += 1
    return unlinked


def _bootstrap() -> None:
    """Module-load-time side effects. Runs before ``st.set_page_config``.

    Currently: bounds the ``vf-launcher-*.md`` tempfile leak (#92).
    Errors are swallowed — bootstrap must never block app startup.
    """
    try:
        _sweep_stale_tempfiles()
    except OSError:
        pass


_bootstrap()


def _filter(catalog: Catalog, query: str, category: str | None) -> list[CommandEntry]:
    needle = query.strip().lower()
    out: list[CommandEntry] = []
    for e in catalog.entries:
        if category and e.category != category:
            continue
        if needle:
            hay = " ".join([e.id, e.title, e.description, e.command, e.category, *e.tags]).lower()
            if needle not in hay:
                continue
        out.append(e)
    return out


def _truncate(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _trim_command_preview(command: str, limit: int = 80) -> str:
    """First non-empty line of the command, truncated for the card preview."""
    for line in command.splitlines():
        s = line.strip()
        if s:
            return _truncate(s, limit)
    return ""


def _ensure_catalog_state() -> tuple[Path, Catalog]:
    path = default_catalog_path()
    catalog = load_catalog(path)
    return path, catalog


def _category_icon(category: str, fallback: str = "") -> str:
    """Return the canonical icon for a category, or the fallback."""
    return _CATEGORY_ICONS.get(category, fallback or _DEFAULT_CATEGORY_ICON)


def _render_header_row() -> None:
    """Small caption row above the table — column labels.

    The first horizontal block in the main content area; CSS makes
    it sticky to the top of the scroll viewport.
    """
    cols = st.columns(_ROW_RATIOS, vertical_alignment="center")
    labels = ("", "", "title", "", "command")
    for col, label in zip(cols, labels, strict=True):
        with col:
            if label:
                st.caption(f"**{label}**")


def _render_row(
    entry: CommandEntry,
    run_state_key: str,
    help_map: dict[str, str],
) -> None:
    """One table row: ▶ | icon (=category) | title | ⓘ | command.

    The icon column shows the entry's category icon (legend is in the
    sidebar). The ⓘ column carries a plain-language hover tooltip — the
    entry's explanation from ``launcher-commands.md`` (``help_map``), falling
    back to the catalog ``description``. Full command text lives in a ``title``
    tooltip on the command cell.
    """
    cols = st.columns(_ROW_RATIOS, vertical_alignment="center")
    with cols[0]:
        if st.button("▶", key=f"run-{entry.id}", help="Run"):
            st.session_state[run_state_key] = entry.id
    with cols[1]:
        cat_icon = _category_icon(entry.category, fallback=entry.icon)
        tooltip = html.escape(entry.category)
        st.markdown(
            f'<span title="{tooltip}" style="font-size:1.1rem;">{cat_icon}</span>',
            unsafe_allow_html=True,
        )
    with cols[2]:
        title_text = html.escape(_truncate(entry.title, _TITLE_TRUNCATE))
        st.markdown(f"**{title_text}**")
    with cols[3]:
        help_text = help_map.get(entry.id) or entry.description or ""
        if help_text:
            st.markdown(
                f'<span title="{html.escape(help_text)}" '
                f'style="cursor:help; color:#9aa0a6;">ⓘ</span>',
                unsafe_allow_html=True,
            )
    with cols[4]:
        preview = _trim_command_preview(entry.command, limit=_CMD_TRUNCATE)
        if preview:
            cmd_tooltip = html.escape(entry.command.strip())
            cmd_text = html.escape(preview)
            st.markdown(
                f'<div style="{_CMD_CELL_STYLE}" title="{cmd_tooltip}">{cmd_text}</div>',
                unsafe_allow_html=True,
            )


def _render_run_panel(
    entry: CommandEntry,
    run_state_key: str,
) -> None:
    """Inline panel below the grid: collect args, confirm if needed, spawn.

    State machine (each step is one Streamlit script run):

    1. First render — panel just opened. Show the args form (if any) and a
       Spawn button. No `submitted` state in session.
    2. Operator clicks Spawn — Streamlit captures form widget values into
       ``session_state`` (under each widget's key), reruns the script with
       ``form_submit_button`` returning True ONCE.
    3. We read the operator's typed values from ``session_state`` (NOT
       from the widget return value — see below) and stash them in
       ``session_state[<submit_state_key>]`` so they survive the next rerun.
    4. If ``entry.confirm`` is True, render the warning + checkbox. The
       checkbox click triggers another rerun where ``form_submit_button``
       now returns False (it only fires once per click). The persisted
       submission state from step 3 carries us through. Bug #114 was that
       the original code re-checked the one-shot ``submitted`` flag here
       and treated the confirm rerun as "form not yet submitted", silently
       no-opping the spawn.
    5. Spawn fires (or surfaces a clean error). Submission state is
       cleared so re-opening the panel starts fresh.

    Empty-arg guard: if any required arg (one whose ``ArgSpec.default``
    is empty) submits as an empty string, surface an explicit error
    rather than silently substituting ``""`` into the command template.
    The original code passed empty-string values straight through to
    ``substitute_args``, producing cryptic downstream errors (e.g.
    ``ollama pull`` reporting ``Error: accepts 1 arg(s), received 0``).
    The operator hit this on substrate-ollama-pull twice in a row before
    the third attempt happened to capture the typed value successfully.
    Operators who genuinely want to pass an empty value can set
    ``default=" "`` (or any non-empty placeholder) in the catalog to
    opt out of the guard.

    Why we read ``st.session_state[widget_key]`` instead of the widget's
    return value: inside an ``st.form``, widget return values reflect
    whatever the widget would render this run; the form-submit capture
    happens before our re-run, so ``session_state`` is the canonical
    source of truth for "what did the operator actually type when they
    clicked Spawn". Reading from session_state is also what makes the
    persisted-submission pattern work — we can't re-run the in-form
    code paths after the form widget unmounts.
    """
    st.markdown("---")
    st.subheader(f"Run · {entry.icon} {entry.title}".strip())
    st.code(entry.command, language="powershell")

    submit_state_key = f"run-submit-state-{entry.id}"

    if entry.arguments:
        # Pre-flight: detect any ArgSpec with an unsupported widget type
        # BEFORE opening the form. A `return` from inside the form block
        # would skip `st.form_submit_button`, stranding the operator with
        # no way to dismiss the form (Bug L3).
        unknown_specs = [
            spec for spec in entry.arguments if spec.type not in {"text_input", "text_area"}
        ]
        if unknown_specs:
            for spec in unknown_specs:
                st.error(f"Unknown widget type: {spec.type!r}")
            if st.button("Cancel", key=f"run-cancel-{entry.id}"):
                st.session_state.pop(run_state_key, None)
                st.session_state.pop(submit_state_key, None)
                st.rerun()
            return
        with st.form(f"args-form-{entry.id}"):
            for spec in entry.arguments:
                widget_key = f"arg-{entry.id}-{spec.name}"
                if spec.type == "text_input":
                    st.text_input(
                        spec.name,
                        value=spec.default,
                        placeholder=spec.hint,
                        key=widget_key,
                    )
                else:
                    # Pre-flight above guarantees spec.type == "text_area" here.
                    st.text_area(
                        spec.name,
                        value=spec.default,
                        placeholder=spec.hint,
                        key=widget_key,
                        height=160,
                    )
            submitted = st.form_submit_button("Spawn PowerShell window")
        # form_submit_button returns True exactly once per click. Persist
        # the captured args in session_state so a follow-up rerun (e.g.
        # the confirm checkbox click) doesn't lose the submission. Bug #114.
        if submitted:
            captured: dict[str, str] = {}
            for spec in entry.arguments:
                widget_key = f"arg-{entry.id}-{spec.name}"
                # session_state is the source of truth post-submit; the
                # widget return value above is just for the in-form render.
                captured[spec.name] = str(st.session_state.get(widget_key, ""))
            st.session_state[submit_state_key] = captured
        elif submit_state_key not in st.session_state:
            if st.button("Cancel", key=f"run-cancel-{entry.id}"):
                st.session_state.pop(run_state_key, None)
                st.rerun()
            return
        args: dict[str, str] = dict(st.session_state[submit_state_key])
    else:
        # Argument-less entries: no form, no captured state. The Spawn
        # path runs immediately on first render. (Existing behavior.)
        args = {}
        st.session_state.setdefault(submit_state_key, {})

    # Empty-arg guard: catch operator-submitted-blank BEFORE substitution.
    # An arg whose ArgSpec.default is the empty string is treated as
    # required; an arg whose default is non-empty (operator intentionally
    # cleared it) is allowed to pass through as empty.
    empty_required: list[str] = []
    for spec in entry.arguments:
        if spec.default == "" and args.get(spec.name, "") == "":
            empty_required.append(spec.name)
    if empty_required:
        st.error(
            "Please fill in: " + ", ".join(empty_required) + ". "
            '(Empty values would substitute as `""` into the command and '
            "usually produce cryptic downstream errors; if you genuinely "
            "want to pass an empty value, set the arg's default to a non-"
            "empty placeholder in the catalog.)"
        )
        if st.button("Cancel", key=f"run-cancel-{entry.id}"):
            st.session_state.pop(run_state_key, None)
            st.session_state.pop(submit_state_key, None)
            st.rerun()
        return

    confirmed = True
    if entry.confirm:
        st.warning(f"⚠ This command is marked destructive: `{entry.id}`")
        confirmed = st.checkbox("Yes, I'm sure", key=f"confirm-{entry.id}")
        if not confirmed:
            return

    try:
        final_command = substitute_args(entry.command, args)
    except KeyError as e:
        st.error(f"Missing argument: {e}")
        return

    try:
        spawn_powershell(entry, args)
    except RuntimeError as e:
        st.error(f"Cannot spawn PowerShell here: {e}")
        return
    except OSError as e:
        st.error(f"Spawn failed: {e}")
        return

    record_run(entry.id, final_command, args)
    st.success(f"Spawned PowerShell window for `{entry.id}`")
    st.session_state.pop(run_state_key, None)
    st.session_state.pop(submit_state_key, None)


def _bootstrap_session_state() -> tuple[str, str, str]:
    keys = (
        "launcher_query",
        "launcher_category",
        "launcher_run_id",
    )
    for k in keys:
        st.session_state.setdefault(k, "")
    return keys


def main() -> None:
    st.set_page_config(page_title="operator-launcher", page_icon="🚀", layout="wide")
    st.markdown(_CUSTOM_CSS, unsafe_allow_html=True)
    query_key, category_key, run_key = _bootstrap_session_state()

    path, catalog = _ensure_catalog_state()
    # Plain-language hover text for the ⓘ column, parsed from the wiki
    # (documentation/wiki/launcher-commands.md); falls back to each entry's
    # description per-row when an id is absent.
    help_map = load_command_help(default_help_path())

    with st.sidebar:
        st.title("🚀 operator-launcher")
        st.caption(f"{len(catalog.entries)} commands · `{path.name}`")
        st.session_state[query_key] = st.text_input(
            "search", value=str(st.session_state[query_key])
        )
        categories = ("(all)", *catalog.categories())
        current_cat = str(st.session_state[category_key]) or "(all)"
        if current_cat not in categories:
            current_cat = "(all)"
        choice = st.radio(
            "category",
            categories,
            index=categories.index(current_cat),
            format_func=lambda c: c if c == "(all)" else f"{_category_icon(c)}  {c}",
        )
        st.session_state[category_key] = "" if choice == "(all)" else choice
        st.markdown("---")
        st.caption(
            "Tip: add, edit, or remove commands by hand-editing "
            "`operator-launcher/catalog.yaml`. The UI re-reads it every ~2s."
        )

    filtered = _filter(
        catalog,
        str(st.session_state[query_key]),
        str(st.session_state[category_key]) or None,
    )
    st.caption(f"{len(filtered)} of {len(catalog.entries)} commands")

    if not filtered:
        st.info(
            "No commands match. Clear the search, or add one by hand-editing "
            "`operator-launcher/catalog.yaml`."
        )
    else:
        _render_header_row()
        for entry in filtered:
            _render_row(
                entry,
                run_state_key=run_key,
                help_map=help_map,
            )

    run_id = str(st.session_state.get(run_key) or "")
    if run_id:
        run_entry = catalog.find(run_id)
        if run_entry is None:
            st.session_state.pop(run_key, None)
        else:
            _render_run_panel(run_entry, run_state_key=run_key)


main()
