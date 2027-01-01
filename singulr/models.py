"""ORM models for profiles, bans, tokens, and messages."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from singulr.db import Base
from singulr.domain.ban_taxonomy import BanCategory, BanSeverity


class VerificationToken(Base):
    """One-time token tying a Telegram user to a verification session."""

    __tablename__ = "tokens"

    token: Mapped[str] = mapped_column(String(64), primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    join_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    join_display_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    join_language_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    join_has_profile_photo: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    join_channel_title: Mapped[str | None] = mapped_column(String(256), nullable=True)
    social_profile_cache: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    social_analyzed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    verify_challenge_secret: Mapped[str | None] = mapped_column(String(128), nullable=True)
    bound_visitor_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Server time of the first precheck; NULL on links issued before it was recorded.
    first_precheck_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class Identity(Base):
    """Internal person-level cluster linking accounts/devices via hard evidence.

    Never exposed to users, clients, or the chain — deployment-internal only.
    """

    __tablename__ = "identities"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class IdentityMergeLog(Base):
    """Audit trail for identity merges so false merges can be unwound."""

    __tablename__ = "identity_merge_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    from_identity: Mapped[str] = mapped_column(String(36), index=True)
    into_identity: Mapped[str] = mapped_column(String(36), index=True)
    evidence: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Profile(Base):
    """One person on one device type in one chat."""

    __tablename__ = "profiles"
    __table_args__ = (
        UniqueConstraint(
            "telegram_user_id", "device_type", "channel_id", name="uq_profiles_user_device_chat"
        ),
        # The rhythm pool: the newest members of one chat on one device type.
        Index("ix_profiles_rhythm_pool", "channel_id", "status", "device_type", "created_at"),
        # R9d: the latest written samples of one chat, held ones and never-held ones.
        Index("ix_profiles_sample_written", "channel_id", "held_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    # The chat this record is about; NULL on rows predating channel scoping
    # (they belong to the primary tenant).
    channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Internal person cluster; NULL until first resolution/backfill.
    identity_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    fingerprint_hash: Mapped[str] = mapped_column(String(66), index=True)
    device_token_hash: Mapped[str | None] = mapped_column(String(66), nullable=True, index=True)
    keystroke_profile: Mapped[dict[str, Any]] = mapped_column(JSON().with_variant(JSONB, "postgresql"))
    device_type: Mapped[str] = mapped_column(String(16))
    ip_hash: Mapped[str | None] = mapped_column(String(66), nullable=True, index=True)
    # Values every browser on one machine reports alike; NULL when any was hidden.
    device_profile_hash: Mapped[str | None] = mapped_column(String(66), nullable=True, index=True)
    fingerprint_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    username_snapshot: Mapped[str | None] = mapped_column(String(64), nullable=True)
    display_name_snapshot: Mapped[str | None] = mapped_column(String(256), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="approved")
    # When the person was last held here; NULL rows count from created_at.
    held_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When an admin really received word that this person waits; empty until then.
    announced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WaitingPerson(Base):
    """A person who waits for an admin and has no profile: no link, or asked too late."""

    __tablename__ = "waiting_people"
    __table_args__ = (
        UniqueConstraint("telegram_user_id", "channel_id", name="uq_waiting_people_user_chat"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, index=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(16))
    retry_evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # As shown when the person was recorded.
    name: Mapped[str] = mapped_column(String(256), default="")
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    announced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Ban(Base):
    """Local ban registry mirrored to chain when configured."""

    __tablename__ = "bans"
    # Each community holds its own record for a fingerprint and account: identical
    # phones share a fingerprint, and each banned account keeps its own evidence.
    __table_args__ = (
        Index(
            "uq_bans_fingerprint_channel_user",
            "fingerprint_hash",
            "channel_id",
            "telegram_user_id",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int | None] = mapped_column(BigInteger, index=True, nullable=True)
    # Origin channel of the ban; NULL on rows predating channel scoping.
    channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Whether this ban participates in cross-channel intel (snapshot of the
    # channel's sharing setting at ban time). Legacy rows default to shared.
    shared: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    fingerprint_hash: Mapped[str] = mapped_column(String(66), index=True)
    device_token_hash: Mapped[str | None] = mapped_column(String(66), nullable=True, index=True)
    stylometry_hash: Mapped[str | None] = mapped_column(String(66), nullable=True, index=True)
    ip_hash: Mapped[str | None] = mapped_column(String(66), nullable=True, index=True)
    device_profile_hash: Mapped[str | None] = mapped_column(String(66), nullable=True, index=True)
    username_snapshot: Mapped[str | None] = mapped_column(String(64), nullable=True)
    display_name_snapshot: Mapped[str | None] = mapped_column(String(256), nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(
        String(32), default=BanCategory.OTHER.value, server_default=BanCategory.OTHER.value
    )
    severity: Mapped[str] = mapped_column(
        String(16), default=BanSeverity.MEDIUM.value, server_default=BanSeverity.MEDIUM.value
    )
    banned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    chain_tx: Mapped[str | None] = mapped_column(String(80), nullable=True)
    chain_ban_index: Mapped[int] = mapped_column(Integer, default=0)
    # The chat id the registry record was written under, when an upgrade has since
    # changed `channel_id`; NULL means the same as `channel_id`.
    chain_channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Set while this ban was lifted here but the overturn has not gone out to the chain.
    chain_overturn_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    overturned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def record_channel_id(self) -> int | None:
        """The chat id the registry knows this ban's record by."""
        return self.channel_id if self.chain_channel_id is None else self.chain_channel_id


class ChatFormerId(Base):
    """An id a chat had before a group upgrade. Registry records may still stand under it."""

    __tablename__ = "chat_former_ids"

    former_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    # The chat's present id.
    channel_id: Mapped[int] = mapped_column(BigInteger, index=True)


class BanDeviceToken(Base):
    """A further browser token the banned account presented after its ban."""

    __tablename__ = "ban_device_tokens"
    __table_args__ = (
        UniqueConstraint("ban_id", "device_token_hash", name="uq_ban_device_tokens_ban_token"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ban_id: Mapped[int] = mapped_column(Integer, index=True)
    device_token_hash: Mapped[str] = mapped_column(String(66), index=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AppealRecord(Base):
    """Pending or resolved reinstatement appeal."""

    __tablename__ = "appeals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    ban_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    fingerprint_hash: Mapped[str | None] = mapped_column(String(66), nullable=True, index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AppealClearance(Base):
    """Another account's ban that an approved appeal was about, for the appellant in one chat.

    While the row stands, that ban gives a note for this account instead of a refusal.
    """

    __tablename__ = "appeal_clearances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    channel_id: Mapped[int] = mapped_column(BigInteger)
    ban_id: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StylometryProfile(Base):
    """Writing-style fingerprint built from channel messages."""

    __tablename__ = "stylometry"

    telegram_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    feature_vector: Mapped[dict[str, Any]] = mapped_column(JSON().with_variant(JSONB, "postgresql"))
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class MessageLog(Base):
    """Raw message feature snapshots for stylometry updates."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    username_snapshot: Mapped[str | None] = mapped_column(String(64), nullable=True)
    display_name_snapshot: Mapped[str | None] = mapped_column(String(256), nullable=True)
    message_features: Mapped[dict[str, Any]] = mapped_column(JSON().with_variant(JSONB, "postgresql"))
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class IPSession(Base):
    """IP hash sessions for pattern detection."""

    __tablename__ = "ip_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ip_hash: Mapped[str] = mapped_column(String(66), index=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    channel_id: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(32))
    # Device fingerprint of the attempt; NULL on rows predating attempt intel.
    fingerprint_hash: Mapped[str | None] = mapped_column(String(66), nullable=True, index=True)
    device_profile_hash: Mapped[str | None] = mapped_column(String(66), nullable=True, index=True)
    # Whether this attempt feeds cross-channel intel (channel sharing snapshot).
    shared: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TypingPattern(Base):
    """The timing of one submitted sample, read for 7 days by the copy check (R9d).

    Two lists of gaps with the speed taken out (``services.copy_match``); no keys.
    """

    __tablename__ = "typing_patterns"
    __table_args__ = (
        # The copy check reads the newest patterns of one chat.
        Index("ix_typing_patterns_chat", "channel_id", "created_at"),
        # The daily clean-up reads the oldest ones.
        Index("ix_typing_patterns_created_at", "created_at"),
        # Each attempt drops the account's patterns between its first and its newest.
        Index("ix_typing_patterns_account", "channel_id", "telegram_user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    down_gaps: Mapped[bytes] = mapped_column(LargeBinary, default=b"")
    client_gaps: Mapped[bytes] = mapped_column(LargeBinary, default=b"")
    # Taken from an older stored sample that had been thinned to 64 positions.
    sampled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class ChatRole(Base):
    """Chat role assignment from the invite-onboarding flow ('pending' until an admin picks)."""

    __tablename__ = "chat_roles"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    role: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    title: Mapped[str] = mapped_column(String(256), default="")
    chat_type: Mapped[str] = mapped_column(String(32), default="")
    assigned_by: Mapped[int] = mapped_column(BigInteger, default=0)
    attached_channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChannelSecuritySettings(Base):
    """Per-channel security policy configured via /security wizard or admin API."""

    __tablename__ = "channel_security_settings"

    channel_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    security_preset: Mapped[str] = mapped_column(String(16), default="balanced")
    ban_evasion_auto_deny_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    local_similarity_flag_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    network_registry_mode: Mapped[str] = mapped_column(String(16), default="read")
    share_bans_to_network: Mapped[bool] = mapped_column(Boolean, default=False)
    network_auto_reject_categories: Mapped[list[str] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    instant_ban_categories: Mapped[list[str] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    social_profiling_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    social_api_fail_mode: Mapped[str] = mapped_column(
        String(16), default="fail_open", server_default="fail_open"
    )
    social_pending_score_threshold: Mapped[int | None] = mapped_column(Integer, nullable=True)
    social_external_api_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0"
    )
    admin_ops_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    wizard_completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    wizard_version: Mapped[int] = mapped_column(Integer, default=1)
    automation_flag_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ai_pending_score_threshold: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ActionLog(Base):
    """One thing the bot, an admin or the operator did about a person, kept for the operator."""

    __tablename__ = "action_log"
    __table_args__ = (
        Index("ix_action_log_chat_at", "channel_id", "at"),
        # The daily clean-up reads the oldest ones.
        Index("ix_action_log_at", "at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # NULL when the action is not about one chat.
    channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # As the chat was titled when the row was written.
    chat_title: Mapped[str | None] = mapped_column(String(256), nullable=True)
    action: Mapped[str] = mapped_column(String(32))
    # bot, admin, operator or member.
    actor_kind: Mapped[str] = mapped_column(String(16), default="bot", server_default="bot")
    actor_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    actor_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    subject_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    subject_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")


class JoinInbox(Base):
    """A pending Telegram delivery or a short-lived deduplication marker."""

    __tablename__ = "join_inbox"
    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payload: Mapped[str | None] = mapped_column(Text)
    finished: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
