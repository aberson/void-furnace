"""Command catalog: dataclass schema, YAML load/save, validation.

A catalog is a list of :class:`CommandEntry`. Each entry has display
metadata (icon, title, description), a command template that may
contain ``{name}`` placeholders, an ordered list of argument specs
that match those placeholders, and behavior flags (keep_open, confirm).

The catalog file is human-editable YAML; hand-editing it is the write
path (the launcher UI is read-only over the catalog). ``save_catalog``
round-trips through pyyaml (so comments are dropped) and backs the
programmatic writers (tests, tooling).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


_ALLOWED_ARG_TYPES = ("text_input", "text_area")

# ML3 (#122): per-entry observability classification. Drives the
# per-category banner footer the launcher appends to every spawned
# PowerShell window so the operator immediately knows "where does
# this show up?". Plan §6 D6 fixes the 6-category set; any addition
# must update both ``ALLOWED_OBSERVABILITY`` here AND the parallel
# allowed set in ``.claude/skills/package-uat/validate.ps1`` Gate 7
# AND the per-category footer text in ``runner.OBSERVABILITY_FOOTERS``.
ALLOWED_OBSERVABILITY: tuple[str, ...] = (
    "flow",
    "health",
    "filesystem",
    "subprocess-output",
    "substrate-state-change",
    "none-by-design",
)


@dataclass(frozen=True)
class ArgSpec:
    """One ``{name}`` placeholder in a command template.

    ``type`` selects the Streamlit widget used to collect the value in
    the run panel — currently ``"text_input"`` (single-line, default)
    or ``"text_area"`` (multi-line). New types must be added to
    ``_ALLOWED_ARG_TYPES`` AND wired into ``app._render_run_panel``.

    ``to_tempfile`` is a runtime-substitution hint: when ``True``, the
    runner writes the value to a temporary file and substitutes the
    tempfile's path into the command template instead of the raw value.
    The catalog command template owns cleanup (e.g. a trailing
    ``Remove-Item`` in PowerShell); the launcher never unlinks.

    ``validate`` is an optional regex pattern matched against the
    operator-supplied value with ``re.fullmatch`` BEFORE any tempfile
    is written or substitution happens. Required for any arg whose
    value substitutes into a shell expression — a downstream-only
    regex check (e.g. PowerShell ``-notmatch``) is bypassable via
    subexpression injection (``a"+(Bad-Command)+"b`` evaluates the
    subexpression first, then the concatenated result satisfies the
    regex). Python-side rejection of malformed values closes that
    hole; the downstream check stays as defense-in-depth.
    """

    name: str
    hint: str = ""
    default: str = ""
    type: str = "text_input"
    to_tempfile: bool = False
    validate_pattern: str | None = None

    def validate(self) -> None:
        """Raise ``ValueError`` if ``type`` is outside the allowed set
        or if ``validate_pattern`` is not a compilable regex.
        """
        if self.type not in _ALLOWED_ARG_TYPES:
            raise ValueError(
                f"ArgSpec.type must be one of {list(_ALLOWED_ARG_TYPES)}; got {self.type!r}"
            )
        if self.validate_pattern is not None:
            try:
                re.compile(self.validate_pattern)
            except re.error as e:
                raise ValueError(
                    f"ArgSpec.validate_pattern is not a valid regex: "
                    f"{self.validate_pattern!r} ({e})"
                ) from e


@dataclass(frozen=True)
class CommandEntry:
    """One catalog row.

    ``observability`` (ML3 / #122) tags where the entry's effect shows
    up so the launcher can render a per-category banner footer next to
    the spawned window's command. Must be one of
    :data:`ALLOWED_OBSERVABILITY`. The field defaults to the empty
    string so legacy fixtures that build a ``CommandEntry`` positionally
    still type-check; :meth:`validate` then rejects the empty value so
    the production load path can't silently accept an unclassified
    entry.
    """

    id: str
    icon: str
    title: str
    description: str
    command: str
    category: str = "Misc"
    tags: tuple[str, ...] = ()
    arguments: tuple[ArgSpec, ...] = ()
    keep_open: bool = True
    confirm: bool = False
    observability: str = ""

    def placeholder_names(self) -> tuple[str, ...]:
        """Names referenced by ``{name}`` placeholders in :attr:`command`."""
        return tuple(_PLACEHOLDER_RE.findall(self.command))

    def validate(self) -> None:
        """Raise ``ValueError`` if the entry is internally inconsistent."""
        if not self.id:
            raise ValueError("CommandEntry.id must be non-empty")
        if not self.title:
            raise ValueError(f"{self.id}: title must be non-empty")
        if not self.command.strip():
            raise ValueError(f"{self.id}: command must be non-empty")
        if not self.observability:
            raise ValueError(
                f"{self.id}: observability must be non-empty; "
                f"must be one of {list(ALLOWED_OBSERVABILITY)}"
            )
        if self.observability not in ALLOWED_OBSERVABILITY:
            raise ValueError(
                f"{self.id}: observability must be one of "
                f"{list(ALLOWED_OBSERVABILITY)}; got {self.observability!r}"
            )
        placeholders = set(self.placeholder_names())
        declared = {a.name for a in self.arguments}
        missing = placeholders - declared
        if missing:
            raise ValueError(
                f"{self.id}: command references {sorted(missing)} but no matching ArgSpec"
            )
        extra = declared - placeholders
        if extra:
            raise ValueError(
                f"{self.id}: ArgSpec declares {sorted(extra)} but command has no placeholder"
            )
        for spec in self.arguments:
            spec.validate()


@dataclass(frozen=True)
class Catalog:
    """Validated list of commands. Order is preserved (drives UI order)."""

    entries: tuple[CommandEntry, ...] = field(default_factory=tuple)

    def validate(self) -> None:
        seen: set[str] = set()
        for e in self.entries:
            e.validate()
            if e.id in seen:
                raise ValueError(f"duplicate command id: {e.id!r}")
            seen.add(e.id)

    def categories(self) -> tuple[str, ...]:
        """Distinct categories in catalog order (drives chip filter)."""
        out: list[str] = []
        seen: set[str] = set()
        for e in self.entries:
            if e.category not in seen:
                seen.add(e.category)
                out.append(e.category)
        return tuple(out)

    def find(self, command_id: str) -> CommandEntry | None:
        for e in self.entries:
            if e.id == command_id:
                return e
        return None


def _entry_from_dict(d: dict[str, Any]) -> CommandEntry:
    args_raw = d.get("arguments") or []
    args = tuple(
        ArgSpec(
            name=str(a["name"]),
            hint=str(a.get("hint", "")),
            default=str(a.get("default", "")),
            type=str(a.get("type", "text_input")),
            to_tempfile=bool(a.get("to_tempfile", False)),
            validate_pattern=(str(a["validate"]) if a.get("validate") is not None else None),
        )
        for a in args_raw
    )
    tags_raw = d.get("tags") or []
    return CommandEntry(
        id=str(d["id"]),
        icon=str(d.get("icon", "")),
        title=str(d["title"]),
        description=str(d.get("description", "")),
        command=str(d["command"]),
        category=str(d.get("category", "Misc")),
        tags=tuple(str(t) for t in tags_raw),
        arguments=args,
        keep_open=bool(d.get("keep_open", True)),
        confirm=bool(d.get("confirm", False)),
        # ML3 (#122): required field; absence reaches validate() as the
        # empty-string default and surfaces a load-time gate error.
        observability=str(d.get("observability", "")),
    )


def _entry_to_dict(e: CommandEntry) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": e.id,
        "icon": e.icon,
        "title": e.title,
        "description": e.description,
        "category": e.category,
        "command": e.command,
        "keep_open": e.keep_open,
        "confirm": e.confirm,
    }
    # ML3 (#122): always emit observability for validated entries so
    # save→load round-trip is faithful. The empty-string default would
    # already have raised in validate() before reaching save_catalog, so
    # the only path here is a real classification.
    if e.observability:
        out["observability"] = e.observability
    if e.tags:
        out["tags"] = list(e.tags)
    if e.arguments:
        out["arguments"] = [_argspec_to_dict(a) for a in e.arguments]
    return out


def _argspec_to_dict(a: ArgSpec) -> dict[str, Any]:
    """Per-arg YAML payload. Omits string fields when empty (hint, default)
    and the optional fields when at their defaults (``type="text_input"``,
    ``to_tempfile=False``, ``validate_pattern=None``) so existing catalog
    entries round-trip unchanged. ``name`` is always emitted. The
    ``validate_pattern`` field serializes under the YAML key ``validate``
    to keep the catalog file's vocabulary user-facing.
    """
    raw = asdict(a)
    out: dict[str, Any] = {"name": raw["name"]}
    if raw["hint"] != "":
        out["hint"] = raw["hint"]
    if raw["default"] != "":
        out["default"] = raw["default"]
    if raw["type"] != "text_input":
        out["type"] = raw["type"]
    if raw["to_tempfile"]:
        out["to_tempfile"] = raw["to_tempfile"]
    if raw["validate_pattern"] is not None:
        out["validate"] = raw["validate_pattern"]
    return out


def load_catalog(path: Path) -> Catalog:
    """Load + validate. Empty/missing file → empty catalog (not an error)."""
    if not path.exists():
        return Catalog()
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return Catalog()
    parsed = yaml.safe_load(raw)
    if parsed is None:
        return Catalog()
    if not isinstance(parsed, list):
        raise ValueError(f"{path}: top-level YAML must be a list of commands")
    entries = tuple(_entry_from_dict(d) for d in parsed)
    cat = Catalog(entries=entries)
    cat.validate()
    return cat


def save_catalog(path: Path, catalog: Catalog) -> None:
    """Validate then dump. Atomic-ish via write-temp + replace."""
    catalog.validate()
    payload = [_entry_to_dict(e) for e in catalog.entries]
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, width=120),
        encoding="utf-8",
    )
    tmp.replace(path)


def default_catalog_path() -> Path:
    """Locate the bundled ``operator-launcher/catalog.yaml`` at repo root."""
    return Path(__file__).resolve().parents[2] / "operator-launcher" / "catalog.yaml"


def default_help_path() -> Path:
    """Locate the bundled ``documentation/wiki/launcher-commands.md`` at repo root."""
    return Path(__file__).resolve().parents[2] / "documentation" / "wiki" / "launcher-commands.md"


#: One launcher-commands.md bullet:
#:   ``- **<title>** (`<id>`) — <plain-language explanation>``
#: Group 1 is the entry id; group 2 is the explanation shown in the ⓘ tooltip.
_HELP_LINE_RE = re.compile(r"^- \*\*.+?\*\* \(`([^`]+)`\)\s+[—–-]\s+(.+?)\s*$")


def load_command_help(path: Path) -> dict[str, str]:
    """Parse ``launcher-commands.md`` into ``{entry_id: plain-language help}``.

    Each bullet shaped ``- **<title>** (`<id>`) — <text>`` contributes one
    mapping (see :data:`_HELP_LINE_RE`). A missing file or unparseable lines
    degrade gracefully to an empty/partial dict; the launcher falls back to the
    entry's ``description`` for any id not found here. Kept streamlit-free so it
    is unit-testable apart from the rendering.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = _HELP_LINE_RE.match(line)
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out
