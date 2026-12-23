"""End-to-end CLI tests for xbd commands, JSON contract (schema: 1), and exit codes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.test_sync import FixtureSource
from x_bookmark_digest import cli
from x_bookmark_digest.models import Author, Bookmark

runner = CliRunner()


def _bm(bid: str, text: str = "Sample bookmark text") -> Bookmark:
    return Bookmark(
        id=bid,
        url=f"https://x.com/alice/status/{bid}",
        author=Author(id="u1", username="alice", name="Alice"),
        created_at="2026-12-20T10:00:00Z",
        fetched_at="2026-12-23T10:00:00Z",
        text=text,
        raw={"id": bid},
    )


def _base_env(tmp_path: Path, *, with_x_creds: bool = False) -> dict[str, str]:
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "xdg_cfg"),
        "XDG_DATA_HOME": str(tmp_path / "xdg_data"),
    }
    if with_x_creds:
        env.update(
            {
                "X_CONSUMER_KEY": "ck-secret-1",
                "X_CONSUMER_SECRET": "cs-secret-2",
                "X_ACCESS_TOKEN": "at-secret-3",
                "X_ACCESS_TOKEN_SECRET": "ats-secret-4",
            }
        )
    return env


def test_status_works_without_x_keys_and_matches_json_schema(tmp_path: Path) -> None:
    res = runner.invoke(
        cli.app,
        ["status", "--json"],
        env=_base_env(tmp_path, with_x_creds=False),
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["schema"] == 1
    assert payload["command"] == "status"
    assert payload["status"] == "ok"
    assert payload["data"]["counts"] == {"unread": 0, "read": 0, "archived": 0}
    assert payload["data"]["gap_open"] is False
    assert payload["errors"] == []


def test_sync_without_keys_exits_2_and_redacts_secrets(tmp_path: Path) -> None:
    env = _base_env(tmp_path, with_x_creds=False)
    env["X_CONSUMER_KEY"] = "very-secret-ck-value"
    res = runner.invoke(cli.app, ["sync", "--limit", "5", "--json"], env=env)
    assert res.exit_code == 2
    payload = json.loads(res.stdout)
    assert payload["schema"] == 1
    assert payload["status"] == "error"
    assert payload["errors"][0]["code"] == "CONFIG_ERROR"
    assert "very-secret-ck-value" not in res.stdout


def test_sync_list_search_get_mark_export_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FixtureSource(
        items=[
            _bm("101", "Analiza półprzewodników i NVIDIA"),
            _bm("102", "C++ compiler optimizations"),
        ]
    )
    monkeypatch.setattr(cli, "_build_source", lambda cfg: source)
    env = _base_env(tmp_path, with_x_creds=True)

    # First run without explicit mode exits 2 (FIRST_RUN_REQUIRED)
    r_cold = runner.invoke(cli.app, ["sync", "--json"], env=env)
    assert r_cold.exit_code == 2
    assert json.loads(r_cold.stdout)["errors"][0]["code"] == "FIRST_RUN_REQUIRED"

    # Sync with --limit 10 succeeds
    r_sync = runner.invoke(cli.app, ["sync", "--limit", "10", "--json"], env=env)
    assert r_sync.exit_code == 0, r_sync.output
    sync_data = json.loads(r_sync.stdout)
    assert sync_data["data"]["complete"] is True
    assert sync_data["data"]["new_ids"] == ["101", "102"]

    # List returns both items without `raw` or `anchored`
    r_list = runner.invoke(cli.app, ["list", "--json"], env=env)
    assert r_list.exit_code == 0
    list_data = json.loads(r_list.stdout)["data"]
    assert list_data["total"] == 2
    assert [i["id"] for i in list_data["items"]] == ["101", "102"]
    assert "raw" not in list_data["items"][0]
    assert "anchored" not in list_data["items"][0]

    # Search handles Polish ł->l and C++
    r_search_pl = runner.invoke(cli.app, ["search", "polprzewodnikow", "--json"], env=env)
    assert r_search_pl.exit_code == 0
    assert [i["id"] for i in json.loads(r_search_pl.stdout)["data"]["items"]] == ["101"]

    r_search_cpp = runner.invoke(cli.app, ["search", "C++", "--json"], env=env)
    assert r_search_cpp.exit_code == 0
    assert [i["id"] for i in json.loads(r_search_cpp.stdout)["data"]["items"]] == ["102"]

    # Get single bookmark
    r_get = runner.invoke(cli.app, ["get", "101", "--json"], env=env)
    assert r_get.exit_code == 0
    assert json.loads(r_get.stdout)["data"]["item"]["id"] == "101"

    # Mark bookmark as read
    r_mark = runner.invoke(cli.app, ["mark", "101", "999", "--state", "read", "--json"], env=env)
    assert r_mark.exit_code == 0
    mark_data = json.loads(r_mark.stdout)["data"]
    assert mark_data["updated_ids"] == ["101"]
    assert mark_data["not_found_ids"] == ["999"]
    assert mark_data["state"] == "read"

    # Export unread as markdown
    r_exp = runner.invoke(
        cli.app, ["export", "--state", "unread", "--format", "md", "--json"], env=env
    )
    assert r_exp.exit_code == 0
    exp_data = json.loads(r_exp.stdout)["data"]
    assert exp_data["count"] == 1
    assert "C++ compiler optimizations" in exp_data["content"]


def test_check_verifies_x_api_live_and_reports_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FixtureSource(items=[])
    monkeypatch.setattr(cli, "_build_source", lambda cfg: source)
    env = _base_env(tmp_path, with_x_creds=True)

    res = runner.invoke(cli.app, ["check", "--json"], env=env)
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)["data"]
    assert data["x_api"] == {"ok": True, "user_id": "u_me", "username": "me"}
    assert data["db"]["ok"] is True
    assert data["llm"] is None
    assert data["sink"] is None
    assert source.me_calls == 1


def test_init_writes_xdg_env_file_with_0600_permissions(tmp_path: Path) -> None:
    env = _base_env(tmp_path, with_x_creds=False)
    res = runner.invoke(
        cli.app,
        ["init", "--skip-check"],
        input="ck1\ncs2\nat3\nats4\n",
        env=env,
    )
    assert res.exit_code == 0, res.output
    env_file = tmp_path / "xdg_cfg" / "x-bookmark-digest" / ".env"
    assert env_file.is_file()
    assert (env_file.stat().st_mode & 0o777) == 0o600
    content = env_file.read_text(encoding="utf-8")
    assert "X_CONSUMER_KEY=ck1" in content
    assert "X_ACCESS_TOKEN_SECRET=ats4" in content
