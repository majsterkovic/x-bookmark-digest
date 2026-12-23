"""Tests for OAuth 1.0a signing, XApiSource normalization, and HTTP error handling."""

from __future__ import annotations

import httpx
import pytest

from x_bookmark_digest.config import XCredentials
from x_bookmark_digest.errors import (
    AuthError,
    CreditsDepletedError,
    RateLimitedError,
    TransientError,
)
from x_bookmark_digest.x_client import (
    InvalidPaginationTokenError,
    XApiSource,
    build_oauth1_header,
    pct_encode,
)


def _creds() -> XCredentials:
    return XCredentials(
        consumer_key="ck-test",
        consumer_secret="cs-test-secret",
        access_token="at-test",
        access_token_secret="ats-test-secret",
    )


def test_oauth1_signature_matches_rfc5849_vector() -> None:
    header = build_oauth1_header(
        method="GET",
        url="http://photos.example.net/photos",
        query_params={"file": "vacation.jpg", "size": "original"},
        consumer_key="dpf43f3p2l4k3l03",
        consumer_secret="kd94hf93k423kf44",
        access_token="nnch734d00sl2jdk",
        access_token_secret="pfkkdhi9sl3r4s00",
        nonce="kllo9940pd9333jh",
        timestamp="1191242096",
    )
    expected = pct_encode("tR3+Ty81lMeYAr/Fid0kMTYa/WM=")
    assert f'oauth_signature="{expected}"' in header


def test_fetch_page_normalizes_note_tweet_quoted_replied_media_links_and_article() -> None:
    captured_params: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"].startswith("OAuth ")
        for k, v in request.url.params.multi_items():
            captured_params[k] = v
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "1001",
                        "text": "Truncated...",
                        "author_id": "u1",
                        "created_at": "2026-12-23T18:00:00.000Z",
                        "conversation_id": "1000",
                        "note_tweet": {
                            "text": "Full long note tweet text with details",
                            "entities": {
                                "urls": [
                                    {"expanded_url": "https://example.com/report"},
                                    {"expanded_url": "https://x.com/alice/status/1001"},
                                    {"expanded_url": "https://t.co/short"},
                                ]
                            },
                        },
                        "referenced_tweets": [
                            {"type": "quoted", "id": "2002"},
                            {"type": "replied_to", "id": "3003"},
                        ],
                        "attachments": {"media_keys": ["m1"]},
                        "article": {"title": "Deep Dive X Article"},
                    }
                ],
                "includes": {
                    "users": [
                        {"id": "u1", "username": "alice", "name": "Alice A"},
                        {"id": "u2", "username": "bob", "name": "Bob B"},
                        {"id": "u3", "username": "carol", "name": "Carol C"},
                    ],
                    "tweets": [
                        {
                            "id": "2002",
                            "author_id": "u2",
                            "created_at": "2026-12-22T10:00:00.000Z",
                            "text": "Short quoted",
                            "note_tweet": {"text": "Full quoted note text"},
                        },
                        {
                            "id": "3003",
                            "author_id": "u3",
                            "created_at": "2026-12-23T17:55:00.000Z",
                            "text": "Parent thread tweet",
                        },
                    ],
                    "media": [
                        {
                            "media_key": "m1",
                            "type": "photo",
                            "url": "https://pbs.twimg.com/img.png",
                            "alt_text": "Architecture diagram",
                        }
                    ],
                },
                "meta": {"next_token": "tok_next", "result_count": 1},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = XApiSource(_creds(), client=client)

    page = source.fetch_bookmarks_page("u1", max_results=15, fetched_at="2026-12-23T20:00:00Z")

    assert "article" in captured_params["tweet.fields"]
    assert "referenced_tweets.id" in captured_params["expansions"]
    assert "attachments.media_keys" in captured_params["expansions"]
    assert page.next_token == "tok_next"
    assert page.raw_count == 1

    bm = page.bookmarks[0]
    assert bm.id == "1001"
    assert bm.text == "Full long note tweet text with details"
    assert bm.author.username == "alice"
    assert bm.links == ["https://example.com/report"]
    assert bm.quoted is not None
    assert bm.quoted.text == "Full quoted note text"
    assert bm.quoted.author.username == "bob"
    assert bm.replied_to is not None
    assert bm.replied_to.text == "Parent thread tweet"
    assert bm.replied_to.author.username == "carol"
    assert len(bm.media) == 1
    assert bm.media[0].alt_text == "Architecture diagram"
    assert bm.x_article == {"title": "Deep Dive X Article"}


def test_402_credits_depleted_fails_immediately_without_retries() -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(402, json={"detail": "credits depleted"})

    source = XApiSource(
        _creds(),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(CreditsDepletedError) as exc_info:
        source.fetch_bookmarks_page("u1", max_results=10, fetched_at="2026-12-23T20:00:00Z")

    assert calls == 1
    assert exc_info.value.exit_code == 4
    assert "cs-test-secret" not in exc_info.value.message


def test_401_raises_auth_error_without_retries() -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={"title": "Unauthorized"})

    source = XApiSource(
        _creds(),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(AuthError) as exc_info:
        source.get_me()

    assert calls == 1
    assert exc_info.value.exit_code == 3


def test_429_waits_when_within_max_wait_and_raises_when_too_long() -> None:
    slept: list[float] = []
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"x-rate-limit-reset": "1030"})
        return httpx.Response(
            200, json={"data": {"id": "u1", "username": "alice", "name": "Alice"}}
        )

    source = XApiSource(
        _creds(),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_wait=60,
        now_fn=lambda: 1000.0,
        sleep_fn=slept.append,
    )
    me = source.get_me()
    assert me.id == "u1"
    assert calls == 2
    assert slept == [31.0]

    # Now test when reset exceeds max_wait
    def handler_long(_: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"x-rate-limit-reset": "2000"})

    source2 = XApiSource(
        _creds(),
        client=httpx.Client(transport=httpx.MockTransport(handler_long)),
        max_wait=60,
        now_fn=lambda: 1000.0,
        sleep_fn=slept.append,
    )
    with pytest.raises(RateLimitedError) as exc_info:
        source2.get_me()
    assert exc_info.value.reset_at == 2000


def test_5xx_retries_3_times_then_raises_transient_error() -> None:
    calls = 0
    slept: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, json={"title": "Service Unavailable"})

    source = XApiSource(
        _creds(),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=slept.append,
    )
    with pytest.raises(TransientError):
        source.get_me()

    assert calls == 3
    assert len(slept) == 2


def test_400_with_pagination_token_raises_invalid_token_error() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"detail": "Invalid pagination_token"})

    source = XApiSource(
        _creds(),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(InvalidPaginationTokenError):
        source.fetch_bookmarks_page(
            "u1",
            max_results=10,
            pagination_token="expired_tok",
            fetched_at="2026-12-23T20:00:00Z",
        )
