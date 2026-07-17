"""TOML loader + startup validation for per-role model assignments.

The harness ships a ``models.toml`` (under ``harness/<vN>/``) shaped:

    [roles.triage]
    provider = "anthropic_cli"
    model_id = "claude-sonnet-4-6"

    [roles.coder]
    provider = "anthropic_cli"
    model_id = "claude-sonnet-4-6"

    [roles.validator]
    provider = "anthropic_cli"
    model_id = "claude-sonnet-4-6"

    # Or split-validator form:
    # [roles.validator_primary] / [roles.validator_adversarial]

    [roles.retro]
    provider = "ollama"
    model_id = "llama3.1:8b"

    [roles.coder.params]
    # provider-specific knobs

:func:`load_models_toml` returns ``dict[str, RoleAssignment]`` keyed by
role name. The loader applies three validations:

  1. **Role names** must be in :data:`KNOWN_ROLES`.
  2. **Provider names** must be in :data:`Provider`.
  3. **No mixing** of the unified ``validator`` slot with the two split
     slots ``validator_primary`` / ``validator_adversarial``.

Plus an env-var check (the "pair unsafe configs with safety checks"
rule from ``dev/.claude/rules/security.md``): for every referenced
provider, the corresponding env var MUST be set or
:class:`MissingProviderCredential` is raised.

Wiring status (M0): :func:`load_models_toml` is plumbing-only -- it is
exported and unit-tested, but no production module calls it yet. The
M5 step lands the ``harness.current().model_client_for(role)`` call
site that consumes the parsed config, at which point the env-var check
becomes a true startup invariant (the process refuses to start on
missing credentials). At M0 the check only fires when a test or future
caller invokes :func:`load_models_toml` directly.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any, Final

from void_furnace.models.protocol import KNOWN_PROVIDERS, RoleAssignment

# Canonical role names a ``models.toml`` may assign. The split-validator
# slots (``validator_primary`` + ``validator_adversarial``) are an
# alternative to the unified ``validator`` slot; ``load_models_toml``
# rejects any config that mixes them.
KNOWN_ROLES: Final[tuple[str, ...]] = (
    "triage",
    "coder",
    "validator",
    "validator_primary",
    "validator_adversarial",
    "retro",
    "replay",
)

# Env var each provider requires. The check runs at config-load time so
# an unbootable substrate fails loudly at startup instead of mid-tick.
# ``ollama``, ``ollama_agentic``, and ``llamacpp`` have no entry --
# local-model runs need no API credential (the env-var check's None
# branch treats any unlisted provider as credential-free; ``llamacpp``
# talks to a local llama-server with no API key, Phase OMR Step 3).
PROVIDER_ENV_VARS: Final[dict[str, str]] = {
    "anthropic_cli": "CLAUDE_CODE_OAUTH_TOKEN",
    "deepseek": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}


class ModelsConfigError(RuntimeError):
    """Base for all ``models.toml``-related failures.

    Subclasses :class:`RuntimeError` (matches ``GitError`` / ``GhError``
    precedent). Tests and callers that want to catch any config error
    (without distinguishing missing-credential from malformed-syntax)
    catch this.
    """


class ConfigValidationError(ModelsConfigError):
    """Raised on TOML structural problems: unknown role, unknown provider,
    missing required fields, validator/split-slot conflict, or malformed
    TOML."""


class MissingProviderCredential(ModelsConfigError):
    """Raised when ``models.toml`` references a provider whose required
    env var is unset.

    The ``__str__`` form points the operator at the runbook + the
    no-op escape hatch (``void_furnace harness checkout v0``).
    """

    def __init__(self, provider: str, env_var: str, *, config_path: Path | None = None) -> None:
        self.provider = provider
        self.env_var = env_var
        self.config_path = config_path
        super().__init__(self._format())

    def _format(self) -> str:
        location = (
            str(self.config_path) if self.config_path is not None else "harness/v1/models.toml"
        )
        return (
            f"{location} references provider {self.provider!r} but {self.env_var} is not set; "
            f"either set the env var (see runbook § 'Multi-model setup') or run "
            f"'void_furnace harness checkout v0' for the all-Claude default"
        )

    def __str__(self) -> str:  # pragma: no cover -- exercised via tests indirectly
        return self._format()


def _validate_role_block(role: str, block: Any, config_path: Path) -> RoleAssignment:
    if not isinstance(block, dict):
        raise ConfigValidationError(
            f"{config_path}: [roles.{role}] must be a table, got {type(block).__name__}"
        )
    provider = block.get("provider")
    model_id = block.get("model_id")
    params_raw = block.get("params", {})
    if not isinstance(provider, str) or not provider:
        raise ConfigValidationError(
            f"{config_path}: [roles.{role}] missing required string field 'provider'"
        )
    if provider not in KNOWN_PROVIDERS:
        raise ConfigValidationError(
            f"{config_path}: [roles.{role}] unknown provider {provider!r}; "
            f"known providers: {', '.join(KNOWN_PROVIDERS)}"
        )
    if not isinstance(model_id, str) or not model_id:
        raise ConfigValidationError(
            f"{config_path}: [roles.{role}] missing required string field 'model_id'"
        )
    if not isinstance(params_raw, dict):
        raise ConfigValidationError(
            f"{config_path}: [roles.{role}.params] must be a table when present"
        )
    params: dict[str, str | int | float] = {}
    for k, v in params_raw.items():
        if not isinstance(k, str):
            raise ConfigValidationError(
                f"{config_path}: [roles.{role}.params] keys must be strings"
            )
        if not isinstance(v, str | int | float) or isinstance(v, bool):
            raise ConfigValidationError(
                f"{config_path}: [roles.{role}.params.{k}] must be str|int|float, "
                f"got {type(v).__name__}"
            )
        params[k] = v
    return RoleAssignment(provider=provider, model_id=model_id, params=params)


def _validate_no_validator_slot_mix(roles: dict[str, RoleAssignment], config_path: Path) -> None:
    has_unified = "validator" in roles
    has_split = "validator_primary" in roles or "validator_adversarial" in roles
    if has_unified and has_split:
        raise ConfigValidationError(
            f"{config_path}: cannot mix 'validator' with 'validator_primary'/"
            f"'validator_adversarial' -- pick one critic mode (unified or split)"
        )


def _validate_env_vars(roles: dict[str, RoleAssignment], config_path: Path) -> None:
    referenced_providers = {a.provider for a in roles.values()}
    for provider in sorted(referenced_providers):
        env_var = PROVIDER_ENV_VARS.get(provider)
        if env_var is None:
            # No credential required (e.g. ollama / ollama_agentic).
            continue
        if not os.environ.get(env_var):
            raise MissingProviderCredential(
                provider=provider, env_var=env_var, config_path=config_path
            )


def _parse_models_toml_str(
    text: str, *, validate_env: bool = True, source: Path | None = None
) -> dict[str, RoleAssignment]:
    """Parse + validate a models.toml document held as a string.

    Pure in-memory variant of :func:`load_models_toml` -- used by the
    harness catastrophe-fallback path so a disk-full substrate cannot
    defeat the R8 bundled-prompts guarantee. ``source`` is purely
    cosmetic: it appears in error messages so a malformed config can be
    located when the parse was invoked through ``load_models_toml`` with
    a real path. The fallback path passes ``source=None`` -- the error
    string then refers to ``<in-memory>``.

    Raises the same exceptions as :func:`load_models_toml`.
    """
    path_for_msg: Path = source if source is not None else Path("<in-memory>")
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigValidationError(f"{path_for_msg}: malformed TOML: {exc}") from exc

    roles_section = doc.get("roles")
    if not isinstance(roles_section, dict):
        raise ConfigValidationError(
            f"{path_for_msg}: missing or malformed [roles] section "
            f"(got {type(roles_section).__name__})"
        )
    if not roles_section:
        raise ConfigValidationError(f"{path_for_msg}: [roles] section is empty")

    assignments: dict[str, RoleAssignment] = {}
    for role, block in roles_section.items():
        if role not in KNOWN_ROLES:
            raise ConfigValidationError(
                f"{path_for_msg}: unknown role 'roles.{role}'; "
                f"known roles: {', '.join(KNOWN_ROLES)}"
            )
        assignments[role] = _validate_role_block(role, block, path_for_msg)

    _validate_no_validator_slot_mix(assignments, path_for_msg)
    if validate_env:
        _validate_env_vars(assignments, path_for_msg)
    return assignments


def load_models_toml(path: Path, *, validate_env: bool = True) -> dict[str, RoleAssignment]:
    """Parse and validate a models.toml file, returning role->assignment dict.

    Thin wrapper around :func:`_parse_models_toml_str`: reads ``path``
    as utf-8 then delegates. The harness fallback path calls
    :func:`_parse_models_toml_str` directly to avoid the disk round-trip
    (so a disk-full substrate cannot defeat R8's bundled-prompts
    guarantee).

    Validates: TOML well-formedness, known role names, known provider
    names, no validator-slot mix, and (when ``validate_env=True``) every
    referenced provider has its env var set.

    ``validate_env=False`` skips the credential check; the harness
    loader uses this path for inspection commands
    (``void_furnace harness list/show``) so a substrate without all
    credentials configured can still browse the catalog. The tick path
    (M5's ``cmd_iteration_start``-adjacent caller and M6 onwards) MUST
    use the default ``validate_env=True`` so a missing credential is
    surfaced as a startup invariant, not as a mid-tick crash.

    Raises:
        ConfigValidationError: on any structural problem.
        MissingProviderCredential: when ``validate_env=True`` and a
            referenced provider's env var is unset.
    """
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ConfigValidationError(f"could not read {path}: {exc}") from exc
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigValidationError(f"{path}: malformed TOML: {exc}") from exc
    return _parse_models_toml_str(text, validate_env=validate_env, source=path)
