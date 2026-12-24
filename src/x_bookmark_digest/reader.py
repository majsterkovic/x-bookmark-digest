"""Optional SSRF-safe streaming article reader (NullReader / HttpReader)."""

from __future__ import annotations

import ipaddress
import re
import socket
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Protocol

import httpx

from x_bookmark_digest import __version__
from x_bookmark_digest.models import Bookmark, ReadDepth

MAX_REDIRECTS = 3
MAX_BODY_BYTES = 1_048_576
DEFAULT_TIMEOUT_SECONDS = 10.0

_X_HOSTS = {"x.com", "twitter.com", "www.x.com", "www.twitter.com", "mobile.twitter.com"}
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ReadResult:
    title: str | None
    text: str | None
    read_depth: ReadDepth


class Reader(Protocol):
    def read(self, bookmark: Bookmark) -> ReadResult: ...


class NullReader:
    """Default no-op reader (never performs outbound HTTP requests)."""

    def read(self, bookmark: Bookmark) -> ReadResult:
        return ReadResult(title=None, text=None, read_depth="partial")


def _default_dns_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return list({str(info[4][0]) for info in infos})


def _is_public_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    # `is_global` rejects private, loopback, link-local, CGNAT (100.64.0.0/10),
    # multicast, reserved, and unspecified ranges in one check.
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _resolve_safe_ip(url: str, dns_resolver: Callable[[str], list[str]]) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    host = parsed.hostname
    if not host:
        return None
    try:
        resolved_ips = dns_resolver(host)
    except Exception:
        return None
    if not resolved_ips or not all(_is_public_ip(ip) for ip in resolved_ips):
        return None
    return resolved_ips[0]


def _pin_url_to_ip(url: str, ip: str) -> tuple[str, str, str]:
    """Rewrite URL host to the validated IP to prevent DNS rebinding."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    host_header = host if parsed.port is None else f"{host}:{parsed.port}"
    ip_host = f"[{ip}]" if ":" in ip else ip
    netloc = ip_host if parsed.port is None else f"{ip_host}:{parsed.port}"
    pinned = urllib.parse.urlunparse(parsed._replace(netloc=netloc))
    return pinned, host, host_header


def _safe_decode(raw_bytes: bytes, encoding: str | None) -> str:
    enc = encoding or "utf-8"
    try:
        return raw_bytes.decode(enc, errors="replace")
    except (LookupError, TypeError):
        return raw_bytes.decode("utf-8", errors="replace")


class _SimpleHtmlExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg"):
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.text_parts.append(data)


def _extract_html_content(html: str) -> tuple[str | None, str]:
    title: str | None = None
    parser = _SimpleHtmlExtractor()
    parser.feed(html)
    raw_title = _WHITESPACE_RE.sub(" ", "".join(parser.title_parts)).strip()
    if raw_title:
        title = raw_title

    try:
        import trafilatura  # type: ignore[import-not-found]

        extracted = trafilatura.extract(html)
        if extracted:
            return title, extracted.strip()
    except ImportError:
        pass

    fallback = _WHITESPACE_RE.sub(" ", " ".join(parser.text_parts)).strip()
    return title, fallback


def _first_external_link(bookmark: Bookmark) -> str | None:
    for url in bookmark.links:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            continue
        host = (parsed.hostname or "").lower()
        if host in _X_HOSTS:
            continue
        return url
    return None


class HttpReader:
    """SSRF-protected streaming article fetcher for the first external link."""

    def __init__(
        self,
        *,
        max_chars: int = 6000,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
        dns_resolver: Callable[[str], list[str]] = _default_dns_resolver,
    ) -> None:
        self._max_chars = max_chars
        self._timeout = timeout
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        )
        self._dns_resolver = dns_resolver

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> HttpReader:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def read(self, bookmark: Bookmark) -> ReadResult:
        url = _first_external_link(bookmark)
        if not url:
            return ReadResult(title=None, text=None, read_depth="partial")

        current_url = url
        for _ in range(MAX_REDIRECTS + 1):
            validated_ip = _resolve_safe_ip(current_url, self._dns_resolver)
            if validated_ip is None:
                return ReadResult(title=None, text=None, read_depth="partial")

            headers = {"User-Agent": f"x-bookmark-digest/{__version__}"}
            extensions: dict[str, object] = {}
            req_url = current_url
            if self._owns_client:
                # Pin connection to the already-validated IP to prevent DNS rebinding
                req_url, orig_host, host_header = _pin_url_to_ip(current_url, validated_ip)
                headers["Host"] = host_header
                if current_url.lower().startswith("https://"):
                    extensions["sni_hostname"] = orig_host

            try:
                with self._client.stream(
                    "GET",
                    req_url,
                    headers=headers,
                    extensions=extensions,
                    follow_redirects=False,
                    timeout=self._timeout,
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get(
                        "location"
                    ):
                        current_url = urllib.parse.urljoin(current_url, resp.headers["location"])
                        continue

                    if resp.status_code != 200:
                        return ReadResult(title=None, text=None, read_depth="partial")

                    ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if ctype not in ("text/html", "text/plain"):
                        return ReadResult(title=None, text=None, read_depth="partial")

                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        remaining = MAX_BODY_BYTES - len(buf)
                        if remaining <= 0:
                            break
                        buf.extend(chunk[:remaining])
                        if len(buf) >= MAX_BODY_BYTES:
                            break

                    decoded = _safe_decode(bytes(buf), resp.encoding)
                    if ctype == "text/html":
                        title, text = _extract_html_content(decoded)
                    else:
                        title, text = None, decoded.strip()

                    if not text:
                        return ReadResult(title=title, text=None, read_depth="partial")
                    return ReadResult(
                        title=title[:300] if title else None,
                        text=text[: self._max_chars],
                        read_depth="full",
                    )
            except Exception:
                return ReadResult(title=None, text=None, read_depth="partial")

        return ReadResult(title=None, text=None, read_depth="partial")
