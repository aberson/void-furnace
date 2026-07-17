"""Harness lineage DAG (Phase M Step M5).

``harness/lineage.json`` records the parent/child relationships between
harness versions. Each edge carries a ``harness_origin`` tag
(``manual`` / ``backfill`` / ``autoresearch``) so Phase N's autoresearch
loop can distinguish operator-driven promotions from its own.

Schema:

    {
        "nodes": [{"version": "v0", "origin": "backfill"}, ...],
        "edges": [
            {
                "from": "v0",
                "to": "v1",
                "harness_origin": "manual",
                "improvement_title": "...",
                "outcome": "promoted",
                "ts": "<ISO 8601 UTC>",
                "improvement_record_path": "harness/improvements/<id>.md",
                "rationale": "<promotion gate verdict.rationale; optional>"
            },
            ...
        ]
    }

Atomic writes via tempfile + ``os.replace`` (Alpha4Gate convention) so
a partial write cannot leave the DAG corrupt. Validation runs on every
:func:`append_edge` -- a cycle or a reference to an unknown node
raises :class:`ValueError` BEFORE the write is committed.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from void_furnace.harness.loader import harness_root


def lineage_path(root: Path | None = None) -> Path:
    """Return the absolute path to ``lineage.json``.

    Defaults to ``harness_root() / "lineage.json"`` so tests can drive
    a fresh tmp_path via the ``VF_HARNESS_DIR`` env var.
    """
    if root is None:
        return harness_root() / "lineage.json"
    return root


def read(path: Path | None = None) -> dict[str, Any]:
    """Parse ``lineage.json`` and return the DAG dict.

    Returns ``{"nodes": [], "edges": []}`` when the file does not
    exist; the file is created on the first :func:`append_edge` call.

    Raises ``ValueError`` if the file is malformed JSON or has a
    top-level shape that isn't ``{"nodes": [...], "edges": [...]}``.
    """
    p = lineage_path(path)
    if not p.is_file():
        return {"nodes": [], "edges": []}
    try:
        data: Any = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{p}: malformed JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{p}: top-level must be an object")
    nodes = data.get("nodes", [])
    edges = data.get("edges", [])
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise ValueError(f"{p}: 'nodes' and 'edges' must be arrays")
    return {"nodes": nodes, "edges": edges}


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write ``payload`` to ``path`` atomically.

    Uses ``tempfile.NamedTemporaryFile`` in the same directory as the
    target so ``os.replace`` is a rename within one filesystem
    (atomic on Windows + POSIX). A crash mid-write leaves the previous
    file intact; readers either see the old version or the new version
    but never a partial.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # delete=False so we can rename it ourselves; the cleanup branch in
    # the except handler removes it on failure.
    fh = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=str(path.parent),
        prefix=path.name + ".",
        suffix=".tmp",
        delete=False,
    )
    tmp_path = Path(fh.name)
    try:
        with fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(str(tmp_path), str(path))
    except Exception:
        # Best-effort cleanup; the OS handles a leftover tmp if this also fails.
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _validate_dag(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    """Assert ``edges`` reference only known ``nodes`` and form a DAG.

    Raises ``ValueError`` with a clear message naming the offending
    edge on failure. The cycle check is depth-first from every node;
    cost is O(V*(V+E)) which is fine for the dozens-of-nodes scale
    this DAG will see.
    """
    node_versions: set[str] = set()
    for n in nodes:
        if not isinstance(n, dict):
            raise ValueError(f"node entry must be an object, got {type(n).__name__}")
        v = n.get("version")
        if not isinstance(v, str) or not v:
            raise ValueError(f"node entry missing required 'version' string: {n!r}")
        node_versions.add(v)

    # Build adjacency for cycle detection AND check every edge references known nodes.
    adj: dict[str, list[str]] = {v: [] for v in node_versions}
    for edge in edges:
        if not isinstance(edge, dict):
            raise ValueError(f"edge entry must be an object, got {type(edge).__name__}")
        frm = edge.get("from")
        to = edge.get("to")
        if not isinstance(frm, str) or not isinstance(to, str):
            raise ValueError(f"edge {edge!r} missing required 'from'/'to' strings")
        if frm not in node_versions:
            raise ValueError(f"edge references unknown node 'from'={frm!r}: {edge!r}")
        if to not in node_versions:
            raise ValueError(f"edge references unknown node 'to'={to!r}: {edge!r}")
        adj[frm].append(to)

    # Cycle detection: DFS with WHITE/GRAY/BLACK colouring.
    WHITE, GRAY, BLACK = 0, 1, 2
    colour: dict[str, int] = dict.fromkeys(node_versions, WHITE)

    def _dfs(u: str, stack: list[str]) -> None:
        colour[u] = GRAY
        stack.append(u)
        for v in adj[u]:
            if colour[v] == GRAY:
                cycle = stack[stack.index(v) :] + [v]
                raise ValueError(f"lineage edge would close a cycle: {' -> '.join(cycle)}")
            if colour[v] == WHITE:
                _dfs(v, stack)
        stack.pop()
        colour[u] = BLACK

    for v in sorted(node_versions):
        if colour[v] == WHITE:
            _dfs(v, [])


def add_node(
    version: str,
    origin: str,
    *,
    path: Path | None = None,
) -> None:
    """Register a new harness version node in ``lineage.json``.

    Idempotent: if a node with the same ``version`` already exists, the
    call is a no-op (we do NOT overwrite the prior ``origin`` because
    the first registrant is authoritative -- e.g. v0 was created via
    ``origin="backfill"`` in M5/M6; a later ``add_node("v0", "manual")``
    would be wrong to clobber it).

    Phase M Step M6 callers: :func:`cmd_create` registers the new node
    BEFORE appending the edge so :func:`append_edge`'s validation finds
    both endpoints in the node list. Atomic write via the same tempfile
    + ``os.replace`` pattern as :func:`append_edge`.
    """
    data = read(path)
    nodes_list: list[dict[str, Any]] = list(data["nodes"])
    if any(n.get("version") == version for n in nodes_list):
        return
    nodes_list.append({"version": version, "origin": origin})
    data["nodes"] = nodes_list
    _atomic_write_json(lineage_path(path), data)


def append_edge(
    from_v: str,
    to_v: str,
    harness_origin: str,
    improvement_title: str,
    outcome: str,
    ts: str | None = None,
    *,
    path: Path | None = None,
    improvement_record_path: str | None = None,
    rationale: str | None = None,
) -> None:
    """Append a new edge to ``lineage.json`` atomically.

    Validates that the resulting DAG is still acyclic and that both
    ``from_v`` and ``to_v`` exist as nodes BEFORE the write commits.
    A validation failure raises :class:`ValueError` and leaves the
    on-disk file untouched.

    ``ts`` defaults to ISO 8601 UTC now() when omitted.

    ``improvement_record_path`` (Phase N Step N0) optionally records the
    path of the :class:`~void_furnace.autoresearch.Improvement` markdown
    file that motivated this edge (typically under
    ``harness/improvements/<id>.md``). Persisted only when non-None so
    pre-Phase-N edges and operator-driven edges stay shape-compatible
    with the read path's absence-tolerant default.

    ``rationale`` (Phase N Step N7) optionally records the promotion
    gate's verdict rationale string -- the human-readable explanation
    of why the disposition was REJECT / DEFER / PROMOTE. N7's feedback
    module reads this back so the proposer's "recently rejected
    proposals" prompt block can include the reason without the LLM
    re-deriving it from the improvement record.
    """
    if ts is None:
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    data = read(path)
    edges_list = list(data["edges"])
    edge: dict[str, Any] = {
        "from": from_v,
        "to": to_v,
        "harness_origin": harness_origin,
        "improvement_title": improvement_title,
        "outcome": outcome,
        "ts": ts,
    }
    if improvement_record_path is not None:
        edge["improvement_record_path"] = improvement_record_path
    if rationale is not None:
        edge["rationale"] = rationale
    edges_list.append(edge)
    # Validate THEN write -- a cycle / unknown-node edge must not land.
    _validate_dag(list(data["nodes"]), edges_list)
    data["edges"] = edges_list
    _atomic_write_json(lineage_path(path), data)
