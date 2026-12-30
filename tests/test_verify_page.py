"""Smoke tests for the public verification page."""

from __future__ import annotations

import httpx
import pytest
from httpx import ASGITransport


@pytest.mark.asyncio
async def test_verify_page_returns_html() -> None:
    """GET /verify serves verify.html."""
    from singulr.main import app

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/verify")

    assert response.status_code == 200
    assert "verify.js" in response.text


@pytest.mark.asyncio
async def test_verify_page_never_sends_referrer() -> None:
    """The verify URL carries the one-time token — no request may leak it via Referer."""
    from singulr.main import app

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/verify")
        script = await client.get("/static/verify.js")

    assert '<meta name="referrer" content="no-referrer"' in response.text
    # The page itself loads nothing from a third party; the script it adds after consent
    # carries the same policy.
    assert 'src="https://' not in response.text
    assert 'script.referrerPolicy = "no-referrer"' in script.text


@pytest.mark.asyncio
async def test_terms_page_serves_disclosures() -> None:
    """/terms serves the TOS covering sharing, on-chain permanence, and linking."""
    from singulr.main import app

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/terms")

    assert response.status_code == 200
    text = response.text.lower()
    assert "terms of service" in text
    assert "blockchain" in text
    assert "permanent" in text
    assert "linked" in text


@pytest.mark.asyncio
async def test_verify_page_links_terms_and_privacy() -> None:
    """The consent checkbox links both the privacy policy and the TOS."""
    from singulr.main import app

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/verify")

    assert 'href="/privacy"' in response.text
    assert 'href="/terms"' in response.text


@pytest.mark.asyncio
async def test_verify_static_css() -> None:
    """Static verify.css is served."""
    from singulr.main import app

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/static/verify.css")

    assert response.status_code == 200
    assert "text/css" in response.headers.get("content-type", "")
