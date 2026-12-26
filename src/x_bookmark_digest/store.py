"""SQLite + FTS5 archive & digest store (schema_version = 3, older ones migrate automatically)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from x_bookmark_digest.errors import ConfigError
from x_bookmark_digest.models import (
    Author,
    Bookmark,
    DigestItemStatus,
    DigestMessageRecord,
    DigestRecord,
    EmbeddedTweet,
    Entry,
    MediaItem,
    ReadDepth,
    ReferencedTweetRef,
    SortMode,
    UserState,
    unescape_x_text,
)

SCHEMA_VERSION = "3"
_L_STROKE_TABLE = str.maketrans({"ł": "l", "Ł": "L"})
_SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)

_DDL_V2 = """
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
    article_title TEXT,
    article_text TEXT,
    read_depth TEXT NOT NULL DEFAULT 'partial',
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
    article_title,
    article_text,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS digest_items (
    bookmark_id TEXT PRIMARY KEY REFERENCES bookmarks(id),
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    entry_json TEXT,
    digest_id TEXT REFERENCES digests(id),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS digests (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    language TEXT NOT NULL,
    sink TEXT NOT NULL,
    status TEXT NOT NULL,
    entries_json TEXT NOT NULL,
    skipped_json TEXT NOT NULL,
    delivered_at TEXT
);

CREATE TABLE IF NOT EXISTS digest_messages (
    digest_id TEXT NOT NULL REFERENCES digests(id),
    seq INTEGER NOT NULL,
    body TEXT NOT NULL,
    delivered_at TEXT,
    remote_id TEXT,
    PRIMARY KEY (digest_id, seq)
);
"""

_DDL_DIGEST_TABLES = """
CREATE TABLE IF NOT EXISTS digests (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    language TEXT NOT NULL,
    sink TEXT NOT NULL,
    status TEXT NOT NULL,
    entries_json TEXT NOT NULL,
    skipped_json TEXT NOT NULL,
    delivered_at TEXT
);

CREATE TABLE IF NOT EXISTS digest_items (
    bookmark_id TEXT PRIMARY KEY REFERENCES bookmarks(id),
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    entry_json TEXT,
    digest_id TEXT REFERENCES digests(id),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS digest_messages (
    digest_id TEXT NOT NULL REFERENCES digests(id),
    seq INTEGER NOT NULL,
    body TEXT NOT NULL,
    delivered_at TEXT,
    remote_id TEXT,
    PRIMARY KEY (digest_id, seq)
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


def _unescape_embedded(tweet: EmbeddedTweet | None) -> EmbeddedTweet | None:
    if tweet is None:
        return None
    return tweet.model_copy(update={"text": unescape_x_text(tweet.text)})


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class SqliteStore:
    """SQLite + FTS5 implementation of ArchiveStore + DigestStore (file or `:memory:`)."""

    def __init__(self, path: Path | str, *, read_only: bool = False) -> None:
        self._path = path
        self._read_only = read_only
        self._is_memory = str(path) == ":memory:"
        if not self._is_memory:
            db_path = Path(path)
            if read_only:
                if not db_path.is_file():
                    raise FileNotFoundError(f"Archive database does not exist: {db_path}")
                self._conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            else:
                db_path.parent.mkdir(parents=True, exist_ok=True)
                existed = db_path.exists()
                self._conn = sqlite3.connect(str(db_path))
                if not existed:
                    os.chmod(db_path, 0o600)
        else:
            self._conn = sqlite3.connect(":memory:")

        self._conn.row_factory = sqlite3.Row
        if not self._is_memory and not read_only:
            self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        if read_only:
            self._verify_schema_version_ro()
        else:
            self._init_or_migrate_schema()

    def _verify_schema_version_ro(self) -> None:
        ver_row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        version = int(ver_row["value"]) if ver_row is not None else 1
        if version > int(SCHEMA_VERSION):
            raise ConfigError(
                f"Database schema_version={version} is newer than supported ({SCHEMA_VERSION}). "
                "Upgrade x-bookmark-digest."
            )

    def _init_or_migrate_schema(self) -> None:
        meta_exists = (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone()
            is not None
        )
        if not meta_exists:
            with self._conn:
                self._conn.executescript(_DDL_V2)
                self._conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
                    ("schema_version", SCHEMA_VERSION),
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES ('digest_activated_at', ?)",
                    ("1970-01-01T00:00:00Z",),
                )
            return

        ver_row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        version = int(ver_row["value"]) if ver_row is not None else 1
        if version > int(SCHEMA_VERSION):
            raise ConfigError(
                f"Database schema_version={version} is newer than supported ({SCHEMA_VERSION}). "
                "Upgrade x-bookmark-digest."
            )
        if version < 2:
            self._migrate_v1_to_v2()
        if version < 3:
            self._migrate_v2_to_v3()

    def _migrate_v1_to_v2(self) -> None:
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(bookmarks)").fetchall()}
        with self._conn:
            if "article_title" not in cols:
                self._conn.execute("ALTER TABLE bookmarks ADD COLUMN article_title TEXT")
            if "article_text" not in cols:
                self._conn.execute("ALTER TABLE bookmarks ADD COLUMN article_text TEXT")
            if "read_depth" not in cols:
                self._conn.execute(
                    "ALTER TABLE bookmarks ADD COLUMN read_depth TEXT NOT NULL DEFAULT 'partial'"
                )
            self._conn.executescript(_DDL_DIGEST_TABLES)
            # Rebuild FTS5 table to add article_title and article_text columns
            self._conn.execute("DROP TABLE IF EXISTS bookmarks_fts")
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE bookmarks_fts USING fts5(
                    bookmark_id UNINDEXED,
                    author_username,
                    author_name,
                    text,
                    quoted_text,
                    replied_to_text,
                    media_alt_text,
                    links_text,
                    article_title,
                    article_text,
                    tokenize = 'unicode61 remove_diacritics 2'
                )
                """
            )
            rows = self._conn.execute("SELECT * FROM bookmarks").fetchall()
            for row in rows:
                bm = self._row_to_bookmark(row)
                self._insert_fts_row(bm)
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', '2') "
                "ON CONFLICT(key) DO UPDATE SET value = '2'"
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('digest_activated_at', ?)",
                (_utc_now(),),
            )

    def _migrate_v2_to_v3(self) -> None:
        """Decode HTML entities stored by older versions and re-index the affected rows."""
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            # Re-check under the write lock: decoding twice would corrupt text.
            ver_row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if ver_row is not None and int(ver_row["value"]) >= 3:
                return
            for row in self._conn.execute("SELECT * FROM bookmarks").fetchall():
                bm = self._row_to_bookmark(row)
                fixed = bm.model_copy(
                    update={
                        "text": unescape_x_text(bm.text),
                        "quoted": _unescape_embedded(bm.quoted),
                        "replied_to": _unescape_embedded(bm.replied_to),
                    }
                )
                if fixed == bm:
                    continue
                self._conn.execute(
                    "UPDATE bookmarks SET text = ?, quoted_json = ?, replied_to_json = ? "
                    "WHERE id = ?",
                    (
                        fixed.text,
                        fixed.quoted.model_dump_json() if fixed.quoted else None,
                        fixed.replied_to.model_dump_json() if fixed.replied_to else None,
                        fixed.id,
                    ),
                )
                self._conn.execute("DELETE FROM bookmarks_fts WHERE bookmark_id = ?", (fixed.id,))
                self._insert_fts_row(fixed)
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', '3') "
                "ON CONFLICT(key) DO UPDATE SET value = '3'"
            )

    def _insert_fts_row(self, bookmark: Bookmark) -> None:
        x_art_title = ""
        x_art_text = ""
        if isinstance(bookmark.x_article, dict):
            x_art_title = str(bookmark.x_article.get("title") or "")
            x_art_text = str(
                bookmark.x_article.get("plain_text")
                or bookmark.x_article.get("text")
                or bookmark.x_article.get("preview_text")
                or ""
            )
        art_title = bookmark.article_title or x_art_title
        art_text = bookmark.article_text or x_art_text
        self._conn.execute(
            """
            INSERT INTO bookmarks_fts (
                bookmark_id, author_username, author_name, text,
                quoted_text, replied_to_text, media_alt_text, links_text,
                article_title, article_text
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                normalize_fts_text(art_title),
                normalize_fts_text(art_text),
            ),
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

    # -- Bookmark storage (v0.1) ---------------------------------------------

    def count_bookmarks(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS c FROM bookmarks").fetchone()
        return int(row["c"])

    def count_anchored_bookmarks(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM bookmarks WHERE anchored = 1"
        ).fetchone()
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
                    conversation_id, user_state, anchored,
                    article_title, article_text, read_depth, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    bookmark.article_title,
                    bookmark.article_text,
                    bookmark.read_depth,
                    raw_json,
                ),
            )
            self._insert_fts_row(bookmark)
        return True, False

    def update_bookmark_article(
        self,
        bookmark_id: str,
        title: str | None,
        text: str | None,
        read_depth: ReadDepth,
    ) -> None:
        """Persist enriched article text for a bookmark and refresh its FTS5 entry."""
        with self._conn:
            self._conn.execute(
                "UPDATE bookmarks SET article_title = ?, article_text = ?, read_depth = ? "
                "WHERE id = ?",
                (title, text, read_depth, bookmark_id),
            )
            row = self._conn.execute(
                "SELECT * FROM bookmarks WHERE id = ?", (bookmark_id,)
            ).fetchone()
            if row is not None:
                self._conn.execute(
                    "DELETE FROM bookmarks_fts WHERE bookmark_id = ?", (bookmark_id,)
                )
                self._insert_fts_row(self._row_to_bookmark(row))

    def anchor_all_and_close_gap(self, completed_at: str) -> int:
        """Mark all unanchored bookmarks as anchored and clear gap state atomically."""
        with self._conn:
            cur = self._conn.execute("UPDATE bookmarks SET anchored = 1 WHERE anchored = 0")
            for k, v in (
                ("gap_open", "0"),
                ("incomplete_next_token", ""),
                ("incomplete_next_seq", ""),
                ("incomplete_initial_state", ""),
                ("incomplete_mode", ""),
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
        keys = set(row.keys())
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
            article_title=row["article_title"] if "article_title" in keys else None,
            article_text=row["article_text"] if "article_text" in keys else None,
            read_depth=row["read_depth"] if "read_depth" in keys else "partial",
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

        try:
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
        except sqlite3.OperationalError as exc:
            raise ConfigError(f"Invalid FTS5 search query: {exc}") from exc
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

    # -- Digest state & delivery storage (v0.2) ------------------------------

    def enqueue_unread_for_digest(
        self,
        *,
        include_existing: bool = False,
        now_iso: str | None = None,
    ) -> int:
        """Enqueue unread bookmarks not yet in `digest_items`."""
        now = now_iso or _utc_now()
        activated_at = self.get_meta("digest_activated_at")
        if activated_at is None:
            self.set_meta("digest_activated_at", now)
            activated_at = now

        with self._conn:
            if include_existing:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO digest_items (bookmark_id, status, attempts, updated_at)
                    SELECT b.id, 'pending', 0, ?
                    FROM bookmarks b
                    WHERE b.user_state = 'unread'
                    """,
                    (now,),
                )
            else:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO digest_items (bookmark_id, status, attempts, updated_at)
                    SELECT b.id, 'pending', 0, ?
                    FROM bookmarks b
                    WHERE b.user_state = 'unread' AND b.fetched_at >= ?
                    """,
                    (now, activated_at),
                )
            return cur.rowcount

    def list_pending_digest_bookmarks(self) -> list[Bookmark]:
        rows = self._conn.execute(
            """
            SELECT b.*
            FROM digest_items di
            JOIN bookmarks b ON b.id = di.bookmark_id
            WHERE di.status IN ('pending', 'failed') AND b.user_state = 'unread'
            ORDER BY b.sync_seq DESC, b.id DESC
            """
        ).fetchall()
        return [self._row_to_bookmark(r) for r in rows]

    def mark_digest_item_summarised(
        self,
        bookmark_id: str,
        entry: Entry,
        *,
        now_iso: str | None = None,
    ) -> None:
        now = now_iso or _utc_now()
        with self._conn:
            self._conn.execute(
                """
                UPDATE digest_items
                SET status = 'summarised', entry_json = ?, last_error = NULL, updated_at = ?
                WHERE bookmark_id = ?
                """,
                (entry.model_dump_json(), now, bookmark_id),
            )

    def record_digest_item_failure(
        self,
        bookmark_id: str,
        error: str,
        *,
        max_attempts: int = 3,
        now_iso: str | None = None,
    ) -> DigestItemStatus:
        """Increment per-item attempts; transition to `skipped` when attempts >= max_attempts."""
        now = now_iso or _utc_now()
        with self._conn:
            row = self._conn.execute(
                "SELECT attempts FROM digest_items WHERE bookmark_id = ?", (bookmark_id,)
            ).fetchone()
            attempts = (int(row["attempts"]) if row is not None else 0) + 1
            new_status: DigestItemStatus = "skipped" if attempts >= max_attempts else "failed"
            self._conn.execute(
                """
                UPDATE digest_items
                SET status = ?, attempts = ?, last_error = ?, updated_at = ?
                WHERE bookmark_id = ?
                """,
                (new_status, attempts, error[:500], now, bookmark_id),
            )
            return new_status

    def list_ready_for_delivery(self) -> tuple[list[Entry], list[tuple[Bookmark, str]]]:
        """Return `(summarised_entries, [(skipped_bookmark, last_error), ...])`."""
        entry_rows = self._conn.execute(
            """
            SELECT di.entry_json
            FROM digest_items di
            JOIN bookmarks b ON b.id = di.bookmark_id
            WHERE di.status = 'summarised'
              AND di.entry_json IS NOT NULL
              AND b.user_state = 'unread'
            ORDER BY b.created_at DESC, b.id DESC
            """
        ).fetchall()
        entries = [Entry.model_validate_json(r["entry_json"]) for r in entry_rows]

        skipped_rows = self._conn.execute(
            """
            SELECT b.*, di.last_error
            FROM digest_items di
            JOIN bookmarks b ON b.id = di.bookmark_id
            WHERE di.status = 'skipped' AND b.user_state = 'unread'
            ORDER BY b.sync_seq DESC, b.id DESC
            """
        ).fetchall()
        skipped = [
            (self._row_to_bookmark(r), str(r["last_error"] or "processing failed"))
            for r in skipped_rows
        ]
        return entries, skipped

    def digest_item_counts(self) -> dict[str, int]:
        counts = {
            "pending": 0,
            "summarised": 0,
            "delivered": 0,
            "failed": 0,
            "skipped": 0,
            "skipped_reported": 0,
        }
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS c FROM digest_items GROUP BY status"
        ).fetchall()
        for r in rows:
            counts[r["status"]] = int(r["c"])
        return counts

    def create_pending_digest(
        self,
        *,
        digest_id: str,
        created_at: str,
        language: str,
        sink: str,
        entries: Sequence[Entry],
        skipped_ids: Sequence[str],
        chunks: Sequence[str],
    ) -> DigestRecord:
        entries_json = json.dumps([e.model_dump() for e in entries], ensure_ascii=False)
        skipped_json = json.dumps(list(skipped_ids), ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO digests (
                    id, created_at, language, sink, status,
                    entries_json, skipped_json, delivered_at
                ) VALUES (?, ?, ?, ?, 'pending', ?, ?, NULL)
                """,
                (digest_id, created_at, language, sink, entries_json, skipped_json),
            )
            for seq, body in enumerate(chunks):
                self._conn.execute(
                    """
                    INSERT INTO digest_messages (digest_id, seq, body, delivered_at, remote_id)
                    VALUES (?, ?, ?, NULL, NULL)
                    """,
                    (digest_id, seq, body),
                )
        rec = self.get_pending_digest(sink)
        assert rec is not None
        return rec

    def get_pending_digest(self, sink: str) -> DigestRecord | None:
        row = self._conn.execute(
            """
            SELECT * FROM digests
            WHERE sink = ? AND delivered_at IS NULL AND status != 'delivered'
            ORDER BY created_at ASC
            LIMIT 1
            """,
            (sink,),
        ).fetchone()
        if row is None:
            return None
        msg_rows = self._conn.execute(
            "SELECT * FROM digest_messages WHERE digest_id = ? ORDER BY seq ASC",
            (row["id"],),
        ).fetchall()
        messages = [
            DigestMessageRecord(
                digest_id=m["digest_id"],
                seq=int(m["seq"]),
                body=m["body"],
                delivered_at=m["delivered_at"],
                remote_id=m["remote_id"],
            )
            for m in msg_rows
        ]
        entries = [Entry.model_validate(e) for e in json.loads(row["entries_json"])]
        skipped_ids = list(json.loads(row["skipped_json"]))
        return DigestRecord(
            id=row["id"],
            created_at=row["created_at"],
            language=row["language"],
            sink=row["sink"],
            status=row["status"],
            entries=entries,
            skipped_ids=skipped_ids,
            delivered_at=row["delivered_at"],
            messages=messages,
        )

    def mark_chunk_delivered(
        self,
        digest_id: str,
        seq: int,
        delivered_at: str,
        *,
        remote_id: str | None = None,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE digest_messages
                SET delivered_at = ?, remote_id = ?
                WHERE digest_id = ? AND seq = ?
                """,
                (delivered_at, remote_id, digest_id, seq),
            )

    def discard_pending_digest(self, sink: str) -> str | None:
        """Delete an unfinished pending digest for `sink` so a fresh one can be built."""
        rec = self.get_pending_digest(sink)
        if rec is None:
            return None
        with self._conn:
            self._conn.execute("DELETE FROM digest_messages WHERE digest_id = ?", (rec.id,))
            self._conn.execute("DELETE FROM digests WHERE id = ?", (rec.id,))
        return rec.id

    def finalize_digest_delivered(self, digest_id: str, delivered_at: str) -> None:
        """Atomically mark digest delivered and close all its summarised & skipped items."""
        with self._conn:
            undelivered = self._conn.execute(
                """
                SELECT COUNT(*) AS c FROM digest_messages
                WHERE digest_id = ? AND delivered_at IS NULL
                """,
                (digest_id,),
            ).fetchone()
            if int(undelivered["c"]) > 0:
                raise ValueError(f"Cannot finalize digest {digest_id}: undelivered chunks remain")

            row = self._conn.execute(
                "SELECT entries_json, skipped_json FROM digests WHERE id = ?",
                (digest_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Digest not found: {digest_id}")

            entry_ids = [e["bookmark_id"] for e in json.loads(row["entries_json"])]
            skipped_ids = list(json.loads(row["skipped_json"]))

            self._conn.execute(
                "UPDATE digests SET status = 'delivered', delivered_at = ? WHERE id = ?",
                (delivered_at, digest_id),
            )
            for bid in entry_ids:
                self._conn.execute(
                    """
                    UPDATE digest_items
                    SET status = 'delivered', digest_id = ?, updated_at = ?
                    WHERE bookmark_id = ? AND status = 'summarised'
                    """,
                    (digest_id, delivered_at, bid),
                )
            for bid in skipped_ids:
                self._conn.execute(
                    """
                    UPDATE digest_items
                    SET status = 'skipped_reported', digest_id = ?, updated_at = ?
                    WHERE bookmark_id = ? AND status = 'skipped'
                    """,
                    (digest_id, delivered_at, bid),
                )
