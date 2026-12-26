"""Regression tests for v0.3: entity decoding, compact MCP lists, Polish digest labels."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from x_bookmark_digest.config import load_config
from x_bookmark_digest.mcp_server import create_mcp_server
from x_bookmark_digest.models import Author, Bookmark, EmbeddedTweet, Entry, MediaItem
from x_bookmark_digest.renderer import render_markdown, render_telegram_html, render_text
from x_bookmark_digest.store import SqliteStore
from x_bookmark_digest.x_client import normalize_bookmarks_response

ALICE = Author(id="u1", username="alice", name="Alice")


def _bm(bid: str, text: str, quoted_text: str | None = None) -> Bookmark:
    quoted = None
    if quoted_text is not None:
        quoted = EmbeddedTweet(
            id="9",
            url="https://x.com/alice/status/9",
            author=ALICE,
            created_at="",
            text=quoted_text,
        )
    return Bookmark(
        id=bid,
        url=f"https://x.com/alice/status/{bid}",
        author=ALICE,
        created_at="2026-12-20T10:00:00Z",
        fetched_at="2026-12-23T10:00:00Z",
        text=text,
        quoted=quoted,
        media=[MediaItem(type="photo", url="https://pbs.twimg.com/x.jpg")],
        raw={"id": bid},
    )


def test_api_text_entities_are_decoded_exactly_once() -> None:
    payload = {
        "data": [
            {"id": "1", "author_id": "u1", "text": "S&amp;P 500 &gt; 7000, literal &amp;lt;"},
            {"id": "2", "author_id": "u1", "text": "x", "note_tweet": {"text": "R&amp;D"}},
        ]
    }
    page = normalize_bookmarks_response(payload, fetched_at="2026-12-23T10:00:00Z")
    assert [b.text for b in page.bookmarks] == ["S&P 500 > 7000, literal &lt;", "R&D"]


def test_v2_archive_is_decoded_once_and_reindexed(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    with SqliteStore(db) as store:
        store.upsert_bookmark(_bm("1", "S&amp;P 500 &amp;lt;", "R&amp;D"), anchored=True)
        store.upsert_bookmark(_bm("2", "plain"), anchored=True)
        store.mark_bookmarks(["1"], "read")
        store.set_meta("schema_version", "2")

    for _ in range(2):  # the second open must not decode again
        with SqliteStore(db) as store:
            assert store.get_meta("schema_version") == "3"
            bm = store.get_bookmark("1")
            assert bm is not None and bm.quoted is not None
            assert bm.text == "S&P 500 &lt;"
            assert bm.quoted.text == "R&D"
            assert bm.user_state == "read" and bm.anchored
            for query in ("S&P 500", "R&D"):
                items, total = store.search_bookmarks(query)
                assert ([b.id for b in items], total) == (["1"], 1)


def test_mcp_lists_are_compact_unless_full_is_requested(tmp_path: Path) -> None:
    cfg = load_config(
        env={"XDG_CONFIG_HOME": str(tmp_path / "c"), "XDG_DATA_HOME": str(tmp_path / "d")}
    )
    long_text = "nvidia " + "a" * 2000
    with SqliteStore(cfg.db_path) as store:
        store.upsert_bookmark(_bm("1", long_text, "q" * 900), anchored=True)
        store.upsert_bookmark(_bm("2", "nvidia short"), anchored=True)
    server = create_mcp_server(cfg)

    def call(tool: str, **args: object) -> dict[str, dict]:
        result = asyncio.run(server.call_tool(tool, args))
        return {i["id"]: i for i in json.loads(result.content[0].text)["items"]}

    for tool, args in (("list_bookmarks", {}), ("search_bookmarks", {"query": "nvidia"})):
        items = call(tool, **args)
        assert len(items["1"]["text"]) == 280 and items["1"]["text"].endswith("…")
        assert len(items["1"]["quoted"]["text"]) == 140
        assert items["1"]["truncated"] is True
        assert items["2"]["text"] == "nvidia short" and items["2"]["truncated"] is False
        assert items["1"]["media"] == [{"type": "photo", "alt_text": None}]
        assert call(tool, full=True, **args)["1"]["text"] == long_text


@pytest.mark.parametrize("render", [render_text, render_markdown, render_telegram_html])
def test_digest_labels_follow_language(render) -> None:  # type: ignore[no-untyped-def]
    bms = {b.id: b for b in (_bm("1", "a", "q"), _bm("2", "b"))}
    entries = [
        Entry(bookmark_id="1", summary="s1", why_it_matters="w", priority="high", tags=["t"]),
        Entry(bookmark_id="2", summary="s2", why_it_matters="w", priority="low"),
    ]
    skipped = [(_bm("3", "c"), "boom")]
    pl = "".join(render(entries, bms, skipped=skipped, language="pl"))
    en = "".join(render(entries, bms, skipped=skipped, language="en"))

    for label in ("Przegląd zakładek z X", "WYSOKI", "cytuje @alice", "Dlaczego ważne:"):
        assert label in pl and label not in en
    assert "podsumowane: 2, nieprzetworzone: 1" in pl and "Pozostałe" in pl
    for label in ("X Bookmarks Digest", "HIGH", "quotes @alice", "Why:", "Unprocessed", "More"):
        assert label in en and label not in pl
    assert "(2 summarised, 1 unprocessed)" in en
