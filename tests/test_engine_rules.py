"""Decision engine checked against the rule table in tests/e2e/EXPECTATIONS.md."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.domain.ban_taxonomy import BanCategory
from singulr.models import Ban, IPSession, Profile, VerificationToken
from singulr.services.channel_policy import EffectivePolicy
from singulr.services.join_velocity import record_join_request
from singulr.services.keystroke import build_keystroke_profile, rhythm_similarity
from singulr.services.matching import Decision, MatchResult, check_known_bad
from singulr.services.social_profile import SocialProfileContext, TelegramNativeProvider

PRESETS = ("open", "balanced", "strict")

ADMIT = Decision.APPROVE
NOTE = Decision.FLAG
HOLD = Decision.PENDING
DENY = Decision.BLOCK

CHANNEL = -100100
OTHER_CHANNEL = -100999

BANNED_USER = 1000
MEMBER = 2000
JOINER = 3000

FP = "0x" + "a1" * 32
OTHER_FP = "0x" + "b2" * 32
TOKEN = "0x" + "c3" * 32
OTHER_TOKEN = "0x" + "d4" * 32
IP = "0x" + "e5" * 32
OTHER_IP = "0x" + "f6" * 32


def _policy(preset: str = "balanced", **overrides: object) -> EffectivePolicy:
    base: dict[str, object] = {
        "channel_id": CHANNEL,
        "security_preset": preset,
        "ban_evasion_auto_deny_threshold": 0.92,
        "local_similarity_flag_threshold": 0.85,
        "network_registry_mode": "read",
        "share_bans_to_network": False,
        "network_auto_reject_categories": ["scam_fraud", "raid_coordination"],
        "instant_ban_categories": ["impersonation", "bot_abuse"],
        "social_profiling_enabled": True,
        "social_api_fail_mode": "fail_open",
        "social_pending_score_threshold": 40,
        "social_external_api_enabled": False,
        "admin_ops_chat_id": None,
        "automation_flag_mode": "flag",
        "ai_pending_score_threshold": 50,
    }
    base.update(overrides)
    return EffectivePolicy(**base)  # type: ignore[arg-type]


def _chain() -> MagicMock:
    chain = MagicMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"score": 0, "active_bans": 0})
    chain.get_ban_history = AsyncMock(return_value=[])
    return chain


async def _add(session: AsyncSession, *rows: object) -> None:
    session.add_all(rows)
    await session.commit()


def _ban(**overrides: object) -> Ban:
    values: dict[str, object] = {
        "telegram_user_id": BANNED_USER,
        "channel_id": CHANNEL,
        "fingerprint_hash": FP,
        "device_token_hash": TOKEN,
        "ip_hash": IP,
        "reason": "banned",
    }
    values.update(overrides)
    return Ban(**values)


def _member(user_id: int = MEMBER, **overrides: object) -> Profile:
    values: dict[str, object] = {
        "telegram_user_id": user_id,
        "channel_id": CHANNEL,
        "fingerprint_hash": OTHER_FP,
        "device_token_hash": None,
        "keystroke_profile": {},
        "device_type": "desktop",
        "status": "approved",
    }
    values.update(overrides)
    return Profile(**values)


def _token_row(
    *,
    username: str | None = "plain_person",
    photo: bool = True,
    display_name: str | None = "Plain Person",
    title: str = "Singulr Community",
    user_id: int = JOINER,
) -> VerificationToken:
    return VerificationToken(
        token=f"engine-{user_id}",
        telegram_user_id=user_id,
        channel_id=CHANNEL,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        join_username=username,
        join_display_name=display_name,
        join_has_profile_photo=photo,
        join_channel_title=title,
    )


async def _check(
    session: AsyncSession, preset: str = "balanced", **overrides: object
) -> MatchResult:
    values: dict[str, object] = {
        "telegram_user_id": JOINER,
        "fingerprint_hash": "0x" + "99" * 32,
        "device_token_hash": OTHER_TOKEN,
        "ip_hash": OTHER_IP,
        "channel_id": CHANNEL,
        "policy": _policy(preset),
        "token_row": _token_row(),
    }
    values.update(overrides)
    return await check_known_bad(session, _chain(), **values)  # type: ignore[arg-type]


def _by_preset(open_: Decision, balanced: Decision, strict: Decision) -> list:
    return list(zip(PRESETS, (open_, balanced, strict), strict=True))


# --- R1 to R4 ---------------------------------------------------------------


@pytest.mark.parametrize(("preset", "expected"), _by_preset(DENY, DENY, DENY))
async def test_r1_banned_account(db_session: AsyncSession, preset: str, expected: Decision) -> None:
    await _add(db_session, _ban())
    result = await _check(db_session, preset, telegram_user_id=BANNED_USER)
    assert result.decision == expected


@pytest.mark.parametrize(("preset", "expected"), _by_preset(DENY, DENY, DENY))
async def test_r2_banned_device_token(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _ban())
    result = await _check(db_session, preset, device_token_hash=TOKEN)
    assert result.decision == expected
    assert "exact_device_token_match" in result.risk_factors


@pytest.mark.parametrize(("preset", "expected"), _by_preset(DENY, DENY, DENY))
async def test_r3_fingerprint_and_ip_of_the_same_ban(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _ban())
    result = await _check(db_session, preset, fingerprint_hash=FP, ip_hash=IP)
    assert result.decision == expected


@pytest.mark.parametrize(("preset", "expected"), _by_preset(NOTE, HOLD, HOLD))
async def test_r4a_fingerprint_only_no_member_shares_it(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _ban(), _member(BANNED_USER, fingerprint_hash=FP))
    result = await _check(db_session, preset, fingerprint_hash=FP)
    assert result.decision == expected
    assert "exact_fingerprint_match" in result.risk_factors


@pytest.mark.parametrize(("preset", "expected"), _by_preset(ADMIT, NOTE, HOLD))
async def test_r4b_fingerprint_only_a_member_shares_it(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _ban(), _member(fingerprint_hash=FP))
    result = await _check(db_session, preset, fingerprint_hash=FP)
    assert result.decision == expected


async def test_r4b_score_reaches_hold_with_supporting_evidence(db_session: AsyncSession) -> None:
    """40 (shared fingerprint) + 35 (recent IP of another ban) crosses 70."""
    await _add(
        db_session,
        _ban(ip_hash=None),
        _ban(telegram_user_id=1001, fingerprint_hash="0x" + "77" * 32, device_token_hash=None),
        _member(fingerprint_hash=FP),
    )
    result = await _check(db_session, fingerprint_hash=FP, ip_hash=IP)
    assert result.decision == HOLD
    assert "evasion_signal:shared_fingerprint_ban_match:+40" in result.risk_factors


# --- R5 and the score -------------------------------------------------------


@pytest.mark.parametrize(("preset", "expected"), _by_preset(ADMIT, NOTE, HOLD))
async def test_r5_ip_of_a_ban_only(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _ban())
    result = await _check(db_session, preset, ip_hash=IP)
    assert result.decision == expected
    assert "ip_hash_match" in result.risk_factors


@pytest.mark.parametrize(("preset", "expected"), _by_preset(ADMIT, ADMIT, ADMIT))
async def test_r5_strict_hold_ends_after_seven_days(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _ban(banned_at=datetime.now(UTC) - timedelta(days=8)))
    result = await _check(db_session, preset, ip_hash=IP)
    assert result.decision == expected


@pytest.mark.parametrize(("preset", "expected"), _by_preset(NOTE, NOTE, NOTE))
async def test_r5_score_with_sparse_account(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    """35 + 7 + 8 = 50: a note. The ban is older than the strict seven days."""
    await _add(db_session, _ban(banned_at=datetime.now(UTC) - timedelta(days=8)))
    result = await _check(
        db_session, preset, ip_hash=IP, token_row=_token_row(username=None, photo=False)
    )
    assert result.decision == expected


async def test_r5_ip_ban_older_than_thirty_days_does_not_count(db_session: AsyncSession) -> None:
    await _add(db_session, _ban(banned_at=datetime.now(UTC) - timedelta(days=31)))
    result = await _check(
        db_session, "strict", ip_hash=IP, token_row=_token_row(username=None, photo=False)
    )
    assert result.decision == ADMIT


async def test_open_score_never_holds(db_session: AsyncSession) -> None:
    """IP 35 + second person 10 + prior 20 + 7 + 8 = 80 is only a note at open."""
    await _add(
        db_session,
        _ban(),
        *[
            IPSession(
                ip_hash=IP,
                telegram_user_id=user,
                channel_id=CHANNEL,
                action="approve",
                fingerprint_hash="0x" + "77" * 32,
                timestamp=datetime.now(UTC),
            )
            for user in (1, 2)
        ],
        *_attempts([OTHER_CHANNEL, OTHER_CHANNEL, THIRD_CHANNEL], "0x" + "99" * 32),
    )
    token_row = _token_row(username=None, photo=False)
    at_open = await _check(db_session, "open", ip_hash=IP, token_row=token_row)
    at_balanced = await _check(db_session, "balanced", ip_hash=IP, token_row=token_row)
    assert "evasion_score:80" in at_open.risk_factors
    assert at_open.decision == NOTE
    assert at_balanced.decision == HOLD


# --- R6 to R8 ---------------------------------------------------------------


@pytest.mark.parametrize(("preset", "expected"), _by_preset(NOTE, HOLD, HOLD))
async def test_r6_device_token_of_a_member(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _member(device_token_hash=TOKEN))
    result = await _check(db_session, preset, device_token_hash=TOKEN)
    assert result.decision == expected
    assert "multi_account_fingerprint" in result.risk_factors


@pytest.mark.parametrize(("preset", "expected"), _by_preset(ADMIT, ADMIT, ADMIT))
async def test_r7_fingerprint_only_of_a_member(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _member())
    result = await _check(db_session, preset, fingerprint_hash=OTHER_FP)
    assert result.decision == expected
    assert "shared_fingerprint_with_member" in result.risk_factors


@pytest.mark.parametrize("preset", PRESETS)
@pytest.mark.parametrize("case", ["second_on_ip", "join_burst", "no_username", "no_photo"])
async def test_r8_weak_signal_alone(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    preset: str,
) -> None:
    kwargs: dict[str, object] = {}
    expected_factor = None
    if case == "second_on_ip":
        await _add(
            db_session,
            *[
                IPSession(
                    ip_hash=OTHER_IP,
                    telegram_user_id=user,
                    channel_id=CHANNEL,
                    action="approve",
                    timestamp=datetime.now(UTC),
                )
                for user in (MEMBER, JOINER)
            ],
        )
        expected_factor = "ip_velocity"
    elif case == "join_burst":
        monkeypatch.setenv("JOIN_BURST_THRESHOLD", "2")
        get_settings.cache_clear()
        record_join_request(CHANNEL)
        record_join_request(CHANNEL)
        expected_factor = "join_burst:2"
    elif case == "no_username":
        kwargs["token_row"] = _token_row(username=None)
    else:
        kwargs["token_row"] = _token_row(photo=False)

    result = await _check(db_session, preset, **kwargs)
    get_settings.cache_clear()

    assert result.decision == ADMIT
    if expected_factor:
        assert expected_factor in result.risk_factors


# --- R9 ---------------------------------------------------------------------


def _typing(flights: list[float], device_type: str = "desktop", method: str = "key_events") -> dict:
    events = []
    clock = 0.0
    for flight in flights:
        clock += flight
        events.append({"down": clock, "up": clock + 40, "flight": flight})
        clock += 40
    return build_keystroke_profile(events, device_type, capture_method=method)


_HUMAN = [0, 140, 310, 95, 220, 180, 400, 120, 260, 90, 330, 150, 210, 115, 280, 100]

_R9_CASES = {
    "webdriver": {"env_flags": {"webdriver": True}},
    "headless_ua": {"env_flags": {"headless_ua": True}},
    "constant_timing": {"keystroke_profile": _typing([200.0] * 30)},
    "too_fast": {"keystroke_profile": _typing([10, 40, 5, 30, 12, 50, 8, 25])},
}


@pytest.mark.parametrize(("preset", "expected"), _by_preset(HOLD, HOLD, HOLD))
@pytest.mark.parametrize("case", ["webdriver", "headless_ua"])
async def test_r9a_driven_browser(
    db_session: AsyncSession, case: str, preset: str, expected: Decision
) -> None:
    result = await _check(db_session, preset, **_R9_CASES[case])
    assert result.decision == expected


@pytest.mark.parametrize("preset", PRESETS)
@pytest.mark.parametrize("mode", ["flag", "pending", "block"])
async def test_r9b_weak_automation_signs(db_session: AsyncSession, preset: str, mode: str) -> None:
    env = {
        "device_type": "desktop",
        "languages_count": 1,
        "plugins_count": 0,
        "outer_dims_zero": True,
        "webgl_renderer": "Google SwiftShader",
    }
    policy = _policy(preset, automation_flag_mode=mode, ai_pending_score_threshold=10)
    result = await _check(db_session, preset, env_flags=env, policy=policy)
    assert result.decision == ADMIT
    assert "automation_score:60" in result.risk_factors


@pytest.mark.parametrize(("preset", "expected"), _by_preset(HOLD, HOLD, HOLD))
@pytest.mark.parametrize("case", ["constant_timing", "too_fast"])
async def test_r9c_scripted_typing(
    db_session: AsyncSession, case: str, preset: str, expected: Decision
) -> None:
    result = await _check(db_session, preset, **_R9_CASES[case])
    assert result.decision == expected


@pytest.mark.parametrize("preset", PRESETS)
@pytest.mark.parametrize("case", list(_R9_CASES))
async def test_r9_block_mode_holds_without_an_earlier_ban(db_session: AsyncSession, case: str, preset: str) -> None:
    policy = _policy(preset, automation_flag_mode="block")
    result = await _check(db_session, preset, policy=policy, **_R9_CASES[case])
    assert result.decision == HOLD
    assert result.matched_ban_id is None


async def test_stronger_rule_wins_over_an_earlier_weaker_one(db_session: AsyncSession) -> None:
    """R4a's note at open must not hide R9a (hold)."""
    await _add(db_session, _ban())
    result = await _check(
        db_session, "open", fingerprint_hash=FP, env_flags={"webdriver": True}
    )
    assert result.decision == HOLD


# --- R10 --------------------------------------------------------------------


@pytest.mark.parametrize(("preset", "expected"), _by_preset(NOTE, HOLD, HOLD))
@pytest.mark.parametrize(
    "match",
    [
        {"telegram_user_id": BANNED_USER},
        {"device_token_hash": TOKEN},
        {"fingerprint_hash": FP},
    ],
    ids=["user_id", "device_token", "fingerprint"],
)
async def test_r10_ban_of_another_community(
    db_session: AsyncSession, match: dict, preset: str, expected: Decision
) -> None:
    await _add(db_session, _ban(channel_id=OTHER_CHANNEL, category=BanCategory.SPAM.value))
    result = await _check(db_session, preset, ip_hash=IP, **match)
    assert result.decision == expected
    assert "another community" in result.reason.lower()
    assert "other_community_ban:spam" in result.risk_factors


@pytest.mark.parametrize("origin", [None, 0, OTHER_CHANNEL], ids=["null", "zero", "trusted"])
async def test_operator_and_trusted_channel_bans_are_own(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, origin: int | None
) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(OTHER_CHANNEL))
    get_settings.cache_clear()
    await _add(db_session, _ban(channel_id=origin))
    result = await _check(db_session, "open", device_token_hash=TOKEN)
    get_settings.cache_clear()
    assert result.decision == DENY


async def test_unshared_ban_of_another_community_is_invisible(db_session: AsyncSession) -> None:
    await _add(db_session, _ban(channel_id=OTHER_CHANNEL, shared=False))
    result = await _check(db_session, "strict", device_token_hash=TOKEN, fingerprint_hash=FP)
    assert result.decision == ADMIT


# --- R11 --------------------------------------------------------------------


@pytest.mark.parametrize(("preset", "expected"), _by_preset(HOLD, HOLD, HOLD))
async def test_r11_hard_social_category(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    preset: str,
    expected: Decision,
) -> None:
    monkeypatch.setenv("SOCIAL_PROFILE_PROVIDER", "mock")
    monkeypatch.setenv("MOCK_SOCIAL_HARD_USER_IDS", str(JOINER))
    get_settings.cache_clear()
    result = await _check(db_session, preset)
    get_settings.cache_clear()
    assert result.decision == expected


# --- Profile text -----------------------------------------------------------


@pytest.mark.parametrize(
    ("username", "display_name"),
    [
        ("narendra", "Modi"),
        ("raymond", "Raymond"),
        ("adminov", "Ivan Adminov"),
        ("supporta", "Supporta"),
        ("moderndad", "ModernDad"),
        ("singulr_fan", "Singulr Fan"),
    ],
)
async def test_l12_names_that_only_contain_role_words(
    db_session: AsyncSession, username: str, display_name: str
) -> None:
    result = await _check(
        db_session, token_row=_token_row(username=username, display_name=display_name)
    )
    assert result.decision == ADMIT


@pytest.mark.parametrize(
    ("username", "display_name"),
    [
        ("chat_admin", "Pat"),
        ("pat", "Pat (Support)"),
        ("Mod2024", "Pat"),
        ("PatModerator", "Pat"),
        ("pat", "HelpDesk"),
    ],
)
async def test_role_word_alone_is_a_note(
    db_session: AsyncSession, username: str, display_name: str
) -> None:
    result = await _check(
        db_session, token_row=_token_row(username=username, display_name=display_name)
    )
    assert result.decision == NOTE


@pytest.mark.parametrize(
    ("username", "display_name"),
    [
        ("pat", "Singulr Support"),
        ("SingulrAdmin", "Pat"),
        ("admin_pat", "Singulr"),
    ],
)
async def test_brand_and_role_word_is_held(
    db_session: AsyncSession, username: str, display_name: str
) -> None:
    result = await _check(
        db_session, token_row=_token_row(username=username, display_name=display_name)
    )
    assert result.decision == HOLD


async def test_role_word_in_the_chat_title_is_not_a_brand(db_session: AsyncSession) -> None:
    result = await _check(
        db_session,
        token_row=_token_row(display_name="Official Pat", title="Acme Official"),
    )
    assert result.decision == NOTE


async def test_no_username_and_empty_name_stay_below_the_hold_line() -> None:
    result = await TelegramNativeProvider().analyze(
        SocialProfileContext(telegram_user_id=1, channel_id=CHANNEL, display_name="")
    )
    assert result.risk_score < 30


# --- Client values ----------------------------------------------------------


@pytest.mark.parametrize(("preset", "expected"), _by_preset(NOTE, HOLD, HOLD))
async def test_e6_low_fingerprint_confidence_changes_nothing(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _ban())
    plain = await _check(db_session, preset, fingerprint_hash=FP)
    low = await _check(db_session, preset, fingerprint_hash=FP, fingerprint_confidence=0.01)
    assert plain.decision == expected
    assert low.decision == expected


# --- Legitimate joiners and evaders at balanced -----------------------------


async def test_l1_ordinary_desktop(db_session: AsyncSession) -> None:
    await _add(db_session, _ban(), _member())
    assert (await _check(db_session)).decision == ADMIT


async def test_l2_two_people_on_one_ip(db_session: AsyncSession) -> None:
    await _add(
        db_session,
        _member(ip_hash=OTHER_IP),
        IPSession(
            ip_hash=OTHER_IP,
            telegram_user_id=MEMBER,
            channel_id=CHANNEL,
            action="approve",
            timestamp=datetime.now(UTC),
        ),
    )
    assert (await _check(db_session)).decision == ADMIT


async def test_l4_same_phone_model_as_a_member(db_session: AsyncSession) -> None:
    await _add(db_session, _member())
    assert (await _check(db_session, fingerprint_hash=OTHER_FP)).decision == ADMIT


@pytest.mark.parametrize(("member_has_phone", "expected"), [(False, HOLD), (True, NOTE)])
async def test_l5_same_phone_model_as_a_banned_person(
    db_session: AsyncSession, member_has_phone: bool, expected: Decision
) -> None:
    await _add(db_session, _ban())
    if member_has_phone:
        await _add(db_session, _member(fingerprint_hash=FP))
    assert (await _check(db_session, fingerprint_hash=FP)).decision == expected


async def test_l6_no_username_no_photo(db_session: AsyncSession) -> None:
    result = await _check(db_session, token_row=_token_row(username=None, photo=False))
    assert result.decision == ADMIT


@pytest.mark.parametrize(("age", "expected"), [(0, NOTE), (6, NOTE), (8, ADMIT)])
async def test_l13_same_ip_as_a_banned_person(
    db_session: AsyncSession, age: int, expected: Decision
) -> None:
    await _add(db_session, _ban(banned_at=datetime.now(UTC) - timedelta(days=age)))
    assert (await _check(db_session, ip_hash=IP)).decision == expected


async def test_l14_desktop_with_one_language(db_session: AsyncSession) -> None:
    env = {"device_type": "desktop", "languages_count": 1, "plugins_count": 5}
    assert (await _check(db_session, env_flags=env)).decision == ADMIT


_EVADER_ROWS = {
    "e0": ({"telegram_user_id": BANNED_USER}, DENY),
    "e1": ({"device_token_hash": TOKEN, "fingerprint_hash": FP, "ip_hash": IP}, DENY),
    "e2": ({"fingerprint_hash": FP, "ip_hash": IP}, DENY),
    "e3": ({"fingerprint_hash": FP}, HOLD),
    "e4": ({"ip_hash": IP}, NOTE),
    "e4_with_evidence": (
        {"ip_hash": IP, "token_row": _token_row(username=None, photo=False)},
        NOTE,
    ),
    "e5": ({}, ADMIT),
    "e7": (
        {
            "device_token_hash": TOKEN,
            "keystroke_profile": _typing(_HUMAN, "mobile", "input_timing"),
        },
        DENY,
    ),
}


@pytest.mark.parametrize("row", list(_EVADER_ROWS))
async def test_evader_ladder(db_session: AsyncSession, row: str) -> None:
    kwargs, expected = _EVADER_ROWS[row]
    await _add(db_session, _ban())
    assert (await _check(db_session, **kwargs)).decision == expected


async def test_e9_second_account_in_a_members_browser(db_session: AsyncSession) -> None:
    await _add(db_session, _member(device_token_hash=TOKEN))
    assert (await _check(db_session, device_token_hash=TOKEN)).decision == HOLD


# --- Typing rhythm ----------------------------------------------------------


def _flights(rng: random.Random) -> list[float]:
    return [0.0] + [rng.uniform(60, 500) for _ in range(50)]


def _jitter(flights: list[float], rng: random.Random, spread: float) -> list[float]:
    return [f * rng.uniform(1 - spread, 1 + spread) for f in flights]


def _no_holds(profile: dict) -> dict:
    """The sample as a phone keyboard stores it, with no key hold times."""
    return {key: value for key, value in profile.items() if key != "holds"}


def _days_ago(days: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


async def _rhythm_world(
    session: AsyncSession,
    *,
    members: int = 25,
    ban_overrides: dict | None = None,
    holds: bool = True,
) -> tuple[list[float], random.Random]:
    """One ban with a stored rhythm plus ``members`` members with random rhythms."""
    rng = random.Random(20261224)
    banned = _flights(rng)
    await _add(
        session,
        _ban(**(ban_overrides or {})),
        _member(
            BANNED_USER,
            fingerprint_hash=FP,
            keystroke_profile=_typing(banned) if holds else _no_holds(_typing(banned)),
            status="banned",
            # Older than the seven days in which R9d looks for copied samples.
            created_at=_days_ago(10),
        ),
        *[
            _member(
                MEMBER + index,
                fingerprint_hash=f"0x{index:064x}",
                keystroke_profile=_typing(_flights(rng))
                if holds
                else _no_holds(_typing(_flights(rng))),
            )
            for index in range(members)
        ],
    )
    return banned, rng


def test_rhythm_similarity_needs_twenty_positions_and_same_input_kind() -> None:
    rng = random.Random(1)
    flights = _flights(rng)
    assert rhythm_similarity(_typing(flights), _typing(flights)) == pytest.approx(1.0)
    assert rhythm_similarity(_typing(flights[:20]), _typing(flights[:20])) == 0.0
    assert rhythm_similarity(_typing(flights), _typing(flights, "mobile")) == 0.0
    assert rhythm_similarity(_typing(flights), _typing(flights, "desktop", "input_timing")) == 0.0


@pytest.mark.parametrize("preset", PRESETS)
async def test_rhythm_alone_never_holds_or_denies(db_session: AsyncSession, preset: str) -> None:
    banned, _ = await _rhythm_world(db_session)
    result = await _check(db_session, preset, keystroke_profile=_typing(banned))
    assert result.decision == ADMIT
    assert not any("rhythm" in factor for factor in result.risk_factors)


@pytest.mark.parametrize(
    ("preset", "expected"),
    # The ban is 10 days old so that strict's own seven-day IP hold does not apply.
    _by_preset(NOTE, HOLD, HOLD),
)
async def test_rhythm_adds_35_when_linked_and_ranked_first(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    banned, rng = await _rhythm_world(
        db_session, ban_overrides={"banned_at": datetime.now(UTC) - timedelta(days=10)}
    )
    result = await _check(
        db_session,
        preset,
        ip_hash=IP,
        keystroke_profile=_typing(_jitter(banned, rng, 0.1)),
    )
    assert result.decision == expected
    assert "evasion_signal:rhythm_ranks_linked_ban:+35" in result.risk_factors
    assert "evasion_score:70" in result.risk_factors


async def test_rhythm_no_points_with_fewer_than_five_members(db_session: AsyncSession) -> None:
    # 10 days old, so that the ban's IP address alone adds no note.
    banned, _ = await _rhythm_world(
        db_session,
        members=4,
        ban_overrides={"banned_at": datetime.now(UTC) - timedelta(days=10)},
    )
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_typing(banned))
    assert result.decision == ADMIT
    assert not any("rhythm" in factor for factor in result.risk_factors)


async def test_rhythm_no_points_when_a_member_is_as_close(db_session: AsyncSession) -> None:
    # Without hold times, where ranking first still decides.
    banned, _ = await _rhythm_world(
        db_session,
        ban_overrides={"banned_at": datetime.now(UTC) - timedelta(days=10)},
        holds=False,
    )
    sample = _no_holds(_typing(banned))
    await _add(db_session, _member(4000, keystroke_profile=sample, created_at=_days_ago(10)))
    result = await _check(db_session, ip_hash=IP, keystroke_profile=sample)
    assert result.decision == ADMIT
    assert not any("rhythm" in factor for factor in result.risk_factors)


async def test_rhythm_on_r4a_is_recorded_only(db_session: AsyncSession) -> None:
    banned, _ = await _rhythm_world(db_session)
    result = await _check(
        db_session, "open", fingerprint_hash=FP, keystroke_profile=_typing(banned)
    )
    assert result.decision == NOTE
    assert "rhythm_ranks_linked_ban" in result.risk_factors
    assert not any(f.startswith("evasion_signal:") for f in result.risk_factors)


# --- The weak fallback fingerprint ------------------------------------------


@pytest.mark.parametrize(("preset", "expected"), _by_preset(HOLD, HOLD, HOLD))
async def test_weak_fingerprint_r3_holds_instead_of_denying(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _ban())
    result = await _check(
        db_session, preset, fingerprint_hash=FP, ip_hash=IP, fingerprint_weak=True
    )
    assert result.decision == expected
    assert "exact_fingerprint_match" in result.risk_factors
    assert "ip_hash_match" in result.risk_factors


@pytest.mark.parametrize(("preset", "expected"), _by_preset(ADMIT, NOTE, HOLD))
async def test_weak_fingerprint_r4a_is_treated_as_r4b(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, _ban())
    result = await _check(db_session, preset, fingerprint_hash=FP, fingerprint_weak=True)
    assert result.decision == expected
    scored = "evasion_signal:shared_fingerprint_ban_match:+40" in result.risk_factors
    assert scored == (preset != "open")


async def test_weak_fingerprint_does_not_soften_a_device_token_ban(
    db_session: AsyncSession,
) -> None:
    await _add(db_session, _ban())
    result = await _check(
        db_session, device_token_hash=TOKEN, fingerprint_hash=FP, fingerprint_weak=True
    )
    assert result.decision == DENY


# --- A named capture method skips nothing -----------------------------------

# First flight 0, as the page records the first event.
_CONSTANT = [0.0] + [200.0] * 29


@pytest.mark.parametrize(("preset", "expected"), _by_preset(HOLD, HOLD, HOLD))
@pytest.mark.parametrize("method", ["input_timing", "key_events"])
@pytest.mark.parametrize(
    "flights", [_CONSTANT, [0.0] + [40.0, 90.0] * 8], ids=["constant", "too_fast"]
)
async def test_r9c_applies_to_every_capture_method(
    db_session: AsyncSession, flights: list[float], method: str, preset: str, expected: Decision
) -> None:
    profile = _typing(flights, "mobile", method)
    result = await _check(db_session, preset, keystroke_profile=profile)
    assert result.decision == expected


@pytest.mark.parametrize("preset", PRESETS)
async def test_swipe_typing_with_one_event_per_word_is_admitted(
    db_session: AsyncSession, preset: str
) -> None:
    rng = random.Random(9)
    flights = [0.0] + [rng.uniform(450, 1600) for _ in range(24)]
    profile = _typing(flights, "mobile", "input_timing")
    assert profile["duration_ms"] > 20_000
    result = await _check(db_session, preset, keystroke_profile=profile)
    assert result.decision == ADMIT


# --- R10: foreign evidence --------------------------------------------------

THIRD_CHANNEL = -100888


def _attempts(channels: list[int], fingerprint: str = FP) -> list[IPSession]:
    return [
        IPSession(
            ip_hash="0x" + "12" * 32,
            telegram_user_id=4000 + index,
            channel_id=channel,
            action="block" if index % 2 else "pending",
            fingerprint_hash=fingerprint,
            shared=True,
            timestamp=datetime.now(UTC),
        )
        for index, channel in enumerate(channels)
    ]


@pytest.mark.parametrize(("preset", "expected"), _by_preset(NOTE, HOLD, HOLD))
async def test_r10_repeated_attempts_in_other_communities(
    db_session: AsyncSession, preset: str, expected: Decision
) -> None:
    await _add(db_session, *_attempts([OTHER_CHANNEL, OTHER_CHANNEL, THIRD_CHANNEL]))
    result = await _check(db_session, preset, fingerprint_hash=FP)
    assert result.decision == expected
    assert "prior_blocks:3" in result.risk_factors


@pytest.mark.parametrize(
    "channels",
    [[OTHER_CHANNEL] * 3, [OTHER_CHANNEL, THIRD_CHANNEL]],
    ids=["one_community", "two_attempts"],
)
async def test_r10_too_few_attempts_change_nothing(
    db_session: AsyncSession, channels: list[int]
) -> None:
    await _add(db_session, *_attempts(channels))
    assert (await _check(db_session, "strict", fingerprint_hash=FP)).decision == ADMIT


def _listed_chain(kind: str) -> MagicMock:
    chain = _chain()
    if kind == "blacklist":
        chain.is_banned = AsyncMock(return_value=True)
    else:
        chain.get_reputation = AsyncMock(return_value={"score": 100, "active_bans": 1})
    return chain


@pytest.mark.parametrize(("preset", "expected"), _by_preset(NOTE, HOLD, HOLD))
@pytest.mark.parametrize("kind", ["blacklist", "reputation"])
async def test_r10_chain_evidence_follows_the_column(
    db_session: AsyncSession, kind: str, preset: str, expected: Decision
) -> None:
    result = await check_known_bad(
        db_session,
        _listed_chain(kind),
        telegram_user_id=JOINER,
        fingerprint_hash=FP,
        ip_hash=OTHER_IP,
        channel_id=CHANNEL,
        policy=_policy(preset),
        token_row=_token_row(),
    )
    assert result.decision == expected


@pytest.mark.parametrize(
    ("member_has_phone", "preset", "expected"),
    [(True, "open", ADMIT), (True, "balanced", NOTE), (False, "open", NOTE)],
)
@pytest.mark.parametrize("kind", ["blacklist", "reputation"])
async def test_r10_chain_adds_nothing_to_an_own_fingerprint_decision(
    db_session: AsyncSession,
    kind: str,
    member_has_phone: bool,
    preset: str,
    expected: Decision,
) -> None:
    await _add(db_session, _ban())
    if member_has_phone:
        await _add(db_session, _member(fingerprint_hash=FP))
    result = await check_known_bad(
        db_session,
        _listed_chain(kind),
        telegram_user_id=JOINER,
        fingerprint_hash=FP,
        ip_hash=OTHER_IP,
        channel_id=CHANNEL,
        policy=_policy(preset),
        token_row=_token_row(),
    )
    assert result.decision == expected


@pytest.mark.parametrize("preset", PRESETS)
async def test_r10_a_foreign_ban_ip_alone_changes_nothing(
    db_session: AsyncSession, preset: str
) -> None:
    await _add(db_session, _ban(channel_id=OTHER_CHANNEL))
    result = await _check(db_session, preset, ip_hash=IP)
    assert result.decision == ADMIT
    assert "ip_hash_match" not in result.risk_factors


# --- Default column ---------------------------------------------------------


@pytest.mark.parametrize(
    ("member_has_phone", "expected"), [(False, HOLD), (True, NOTE)], ids=["r4a", "r4b"]
)
async def test_unknown_preset_behaves_as_balanced(
    db_session: AsyncSession, member_has_phone: bool, expected: Decision
) -> None:
    await _add(db_session, _ban())
    if member_has_phone:
        await _add(db_session, _member(fingerprint_hash=FP))
    result = await _check(db_session, "no-such-preset", fingerprint_hash=FP)
    assert result.decision == expected


@pytest.mark.parametrize(
    ("member_has_phone", "expected"), [(False, HOLD), (True, NOTE)], ids=["r4a", "r4b"]
)
async def test_no_policy_row_behaves_as_balanced(
    db_session: AsyncSession, member_has_phone: bool, expected: Decision
) -> None:
    await _add(db_session, _ban())
    if member_has_phone:
        await _add(db_session, _member(fingerprint_hash=FP))
    result = await _check(db_session, fingerprint_hash=FP, policy=None)
    assert result.decision == expected


# --- R5 as clarified --------------------------------------------------------


async def test_r5_open_ip_of_an_own_ban_alone_admits(db_session: AsyncSession) -> None:
    await _add(db_session, _ban())
    assert (await _check(db_session, "open", ip_hash=IP)).decision == ADMIT


async def test_r5_open_sparse_account_is_a_note_never_a_hold(db_session: AsyncSession) -> None:
    await _add(db_session, _ban())
    result = await _check(
        db_session, "open", ip_hash=IP, token_row=_token_row(username=None, photo=False)
    )
    assert result.decision == NOTE


@pytest.mark.parametrize(
    ("age", "sparse", "expected"),
    [(6, False, HOLD), (8, False, ADMIT), (8, True, NOTE)],
)
async def test_r5_strict_by_age_then_score(
    db_session: AsyncSession, age: int, sparse: bool, expected: Decision
) -> None:
    await _add(db_session, _ban(banned_at=datetime.now(UTC) - timedelta(days=age)))
    token_row = _token_row(username=None, photo=False) if sparse else _token_row()
    result = await _check(db_session, "strict", ip_hash=IP, token_row=token_row)
    assert result.decision == expected


# --- Who counts as a member -------------------------------------------------


@pytest.mark.parametrize(
    ("status", "r4b", "r6", "r7"),
    [
        ("approved", True, HOLD, True),
        ("reverification_required", True, HOLD, True),
        ("held", False, ADMIT, False),
        ("banned", False, ADMIT, False),
    ],
)
async def test_which_profiles_count_as_members(
    db_session: AsyncSession, status: str, r4b: bool, r6: Decision, r7: bool
) -> None:
    await _add(db_session, _member(fingerprint_hash=OTHER_FP, status=status))
    r7_result = await _check(db_session, fingerprint_hash=OTHER_FP)
    assert ("shared_fingerprint_with_member" in r7_result.risk_factors) == r7

    await _add(db_session, _member(2001, device_token_hash=TOKEN, status=status))
    assert (await _check(db_session, device_token_hash=TOKEN)).decision == r6

    await _add(db_session, _ban(), _member(2002, fingerprint_hash=FP, status=status))
    r4_result = await _check(db_session, fingerprint_hash=FP)
    assert r4_result.decision == (NOTE if r4b else HOLD)


async def test_rhythm_member_pool_is_limited_in_sql(db_session: AsyncSession) -> None:
    banned, rng = await _rhythm_world(
        db_session, ban_overrides={"banned_at": datetime.now(UTC) - timedelta(days=10)}
    )
    # Newer profiles that cannot be compared must not use up the pool.
    await _add(
        db_session,
        *[
            _member(
                7000 + index,
                keystroke_profile=_typing(_flights(rng), "desktop", "input_timing"),
                created_at=datetime.now(UTC) + timedelta(days=1),
            )
            for index in range(45)
        ],
    )
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement)

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        result = await _check(db_session, ip_hash=IP, keystroke_profile=_typing(banned))
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert "rhythm_ranks_linked_ban" in result.risk_factors
    [pool] = [s for s in statements if "profiles.telegram_user_id NOT IN" in s]
    assert "LIMIT" in pool
