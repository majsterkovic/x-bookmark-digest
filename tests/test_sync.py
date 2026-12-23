"""Tests for gap-free incremental sync, small first page, budgets, and cold start."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from x_bookmark_digest.errors import (
    BudgetExceededError,
    CreditsDepletedError,
    FirstRunRequiredError,
)
from x_bookmark_digest.models import Author, Bookmark
from x_bookmark_digest.store import SqliteStore
from x_bookmark_digest.sync import SyncOptions, run_sync
from x_bookmark_digest.x_client import BookmarkPage, InvalidPaginationTokenError


def _bm(bid: str, *, created_at: str = "2026-12-20T00:00:00Z") -> Bookmark:
    return Bookmark(
        id=bid,
        url=f"https://x.com/alice/status/{bid}",
        author=Author(id="u1", username="alice", name="Alice"),
        created_at=created_at,
        fetched_at="2026-12-23T00:00:00Z",
        text=f"Bookmark {bid}",
        raw={"id": bid},
    )


@dataclass
class FixtureSource:
    """In-memory paginated BookmarkSource simulating X saved-order bookmarks."""

    items: list[Bookmark]
    me: Author = field(default_factory=lambda: Author(id="u_me", username="me", name="Me"))
    me_calls: int = 0
    requested_page_sizes: list[int] = field(default_factory=list)
    reject_tokens: set[str] = field(default_factory=set)
    fail_on_page: int | None = None
    _call_count: int = 0

    def get_me(self) -> Author:
        self.me_calls += 1
        return self.me

    def fetch_bookmarks_page(
        self,
        user_id: str,
        *,
        max_results: int,
        pagination_token: str | None = None,
        fetched_at: str,
    ) -> BookmarkPage:
        self._call_count += 1
        if self.fail_on_page is not None and self._call_count == self.fail_on_page:
            raise CreditsDepletedError("402 credits depleted")
        if pagination_token and pagination_token in self.reject_tokens:
            raise InvalidPaginationTokenError("token expired")

        self.requested_page_sizes.append(max_results)
        offset = int(pagination_token.split(":")[1]) if pagination_token else 0
        slice_items = [
            b.model_copy(update={"fetched_at": fetched_at})
            for b in self.items[offset : offset + max_results]
        ]
        next_offset = offset + len(slice_items)
        next_tok = f"off:{next_offset}" if next_offset < len(self.items) else None
        return BookmarkPage(
            bookmarks=slice_items,
            next_token=next_tok,
            raw_count=len(slice_items),
        )


def test_first_run_on_empty_db_requires_explicit_mode() -> None:
    source = FixtureSource(items=[_bm(str(i)) for i in range(25)])
    with SqliteStore(":memory:") as store:
        with pytest.raises(FirstRunRequiredError) as exc_info:
            run_sync(store, source, now_iso="2026-12-23T10:00:00Z")
        assert exc_info.value.exit_code == 2
        assert source.requested_page_sizes == []


def test_empty_incremental_sync_uses_small_first_page_and_caches_user_id() -> None:
    items = [_bm(f"b{i}") for i in range(50)]
    source = FixtureSource(items=items)

    with SqliteStore(":memory:") as store:
        # Initial baseline with --limit 25
        res1 = run_sync(
            store,
            source,
            options=SyncOptions(limit=25, initial_page_size=15, stop_after_known=10),
            now_iso="2026-12-23T10:00:00Z",
        )
        assert res1.complete is True
        assert res1.gap_open is False
        assert len(res1.new_ids) == 25
        assert source.me_calls == 1

        # Next sync with 0 new bookmarks -> ONLY reads small first page (15),
        # and reuses cached x_user_id without calling get_me again.
        source.requested_page_sizes.clear()
        res2 = run_sync(
            store,
            source,
            options=SyncOptions(initial_page_size=15, max_reads=100, stop_after_known=10),
            now_iso="2026-12-23T11:00:00Z",
        )
        assert source.me_calls == 1
        assert source.requested_page_sizes == [15]
        assert res2.reads_used == 15
        assert res2.new_ids == []
        assert res2.complete is True


def test_gap_free_sync_recovers_remaining_40_when_100_new_hit_max_reads_60() -> None:
    """Reproduces Claude's exact critical scenario: 100 new bookmarks with MAX_READS=60."""
    old_items = [_bm(f"old_{i}") for i in range(20)]
    source = FixtureSource(items=list(old_items))

    with SqliteStore(":memory:") as store:
        # Baseline complete sync of 20 old bookmarks
        run_sync(
            store,
            source,
            options=SyncOptions(full=True, stop_after_known=10),
            now_iso="2026-12-22T10:00:00Z",
        )
        assert store.count_bookmarks() == 20

        # 100 new bookmarks arrive on top of old_0..old_19
        new_items = [_bm(f"new_{i}") for i in range(100)]
        source.items = new_items + old_items

        # Run 1: capped at MAX_READS=60 -> saves new_0..new_59 as unanchored, marks gap_open=True
        res1 = run_sync(
            store,
            source,
            options=SyncOptions(
                initial_page_size=15, max_reads=60, daily_max_reads=500, stop_after_known=10
            ),
            now_iso="2026-12-23T10:00:00Z",
        )
        assert res1.complete is False
        assert res1.gap_open is True
        assert res1.reads_used == 60
        assert len(res1.new_ids) == 60
        assert store.count_bookmarks() == 80

        # Run 2: resumes from saved token, fetches missing new_60..new_99
        # and hits 10 old anchored -> closes gap!
        res2 = run_sync(
            store,
            source,
            options=SyncOptions(
                initial_page_size=15, max_reads=100, daily_max_reads=500, stop_after_known=10
            ),
            now_iso="2026-12-23T10:05:00Z",
        )
        assert res2.complete is True
        assert res2.gap_open is False
        assert len(res2.new_ids) == 40
        assert store.count_bookmarks() == 120

        # Verify order: new_0 is first, new_59 before new_60, new_99 before old_0
        listed, total = store.list_bookmarks(limit=120)
        assert total == 120
        assert listed[0].id == "new_0"
        assert listed[59].id == "new_59"
        assert listed[60].id == "new_60"
        assert listed[99].id == "new_99"
        assert listed[100].id == "old_0"


def test_gap_recovery_falls_back_to_full_scan_when_saved_token_expires() -> None:
    old_items = [_bm(f"old_{i}") for i in range(15)]
    new_items = [_bm(f"new_{i}") for i in range(30)]
    source = FixtureSource(items=list(old_items))

    with SqliteStore(":memory:") as store:
        run_sync(
            store,
            source,
            options=SyncOptions(full=True, stop_after_known=5),
            now_iso="2026-12-22T10:00:00Z",
        )

        source.items = new_items + old_items
        res1 = run_sync(
            store,
            source,
            options=SyncOptions(initial_page_size=10, max_reads=20, stop_after_known=5),
            now_iso="2026-12-23T10:00:00Z",
        )
        assert res1.gap_open is True
        saved_token = store.get_meta("incomplete_next_token")
        assert saved_token

        # Expire that token -> Run 2 falls back to top scan,
        # skips unanchored new_0..19, and fetches new_20..29!
        source.reject_tokens.add(saved_token)
        res2 = run_sync(
            store,
            source,
            options=SyncOptions(initial_page_size=10, max_reads=100, stop_after_known=5),
            now_iso="2026-12-23T11:00:00Z",
        )
        assert res2.complete is True
        assert res2.gap_open is False
        assert len(res2.new_ids) == 10
        assert store.count_bookmarks() == 45


def test_seed_mode_marks_baseline_as_read_and_visible_in_default_list() -> None:
    source = FixtureSource(items=[_bm(f"s{i}") for i in range(12)])
    with SqliteStore(":memory:") as store:
        res = run_sync(
            store,
            source,
            options=SyncOptions(seed=True, limit=10),
            now_iso="2026-12-23T10:00:00Z",
        )
        assert res.complete is True
        assert store.counts_by_state() == {"unread": 0, "read": 10, "archived": 0}
        # Default list (state="all") is NOT empty
        items, total = store.list_bookmarks()
        assert total == 10
        assert len(items) == 10


def test_daily_read_budget_blocks_api_call_when_exhausted() -> None:
    source = FixtureSource(items=[_bm("1")])
    with SqliteStore(":memory:") as store:
        store.increment_daily_reads("2026-12-23", 500)
        with pytest.raises(BudgetExceededError) as exc_info:
            run_sync(
                store,
                source,
                options=SyncOptions(full=True, daily_max_reads=500),
                now_iso="2026-12-23T12:00:00Z",
            )
        assert exc_info.value.exit_code == 5
        assert source.requested_page_sizes == []


def test_402_mid_sync_records_last_402_and_gap_open() -> None:
    source = FixtureSource(items=[_bm(f"x{i}") for i in range(120)], fail_on_page=2)
    with SqliteStore(":memory:") as store:
        with pytest.raises(CreditsDepletedError):
            run_sync(
                store,
                source,
                options=SyncOptions(full=True),
                now_iso="2026-12-23T12:00:00Z",
            )
        assert store.get_meta("last_402_at") == "2026-12-23T12:00:00Z"
        assert store.get_meta("gap_open") == "1"
