# Architecture

How `xbd` works and which guarantees it keeps. For X keys see [`X_API_SETUP.md`](X_API_SETUP.md); for all settings and defaults see [`.env.example`](../.env.example).

## Two independent layers

| Layer | Needs | Does |
|---|---|---|
| 1. Archive | X API keys | `sync` into SQLite + FTS5, then `list` / `search` / `get` / `mark` / `export` / `mcp` locally, offline and free |
| 2. Digest (optional) | any OpenAI-compatible LLM, optionally Telegram | summarise unread bookmarks, render, deliver |

Layer 1 never requires an LLM key. The tool only reads from X and never changes your account. The public contract is the CLI and MCP server, not the Python modules.

## Gap-free sync

X returns bookmarks most recently *saved* first, and every returned post costs money. `sync` therefore stops early, but must never skip a bookmark silently:

- **Small first page.** A run with nothing new reads at most `INITIAL_PAGE_SIZE` posts.
- **Hard budgets.** `MAX_READS` limits a run, `DAILY_MAX_READS` limits a UTC day (counted in the database).
- **Anchors.** New rows are stored with `anchored = 0`. Only a run that reaches known territory (`STOP_AFTER_KNOWN` consecutive *anchored* rows) or the end of the list anchors them.
- **Interrupted runs.** On a budget stop, 402, 429 or network error, `gap_open` and the pagination token are saved. The next `sync` resumes from there; if the token expired, it walks from the top, and unanchored rows do not count as known.
- **First run** needs an explicit choice: `--full`, `--limit N` or `--seed`. On a non-empty archive `--limit` only caps reads.

A file lock prevents concurrent syncs.

## Search

FTS5 with `unicode61 remove_diacritics 2`. Polish `ł` is folded to `l` in the index and in queries, because SQLite does not do it. Query tokens are quoted, so `C++` or `S&P 500` cannot cause a syntax error; `--raw-fts` enables native FTS5 syntax. There is no stemming.

## MCP server

`xbd mcp` opens SQLite with `mode=ro` and makes no X API calls. `mark_bookmarks` is registered only with `--allow-write`. Syncing is deliberately not exposed, so an agent loop cannot spend X credits.

Bookmark content is untrusted. The server labels it as such, but that does not prevent prompt injection in an agent that also has shell, file or network tools: isolate those in the MCP client.

## Digest pipeline

```
pending ── summarised ── delivered
   │  ▲
failed ┘ ── (MAX_ATTEMPTS) ── skipped ── skipped_reported
```

- One bookmark is one LLM call. The model gets no tools, and the input is wrapped in a randomly named delimiter.
- System errors (auth, rate limit, network) stop the run without using up attempts. Only invalid output for a specific bookmark does.
- `digest` prepares entries, `send` delivers them, `run` does sync, digest and send.
- Delivery is **at least once per message chunk**: a crash between Telegram's reply and the database write can repeat one chunk. An interrupted delivery resumes with the missing chunks.
- `HttpReader` (off by default) fetches the first external link. It blocks non-public addresses on every redirect and pins DNS.

## JSON contract and exit codes

With `--json`, each command prints one object:

```json
{"schema": 1, "command": "sync", "status": "ok|empty|partial|error", "data": {}, "stats": {}, "errors": [{"code": "...", "message": "..."}]}
```

New optional fields do not change `schema`; removing, renaming or retyping a field does.

| Code | Meaning |
|---|---|
| 0 | ok or empty |
| 1 | other error |
| 2 | configuration, or first-run mode missing |
| 3 | X authentication |
| 4 | X credits depleted (402) |
| 5 | rate limit or read budget |
| 6 | LLM |
| 7 | delivery |
| 8 | locked by another process |

## Ideas for later

- `sync_bookmarks` over MCP behind `--allow-sync`, with a cooldown
- `xbd fetch-post <url>` for a single post or thread
- matching bookmarks with local Markdown notes (e.g. Obsidian)
- full native X Articles, if the API returns them
- more sinks (webhook, RSS, e-mail)
