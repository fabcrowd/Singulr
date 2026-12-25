"""Regression tests for the name checks and the blocklist (debug round 1, cluster "social")."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.services.matching import Decision, check_known_bad
from singulr.services.tokens import create_token
from tests.test_social_profile import _chain_mock, _policy

LISTED = 555
ENTRY = {"telegram_user_id": LISTED, "category": "impersonation", "reason": "listed"}


@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _use_blocklist(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setenv("SOCIAL_BLOCKLIST_PATH", str(path))
    get_settings.cache_clear()


async def _check(session: AsyncSession, user_id: int, fail_mode: str):
    token = await create_token(
        session,
        telegram_user_id=user_id,
        channel_id=42,
        join_username="plainperson",
        join_display_name="Plain Person",
    )
    from sqlalchemy import select

    from singulr.models import VerificationToken

    row = await session.scalar(
        select(VerificationToken).where(VerificationToken.token == token)
    )
    result = await check_known_bad(
        session,
        _chain_mock(),
        telegram_user_id=user_id,
        fingerprint_hash="0x" + "66" * 32,
        ip_hash=None,
        channel_id=42,
        policy=_policy(social_api_fail_mode=fail_mode),
        token_row=row,
    )
    return result, row


# matching:0 and social:0


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, "{not json"], ids=["missing", "malformed"])
async def test_unreadable_blocklist_holds_under_fail_closed(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    content: str | None,
) -> None:
    path = tmp_path / "list.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    _use_blocklist(monkeypatch, path)

    result, row = await _check(db_session, LISTED, "fail_closed")

    assert result.decision == Decision.PENDING
    assert "social_provider_error" in result.risk_factors
    assert row.social_profile_cache is None


@pytest.mark.asyncio
async def test_unreadable_blocklist_under_fail_open_admits_and_says_so(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _use_blocklist(monkeypatch, tmp_path / "gone.json")

    result, row = await _check(db_session, LISTED, "fail_open")

    assert result.decision == Decision.APPROVE
    assert "social_provider_error" in result.risk_factors
    # A partial result must not answer for the next attempt, when the list may be back.
    assert row.social_profile_cache is None


@pytest.mark.asyncio
async def test_blocklist_hit_still_denies_when_another_source_fails(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    path = tmp_path / "list.json"
    path.write_text(json.dumps({"entries": [ENTRY]}), encoding="utf-8")
    _use_blocklist(monkeypatch, path)
    monkeypatch.setenv("SOCIAL_PROFILE_PROVIDER", "mock")
    monkeypatch.setenv("MOCK_SOCIAL_HARD_USER_IDS", "not-a-number")
    get_settings.cache_clear()

    result, _ = await _check(db_session, LISTED, "fail_closed")

    assert result.decision == Decision.BLOCK
    assert "social_provider_error" in result.risk_factors


# social:1


@pytest.mark.asyncio
async def test_blocklist_with_byte_order_mark_is_read(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    path = tmp_path / "list.json"
    path.write_text(json.dumps({"entries": [ENTRY]}), encoding="utf-8-sig")
    _use_blocklist(monkeypatch, path)

    result, _ = await _check(db_session, LISTED, "fail_open")

    assert result.decision == Decision.BLOCK


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [{"telegram_user_id": "@x"}, {"category": "other"}, "555"], ids=["text", "no_id", "str"]
)
async def test_one_bad_entry_does_not_disable_the_rest(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    bad: object,
) -> None:
    path = tmp_path / "list.json"
    path.write_text(json.dumps({"entries": [bad, ENTRY]}), encoding="utf-8")
    _use_blocklist(monkeypatch, path)

    with caplog.at_level(logging.ERROR, logger="singulr.services.social_blocklist"):
        result, _ = await _check(db_session, LISTED, "fail_open")

    assert result.decision == Decision.BLOCK
    assert any(r.levelno == logging.ERROR for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    ["{not json", "[1, 2]", '{"entries": [{"telegram_user_id": "@x"}]}'],
    ids=["not_json", "wrong_shape", "no_usable_entry"],
)
async def test_blocklist_that_cannot_be_loaded_is_logged_as_error(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    content: str,
) -> None:
    path = tmp_path / "list.json"
    path.write_text(content, encoding="utf-8")
    _use_blocklist(monkeypatch, path)

    with caplog.at_level(logging.ERROR, logger="singulr.services.social_blocklist"):
        result, _ = await _check(db_session, LISTED, "fail_closed")

    assert result.decision == Decision.PENDING
    assert any("cannot be loaded" in r.getMessage() for r in caplog.records)
