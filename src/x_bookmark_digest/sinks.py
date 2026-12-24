"""Digest delivery sinks (Stdout, atomic File, at-least-once Telegram)."""

from __future__ import annotations

import html
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from x_bookmark_digest.config import TelegramConfig
from x_bookmark_digest.errors import DeliveryError
from x_bookmark_digest.redact import redact_secrets


@dataclass(frozen=True)
class DeliveryResult:
    ok: bool
    remote_id: str | None = None


class Sink(Protocol):
    def deliver_chunk(self, body: str, *, digest_id: str, seq: int) -> DeliveryResult: ...


class StdoutSink:
    def __init__(self, writer: Callable[[str], None] | None = None) -> None:
        self._writer = writer or print

    def deliver_chunk(self, body: str, *, digest_id: str, seq: int) -> DeliveryResult:
        self._writer(body)
        return DeliveryResult(ok=True, remote_id=f"stdout:{digest_id}:{seq}")


class FileSink:
    """Writes rendered Markdown atomically (`temp + replace`, `0600`) to OUTPUT_DIR."""

    def __init__(self, output_dir: Path) -> None:
        self._output_dir = output_dir

    def deliver_chunk(self, body: str, *, digest_id: str, seq: int) -> DeliveryResult:
        self._output_dir.mkdir(parents=True, exist_ok=True)
        suffix = "" if seq == 0 else f"-{seq}"
        target = self._output_dir / f"digest-{digest_id}{suffix}.md"
        tmp_path = target.with_suffix(".md.tmp")
        try:
            fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            try:
                os.write(fd, body.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_path, target)
            os.chmod(target, 0o600)
        except OSError as exc:
            raise DeliveryError(f"Failed writing digest file {target}: {exc}") from exc
        return DeliveryResult(ok=True, remote_id=str(target))


class TelegramSink:
    """Delivers HTML chunks to Telegram Bot API with 429 retry_after handling."""

    def __init__(
        self,
        tg_config: TelegramConfig,
        *,
        client: httpx.Client | None = None,
        max_wait: int = 120,
        sleep_fn: Callable[[float], None] = time.sleep,
        api_base: str = "https://api.telegram.org",
    ) -> None:
        self._cfg = tg_config
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=20.0)
        self._max_wait = max_wait
        self._sleep = sleep_fn
        self._api_base = api_base.rstrip("/")

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> TelegramSink:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def deliver_chunk(self, body: str, *, digest_id: str, seq: int) -> DeliveryResult:
        url = f"{self._api_base}/bot{self._cfg.bot_token}/sendMessage"
        payload: dict[str, object] = {
            "chat_id": self._cfg.chat_id,
            "text": body,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        retried_429 = False
        retried_plain = False

        while True:
            try:
                resp = self._client.post(url, json=payload, timeout=20.0)
            except httpx.HTTPError as exc:
                safe = redact_secrets(str(exc), [self._cfg.bot_token])
                raise DeliveryError(f"Telegram network error on chunk {seq}: {safe}") from exc

            if resp.status_code == 429 and not retried_429:
                retry_after = None
                try:
                    retry_after = int(resp.json().get("parameters", {}).get("retry_after", 0))
                except Exception:
                    retry_after = None
                if retry_after and 0 < retry_after <= self._max_wait:
                    retried_429 = True
                    self._sleep(float(retry_after))
                    continue

            if resp.status_code == 400 and not retried_plain and payload.get("parse_mode"):
                # Markup parse error fallback: strip HTML tags and retry once as plain text
                retried_plain = True
                plain = html.unescape(re.sub(r"<[^>]+>", "", body))[:4096]
                payload = {
                    "chat_id": self._cfg.chat_id,
                    "text": plain,
                    "disable_web_page_preview": True,
                }
                continue

            if resp.status_code != 200:
                safe = redact_secrets(resp.text[:250], [self._cfg.bot_token])
                raise DeliveryError(
                    f"Telegram sendMessage failed (HTTP {resp.status_code}) on chunk {seq}: {safe}"
                )

            try:
                data = resp.json()
            except Exception as exc:
                raise DeliveryError(f"Telegram returned non-JSON response on chunk {seq}") from exc

            if not data.get("ok"):
                safe = redact_secrets(str(data)[:250], [self._cfg.bot_token])
                raise DeliveryError(f"Telegram API ok=false on chunk {seq}: {safe}")

            msg_id = data.get("result", {}).get("message_id")
            return DeliveryResult(ok=True, remote_id=str(msg_id) if msg_id is not None else None)
