"""SQLite + FTS5 archive store (schema_version = 1)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from x_bookmark_digest.models import (
    Author,
    Bookmark,
    EmbeddedTweet,
    MediaItem,
    ReferencedTweetRef,
    SortMode,
    UserState,
)

SCHEMA_VERSION = "1"
_L_STROKE_TABLE = str.maketrans({"ł": "l", "Ł": "L"})
_SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bookmarks (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    author_id TEXT NOT NULL,
    author_username TEXT NOT NULL,
    author_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    sync_seq INTEGER NOT NULL,
    text TEXT NOT NULL,
    quoted_json TEXT,
    replied_to_json TEXT,
    x_article_json TEXT,
    links_json TEXT NOT NULL,
    media_json TEXT NOT NULL,
    referenced_json TEXT NOT NULL,
    conversation_id TEXT,
    user_state TEXT NOT NULL DEFAULT 'unread',
    anchored INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bookmarks_state_seq
    ON bookmarks(user_state, sync_seq DESC);
CREATE INDEX IF NOT EXISTS idx_bookmarks_created
    ON bookmarks(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_bookmarks_fetched
    ON bookmarks(fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_bookmarks_author
    ON bookmarks(author_username);

CREATE VIRTUAL TABLE IF NOT EXISTS bookmarks_fts USING fts5(
    bookmark_id UNINDEXED,
    author_username,
    author_name,
    text,
    quoted_text,
    replied_to_text,
    media_alt_text,
    links_text,
    tokenize = 'unicode61 remove_diacritics 2'
);
"""


def normalize_fts_text(text: str) -> str:
    """Fold Polish ł/Ł to l/L so unicode61 diacritic-insensitive search matches."""
    return text.translate(_L_STROKE_TABLE)


def escape_fts_query(query: str) -> str:
    """Escape arbitrary user text into safe FTS5 quoted tokens."""
    normalized = normalize_fts_text(query)
    tokens = []
    for raw in normalized.split():
        cleaned = raw.replace('"', " ").strip()
        if cleaned:
            tokens.append(f'"{cleaned}"')
    return " ".join(tokens)


def _links_for_fts(links: Sequence[str]) -> str:
    stripped = [_SCHEME_RE.sub("", url) for url in links]
    return " ".join(stripped)


def _media_alt_for_fts(media: Sequence[MediaItem]) -> str:
    return " ".join(m.alt_text for m in media if m.alt_text)


class SqliteStore:
    """SQLite + FTS5 implementation of ArchiveStore (file or `:memory:`)."""

    def __init__(self, path: Path | str) -> None:
        self._path = path
        self._is_memory = str(path) == ":memory:"
        if not self._is_memory:
            db_path = Path(path)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            existed = db_path.exists()
            self._conn = sqlite3.connect(str(db_path))
            if not existed:
                os.chmod(db_path, 0o600)
        else:
            self._conn = sqlite3.connect(":memory:")

        self._conn.row_factory = sqlite3.Row
        if not self._is_memory:
            self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(_DDL)
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
                ("schema_version", SCHEMA_VERSION),
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> SqliteStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- Meta & daily budget helpers -----------------------------------------

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_daily_reads(self, day: str) -> int:
        raw = self.get_meta(f"reads_{day}", "0")
        return int(raw or "0")

    def increment_daily_reads(self, day: str, delta: int) -> int:
        key = f"reads_{day}"
        with self._conn:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            current = int(row["value"]) if row is not None else 0
            updated = current + delta
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(updated)),
            )
            return updated

    def max_sync_seq(self) -> int:
        row = self._conn.execute("SELECT COALESCE(MAX(sync_seq), 0) AS m FROM bookmarks").fetchone()
        return int(row["m"])

    # -- Bookmark storage ----------------------------------------------------

    def count_bookmarks(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS c FROM bookmarks").fetchone()
        return int(row["c"])

    def counts_by_state(self) -> dict[str, int]:
        counts = {"unread": 0, "read": 0, "archived": 0}
        rows = self._conn.execute(
            "SELECT user_state, COUNT(*) AS c FROM bookmarks GROUP BY user_state"
        ).fetchall()
        for row in rows:
            counts[row["user_state"]] = int(row["c"])
        return counts

    def upsert_bookmark(
        self,
        bookmark: Bookmark,
        *,
        initial_state: UserState = "unread",
        anchored: bool = False,
    ) -> tuple[bool, bool]:
        """Insert bookmark if absent; never overwrite existing user_state or anchored flag.

        Returns `(inserted, was_anchored)`.
        """
        existing = self._conn.execute(
            "SELECT anchored FROM bookmarks WHERE id = ?", (bookmark.id,)
        ).fetchone()
        if existing is not None:
            return False, bool(existing["anchored"])

        quoted_json = bookmark.quoted.model_dump_json() if bookmark.quoted else None
        replied_json = bookmark.replied_to.model_dump_json() if bookmark.replied_to else None
        x_article_json = (
            json.dumps(bookmark.x_article, ensure_ascii=False)
            if bookmark.x_article is not None
            else None
        )
        links_json = json.dumps(bookmark.links, ensure_ascii=False)
        media_json = json.dumps([m.model_dump() for m in bookmark.media], ensure_ascii=False)
        ref_json = json.dumps([r.model_dump() for r in bookmark.referenced], ensure_ascii=False)
        raw_json = json.dumps(bookmark.raw, ensure_ascii=False)

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO bookmarks (
                    id, url, author_id, author_username, author_name,
                    created_at, fetched_at, sync_seq, text,
                    quoted_json, replied_to_json, x_article_json,
                    links_json, media_json, referenced_json,
                    conversation_id, user_state, anchored, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bookmark.id,
                    bookmark.url,
                    bookmark.author.id,
                    bookmark.author.username,
                    bookmark.author.name,
                    bookmark.created_at,
                    bookmark.fetched_at,
                    bookmark.sync_seq,
                    bookmark.text,
                    quoted_json,
                    replied_json,
                    x_article_json,
                    links_json,
                    media_json,
                    ref_json,
                    bookmark.conversation_id,
                    initial_state,
                    1 if anchored else 0,
                    raw_json,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO bookmarks_fts (
                    bookmark_id, author_username, author_name, text,
                    quoted_text, replied_to_text, media_alt_text, links_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bookmark.id,
                    normalize_fts_text(bookmark.author.username),
                    normalize_fts_text(bookmark.author.name),
                    normalize_fts_text(bookmark.text),
                    normalize_fts_text(bookmark.quoted.text if bookmark.quoted else ""),
                    normalize_fts_text(bookmark.replied_to.text if bookmark.replied_to else ""),
                    normalize_fts_text(_media_alt_for_fts(bookmark.media)),
                    normalize_fts_text(_links_for_fts(bookmark.links)),
                ),
            )
        return True, False

    def anchor_all_and_close_gap(self, completed_at: str) -> int:
        """Mark all unanchored bookmarks as anchored and clear gap state atomically."""
        with self._conn:
            cur = self._conn.execute("UPDATE bookmarks SET anchored = 1 WHERE anchored = 0")
            for k, v in (
                ("gap_open", "0"),
                ("incomplete_next_token", ""),
                ("last_complete_sync_at", completed_at),
            ):
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, v),
                )
            return cur.rowcount

    def _row_to_bookmark(self, row: sqlite3.Row) -> Bookmark:
        quoted = (
            EmbeddedTweet.model_validate_json(row["quoted_json"]) if row["quoted_json"] else None
        )
        replied_to = (
            EmbeddedTweet.model_validate_json(row["replied_to_json"])
            if row["replied_to_json"]
            else None
        )
        x_article = json.loads(row["x_article_json"]) if row["x_article_json"] else None
        links = json.loads(row["links_json"])
        media = [MediaItem.model_validate(m) for m in json.loads(row["media_json"])]
        referenced = [
            ReferencedTweetRef.model_validate(r) for r in json.loads(row["referenced_json"])
        ]
        raw = json.loads(row["raw_json"])
        return Bookmark(
            id=row["id"],
            url=row["url"],
            author=Author(
                id=row["author_id"],
                username=row["author_username"],
                name=row["author_name"],
            ),
            created_at=row["created_at"],
            fetched_at=row["fetched_at"],
            sync_seq=row["sync_seq"],
            text=row["text"],
            quoted=quoted,
            replied_to=replied_to,
            x_article=x_article,
            links=links,
            media=media,
            conversation_id=row["conversation_id"],
            referenced=referenced,
            user_state=row["user_state"],
            anchored=bool(row["anchored"]),
            raw=raw,
        )

    def get_bookmark(self, bookmark_id: str) -> Bookmark | None:
        row = self._conn.execute("SELECT * FROM bookmarks WHERE id = ?", (bookmark_id,)).fetchone()
        return self._row_to_bookmark(row) if row is not None else None

    def list_bookmarks(
        self,
        *,
        state: str = "all",
        author: str | None = None,
        since: str | None = None,
        created_since: str | None = None,
        sort: SortMode = "fetched",
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Bookmark], int]:
        clauses: list[str] = []
        params: list[Any] = []

        if state != "all":
            clauses.append("user_state = ?")
            params.append(state)
        if author:
            clauses.append("LOWER(author_username) = LOWER(?)")
            params.append(author.lstrip("@"))
        if since:
            clauses.append("fetched_at >= ?")
            params.append(since)
        if created_since:
            clauses.append("created_at >= ?")
            params.append(created_since)

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        order = "sync_seq DESC, id DESC" if sort == "fetched" else "created_at DESC, id DESC"

        total_row = self._conn.execute(
            f"SELECT COUNT(*) AS c FROM bookmarks {where}", params
        ).fetchone()
        total = int(total_row["c"])

        rows = self._conn.execute(
            f"SELECT * FROM bookmarks {where} ORDER BY {order} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return [self._row_to_bookmark(r) for r in rows], total

    def search_bookmarks(
        self,
        query: str,
        *,
        state: str = "all",
        limit: int = 20,
        offset: int = 0,
        raw_fts: bool = False,
    ) -> tuple[list[Bookmark], int]:
        fts_expr = normalize_fts_text(query).strip() if raw_fts else escape_fts_query(query)
        if not fts_expr:
            return [], 0

        clauses = ["bookmarks_fts MATCH ?"]
        params: list[Any] = [fts_expr]
        if state != "all":
            clauses.append("b.user_state = ?")
            params.append(state)
        where = " AND ".join(clauses)

        total_row = self._conn.execute(
            f"""
            SELECT COUNT(*) AS c
            FROM bookmarks_fts
            JOIN bookmarks b ON b.id = bookmarks_fts.bookmark_id
            WHERE {where}
            """,
            params,
        ).fetchone()
        total = int(total_row["c"])

        rows = self._conn.execute(
            f"""
            SELECT b.*
            FROM bookmarks_fts
            JOIN bookmarks b ON b.id = bookmarks_fts.bookmark_id
            WHERE {where}
            ORDER BY bm25(bookmarks_fts), b.sync_seq DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
        return [self._row_to_bookmark(r) for r in rows], total

    def mark_bookmarks(self, ids: Sequence[str], state: UserState) -> tuple[list[str], list[str]]:
        updated: list[str] = []
        not_found: list[str] = []
        with self._conn:
            for bid in ids:
                cur = self._conn.execute(
                    "UPDATE bookmarks SET user_state = ? WHERE id = ?",
                    (state, bid),
                )
                if cur.rowcount > 0:
                    updated.append(bid)
                else:
                    not_found.append(bid)
        return updated, not_found
