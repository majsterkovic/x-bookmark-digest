"""Layered BYOK configuration with XDG defaults and lazy credential validation."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from x_bookmark_digest.errors import ConfigError

APP_NAME = "x-bookmark-digest"

X_CREDENTIAL_VARS = (
    "X_CONSUMER_KEY",
    "X_CONSUMER_SECRET",
    "X_ACCESS_TOKEN",
    "X_ACCESS_TOKEN_SECRET",
)

_ENV_TO_FIELD = {
    "DATA_DIR": "data_dir",
    "INITIAL_PAGE_SIZE": "initial_page_size",
    "MAX_READS": "max_reads",
    "DAILY_MAX_READS": "daily_max_reads",
    "STOP_AFTER_KNOWN": "stop_after_known",
    "MAX_WAIT": "max_wait",
    "X_CONSUMER_KEY": "x_consumer_key",
    "X_CONSUMER_SECRET": "x_consumer_secret",
    "X_ACCESS_TOKEN": "x_access_token",
    "X_ACCESS_TOKEN_SECRET": "x_access_token_secret",
}


@dataclass(frozen=True)
class XCredentials:
    consumer_key: str
    consumer_secret: str
    access_token: str
    access_token_secret: str

    def secret_values(self) -> tuple[str, ...]:
        return (
            self.consumer_key,
            self.consumer_secret,
            self.access_token,
            self.access_token_secret,
        )


@dataclass(frozen=True)
class AppConfig:
    data_dir: Path
    config_dir: Path
    initial_page_size: int = 15
    max_reads: int = 100
    daily_max_reads: int = 500
    stop_after_known: int = 10
    max_wait: int = 120
    _raw_x_creds: Mapping[str, str | None] = None  # type: ignore[assignment]

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "sync.lock"

    @property
    def x_credentials(self) -> XCredentials | None:
        raw = self._raw_x_creds or {}
        if all(raw.get(var) for var in X_CREDENTIAL_VARS):
            return XCredentials(
                consumer_key=str(raw["X_CONSUMER_KEY"]),
                consumer_secret=str(raw["X_CONSUMER_SECRET"]),
                access_token=str(raw["X_ACCESS_TOKEN"]),
                access_token_secret=str(raw["X_ACCESS_TOKEN_SECRET"]),
            )
        return None

    def require_x_credentials(self) -> XCredentials:
        creds = self.x_credentials
        if creds is not None:
            return creds
        raw = self._raw_x_creds or {}
        missing = [var for var in X_CREDENTIAL_VARS if not raw.get(var)]
        raise ConfigError(f"Missing required X API environment variables: {', '.join(missing)}")

    def secret_values(self) -> list[str]:
        raw = self._raw_x_creds or {}
        return [str(v) for v in raw.values() if v]


def _parse_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key:
            result[key] = val
    return result


def _parse_yaml_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ConfigError(f"Config file {path} must contain a YAML mapping")
    return loaded


def _parse_int(name: str, value: Any, *, min_val: int, max_val: int | None = None) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Invalid integer value for {name}") from exc
    if parsed < min_val or (max_val is not None and parsed > max_val):
        bound = f"{min_val}..{max_val}" if max_val is not None else f">= {min_val}"
        raise ConfigError(f"{name} must be in range {bound}, got {parsed}")
    return parsed


def _apply_mapping(target: dict[str, Any], source: Mapping[str, Any]) -> None:
    for key, val in source.items():
        if val is None or val == "":
            continue
        norm_key = _ENV_TO_FIELD.get(key, key.lower())
        target[norm_key] = val


def load_config(
    *,
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    env_file: Path | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
) -> AppConfig:
    """Load config with strict precedence: CLI > env > explicit files > XDG > defaults.

    Never auto-loads `.env` from the current working directory.
    """
    environ = os.environ if env is None else env

    xdg_config_home = Path(environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")).expanduser()
    xdg_data_home = Path(
        environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
    ).expanduser()

    xdg_config_dir = xdg_config_home / APP_NAME
    default_data_dir = xdg_data_home / APP_NAME

    merged: dict[str, Any] = {
        "data_dir": default_data_dir,
        "initial_page_size": 15,
        "max_reads": 100,
        "daily_max_reads": 500,
        "stop_after_known": 10,
        "max_wait": 120,
    }

    # 1. XDG config.yaml and XDG .env
    _apply_mapping(merged, _parse_yaml_file(xdg_config_dir / "config.yaml"))
    _apply_mapping(merged, _parse_env_file(xdg_config_dir / ".env"))

    # 2. Explicit --config and --env-file
    if config_path is not None:
        if not config_path.is_file():
            raise ConfigError(f"Config file not found: {config_path}")
        _apply_mapping(merged, _parse_yaml_file(config_path))
    if env_file is not None:
        if not env_file.is_file():
            raise ConfigError(f"Env file not found: {env_file}")
        _apply_mapping(merged, _parse_env_file(env_file))

    # 3. Process environment variables
    _apply_mapping(merged, {k: v for k, v in environ.items() if k in _ENV_TO_FIELD})

    # 4. CLI overrides
    if cli_overrides:
        _apply_mapping(merged, cli_overrides)

    data_dir = Path(str(merged["data_dir"])).expanduser()
    raw_x_creds = {
        "X_CONSUMER_KEY": merged.get("x_consumer_key"),
        "X_CONSUMER_SECRET": merged.get("x_consumer_secret"),
        "X_ACCESS_TOKEN": merged.get("x_access_token"),
        "X_ACCESS_TOKEN_SECRET": merged.get("x_access_token_secret"),
    }

    return AppConfig(
        data_dir=data_dir,
        config_dir=xdg_config_dir,
        initial_page_size=_parse_int(
            "initial_page_size", merged["initial_page_size"], min_val=5, max_val=100
        ),
        max_reads=_parse_int("max_reads", merged["max_reads"], min_val=1),
        daily_max_reads=_parse_int("daily_max_reads", merged["daily_max_reads"], min_val=1),
        stop_after_known=_parse_int("stop_after_known", merged["stop_after_known"], min_val=1),
        max_wait=_parse_int("max_wait", merged["max_wait"], min_val=0),
        _raw_x_creds=raw_x_creds,
    )
