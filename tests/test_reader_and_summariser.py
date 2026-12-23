"""Tests for SSRF-safe HttpReader and configurable OpenAI-compat Summariser."""

from __future__ import annotations

import json

import httpx
import pytest

from x_bookmark_digest.config import LLMConfig
from x_bookmark_digest.errors import LlmItemError, LlmSystemError
from x_bookmark_digest.models import Author, Bookmark
from x_bookmark_digest.reader import HttpReader, NullReader
from x_bookmark_digest.summariser import OpenAICompatSummariser, mask_llm_input_secrets


def _bm(
    bid: str = "1",
    *,
    text: str = "Great post about GPUs",
    links: list[str] | None = None,
    article_text: str | None = None,
) -> Bookmark:
    return Bookmark(
        id=bid,
        url=f"https://x.com/alice/status/{bid}",
        author=Author(id="u1", username="alice", name="Alice"),
        created_at="2026-12-23T10:00:00Z",
        fetched_at="2026-12-23T11:00:00Z",
        text=text,
        links=links or [],
        article_text=article_text,
        read_depth="full" if article_text else "partial",
        raw={"id": bid},
    )


def _llm_cfg() -> LLMConfig:
    return LLMConfig(
        base_url="https://llm.example/v1",
        api_key="sk-real-secret-key-999",
        model="custom-model-v1",
    )


def test_null_reader_always_returns_partial() -> None:
    res = NullReader().read(_bm(links=["https://example.com/a"]))
    assert res.read_depth == "partial"
    assert res.text is None


def test_http_reader_blocks_ssrf_private_loopback_metadata_and_redirect_to_private() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if str(req.url) == "https://public.example/redirect":
            return httpx.Response(
                302, headers={"location": "http://169.254.169.254/latest/meta-data/"}
            )
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="ok")

    def fake_dns(host: str) -> list[str]:
        return {
            "public.example": ["93.184.216.34"],
            "internal.corp": ["10.0.0.5"],
            "localhost": ["127.0.0.1"],
            "169.254.169.254": ["169.254.169.254"],
        }[host]

    reader = HttpReader(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        dns_resolver=fake_dns,
    )

    # Direct private IP / loopback / metadata blocked BEFORE any HTTP call
    assert reader.read(_bm(links=["http://internal.corp/secret"])).read_depth == "partial"
    assert reader.read(_bm(links=["http://localhost:8000/admin"])).read_depth == "partial"
    assert reader.read(_bm(links=["file:///etc/passwd"])).read_depth == "partial"
    assert calls == []

    # Redirect from public host to cloud metadata IP is blocked on hop 2
    res_redir = reader.read(_bm(links=["https://public.example/redirect"]))
    assert res_redir.read_depth == "partial"
    assert calls == ["https://public.example/redirect"]


def test_http_reader_extracts_html_text_respects_limit_and_skips_x_links() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://blog.example/post"
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text=(
                "<html><head><title>GPU Analysis</title><script>evil()</script></head>"
                "<body><main><h1>GPU Analysis</h1>"
                "<p>HBM memory bandwidth matters.</p></main></body></html>"
            ),
        )

    reader = HttpReader(
        max_chars=500,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        dns_resolver=lambda h: ["93.184.216.34"],
    )
    bm = _bm(links=["https://x.com/other/status/99", "https://blog.example/post"])
    res = reader.read(bm)
    assert res.read_depth == "full"
    assert res.title == "GPU Analysis"
    assert res.text is not None
    assert "HBM memory bandwidth matters." in res.text
    assert "evil()" not in res.text


def test_mask_llm_input_secrets_only_masks_token_prefixes_not_commit_shas() -> None:
    text = (
        "Leak sk-proj-abc12345678901234567890 and ghp_1234567890abcdef1234567890abcdef "
        "but keep https://github.com/org/repo/commit/deadbeef1234567890abcdef1234567890abcdef"
    )
    masked = mask_llm_input_secrets(text)
    assert "sk-proj-" not in masked
    assert "ghp_123456" not in masked
    assert "deadbeef1234567890abcdef1234567890abcdef" in masked


def test_summariser_sends_no_tools_uses_focus_and_repairs_invalid_json_once() -> None:
    seen_bodies: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_bodies.append(body)
        assert "tools" not in body
        assert body["model"] == "custom-model-v1"

        if len(seen_bodies) == 1:
            # First response is invalid JSON -> triggers single repair retry
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "not valid json"}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "Post discusses HBM bandwidth.",
                                    "why_it_matters": "Directly relevant to semiconductors.",
                                    "priority": "high",
                                    "tags": ["gpu", "semiconductors"],
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 80, "completion_tokens": 30},
            },
        )

    summ = OpenAICompatSummariser(
        _llm_cfg(),
        language="pl",
        focus="semiconductors, AI",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = summ.summarise(_bm(article_text="Full article text"))

    assert len(seen_bodies) == 2
    assert "semiconductors, AI" in seen_bodies[0]["messages"][0]["content"]
    assert "<bookmark>" in seen_bodies[0]["messages"][1]["content"]
    assert res.entry.priority == "high"
    assert res.entry.related == []
    assert res.entry.article_used is True
    assert res.entry.read_depth == "full"
    assert res.input_tokens == 130
    assert res.output_tokens == 40


def test_summariser_distinguishes_system_error_from_item_error() -> None:
    # 503 -> LlmSystemError (must NOT increment bookmark attempts)
    summ_sys = OpenAICompatSummariser(
        _llm_cfg(),
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(503, text="down"))
        ),
    )
    with pytest.raises(LlmSystemError):
        summ_sys.summarise(_bm())

    # Always-bad JSON -> after 1 repair retry raises LlmItemError
    calls = 0

    def bad_json(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "{broken"}}]},
        )

    summ_item = OpenAICompatSummariser(
        _llm_cfg(),
        client=httpx.Client(transport=httpx.MockTransport(bad_json)),
    )
    with pytest.raises(LlmItemError):
        summ_item.summarise(_bm())
    assert calls == 2
