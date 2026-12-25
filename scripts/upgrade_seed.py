"""Rows of realistic volume for the released schema, filled by SQL.

Only columns of the old schema are named, so the same statements keep working when the
current code adds more.
"""

from __future__ import annotations

import json

import asyncpg

CHAT = -1001000000001  # the first chat the fake Telegram server creates
BANNED_BROWSER_TOKEN = "old-ban-browser-token-000001"
PROFILES, BANS, SESSIONS, TOKENS = 50_000, 5_000, 200_000, 20_000


def _hash(expression: str) -> str:
    return f"('0x' || encode(sha256(convert_to({expression}, 'UTF8')), 'hex'))"


_CHANNEL = f"CASE WHEN n % 10 < 9 THEN {CHAT} ELSE -1002000000000 - n % 50 END"

_STATEMENTS = (
    f"""INSERT INTO identities (id)
    SELECT md5('identity' || n)::uuid::text FROM generate_series(1, {PROFILES}) n""",
    f"""INSERT INTO profiles (telegram_user_id, channel_id, identity_id, fingerprint_hash,
        device_token_hash, keystroke_profile, device_type, ip_hash, fingerprint_confidence,
        username_snapshot, display_name_snapshot, status, created_at)
    SELECT 1000000 + n, {_CHANNEL}, md5('identity' || n)::uuid::text,
        CASE WHEN n % 10 < 3 THEN {_hash("'phone' || (n % 200)")}
             ELSE {_hash("'device' || n")} END,
        {_hash("'browser' || n")}, s.profile,
        CASE WHEN n % 10 < 6 THEN 'mobile' ELSE 'desktop' END,
        {_hash("'address' || (n % 20000)")}, 0.6, 'user' || n, 'Person ' || n,
        CASE WHEN n % 20 = 0 THEN 'banned' WHEN n % 20 = 1 THEN 'held' ELSE 'approved' END,
        now() - random() * interval '180 days'
    FROM generate_series(1, {PROFILES}) n
    JOIN samples s ON s.k = n % (SELECT count(*) FROM samples)""",
    # Half the bans are this chat's banned members, half are other communities'.
    f"""INSERT INTO bans (telegram_user_id, channel_id, shared, fingerprint_hash,
        device_token_hash, ip_hash, reason, chain_ban_index, status, banned_at)
    SELECT telegram_user_id, {CHAT}, true, fingerprint_hash, device_token_hash, ip_hash,
        'admin_ban', 0, 'active', now() - random() * interval '180 days'
    FROM profiles WHERE status = 'banned' ORDER BY id LIMIT {BANS // 2}""",
    f"""INSERT INTO bans (telegram_user_id, channel_id, shared, fingerprint_hash,
        device_token_hash, ip_hash, reason, chain_ban_index, status, banned_at)
    SELECT 5000000 + n, -1002000000000 - n % 50, true, {_hash("'banned' || n")},
        {_hash("'banned-browser' || n")}, {_hash("'address' || (n % 20000)")}, 'admin_ban', 0,
        'active', now() - random() * interval '180 days'
    FROM generate_series(1, {BANS - BANS // 2}) n""",
    f"""INSERT INTO ip_sessions (ip_hash, telegram_user_id, channel_id, action,
        fingerprint_hash, shared, timestamp)
    SELECT {_hash("'address' || (n % 20000)")}, 1000000 + 1 + n % {PROFILES},
        CASE WHEN n % 2 = 0 THEN {CHAT} ELSE -1002000000000 - n % 50 END,
        (ARRAY['opened','approve','opened','approve','pending','block'])[1 + n % 6],
        {_hash("'device' || (1 + n % 50000)")}, n % 5 <> 0, now() - random() * interval '30 days'
    FROM generate_series(1, {SESSIONS}) n""",
    f"""INSERT INTO tokens (token, telegram_user_id, channel_id, expires_at, used,
        join_username, join_display_name, join_channel_title)
    SELECT md5('token' || n), 1000000 + n, {CHAT}, now() - interval '1 day', n % 4 <> 0,
        'user' || n, 'Person ' || n, 'Harbor Readers'
    FROM generate_series(1, {TOKENS}) n""",
    f"""INSERT INTO channel_security_settings (channel_id, security_preset,
        network_registry_mode, share_bans_to_network, social_profiling_enabled,
        social_api_fail_mode, social_external_api_enabled, wizard_completed_at, wizard_version)
    VALUES ({CHAT}, 'balanced', 'read_write', true, true, 'fail_open', false, now(), 1)""",
)


async def seed(url: str, samples: list[dict]) -> dict[str, int]:
    """Fill the old schema; `samples` are typing profiles the old code built."""
    conn = await asyncpg.connect(url)
    try:
        await conn.execute("CREATE TEMP TABLE samples (k int PRIMARY KEY, profile jsonb)")
        await conn.executemany(
            "INSERT INTO samples VALUES ($1, $2::jsonb)",
            [(n, json.dumps(p)) for n, p in enumerate(samples)],
        )
        for statement in _STATEMENTS:
            await conn.execute(statement)
        # One old ban of this chat on a browser the health check will present again.
        await conn.execute(
            f"UPDATE bans SET device_token_hash = {_hash('$1')} "
            f"WHERE id = (SELECT min(id) FROM bans WHERE channel_id = {CHAT})",
            f"singulr-dt:{BANNED_BROWSER_TOKEN}",
        )
        await conn.execute("VACUUM ANALYZE")
        counts = {}
        for table in ("profiles", "bans", "ip_sessions", "tokens"):
            counts[table] = await conn.fetchval(f"SELECT count(*) FROM {table}")
        counts["database MB"] = await conn.fetchval(
            "SELECT pg_database_size(current_database()) / 1048576"
        )
        return counts
    finally:
        await conn.close()
