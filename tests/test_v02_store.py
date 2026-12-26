"""Tests for v0.2 schema migration (v1 -> v2), digest state machine, and config."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from x_bookmark_digest.config import load_config
from x_bookmark_digest.errors import ConfigError, DeliveryError, LlmItemError, LlmSystemError
from x_bookmark_digest.models import Author, Bookmark, Entry
from x_bookmark_digest.store import SqliteStore


def _bm(bid: str, *, fetched_at: str = "2026-12-23T12:00:00Z", seq: int = 1) -> Bookmark:
    return Bookmark(
        id=bid,
        url=f"https://x.com/alice/status/{bid}",
        author=Author(id="u1", username="alice", name="Alice"),
        created_at="2026-12-23T10:00:00Z",
        fetched_at=fetched_at,
        sync_seq=seq,
        text=f"Bookmark {bid} text",
        raw={"id": bid},
    )


def _entry(bid: str, *, priority: str = "medium") -> Entry:
    return Entry(
        bookmark_id=bid,
        summary=f"Summary of {bid}.",
        why_it_matters="Matters for testing.",
        priority=priority,  # type: ignore[arg-type]
        tags=["ai"],
        related=[],
        read_depth="partial",
        article_used=False,
    )


def test_v02_config_stays_optional_and_redacts_llm_and_telegram_secrets(tmp_path: Path) -> None:
    cfg = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
        }
    )
    assert cfg.digest_language == "en"
    assert cfg.reader_enabled is False
    assert cfg.concurrency == 4
    assert cfg.top_n == 10
    assert cfg.max_attempts == 3

    with pytest.raises(ConfigError) as llm_err:
        cfg.require_llm_config()
    assert "OPENAI_BASE_URL" in llm_err.value.message
    assert "OPENAI_API_KEY" in llm_err.value.message
    assert "MODEL" in llm_err.value.message

    with pytest.raises(ConfigError) as tg_err:
        cfg.require_telegram_config()
    assert "TELEGRAM_BOT_TOKEN" in tg_err.value.message
    assert "TELEGRAM_CHAT_ID" in tg_err.value.message

    cfg2 = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "OPENAI_BASE_URL": "https://litellm.example/v1",
            "OPENAI_API_KEY": "sk-secret-llm",
            "MODEL": "gemini-flash",
            "TELEGRAM_BOT_TOKEN": "123:tg-secret",
            "TELEGRAM_CHAT_ID": "999",
            "DIGEST_LANGUAGE": "pl",
            "DIGEST_FOCUS": "GPW, AI",
        }
    )
    assert cfg2.require_llm_config().model == "gemini-flash"
    assert cfg2.require_telegram_config().chat_id == "999"
    assert cfg2.digest_language == "pl"
    assert cfg2.digest_focus == "GPW, AI"
    assert "sk-secret-llm" in cfg2.secret_values()
    assert "123:tg-secret" in cfg2.secret_values()
    assert LlmSystemError("down").exit_code == 6
    assert LlmItemError("bad json").exit_code == 6
    assert DeliveryError("tg fail").exit_code == 7


def test_v1_database_migrates_cleanly_to_current_and_preserves_fts(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v1.db"
    # Build a genuine v1 schema database manually
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '1');
        CREATE TABLE bookmarks (
            id TEXT PRIMARY KEY, url TEXT NOT NULL, author_id TEXT NOT NULL,
            author_username TEXT NOT NULL, author_name TEXT NOT NULL,
            created_at TEXT NOT NULL, fetched_at TEXT NOT NULL, sync_seq INTEGER NOT NULL,
            text TEXT NOT NULL, quoted_json TEXT, replied_to_json TEXT, x_article_json TEXT,
            links_json TEXT NOT NULL, media_json TEXT NOT NULL, referenced_json TEXT NOT NULL,
            conversation_id TEXT, user_state TEXT NOT NULL DEFAULT 'unread',
            anchored INTEGER NOT NULL DEFAULT 1, raw_json TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE bookmarks_fts USING fts5(
            bookmark_id UNINDEXED, author_username, author_name, text,
            quoted_text, replied_to_text, media_alt_text, links_text,
            tokenize = 'unicode61 remove_diacritics 2'
        );
        INSERT INTO bookmarks VALUES (
            'old1', 'https://x.com/a/status/old1', 'u1', 'alice', 'Alice',
            '2026-12-01T00:00:00Z', '2026-12-01T01:00:00Z', 1,
            'Stary wpis o spółkach', NULL, NULL, NULL, '[]', '[]', '[]',
            'old1', 'unread', 1, '{}'
        );
        """
    )
    conn.commit()
    conn.close()

    with SqliteStore(db_path) as store:
        assert store.get_meta("schema_version") == "3"
        bm = store.get_bookmark("old1")
        assert bm is not None
        assert bm.read_depth == "partial"

        # Existing row searchable via rebuilt v2 FTS5
        found, _ = store.search_bookmarks("spolkach")
        assert [b.id for b in found] == ["old1"]

        # Updating article enriches FTS5 too
        store.update_bookmark_article("old1", "Raport Q4", "Marża półprzewodników", "full")
        found_art, _ = store.search_bookmarks("polprzewodnikow")
        assert [b.id for b in found_art] == ["old1"]


def test_digest_enqueue_respects_user_state_and_include_existing() -> None:
    with SqliteStore(":memory:") as store:
        store.set_meta("digest_activated_at", "2026-12-23T12:00:00Z")
        store.upsert_bookmark(
            _bm("old_unread", fetched_at="2026-12-22T10:00:00Z", seq=1), initial_state="unread"
        )
        store.upsert_bookmark(
            _bm("new_unread", fetched_at="2026-12-23T12:05:00Z", seq=2), initial_state="unread"
        )
        store.upsert_bookmark(
            _bm("new_read", fetched_at="2026-12-23T12:06:00Z", seq=3), initial_state="read"
        )
        store.upsert_bookmark(
            _bm("new_arch", fetched_at="2026-12-23T12:07:00Z", seq=4), initial_state="archived"
        )

        # Default: only unread fetched >= digest_activated_at
        enqueued = store.enqueue_unread_for_digest(
            include_existing=False, now_iso="2026-12-23T12:10:00Z"
        )
        assert enqueued == 1
        pending = store.list_pending_digest_bookmarks()
        assert [b.id for b in pending] == ["new_unread"]

        # Explicit --include-existing adds old_unread, still excludes read/archived
        enqueued2 = store.enqueue_unread_for_digest(
            include_existing=True, now_iso="2026-12-23T12:11:00Z"
        )
        assert enqueued2 == 1
        pending2 = store.list_pending_digest_bookmarks()
        assert {b.id for b in pending2} == {"old_unread", "new_unread"}


def test_digest_state_machine_transitions_skipped_to_skipped_reported_atomically() -> None:
    with SqliteStore(":memory:") as store:
        store.upsert_bookmark(_bm("ok1", seq=2), initial_state="unread")
        store.upsert_bookmark(_bm("bad1", seq=1), initial_state="unread")
        store.enqueue_unread_for_digest(include_existing=True, now_iso="2026-12-23T12:00:00Z")

        # ok1 succeeds
        store.mark_digest_item_summarised("ok1", _entry("ok1"), now_iso="2026-12-23T12:01:00Z")

        # bad1 fails 3 times -> becomes skipped
        assert (
            store.record_digest_item_failure(
                "bad1", "invalid json", max_attempts=3, now_iso="2026-12-23T12:01:00Z"
            )
            == "failed"
        )
        assert (
            store.record_digest_item_failure(
                "bad1", "invalid json", max_attempts=3, now_iso="2026-12-23T12:02:00Z"
            )
            == "failed"
        )
        assert (
            store.record_digest_item_failure(
                "bad1", "invalid json", max_attempts=3, now_iso="2026-12-23T12:03:00Z"
            )
            == "skipped"
        )

        entries, skipped = store.list_ready_for_delivery()
        assert [e.bookmark_id for e in entries] == ["ok1"]
        assert [b.id for b, _ in skipped] == ["bad1"]

        # Create pending digest with 2 chunks
        store.create_pending_digest(
            digest_id="dig_1",
            created_at="2026-12-23T12:05:00Z",
            language="en",
            sink="telegram",
            entries=entries,
            skipped_ids=["bad1"],
            chunks=["chunk 0", "chunk 1"],
        )

        # Deliver chunk 0 only -> still pending!
        store.mark_chunk_delivered("dig_1", 0, "2026-12-23T12:05:01Z", remote_id="tg_100")
        pending_rec = store.get_pending_digest("telegram")
        assert pending_rec is not None
        assert [m.delivered_at is not None for m in pending_rec.messages] == [True, False]

        # Deliver chunk 1 and finalize -> ok1 becomes delivered, bad1 becomes skipped_reported!
        store.mark_chunk_delivered("dig_1", 1, "2026-12-23T12:05:02Z", remote_id="tg_101")
        store.finalize_digest_delivered("dig_1", "2026-12-23T12:05:02Z")

        assert store.get_pending_digest("telegram") is None
        # Neither ok1 nor bad1 ever reappear in future digests!
        entries_after, skipped_after = store.list_ready_for_delivery()
        assert entries_after == []
        assert skipped_after == []
        assert store.list_pending_digest_bookmarks() == []
