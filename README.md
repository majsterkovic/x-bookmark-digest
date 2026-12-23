# x-bookmark-digest

Universal, bring-your-own-key (BYOK) X (Twitter) bookmarks archive, full-text search engine, CLI (`xbd`), and read-only MCP server.

You save posts "for later" and never go back. `xbd` syncs your own X bookmarks into a local SQLite + FTS5 archive using the official pay-per-use X API, with cost controls (small initial page, read budgets, gap-free incremental sync), so you can read, search, and reuse them anywhere:

- **AI agents & assistants** via the built-in **MCP server** (`xbd mcp`, strictly read-only by default — works with Claude Desktop, Claude Code, Hermes Agent, Cursor, etc., with **no extra LLM key required**).
- **CLI & scripts** (`xbd`) with a stable, versioned `--json` contract (`schema: 1`).
- **Optional automated digests** *(planned v0.2)* with any configurable OpenAI-compatible LLM and chunked delivery to Telegram, a file, or stdout.

> **Status: `v0.1` implemented** (core archive, gap-free sync, FTS5 search, CLI `--json`, read-only MCP server).
> See [`docs/PLAN.md`](docs/PLAN.md) for the roadmap and
> [`docs/superpowers/specs/2026-11-30-x-bookmark-digest-design.md`](docs/superpowers/specs/2026-11-30-x-bookmark-digest-design.md) for the full specification.

## Quickstart (BYOK)

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync
uv run xbd init            # writes XDG ~/.config/x-bookmark-digest/.env (0600) & verifies /2/users/me
uv run xbd sync --limit 25 # baseline import (or --full / --seed)
uv run xbd sync            # incremental gap-free sync (small first page = 15)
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

## Architecture

1. **v0.1 — Core archive, CLI & MCP (X API keys only):** gap-free incremental `sync` via official X API (OAuth 1.0a, owned reads), including `note_tweet`, quoted & replied-to tweets, `article`, links, and media `alt_text`, stored in local SQLite + FTS5 (`list`, `search`, `get`, `mark`, `export`, `status`, `mcp`).
2. **v0.2 — Optional digest module (planned):** configurable `MODEL` and `OPENAI_BASE_URL`, user `focus` profile, optional `trafilatura` reader, at-least-once chunked delivery to Telegram / file / stdout for headless cron setups.

## License

MIT.
