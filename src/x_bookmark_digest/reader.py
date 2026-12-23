"""Optional SSRF-safe article reader (NullReader / HttpReader)."""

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
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _is_safe_url(url: str, dns_resolver: Callable[[str], list[str]]) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    try:
        resolved_ips = dns_resolver(host)
    except Exception:
        return False
    if not resolved_ips:
        return False
    return all(_is_public_ip(ip) for ip in resolved_ips)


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
    """SSRF-protected article fetcher for the first external link in a bookmark."""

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
        self._client = client or httpx.Client(timeout=timeout, follow_redirects=False)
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
        response: httpx.Response | None = None
        for _ in range(MAX_REDIRECTS + 1):
            if not _is_safe_url(current_url, self._dns_resolver):
                return ReadResult(title=None, text=None, read_depth="partial")
            try:
                resp = self._client.get(
                    current_url,
                    headers={"User-Agent": "x-bookmark-digest/0.2"},
                    follow_redirects=False,
                    timeout=self._timeout,
                )
            except Exception:
                return ReadResult(title=None, text=None, read_depth="partial")

            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                current_url = urllib.parse.urljoin(current_url, resp.headers["location"])
                continue
            response = resp
            break

        if response is None or response.status_code != 200:
            return ReadResult(title=None, text=None, read_depth="partial")

        ctype = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype not in ("text/html", "text/plain"):
            return ReadResult(title=None, text=None, read_depth="partial")

        raw_bytes = response.content[: MAX_BODY_BYTES + 1]
        if len(raw_bytes) > MAX_BODY_BYTES:
            raw_bytes = raw_bytes[:MAX_BODY_BYTES]
        decoded = raw_bytes.decode(response.encoding or "utf-8", errors="replace")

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
