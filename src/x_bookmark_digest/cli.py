"""Typer CLI (`xbd`) with versioned JSON contract (`schema: 1`)."""

from __future__ import annotations

import html
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from x_bookmark_digest.config import AppConfig, load_config
from x_bookmark_digest.digest import render_for_format, run_digest, run_send
from x_bookmark_digest.errors import ConfigError, DeliveryError, NotFoundError, XbdError
from x_bookmark_digest.lock import file_lock
from x_bookmark_digest.models import Bookmark, SortMode, UserState
from x_bookmark_digest.reader import HttpReader, NullReader, Reader
from x_bookmark_digest.redact import redact_secrets
from x_bookmark_digest.sinks import FileSink, Sink, StdoutSink, TelegramSink
from x_bookmark_digest.store import SqliteStore
from x_bookmark_digest.summariser import OpenAICompatSummariser, Summariser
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


def _build_summariser(cfg: AppConfig) -> Summariser:
    llm_cfg = cfg.require_llm_config()
    return OpenAICompatSummariser(
        llm_cfg,
        language=cfg.digest_language,
        focus=cfg.digest_focus,
        input_max_chars=cfg.summary_input_max_chars,
    )


def _build_reader(cfg: AppConfig) -> Reader:
    if cfg.reader_enabled:
        return HttpReader(max_chars=cfg.reader_max_chars)
    return NullReader()


def _build_sink(cfg: AppConfig, sink_name: str) -> Sink:
    if sink_name == "stdout":
        return StdoutSink(writer=typer.echo)
    if sink_name == "file":
        return FileSink(cfg.require_output_dir())
    if sink_name == "telegram":
        return TelegramSink(cfg.require_telegram_config(), max_wait=cfg.max_wait)
    raise ConfigError(f"Invalid --sink: {sink_name} (expected telegram|file|stdout)")


def _send_error_alert(cfg: AppConfig, sink_name: str, exc: XbdError) -> None:
    """Best-effort alert via the configured sink on fatal run errors."""
    if sink_name != "telegram":
        return
    try:
        sink = _build_sink(cfg, sink_name)
    except Exception:
        return
    safe_msg = html.escape(redact_secrets(exc.message, cfg.secret_values()))
    body = f"<b>xbd run alert [{html.escape(exc.code)}]</b>\n{safe_msg}"
    try:
        sink.deliver_chunk(body, digest_id="alert", seq=0)
    except Exception:
        pass
    finally:
        if hasattr(sink, "close"):
            sink.close()


def _merge_env_lines(existing_text: str, updates: dict[str, str]) -> str:
    """Update only the specified keys in a .env file while preserving other keys/comments."""
    remaining = dict(updates)
    out_lines: list[str] = []
    for raw_line in existing_text.splitlines():
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                out_lines.append(f"{key}={remaining.pop(key)}")
                continue
        out_lines.append(raw_line)
    for key, val in remaining.items():
        out_lines.append(f"{key}={val}")
    return "\n".join(out_lines).rstrip("\n") + "\n"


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

        # Verify BEFORE overwriting existing credentials unless --skip-check
        verified_user: dict[str, Any] | None = None
        if not skip_check:
            cfg_probe = load_config(
                env={
                    **os.environ,
                    "X_CONSUMER_KEY": ck,
                    "X_CONSUMER_SECRET": cs,
                    "X_ACCESS_TOKEN": at,
                    "X_ACCESS_TOKEN_SECRET": ats,
                },
                config_path=config,
                env_file=env_file,
                cli_overrides={"data_dir": data_dir} if data_dir is not None else None,
            )
            source = _build_source(cfg_probe)
            try:
                me = source.get_me()
            finally:
                if hasattr(source, "close"):
                    source.close()
            verified_user = {"user_id": me.id, "username": me.username}

        target_env.parent.mkdir(parents=True, exist_ok=True)
        if env_file is None:
            os.chmod(target_env.parent, 0o700)

        existing_text = target_env.read_text(encoding="utf-8") if target_env.is_file() else ""
        merged_content = _merge_env_lines(
            existing_text,
            {
                "X_CONSUMER_KEY": ck,
                "X_CONSUMER_SECRET": cs,
                "X_ACCESS_TOKEN": at,
                "X_ACCESS_TOKEN_SECRET": ats,
            },
        )

        tmp_path = target_env.with_suffix(".env.tmp")
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, merged_content.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp_path, target_env)
        os.chmod(target_env, 0o600)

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
    with_llm: Annotated[
        bool, typer.Option("--with-llm", help="Also validate LLM configuration.")
    ] = False,
    sink: Annotated[
        str | None, typer.Option("--sink", help="Also validate sink config (telegram|file|stdout).")
    ] = None,
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Preflight check: configuration, SQLite DB, live X API /2/users/me, optional LLM/sink."""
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

        llm_info: dict[str, Any] | None = None
        if with_llm:
            llm_cfg = cfg.require_llm_config()
            llm_info = {"ok": True, "base_url": llm_cfg.base_url, "model": llm_cfg.model}

        sink_info: dict[str, Any] | None = None
        if sink is not None:
            if sink == "telegram":
                cfg.require_telegram_config()
            elif sink == "file":
                cfg.require_output_dir()
            elif sink != "stdout":
                raise ConfigError(f"Invalid --sink: {sink}")
            sink_info = {"ok": True, "sink": sink}

        data = {
            "x_api": {"ok": True, "user_id": me.id, "username": me.username},
            "db": db_info,
            "llm": llm_info,
            "sink": sink_info,
        }
        if json_out:
            _emit_json(command="check", status="ok", data=data)
        elif not quiet:
            typer.echo(f"X API OK: @{me.username} ({me.id})")
            typer.echo(f"DB OK: {cfg.db_path}")
            if llm_info:
                typer.echo(f"LLM config OK: {llm_info['model']} @ {llm_info['base_url']}")
            if sink_info:
                typer.echo(f"Sink config OK: {sink_info['sink']}")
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
        int | None,
        typer.Option(
            "--limit",
            min=1,
            help="First import: fetch the newest N. On a non-empty archive it only caps reads "
            "and does not reach older bookmarks (use --full for those).",
        ),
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


@app.command("digest")
def cmd_digest(
    preview: Annotated[
        bool, typer.Option("--preview", help="Render preview without sending.")
    ] = False,
    fmt: Annotated[str, typer.Option("--format", help="Preview format: text|md|telegram")] = "text",
    include_existing: Annotated[
        bool,
        typer.Option(
            "--include-existing", help="Include unread bookmarks fetched before digest activation."
        ),
    ] = False,
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Summarise pending unread bookmarks (optional LLM, never mutates delivery table)."""
    secrets: list[str] = []
    t0 = time.monotonic()
    try:
        if fmt not in ("text", "md", "telegram"):
            raise ConfigError(f"Invalid --format: {fmt} (expected text|md|telegram)")
        cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
        secrets = cfg.secret_values()
        summariser = _build_summariser(cfg)
        reader = _build_reader(cfg)
        try:
            with file_lock(cfg.lock_path), SqliteStore(cfg.db_path) as store:
                res = run_digest(
                    store,
                    summariser,
                    reader,
                    include_existing=include_existing,
                    max_attempts=cfg.max_attempts,
                    concurrency=cfg.concurrency,
                )
                chunks: list[str] = []
                if preview and (res.ready_entries or res.ready_skipped):
                    bms: dict[str, Bookmark] = {}
                    for e in res.ready_entries:
                        bm = store.get_bookmark(e.bookmark_id)
                        if bm is not None:
                            bms[e.bookmark_id] = bm
                    for bm, _ in res.ready_skipped:
                        bms[bm.id] = bm
                    chunks = render_for_format(
                        fmt,
                        res.ready_entries,
                        bms,
                        skipped=res.ready_skipped,
                        top_n=cfg.top_n,
                        language=cfg.digest_language,
                    )
        finally:
            if hasattr(summariser, "close"):
                summariser.close()
            if hasattr(reader, "close"):
                reader.close()

        duration_ms = int((time.monotonic() - t0) * 1000)
        status = "ok" if (res.ready_entries or res.ready_skipped) else "empty"
        data: dict[str, Any] = {
            "enqueued": res.enqueued,
            "summarised": res.summarised,
            "failed": res.failed,
            "skipped": res.skipped,
            "ready_entries": len(res.ready_entries),
            "ready_skipped": len(res.ready_skipped),
        }
        if preview:
            data["format"] = fmt
            data["chunks"] = chunks

        if json_out:
            _emit_json(
                command="digest",
                status=status,
                data=data,
                stats={
                    "duration_ms": duration_ms,
                    "input_tokens": res.input_tokens,
                    "output_tokens": res.output_tokens,
                },
            )
        elif not quiet:
            if preview and chunks:
                for chunk in chunks:
                    typer.echo(chunk)
            else:
                typer.echo(
                    f"Digest ready: summarised={res.summarised}, failed={res.failed}, "
                    f"skipped={res.skipped}, ready={len(res.ready_entries)} "
                    f"(tokens in={res.input_tokens}, out={res.output_tokens})"
                )
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("digest", exc, as_json=json_out, secrets=secrets)


@app.command("send")
def cmd_send(
    sink: Annotated[
        str, typer.Option("--sink", help="Delivery sink: telegram|file|stdout")
    ] = "stdout",
    discard_pending: Annotated[
        bool,
        typer.Option(
            "--discard-pending", help="Discard an unfinished pending digest for this sink."
        ),
    ] = False,
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Deliver ready digest (or resume unfinished chunk delivery) to the chosen sink."""
    secrets: list[str] = []
    t0 = time.monotonic()
    try:
        cfg = _load_cfg(data_dir=data_dir, config_path=config, env_file=env_file)
        secrets = cfg.secret_values()
        captured_stdout: list[str] = []
        if json_out and sink == "stdout":
            sink_adapter: Sink = StdoutSink(writer=captured_stdout.append)
        else:
            sink_adapter = _build_sink(cfg, sink)
        try:
            with file_lock(cfg.lock_path), SqliteStore(cfg.db_path) as store:
                if discard_pending:
                    discarded_id = store.discard_pending_digest(sink)
                    data = {"discarded_digest_id": discarded_id, "sink": sink}
                    if json_out:
                        _emit_json(
                            command="send",
                            status="ok" if discarded_id else "empty",
                            data=data,
                        )
                    elif not quiet:
                        typer.echo(
                            f"Discarded pending digest {discarded_id}"
                            if discarded_id
                            else f"No pending digest for sink {sink}."
                        )
                    return

                res = run_send(
                    store,
                    sink_name=sink,
                    sink=sink_adapter,
                    language=cfg.digest_language,
                    top_n=cfg.top_n,
                )
        finally:
            if hasattr(sink_adapter, "close"):
                sink_adapter.close()

        duration_ms = int((time.monotonic() - t0) * 1000)
        data: dict[str, Any] = {
            "digest_id": res.digest_id,
            "sink": res.sink,
            "chunks_sent": res.chunks_sent,
            "chunks_total": res.chunks_total,
            "entries_count": res.entries_count,
            "skipped_count": res.skipped_count,
        }
        if captured_stdout:
            data["chunks"] = captured_stdout
        if json_out:
            _emit_json(
                command="send",
                status=res.status,
                data=data,
                stats={"duration_ms": duration_ms},
            )
        elif not quiet and sink != "stdout":
            if res.status == "empty":
                typer.echo("Nothing to send.")
            else:
                typer.echo(
                    f"Sent digest {res.digest_id} to {res.sink}: "
                    f"entries={res.entries_count}, skipped={res.skipped_count}, "
                    f"chunks={res.chunks_sent}/{res.chunks_total}"
                )
    except typer.Exit:
        raise
    except Exception as exc:
        _handle_error("send", exc, as_json=json_out, secrets=secrets)


@app.command("run")
def cmd_run(
    sink: Annotated[
        str, typer.Option("--sink", help="Delivery sink: telegram|file|stdout")
    ] = "stdout",
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Sync + summarise only; do not send or mark delivered."),
    ] = False,
    full: Annotated[bool, typer.Option("--full", help="Initial full import mode.")] = False,
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, help="Newest N on first import; later only a read cap."),
    ] = None,
    seed: Annotated[bool, typer.Option("--seed", help="Mark imported baseline as read.")] = False,
    max_reads: Annotated[int | None, typer.Option("--max-reads", min=1)] = None,
    include_existing: Annotated[
        bool, typer.Option("--include-existing", help="Include pre-existing unread bookmarks.")
    ] = False,
    json_out: JsonOpt = False,
    data_dir: DataDirOpt = None,
    config: ConfigOpt = None,
    env_file: EnvFileOpt = None,
    quiet: QuietOpt = False,
) -> None:
    """Full automated pipeline for cron: sync -> digest -> send."""
    secrets: list[str] = []
    cfg: AppConfig | None = None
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
        summariser = _build_summariser(cfg)
        reader = _build_reader(cfg)
        captured_stdout: list[str] = []
        if dry_run:
            sink_adapter: Sink | None = None
        elif json_out and sink == "stdout":
            sink_adapter = StdoutSink(writer=captured_stdout.append)
        else:
            sink_adapter = _build_sink(cfg, sink)
        try:
            with file_lock(cfg.lock_path), SqliteStore(cfg.db_path) as store:
                sync_res = run_sync(
                    store,
                    source,
                    options=SyncOptions(
                        initial_page_size=cfg.initial_page_size,
                        max_reads=cfg.max_reads,
                        daily_max_reads=cfg.daily_max_reads,
                        stop_after_known=cfg.stop_after_known,
                        full=full,
                        limit=limit,
                        seed=seed,
                        max_reads_explicit=max_reads is not None,
                    ),
                )
                dig_res = run_digest(
                    store,
                    summariser,
                    reader,
                    include_existing=include_existing,
                    max_attempts=cfg.max_attempts,
                    concurrency=cfg.concurrency,
                )
                send_data: dict[str, Any] | None = None
                if not dry_run and sink_adapter is not None:
                    send_res = run_send(
                        store,
                        sink_name=sink,
                        sink=sink_adapter,
                        language=cfg.digest_language,
                        top_n=cfg.top_n,
                    )
                    send_data = {
                        "status": send_res.status,
                        "digest_id": send_res.digest_id,
                        "sink": send_res.sink,
                        "chunks_sent": send_res.chunks_sent,
                        "chunks_total": send_res.chunks_total,
                        "entries_count": send_res.entries_count,
                        "skipped_count": send_res.skipped_count,
                    }
                    if captured_stdout:
                        send_data["chunks"] = captured_stdout
        finally:
            for resource in (source, summariser, reader, sink_adapter):
                if resource is not None and hasattr(resource, "close"):
                    resource.close()

        duration_ms = int((time.monotonic() - t0) * 1000)
        if not sync_res.complete:
            overall_status = "partial"
        elif send_data is not None and send_data["status"] == "empty" and not sync_res.new_ids:
            overall_status = "empty"
        else:
            overall_status = "ok"

        data = {
            "dry_run": dry_run,
            "sync": sync_res.to_data_dict(),
            "digest": {
                "enqueued": dig_res.enqueued,
                "summarised": dig_res.summarised,
                "failed": dig_res.failed,
                "skipped": dig_res.skipped,
                "ready_entries": len(dig_res.ready_entries),
                "ready_skipped": len(dig_res.ready_skipped),
            },
            "sent": send_data,
        }
        stats = {
            "duration_ms": duration_ms,
            "input_tokens": dig_res.input_tokens,
            "output_tokens": dig_res.output_tokens,
            "est_x_cost_usd": sync_res.est_x_cost_usd,
        }
        if json_out:
            _emit_json(command="run", status=overall_status, data=data, stats=stats)
        elif not quiet:
            if dry_run:
                typer.echo(
                    "Dry-run complete (note: X API credits were consumed during sync; "
                    f"reads={sync_res.reads_used}, summarised={dig_res.summarised})."
                )
            else:
                typer.echo(
                    f"Run {overall_status}: new={len(sync_res.new_ids)}, "
                    f"summarised={dig_res.summarised}, "
                    f"sent={send_data['entries_count'] if send_data else 0}"
                )
    except typer.Exit:
        raise
    except XbdError as exc:
        if cfg is not None and not dry_run and not isinstance(exc, DeliveryError):
            _send_error_alert(cfg, sink, exc)
        _handle_error("run", exc, as_json=json_out, secrets=secrets)
    except Exception as exc:
        _handle_error("run", exc, as_json=json_out, secrets=secrets)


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
