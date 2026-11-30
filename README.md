# x-bookmark-digest

Digest of your X (Twitter) bookmarks, delivered where you read.

You save posts "for later" and never go back. This tool reads your new
bookmarks, summarises each one with an LLM, and produces a single digest, so a
bookmark becomes something you actually read.

> **Status: design phase.** Nothing is implemented yet.
> See [`docs/PLAN.md`](docs/PLAN.md) for the plan and
> [`docs/superpowers/specs/`](docs/superpowers/specs/) for the core design.

## Planned shape

A **core** library with a CLI (`xbd`) and a stable JSON contract:

- reads your own bookmarks through the official X API (pay-per-use, owned reads),
- summarises with any OpenAI-compatible endpoint (the LLM gets text only and has no tools),
- delivers to Telegram, a file, or stdout,
- idempotent and resumable: each bookmark appears in exactly one delivered digest.

Thin wrappers on top of the core come later: a Claude skill, a Hermes Agent
plugin, and a standalone Docker service.

## License

MIT (planned).
