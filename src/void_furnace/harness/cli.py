"""Harness CLI subcommand handlers (Phase M Steps M5 + M6).

Wired into ``void_furnace harness {checkout, list, show, create}`` via
``void_furnace.main.build_parser``. ``create`` (M6) forks a new version
from an existing parent; ``checkout`` / ``list`` / ``show`` (M5) are
operator-facing inspection + rollback handles.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from void_furnace.harness import compare as compare_mod
from void_furnace.harness import lineage as lineage_mod
from void_furnace.harness import loader

# Module logger so the git-rev-parse failure paths in
# `_current_git_sha` emit a WARNING (matching loader.py + main.py's
# pattern) instead of silently returning None.
logger = logging.getLogger(__name__)


# M6: regex anchoring "v<integer>" version names. Anchored on both ends
# so a stray ``v1-experimental`` directory doesn't get accidentally
# parsed as version 1 (the integer-only convention is enforced).
_VERSION_RE = re.compile(r"^v(\d+)$")


def _parse_version_number(version: str) -> int | None:
    """Return the integer suffix of a ``v<N>`` version, or ``None``.

    A return of ``None`` means the directory name does not follow the
    ``v<integer>`` convention -- ``_next_version`` ignores those when
    computing the next number. Future Phase N autoresearch may want
    non-numeric branch names (e.g. ``v1-experimental-alpha``); those
    will be supported separately, but the auto-increment path stays
    integer-only.
    """
    match = _VERSION_RE.match(version)
    if match is None:
        return None
    return int(match.group(1))


def _version_sort_key(version: str) -> tuple[float, str]:
    """Sort key that orders ``v<N>`` numerically, non-``v<N>`` names last.

    A bare ``sorted(...)`` on raw strings places ``v10`` between ``v1``
    and ``v2`` because ``"1" < "10" < "2"`` lexicographically -- reachable
    once ``harness create`` produces v10+. Numeric component is the
    primary key; ``float('inf')`` pushes any non-numeric directory name
    (e.g. ``v1-experimental``) to the tail, with the raw string as the
    tie-breaker so output is still deterministic.
    """
    n = _parse_version_number(version)
    if n is None:
        return (float("inf"), version)
    return (float(n), version)


def _versions_on_disk() -> list[str]:
    """Return version directory names under ``harness/`` in v<N> numeric order."""
    root = loader.harness_root()
    if not root.is_dir():
        return []
    return sorted(
        (p.name for p in root.iterdir() if p.is_dir()),
        key=_version_sort_key,
    )


def _versions_in_lineage() -> list[str]:
    """Return version names referenced by ``lineage.json`` in v<N> numeric order."""
    try:
        data = lineage_mod.read()
    except (FileNotFoundError, ValueError):
        return []
    return sorted(
        {n["version"] for n in data.get("nodes", []) if "version" in n},
        key=_version_sort_key,
    )


def cmd_checkout(args: argparse.Namespace) -> int:
    """Update ``harness/CURRENT`` to point at ``args.version``.

    Refuses to write the pointer when the target version has no
    on-disk directory; per D12 the change takes effect on the NEXT
    tick.
    """
    version: str = args.version
    root = loader.harness_root()
    target_dir = root / version
    if not target_dir.is_dir():
        on_disk = _versions_on_disk()
        print(
            f"error: harness version {version!r} has no directory at {target_dir}; "
            f"available on-disk versions: {on_disk}",
            file=sys.stderr,
        )
        return 2
    root.mkdir(parents=True, exist_ok=True)
    pointer = root / loader.CURRENT_POINTER
    # Atomic write so a crash mid-write cannot leave CURRENT empty and
    # trigger the catastrophe fallback unnecessarily.
    loader.atomic_write_text(pointer, f"{version}\n")
    print(f"checked out harness {version} (CURRENT -> {pointer})")
    print("note: change takes effect on next tick")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    """Print every harness version known to either the filesystem or
    ``lineage.json``. Versions in lineage but missing a directory are
    marked ``(pending)``.
    """
    del args  # no flags
    on_disk = set(_versions_on_disk())
    in_lineage = set(_versions_in_lineage())
    # Numeric sort so v10 comes after v9, not between v1 and v2.
    # ``_version_sort_key`` is the SSOT for harness-version ordering --
    # both ``_versions_on_disk`` and ``_versions_in_lineage`` use it,
    # and the union here defers to the same key.
    all_versions = sorted(on_disk | in_lineage, key=_version_sort_key)
    if not all_versions:
        print("(no harness versions found)")
        return 0
    current_version = loader.read_current_pointer(loader.harness_root())
    for v in all_versions:
        marker = ""
        if v not in on_disk:
            marker = " (pending)"
        elif v == current_version:
            marker = " (current)"
        print(f"{v}{marker}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    """Print manifest + models.toml + per-role prompt sha256 hashes for
    a single harness version.
    """
    version: str = args.version
    try:
        snapshot = loader.load(version)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"# harness {version}")
    print()
    print("## manifest")
    print(json.dumps(snapshot.manifest, indent=2))
    print()
    print("## profile (assembled)")
    profile = snapshot.profile
    declared = profile.name if profile.name is not None else "(undeclared)"
    print(f"  name: {declared}")
    print(f"  provider_class: {profile.provider_class} (assembled)")
    if profile.declared_provider_class is not None:
        agree = "agrees" if profile.declared_provider_class == profile.provider_class else "DRIFT"
        print(f"  declared_provider_class: {profile.declared_provider_class} ({agree})")
    judge_slots = ", ".join(f"{j.role}={j.provider}/{j.model_id}" for j in profile.judge_panel)
    print(f"  judges ({profile.judge_count}): {judge_slots or '(none)'}")
    print()
    print("## models")
    if not snapshot.models:
        print("(no models.toml)")
    else:
        for role in sorted(snapshot.models.keys()):
            ra = snapshot.models[role]
            params = dict(ra.params)
            if params:
                params_str = " params=" + json.dumps(params)
            else:
                params_str = ""
            print(f"  {role}: provider={ra.provider} model_id={ra.model_id}{params_str}")
    print()
    print("## prompts (sha256)")
    for role in sorted(snapshot.prompts.keys()):
        h = hashlib.sha256(snapshot.prompts[role].encode("utf-8")).hexdigest()
        print(f"  {role}: {h}")
    return 0


def _next_version(existing: list[str]) -> str:
    """Compute the next ``v<N+1>`` given a list of existing version names.

    Ignores names that don't match ``v<integer>``. When ``existing`` is
    empty (or contains no integer-shaped versions), returns ``"v0"`` so
    the first ``create`` ever has a sensible bootstrap target.
    """
    numbers = [n for v in existing if (n := _parse_version_number(v)) is not None]
    if not numbers:
        return "v0"
    return f"v{max(numbers) + 1}"


def _current_git_sha() -> str | None:
    """Return ``git rev-parse HEAD`` for the cwd, or ``None`` on failure.

    Mirrors ``main._capture_factory_version`` (same shape: 30s timeout,
    log-and-continue on non-zero exit). Returned as ``None`` when git is
    unavailable, the cwd is not a git checkout, or the call signals out
    -- the manifest still gets written, just without a git_sha field
    populated. Phase N autoresearch can backfill via the lineage edge
    timestamp + repo history if needed.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=30,
        )
    except FileNotFoundError as exc:
        # git not installed / not on PATH. Log so the operator can see
        # in journalctl WHY a fresh manifest landed with git_sha=null.
        logger.warning("harness.cli.git_sha_unavailable: git not found (%s)", exc)
        return None
    except subprocess.TimeoutExpired as exc:
        logger.warning("harness.cli.git_sha_unavailable: timeout (%s)", exc)
        return None
    except OSError as exc:
        logger.warning("harness.cli.git_sha_unavailable: os-error (%s)", exc)
        return None
    if result.returncode != 0:
        logger.warning(
            "harness.cli.git_sha_unavailable: git rev-parse exit=%d stderr=%r",
            result.returncode,
            result.stderr.strip(),
        )
        return None
    sha = result.stdout.strip()
    return sha or None


def create_harness_version(
    parent_version: str,
    improvement_title: str,
    *,
    harness_origin: str = "manual",
    record_lineage: bool = True,
) -> tuple[str, Path, dict[str, str]]:
    """Fork a new ``harness/<v<N+1>>/`` from ``parent_version``.

    Refactored out of :func:`cmd_create` so Phase N's autoresearch
    proposer (and any future programmatic caller) can construct a draft
    harness directory without shelling out to the CLI. ``cmd_create`` is
    the operator-facing thin wrapper around this helper.

    Clones ``harness/<parent>/`` into ``harness/<v<N+1>>/``, recomputes
    the manifest fingerprint from the cloned files, stamps the new
    manifest with fresh ``git_sha`` + ``timestamp`` + ``parent`` +
    ``version`` + ``harness_origin``, then (when ``record_lineage`` is
    true) appends a lineage edge with ``outcome="created"``.

    ``harness_origin`` controls both the manifest field and the lineage
    edge's ``harness_origin`` tag. ``"manual"`` is the CLI default;
    autoresearch callers pass ``"autoresearch"`` so the edge is
    distinguishable downstream (the promotion gate looks for this tag).

    ``record_lineage`` controls whether the lineage node + ``created``
    edge are written. Default ``True`` preserves CLI manual-create
    behaviour. The Phase N autoresearch proposer passes ``False`` so the
    promotion gate (N5) is the sole writer of the lineage disposition
    edge (``promoted`` / ``rejected`` / ``deferred``) for any
    autoresearch-originated fork -- avoids two-edge pollution + avoids
    orphan lineage entries when the proposer's patch-validation step
    rejects the candidate after the directory has been created.

    Returns ``(new_version, new_dir, fingerprint_dict)``.

    Raises:
        FileNotFoundError: when ``parent_version`` has no directory on
            disk. (The CLI catches this and prints a friendly message;
            programmatic callers get the exception.)
        FileExistsError: when the target ``v<N+1>`` directory already
            exists (race against another concurrent create).
    """
    root = loader.harness_root()
    parent_dir = root / parent_version
    if not parent_dir.is_dir():
        on_disk = _versions_on_disk()
        raise FileNotFoundError(
            f"parent harness version {parent_version!r} has no directory at "
            f"{parent_dir}; available on-disk versions: {on_disk}"
        )

    new_version = _next_version(_versions_on_disk())
    new_dir = root / new_version
    if new_dir.exists():
        # Defensive: _next_version derived from on-disk listing, so a
        # collision here means a race with another `create` or
        # operator-introduced directory between the listing and copytree.
        raise FileExistsError(
            f"target version directory {new_dir} already exists; "
            "re-run after resolving the collision"
        )

    # Everything from copytree through the lineage edge MUST be
    # atomic-from-the-operator's-view: a partial failure leaves an
    # orphan v<N+1>/ directory on disk that masquerades as a valid
    # version. Wrap the whole block in try/except: on any failure tear
    # down the partial directory and re-raise so the caller sees the
    # underlying error.
    try:
        try:
            shutil.copytree(parent_dir, new_dir)
        except FileExistsError as exc:
            raise FileExistsError(
                f"target version directory {new_dir} already exists; "
                "re-run after resolving the collision"
            ) from exc

        snapshot = loader.load(new_version)
        models_bytes = (new_dir / "models.toml").read_bytes()
        fingerprint = loader.compute_fingerprint(snapshot.prompts, models_bytes)

        git_sha = _current_git_sha()
        timestamp = datetime.now(UTC).isoformat(timespec="seconds")

        new_manifest: dict[str, object] = {
            "version": new_version,
            "parent": parent_version,
            "git_sha": git_sha,
            "timestamp": timestamp,
            "fingerprint": fingerprint,
            "harness_origin": harness_origin,
        }
        manifest_path = new_dir / "manifest.json"
        loader.atomic_write_text(manifest_path, json.dumps(new_manifest, indent=2) + "\n")

        if record_lineage:
            lineage_mod.add_node(new_version, origin=harness_origin)
            lineage_mod.append_edge(
                from_v=parent_version,
                to_v=new_version,
                harness_origin=harness_origin,
                improvement_title=improvement_title,
                outcome="created",
            )
    except Exception:
        shutil.rmtree(new_dir, ignore_errors=True)
        raise

    return new_version, new_dir, fingerprint


def cmd_create(args: argparse.Namespace) -> int:
    """Fork a new harness version from ``args.parent``.

    Thin operator-facing wrapper around :func:`create_harness_version`.
    Does NOT auto-checkout. Operator runs ``harness checkout <new>``
    separately when ready to flip CURRENT.
    """
    parent_version: str = args.parent
    improvement_title: str = args.improvement_title

    try:
        new_version, new_dir, fingerprint = create_harness_version(
            parent_version, improvement_title, harness_origin="manual"
        )
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except FileExistsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    root = loader.harness_root()
    print(f"created harness {new_version} from {parent_version} (dir: {new_dir})")
    print(
        f"manifest fingerprint: {fingerprint['role_set_hash'][:12]}.../"
        f"{fingerprint['prompts_hash'][:12]}.../"
        f"{fingerprint['models_hash'][:12]}..."
    )
    print(
        f"note: CURRENT still points at {loader.read_current_pointer(root)!r}; "
        f"run 'void_furnace harness checkout {new_version}' to activate"
    )
    return 0


def register_subparsers(parent: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach the ``harness`` subparser tree to ``parent``.

    Called from ``void_furnace.main.build_parser`` next to the
    ``iteration`` subparser. M5 shipped checkout / list / show; M6 adds
    create.
    """
    harness_p = parent.add_parser("harness", help="Harness versioning ops")
    harness_sub = harness_p.add_subparsers(dest="subcmd", required=True)

    checkout = harness_sub.add_parser("checkout", help="Point harness/CURRENT at <version>")
    checkout.add_argument("version", type=str)
    checkout.set_defaults(func=cmd_checkout)

    list_p = harness_sub.add_parser("list", help="List known harness versions")
    list_p.set_defaults(func=cmd_list)

    show = harness_sub.add_parser(
        "show", help="Print manifest + models.toml + prompt hashes for <version>"
    )
    show.add_argument("version", type=str)
    show.set_defaults(func=cmd_show)

    create = harness_sub.add_parser(
        "create", help="Fork a new harness version from an existing parent"
    )
    create.add_argument(
        "--from",
        dest="parent",
        type=str,
        required=True,
        help="Parent version to clone (e.g. v1)",
    )
    create.add_argument(
        "--improvement-title",
        dest="improvement_title",
        type=str,
        default="harness-create",
        help="Human-readable summary recorded on the lineage edge",
    )
    create.set_defaults(func=cmd_create)

    # M10: `harness compare <vA> <vB> --seeds ... --target-repo ...`
    compare_mod.register_subparser(harness_sub)
