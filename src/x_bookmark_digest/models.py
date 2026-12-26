"""Domain models for x-bookmark-digest (v0.1 archive + v0.2 digest)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

UserState = Literal["unread", "read", "archived"]
SortMode = Literal["fetched", "created"]
Priority = Literal["high", "medium", "low"]
ReadDepth = Literal["full", "partial"]
DigestItemStatus = Literal[
    "pending",
    "summarised",
    "delivered",
    "failed",
    "skipped",
    "skipped_reported",
]


class Author(BaseModel):
    id: str
    username: str
    name: str


class MediaItem(BaseModel):
    type: str
    url: str | None = None
    preview_url: str | None = None
    alt_text: str | None = None


class ReferencedTweetRef(BaseModel):
    type: str
    id: str


def unescape_x_text(text: str) -> str:
    """Decode the three HTML entities X API puts in post text (`&amp;` last: one pass only)."""
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


class EmbeddedTweet(BaseModel):
    id: str
    url: str
    author: Author
    created_at: str
    text: str


class Bookmark(BaseModel):
    id: str
    url: str
    author: Author
    created_at: str
    fetched_at: str
    sync_seq: int = 0
    text: str
    quoted: EmbeddedTweet | None = None
    replied_to: EmbeddedTweet | None = None
    x_article: dict[str, Any] | None = None
    links: list[str] = Field(default_factory=list)
    media: list[MediaItem] = Field(default_factory=list)
    conversation_id: str | None = None
    referenced: list[ReferencedTweetRef] = Field(default_factory=list)
    user_state: UserState = "unread"
    anchored: bool = False
    article_title: str | None = None
    article_text: str | None = None
    read_depth: ReadDepth = "partial"
    raw: dict[str, Any] = Field(default_factory=dict)

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize as <BookmarkPublic> contract (excludes internal `raw` and `anchored`)."""
        return self.model_dump(exclude={"raw", "anchored"})


class Entry(BaseModel):
    bookmark_id: str
    summary: str
    why_it_matters: str
    priority: Priority
    tags: list[str] = Field(default_factory=list, max_length=3)
    related: list[dict[str, Any]] = Field(default_factory=list)
    read_depth: ReadDepth = "partial"
    article_used: bool = False


class DigestMessageRecord(BaseModel):
    digest_id: str
    seq: int
    body: str
    delivered_at: str | None = None
    remote_id: str | None = None


class DigestRecord(BaseModel):
    id: str
    created_at: str
    language: str
    sink: str
    status: Literal["pending", "delivered", "failed"]
    entries: list[Entry]
    skipped_ids: list[str]
    delivered_at: str | None = None
    messages: list[DigestMessageRecord] = Field(default_factory=list)
