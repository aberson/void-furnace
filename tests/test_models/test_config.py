"""Tests for void_furnace.models.config.load_models_toml."""

from __future__ import annotations

from pathlib import Path

import pytest

from void_furnace.models import (
    ConfigValidationError,
    MissingProviderCredential,
    ModelsConfigError,
    load_models_toml,
)


def _write_toml(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "models.toml"
    p.write_text(body, encoding="utf-8")
    return p


def _set_all_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set every credential env var so env validation passes."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake-claude")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-deepseek")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-openrouter")


def test_load_valid_all_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_all_creds(monkeypatch)
    path = _write_toml(
        tmp_path,
        """
[roles.triage]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.coder]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.validator]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.retro]
provider = "anthropic_cli"
model_id = "claude-haiku-4-5"
""",
    )
    roles = load_models_toml(path)
    assert set(roles.keys()) == {"triage", "coder", "validator", "retro"}
    assert roles["triage"].provider == "anthropic_cli"
    assert roles["triage"].model_id == "claude-sonnet-4-6"
    assert roles["triage"].params == {}


def test_load_with_params_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_all_creds(monkeypatch)
    path = _write_toml(
        tmp_path,
        """
[roles.coder]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.coder.params]
temperature = 0.0
max_tokens = 4096
""",
    )
    roles = load_models_toml(path)
    assert roles["coder"].params == {"temperature": 0.0, "max_tokens": 4096}


def test_load_split_validator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_all_creds(monkeypatch)
    path = _write_toml(
        tmp_path,
        """
[roles.validator_primary]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.validator_adversarial]
provider = "deepseek"
model_id = "deepseek-chat"
""",
    )
    roles = load_models_toml(path)
    assert "validator_primary" in roles
    assert "validator_adversarial" in roles
    assert roles["validator_adversarial"].provider == "deepseek"


def test_reject_validator_slot_mix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_all_creds(monkeypatch)
    path = _write_toml(
        tmp_path,
        """
[roles.validator]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.validator_primary]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
""",
    )
    with pytest.raises(ConfigValidationError, match="cannot mix 'validator'"):
        load_models_toml(path)


def test_reject_unknown_role(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_all_creds(monkeypatch)
    path = _write_toml(
        tmp_path,
        """
[roles.bogus_role]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
""",
    )
    with pytest.raises(ConfigValidationError, match="unknown role"):
        load_models_toml(path)


def test_reject_unknown_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_all_creds(monkeypatch)
    path = _write_toml(
        tmp_path,
        """
[roles.triage]
provider = "azure_openai"
model_id = "gpt-foo"
""",
    )
    with pytest.raises(ConfigValidationError, match="unknown provider"):
        load_models_toml(path)


def test_reject_malformed_toml(tmp_path: Path) -> None:
    p = tmp_path / "models.toml"
    p.write_text("this is = NOT [valid TOML", encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="malformed TOML"):
        load_models_toml(p)


def test_reject_missing_provider_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_all_creds(monkeypatch)
    path = _write_toml(
        tmp_path,
        """
[roles.triage]
model_id = "claude-sonnet-4-6"
""",
    )
    with pytest.raises(ConfigValidationError, match="provider"):
        load_models_toml(path)


def test_reject_missing_model_id_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_all_creds(monkeypatch)
    path = _write_toml(
        tmp_path,
        """
[roles.triage]
provider = "anthropic_cli"
""",
    )
    with pytest.raises(ConfigValidationError, match="model_id"):
        load_models_toml(path)


def test_missing_provider_env_var_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """STARTUP env-var invariant: referencing deepseek without
    DEEPSEEK_API_KEY raises MissingProviderCredential.

    This is the core defense-in-depth check from
    ``dev/.claude/rules/security.md`` ("pair unsafe configs with
    startup safety checks").
    """
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake-token-for-test")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    path = _write_toml(
        tmp_path,
        """
[roles.validator_adversarial]
provider = "deepseek"
model_id = "deepseek-chat"
""",
    )
    with pytest.raises(MissingProviderCredential) as exc_info:
        load_models_toml(path)
    msg = str(exc_info.value)
    assert "deepseek" in msg
    assert "DEEPSEEK_API_KEY" in msg
    assert "harness checkout v0" in msg  # escape hatch hint
    # Subclass of ModelsConfigError so callers can catch the umbrella.
    assert isinstance(exc_info.value, ModelsConfigError)


def test_missing_claude_oauth_token_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    path = _write_toml(
        tmp_path,
        """
[roles.triage]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
""",
    )
    with pytest.raises(MissingProviderCredential) as exc_info:
        load_models_toml(path)
    assert "anthropic_cli" in str(exc_info.value)
    assert "CLAUDE_CODE_OAUTH_TOKEN" in str(exc_info.value)


def test_missing_openrouter_key_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    path = _write_toml(
        tmp_path,
        """
[roles.coder]
provider = "openrouter"
model_id = "moonshotai/kimi-k2"
""",
    )
    with pytest.raises(MissingProviderCredential, match="OPENROUTER_API_KEY"):
        load_models_toml(path)


def test_ollama_requires_no_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ollama has no API credential -- the env-var check skips it."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    path = _write_toml(
        tmp_path,
        """
[roles.retro]
provider = "ollama"
model_id = "llama3.1:8b"
""",
    )
    roles = load_models_toml(path)
    assert roles["retro"].provider == "ollama"


def test_llamacpp_requires_no_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Phase OMR Step 3: ``llamacpp`` is a LOCAL llama-server with no API
    credential -- the env-var check skips it (the None-branch treats any
    provider not in PROVIDER_ENV_VARS as credential-free).

    Asserts the config validates with NO env vars set (even when all the
    API-key env vars are unset). The host/port params ride through as
    ``RoleAssignment.params``.
    """
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    path = _write_toml(
        tmp_path,
        """
[roles.coder]
provider = "llamacpp"
model_id = "qwen3-coder-30b"

[roles.coder.params]
host = "127.0.0.1"
port = 8080
""",
    )
    roles = load_models_toml(path)
    assert roles["coder"].provider == "llamacpp"
    assert roles["coder"].model_id == "qwen3-coder-30b"
    assert roles["coder"].params == {"host": "127.0.0.1", "port": 8080}
