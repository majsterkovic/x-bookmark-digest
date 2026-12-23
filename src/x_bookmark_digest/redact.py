"""Secret redaction for logs, errors, and CLI JSON output."""

from __future__ import annotations

import re
from collections.abc import Iterable

_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(?:oauth\s+[^\n\r;]+?(?=\s+with\b|\s+on\b|$)|bearer\s+\S+)"
)


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Scrub configured secret values and Authorization header values from text."""
    result = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", text)
    # Sort longest-first so shorter substrings don't partially mask longer secrets.
    ordered = sorted({s for s in secrets if s}, key=len, reverse=True)
    for secret in ordered:
        result = result.replace(secret, "[REDACTED]")
    return result
