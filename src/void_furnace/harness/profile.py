"""Assembled :class:`FactoryProfile` (Phase FP Step 2).

A :class:`FactoryProfile` is the single, exhaustive, in-memory descriptor of
"which factory am I running, and what does it do at every step?" -- assembled
by :func:`assemble_profile` from the **existing** on-disk inputs (a
:class:`~void_furnace.harness.loader.HarnessSnapshot` + the factory-side
``STEP_PROVENANCE`` / ``build_state_graph``), never a new file format.

Today that information is latent and scattered: critic topology is *inferred*
from the ``models.toml`` slot shape (``resolve_validator_slots``), the
steps -> roles -> code map lives in ``factory_spec.STEP_PROVENANCE``, the
lifecycle topology lives in ``build_state_graph()``, and version metadata lives
in ``manifest.json``. This module joins them into ONE object so the live
dispatch path (Phase 2 / Step 7) and the transparency UI (Step 5) can read the
same authoritative description.

Built **descriptive-first**: this step lands the assembled profile as a
read-only *description* (nothing consumes it yet); a load-time consistency guard
(Step 4) and the UI surface (Step 5) follow, then Step 7 flips dispatch to read
it as the authority.

The two factories the project runs differ only in their judge panel + provider
mix:

- **robust** (``harness/v1``): dual-critic Claude + DeepSeek, *paid* -- the
  validate step's panel has 2 judges (``validator_primary`` +
  ``validator_adversarial``).
- **local-only** (``harness/v5`` / Config B): single coder-30b critic, *local*
  -- the validate step's panel has 1 judge (the unified ``validator`` slot).

:attr:`FactoryProfile.judge_panel` and :attr:`FactoryProfile.provider_class`
make that distinction a first-class, displayable fact.

LAYERING INVARIANT: this module MUST NOT import ``void_furnace_ui`` -- enforced
by ``tests/test_harness/test_profile.py``. It reaches only factory-side modules
(:mod:`void_furnace.factory_spec`, :mod:`void_furnace.harness.loader`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal

from void_furnace.factory_spec import (
    STEP_PROVENANCE,
    ProfileStep,
    ResolvedRole,
    build_state_graph,
)
from void_furnace.harness.loader import HarnessSnapshot
from void_furnace.models.protocol import RoleAssignment

#: A profile's provider class: ``paid`` (≥1 role on a metered API) or ``local``
#: (every role on a credential-free local runtime, zero marginal API spend).
ProviderClass = Literal["paid", "local"]

#: Providers that bill per token -- their presence makes a profile ``paid``.
#: Mirrors the cost model in :mod:`void_furnace.models.pricing` (these are the
#: rows with a non-zero price). A drift test pins this union to the registered
#: provider set so a newly-added provider cannot slip through unclassified.
_PAID_PROVIDERS: Final[frozenset[str]] = frozenset({"anthropic_cli", "deepseek", "openrouter"})

#: Credential-free local runtimes pinned at $0 in
#: :mod:`void_furnace.models.pricing` (``ollama`` / ``llamacpp`` families). A
#: profile is ``local`` iff EVERY role runs on one of these.
_LOCAL_PROVIDERS: Final[frozenset[str]] = frozenset(
    {"ollama", "ollama_agentic", "llamacpp", "llamacpp_agentic"}
)

#: The project's quality gates (from ``CLAUDE.md`` § Commands). Part of the
#: exhaustive descriptor -- "what must pass for code this factory produces".
_GATE_COMMANDS: Final[tuple[str, ...]] = (
    "uv run pytest -q",
    "uv run ruff check .",
    "uv run ruff format --check .",
    "uv run mypy src",
)

#: The shared, ENFORCED reject policy carried by both profiles. The triage-only
#: invariant is enforced in code (reject-invariant, 2026-07-02): the validator
#: downgrades any model REJECT -> NEEDS_FIX for all providers
#: (``validator._reject_to_needs_fix``), so a built PR is never terminally
#: rejected -- it escalates to ``factory:needs-human`` after the coder
#: fix-budget cap. ``factory:rejected`` is set only by triage.
_REJECT_POLICY: Final[str] = (
    "triage-only (enforced, shared by both profiles): factory:rejected is set "
    "only by triage; the validator never terminally rejects a built PR. A model "
    "REJECT is downgraded to NEEDS_FIX for all providers, so a built PR escalates "
    "to factory:needs-human after the coder fix-budget cap rather than being rejected."
)


@dataclass(frozen=True)
class FactoryProfile:
    """The exhaustive, assembled descriptor of one harness configuration.

    Immutable. Construct via :func:`assemble_profile`; never hand-build. Every
    field is *assembled from* existing declarations -- this object references,
    it does not re-author.

    Fields:

    - ``version`` -- the harness version it describes (``snapshot.version``).
    - ``name`` -- the human-named profile handle (``robust`` / ``local-only`` /
      …), read from the manifest's declared ``profile`` block. ``None`` until
      Step 3 adds the blocks; the assembler already reads them so Step 3 is
      purely additive.
    - ``provider_class`` -- the ASSEMBLED class (``paid``/``local``) derived from
      the role providers actually in use.
    - ``declared_provider_class`` -- the class DECLARED in the manifest block
      (``None`` until Step 3). The Step 4 guard asserts declared == assembled.
    - ``steps`` -- one :class:`ProfileStep` per dispatched action, in lifecycle
      order, each with the model role(s) that actually run it here.
    - ``judge_panel`` -- the validate-step judges (a convenience view of the
      ``validate`` step's ``roles``): 2 for dual-critic (robust), 1 for
      single-critic (local-only).
    - ``topology`` -- the canonical lifecycle edges ``(from, to, action)`` from
      :func:`build_state_graph`.
    - ``reject_policy`` -- the shared triage-only reject invariant.
    - ``prompt_hashes`` -- the manifest ``fingerprint`` block (prompts/models/
      role-set hashes) referencing the prompts by hash, not by copy.
    - ``gate_commands`` -- the project's quality gates.
    - ``role_assignments`` -- the FULL per-role ``RoleAssignment`` mapping (with
      ``params``) the harness declares, i.e. ``snapshot.models``. This is the
      per-role **dispatch authority** the Phase 2 (Step 7) profile-driven
      ``resolve_assignment`` reads. ``judge_panel`` / ``steps`` carry the trimmed
      :class:`ResolvedRole` (no params, for display); ``role_assignments`` is the
      params-carrying source dispatch actually needs.
    """

    version: str
    name: str | None
    provider_class: ProviderClass
    declared_provider_class: ProviderClass | None
    steps: tuple[ProfileStep, ...]
    judge_panel: tuple[ResolvedRole, ...]
    topology: tuple[tuple[str, str, str], ...]
    reject_policy: str
    prompt_hashes: Mapping[str, str]
    gate_commands: tuple[str, ...]
    role_assignments: Mapping[str, RoleAssignment]

    def __post_init__(self) -> None:
        # Wrap the mutable mappings so a shared profile can't be mutated through
        # them (mirrors HarnessSnapshot's MappingProxyType discipline).
        object.__setattr__(self, "prompt_hashes", MappingProxyType(dict(self.prompt_hashes)))
        object.__setattr__(self, "role_assignments", MappingProxyType(dict(self.role_assignments)))

    @property
    def judge_count(self) -> int:
        """Number of judges on the validate step (2 dual-critic, 1 single)."""
        return len(self.judge_panel)

    def step(self, action: str) -> ProfileStep | None:
        """Return the :class:`ProfileStep` for ``action`` or ``None``."""
        for s in self.steps:
            if s.action == action:
                return s
        return None


def _assemble_provider_class(snapshot: HarnessSnapshot) -> ProviderClass:
    """Derive ``paid``/``local`` from the snapshot's role providers.

    ``local`` iff there is at least one role AND every role's provider is a
    credential-free local runtime; otherwise ``paid``. An unknown provider (not
    in either set) falls to ``paid`` -- the conservative side, so a profile is
    never falsely advertised as free. The drift test
    ``test_profile.py::test_every_registered_provider_is_classified`` guards
    against an actually-unknown provider reaching here.
    """
    providers = {assignment.provider for assignment in snapshot.models.values()}
    if providers and all(p in _LOCAL_PROVIDERS for p in providers):
        return "local"
    return "paid"


def assemble_profile(snapshot: HarnessSnapshot) -> FactoryProfile:
    """Assemble the exhaustive :class:`FactoryProfile` for ``snapshot``.

    Read-only and total: joins ``STEP_PROVENANCE`` (step -> candidate roles +
    code) with ``snapshot.models`` (the slots actually present + their
    provider/model), ``build_state_graph()`` (lifecycle topology), and the
    manifest (version + declared ``profile`` block + ``fingerprint``).

    The judge panel falls out of the join for free: the ``validate`` step's
    ``candidate_roles`` enumerate all three possible validator slots
    (``validator`` / ``validator_primary`` / ``validator_adversarial``), and a
    harness declares EITHER the unified slot (single-critic) OR the split pair
    (dual-critic) -- never both -- so the intersection with ``snapshot.models``
    yields exactly the live panel (1 or 2).
    """
    steps: list[ProfileStep] = []
    judge_panel: tuple[ResolvedRole, ...] = ()
    for action, prov in STEP_PROVENANCE.items():
        roles = tuple(
            ResolvedRole(
                role=role,
                provider=snapshot.models[role].provider,
                model_id=snapshot.models[role].model_id,
            )
            for role in prov.candidate_roles
            if role in snapshot.models
        )
        steps.append(ProfileStep(action=action, code_module=prov.code_module, roles=roles))
        if action == "validate":
            judge_panel = roles

    graph = build_state_graph()
    topology = tuple((e.from_state, e.to_state, e.decision_tag) for e in graph.edges)

    # ``.get(...) if isinstance(...) else {}`` (not ``or {}``): a truthy but
    # NON-dict block (e.g. a hand-edited ``"profile": "oops"``) survives ``or {}``
    # and would then crash on ``.get`` -- treat any non-dict as absent so a
    # shape-wrong manifest degrades safely instead of raising AttributeError.
    declared = _as_dict(snapshot.manifest.get("profile"))
    fingerprint = _as_dict(snapshot.manifest.get("fingerprint"))

    return FactoryProfile(
        version=snapshot.version,
        name=declared.get("name"),
        provider_class=_assemble_provider_class(snapshot),
        declared_provider_class=declared.get("provider_class"),
        steps=tuple(steps),
        judge_panel=judge_panel,
        topology=topology,
        reject_policy=_REJECT_POLICY,
        prompt_hashes=fingerprint,
        gate_commands=_GATE_COMMANDS,
        role_assignments=dict(snapshot.models),
    )


def _as_dict(value: object) -> dict[str, Any]:
    """Return ``value`` if it is a dict, else ``{}``.

    Guards the manifest-block reads: a hand-edited / forked manifest whose
    ``profile`` or ``fingerprint`` is a non-dict scalar must NOT crash assembly
    (which is on the load/tick path) -- it degrades to "absent".
    """
    return value if isinstance(value, dict) else {}


class ProfileDriftError(ValueError):
    """A harness's DECLARED profile block disagrees with its ASSEMBLED reality.

    Raised by :func:`validate_profile` when a ``manifest.json`` ``profile`` block
    mis-describes the harness -- e.g. it declares ``provider_class = "local"`` but
    ``models.toml`` routes a role to a paid provider, or declares 1 judge while
    the validator slots resolve to 2. Configs drift and docs don't enforce, so
    the loader pairs the declared block with this startup guard (workspace
    security rule: pair an unsafe/mis-declarable config with a startup safety
    check + a stable error code).

    Subclasses :class:`ValueError` deliberately: :func:`loader.current` already
    catches ``ValueError`` and degrades to the R8 catastrophe fallback, so a
    drifted harness on the live tick fails SAFE (runs the known-good all-Claude
    fallback + logs a warning) rather than crashing the tick or silently running
    a mis-described config. Inspection callers (``harness show``, tests) see the
    raise directly. :attr:`CODE` is the stable, greppable identifier.
    """

    #: Stable, greppable error code (operators can alert/log on it).
    CODE: Final[str] = "VF_PROFILE_DRIFT"


def validate_profile(profile: FactoryProfile, snapshot: HarnessSnapshot) -> None:
    """Assert ``snapshot``'s DECLARED profile block matches ``profile`` (assembled).

    The drift guard. Checks only the few declared facts against the assembled
    reality (kept deliberately narrow so a legitimate harness never fails to
    load):

    - **name** -- a declared block must carry a non-empty ``name``.
    - **provider_class** -- the declared class must equal the assembled one
      (``paid``/``local`` derived from the role providers).
    - **judges** -- the declared judge slot names must equal the assembled
      validate-step panel (so "declares 1 judge but routes 2" is caught).

    A snapshot with NO declared ``profile`` block -- or a non-dict one -- is NOT
    drift: it is simply undeclared (e.g. an autoresearch fork that didn't stamp a
    block), so this returns without raising. Raises :class:`ProfileDriftError`
    (a ``ValueError``) listing every disagreement otherwise. All disagreements
    are accumulated and reported in ONE raise (operators want every mismatch at
    once, not one-at-a-time).
    """
    declared = _as_dict(snapshot.manifest.get("profile"))
    if not declared:
        return  # undeclared / non-dict -> nothing to cross-check (not drift)

    problems: list[str] = []

    if not declared.get("name"):
        problems.append("declared block has no non-empty 'name'")

    declared_class = declared.get("provider_class")
    if declared_class != profile.provider_class:
        problems.append(
            f"declared provider_class {declared_class!r} != assembled {profile.provider_class!r}"
        )

    declared_judges = set(declared.get("judges", []))
    assembled_judges = {judge.role for judge in profile.judge_panel}
    if declared_judges != assembled_judges:
        problems.append(
            f"declared judges {sorted(declared_judges)} != assembled panel "
            f"{sorted(assembled_judges)}"
        )

    if problems:
        raise ProfileDriftError(
            f"[{ProfileDriftError.CODE}] harness {profile.version!r} profile drift: "
            + "; ".join(problems)
        )
