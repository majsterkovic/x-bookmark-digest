"""Deterministic digest sorting and renderers (Text, Markdown, Telegram HTML)."""

from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence

from x_bookmark_digest.models import Bookmark, Entry

_PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def sort_entries(entries: Sequence[Entry], bookmarks: Mapping[str, Bookmark]) -> list[Entry]:
    """Sort deterministically: priority (high > medium > low), created_at DESC, id DESC."""

    def _key(entry: Entry) -> tuple[int, str, str]:
        bm = bookmarks.get(entry.bookmark_id)
        created = bm.created_at if bm else ""
        # Invert strings for descending sort? Better: sort in 2 stable passes!
        return (_PRIORITY_RANK[entry.priority], created, entry.bookmark_id)

    # Stable multi-pass sort: id DESC, created_at DESC, priority ASC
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


def _split_oversized_block(block: str, max_len: int) -> list[str]:
    if len(block) <= max_len:
        return [block]
    sentences = _SENTENCE_SPLIT_RE.split(block)
    chunks: list[str] = []
    buf = ""
    for sent in sentences:
        candidate = f"{buf} {sent}".strip() if buf else sent
        if len(candidate) <= max_len:
            buf = candidate
        else:
            if buf:
                chunks.append(buf)
                buf = ""
            if len(sent) <= max_len:
                buf = sent
            else:
                # Hard slice fallback if a single sentence has no punctuation
                for start in range(0, len(sent), max_len):
                    chunks.append(sent[start : start + max_len])
    if buf:
        chunks.append(buf)
    return chunks


def _pack_blocks(blocks: Sequence[str], *, max_len: int) -> list[str]:
    chunks: list[str] = []
    current = ""
    for raw_block in blocks:
        for block in _split_oversized_block(raw_block, max_len):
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
    """Render digest as escaped Telegram HTML chunks (<= max_len chars each)."""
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
            tags = " ".join(f"#{html.escape(t.lstrip('#'))}" for t in entry.tags)
            tag_line = f"\n<i>{tags}</i>" if tags else ""
            blocks.append(
                f"<b>[{html.escape(entry.priority.upper())}] {html.escape(author)}</b>{ctx}\n"
                f"{html.escape(entry.summary)}\n"
                f"<i>Why:</i> {html.escape(entry.why_it_matters)}{tag_line}\n"
                f'<a href="{html.escape(url, quote=True)}">Open on X</a>'
            )

    if rest:
        blocks.append("<b>More</b>")
        for entry in rest:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            blocks.append(
                f"• <b>{html.escape(author)}</b>: {html.escape(entry.summary)} "
                f'(<a href="{html.escape(url, quote=True)}">X</a>)'
            )

    if skipped:
        unproc_title = "Nieprzetworzone" if language.lower().startswith("pl") else "Unprocessed"
        blocks.append(f"<b>{unproc_title}</b>")
        for bm, err in skipped:
            blocks.append(
                f'• <a href="{html.escape(bm.url, quote=True)}">'
                f"@{html.escape(bm.author.username)} ({html.escape(bm.id)})</a> — "
                f"{html.escape(err[:140])}"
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
            tags = " ".join(f"#{t.lstrip('#')}" for t in entry.tags)
            lines.append(f"### [{entry.priority.upper()}] {author}{ctx}")
            lines.append(entry.summary)
            lines.append(f"- **Why:** {entry.why_it_matters}")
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
            lines.append(f"- **{author}**: {entry.summary} ({url})")
        lines.append("")

    if skipped:
        unproc_title = "Nieprzetworzone" if language.lower().startswith("pl") else "Unprocessed"
        lines.append(f"## {unproc_title}")
        lines.append("")
        for bm, err in skipped:
            lines.append(f"- @{bm.author.username} ({bm.url}) — {err[:140]}")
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
        lines.append(entry.summary)
        lines.append(f"Why: {entry.why_it_matters}")
        lines.append(f"Link: {url}")
        lines.append("")

    if rest:
        lines.append("More:")
        for entry in rest:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            lines.append(f"- {author}: {entry.summary} ({url})")
        lines.append("")

    if skipped:
        unproc_title = "Nieprzetworzone" if language.lower().startswith("pl") else "Unprocessed"
        lines.append(f"{unproc_title}:")
        for bm, err in skipped:
            lines.append(f"- @{bm.author.username} ({bm.url}) — {err[:140]}")
        lines.append("")

    return ["\n".join(lines).rstrip() + "\n"]
