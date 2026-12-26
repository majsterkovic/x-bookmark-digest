# x-bookmark-digest

Universal, bring-your-own-key (BYOK) X (Twitter) bookmarks archive, full-text search engine, CLI (`xbd`), read-only MCP server, and optional LLM digest pipeline.

You save posts "for later" and never go back. `xbd` syncs your own X bookmarks into a local SQLite + FTS5 archive using the official pay-per-use X API, with strict cost controls (small initial page, read budgets, gap-free incremental sync), so you can read, search, and reuse them anywhere:

- **AI agents & assistants** via the built-in **MCP server** (`xbd mcp`, strictly read-only by default — works with Claude Desktop, Claude Code, Hermes Agent, Cursor, etc., with **no extra LLM key required**).
- **CLI & scripts** (`xbd`) with a stable, versioned `--json` contract (`schema: 1`).
- **Automated digests** (`xbd digest`, `xbd send`, `xbd run` for cron / Docker) with any configurable OpenAI-compatible LLM, optional SSRF-safe article reader, and resumable at-least-once delivery to Telegram, a file, or stdout.

> **Status: `v0.3` + integrations ready** (core archive + gap-free sync + FTS5 + CLI `--json` + strictly read-only MCP server + optional LLM digest & Telegram/file/stdout delivery + Claude/Hermes/Docker/cron integrations + CI).
> See [`docs/X_API_SETUP.md`](docs/X_API_SETUP.md) for X Developer Portal setup, [`docs/PLAN.md`](docs/PLAN.md) for the roadmap, and
> [`docs/superpowers/specs/2026-11-30-x-bookmark-digest-design.md`](docs/superpowers/specs/2026-11-30-x-bookmark-digest-design.md) for the full specification.

## Quickstart (BYOK)

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync                     # core v0.1 + v0.2
# uv sync --extra reader    # optional: install trafilatura for HttpReader

uv run xbd init             # writes XDG ~/.config/x-bookmark-digest/.env (0600) & checks /2/users/me
uv run xbd sync --limit 25  # baseline import (or --full / --seed)
uv run xbd sync             # incremental gap-free sync (small first page = 15)
uv run xbd list
uv run xbd search "NVIDIA"
uv run xbd status --json
```

`xbd` **never** auto-loads `.env` from the current working directory. Credentials and settings follow strict precedence:
CLI flags > process env > explicit `--config`/`--env-file` > `~/.config/x-bookmark-digest/` (`config.yaml`, `.env`).

## MCP Server (Claude / Hermes / Cursor)

Run over `stdio` (strictly read-only by default; zero X API calls, zero LLM keys needed):

```json
{
  "mcpServers": {
    "x-bookmarks": {
      "command": "uv",
      "args": ["run", "--project", "/path/to/x-bookmark-digest", "xbd", "mcp"]
    }
  }
}
```

Pass `--allow-write` to additionally expose `mark_bookmarks` for updating local `unread`/`read`/`archived` state.

## Optional Automated Digests (Cron / Telegram / File)

Configure any OpenAI-compatible endpoint (`OPENAI_BASE_URL`, `OPENAI_API_KEY`, `MODEL`) and optional `DIGEST_FOCUS` + `DIGEST_LANGUAGE` in `~/.config/x-bookmark-digest/.env` or `config.yaml`:

```bash
uv run xbd check --with-llm --sink telegram
uv run xbd digest --preview --format md --include-existing
uv run xbd send --sink telegram
uv run xbd run --sink telegram          # full cron pipeline: sync -> digest -> send
uv run xbd run --sink file --dry-run    # sync + summarise only (does not deliver)
```

## Architecture

1. **Layer 1 (`v0.1` — X API keys only):** gap-free incremental `sync` via official X API (OAuth 1.0a, owned reads), including `note_tweet`, quoted & replied-to tweets, `article`, links, and media `alt_text`, stored in local SQLite + FTS5 (`list`, `search`, `get`, `mark`, `export`, `status`, `mcp`).
2. **Layer 2 (`v0.2` — optional LLM & delivery):** configurable OpenAI-compatible `Summariser` (zero tools, prompt-injection guards, systemic vs per-item error isolation), optional SSRF-safe `HttpReader`, Telegram HTML (`<= 4096`) / Markdown / Text renderers, and resumable per-chunk `digest_messages` delivery.

## Integrations (`integrations/`)

- **Claude Desktop / Claude Code:** [`integrations/claude/SKILL.md`](integrations/claude/SKILL.md) and [`integrations/claude/mcp-config.example.json`](integrations/claude/mcp-config.example.json)
- **Hermes Agent:** [`integrations/hermes/README.md`](integrations/hermes/README.md) (strictly read-only MCP)
- **Cron & systemd:** [`integrations/cron/crontab.example`](integrations/cron/crontab.example), [`xbd-sync.service`](integrations/cron/xbd-sync.service), [`xbd-sync.timer`](integrations/cron/xbd-sync.timer)
- **Docker:** [`Dockerfile`](Dockerfile) (non-root UID 10001) and [`integrations/docker/compose.example.yaml`](integrations/docker/compose.example.yaml)

## License

MIT — see [`LICENSE`](LICENSE).
