"""Tests for internal identity clustering (hard links only)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import Identity, IdentityMergeLog, Profile
from singulr.services.identity import (
    backfill_identities,
    linked_accounts_for_user,
    resolve_identity,
)

_FP_A = "0x" + "d1" * 32
_FP_B = "0x" + "d2" * 32


_TOKEN = "0x" + "d3" * 32


def _profile(
    user_id: int,
    fingerprint: str,
    *,
    device: str = "desktop",
    identity_id: str | None = None,
    token: str | None = None,
) -> Profile:
    return Profile(
        telegram_user_id=user_id,
        fingerprint_hash=fingerprint,
        device_token_hash=token,
        keystroke_profile={},
        device_type=device,
        identity_id=identity_id,
    )


@pytest.mark.asyncio
async def test_new_verification_creates_identity(db_session: AsyncSession) -> None:
    """First sighting of an account+device mints an identity and claims the profile."""
    db_session.add(_profile(1001, _FP_A))
    await db_session.commit()

    identity_id = await resolve_identity(
        db_session, telegram_user_id=1001, fingerprint_hash=_FP_A
    )

    profile = await db_session.scalar(select(Profile).where(Profile.telegram_user_id == 1001))
    assert profile is not None
    assert profile.identity_id == identity_id
    assert await db_session.get(Identity, identity_id) is not None


@pytest.mark.asyncio
async def test_same_device_new_account_joins_existing_identity(
    db_session: AsyncSession,
) -> None:
    """Same device token on a fresh Telegram account links to the same person."""
    db_session.add(_profile(1002, _FP_A, token=_TOKEN))
    await db_session.commit()
    first = await resolve_identity(
        db_session, telegram_user_id=1002, fingerprint_hash=_FP_A, device_token_hash=_TOKEN
    )

    db_session.add(_profile(1003, _FP_A, device="mobile", token=_TOKEN))
    await db_session.commit()
    second = await resolve_identity(
        db_session, telegram_user_id=1003, fingerprint_hash=_FP_A, device_token_hash=_TOKEN
    )

    assert second == first


@pytest.mark.asyncio
async def test_bridging_verification_merges_identities_with_audit(
    db_session: AsyncSession,
) -> None:
    """A verification connecting two identities merges them and logs evidence."""
    db_session.add(_profile(1004, _FP_A, token=_TOKEN))
    await db_session.commit()
    identity_a = await resolve_identity(db_session, telegram_user_id=1004, fingerprint_hash=_FP_A)

    db_session.add(_profile(1005, _FP_B))
    await db_session.commit()
    identity_b = await resolve_identity(db_session, telegram_user_id=1005, fingerprint_hash=_FP_B)
    assert identity_a != identity_b

    # Account 1005 now verifies on device A — hard bridge between both identities.
    db_session.add(_profile(1005, _FP_A, device="mobile", token=_TOKEN))
    await db_session.commit()
    merged = await resolve_identity(
        db_session, telegram_user_id=1005, fingerprint_hash=_FP_A, device_token_hash=_TOKEN
    )

    assert merged in {identity_a, identity_b}
    survivors = {
        p.identity_id
        for p in (await db_session.scalars(select(Profile))).all()
    }
    assert survivors == {merged}
    log = await db_session.scalar(select(IdentityMergeLog))
    assert log is not None
    assert {log.from_identity, log.into_identity} == {identity_a, identity_b}


@pytest.mark.asyncio
async def test_backfill_groups_legacy_profiles(db_session: AsyncSession) -> None:
    """Backfill assigns identities to pre-existing profiles, grouping by device."""
    db_session.add(_profile(1006, _FP_A, token=_TOKEN))
    db_session.add(_profile(1007, _FP_A, device="mobile", token=_TOKEN))
    db_session.add(_profile(1008, _FP_B))
    await db_session.commit()

    assigned = await backfill_identities(db_session)

    assert assigned == 3
    profiles = (await db_session.scalars(select(Profile))).all()
    by_user = {p.telegram_user_id: p.identity_id for p in profiles}
    assert by_user[1006] == by_user[1007]
    assert by_user[1008] != by_user[1006]
    # Idempotent: second run assigns nothing.
    assert await backfill_identities(db_session) == 0


@pytest.mark.asyncio
async def test_linked_accounts_for_user(db_session: AsyncSession) -> None:
    """Linked accounts lists every Telegram account on the person's identity."""
    db_session.add(_profile(1009, _FP_A, token=_TOKEN))
    db_session.add(_profile(1010, _FP_A, device="mobile", token=_TOKEN))
    await db_session.commit()
    await resolve_identity(
        db_session, telegram_user_id=1009, fingerprint_hash=_FP_A, device_token_hash=_TOKEN
    )

    accounts = await linked_accounts_for_user(db_session, 1009)

    assert set(accounts) == {1009, 1010}
