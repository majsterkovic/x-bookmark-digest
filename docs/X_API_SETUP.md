# X API Setup Guide (BYOK — Bring Your Own Keys)

`xbd` reads your own X bookmarks through the official X API v2 using **OAuth 1.0a User Context** (read-only) and pay-per-use credits (~$0.001 per bookmark read).

## 1. Create an app in X Developer Portal

1. Sign in at <https://developer.x.com/> and open **Projects & Apps**.
2. Create a Project and an App (or reuse an existing personal app).
3. Under **User authentication settings**, ensure **Read** permissions are enabled (write permissions are **not** needed).
4. Under **Keys and tokens**, generate and copy the four OAuth 1.0a values:
   - **API Key** → `X_CONSUMER_KEY`
   - **API Key Secret** → `X_CONSUMER_SECRET`
   - **Access Token** → `X_ACCESS_TOKEN`
   - **Access Token Secret** → `X_ACCESS_TOKEN_SECRET`
5. Ensure your account has pay-per-use API credits topped up (if empty, X returns HTTP `402 credits depleted`).

## 2. Configure `xbd` locally

Run the interactive wizard:

```bash
xbd init
```

This verifies your credentials against `GET /2/users/me` **before** saving, writes them with `0600` permissions to `~/.config/x-bookmark-digest/.env`, and preserves any existing `OPENAI_*` or `TELEGRAM_*` variables already in that file.

> `xbd` never auto-loads `.env` from the current working directory. Use `~/.config/x-bookmark-digest/.env`, process environment variables (including `XBD_*` prefixed variants in containers), or explicit `--env-file`.

## 3. First sync (baseline choice)

On an empty database, `xbd sync` requires choosing a baseline mode explicitly so you control initial cost:

- **Small start (recommended):** `xbd sync --limit 25` (~$0.025) — imports the 25 newest bookmarks as `unread` and anchors them.
- **Ignore old history:** `xbd sync --seed --limit 25` (or `xbd sync --seed` for full history) — marks baseline items as `read` so only future bookmarks show as `unread`.
- **Full archive import:** `xbd sync --full` (up to ~800 bookmarks ≈ $0.80). If your history exceeds `DAILY_MAX_READS`, subsequent runs resume from the saved cursor without re-reading already imported pages.

After the baseline is complete, run plain `xbd sync` (manually or via cron). An empty sync reads at most `INITIAL_PAGE_SIZE=15` bookmarks (~$0.015), and `DAILY_MAX_READS=500` caps daily spend in SQLite.
