"""Improvement record dataclass + JSON/markdown round-trip (Phase N Step N0).

An :class:`Improvement` is one proposed harness or governance edit
emitted by the autoresearch Proposer. The Promotion Gate consumes
the dataclass directly; promoted instances are also serialized to
``harness/improvements/<id>.md`` so a human auditor (and downstream
phases) can read the rationale alongside the prompt/model change it
landed on disk.

Storage choices:

- Simple scalar metadata (id, target, type, proposer_model_id,
  autoresearch_iteration_id, ts, rank) lives in YAML frontmatter --
  none of these contain newlines so PyYAML's default scalar emit is
  safe.
- Free-text fields (title, description, expected_impact, concrete_change)
  AND list fields (files_touched, principle_ids) live as markdown
  sections. This sidesteps YAML multi-line escaping (folded vs literal
  scalars, indent leakage) entirely; the body is plain markdown a human
  reads in a PR or wiki without thinking.
- The ``Outcome`` section is emitted as an empty stub at write-time so
  the Promotion Gate (Phase N Step N5) can append to it later without
  having to detect-and-create the heading.
"""

from __future__ import annotations

import json
from dataclasses import MISSING, asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Literal

import yaml

ImprovementTarget = Literal["harness", "governance"]
ImprovementType = Literal["prompt_edit", "model_swap", "slot_config"]


# Section headings emitted (in order) below the H1 title.
_SECTION_RATIONALE = "Rationale"
_SECTION_EXPECTED_IMPACT = "Expected impact"
_SECTION_CONCRETE_CHANGE = "Concrete change"
_SECTION_FILES_TOUCHED = "Files touched"
_SECTION_PRINCIPLE_IDS = "Principle IDs cited"
_SECTION_OUTCOME = "Outcome"

_SECTION_ORDER = (
    _SECTION_RATIONALE,
    _SECTION_EXPECTED_IMPACT,
    _SECTION_CONCRETE_CHANGE,
    _SECTION_FILES_TOUCHED,
    _SECTION_PRINCIPLE_IDS,
    _SECTION_OUTCOME,
)

# Pre-computed boundary tokens for _parse_body. A line opens a new section
# ONLY when its stripped form exactly matches "## <known-section>" for one of
# the six canonical headings -- any other "## ..." line is body content for
# the current section. Without this, a free-text field (description,
# expected_impact, concrete_change) that contains a markdown subheading like
# "## Holdout reminder" would silently truncate the round-trip and pollute
# `sections` with a bogus key.
_SECTION_BOUNDARY_LINES = frozenset(f"## {name}" for name in _SECTION_ORDER)


@dataclass(frozen=True)
class Improvement:
    """One proposer-emitted candidate harness/governance change."""

    id: str
    rank: int
    title: str
    type: ImprovementType
    description: str
    principle_ids: list[str]
    expected_impact: str
    concrete_change: str
    files_touched: list[str]
    proposer_model_id: str
    autoresearch_iteration_id: int
    ts: str
    target: ImprovementTarget = field(default="harness")

    def __post_init__(self) -> None:
        # Defensive copy of caller-provided lists so later external mutation
        # of those lists doesn't leak into this frozen instance. We use
        # object.__setattr__ because @dataclass(frozen=True) blocks normal
        # attribute assignment. Public type stays list[str].
        object.__setattr__(self, "principle_ids", list(self.principle_ids))
        object.__setattr__(self, "files_touched", list(self.files_touched))

    # ----- JSON round-trip ------------------------------------------------

    def to_json(self) -> str:
        """Serialize to a JSON string. Lists stay as JSON arrays."""
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, s: str) -> Improvement:
        """Parse a JSON string into an :class:`Improvement`.

        Tolerant of missing optional fields per plan RN10: every
        field declared with a class-level default is filled in via
        ``setdefault`` so future Phase 3 extensions stay
        backward-compatible. Fields without defaults are still
        required (raises ``TypeError`` on absence).
        """
        raw: Any = json.loads(s)
        if not isinstance(raw, dict):
            raise ValueError(
                f"Improvement.from_json: top-level must be an object, got {type(raw).__name__}"
            )
        data: dict[str, Any] = dict(raw)
        for f in fields(cls):
            if f.default is not MISSING:
                data.setdefault(f.name, f.default)
        return cls(**data)

    # ----- Filesystem round-trip -----------------------------------------

    def write_to(self, harness_root: Path) -> Path:
        """Write the markdown file at ``harness_root/improvements/<id>.md``.

        Creates the ``improvements/`` directory if missing. Returns the
        absolute path written.
        """
        improvements_dir = harness_root / "improvements"
        improvements_dir.mkdir(parents=True, exist_ok=True)
        path = improvements_dir / f"{self.id}.md"
        path.write_text(self._render_markdown(), encoding="utf-8")
        return path

    @classmethod
    def read_from(cls, path: Path) -> Improvement:
        """Reconstruct an :class:`Improvement` from a markdown file.

        Round-trips with :meth:`write_to`. Raises ``ValueError`` if the
        frontmatter is malformed, required sections are missing, or the
        H1 is absent.
        """
        text = path.read_text(encoding="utf-8")
        frontmatter, body = _split_frontmatter(text, path)
        title, sections = _parse_body(body, path)

        for required in _SECTION_ORDER:
            if required not in sections:
                raise ValueError(f"{path}: missing required section '## {required}'")

        try:
            raw_rank = frontmatter["rank"]
            raw_iter_id = frontmatter["autoresearch_iteration_id"]
        except KeyError as exc:
            raise ValueError(f"{path}: frontmatter missing required integer field {exc}") from exc
        # Reject non-int (including bool, which is a subclass of int) to
        # catch YAML-stringified-numerics or accidental booleans before they
        # propagate into the dataclass.
        for field_name, value in (
            ("rank", raw_rank),
            ("autoresearch_iteration_id", raw_iter_id),
        ):
            if not isinstance(value, int) or isinstance(value, bool):
                raise ValueError(
                    f"{path}: frontmatter {field_name} must be an int, got {type(value).__name__}"
                )
        rank = raw_rank
        autoresearch_iteration_id = raw_iter_id

        try:
            id_ = str(frontmatter["id"])
            target = str(frontmatter["target"])
            type_ = str(frontmatter["type"])
            proposer_model_id = str(frontmatter["proposer_model_id"])
            ts = str(frontmatter["ts"])
        except KeyError as exc:
            raise ValueError(f"{path}: frontmatter missing required field {exc}") from exc

        if target not in ("harness", "governance"):
            raise ValueError(
                f"{path}: frontmatter target must be 'harness' or 'governance', got {target!r}"
            )
        if type_ not in ("prompt_edit", "model_swap", "slot_config"):
            raise ValueError(f"{path}: frontmatter type invalid: {type_!r}")

        files_touched = _parse_bullet_list(sections[_SECTION_FILES_TOUCHED])
        principle_ids = _parse_bullet_list(sections[_SECTION_PRINCIPLE_IDS])

        return cls(
            id=id_,
            rank=rank,
            title=title,
            target=target,  # type: ignore[arg-type]
            type=type_,  # type: ignore[arg-type]
            description=sections[_SECTION_RATIONALE].strip(),
            principle_ids=principle_ids,
            expected_impact=sections[_SECTION_EXPECTED_IMPACT].strip(),
            concrete_change=sections[_SECTION_CONCRETE_CHANGE].strip(),
            files_touched=files_touched,
            proposer_model_id=proposer_model_id,
            autoresearch_iteration_id=autoresearch_iteration_id,
            ts=ts,
        )

    # ----- Internal ------------------------------------------------------

    def _render_markdown(self) -> str:
        frontmatter_fields: dict[str, Any] = {
            "id": self.id,
            "rank": self.rank,
            "target": self.target,
            "type": self.type,
            "proposer_model_id": self.proposer_model_id,
            "autoresearch_iteration_id": self.autoresearch_iteration_id,
            "ts": self.ts,
        }
        frontmatter = yaml.safe_dump(
            frontmatter_fields,
            sort_keys=False,
            default_flow_style=False,
            allow_unicode=True,
        ).strip()

        parts: list[str] = []
        parts.append("---")
        parts.append(frontmatter)
        parts.append("---")
        parts.append("")
        parts.append(f"# {self.title}")
        parts.append("")
        parts.append(f"## {_SECTION_RATIONALE}")
        parts.append("")
        parts.append(self.description.strip())
        parts.append("")
        parts.append(f"## {_SECTION_EXPECTED_IMPACT}")
        parts.append("")
        parts.append(self.expected_impact.strip())
        parts.append("")
        parts.append(f"## {_SECTION_CONCRETE_CHANGE}")
        parts.append("")
        parts.append(self.concrete_change.strip())
        parts.append("")
        parts.append(f"## {_SECTION_FILES_TOUCHED}")
        parts.append("")
        if self.files_touched:
            parts.extend(f"- {entry}" for entry in self.files_touched)
        parts.append("")
        parts.append(f"## {_SECTION_PRINCIPLE_IDS}")
        parts.append("")
        if self.principle_ids:
            parts.extend(f"- {entry}" for entry in self.principle_ids)
        parts.append("")
        parts.append(f"## {_SECTION_OUTCOME}")
        parts.append("")
        # Empty Outcome stub -- promotion_gate appends here later. Trailing
        # newline so the file ends cleanly.
        return "\n".join(parts) + "\n"


# ---------------------------------------------------------------------
# Parsing helpers (module-private)
# ---------------------------------------------------------------------


def _split_frontmatter(text: str, path: Path) -> tuple[dict[str, Any], str]:
    """Split a markdown file into (frontmatter_dict, body).

    The frontmatter must be the first three lines: ``---``, YAML, ``---``.
    Raises ``ValueError`` if the delimiters are missing.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"{path}: missing opening '---' frontmatter delimiter")
    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        raise ValueError(f"{path}: missing closing '---' frontmatter delimiter")
    frontmatter_text = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :])
    parsed: Any = yaml.safe_load(frontmatter_text) if frontmatter_text.strip() else {}
    if not isinstance(parsed, dict):
        raise ValueError(f"{path}: frontmatter YAML must be a mapping, got {type(parsed).__name__}")
    return parsed, body


def _parse_body(body: str, path: Path) -> tuple[str, dict[str, str]]:
    """Parse the body of an Improvement markdown file.

    Returns ``(title, {section_name: section_body})``. The ``title`` is
    taken from the single H1 heading; section bodies are everything
    between one canonical H2 heading and the next (or EOF). Only the six
    canonical section names (``_SECTION_BOUNDARY_LINES``) open a new
    section -- any other ``## ...`` line is treated as body content for
    the current section so free-text fields can safely contain markdown
    subheadings. Raises ``ValueError`` if the H1 is missing.
    """
    lines = body.splitlines()
    title: str | None = None
    sections: dict[str, str] = {}
    current: str | None = None
    buffer: list[str] = []

    def _flush() -> None:
        if current is not None:
            sections[current] = "\n".join(buffer).strip("\n")

    for line in lines:
        stripped = line.strip()
        if title is None and line.startswith("# "):
            title = line[2:].strip()
            continue
        if stripped in _SECTION_BOUNDARY_LINES:
            _flush()
            current = stripped[3:].strip()
            buffer = []
            continue
        if current is not None:
            buffer.append(line)
    _flush()

    if title is None:
        raise ValueError(f"{path}: missing H1 title line")
    return title, sections


def _parse_bullet_list(section_body: str) -> list[str]:
    """Parse a markdown bullet list from a section body.

    Returns an empty list when the section body has no ``- `` lines.
    Tolerates blank lines and intermediate prose lines (skipped).
    """
    out: list[str] = []
    for line in section_body.splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            out.append(stripped[2:].strip())
    return out
