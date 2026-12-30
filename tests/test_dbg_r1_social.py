"""Regression tests for the name checks and the blocklist (debug round 1, cluster "social")."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.services.channel_policy import (
    get_effective_channel_policy,
    upsert_channel_security_settings,
)
from singulr.services.matching import Decision, check_known_bad
from singulr.services.social_profile import SocialProfileContext, TelegramNativeProvider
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
async def test_blocklist_hit_still_holds_when_another_source_fails(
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

    assert result.decision == Decision.PENDING
    assert "social_hard:impersonation" in result.risk_factors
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

    assert result.decision == Decision.PENDING
    assert "social_hard:impersonation" in result.risk_factors


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [{"telegram_user_id": "@x"}, {"category": "other"}, "555", {"telegram_user_id": float("inf")}],
    ids=["text", "no_id", "str", "out_of_range"],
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

    assert result.decision == Decision.PENDING
    assert "social_hard:impersonation" in result.risk_factors
    assert any(r.levelno == logging.ERROR for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[1, 2]",
        "{}",
        '{"users": [{"telegram_user_id": 1}]}',
        '{"Entries": [{"telegram_user_id": 1}]}',
        '{"telegram_user_id": 1}',
        '{"entries": ""}',
        '{"entries": {}}',
        '{"entries": [{"telegram_user_id": "@x"}]}',
    ],
    ids=[
        "not_json",
        "top_level_list",
        "empty_object",
        "wrong_key",
        "capital_key",
        "entry_without_wrapper",
        "entries_text",
        "entries_object",
        "no_usable_entry",
    ],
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


# social:2


async def _native(display_name: str, title: str = "Harbor Club", username: str = "someone"):
    return await TelegramNativeProvider().analyze(
        SocialProfileContext(
            telegram_user_id=1,
            channel_id=42,
            username=username,
            display_name=display_name,
            channel_title=title,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "Harb\u043er Support",  # Cyrillic o
        "Harbor Supp\u03bfrt",  # Greek omicron
        "Harbor Sup\u200bport",  # zero width space inside a word
        "Harbor\u200bSupport",
        "harbor\u200bsupport",
        "Harbor Sup\u00adport",  # soft hyphen
        "\uff28\uff41\uff52\uff42\uff4f\uff52 \uff33\uff55\uff50\uff50\uff4f\uff52\uff54",
        "".join(chr(0x1D400 + ord(c) - ord("A")) for c in "HARBOR")
        + " "
        + "".join(chr(0x1D400 + ord(c) - ord("A")) for c in "SUPPORT"),
    ],
    ids=["cyrillic", "greek", "zwsp", "zwsp_camel", "zwsp_lower", "shy", "fullwidth", "math"],
)
async def test_disguised_staff_name_scores_like_the_plain_one(name: str) -> None:
    result = await _native(name)

    assert result.risk_score == 50
    assert "display_name_brand_overlap" in result.soft_signals


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "\u041d\u0430\u0442\u0430\u0448\u0430 \u041f\u0435\u0442\u0440\u043e\u0432\u0430",
        "\u041c\u043e\u0434 \u0421\u0430\u0448\u0430",
        "\u0393\u03b9\u03ce\u03c1\u03b3\u03bf\u03c2 \u039d\u03b9\u03ba\u03bf\u03bb\u03ac\u03bf\u03c5",
        "\u0645\u062d\u0645\u062f \u0639\u0644\u064a",
        "\u0639\u0644\u06cc\u200c\u0631\u0636\u0627",
        "\u738b\u5c0f\u660e",
        "\u5c71\u7530 \u592a\u90ce",
        "\uae40\ubbfc\uc900",
    ],
    ids=["russian", "cyrillic_mod", "greek", "arabic", "persian_zwnj", "chinese", "japanese",
         "korean"],
)
async def test_ordinary_non_latin_names_score_nothing(name: str) -> None:
    result = await _native(name)

    assert result.risk_score == 0
    assert result.soft_signals == []


@pytest.mark.asyncio
async def test_non_latin_title_and_name_are_not_folded() -> None:
    # The same Cyrillic word in the title and the name, with a Latin role word beside it.
    title = "\u041a\u043b\u0443\u0431 \u0433\u0430\u0432\u0430\u043d\u044c"
    result = await _native("\u0413\u0430\u0432\u0430\u043d\u044c support", title=title)

    assert result.risk_score == 50


# social:3


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [None, "fail_open"], ids=["new_chat", "stored_by_old_wizard"])
async def test_security_keeps_the_operators_fail_closed_default(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    stored: str | None,
) -> None:
    monkeypatch.setenv("DEFAULT_SOCIAL_API_FAIL_MODE", "fail_closed")
    get_settings.cache_clear()

    row = await upsert_channel_security_settings(
        db_session,
        channel_id=42,
        preset="balanced",
        evasion_mode="balanced",
        admin_ops_chat_id=None,
    )
    if stored is not None:
        row.social_api_fail_mode = stored
        await db_session.commit()

    policy = await get_effective_channel_policy(db_session, 42)

    assert policy.social_api_fail_mode == "fail_closed"
