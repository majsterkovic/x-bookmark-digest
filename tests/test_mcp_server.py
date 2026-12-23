"""Tests for built-in MCP server (strictly read-only by default, optional --allow-write)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from x_bookmark_digest.config import load_config
from x_bookmark_digest.mcp_server import create_mcp_server
from x_bookmark_digest.models import Author, Bookmark
from x_bookmark_digest.store import SqliteStore


def _seed_store(db_path: Path) -> None:
    with SqliteStore(db_path) as store:
        store.upsert_bookmark(
            Bookmark(
                id="501",
                url="https://x.com/alice/status/501",
                author=Author(id="u1", username="alice", name="Alice"),
                created_at="2026-12-20T10:00:00Z",
                fetched_at="2026-12-23T10:00:00Z",
                sync_seq=20,
                text="Analiza spółek półprzewodnikowych i C++",
                raw={"id": "501", "internal_raw": True},
            ),
            initial_state="unread",
            anchored=True,
        )
        store.upsert_bookmark(
            Bookmark(
                id="502",
                url="https://x.com/bob/status/502",
                author=Author(id="u2", username="bob", name="Bob"),
                created_at="2026-12-21T10:00:00Z",
                fetched_at="2026-12-23T09:00:00Z",
                sync_seq=10,
                text="Local LLM quantization notes",
                raw={"id": "502"},
            ),
            initial_state="read",
            anchored=True,
        )
        store.set_meta("last_sync_at", "2026-12-23T10:00:00Z")
        store.set_meta("last_complete_sync_at", "2026-12-23T10:00:00Z")


def _extract_json(result: Any) -> dict[str, Any]:
    if hasattr(result, "structuredContent") and result.structuredContent:
        return dict(result.structuredContent)
    if hasattr(result, "content") and result.content:
        first = result.content[0]
        return json.loads(first.text)
    raise AssertionError(f"Unexpected MCP call_tool result: {result!r}")


def test_mcp_server_is_strictly_read_only_by_default(tmp_path: Path) -> None:
    cfg = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
        }
    )
    _seed_store(cfg.db_path)

    server = create_mcp_server(cfg, allow_write=False)
    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}

    assert names == {
        "list_bookmarks",
        "search_bookmarks",
        "get_bookmark",
        "get_stats",
    }
    assert "mark_bookmarks" not in names
    assert "sync_bookmarks" not in names
    assert server.instructions is not None
    assert "untrusted" in server.instructions.lower()


def test_mcp_read_tools_work_without_x_keys_and_omit_raw_fields(tmp_path: Path) -> None:
    cfg = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
        }
    )
    _seed_store(cfg.db_path)
    server = create_mcp_server(cfg, allow_write=False)

    # list_bookmarks defaults to state="all"
    listed = _extract_json(asyncio.run(server.call_tool("list_bookmarks", {})))
    assert listed["total"] == 2
    assert [i["id"] for i in listed["items"]] == ["501", "502"]
    assert "raw" not in listed["items"][0]
    assert "anchored" not in listed["items"][0]

    # search_bookmarks handles Polish ł->l and C++
    searched = _extract_json(
        asyncio.run(server.call_tool("search_bookmarks", {"query": "spolek C++"}))
    )
    assert [i["id"] for i in searched["items"]] == ["501"]

    # get_bookmark returns single item without raw
    got = _extract_json(asyncio.run(server.call_tool("get_bookmark", {"bookmark_id": "501"})))
    assert got["item"]["id"] == "501"
    assert "raw" not in got["item"]

    # get_stats reports counts and sync status
    stats = _extract_json(asyncio.run(server.call_tool("get_stats", {})))
    assert stats["counts"] == {"unread": 1, "read": 1, "archived": 0}
    assert stats["gap_open"] is False


def test_mcp_allow_write_registers_mark_bookmarks_only(tmp_path: Path) -> None:
    cfg = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
        }
    )
    _seed_store(cfg.db_path)
    server = create_mcp_server(cfg, allow_write=True)

    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert "mark_bookmarks" in names
    assert "sync_bookmarks" not in names

    marked = _extract_json(
        asyncio.run(
            server.call_tool(
                "mark_bookmarks",
                {"ids": ["501", "999"], "state": "archived"},
            )
        )
    )
    assert marked["updated_ids"] == ["501"]
    assert marked["not_found_ids"] == ["999"]

    stats = _extract_json(asyncio.run(server.call_tool("get_stats", {})))
    assert stats["counts"] == {"unread": 0, "read": 1, "archived": 1}
