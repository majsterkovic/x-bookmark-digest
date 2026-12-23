"""End-to-end CLI tests for v0.2 commands: digest, send, run (--dry-run), check --with-llm."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.test_sync import FixtureSource
from x_bookmark_digest import cli
from x_bookmark_digest.errors import CreditsDepletedError
from x_bookmark_digest.models import Author, Bookmark, Entry
from x_bookmark_digest.sinks import DeliveryResult
from x_bookmark_digest.summariser import SummaryResult

runner = CliRunner()


def _bm(bid: str, text: str = "Insightful post about AI") -> Bookmark:
    return Bookmark(
        id=bid,
        url=f"https://x.com/alice/status/{bid}",
        author=Author(id="u1", username="alice", name="Alice"),
        created_at="2026-12-23T10:00:00Z",
        fetched_at="2026-12-23T12:00:00Z",
        text=text,
        raw={"id": bid},
    )


def _env(tmp_path: Path, *, with_llm: bool = True, with_tg: bool = False) -> dict[str, str]:
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "X_CONSUMER_KEY": "ck",
        "X_CONSUMER_SECRET": "cs",
        "X_ACCESS_TOKEN": "at",
        "X_ACCESS_TOKEN_SECRET": "ats",
        "OUTPUT_DIR": str(tmp_path / "out"),
    }
    if with_llm:
        env.update(
            {
                "OPENAI_BASE_URL": "https://llm.example/v1",
                "OPENAI_API_KEY": "sk-test-secret",
                "MODEL": "test-model",
            }
        )
    if with_tg:
        env.update(
            {
                "TELEGRAM_BOT_TOKEN": "123:tg-secret",
                "TELEGRAM_CHAT_ID": "-1001",
            }
        )
    return env


class _FakeSummariser:
    def summarise(self, bookmark: Bookmark) -> SummaryResult:
        return SummaryResult(
            entry=Entry(
                bookmark_id=bookmark.id,
                summary=f"Summary of {bookmark.id}.",
                why_it_matters="Useful.",
                priority="high",
                tags=["ai"],
                related=[],
                read_depth=bookmark.read_depth,
                article_used=bool(bookmark.article_text),
            ),
            input_tokens=40,
            output_tokens=20,
        )


def test_digest_preview_and_send_to_file_sink_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FixtureSource(items=[_bm("201"), _bm("202")])
    monkeypatch.setattr(cli, "_build_source", lambda cfg: source)
    monkeypatch.setattr(cli, "_build_summariser", lambda cfg: _FakeSummariser())
    env = _env(tmp_path)

    # Sync first
    assert runner.invoke(cli.app, ["sync", "--limit", "10", "--json"], env=env).exit_code == 0

    # Digest preview summarises items without creating pending delivery record
    r_dig = runner.invoke(
        cli.app,
        ["digest", "--preview", "--format", "md", "--include-existing", "--json"],
        env=env,
    )
    assert r_dig.exit_code == 0, r_dig.output
    dig_payload = json.loads(r_dig.stdout)
    assert dig_payload["schema"] == 1
    assert dig_payload["command"] == "digest"
    assert dig_payload["data"]["summarised"] == 2
    assert dig_payload["stats"]["input_tokens"] == 80
    assert "Summary of 201." in dig_payload["data"]["chunks"][0]

    # Send to file sink delivers atomically and marks items delivered
    r_send = runner.invoke(cli.app, ["send", "--sink", "file", "--json"], env=env)
    assert r_send.exit_code == 0, r_send.output
    send_payload = json.loads(r_send.stdout)
    assert send_payload["status"] == "ok"
    assert send_payload["data"]["entries_count"] == 2
    digest_id = send_payload["data"]["digest_id"]
    assert (tmp_path / "out" / f"digest-{digest_id}.md").is_file()

    # Second send is empty (idempotent!)
    r_send2 = runner.invoke(cli.app, ["send", "--sink", "file", "--json"], env=env)
    assert r_send2.exit_code == 0
    assert json.loads(r_send2.stdout)["status"] == "empty"


def test_run_dry_run_does_not_deliver_and_run_real_delivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FixtureSource(items=[_bm("301")])
    monkeypatch.setattr(cli, "_build_source", lambda cfg: source)
    monkeypatch.setattr(cli, "_build_summariser", lambda cfg: _FakeSummariser())
    env = _env(tmp_path)

    r_dry = runner.invoke(
        cli.app,
        ["run", "--sink", "file", "--limit", "5", "--include-existing", "--dry-run", "--json"],
        env=env,
    )
    assert r_dry.exit_code == 0, r_dry.output
    dry_data = json.loads(r_dry.stdout)["data"]
    assert dry_data["dry_run"] is True
    assert dry_data["sent"] is None
    assert not (tmp_path / "out").exists()

    # Real run delivers the already-summarised item without re-summarising
    r_real = runner.invoke(cli.app, ["run", "--sink", "file", "--json"], env=env)
    assert r_real.exit_code == 0, r_real.output
    real_data = json.loads(r_real.stdout)["data"]
    assert real_data["digest"]["summarised"] == 0
    assert real_data["sent"]["entries_count"] == 1


def test_run_sends_alert_on_402_when_telegram_sink_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerts: list[str] = []

    class AlertRecordingSink:
        def deliver_chunk(self, body: str, *, digest_id: str, seq: int) -> DeliveryResult:
            alerts.append(body)
            return DeliveryResult(ok=True, remote_id="alert_1")

    class Credits402Source(FixtureSource):
        def fetch_bookmarks_page(self, *args, **kwargs):
            raise CreditsDepletedError("402 credits depleted")

    monkeypatch.setattr(cli, "_build_source", lambda cfg: Credits402Source(items=[]))
    monkeypatch.setattr(cli, "_build_sink", lambda cfg, sink: AlertRecordingSink())
    env = _env(tmp_path, with_tg=True)

    res = runner.invoke(
        cli.app,
        ["run", "--sink", "telegram", "--limit", "5", "--json"],
        env=env,
    )
    assert res.exit_code == 4
    assert json.loads(res.stdout)["errors"][0]["code"] == "CREDITS_DEPLETED"
    assert len(alerts) == 1
    assert "402" in alerts[0]


def test_check_with_llm_and_sink_validates_optional_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "_build_source", lambda cfg: FixtureSource(items=[]))
    env_no_llm = _env(tmp_path, with_llm=False)

    r_fail = runner.invoke(cli.app, ["check", "--with-llm", "--json"], env=env_no_llm)
    assert r_fail.exit_code == 2
    assert json.loads(r_fail.stdout)["errors"][0]["code"] == "CONFIG_ERROR"

    env_full = _env(tmp_path, with_llm=True, with_tg=True)
    r_ok = runner.invoke(
        cli.app, ["check", "--with-llm", "--sink", "telegram", "--json"], env=env_full
    )
    assert r_ok.exit_code == 0, r_ok.output
    data = json.loads(r_ok.stdout)["data"]
    assert data["llm"]["ok"] is True
    assert data["llm"]["model"] == "test-model"
    assert data["sink"] == {"ok": True, "sink": "telegram"}
