"""Deterministic digest sorting and renderers (Text, Markdown, Telegram HTML)."""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence

from x_bookmark_digest.models import Bookmark, Entry

_PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}
_MAX_RENDER_SUMMARY = 800
_MAX_RENDER_WHY = 300

_LABELS_EN = {
    "title": "X Bookmarks Digest",
    "counts": "{done} summarised",
    "counts_skipped": "{done} summarised, {skipped} unprocessed",
    "top": "Top",
    "more": "More",
    "why": "Why",
    "tags": "Tags",
    "open": "Open on X",
    "unprocessed": "Unprocessed",
    "quotes": "quotes @{user}",
    "reply": "reply to @{user}",
    "media": "{n} media",
    "high": "HIGH",
    "medium": "MEDIUM",
    "low": "LOW",
}
_LABELS_PL = {
    "title": "Przegląd zakładek z X",
    "counts": "podsumowane: {done}",
    "counts_skipped": "podsumowane: {done}, nieprzetworzone: {skipped}",
    "top": "Najważniejsze",
    "more": "Pozostałe",
    "why": "Dlaczego ważne",
    "tags": "Tagi",
    "open": "Otwórz na X",
    "unprocessed": "Nieprzetworzone",
    "quotes": "cytuje @{user}",
    "reply": "odpowiedź do @{user}",
    "media": "media: {n}",
    "high": "WYSOKI",
    "medium": "ŚREDNI",
    "low": "NISKI",
}


def _labels(language: str) -> dict[str, str]:
    """Digest labels: Polish for `pl*`/`polish`/`polski`, English for any other language."""
    is_polish = language.strip().lower().startswith(("pl", "polish", "polski"))
    return _LABELS_PL if is_polish else _LABELS_EN


def _counts(labels: Mapping[str, str], done: int, skipped: int) -> str:
    template = labels["counts_skipped" if skipped else "counts"]
    return f"({template.format(done=done, skipped=skipped)})"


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


def _bookmark_context_note(bm: Bookmark | None, labels: Mapping[str, str]) -> str:
    if bm is None:
        return ""
    notes: list[str] = []
    if bm.quoted:
        notes.append(labels["quotes"].format(user=bm.quoted.author.username))
    if bm.replied_to:
        notes.append(labels["reply"].format(user=bm.replied_to.author.username))
    if bm.media:
        notes.append(labels["media"].format(n=len(bm.media)))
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
    labels = _labels(language)
    ordered = sort_entries(entries, bookmarks)
    top, rest = split_top_and_rest(ordered, top_n=top_n)

    header = f"<b>{labels['title']}</b> {_counts(labels, len(ordered), len(skipped))}"
    blocks: list[str] = [header]

    if top:
        blocks.append(f"<b>{labels['top']}</b>")
        for entry in top:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            ctx = html.escape(_bookmark_context_note(bm, labels))
            tags = " ".join(f"#{html.escape(_clamp(t.lstrip('#'), 40))}" for t in entry.tags[:3])
            tag_line = f"\n<i>{tags}</i>" if tags else ""
            summary_html = html.escape(_clamp(entry.summary, _MAX_RENDER_SUMMARY))
            why_html = html.escape(_clamp(entry.why_it_matters, _MAX_RENDER_WHY))
            block = (
                f"<b>[{labels[entry.priority]}] {html.escape(author)}</b>{ctx}\n"
                f"{summary_html}\n"
                f"<i>{labels['why']}:</i> {why_html}{tag_line}\n"
                f'<a href="{html.escape(url, quote=True)}">{labels["open"]}</a>'
            )
            if len(block) > max_len:
                # Re-clamp summary tightly before wrapping so HTML tags stay balanced
                budget = max(100, max_len - 400)
                summary_html = html.escape(_clamp(entry.summary, budget))
                block = (
                    f"<b>[{labels[entry.priority]}] {html.escape(author)}</b>{ctx}\n"
                    f"{summary_html}\n"
                    f'<a href="{html.escape(url, quote=True)}">{labels["open"]}</a>'
                )
            blocks.append(block)

    if rest:
        blocks.append(f"<b>{labels['more']}</b>")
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
        blocks.append(f"<b>{labels['unprocessed']}</b>")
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
    labels = _labels(language)
    ordered = sort_entries(entries, bookmarks)
    top, rest = split_top_and_rest(ordered, top_n=top_n)

    lines = [
        f"# {labels['title']} {_counts(labels, len(ordered), len(skipped))}",
        "",
    ]

    if top:
        lines.append(f"## {labels['top']}")
        lines.append("")
        for entry in top:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            ctx = _bookmark_context_note(bm, labels)
            tags = " ".join(f"#{t.lstrip('#')}" for t in entry.tags[:3])
            lines.append(f"### [{labels[entry.priority]}] {author}{ctx}")
            lines.append(_safe_md(_clamp(entry.summary, _MAX_RENDER_SUMMARY)))
            why = _safe_md(_clamp(entry.why_it_matters, _MAX_RENDER_WHY))
            lines.append(f"- **{labels['why']}:** {why}")
            if tags:
                lines.append(f"- **{labels['tags']}:** {tags}")
            lines.append(f"- **Link:** {url}")
            lines.append("")

    if rest:
        lines.append(f"## {labels['more']}")
        lines.append("")
        for entry in rest:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            lines.append(f"- **{author}**: {_safe_md(_clamp(entry.summary, 280))} ({url})")
        lines.append("")

    if skipped:
        lines.append(f"## {labels['unprocessed']}")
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
    labels = _labels(language)
    ordered = sort_entries(entries, bookmarks)
    top, rest = split_top_and_rest(ordered, top_n=top_n)

    lines = [
        f"{labels['title']} {_counts(labels, len(ordered), len(skipped))}",
        "=" * 40,
        "",
    ]

    for entry in top:
        bm = bookmarks.get(entry.bookmark_id)
        author = f"@{bm.author.username}" if bm else entry.bookmark_id
        url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
        lines.append(f"[{labels[entry.priority]}] {author}{_bookmark_context_note(bm, labels)}")
        lines.append(_clamp(entry.summary, _MAX_RENDER_SUMMARY))
        lines.append(f"{labels['why']}: {_clamp(entry.why_it_matters, _MAX_RENDER_WHY)}")
        lines.append(f"Link: {url}")
        lines.append("")

    if rest:
        lines.append(f"{labels['more']}:")
        for entry in rest:
            bm = bookmarks.get(entry.bookmark_id)
            author = f"@{bm.author.username}" if bm else entry.bookmark_id
            url = bm.url if bm else f"https://x.com/i/web/status/{entry.bookmark_id}"
            lines.append(f"- {author}: {_clamp(entry.summary, 280)} ({url})")
        lines.append("")

    if skipped:
        lines.append(f"{labels['unprocessed']}:")
        for bm, err in skipped:
            lines.append(f"- @{bm.author.username} ({bm.url}) — {_clamp(err, 140)}")
        lines.append("")

    return ["\n".join(lines).rstrip() + "\n"]
