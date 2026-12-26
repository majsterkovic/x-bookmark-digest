"""Official X API v2 client using OAuth 1.0a (HMAC-SHA1) with Bookmark normalization."""

from __future__ import annotations

import base64
import hashlib
import hmac
import random
import secrets
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from x_bookmark_digest import __version__
from x_bookmark_digest.config import XCredentials
from x_bookmark_digest.errors import (
    AuthError,
    CreditsDepletedError,
    RateLimitedError,
    TransientError,
    XbdError,
)
from x_bookmark_digest.models import (
    Author,
    Bookmark,
    EmbeddedTweet,
    MediaItem,
    ReferencedTweetRef,
    unescape_x_text,
)
from x_bookmark_digest.redact import redact_secrets

API_BASE = "https://api.x.com"

BOOKMARK_TWEET_FIELDS = (
    "created_at,author_id,entities,note_tweet,conversation_id,referenced_tweets,attachments,article"
)
BOOKMARK_EXPANSIONS = (
    "author_id,referenced_tweets.id,referenced_tweets.id.author_id,attachments.media_keys"
)
BOOKMARK_USER_FIELDS = "username,name"
BOOKMARK_MEDIA_FIELDS = "type,url,preview_image_url,alt_text"


class InvalidPaginationTokenError(XbdError):
    """Raised when X API rejects an expired or malformed pagination token."""

    default_code = "INVALID_PAGINATION_TOKEN"
    default_exit_code = 1


@dataclass(frozen=True)
class BookmarkPage:
    bookmarks: list[Bookmark]
    next_token: str | None
    raw_count: int


class BookmarkSource(Protocol):
    def get_me(self) -> Author: ...

    def fetch_bookmarks_page(
        self,
        user_id: str,
        *,
        max_results: int,
        pagination_token: str | None = None,
        fetched_at: str,
    ) -> BookmarkPage: ...


def pct_encode(value: str) -> str:
    return urllib.parse.quote(str(value), safe="-._~")


def build_oauth1_header(
    method: str,
    url: str,
    query_params: dict[str, str],
    consumer_key: str,
    consumer_secret: str,
    access_token: str,
    access_token_secret: str,
    *,
    nonce: str | None = None,
    timestamp: str | None = None,
) -> str:
    oauth_params = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": timestamp or str(int(time.time())),
        "oauth_token": access_token,
        "oauth_version": "1.0",
    }
    all_params: list[tuple[str, str]] = [
        (pct_encode(k), pct_encode(v)) for k, v in query_params.items()
    ]
    all_params.extend((pct_encode(k), pct_encode(v)) for k, v in oauth_params.items())
    all_params.sort()

    param_string = "&".join(f"{k}={v}" for k, v in all_params)
    base_string = "&".join([method.upper(), pct_encode(url), pct_encode(param_string)])
    signing_key = f"{pct_encode(consumer_secret)}&{pct_encode(access_token_secret)}"
    digest = hmac.new(
        signing_key.encode("utf-8"),
        base_string.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    oauth_params["oauth_signature"] = base64.b64encode(digest).decode("ascii")

    header_parts = [f'{pct_encode(k)}="{pct_encode(v)}"' for k, v in sorted(oauth_params.items())]
    return "OAuth " + ", ".join(header_parts)


def _extract_text(tweet: dict[str, Any]) -> str:
    note = tweet.get("note_tweet")
    if isinstance(note, dict) and note.get("text"):
        return unescape_x_text(str(note["text"]))
    return unescape_x_text(str(tweet.get("text", "")))


def _extract_links(tweet: dict[str, Any], tweet_id: str) -> list[str]:
    urls: list[str] = []
    sources = []
    if isinstance(tweet.get("entities"), dict):
        sources.extend(tweet["entities"].get("urls", []))
    if isinstance(tweet.get("note_tweet"), dict):
        note_entities = tweet["note_tweet"].get("entities")
        if isinstance(note_entities, dict):
            sources.extend(note_entities.get("urls", []))

    seen: set[str] = set()
    for entry in sources:
        expanded = str(entry.get("expanded_url") or "").strip()
        if not expanded:
            continue
        parsed = urllib.parse.urlparse(expanded)
        host = parsed.netloc.lower()
        if host == "t.co" or host.endswith(".t.co"):
            continue
        if host in ("x.com", "twitter.com", "www.x.com", "www.twitter.com"):
            if f"/status/{tweet_id}" in parsed.path:
                continue
        if expanded not in seen:
            seen.add(expanded)
            urls.append(expanded)
    return urls


def _resolve_author(author_id: str, users_by_id: dict[str, dict[str, Any]]) -> Author:
    user = users_by_id.get(author_id)
    if user:
        return Author(
            id=str(user.get("id", author_id)),
            username=str(user.get("username", "unknown")),
            name=str(user.get("name", user.get("username", "unknown"))),
        )
    return Author(id=author_id or "unknown", username="unknown", name="unknown")


def _resolve_embedded(
    ref_id: str,
    tweets_by_id: dict[str, dict[str, Any]],
    users_by_id: dict[str, dict[str, Any]],
) -> EmbeddedTweet | None:
    raw_tweet = tweets_by_id.get(ref_id)
    if not raw_tweet:
        return None
    author = _resolve_author(str(raw_tweet.get("author_id", "")), users_by_id)
    return EmbeddedTweet(
        id=str(raw_tweet["id"]),
        url=f"https://x.com/{author.username}/status/{raw_tweet['id']}",
        author=author,
        created_at=str(raw_tweet.get("created_at", "")),
        text=_extract_text(raw_tweet),
    )


def normalize_bookmarks_response(payload: dict[str, Any], *, fetched_at: str) -> BookmarkPage:
    """Normalize a raw X API v2 bookmarks response into domain Bookmark objects."""
    raw_items = payload.get("data") or []
    includes = payload.get("includes") or {}
    users_by_id = {str(u["id"]): u for u in includes.get("users", []) if "id" in u}
    tweets_by_id = {str(t["id"]): t for t in includes.get("tweets", []) if "id" in t}
    media_by_key = {str(m["media_key"]): m for m in includes.get("media", []) if "media_key" in m}

    bookmarks: list[Bookmark] = []
    for item in raw_items:
        tid = str(item["id"])
        author = _resolve_author(str(item.get("author_id", "")), users_by_id)
        refs_raw = item.get("referenced_tweets") or []
        referenced = [
            ReferencedTweetRef(type=str(r["type"]), id=str(r["id"]))
            for r in refs_raw
            if "type" in r and "id" in r
        ]

        quoted: EmbeddedTweet | None = None
        replied_to: EmbeddedTweet | None = None
        for ref in referenced:
            if ref.type == "quoted" and quoted is None:
                quoted = _resolve_embedded(ref.id, tweets_by_id, users_by_id)
            elif ref.type == "replied_to" and replied_to is None:
                replied_to = _resolve_embedded(ref.id, tweets_by_id, users_by_id)

        media_items: list[MediaItem] = []
        media_keys = (item.get("attachments") or {}).get("media_keys") or []
        for mk in media_keys:
            m = media_by_key.get(str(mk))
            if m:
                media_items.append(
                    MediaItem(
                        type=str(m.get("type", "unknown")),
                        url=m.get("url"),
                        preview_url=m.get("preview_image_url"),
                        alt_text=m.get("alt_text"),
                    )
                )

        x_article = item.get("article") if isinstance(item.get("article"), dict) else None

        bookmarks.append(
            Bookmark(
                id=tid,
                url=f"https://x.com/{author.username}/status/{tid}",
                author=author,
                created_at=str(item.get("created_at", "")),
                fetched_at=fetched_at,
                text=_extract_text(item),
                quoted=quoted,
                replied_to=replied_to,
                x_article=x_article,
                links=_extract_links(item, tid),
                media=media_items,
                conversation_id=item.get("conversation_id"),
                referenced=referenced,
                raw=item,
            )
        )

    meta = payload.get("meta") or {}
    next_token = meta.get("next_token")
    raw_count = int(meta.get("result_count", len(raw_items)))
    return BookmarkPage(bookmarks=bookmarks, next_token=next_token, raw_count=raw_count)


class XApiSource:
    """Official X API v2 client using OAuth 1.0a."""

    def __init__(
        self,
        creds: XCredentials,
        *,
        client: httpx.Client | None = None,
        api_base: str = API_BASE,
        max_wait: int = 120,
        now_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._creds = creds
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=20.0)
        self._api_base = api_base.rstrip("/")
        self._max_wait = max_wait
        self._now = now_fn
        self._sleep = sleep_fn

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> XApiSource:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _safe_error_detail(self, response: httpx.Response) -> str:
        try:
            body = response.json()
            detail = body.get("detail") or body.get("title") or str(body)[:200]
        except Exception:
            detail = response.text[:200]
        return redact_secrets(str(detail), self._creds.secret_values())

    def _get(
        self,
        path: str,
        params: dict[str, str],
        *,
        has_pagination_token: bool = False,
    ) -> dict[str, Any]:
        url = f"{self._api_base}{path}"
        transient_attempt = 0
        rate_limit_retried = False

        while True:
            auth_header = build_oauth1_header(
                "GET",
                url,
                params,
                self._creds.consumer_key,
                self._creds.consumer_secret,
                self._creds.access_token,
                self._creds.access_token_secret,
            )
            try:
                response = self._client.get(
                    url,
                    params=params,
                    headers={
                        "Authorization": auth_header,
                        "User-Agent": f"x-bookmark-digest/{__version__}",
                    },
                )
            except httpx.HTTPError as exc:
                transient_attempt += 1
                if transient_attempt >= 3:
                    safe = redact_secrets(str(exc), self._creds.secret_values())
                    raise TransientError(f"X API network failure after 3 attempts: {safe}") from exc
                self._sleep((2 ** (transient_attempt - 1)) + random.uniform(0, 0.5))
                continue

            status = response.status_code
            if status == 200:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise TransientError(f"X API returned invalid JSON: {exc}") from exc
                if not isinstance(data, dict):
                    raise TransientError("X API returned unexpected non-object JSON")
                return data

            detail = self._safe_error_detail(response)
            if status in (401, 403):
                raise AuthError(f"X API authentication failed ({status}): {detail}")
            if status == 402:
                raise CreditsDepletedError(
                    f"X API credits depleted (402): {detail}. "
                    "Top up credits in X Developer Console."
                )
            if status == 400 and has_pagination_token:
                raise InvalidPaginationTokenError(f"X API rejected pagination token: {detail}")
            if status == 429:
                reset_raw = response.headers.get("x-rate-limit-reset")
                reset_at = int(reset_raw) if reset_raw and reset_raw.isdigit() else None
                wait_seconds = (reset_at - self._now() + 1.0) if reset_at is not None else None
                if (
                    not rate_limit_retried
                    and wait_seconds is not None
                    and 0 < wait_seconds <= self._max_wait
                ):
                    rate_limit_retried = True
                    self._sleep(wait_seconds)
                    continue
                raise RateLimitedError(
                    f"X API rate limit exceeded (429): {detail}",
                    reset_at=reset_at,
                )
            if status >= 500:
                transient_attempt += 1
                if transient_attempt >= 3:
                    raise TransientError(
                        f"X API server error ({status}) after 3 attempts: {detail}"
                    )
                self._sleep((2 ** (transient_attempt - 1)) + random.uniform(0, 0.5))
                continue

            raise TransientError(f"Unexpected X API error ({status}): {detail}")

    def get_me(self) -> Author:
        payload = self._get("/2/users/me", {})
        data = payload.get("data") or {}
        if not data.get("id"):
            raise TransientError("X API /2/users/me returned no user id")
        return Author(
            id=str(data["id"]),
            username=str(data.get("username", "unknown")),
            name=str(data.get("name", data.get("username", "unknown"))),
        )

    def fetch_bookmarks_page(
        self,
        user_id: str,
        *,
        max_results: int,
        pagination_token: str | None = None,
        fetched_at: str,
    ) -> BookmarkPage:
        clamped = max(1, min(100, int(max_results)))
        params: dict[str, str] = {
            "max_results": str(clamped),
            "tweet.fields": BOOKMARK_TWEET_FIELDS,
            "expansions": BOOKMARK_EXPANSIONS,
            "user.fields": BOOKMARK_USER_FIELDS,
            "media.fields": BOOKMARK_MEDIA_FIELDS,
        }
        if pagination_token:
            params["pagination_token"] = pagination_token

        payload = self._get(
            f"/2/users/{user_id}/bookmarks",
            params,
            has_pagination_token=bool(pagination_token),
        )
        return normalize_bookmarks_response(payload, fetched_at=fetched_at)
