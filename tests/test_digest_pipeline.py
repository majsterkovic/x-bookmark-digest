"""Tests for renderers, Telegram HTML chunking, sinks, and resumable digest delivery."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from x_bookmark_digest.config import TelegramConfig
from x_bookmark_digest.digest import run_digest, run_send
from x_bookmark_digest.errors import DeliveryError, LlmItemError, LlmSystemError
from x_bookmark_digest.models import Author, Bookmark, Entry
from x_bookmark_digest.reader import NullReader
from x_bookmark_digest.renderer import render_markdown, render_telegram_html, sort_entries
from x_bookmark_digest.sinks import DeliveryResult, FileSink, TelegramSink
from x_bookmark_digest.store import SqliteStore
from x_bookmark_digest.summariser import SummaryResult


def _bm(
    bid: str, *, created_at: str = "2026-12-23T10:00:00Z", text: str = "Hello <script>"
) -> Bookmark:
    return Bookmark(
        id=bid,
        url=f"https://x.com/alice/status/{bid}",
        author=Author(id="u1", username="alice", name="Alice"),
        created_at=created_at,
        fetched_at="2026-12-23T12:00:00Z",
        sync_seq=int(bid) if bid.isdigit() else 1,
        text=text,
        raw={"id": bid},
    )


def _entry(bid: str, *, priority: str = "medium", summary: str = "Summary.") -> Entry:
    return Entry(
        bookmark_id=bid,
        summary=summary,
        why_it_matters="Important insight.",
        priority=priority,  # type: ignore[arg-type]
        tags=["tech"],
        related=[],
        read_depth="partial",
        article_used=False,
    )


def test_sort_entries_is_deterministic_by_priority_created_at_and_id() -> None:
    bms = {
        "1": _bm("1", created_at="2026-12-20T00:00:00Z"),
        "2": _bm("2", created_at="2026-12-22T00:00:00Z"),
        "3": _bm("3", created_at="2026-12-22T00:00:00Z"),
        "4": _bm("4", created_at="2026-12-23T00:00:00Z"),
    }
    entries = [
        _entry("4", priority="low"),
        _entry("1", priority="high"),
        _entry("2", priority="medium"),
        _entry("3", priority="medium"),
    ]
    ordered = sort_entries(entries, bms)
    assert [e.bookmark_id for e in ordered] == ["1", "3", "2", "4"]


def test_telegram_html_renderer_escapes_html_and_splits_under_4096_chars() -> None:
    bms = {str(i): _bm(str(i)) for i in range(25)}
    entries = [
        _entry(
            str(i),
            priority="high" if i < 10 else "low",
            summary=f"Entry {i} <script>alert(1)</script> & " + ("x" * 260),
        )
        for i in range(25)
    ]
    skipped = [(_bm("99"), "bad json <err>")]

    chunks = render_telegram_html(
        entries,
        bms,
        skipped=skipped,
        top_n=10,
        language="en",
        max_len=4096,
    )
    assert len(chunks) >= 2
    for chunk in chunks:
        assert len(chunk) <= 4096
        assert "<script>" not in chunk
    joined = "\n".join(chunks)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in joined
    assert "https://x.com/alice/status/99" in joined


def test_telegram_sink_sends_html_without_preview_handles_429_and_redacts_token() -> None:
    calls = 0
    slept: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(req.content.decode("utf-8"))
        assert body["parse_mode"] == "HTML"
        assert body["disable_web_page_preview"] is True
        if calls == 1:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 3}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 777}})

    sink = TelegramSink(
        TelegramConfig(bot_token="123456:SUPERSECRETTOKEN", chat_id="-1001"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=slept.append,
        max_wait=30,
    )
    res = sink.deliver_chunk("<b>Digest</b>", digest_id="d1", seq=0)
    assert res.ok is True
    assert res.remote_id == "777"
    assert slept == [3.0]

    # Error never leaks bot token
    bad_sink = TelegramSink(
        TelegramConfig(bot_token="123456:SUPERSECRETTOKEN", chat_id="-1001"),
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(500, text="fail 123456:SUPERSECRETTOKEN")
            )
        ),
    )
    with pytest.raises(DeliveryError) as exc_info:
        bad_sink.deliver_chunk("hi", digest_id="d1", seq=0)
    assert "SUPERSECRETTOKEN" not in exc_info.value.message


def test_file_sink_writes_atomically_with_0600_permissions(tmp_path: Path) -> None:
    sink = FileSink(tmp_path / "out")
    res = sink.deliver_chunk("# Digest\nHello\n", digest_id="dig_42", seq=0)
    assert res.ok is True
    out_file = tmp_path / "out" / "digest-dig_42.md"
    assert out_file.is_file()
    assert (out_file.stat().st_mode & 0o777) == 0o600
    assert out_file.read_text(encoding="utf-8") == "# Digest\nHello\n"


def test_digest_orchestrator_system_error_does_not_increment_attempts() -> None:
    class FailingSystemSummariser:
        def summarise(self, bookmark: Bookmark) -> SummaryResult:
            raise LlmSystemError("LLM outage 503")

    with SqliteStore(":memory:") as store:
        store.upsert_bookmark(_bm("10"), initial_state="unread")
        with pytest.raises(LlmSystemError):
            run_digest(
                store,
                FailingSystemSummariser(),
                NullReader(),
                include_existing=True,
                max_attempts=3,
                concurrency=1,
                now_iso="2026-12-23T12:00:00Z",
            )
        # Bookmark must still be pending with 0 attempts, NOT failed/skipped!
        assert store.digest_item_counts()["pending"] == 1
        assert store.digest_item_counts()["failed"] == 0
        assert store.digest_item_counts()["skipped"] == 0


def test_send_resumes_partial_telegram_failure_without_resending_first_chunk() -> None:
    class FakeSummariser:
        def summarise(self, bookmark: Bookmark) -> SummaryResult:
            if bookmark.id == "999":
                raise LlmItemError("invalid json")
            return SummaryResult(
                entry=_entry(bookmark.id, priority="high", summary="S " + ("a" * 350)),
                input_tokens=10,
                output_tokens=5,
            )

    class FlakySink:
        def __init__(self) -> None:
            self.sent_seqs: list[int] = []
            self.fail_once_on_seq: int | None = 1

        def deliver_chunk(self, body: str, *, digest_id: str, seq: int) -> DeliveryResult:
            if self.fail_once_on_seq == seq:
                self.fail_once_on_seq = None
                raise DeliveryError("network drop on chunk 1")
            self.sent_seqs.append(seq)
            return DeliveryResult(ok=True, remote_id=f"msg_{seq}")

    with SqliteStore(":memory:") as store:
        # 15 entries guarantees >= 2 Telegram HTML chunks (<= 4096 chars each)
        for i in range(1, 16):
            store.upsert_bookmark(_bm(str(i)), initial_state="unread")
        store.upsert_bookmark(_bm("999"), initial_state="unread")

        # Run digest 3 times so bookmark 999 reaches skipped
        for _ in range(3):
            run_digest(
                store,
                FakeSummariser(),
                NullReader(),
                include_existing=True,
                max_attempts=3,
                concurrency=2,
                now_iso="2026-12-23T12:00:00Z",
            )
        assert store.digest_item_counts()["summarised"] == 15
        assert store.digest_item_counts()["skipped"] == 1

        sink = FlakySink()
        # First send delivers chunk 0, fails on chunk 1
        with pytest.raises(DeliveryError):
            run_send(
                store,
                sink_name="telegram",
                sink=sink,
                language="en",
                top_n=10,
                now_iso="2026-12-23T12:05:00Z",
                digest_id_fn=lambda: "dig_resume_1",
            )
        assert sink.sent_seqs == [0]
        # Items NOT yet marked delivered!
        assert store.digest_item_counts()["summarised"] == 15
        assert store.digest_item_counts()["skipped"] == 1

        # Second send resumes from chunk 1 — chunk 0 is NEVER resent!
        res = run_send(
            store,
            sink_name="telegram",
            sink=sink,
            language="en",
            top_n=10,
            now_iso="2026-12-23T12:06:00Z",
            digest_id_fn=lambda: "dig_should_not_be_used",
        )
        assert res.digest_id == "dig_resume_1"
        assert res.status == "ok"
        assert sink.sent_seqs[0] == 0
        assert sink.sent_seqs.count(0) == 1
        assert 1 in sink.sent_seqs
        assert store.digest_item_counts()["delivered"] == 15
        assert store.digest_item_counts()["skipped_reported"] == 1

        # Third send has nothing left -> empty
        res_empty = run_send(
            store,
            sink_name="telegram",
            sink=sink,
            language="en",
            top_n=10,
            now_iso="2026-12-23T12:07:00Z",
        )
        assert res_empty.status == "empty"


def test_markdown_renderer_produces_single_document() -> None:
    bms = {"1": _bm("1")}
    chunks = render_markdown(
        [_entry("1", priority="high")], bms, skipped=[], top_n=10, language="en"
    )
    assert len(chunks) == 1
    assert "# X Bookmarks Digest" in chunks[0]
    assert "https://x.com/alice/status/1" in chunks[0]
