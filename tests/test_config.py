"""Tests for layered BYOK config, lazy validation, and secret redaction."""

from __future__ import annotations

from pathlib import Path

import pytest

from x_bookmark_digest.config import load_config
from x_bookmark_digest.errors import (
    AuthError,
    BudgetExceededError,
    ConfigError,
    CreditsDepletedError,
    LockedError,
    RateLimitedError,
)
from x_bookmark_digest.redact import redact_secrets


def test_load_config_succeeds_without_x_keys_and_uses_xdg_defaults(tmp_path: Path) -> None:
    xdg_cfg = tmp_path / "xdg_cfg"
    xdg_data = tmp_path / "xdg_data"
    env = {
        "XDG_CONFIG_HOME": str(xdg_cfg),
        "XDG_DATA_HOME": str(xdg_data),
    }

    cfg = load_config(env=env)

    assert cfg.data_dir == xdg_data / "x-bookmark-digest"
    assert cfg.initial_page_size == 15
    assert cfg.max_reads == 100
    assert cfg.daily_max_reads == 500
    assert cfg.stop_after_known == 10
    assert cfg.max_wait == 120
    assert cfg.x_credentials is None


def test_require_x_credentials_lists_only_missing_var_names(tmp_path: Path) -> None:
    cfg = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "X_CONSUMER_KEY": "super-secret-consumer-key-123",
        }
    )

    with pytest.raises(ConfigError) as exc_info:
        cfg.require_x_credentials()

    err = exc_info.value
    assert err.exit_code == 2
    assert "X_CONSUMER_SECRET" in err.message
    assert "X_ACCESS_TOKEN" in err.message
    assert "X_ACCESS_TOKEN_SECRET" in err.message
    assert "X_CONSUMER_KEY" not in err.message
    assert "super-secret-consumer-key-123" not in err.message


def test_never_auto_loads_dotenv_from_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    untrusted_dir = tmp_path / "untrusted_repo"
    untrusted_dir.mkdir()
    (untrusted_dir / ".env").write_text(
        "X_CONSUMER_KEY=attacker-key\n"
        "X_CONSUMER_SECRET=attacker-secret\n"
        "X_ACCESS_TOKEN=attacker-token\n"
        "X_ACCESS_TOKEN_SECRET=attacker-token-secret\n"
        "MAX_READS=999\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(untrusted_dir)

    cfg = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "empty_cfg"),
            "XDG_DATA_HOME": str(tmp_path / "empty_data"),
        }
    )

    assert cfg.x_credentials is None
    assert cfg.max_reads == 100


def test_config_priority_cli_gt_env_gt_explicit_files_gt_xdg(tmp_path: Path) -> None:
    xdg_dir = tmp_path / "xdg" / "x-bookmark-digest"
    xdg_dir.mkdir(parents=True)
    (xdg_dir / "config.yaml").write_text(
        "initial_page_size: 20\nmax_reads: 200\ndaily_max_reads: 600\n",
        encoding="utf-8",
    )
    (xdg_dir / ".env").write_text(
        "X_CONSUMER_KEY=xdg-ck\n"
        "X_CONSUMER_SECRET=xdg-cs\n"
        "X_ACCESS_TOKEN=xdg-at\n"
        "X_ACCESS_TOKEN_SECRET=xdg-ats\n"
        "MAX_READS=250\n",
        encoding="utf-8",
    )

    explicit_cfg = tmp_path / "custom.yaml"
    explicit_cfg.write_text("max_reads: 300\ndaily_max_reads: 700\n", encoding="utf-8")
    explicit_env = tmp_path / "custom.env"
    explicit_env.write_text("X_CONSUMER_KEY=file-ck\nSTOP_AFTER_KNOWN=12\n", encoding="utf-8")

    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "X_ACCESS_TOKEN": "env-at",
        "DAILY_MAX_READS": "800",
    }

    cfg = load_config(
        env=env,
        config_path=explicit_cfg,
        env_file=explicit_env,
        cli_overrides={"data_dir": tmp_path / "cli_data", "max_reads": 50},
    )

    # CLI wins over everything
    assert cfg.data_dir == tmp_path / "cli_data"
    assert cfg.max_reads == 50
    # Process env wins over explicit files & XDG
    assert cfg.daily_max_reads == 800
    creds = cfg.require_x_credentials()
    assert creds.access_token == "env-at"
    # Explicit files win over XDG
    assert creds.consumer_key == "file-ck"
    assert cfg.stop_after_known == 12
    # XDG fills remaining values
    assert creds.consumer_secret == "xdg-cs"
    assert creds.access_token_secret == "xdg-ats"
    assert cfg.initial_page_size == 20


def test_invalid_numeric_config_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_config(
            env={
                "XDG_CONFIG_HOME": str(tmp_path / "c"),
                "XDG_DATA_HOME": str(tmp_path / "d"),
                "INITIAL_PAGE_SIZE": "200",
            }
        )
    assert exc_info.value.exit_code == 2


def test_redact_secrets_masks_configured_values_and_auth_headers_without_mangling_urls() -> None:
    msg = (
        'Failed request Authorization: OAuth oauth_consumer_key="abc", oauth_signature="xyz" '
        "with key my-secret-token-999 on https://github.com/org/repo/commit/deadbeef1234567890abcdef"
    )
    redacted = redact_secrets(msg, secrets=["my-secret-token-999"])

    assert "my-secret-token-999" not in redacted
    assert "oauth_signature" not in redacted
    assert "[REDACTED]" in redacted
    assert "https://github.com/org/repo/commit/deadbeef1234567890abcdef" in redacted


def test_error_exit_codes_match_spec() -> None:
    assert ConfigError("bad").exit_code == 2
    assert AuthError("unauth").exit_code == 3
    assert CreditsDepletedError("402").exit_code == 4
    assert RateLimitedError("429", reset_at=12345).exit_code == 5
    assert BudgetExceededError("budget").exit_code == 5
    assert LockedError("locked").exit_code == 8
