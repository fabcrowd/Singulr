"""Application configuration from environment variables."""

import os
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


VERIFICATION_SENTENCE = (
    "Welcome to Singulr! I confirm that I am joining as myself, with 1 account only. "
    "I agree to the rules and will keep this account secure."
)


# SINGULR_ENV_FILE names the env file; set but empty means none.
ENV_FILE = os.environ.get("SINGULR_ENV_FILE", ".env") or None


class Settings(BaseSettings):
    """Runtime settings loaded from `.env`."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE, env_file_encoding="utf-8", extra="ignore"
    )

    bot_token: str = ""
    channel_id: int = 0
    log_channel_id: int = 0
    public_base_url: str = "http://localhost:8000"
    # Empty means api.telegram.org. Form: http://host:port/bot (the token is appended).
    telegram_api_base_url: str = ""

    fingerprint_public_key: str = ""
    fingerprint_secret_key: str = ""

    database_url: str = "sqlite+aiosqlite:///./singulr.db"
    # Longest wait of a page request for a database connection before it is told to retry.
    verify_busy_after_seconds: float = 20.0

    chain_rpc: str = "https://rpc.telcoin.network"
    chain_id: int = 2017
    chain_explorer: str = "https://telscan.io"
    contract_address: str = ""
    wallet_private_key: str = ""

    token_expiry_minutes: int = 10
    # Shortest time on the server's clock between the first precheck and the submit.
    min_verify_elapsed_ms: int = 3000
    watcher_interval_minutes: int = 60
    keystroke_similarity_threshold: float = 0.85
    stylometry_similarity_threshold: float = 0.80
    ban_evasion_auto_deny_threshold: float = 0.92
    local_similarity_flag_threshold: float = 0.85
    evasion_pending_threshold: int = 70
    evasion_flag_threshold: int = 40
    default_security_preset: str = "balanced"
    default_network_registry_mode: str = "read_write"
    # Cross-channel attempt intelligence: how far back caught attempts count,
    # and how many (across >=2 channels) auto-escalate to a ban_evasion ban.
    attempt_intel_window_days: int = 30
    attempt_escalation_threshold: int = 3
    ban_decay_months: int = 6
    social_profile_provider: str = "none"
    mock_social_hard_user_ids: str = ""
    mock_social_soft_user_ids: str = ""
    default_social_profiling_enabled: bool = True
    default_social_api_fail_mode: str = "fail_open"
    default_social_pending_score_threshold: int = 40
    default_automation_flag_mode: str = "flag"
    default_ai_pending_score_threshold: int = 50
    social_blocklist_path: str = ""
    social_api_url: str = ""
    social_api_key: str = ""
    social_api_timeout_seconds: float = 1.5

    trusted_channel_ids: str = ""

    admin_api_key: str = ""
    admin_telegram_id: int = 0
    admin_ops_chat_id: int = 0
    log_json: bool = False
    log_level: str = "INFO"
    verify_rate_limit_per_minute: int = 30
    verify_precheck_per_token_per_minute: int = 10
    join_burst_window_seconds: int = 300
    join_burst_threshold: int = 10
    trusted_proxy_ips: str = ""

    @field_validator("*", mode="before")
    @classmethod
    def _blank_env_uses_default(cls, value: object, info) -> object:
        """Treat empty-string env values (e.g. `CHANNEL_ID=`) as unset."""
        if isinstance(value, str) and value.strip() == "":
            field = cls.model_fields[info.field_name]
            if field.annotation is not str:
                return field.default
        return value

    @field_validator("default_security_preset")
    @classmethod
    def _known_preset(cls, value: str) -> str:
        """An unknown name would be enforced as balanced, so it stops the start."""
        name = value.strip().lower() or "balanced"
        if name not in ("open", "balanced", "strict"):
            raise ValueError(f"DEFAULT_SECURITY_PRESET must be open, balanced or strict, not {value!r}")
        return name

    @field_validator(
        "default_social_api_fail_mode", "default_network_registry_mode", "default_automation_flag_mode"
    )
    @classmethod
    def _known_mode(cls, value: str, info) -> str:
        """The code compares these exactly, so any other spelling would act as the weakest mode."""
        allowed = {
            "default_social_api_fail_mode": ("fail_open", "fail_closed"),
            "default_network_registry_mode": ("off", "read", "read_write"),
            "default_automation_flag_mode": ("flag", "pending", "block"),
        }[info.field_name]
        name = value.strip().lower() or cls.model_fields[info.field_name].default
        if name not in allowed:
            raise ValueError(f"{info.field_name.upper()} must be one of {', '.join(allowed)}, not {value!r}")
        return name

    @field_validator("trusted_channel_ids")
    @classmethod
    def _trusted_ids_are_numbers(cls, value: str) -> str:
        """Refuse a bad list at start-up: it is otherwise first read in the middle of a decision."""
        try:
            [int(part) for part in value.split(",") if part.strip()]
        except ValueError:
            raise ValueError("TRUSTED_CHANNEL_IDS must be chat ids separated by commas") from None
        return value

    @property
    def chain_enabled(self) -> bool:
        """True when blockchain integration is configured."""
        return bool(self.contract_address and self.wallet_private_key)

    @property
    def bot_configured(self) -> bool:
        """True when Telegram bot token is set."""
        return bool(self.bot_token)

    @property
    def trusted_proxy_ip_list(self) -> list[str]:
        """Parsed TRUSTED_PROXY_IPS comma-separated list."""
        if not self.trusted_proxy_ips.strip():
            return []
        return [part.strip() for part in self.trusted_proxy_ips.split(",") if part.strip()]

    @property
    def trusted_channel_id_list(self) -> list[int]:
        """Parsed TRUSTED_CHANNEL_IDS comma-separated list."""
        if not self.trusted_channel_ids.strip():
            return []
        return [int(part.strip()) for part in self.trusted_channel_ids.split(",") if part.strip()]


@lru_cache
def get_settings() -> Settings:
    """Cached settings singleton."""
    return Settings()
