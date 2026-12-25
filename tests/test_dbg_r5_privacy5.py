"""Round 5 deep debugging: what is published and kept matches what people are told."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.services import admission
from singulr.services.channel_policy import (
    get_effective_channel_policy,
    upsert_channel_security_settings,
)

ROOT = Path(__file__).resolve().parent.parent
MEMBER_CHAT = -1001000000555


def _words(text: str) -> str:
    return " ".join(text.split())


async def _notices(client: httpx.AsyncClient) -> dict[str, str]:
    """The three texts a person or an operator reads about the data."""
    return {
        "/privacy": _words((await client.get("/privacy")).text),
        "/terms": _words((await client.get("/terms")).text),
        "docs/TERMS.md": _words((ROOT / "docs" / "TERMS.md").read_text(encoding="utf-8")),
    }


@pytest.mark.parametrize(("mode", "published"), [("off", 0), ("read", 0), ("read_write", 1)])
async def test_only_a_community_that_shares_publishes_its_members(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: str, published: int
) -> None:
    await upsert_channel_security_settings(
        db_session,
        channel_id=MEMBER_CHAT,
        preset="balanced",
        evasion_mode="high_only",
        admin_ops_chat_id=None,
        network_registry_mode=mode,
    )
    policy = await get_effective_channel_policy(db_session, MEMBER_CHAT)
    monkeypatch.setattr(admission, "resolve_identity", AsyncMock())
    chain = MagicMock()
    chain.register_fingerprint = AsyncMock()

    await admission.record_admission(
        db_session,
        chain,
        telegram_user_id=1,
        channel_id=MEMBER_CHAT,
        policy=policy,
        fingerprint_hash="0xabc",
        device_token_hash=None,
        publishable=True,
    )

    assert chain.register_fingerprint.await_count == published


async def test_the_notices_say_what_admission_publishes(api_client: httpx.AsyncClient) -> None:
    for name, text in (await _notices(api_client)).items():
        assert "let into a community that shares its bans" in text, name
        assert "public and cannot be deleted" in text, name


async def test_the_notices_name_the_browser_identifier(api_client: httpx.AsyncClient) -> None:
    for name, text in (await _notices(api_client)).items():
        assert "random identifier" in text, name
        assert "browser's storage" in text, name
        assert "second account in the same browser" in text, name
        assert "until you clear the site's data" in text, name
        assert "with your profile and any ban record" in text, name


async def test_the_notices_say_what_outlasts_the_usual_periods(
    api_client: httpx.AsyncClient,
) -> None:
    for name, text in (await _notices(api_client)).items():
        assert "newest logged message of each person in each chat" in text, name
        assert "until your account is banned again" in text, name
        assert "link you never use is closed after 14 days" in text, name
