"""Gap-free incremental sync engine with read budgets and small first page."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from x_bookmark_digest.errors import (
    BudgetExceededError,
    CreditsDepletedError,
    FirstRunRequiredError,
    RateLimitedError,
    TransientError,
)
from x_bookmark_digest.models import UserState
from x_bookmark_digest.store import SqliteStore
from x_bookmark_digest.x_client import BookmarkSource, InvalidPaginationTokenError

EST_COST_PER_READ_USD = 0.001
_SEQ_STRIDE = 100_000
_MAX_CONSECUTIVE_EMPTY_PAGES = 5


@dataclass(frozen=True)
class SyncOptions:
    initial_page_size: int = 15
    max_reads: int = 100
    daily_max_reads: int = 500
    stop_after_known: int = 10
    full: bool = False
    limit: int | None = None
    seed: bool = False
    max_reads_explicit: bool = False


@dataclass
class SyncResult:
    complete: bool
    gap_open: bool
    new_ids: list[str] = field(default_factory=list)
    reads_used: int = 0
    daily_reads_used: int = 0
    daily_reads_limit: int = 500
    est_x_cost_usd: float = 0.0

    def to_data_dict(self) -> dict[str, object]:
        return {
            "complete": self.complete,
            "gap_open": self.gap_open,
            "new_ids": self.new_ids,
            "reads_used": self.reads_used,
            "daily_reads_used": self.daily_reads_used,
            "daily_reads_limit": self.daily_reads_limit,
            "est_x_cost_usd": self.est_x_cost_usd,
        }


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_sync(
    store: SqliteStore,
    source: BookmarkSource,
    *,
    options: SyncOptions | None = None,
    now_iso: str | None = None,
) -> SyncResult:
    """Execute a gap-free, budget-controlled bookmark sync into `store`."""
    opts = options or SyncOptions()
    now = now_iso or _utc_now_iso()
    today = now[:10]

    is_empty_db = store.count_bookmarks() == 0
    has_explicit_cold_mode = opts.full or opts.seed or (opts.limit is not None)
    if is_empty_db and not has_explicit_cold_mode:
        raise FirstRunRequiredError(
            "Archive is empty. Choose an explicit initial sync mode: "
            "--full (import full available history, up to ~800 bookmarks ≈ $0.80), "
            "--limit N (import newest N as baseline), or "
            "--seed [--limit N] (import baseline marked as read)."
        )

    daily_used = store.get_daily_reads(today)
    if daily_used >= opts.daily_max_reads:
        raise BudgetExceededError(
            f"Daily X API read budget exhausted ({daily_used}/{opts.daily_max_reads}). "
            "Increase DAILY_MAX_READS or wait until tomorrow (UTC)."
        )

    # Resolve & cache X user_id so normal sync does not spend a /2/users/me call every time.
    user_id = store.get_meta("x_user_id")
    if not user_id:
        me = source.get_me()
        user_id = me.id
        store.set_meta("x_user_id", user_id)
        store.set_meta("x_username", me.username)

    gap_open_before = store.get_meta("gap_open") == "1"
    saved_token = store.get_meta("incomplete_next_token") or None
    saved_mode = store.get_meta("incomplete_mode") or ""
    saved_initial_state = store.get_meta("incomplete_initial_state") or ""

    # Baseline --limit N ONLY applies to a genuinely empty DB!
    # On a non-empty DB, --limit N acts strictly as a read cap (never closes a gap).
    is_baseline_limit = is_empty_db and (opts.limit is not None)

    resuming_token = bool(gap_open_before and saved_token and not is_baseline_limit)
    resuming_bulk = resuming_token and saved_mode in ("full", "seed")

    if resuming_token and saved_initial_state in ("unread", "read"):
        initial_state: UserState = saved_initial_state  # type: ignore[assignment]
    else:
        initial_state = "read" if opts.seed else "unread"

    active_mode = (
        saved_mode
        if resuming_token and saved_mode
        else ("seed" if opts.seed else ("full" if opts.full else "incremental"))
    )
    ignore_anchored_stop = opts.full or opts.seed or resuming_bulk

    # Determine run read cap:
    if opts.limit is not None:
        run_cap: int | None = opts.limit
    elif (opts.full or opts.seed or resuming_bulk) and not opts.max_reads_explicit:
        run_cap = None
    else:
        run_cap = opts.max_reads

    # Small baseline protection: if DB has fewer anchored bookmarks than STOP_AFTER_KNOWN,
    # stop once all anchored bookmarks have been matched instead of pulling ancient history.
    anchored_count = store.count_anchored_bookmarks()
    effective_stop = (
        min(opts.stop_after_known, anchored_count) if anchored_count > 0 else opts.stop_after_known
    )

    pagination_token: str | None = saved_token if resuming_token else None
    if resuming_token:
        saved_seq = store.get_meta("incomplete_next_seq")
        seq_cursor = (
            int(saved_seq)
            if saved_seq and saved_seq.isdigit()
            else (store.max_sync_seq() + _SEQ_STRIDE)
        )
    else:
        seq_cursor = store.max_sync_seq() + _SEQ_STRIDE

    reads_used = 0
    new_ids: list[str] = []
    consecutive_known_anchored = 0
    consecutive_empty_pages = 0
    page_index = 0
    complete = False
    next_token_to_save: str | None = pagination_token

    def _save_gap_state() -> None:
        store.set_meta("gap_open", "1")
        store.set_meta("incomplete_next_token", next_token_to_save or "")
        store.set_meta("incomplete_next_seq", str(seq_cursor))
        store.set_meta("incomplete_initial_state", initial_state)
        store.set_meta("incomplete_mode", active_mode)

    try:
        while True:
            daily_remaining = opts.daily_max_reads - daily_used
            if daily_remaining <= 0:
                break
            if run_cap is not None:
                run_remaining = run_cap - reads_used
                if run_remaining <= 0:
                    break
            else:
                run_remaining = daily_remaining

            if (
                page_index == 0
                and not resuming_token
                and not opts.full
                and not opts.seed
                and not is_baseline_limit
            ):
                page_target = opts.initial_page_size
            else:
                page_target = 100

            page_size = min(page_target, run_remaining, daily_remaining)
            if page_size <= 0:
                break

            try:
                page = source.fetch_bookmarks_page(
                    user_id,
                    max_results=page_size,
                    pagination_token=pagination_token,
                    fetched_at=now,
                )
            except InvalidPaginationTokenError:
                if resuming_token and pagination_token is not None:
                    resuming_token = False
                    pagination_token = None
                    next_token_to_save = None
                    seq_cursor = store.max_sync_seq() + _SEQ_STRIDE
                    page_index = 0
                    continue
                raise

            page_index += 1
            if page.raw_count > 0:
                reads_used += page.raw_count
                daily_used = store.increment_daily_reads(today, page.raw_count)

            hit_stop_boundary = False
            if not page.bookmarks:
                consecutive_empty_pages += 1
            else:
                consecutive_empty_pages = 0

            for bm in page.bookmarks:
                bm_with_seq = bm.model_copy(update={"sync_seq": seq_cursor})
                inserted, was_anchored = store.upsert_bookmark(
                    bm_with_seq,
                    initial_state=initial_state,
                    anchored=False,
                )
                if inserted:
                    new_ids.append(bm.id)
                    seq_cursor -= 1
                    consecutive_known_anchored = 0
                else:
                    existing = store.get_bookmark(bm.id)
                    if existing is not None and not was_anchored:
                        seq_cursor = min(seq_cursor, existing.sync_seq - 1)
                    if was_anchored and not ignore_anchored_stop:
                        consecutive_known_anchored += 1
                        if consecutive_known_anchored >= effective_stop:
                            hit_stop_boundary = True
                            break

            pagination_token = page.next_token
            next_token_to_save = pagination_token

            if hit_stop_boundary or pagination_token is None:
                complete = True
                break

            if consecutive_empty_pages >= _MAX_CONSECUTIVE_EMPTY_PAGES:
                # Defensive exit if X returns endless empty pages with tokens; keep gap open.
                break

            if is_baseline_limit and reads_used >= (opts.limit or 0):
                complete = True
                break

    except CreditsDepletedError:
        store.set_meta("last_402_at", now)
        store.set_meta("last_sync_at", now)
        if reads_used > 0 or gap_open_before:
            _save_gap_state()
        raise
    except (RateLimitedError, TransientError):
        store.set_meta("last_sync_at", now)
        if reads_used > 0 or gap_open_before:
            _save_gap_state()
        raise

    store.set_meta("last_sync_at", now)
    if complete:
        store.anchor_all_and_close_gap(now)
        gap_open = False
    else:
        _save_gap_state()
        gap_open = True

    return SyncResult(
        complete=complete,
        gap_open=gap_open,
        new_ids=new_ids,
        reads_used=reads_used,
        daily_reads_used=daily_used,
        daily_reads_limit=opts.daily_max_reads,
        est_x_cost_usd=round(reads_used * EST_COST_PER_READ_USD, 6),
    )
