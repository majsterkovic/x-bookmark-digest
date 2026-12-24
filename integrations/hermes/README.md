# Hermes Agent integration

Run `xbd mcp` in **strictly read-only mode** (without `--allow-write`).
Do not expose `xbd sync` to the agent directly — run `xbd sync` from a separate cron/systemd timer so a looping agent can never drain X API credits.

## Security note

Bookmark texts come from untrusted third parties on X. Because an autonomous agent like Hermes may have access to other tools (vault, shell, Telegram), keep `x-bookmarks` strictly read-only (`mode=ro` SQLite) and review tool permissions on the Hermes side.

## MCP config (`mcp-config.example.json`)

Point Hermes's MCP configuration at [`mcp-config.example.json`](mcp-config.example.json), replacing `/path/to/x-bookmark-digest` and `/path/to/data` with your local paths.
