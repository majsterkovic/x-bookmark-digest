"""Deterministic digest sorting and renderers (Text, Markdown, Telegram HTML)."""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence

from x_bookmark_digest.models import Bookmark, Entry

_PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}
_MAX_RENDER_SUMMARY = 800
_MAX_RENDER_WHY = 300


def _clamp(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _safe_md(text: str) -> str:
    """Neutralize Markdown image embeds so untrusted text cannot trigger remote image fetches."""
    return text.replace("![", r"\![")


def sort_entries(entries: Sequence[Entry], bookmarks: Mapping[str, Bookmark]) -> list[Entry]:
    """Sort deterministically: priority (high > medium > low), created_at DESC, id DESC."""
    by_id = sorted(entries, key=lambda e: e.bookmark_id, reverse=True)
    by_created = sorted(
        by_id,
        key=lambda e: bookmarks[e.bookmark_id].created_at if e.bookmark_id in bookmarks else "",
        reverse=True,
    )
    return sorted(by_created, key=lambda e: _PRIORITY_RANK[e.priority])


def split_top_and_rest(
    sorted_entries: Sequence[Entry], *, top_n: int = 10
) -> tuple[list[Entry], list[Entry]]:
    """Top = first `top_n` entries with priority >= medium; rest in short form."""
    top: list[Entry] = []
    rest: list[Entry] = []
    for entry in sorted_entries:
        if len(top) < top_n and entry.priority in ("high", "medium"):
            top.append(entry)
        else:
            rest.append(entry)
    return top, rest


def _pack_blocks(blocks: Sequence[str], *, max_len: int) -> list[str]:
    chunks: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= max_len:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = block
    if current:
        chunks.append(current)
    return chunks or [""]


def _bookmark_context_note(bm: Bookmark | None) -> str:
    if bm is None:
        return ""
    notes: list[str] = []
    if bm.quoted:
        notes.append(f"quotes @{bm.quoted.author.username}")
    if bm.replied_to:
        notes.append(f"reply to @{bm.replied_to.author.username}")
    if bm.media:
        notes.append(f"{len(bm.media)} media")
    return f" [{', '.join(notes)}]" if notes else ""


def render_telegram_html(
    entries: Sequence[Entry],
    bookmarks: Mapping[str, Bookmark],
    *,
    skipped: Sequence[tuple[Bookmark, str]] = (),
    top_n: int = 10,
    language: str = "en",
    max_len: int = 4096,
) -> list[str]:
    """Render digest as valid, balanced Telegram HTML chunks (<= max_len chars each).

    Text is clamped BEFORE HTML wrapping so tags are never sliced mid-element.
    """
    ordered = sort_entries(entries, bookmarks)
    top, rest = split_top_and_rest(ordered, top_n=top_n)

    header = (
        f"<b>X Bookmarks Digest</b> ({len(ordered)} summarised"
        + (f", {len(skipped)} unprocessed" if skipped else "")
        + ")"
    )
    blocks: list[str] = [header]

    if top:
        blocks.append("<b>Top</b>")
        for entry in top:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            ctx = html.escape(_bookmark_context_note(bm))
            tags = " ".join(f"#{html.escape(_clamp(t.lstrip('#'), 40))}" for t in entry.tags[:3])
            tag_line = f"\n<i>{tags}</i>" if tags else ""
            summary_html = html.escape(_clamp(entry.summary, _MAX_RENDER_SUMMARY))
            why_html = html.escape(_clamp(entry.why_it_matters, _MAX_RENDER_WHY))
            block = (
                f"<b>[{html.escape(entry.priority.upper())}] {html.escape(author)}</b>{ctx}\n"
                f"{summary_html}\n"
                f"<i>Why:</i> {why_html}{tag_line}\n"
                f'<a href="{html.escape(url, quote=True)}">Open on X</a>'
            )
            if len(block) > max_len:
                # Re-clamp summary tightly before wrapping so HTML tags stay balanced
                budget = max(100, max_len - 400)
                summary_html = html.escape(_clamp(entry.summary, budget))
                block = (
                    f"<b>[{html.escape(entry.priority.upper())}] {html.escape(author)}</b>{ctx}\n"
                    f"{summary_html}\n"
                    f'<a href="{html.escape(url, quote=True)}">Open on X</a>'
                )
            blocks.append(block)

    if rest:
        blocks.append("<b>More</b>")
        for entry in rest:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            summary_html = html.escape(_clamp(entry.summary, 280))
            blocks.append(
                f"• <b>{html.escape(author)}</b>: {summary_html} "
                f'(<a href="{html.escape(url, quote=True)}">X</a>)'
            )

    if skipped:
        unproc_title = "Nieprzetworzone" if language.lower().startswith("pl") else "Unprocessed"
        blocks.append(f"<b>{unproc_title}</b>")
        for bm, err in skipped:
            blocks.append(
                f'• <a href="{html.escape(bm.url, quote=True)}">'
                f"@{html.escape(bm.author.username)} ({html.escape(bm.id)})</a> — "
                f"{html.escape(_clamp(err, 140))}"
            )

    return _pack_blocks(blocks, max_len=max_len)


def render_markdown(
    entries: Sequence[Entry],
    bookmarks: Mapping[str, Bookmark],
    *,
    skipped: Sequence[tuple[Bookmark, str]] = (),
    top_n: int = 10,
    language: str = "en",
) -> list[str]:
    """Render digest as a single Markdown document."""
    ordered = sort_entries(entries, bookmarks)
    top, rest = split_top_and_rest(ordered, top_n=top_n)

    lines = [
        f"# X Bookmarks Digest ({len(ordered)} summarised"
        + (f", {len(skipped)} unprocessed" if skipped else "")
        + ")",
        "",
    ]

    if top:
        lines.append("## Top")
        lines.append("")
        for entry in top:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            ctx = _bookmark_context_note(bm)
            tags = " ".join(f"#{t.lstrip('#')}" for t in entry.tags[:3])
            lines.append(f"### [{entry.priority.upper()}] {author}{ctx}")
            lines.append(_safe_md(_clamp(entry.summary, _MAX_RENDER_SUMMARY)))
            lines.append(f"- **Why:** {_safe_md(_clamp(entry.why_it_matters, _MAX_RENDER_WHY))}")
            if tags:
                lines.append(f"- **Tags:** {tags}")
            lines.append(f"- **Link:** {url}")
            lines.append("")

    if rest:
        lines.append("## More")
        lines.append("")
        for entry in rest:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            lines.append(f"- **{author}**: {_safe_md(_clamp(entry.summary, 280))} ({url})")
        lines.append("")

    if skipped:
        unproc_title = "Nieprzetworzone" if language.lower().startswith("pl") else "Unprocessed"
        lines.append(f"## {unproc_title}")
        lines.append("")
        for bm, err in skipped:
            lines.append(f"- @{bm.author.username} ({bm.url}) — {_safe_md(_clamp(err, 140))}")
        lines.append("")

    return ["\n".join(lines).rstrip() + "\n"]


def render_text(
    entries: Sequence[Entry],
    bookmarks: Mapping[str, Bookmark],
    *,
    skipped: Sequence[tuple[Bookmark, str]] = (),
    top_n: int = 10,
    language: str = "en",
) -> list[str]:
    """Render digest as clean plain text."""
    ordered = sort_entries(entries, bookmarks)
    top, rest = split_top_and_rest(ordered, top_n=top_n)

    lines = [
        f"X Bookmarks Digest ({len(ordered)} summarised"
        + (f", {len(skipped)} unprocessed" if skipped else "")
        + ")",
        "=" * 40,
        "",
    ]

    for entry in top:
        bm = bookmarks.get(entry.bookmark_id)
        author = f"@{bm.author.username}" if bm else entry.bookmark_id
        url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
        lines.append(f"[{entry.priority.upper()}] {author}{_bookmark_context_note(bm)}")
        lines.append(_clamp(entry.summary, _MAX_RENDER_SUMMARY))
        lines.append(f"Why: {_clamp(entry.why_it_matters, _MAX_RENDER_WHY)}")
        lines.append(f"Link: {url}")
        lines.append("")

    if rest:
        lines.append("More:")
        for entry in rest:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            lines.append(f"- {author}: {_clamp(entry.summary, 280)} ({url})")
        lines.append("")

    if skipped:
        unproc_title = "Nieprzetworzone" if language.lower().startswith("pl") else "Unprocessed"
        lines.append(f"{unproc_title}:")
        for bm, err in skipped:
            lines.append(f"- @{bm.author.username} ({bm.url}) — {_clamp(err, 140)}")
        lines.append("")

    return ["\n".join(lines).rstrip() + "\n"]
