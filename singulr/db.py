"""SQLAlchemy async database setup."""

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.schema import CreateIndex, CreateTable

from singulr.config import get_settings


class Base(DeclarativeBase):
    """Declarative base for ORM models."""


settings = get_settings()
engine = create_async_engine(settings.database_url, echo=False, hide_parameters=True)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """Yield a database session for FastAPI dependencies."""
    async with SessionLocal() as session:
        yield session


async def init_db() -> None:
    """Create all tables, apply additive schema patches, and backfill identities."""
    from singulr import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _apply_schema_patches(conn)

    from singulr.services.identity import backfill_identities
    from singulr.services.pattern_store import backfill_patterns

    async with SessionLocal() as session:
        await backfill_identities(session)
        await backfill_patterns(session)


async def _has_old_profile_key(conn) -> bool:
    """True while SQLite's profiles table is unique on less than person, device and chat."""
    from sqlalchemy import text

    chat_key = {"telegram_user_id", "device_type", "channel_id"}
    indexes = (await conn.execute(text("PRAGMA index_list(profiles)"))).fetchall()
    for _, name, unique, *_rest in indexes:
        if not unique:
            continue
        columns = (await conn.execute(text(f"PRAGMA index_info('{name}')"))).fetchall()
        if {row[2] for row in columns} < chat_key:
            return True
    return False


async def _rebuild_sqlite_profiles(conn) -> None:
    """Move profiles to the per-chat key; SQLite cannot drop a table's unique constraint."""
    from sqlalchemy import MetaData, text

    if not await _has_old_profile_key(conn):
        return
    table = Base.metadata.tables["profiles"]
    rebuilt = table.to_metadata(MetaData(), name="profiles_rebuild")
    columns = ", ".join(column.name for column in table.columns)
    # The driver opens its transaction only before a data change, never before DDL: without
    # this no-op each statement below would be committed on its own.
    await conn.execute(text("UPDATE profiles SET id = id WHERE 0"))
    await conn.execute(CreateTable(rebuilt))
    await conn.execute(
        text(f"INSERT INTO profiles_rebuild ({columns}) SELECT {columns} FROM profiles")
    )
    await conn.execute(text("DROP TABLE profiles"))
    await conn.execute(text("ALTER TABLE profiles_rebuild RENAME TO profiles"))
    for index in table.indexes:
        await conn.execute(CreateIndex(index))


def _drop_profiles_constraint(name: str) -> str:
    """Postgres statement that drops a profiles constraint only when it exists."""
    return (
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = "
        f"'{name}' AND conrelid = 'profiles'::regclass) THEN "
        f"ALTER TABLE profiles DROP CONSTRAINT {name}; END IF; END $$"
    )


async def _apply_schema_patches(conn) -> None:
    """Idempotent ALTERs for columns added after initial deploy."""
    from sqlalchemy import text

    dialect = conn.dialect.name
    if dialect == "postgresql":
        statements = [
            # profiles: drop old single-user unique constraint. Dropping takes an exclusive
            # lock even when there is nothing to drop, so the catalog is asked first.
            _drop_profiles_constraint("profiles_telegram_user_id_key"),
            # The first schema's key was a unique index, not a constraint. It is made again
            # below, not unique.
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_index WHERE indexrelid = "
            "to_regclass('ix_profiles_telegram_user_id') AND indisunique) THEN "
            "DROP INDEX ix_profiles_telegram_user_id; END IF; END $$",
            "ALTER TABLE waiting_people ADD COLUMN IF NOT EXISTS retry_evidence JSON",
            "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS channel_id BIGINT",
            "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS held_at TIMESTAMPTZ",
            "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS announced_at TIMESTAMPTZ",
            # profiles: one record per person, device type and chat. The old key was a
            # constraint on a fresh database and a bare index on a patched one.
            _drop_profiles_constraint("uq_profiles_user_device"),
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_class WHERE oid = "
            "to_regclass('uq_profiles_user_device')) THEN "
            "DROP INDEX uq_profiles_user_device; END IF; END $$",
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = "
            "'uq_profiles_user_device_chat' AND conrelid = 'profiles'::regclass) THEN "
            "ALTER TABLE profiles ADD CONSTRAINT uq_profiles_user_device_chat "
            "UNIQUE (telegram_user_id, device_type, channel_id); END IF; END $$",
            "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS identity_id VARCHAR(36)",
            "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS device_token_hash VARCHAR(66)",
            "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS fingerprint_confidence DOUBLE PRECISION",
            "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS username_snapshot VARCHAR(64)",
            "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS display_name_snapshot VARCHAR(256)",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS chain_ban_index INTEGER DEFAULT 0",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS chain_channel_id BIGINT",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS chain_overturn_pending BOOLEAN DEFAULT FALSE",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS category VARCHAR(32) DEFAULT 'other'",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS severity VARCHAR(16) DEFAULT 'medium'",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS wizard_completed_at TIMESTAMPTZ",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS device_token_hash VARCHAR(66)",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS channel_id BIGINT",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS shared BOOLEAN DEFAULT TRUE",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS status VARCHAR(16) DEFAULT 'active'",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS overturned_at TIMESTAMPTZ",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS username_snapshot VARCHAR(64)",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS display_name_snapshot VARCHAR(256)",
            # bans: a fingerprint is unique per community and account
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_index WHERE indexrelid = "
            "to_regclass('ix_bans_fingerprint_hash') AND indisunique) THEN "
            "DROP INDEX ix_bans_fingerprint_hash; END IF; END $$",
            "CREATE INDEX IF NOT EXISTS ix_bans_fingerprint_hash ON bans(fingerprint_hash)",
            "DROP INDEX IF EXISTS uq_bans_fingerprint_channel",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_bans_fingerprint_channel_user ON bans(fingerprint_hash, channel_id, telegram_user_id)",
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS channel_id BIGINT",
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS message_id BIGINT",
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS username_snapshot VARCHAR(64)",
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS display_name_snapshot VARCHAR(256)",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS share_bans_to_network BOOLEAN DEFAULT FALSE",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS network_auto_reject_categories JSONB",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS instant_ban_categories JSONB",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS social_profiling_enabled BOOLEAN DEFAULT TRUE",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS social_api_fail_mode VARCHAR(16) DEFAULT 'fail_open'",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS social_pending_score_threshold INTEGER",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS social_pending_score_threshold INTEGER",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS social_external_api_enabled BOOLEAN DEFAULT FALSE",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS wizard_version INTEGER DEFAULT 1",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS automation_flag_mode VARCHAR(16)",
            "ALTER TABLE channel_security_settings ADD COLUMN IF NOT EXISTS ai_pending_score_threshold INTEGER",
            "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS join_username VARCHAR(64)",
            "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS join_display_name VARCHAR(256)",
            "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS join_language_code VARCHAR(16)",
            "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS join_has_profile_photo BOOLEAN",
            "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS join_channel_title VARCHAR(256)",
            "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS social_profile_cache JSONB",
            "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS social_analyzed_at TIMESTAMPTZ",
            "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS verify_challenge_secret VARCHAR(128)",
            "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS bound_visitor_id VARCHAR(128)",
            "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS first_precheck_at TIMESTAMPTZ",
            "ALTER TABLE chat_roles ADD COLUMN IF NOT EXISTS attached_channel_id BIGINT",
            "ALTER TABLE ip_sessions ADD COLUMN IF NOT EXISTS fingerprint_hash VARCHAR(66)",
            "ALTER TABLE ip_sessions ADD COLUMN IF NOT EXISTS shared BOOLEAN DEFAULT TRUE",
            "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS device_profile_hash VARCHAR(66)",
            "ALTER TABLE ip_sessions ADD COLUMN IF NOT EXISTS device_profile_hash VARCHAR(66)",
            "ALTER TABLE bans ADD COLUMN IF NOT EXISTS device_profile_hash VARCHAR(66)",
        ]
        for statement in statements:
            await conn.execute(text(statement))
        await _create_cleanup_indexes(conn)
        await _create_model_indexes(conn)
        return

    if dialect != "sqlite":
        return

    async def _sqlite_columns(table: str) -> set[str]:
        result = await conn.execute(text(f"PRAGMA table_info({table})"))
        return {row[1] for row in result.fetchall()}

    waiting_cols = await _sqlite_columns("waiting_people")
    if waiting_cols and "retry_evidence" not in waiting_cols:
        await conn.execute(text("ALTER TABLE waiting_people ADD COLUMN retry_evidence JSON"))
    profile_cols = await _sqlite_columns("profiles")
    if profile_cols and "channel_id" not in profile_cols:
        await conn.execute(text("ALTER TABLE profiles ADD COLUMN channel_id BIGINT"))
    if profile_cols and "identity_id" not in profile_cols:
        await conn.execute(text("ALTER TABLE profiles ADD COLUMN identity_id VARCHAR(36)"))
    if profile_cols and "device_token_hash" not in profile_cols:
        await conn.execute(text("ALTER TABLE profiles ADD COLUMN device_token_hash VARCHAR(66)"))
    if profile_cols and "fingerprint_confidence" not in profile_cols:
        await conn.execute(text("ALTER TABLE profiles ADD COLUMN fingerprint_confidence FLOAT"))
    if profile_cols and "username_snapshot" not in profile_cols:
        await conn.execute(text("ALTER TABLE profiles ADD COLUMN username_snapshot VARCHAR(64)"))
    if profile_cols and "display_name_snapshot" not in profile_cols:
        await conn.execute(text("ALTER TABLE profiles ADD COLUMN display_name_snapshot VARCHAR(256)"))
    if profile_cols and "held_at" not in profile_cols:
        await conn.execute(text("ALTER TABLE profiles ADD COLUMN held_at DATETIME"))
    if profile_cols and "announced_at" not in profile_cols:
        await conn.execute(text("ALTER TABLE profiles ADD COLUMN announced_at DATETIME"))
    if profile_cols and "device_profile_hash" not in profile_cols:
        await conn.execute(text("ALTER TABLE profiles ADD COLUMN device_profile_hash VARCHAR(66)"))
    if profile_cols:
        await _rebuild_sqlite_profiles(conn)

    ban_cols = await _sqlite_columns("bans")
    if ban_cols and "category" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN category VARCHAR(32) DEFAULT 'other'"))
    if ban_cols and "severity" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN severity VARCHAR(16) DEFAULT 'medium'"))
    if "chain_ban_index" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN chain_ban_index INTEGER DEFAULT 0"))
    if ban_cols and "chain_channel_id" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN chain_channel_id BIGINT"))
    if ban_cols and "chain_overturn_pending" not in ban_cols:
        await conn.execute(
            text("ALTER TABLE bans ADD COLUMN chain_overturn_pending BOOLEAN DEFAULT 0")
        )
    if ban_cols and "device_token_hash" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN device_token_hash VARCHAR(66)"))
    if "channel_id" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN channel_id BIGINT"))
    if "shared" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN shared BOOLEAN DEFAULT 1"))
    if "status" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN status VARCHAR(16) DEFAULT 'active'"))
    if "overturned_at" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN overturned_at DATETIME"))
    if ban_cols and "username_snapshot" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN username_snapshot VARCHAR(64)"))
    if ban_cols and "display_name_snapshot" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN display_name_snapshot VARCHAR(256)"))
    if ban_cols and "device_profile_hash" not in ban_cols:
        await conn.execute(text("ALTER TABLE bans ADD COLUMN device_profile_hash VARCHAR(66)"))

    # A fingerprint is unique per community and account: drop the older unique indexes.
    ban_indexes = (await conn.execute(text("PRAGMA index_list(bans)"))).fetchall()
    if any(row[1] == "ix_bans_fingerprint_hash" and row[2] for row in ban_indexes):
        await conn.execute(text("DROP INDEX ix_bans_fingerprint_hash"))
    await conn.execute(
        text("CREATE INDEX IF NOT EXISTS ix_bans_fingerprint_hash ON bans(fingerprint_hash)")
    )
    await conn.execute(text("DROP INDEX IF EXISTS uq_bans_fingerprint_channel"))
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_bans_fingerprint_channel_user "
            "ON bans(fingerprint_hash, channel_id, telegram_user_id)"
        )
    )

    message_cols = await _sqlite_columns("messages")
    if message_cols and "channel_id" not in message_cols:
        await conn.execute(text("ALTER TABLE messages ADD COLUMN channel_id BIGINT"))
    if message_cols and "message_id" not in message_cols:
        await conn.execute(text("ALTER TABLE messages ADD COLUMN message_id BIGINT"))
    if message_cols and "username_snapshot" not in message_cols:
        await conn.execute(text("ALTER TABLE messages ADD COLUMN username_snapshot VARCHAR(64)"))
    if message_cols and "display_name_snapshot" not in message_cols:
        await conn.execute(text("ALTER TABLE messages ADD COLUMN display_name_snapshot VARCHAR(256)"))

    settings_cols = await _sqlite_columns("channel_security_settings")
    if settings_cols and "wizard_completed_at" not in settings_cols:
        await conn.execute(
            text("ALTER TABLE channel_security_settings ADD COLUMN wizard_completed_at DATETIME")
        )
    if settings_cols and "share_bans_to_network" not in settings_cols:
        await conn.execute(
            text("ALTER TABLE channel_security_settings ADD COLUMN share_bans_to_network BOOLEAN DEFAULT 0")
        )
    if settings_cols and "network_auto_reject_categories" not in settings_cols:
        await conn.execute(
            text("ALTER TABLE channel_security_settings ADD COLUMN network_auto_reject_categories JSON")
        )
    if settings_cols and "instant_ban_categories" not in settings_cols:
        await conn.execute(
            text("ALTER TABLE channel_security_settings ADD COLUMN instant_ban_categories JSON")
        )
    if settings_cols and "social_profiling_enabled" not in settings_cols:
        await conn.execute(
            text(
                "ALTER TABLE channel_security_settings ADD COLUMN social_profiling_enabled BOOLEAN DEFAULT 1"
            )
        )
    if settings_cols and "social_api_fail_mode" not in settings_cols:
        await conn.execute(
            text(
                "ALTER TABLE channel_security_settings ADD COLUMN social_api_fail_mode VARCHAR(16) DEFAULT 'fail_open'"
            )
        )
    if settings_cols and "social_pending_score_threshold" not in settings_cols:
        await conn.execute(
            text(
                "ALTER TABLE channel_security_settings ADD COLUMN social_pending_score_threshold INTEGER"
            )
        )
    if settings_cols and "social_external_api_enabled" not in settings_cols:
        await conn.execute(
            text(
                "ALTER TABLE channel_security_settings ADD COLUMN social_external_api_enabled BOOLEAN DEFAULT 0"
            )
        )
    if settings_cols and "wizard_version" not in settings_cols:
        await conn.execute(
            text("ALTER TABLE channel_security_settings ADD COLUMN wizard_version INTEGER DEFAULT 1")
        )
    if settings_cols and "automation_flag_mode" not in settings_cols:
        await conn.execute(
            text("ALTER TABLE channel_security_settings ADD COLUMN automation_flag_mode VARCHAR(16)")
        )
    if settings_cols and "ai_pending_score_threshold" not in settings_cols:
        await conn.execute(
            text(
                "ALTER TABLE channel_security_settings ADD COLUMN ai_pending_score_threshold INTEGER"
            )
        )

    ip_session_cols = await _sqlite_columns("ip_sessions")
    if ip_session_cols and "fingerprint_hash" not in ip_session_cols:
        await conn.execute(text("ALTER TABLE ip_sessions ADD COLUMN fingerprint_hash VARCHAR(66)"))
    if ip_session_cols and "shared" not in ip_session_cols:
        await conn.execute(text("ALTER TABLE ip_sessions ADD COLUMN shared BOOLEAN DEFAULT 1"))
    if ip_session_cols and "device_profile_hash" not in ip_session_cols:
        await conn.execute(
            text("ALTER TABLE ip_sessions ADD COLUMN device_profile_hash VARCHAR(66)")
        )

    chat_role_cols = await _sqlite_columns("chat_roles")
    if chat_role_cols and "attached_channel_id" not in chat_role_cols:
        await conn.execute(text("ALTER TABLE chat_roles ADD COLUMN attached_channel_id BIGINT"))

    token_cols = await _sqlite_columns("tokens")
    if token_cols and "join_username" not in token_cols:
        await conn.execute(text("ALTER TABLE tokens ADD COLUMN join_username VARCHAR(64)"))
    if token_cols and "join_display_name" not in token_cols:
        await conn.execute(text("ALTER TABLE tokens ADD COLUMN join_display_name VARCHAR(256)"))
    if token_cols and "join_language_code" not in token_cols:
        await conn.execute(text("ALTER TABLE tokens ADD COLUMN join_language_code VARCHAR(16)"))
    if token_cols and "join_has_profile_photo" not in token_cols:
        await conn.execute(text("ALTER TABLE tokens ADD COLUMN join_has_profile_photo BOOLEAN"))
    if token_cols and "join_channel_title" not in token_cols:
        await conn.execute(text("ALTER TABLE tokens ADD COLUMN join_channel_title VARCHAR(256)"))
    if token_cols and "social_profile_cache" not in token_cols:
        await conn.execute(text("ALTER TABLE tokens ADD COLUMN social_profile_cache JSON"))
    if token_cols and "social_analyzed_at" not in token_cols:
        await conn.execute(text("ALTER TABLE tokens ADD COLUMN social_analyzed_at DATETIME"))
    if token_cols and "verify_challenge_secret" not in token_cols:
        await conn.execute(text("ALTER TABLE tokens ADD COLUMN verify_challenge_secret VARCHAR(128)"))
    if token_cols and "bound_visitor_id" not in token_cols:
        await conn.execute(text("ALTER TABLE tokens ADD COLUMN bound_visitor_id VARCHAR(128)"))
    if token_cols and "first_precheck_at" not in token_cols:
        await conn.execute(text("ALTER TABLE tokens ADD COLUMN first_precheck_at DATETIME"))

    # --- Indexes for the daily clean-up (services/retention.py) ------------------
    await _create_cleanup_indexes(conn)
    await _create_model_indexes(conn)


async def _create_model_indexes(conn) -> None:
    """Make the indexes a table from an older version lacks; create_all skips existing tables."""
    for table in Base.metadata.sorted_tables:
        for index in sorted(table.indexes, key=lambda index: index.name):
            await conn.execute(CreateIndex(index, if_not_exists=True))


_CLEANUP_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_tokens_expires_at ON tokens(expires_at)",
    "CREATE INDEX IF NOT EXISTS ix_ip_sessions_timestamp ON ip_sessions(timestamp)",
    "CREATE INDEX IF NOT EXISTS ix_messages_timestamp ON messages(timestamp)",
    "CREATE INDEX IF NOT EXISTS ix_profiles_status ON profiles(status, id)",
)


_RHYTHM_POOL_INDEX = (
    "CREATE INDEX IF NOT EXISTS ix_profiles_rhythm_pool "
    "ON profiles(channel_id, status, device_type, created_at)"
)


_SAMPLE_WRITTEN_INDEX = (
    "CREATE INDEX IF NOT EXISTS ix_profiles_sample_written "
    "ON profiles(channel_id, held_at, created_at)"
)


_TYPING_PATTERN_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_typing_patterns_chat "
    "ON typing_patterns(channel_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_typing_patterns_created_at ON typing_patterns(created_at)",
    "CREATE INDEX IF NOT EXISTS ix_typing_patterns_account "
    "ON typing_patterns(channel_id, telegram_user_id)",
)


_DEVICE_PROFILE_INDEXES = tuple(
    f"CREATE INDEX IF NOT EXISTS ix_{table}_device_profile_hash ON {table}(device_profile_hash)"
    for table in ("profiles", "ip_sessions", "bans")
)


async def _create_cleanup_indexes(conn) -> None:
    from sqlalchemy import text

    for statement in (
        *_CLEANUP_INDEXES,
        _RHYTHM_POOL_INDEX,
        _SAMPLE_WRITTEN_INDEX,
        *_TYPING_PATTERN_INDEXES,
        *_DEVICE_PROFILE_INDEXES,
    ):
        await conn.execute(text(statement))
