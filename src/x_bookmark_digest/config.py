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

LLM_CONFIG_VARS = ("OPENAI_BASE_URL", "OPENAI_API_KEY", "MODEL")
TELEGRAM_CONFIG_VARS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")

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
    # v0.2 optional digest & delivery settings
    "OPENAI_BASE_URL": "openai_base_url",
    "OPENAI_API_KEY": "openai_api_key",
    "MODEL": "model",
    "DIGEST_LANGUAGE": "digest_language",
    "DIGEST_FOCUS": "focus",
    "CONCURRENCY": "concurrency",
    "MAX_ATTEMPTS": "max_attempts",
    "TOP_N": "top_n",
    "READER_ENABLED": "reader_enabled",
    "READER_MAX_CHARS": "reader_max_chars",
    "SUMMARY_INPUT_MAX_CHARS": "summary_input_max_chars",
    "TELEGRAM_BOT_TOKEN": "telegram_bot_token",
    "TELEGRAM_CHAT_ID": "telegram_chat_id",
    "OUTPUT_DIR": "output_dir",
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
class LLMConfig:
    base_url: str
    api_key: str
    model: str


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    chat_id: str


@dataclass(frozen=True)
class AppConfig:
    data_dir: Path
    config_dir: Path
    initial_page_size: int = 15
    max_reads: int = 100
    daily_max_reads: int = 500
    stop_after_known: int = 10
    max_wait: int = 120
    # v0.2 optional digest & delivery settings
    digest_language: str = "en"
    digest_focus: str | None = None
    concurrency: int = 4
    max_attempts: int = 3
    top_n: int = 10
    reader_enabled: bool = False
    reader_max_chars: int = 6000
    summary_input_max_chars: int = 10000
    output_dir: Path | None = None
    _raw_x_creds: Mapping[str, str | None] = None  # type: ignore[assignment]
    _raw_llm: Mapping[str, str | None] = None  # type: ignore[assignment]
    _raw_telegram: Mapping[str, str | None] = None  # type: ignore[assignment]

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

    @property
    def llm_config(self) -> LLMConfig | None:
        raw = self._raw_llm or {}
        if all(raw.get(var) for var in LLM_CONFIG_VARS):
            return LLMConfig(
                base_url=str(raw["OPENAI_BASE_URL"]).rstrip("/"),
                api_key=str(raw["OPENAI_API_KEY"]),
                model=str(raw["MODEL"]),
            )
        return None

    def require_llm_config(self) -> LLMConfig:
        cfg = self.llm_config
        if cfg is not None:
            return cfg
        raw = self._raw_llm or {}
        missing = [var for var in LLM_CONFIG_VARS if not raw.get(var)]
        raise ConfigError(f"Missing required LLM environment variables: {', '.join(missing)}")

    @property
    def telegram_config(self) -> TelegramConfig | None:
        raw = self._raw_telegram or {}
        if all(raw.get(var) for var in TELEGRAM_CONFIG_VARS):
            return TelegramConfig(
                bot_token=str(raw["TELEGRAM_BOT_TOKEN"]),
                chat_id=str(raw["TELEGRAM_CHAT_ID"]),
            )
        return None

    def require_telegram_config(self) -> TelegramConfig:
        cfg = self.telegram_config
        if cfg is not None:
            return cfg
        raw = self._raw_telegram or {}
        missing = [var for var in TELEGRAM_CONFIG_VARS if not raw.get(var)]
        raise ConfigError(f"Missing required Telegram environment variables: {', '.join(missing)}")

    def require_output_dir(self) -> Path:
        if self.output_dir is None:
            raise ConfigError("Missing required OUTPUT_DIR for file sink")
        return self.output_dir

    def secret_values(self) -> list[str]:
        vals: list[str] = []
        for mapping in (self._raw_x_creds,):
            if mapping:
                vals.extend(str(v) for v in mapping.values() if v)
        if self._raw_llm and self._raw_llm.get("OPENAI_API_KEY"):
            vals.append(str(self._raw_llm["OPENAI_API_KEY"]))
        if self._raw_telegram and self._raw_telegram.get("TELEGRAM_BOT_TOKEN"):
            vals.append(str(self._raw_telegram["TELEGRAM_BOT_TOKEN"]))
        return vals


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


def _parse_bool(name: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"Invalid boolean value for {name}")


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
        "digest_language": "en",
        "concurrency": 4,
        "max_attempts": 3,
        "top_n": 10,
        "reader_enabled": False,
        "reader_max_chars": 6000,
        "summary_input_max_chars": 10000,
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

    # 3. Process environment variables (XBD_* prefixed vars take precedence over bare names)
    bare_env = {k: v for k, v in environ.items() if k in _ENV_TO_FIELD}
    _apply_mapping(merged, bare_env)
    prefixed_env = {
        k[4:]: v for k, v in environ.items() if k.startswith("XBD_") and k[4:] in _ENV_TO_FIELD
    }
    _apply_mapping(merged, prefixed_env)

    # 4. CLI overrides
    if cli_overrides:
        _apply_mapping(merged, cli_overrides)

    data_dir = Path(str(merged["data_dir"])).expanduser()
    output_dir_raw = merged.get("output_dir")
    output_dir = Path(str(output_dir_raw)).expanduser() if output_dir_raw else None

    raw_x_creds = {
        "X_CONSUMER_KEY": merged.get("x_consumer_key"),
        "X_CONSUMER_SECRET": merged.get("x_consumer_secret"),
        "X_ACCESS_TOKEN": merged.get("x_access_token"),
        "X_ACCESS_TOKEN_SECRET": merged.get("x_access_token_secret"),
    }
    raw_llm = {
        "OPENAI_BASE_URL": merged.get("openai_base_url"),
        "OPENAI_API_KEY": merged.get("openai_api_key"),
        "MODEL": merged.get("model"),
    }
    raw_telegram = {
        "TELEGRAM_BOT_TOKEN": merged.get("telegram_bot_token"),
        "TELEGRAM_CHAT_ID": merged.get("telegram_chat_id"),
    }

    focus_raw = merged.get("focus") or merged.get("digest_focus")
    focus = str(focus_raw).strip() if focus_raw else None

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
        digest_language=str(merged["digest_language"]).strip() or "en",
        digest_focus=focus,
        concurrency=_parse_int("concurrency", merged["concurrency"], min_val=1, max_val=16),
        max_attempts=_parse_int("max_attempts", merged["max_attempts"], min_val=1),
        top_n=_parse_int("top_n", merged["top_n"], min_val=1),
        reader_enabled=_parse_bool("reader_enabled", merged["reader_enabled"]),
        reader_max_chars=_parse_int("reader_max_chars", merged["reader_max_chars"], min_val=200),
        summary_input_max_chars=_parse_int(
            "summary_input_max_chars", merged["summary_input_max_chars"], min_val=500
        ),
        output_dir=output_dir,
        _raw_x_creds=raw_x_creds,
        _raw_llm=raw_llm,
        _raw_telegram=raw_telegram,
    )
