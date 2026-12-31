"""A trusted chat stays trusted when Telegram upgrades its group to a supergroup."""

from __future__ import annotations

from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import ChannelSecuritySettings
from singulr.services.blockchain import ChainClient
from singulr.services.matching import check_known_bad
from tests.test_chat_migration import (  # noqa: F401
    NEW,
    OLD,
    OTHER,
    _add,
    _ban,
    _errors,
    _role,
    _service_messages,
    bot_app,
)

SECOND = -1008888
ELSEWHERE = -1007777


def _trust(monkeypatch, *chat_ids: int) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", ",".join(str(chat_id) for chat_id in chat_ids))
    get_settings.cache_clear()


async def _decision_in_other_chat() -> str:
    async with SessionLocal() as session:
        result = await check_known_bad(
            session,
            ChainClient(),
            telegram_user_id=7,
            fingerprint_hash="0x" + "a" * 64,
            ip_hash="0x" + "c" * 64,
            device_token_hash="0x" + "b" * 64,
            device_profile_hash="0x" + "d" * 64,
            channel_id=OTHER,
        )
    return result.decision.value


async def test_a_trusted_group_stays_trusted_after_its_upgrade(bot_app, monkeypatch) -> None:  # noqa: F811
    app, _telegram = bot_app
    _trust(monkeypatch, SECOND, OLD, ELSEWHERE)
    # Not shared to the network: only the trusted list carries this ban to the other chat.
    await _add(
        _role(OLD),
        _role(OTHER),
        ChannelSecuritySettings(channel_id=OLD, share_bans_to_network=False),
        _ban(OLD, "admin"),
    )
    assert await _decision_in_other_chat() == "block"

    await app.process_update(_service_messages(app)[0])

    assert get_settings().trusted_channel_id_list == [SECOND, NEW, ELSEWHERE]
    assert await _decision_in_other_chat() == "block"


async def test_the_operator_is_told_to_change_the_trusted_list(
    bot_app, monkeypatch, caplog  # noqa: F811
) -> None:
    app, _telegram = bot_app
    _trust(monkeypatch, OLD)

    for update in _service_messages(app):
        await app.process_update(update)

    [error] = _errors(caplog)
    assert error.startswith(f"TRUSTED_CHANNEL_IDS lists group {OLD} ")
    assert f"Put {NEW} in place of {OLD} in TRUSTED_CHANNEL_IDS" in error


async def test_an_upgrade_of_another_group_leaves_the_trusted_list_alone(
    bot_app, monkeypatch, caplog  # noqa: F811
) -> None:
    app, _telegram = bot_app
    _trust(monkeypatch, SECOND, ELSEWHERE)

    await app.process_update(_service_messages(app)[0])

    assert get_settings().trusted_channel_ids == f"{SECOND},{ELSEWHERE}"
    assert _errors(caplog) == []
