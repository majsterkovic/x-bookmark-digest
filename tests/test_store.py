"""Tests for SQLite + FTS5 archive store, Polish search, escaping, and locking."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from x_bookmark_digest.errors import LockedError
from x_bookmark_digest.lock import file_lock
from x_bookmark_digest.models import Author, Bookmark, EmbeddedTweet, MediaItem
from x_bookmark_digest.store import SqliteStore


def _make_bookmark(
    bid: str,
    *,
    text: str = "Hello world",
    username: str = "alice",
    created_at: str = "2026-12-20T10:00:00Z",
    fetched_at: str = "2026-12-23T10:00:00Z",
    sync_seq: int = 1,
    quoted: EmbeddedTweet | None = None,
    replied_to: EmbeddedTweet | None = None,
    media: list[MediaItem] | None = None,
    links: list[str] | None = None,
    x_article: dict | None = None,
) -> Bookmark:
    return Bookmark(
        id=bid,
        url=f"https://x.com/{username}/status/{bid}",
        author=Author(id=f"u_{username}", username=username, name=username.title()),
        created_at=created_at,
        fetched_at=fetched_at,
        sync_seq=sync_seq,
        text=text,
        quoted=quoted,
        replied_to=replied_to,
        x_article=x_article,
        links=links or [],
        media=media or [],
        conversation_id=bid,
        referenced=[],
        user_state="unread",
        anchored=False,
        raw={"id": bid, "secret_debug": True},
    )


def test_store_creates_file_with_0600_permissions_and_schema_version(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "state.db"
    with SqliteStore(db_path) as store:
        assert store.get_meta("schema_version") == "2"
        assert store.count_bookmarks() == 0

    mode = stat.S_IMODE(db_path.stat().st_mode)
    assert mode == 0o600


def test_upsert_does_not_overwrite_user_state_or_anchored_on_duplicate() -> None:
    with SqliteStore(":memory:") as store:
        b1 = _make_bookmark("100", text="First", sync_seq=10)
        inserted, was_anchored = store.upsert_bookmark(b1, initial_state="unread", anchored=True)
        assert inserted is True
        assert was_anchored is False

        store.mark_bookmarks(["100"], "read")

        # Duplicate sync sees existing bookmark
        b1_again = _make_bookmark("100", text="First", sync_seq=99)
        inserted2, was_anchored2 = store.upsert_bookmark(
            b1_again, initial_state="unread", anchored=False
        )
        assert inserted2 is False
        assert was_anchored2 is True

        loaded = store.get_bookmark("100")
        assert loaded is not None
        assert loaded.user_state == "read"
        assert loaded.anchored is True
        assert loaded.sync_seq == 10


def test_public_dict_excludes_raw_and_anchored() -> None:
    b = _make_bookmark("101")
    pub = b.to_public_dict()
    assert "raw" not in pub
    assert "anchored" not in pub
    assert pub["id"] == "101"
    assert pub["author"]["username"] == "alice"


def test_list_bookmarks_supports_filtering_sorting_and_pagination() -> None:
    with SqliteStore(":memory:") as store:
        store.upsert_bookmark(
            _make_bookmark(
                "1",
                username="alice",
                created_at="2026-12-01T00:00:00Z",
                fetched_at="2026-12-23T12:00:00Z",
                sync_seq=30,
            ),
            initial_state="unread",
        )
        store.upsert_bookmark(
            _make_bookmark(
                "2",
                username="bob",
                created_at="2026-12-22T00:00:00Z",
                fetched_at="2026-12-23T11:00:00Z",
                sync_seq=20,
            ),
            initial_state="read",
        )
        store.upsert_bookmark(
            _make_bookmark(
                "3",
                username="alice",
                created_at="2026-12-15T00:00:00Z",
                fetched_at="2026-12-22T10:00:00Z",
                sync_seq=10,
            ),
            initial_state="archived",
        )

        # Default: state=all, sort=fetched (sync_seq DESC)
        items, total = store.list_bookmarks()
        assert total == 3
        assert [i.id for i in items] == ["1", "2", "3"]

        # Sort by created_at DESC
        items_created, _ = store.list_bookmarks(sort="created")
        assert [i.id for i in items_created] == ["2", "3", "1"]

        # Filter by author & since (fetched_at)
        items_filtered, total_f = store.list_bookmarks(author="alice", since="2026-12-23T00:00:00Z")
        assert total_f == 1
        assert [i.id for i in items_filtered] == ["1"]

        # Filter by created_since
        items_cs, total_cs = store.list_bookmarks(created_since="2026-12-10T00:00:00Z")
        assert total_cs == 2
        assert {i.id for i in items_cs} == {"2", "3"}

        # Filter by state
        items_unread, total_u = store.list_bookmarks(state="unread")
        assert total_u == 1
        assert [i.id for i in items_unread] == ["1"]


def test_fts5_handles_polish_diacritics_including_l_stroke_and_special_chars() -> None:
    with SqliteStore(":memory:") as store:
        quoted = EmbeddedTweet(
            id="q1",
            url="https://x.com/dan/status/q1",
            author=Author(id="u_dan", username="dan", name="Dan"),
            created_at="2026-12-10T00:00:00Z",
            text="Świetna analiza półprzewodników i spółek giełdowych",
        )
        replied = EmbeddedTweet(
            id="r1",
            url="https://x.com/eva/status/r1",
            author=Author(id="u_eva", username="eva", name="Eva"),
            created_at="2026-12-11T00:00:00Z",
            text="Porównanie kompilatorów C++ i gpt-4o w produkcji",
        )
        store.upsert_bookmark(
            _make_bookmark(
                "200",
                text="Łódź i źródło wiedzy o lokalnych modelach",
                quoted=quoted,
                replied_to=replied,
                media=[
                    MediaItem(
                        type="photo",
                        url="https://pbs.twimg.com/a.jpg",
                        alt_text="Wykres marży NVIDIA",
                    )
                ],
                links=["https://example.com/benchmark-qlora"],
                sync_seq=1,
            )
        )

        # Polish ł -> l folding both ways
        res_lodz, _ = store.search_bookmarks("lodz")
        assert [b.id for b in res_lodz] == ["200"]
        res_pol, _ = store.search_bookmarks("polprzewodnikow")
        assert [b.id for b in res_pol] == ["200"]
        res_spolek, _ = store.search_bookmarks("spolek gieldowych")
        assert [b.id for b in res_spolek] == ["200"]

        # Special characters like C++ and gpt-4o must not crash FTS5
        res_cpp, _ = store.search_bookmarks("C++")
        assert [b.id for b in res_cpp] == ["200"]
        res_gpt, _ = store.search_bookmarks("gpt-4o")
        assert [b.id for b in res_gpt] == ["200"]

        # Media alt_text and links are indexed
        res_alt, _ = store.search_bookmarks("marzy NVIDIA")
        assert [b.id for b in res_alt] == ["200"]
        res_link, _ = store.search_bookmarks("benchmark-qlora")
        assert [b.id for b in res_link] == ["200"]


def test_mark_bookmarks_reports_updated_and_not_found() -> None:
    with SqliteStore(":memory:") as store:
        store.upsert_bookmark(_make_bookmark("10"))
        updated, missing = store.mark_bookmarks(["10", "999"], "archived")
        assert updated == ["10"]
        assert missing == ["999"]
        assert store.counts_by_state() == {"unread": 0, "read": 0, "archived": 1}


def test_daily_read_budget_counter_in_meta() -> None:
    with SqliteStore(":memory:") as store:
        assert store.get_daily_reads("2026-12-23") == 0
        assert store.increment_daily_reads("2026-12-23", 15) == 15
        assert store.increment_daily_reads("2026-12-23", 25) == 40
        assert store.get_daily_reads("2026-12-23") == 40
        assert store.get_daily_reads("2026-12-24") == 0


def test_file_lock_blocks_concurrent_acquisition(tmp_path: Path) -> None:
    lock_path = tmp_path / "sync.lock"
    with file_lock(lock_path):
        with pytest.raises(LockedError) as exc_info:
            with file_lock(lock_path):
                pass
        assert exc_info.value.exit_code == 8
    # Re-acquiring after release succeeds
    with file_lock(lock_path):
        pass
