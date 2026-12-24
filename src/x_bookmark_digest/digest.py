"""Digest orchestration (`run_digest` and resumable per-chunk `run_send`)."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime

from x_bookmark_digest.errors import LlmItemError, LlmSystemError
from x_bookmark_digest.models import Bookmark, Entry
from x_bookmark_digest.reader import NullReader, Reader, ReadResult
from x_bookmark_digest.renderer import render_markdown, render_telegram_html, render_text
from x_bookmark_digest.sinks import Sink
from x_bookmark_digest.store import SqliteStore
from x_bookmark_digest.summariser import Summariser, SummaryResult


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_digest_id() -> str:
    """Generate a compact sortable digest identifier (UTC ms + random hex)."""
    ts_ms = int(time.time() * 1000)
    return f"{ts_ms:013d}_{secrets.token_hex(4)}"


@dataclass
class DigestBuildResult:
    enqueued: int = 0
    summarised: int = 0
    failed: int = 0
    skipped: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    ready_entries: list[Entry] = field(default_factory=list)
    ready_skipped: list[tuple[Bookmark, str]] = field(default_factory=list)


@dataclass
class SendResult:
    status: str  # "ok" | "empty"
    digest_id: str | None = None
    sink: str = ""
    chunks_sent: int = 0
    chunks_total: int = 0
    entries_count: int = 0
    skipped_count: int = 0


def _process_one(
    bm: Bookmark,
    reader: Reader,
    summariser: Summariser,
    *,
    run_reader: bool,
) -> tuple[Bookmark, ReadResult | None, SummaryResult | None, Exception | None]:
    read_res: ReadResult | None = None
    enriched = bm
    if run_reader and bm.article_text is None:
        try:
            read_res = reader.read(bm)
        except Exception:
            read_res = ReadResult(title=None, text=None, read_depth="partial")
        if read_res.text is not None:
            enriched = bm.model_copy(
                update={
                    "article_title": read_res.title,
                    "article_text": read_res.text,
                    "read_depth": read_res.read_depth,
                }
            )
    try:
        summ_res = summariser.summarise(enriched)
        return enriched, read_res, summ_res, None
    except Exception as exc:
        return enriched, read_res, None, exc


def run_digest(
    store: SqliteStore,
    summariser: Summariser,
    reader: Reader | None = None,
    *,
    include_existing: bool = False,
    max_attempts: int = 3,
    concurrency: int = 4,
    now_iso: str | None = None,
) -> DigestBuildResult:
    """Enqueue unread bookmarks, optionally read links, and summarise pending items.

    Never creates a `digests` delivery record; pure preparation step.
    Systemic LLM errors abort WITHOUT incrementing per-item attempts.
    """
    now = now_iso or _utc_now_iso()
    active_reader = reader or NullReader()
    run_reader = not isinstance(active_reader, NullReader)

    enqueued = store.enqueue_unread_for_digest(
        include_existing=include_existing,
        now_iso=now,
    )
    pending = store.list_pending_digest_bookmarks()

    result = DigestBuildResult(enqueued=enqueued)
    system_error: LlmSystemError | None = None

    item_errors_in_batch = 0
    last_item_error: str | None = None

    if pending:
        workers = max(1, min(concurrency, len(pending)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(_process_one, bm, active_reader, summariser, run_reader=run_reader)
                for bm in pending
            ]
            for fut in as_completed(futures):
                bm, read_res, summ_res, err = fut.result()
                if read_res is not None and read_res.text is not None:
                    store.update_bookmark_article(
                        bm.id, read_res.title, read_res.text, read_res.read_depth
                    )
                if isinstance(err, LlmSystemError):
                    if system_error is None:
                        system_error = err
                    continue
                if isinstance(err, LlmItemError):
                    item_errors_in_batch += 1
                    last_item_error = err.message
                    new_state = store.record_digest_item_failure(
                        bm.id,
                        err.message,
                        max_attempts=max_attempts,
                        now_iso=now,
                    )
                    if new_state == "skipped":
                        result.skipped += 1
                    else:
                        result.failed += 1
                    continue
                if err is not None:
                    if system_error is None:
                        system_error = LlmSystemError(str(err))
                    continue

                assert summ_res is not None
                store.mark_digest_item_summarised(bm.id, summ_res.entry, now_iso=now)
                result.summarised += 1
                result.input_tokens += summ_res.input_tokens
                result.output_tokens += summ_res.output_tokens

    # Circuit breaker: if a batch of >=3 items ALL failed with LlmItemError and 0 succeeded,
    # flag as systemic misconfiguration (e.g. bad MODEL returning 400 on every request).
    if (
        system_error is None
        and len(pending) >= 3
        and result.summarised == 0
        and item_errors_in_batch == len(pending)
    ):
        system_error = LlmSystemError(
            f"All {len(pending)} bookmarks failed LLM validation ({last_item_error}); "
            "check MODEL and OPENAI_BASE_URL configuration."
        )

    if system_error is not None:
        raise system_error

    entries, skipped = store.list_ready_for_delivery()
    result.ready_entries = entries
    result.ready_skipped = skipped
    return result


def render_for_format(
    fmt: str,
    entries: list[Entry],
    bookmarks: dict[str, Bookmark],
    *,
    skipped: list[tuple[Bookmark, str]],
    top_n: int,
    language: str,
) -> list[str]:
    if fmt == "telegram":
        return render_telegram_html(
            entries, bookmarks, skipped=skipped, top_n=top_n, language=language
        )
    if fmt in ("md", "file"):
        return render_markdown(entries, bookmarks, skipped=skipped, top_n=top_n, language=language)
    return render_text(entries, bookmarks, skipped=skipped, top_n=top_n, language=language)


def run_send(
    store: SqliteStore,
    *,
    sink_name: str,
    sink: Sink,
    language: str = "en",
    top_n: int = 10,
    now_iso: str | None = None,
    digest_id_fn: Callable[[], str] = generate_digest_id,
) -> SendResult:
    """Deliver pending digest chunks (resuming if unfinished) or build a new digest and send."""
    now = now_iso or _utc_now_iso()

    record = store.get_pending_digest(sink_name)
    if record is None:
        entries, skipped = store.list_ready_for_delivery()
        if not entries and not skipped:
            return SendResult(status="empty", sink=sink_name)

        bookmarks: dict[str, Bookmark] = {}
        for e in entries:
            bm = store.get_bookmark(e.bookmark_id)
            if bm is not None:
                bookmarks[e.bookmark_id] = bm
        for bm, _ in skipped:
            bookmarks[bm.id] = bm

        chunks = render_for_format(
            sink_name,
            entries,
            bookmarks,
            skipped=skipped,
            top_n=top_n,
            language=language,
        )
        record = store.create_pending_digest(
            digest_id=digest_id_fn(),
            created_at=now,
            language=language,
            sink=sink_name,
            entries=entries,
            skipped_ids=[bm.id for bm, _ in skipped],
            chunks=chunks,
        )

    chunks_sent = 0
    for msg in record.messages:
        if msg.delivered_at is not None:
            continue
        delivery = sink.deliver_chunk(msg.body, digest_id=record.id, seq=msg.seq)
        store.mark_chunk_delivered(record.id, msg.seq, now, remote_id=delivery.remote_id)
        chunks_sent += 1

    store.finalize_digest_delivered(record.id, now)
    return SendResult(
        status="ok",
        digest_id=record.id,
        sink=sink_name,
        chunks_sent=chunks_sent,
        chunks_total=len(record.messages),
        entries_count=len(record.entries),
        skipped_count=len(record.skipped_ids),
    )
