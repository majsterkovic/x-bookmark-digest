# x-bookmark-digest

Universal, bring-your-own-key (BYOK) X (Twitter) bookmarks archive, full-text search engine, MCP server, and optional LLM digest pipeline.

You save posts "for later" and never go back. This tool syncs your own X bookmarks into a local SQLite + FTS5 archive using the official pay-per-use X API, with cost controls (small initial page, read budgets, gap-free incremental sync), so you can read, search, and reuse them anywhere:

- **AI agents & assistants** via a built-in **MCP server** (`xbd mcp`, strictly read-only by default — works with Claude Desktop, Claude Code, Hermes Agent, Cursor, etc., with no extra LLM key required).
- **CLI & scripts** (`xbd`) with a stable, versioned `--json` contract.
- **Optional automated digests** (v0.2: cron, Docker) with any configurable OpenAI-compatible LLM and at-least-once chunked delivery to Telegram, a file, or stdout.

> **Status: design phase (Stage 0 X API probe verified; ready for v0.1 implementation).** Nothing is implemented yet.
> See [`docs/PLAN.md`](docs/PLAN.md) for the roadmap and
> [`docs/superpowers/specs/2026-11-30-x-bookmark-digest-design.md`](docs/superpowers/specs/2026-11-30-x-bookmark-digest-design.md) for the full specification.

## Architecture

Two decoupled layers — install once, provide only the keys you actually use:

1. **v0.1 — Core archive, CLI & MCP (requires X API keys only):** incremental gap-free `sync` via official X API (OAuth 1.0a, owned reads), including `note_tweet`, quoted tweets, links, and media `alt_text`, stored in local SQLite + FTS5 (`list`, `search`, `get`, `mark`, `export`, `status`, and read-only `xbd mcp`).
2. **v0.2 — Optional digest module (requires an OpenAI-compatible LLM only when used):** configurable `MODEL` and `OPENAI_BASE_URL`, user `focus` profile, optional article reader (`trafilatura`), chunked delivery to Telegram / file / stdout for headless cron setups.

## License

MIT (planned).
