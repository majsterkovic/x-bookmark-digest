"""Typer CLI (`xbd`) with versioned JSON contract (`schema: 1`)."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from x_bookmark_digest.config import AppConfig, load_config
from x_bookmark_digest.errors import ConfigError, NotFoundError, XbdError
from x_bookmark_digest.lock import file_lock
from x_bookmark_digest.models import Bookmark, SortMode, UserState
from x_bookmark_digest.redact import redact_secrets
from x_bookmark_digest.store import SqliteStore
from x_bookmark_digest.sync import SyncOptions, run_sync
from x_bookmark_digest.x_client import BookmarkSource, XApiSource

SCHEMA_VERSION = 1

app = typer.Typer(
    name="xbd",
    help="Universal BYOK X bookmarks archive, FTS5 search engine, CLI, and MCP server.",
    no_args_is_help=True,
    add_completion=False,
)

JsonOpt = Annotated[bool, typer.Option("--json", help="Emit versioned JSON contract on stdout.")]
DataDirOpt = Annotated[Path | None, typer.Option("--data-dir", help="Override data directory.")]
ConfigOpt = Annotated[Path | None, typer.Option("--config", help="Explicit config.yaml path.")]
EnvFileOpt = Annotated[Path | None, typer.Option("--env-file", help="Explicit .env file path.")]
QuietOpt = Annotated[bool, typer.Option("--quiet", "-q", help="Suppress human-readable chatter.")]


def _build_source(cfg: AppConfig) -> BookmarkSource:
    creds = cfg.require_x_credentials()
    return XApiSource(creds, max_wait=cfg.max_wait)


def _today_utc() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _emit_json(
    *,
    command: str,
    status: str,
    data: dict[str, Any],
    stats: dict[str, Any] | None = None,
    errors: list[dict[str, str]] | None = None,
) -> None:
    payload = {
        "schema": SCHEMA_VERSION,
        "command": command,
        "status": status,
        "data": data,
        "stats": stats or {},
        "errors": errors or [],
    }
    typer.echo(json.dumps(payload, ensure_ascii=False))


def _handle_error(
    command: str,
    exc: Exception,
    *,
    as_json: bool,
    secrets: list[str],
) -> None:
    if isinstance(exc, XbdError):
        code = exc.code
        exit_code = exc.exit_code
        message = redact_secrets(exc.message, secrets)
    else:
        code = "INTERNAL_ERROR"
        exit_code = 1
        message = redact_secrets(str(exc), secrets)

    if as_json:
        _emit_json(
            command=command,
            status="error",
            data={},
            errors=[{"code": code, "message": message}],
        )
    else:
        typer.echo(f"Error [{code}]: {message}", err=True)
    raise typer.Exit(code=exit_code)


def _load_cfg(
    *,
    data_dir: Path | None,
    config_path: Path | None,
    env_file: Path | None,
    extra_overrides: dict[str, Any] | None = None,
) -> AppConfig:
    overrides: dict[str, Any] = dict(extra_overrides or {})
    if data_dir is not None:
        overrides["data_dir"] = data_dir
    return load_config(
        config_path=config_path,
        env_file=env_file,
        cli_overrides=overrides,
    )


def _format_markdown(items: list[Bookmark]) -> str:
    lines: list[str] = []
    for bm in items:
        lines.append(f"## @{bm.author.username} ({bm.created_at})")
        lines.append(f"- URL: {bm.url}")
        lines.append(f"- State: {bm.user_state}")
        lines.append("")
        lines.append(bm.text)
        if bm.quoted:
            lines.append("")
            lines.append(f"> Quoted @{bm.quoted.author.username}: {bm.quoted.text}")
        if bm.replied_to:
            lines.append("")
            lines.append(f"> In reply to @{bm.replied_to.author.username}: {bm.replied_to.text}")
        if bm.links:
            lines.append("")
            lines.append("Links: " + ", ".join(bm.links))
        lines.append("")
    return "\n".join(lines).rstrip() + ("\n" if lines else "")


def _print_bookmark_brief(bm: Bookmark) -> None:
    snippet = " ".join(bm.text.split())
    if len(snippet) > 120:
        snippet = snippet[:117] + "..."
    typer.echo(f"[{bm.user_state}] {bm.id} @{bm.author.username} ({bm.created_at}): {snippet}")


@app.command("init")
def cmd_init(
    skip_check: Annotated[
        bool, typer.Option("--skip-check", help="Skip live /2/users/me test.")
    ] = False,
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Interactive BYOK setup wizard writing XDG ~/.config/x-bookmark-digest/.env (chmod 600)."""
    secrets: list[str] = []
    try:
        cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
        target_env = env_file or (cfg.config_dir / ".env")
        target_env.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target_env.parent, 0o700)

        if not quiet and not json_out:
            typer.echo(
                "Enter your X API OAuth 1.0a credentials (User Context, read-only).\n"
                "Create them in X Developer Portal -> Projects & Apps -> Keys and tokens."
            )

        ck = typer.prompt("X_CONSUMER_KEY", hide_input=True).strip()
        cs = typer.prompt("X_CONSUMER_SECRET", hide_input=True).strip()
        at = typer.prompt("X_ACCESS_TOKEN", hide_input=True).strip()
        ats = typer.prompt("X_ACCESS_TOKEN_SECRET", hide_input=True).strip()
        secrets = [s for s in (ck, cs, at, ats) if s]
        if not all((ck, cs, at, ats)):
            raise ConfigError("All four X OAuth 1.0a credentials are required.")

        tmp_path = target_env.with_suffix(".env.tmp")
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            content = (
                f"X_CONSUMER_KEY={ck}\n"
                f"X_CONSUMER_SECRET={cs}\n"
                f"X_ACCESS_TOKEN={at}\n"
                f"X_ACCESS_TOKEN_SECRET={ats}\n"
            )
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp_path, target_env)
        os.chmod(target_env, 0o600)

        verified_user: dict[str, Any] | None = None
        if not skip_check:
            cfg_after = _load_cfg(data_dir=data_dir, config_path=config, env_file=target_env)
            source = _build_source(cfg_after)
            try:
                me = source.get_me()
            finally:
                if hasattr(source, "close"):
                    source.close()
            verified_user = {"user_id": me.id, "username": me.username}

        data = {"env_path": str(target_env), "verified": verified_user}
        if json_out:
            _emit_json(command="init", status="ok", data=data)
        elif not quiet:
            typer.echo(f"Saved credentials (0600) to {target_env}")
            if verified_user:
                typer.echo(
                    f"Verified X account: @{verified_user['username']} ({verified_user['user_id']})"
                )
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("init", exc, as_json=json_out, secrets=secrets)


@app.command("check")
def cmd_check(
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Preflight check: configuration, SQLite DB, and live X API /2/users/me."""
    secrets: list[str] = []
    try:
        cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
        secrets = cfg.secret_values()
        with SqliteStore(cfg.db_path) as store:
            last_402 = store.get_meta("last_402_at")
            db_info = {"ok": True, "path": str(cfg.db_path), "last_402_at": last_402}

        source = _build_source(cfg)
        try:
            me = source.get_me()
        finally:
            if hasattr(source, "close"):
                source.close()

        data = {
            "x_api": {"ok": True, "user_id": me.id, "username": me.username},
            "db": db_info,
            "llm": None,
            "sink": None,
        }
        if json_out:
            _emit_json(command="check", status="ok", data=data)
        elif not quiet:
            typer.echo(f"X API OK: @{me.username} ({me.id})")
            typer.echo(f"DB OK: {cfg.db_path}")
            if db_info["last_402_at"]:
                typer.echo(f"Warning: last 402 CreditsDepleted at {db_info['last_402_at']}")
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("check", exc, as_json=json_out, secrets=secrets)


@app.command("sync")
def cmd_sync(
    full: Annotated[
        bool, typer.Option("--full", help="Import full available bookmark history.")
    ] = False,
    limit: Annotated[
        int | None, typer.Option("--limit", min=1, help="Import newest N as baseline.")
    ] = None,
    seed: Annotated[bool, typer.Option("--seed", help="Mark imported baseline as read.")] = False,
    max_reads: Annotated[
        int | None, typer.Option("--max-reads", min=1, help="Override MAX_READS for this run.")
    ] = None,
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Sync new X bookmarks into the local SQLite + FTS5 archive."""
    secrets: list[str] = []
    t0 = time.monotonic()
    try:
        overrides = {"max_reads": max_reads} if max_reads is not None else None
        cfg = _load_cfg(
            data_dir=data_dir,
            config_path=config,
            env_file=env_file,
            extra_overrides=overrides,
        )
        secrets = cfg.secret_values()
        source = _build_source(cfg)
        try:
            with file_lock(cfg.lock_path), SqliteStore(cfg.db_path) as store:
                opts = SyncOptions(
                    initial_page_size=cfg.initial_page_size,
                    max_reads=cfg.max_reads,
                    daily_max_reads=cfg.daily_max_reads,
                    stop_after_known=cfg.stop_after_known,
                    full=full,
                    limit=limit,
                    seed=seed,
                    max_reads_explicit=max_reads is not None,
                )
                result = run_sync(store, source, options=opts)
        finally:
            if hasattr(source, "close"):
                source.close()

        duration_ms = int((time.monotonic() - t0) * 1000)
        status = "ok" if result.complete else "partial"
        if result.complete and not result.new_ids:
            status = "empty"

        if json_out:
            _emit_json(
                command="sync",
                status=status,
                data=result.to_data_dict(),
                stats={"duration_ms": duration_ms, "new_count": len(result.new_ids)},
            )
        elif not quiet:
            typer.echo(
                f"Sync {status}: new={len(result.new_ids)}, reads={result.reads_used} "
                f"(daily {result.daily_reads_used}/{result.daily_reads_limit}, "
                f"est ${result.est_x_cost_usd:.3f}), gap_open={result.gap_open}"
            )
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("sync", exc, as_json=json_out, secrets=secrets)


@app.command("list")
def cmd_list(
    state: Annotated[str, typer.Option("--state", help="all|unread|read|archived")] = "all",
    author: Annotated[
        str | None, typer.Option("--author", help="Filter by author username.")
    ] = None,
    since: Annotated[
        str | None, typer.Option("--since", help="Filter fetched_at >= ISO UTC.")
    ] = None,
    created_since: Annotated[
        str | None, typer.Option("--created-since", help="Filter created_at >= ISO UTC.")
    ] = None,
    sort: Annotated[str, typer.Option("--sort", help="fetched|created")] = "fetched",
    limit: Annotated[int, typer.Option("--limit", min=1, max=500)] = 20,
    offset: Annotated[int, typer.Option("--offset", min=0)] = 0,
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """List bookmarks from the local archive."""
    secrets: list[str] = []
    try:
        if state not in ("all", "unread", "read", "archived"):
            raise ConfigError(f"Invalid --state: {state}")
        if sort not in ("fetched", "created"):
            raise ConfigError(f"Invalid --sort: {sort}")
        sort_mode: SortMode = sort  # type: ignore[assignment]

        cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
        secrets = cfg.secret_values()
        with SqliteStore(cfg.db_path) as store:
            items, total = store.list_bookmarks(
                state=state,
                author=author,
                since=since,
                created_since=created_since,
                sort=sort_mode,
                limit=limit,
                offset=offset,
            )

        status = "ok" if items else "empty"
        if json_out:
            _emit_json(
                command="list",
                status=status,
                data={
                    "items": [b.to_public_dict() for b in items],
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                },
            )
        elif not quiet:
            for bm in items:
                _print_bookmark_brief(bm)
            typer.echo(f"Showing {len(items)} of {total} bookmarks.")
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("list", exc, as_json=json_out, secrets=secrets)


@app.command("search")
def cmd_search(
    query: Annotated[str, typer.Argument(help="Full-text search query.")],
    state: Annotated[str, typer.Option("--state", help="all|unread|read|archived")] = "all",
    limit: Annotated[int, typer.Option("--limit", min=1, max=500)] = 20,
    offset: Annotated[int, typer.Option("--offset", min=0)] = 0,
    raw_fts: Annotated[bool, typer.Option("--raw-fts", help="Pass raw FTS5 syntax.")] = False,
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Full-text search across locally archived bookmarks (FTS5)."""
    secrets: list[str] = []
    try:
        if state not in ("all", "unread", "read", "archived"):
            raise ConfigError(f"Invalid --state: {state}")
        cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
        secrets = cfg.secret_values()
        with SqliteStore(cfg.db_path) as store:
            items, total = store.search_bookmarks(
                query,
                state=state,
                limit=limit,
                offset=offset,
                raw_fts=raw_fts,
            )

        status = "ok" if items else "empty"
        if json_out:
            _emit_json(
                command="search",
                status=status,
                data={
                    "items": [b.to_public_dict() for b in items],
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                },
            )
        elif not quiet:
            for bm in items:
                _print_bookmark_brief(bm)
            typer.echo(f"Found {total} matching bookmarks.")
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("search", exc, as_json=json_out, secrets=secrets)


@app.command("get")
def cmd_get(
    bookmark_id: Annotated[str, typer.Argument(help="Bookmark / tweet ID.")],
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Show a single archived bookmark by ID."""
    secrets: list[str] = []
    try:
        cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
        secrets = cfg.secret_values()
        with SqliteStore(cfg.db_path) as store:
            bm = store.get_bookmark(bookmark_id)
        if bm is None:
            raise NotFoundError(f"Bookmark not found: {bookmark_id}")

        if json_out:
            _emit_json(command="get", status="ok", data={"item": bm.to_public_dict()})
        elif not quiet:
            typer.echo(_format_markdown([bm]), nl=False)
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("get", exc, as_json=json_out, secrets=secrets)


@app.command("mark")
def cmd_mark(
    ids: Annotated[list[str], typer.Argument(help="Bookmark IDs to update.")],
    state: Annotated[str, typer.Option("--state", help="Target state: read|unread|archived")],
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Update local reading state of one or more bookmarks."""
    secrets: list[str] = []
    try:
        if state not in ("unread", "read", "archived"):
            raise ConfigError(f"Invalid --state: {state} (expected unread|read|archived)")
        target_state: UserState = state  # type: ignore[assignment]
        cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
        secrets = cfg.secret_values()
        with SqliteStore(cfg.db_path) as store:
            updated, not_found = store.mark_bookmarks(ids, target_state)

        status = "ok" if updated else "empty"
        if json_out:
            _emit_json(
                command="mark",
                status=status,
                data={
                    "updated_ids": updated,
                    "not_found_ids": not_found,
                    "state": target_state,
                },
            )
        elif not quiet:
            typer.echo(f"Marked {len(updated)} bookmarks as {target_state}.")
            if not_found:
                typer.echo("Not found: " + ", ".join(not_found), err=True)
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("mark", exc, as_json=json_out, secrets=secrets)


@app.command("export")
def cmd_export(
    state: Annotated[str, typer.Option("--state", help="all|unread|read|archived")] = "all",
    fmt: Annotated[str, typer.Option("--format", help="json|md")] = "md",
    limit: Annotated[int, typer.Option("--limit", min=1, max=5000)] = 500,
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Export archived bookmarks as JSON or Markdown."""
    secrets: list[str] = []
    try:
        if state not in ("all", "unread", "read", "archived"):
            raise ConfigError(f"Invalid --state: {state}")
        if fmt not in ("json", "md"):
            raise ConfigError(f"Invalid --format: {fmt}")

        cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
        secrets = cfg.secret_values()
        with SqliteStore(cfg.db_path) as store:
            items, _ = store.list_bookmarks(state=state, limit=limit, offset=0)

        status = "ok" if items else "empty"
        if json_out:
            data: dict[str, Any] = {"format": fmt, "count": len(items)}
            if fmt == "md":
                data["content"] = _format_markdown(items)
            else:
                data["items"] = [b.to_public_dict() for b in items]
            _emit_json(command="export", status=status, data=data)
        elif not quiet:
            if fmt == "md":
                typer.echo(_format_markdown(items), nl=False)
            else:
                typer.echo(
                    json.dumps([b.to_public_dict() for b in items], ensure_ascii=False, indent=2)
                )
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("export", exc, as_json=json_out, secrets=secrets)


@app.command("status")
def cmd_status(
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Show archive counts, sync state, daily read budget, and recent 402 status."""
    secrets: list[str] = []
    try:
        cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
        secrets = cfg.secret_values()
        today = _today_utc()
        with SqliteStore(cfg.db_path) as store:
            counts = store.counts_by_state()
            data = {
                "counts": counts,
                "last_sync_at": store.get_meta("last_sync_at"),
                "last_complete_sync_at": store.get_meta("last_complete_sync_at"),
                "gap_open": store.get_meta("gap_open") == "1",
                "daily_reads_used": store.get_daily_reads(today),
                "daily_reads_limit": cfg.daily_max_reads,
                "last_402_at": store.get_meta("last_402_at"),
            }

        if json_out:
            _emit_json(command="status", status="ok", data=data)
        elif not quiet:
            typer.echo(
                f"Bookmarks: unread={counts['unread']}, "
                f"read={counts['read']}, archived={counts['archived']}"
            )
            typer.echo(
                f"Last sync: {data['last_sync_at'] or 'never'} "
                f"(complete: {data['last_complete_sync_at'] or 'never'}, "
                f"gap_open={data['gap_open']})"
            )
            typer.echo(
                f"Daily X reads ({today}): {data['daily_reads_used']}/{data['daily_reads_limit']}"
            )
            if data["last_402_at"]:
                typer.echo(f"Warning: last 402 CreditsDepleted at {data['last_402_at']}")
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("status", exc, as_json=json_out, secrets=secrets)


@app.command("mcp")
def cmd_mcp(
    allow_write: Annotated[
        bool,
        typer.Option("--allow-write", help="Also register local mark_bookmarks write tool."),
    ] = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
) -> None:
    """Run the built-in MCP server over stdio (strictly read-only by default)."""
    from x_bookmark_digest.mcp_server import run_mcp_server

    cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
    run_mcp_server(cfg, allow_write=allow_write)


def main() -> None:
    app()


if __name__ == "__main__":
    sys.exit(main())
