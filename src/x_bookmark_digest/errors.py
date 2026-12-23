"""Domain errors mapped to CLI exit codes."""

from __future__ import annotations


class XbdError(Exception):
    """Base error with stable machine-readable code and CLI exit code."""

    default_code = "INTERNAL_ERROR"
    default_exit_code = 1

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or self.default_code
        self.exit_code = self.default_exit_code if exit_code is None else exit_code


class ConfigError(XbdError):
    default_code = "CONFIG_ERROR"
    default_exit_code = 2


class FirstRunRequiredError(XbdError):
    default_code = "FIRST_RUN_REQUIRED"
    default_exit_code = 2


class AuthError(XbdError):
    default_code = "AUTH_ERROR"
    default_exit_code = 3


class CreditsDepletedError(XbdError):
    default_code = "CREDITS_DEPLETED"
    default_exit_code = 4


class RateLimitedError(XbdError):
    default_code = "RATE_LIMITED"
    default_exit_code = 5

    def __init__(self, message: str, *, reset_at: int | None = None) -> None:
        super().__init__(message)
        self.reset_at = reset_at


class BudgetExceededError(XbdError):
    default_code = "BUDGET_EXCEEDED"
    default_exit_code = 5


class LockedError(XbdError):
    default_code = "LOCKED"
    default_exit_code = 8


class TransientError(XbdError):
    default_code = "TRANSIENT_ERROR"
    default_exit_code = 1


class NotFoundError(XbdError):
    default_code = "NOT_FOUND"
    default_exit_code = 1


class LlmError(XbdError):
    default_code = "LLM_ERROR"
    default_exit_code = 6


class LlmSystemError(LlmError):
    """Systemic LLM outage/auth/rate-limit error (must NOT increment item attempts)."""

    default_code = "LLM_SYSTEM_ERROR"
    default_exit_code = 6


class LlmItemError(LlmError):
    """Per-bookmark LLM content/schema failure (increments item attempts)."""

    default_code = "LLM_ITEM_ERROR"
    default_exit_code = 6


class DeliveryError(XbdError):
    default_code = "DELIVERY_ERROR"
    default_exit_code = 7
