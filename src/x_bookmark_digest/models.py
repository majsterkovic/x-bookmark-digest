"""Domain models for x-bookmark-digest v0.1."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

UserState = Literal["unread", "read", "archived"]
SortMode = Literal["fetched", "created"]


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
    raw: dict[str, Any] = Field(default_factory=dict)

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize as <BookmarkPublic> contract (excludes internal `raw` and `anchored`)."""
        return self.model_dump(exclude={"raw", "anchored"})
