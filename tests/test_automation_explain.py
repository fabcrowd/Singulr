"""Automation-score explainability: per-signal breakdown, sane display, mobile discounts."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from unittest.mock import AsyncMock, MagicMock

from singulr.services.automation_score import (
    compute_automation_score,
    compute_automation_signals,
)
from singulr.services.channel_policy import EffectivePolicy
from singulr.services.matching import Decision, check_known_bad
from singulr.services.telegram_actions import _humanize_risk_factor, format_elevated_risk_body

_POLICY = EffectivePolicy(
    channel_id=42,
    security_preset="balanced",
    ban_evasion_auto_deny_threshold=0.92,
    local_similarity_flag_threshold=0.85,
    network_registry_mode="read",
    share_bans_to_network=False,
    network_auto_reject_categories=["scam_fraud", "raid_coordination"],
    instant_ban_categories=["impersonation", "bot_abuse"],
    social_profiling_enabled=False,
    social_api_fail_mode="fail_open",
    social_pending_score_threshold=40,
    social_external_api_enabled=False,
    admin_ops_chat_id=None,
    automation_flag_mode="flag",
    ai_pending_score_threshold=50,
)


def _chain_mock() -> MagicMock:
    chain = MagicMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"score": 0, "active_bans": 0})
    chain.get_ban_history = AsyncMock(return_value=[])
    return chain


class TestSignalBreakdown:
    """compute_automation_signals names every contributing signal with its points."""

    def test_desktop_weak_signals_are_named(self) -> None:
        """Zero plugins and single language each surface as a named signal on desktop."""
        signals = compute_automation_signals(
            {"plugins_count": 0, "languages_count": 1, "device_type": "desktop"},
            [],
        )
        assert ("zero_plugins", 15) in signals
        assert ("single_language", 10) in signals

    def test_score_equals_sum_of_signals(self) -> None:
        """Total score always matches the sum of the named signal points."""
        env = {"webdriver": True, "plugins_count": 0, "device_type": "desktop"}
        signals = compute_automation_signals(env, ["too_fast_verify"])
        assert compute_automation_score(env, ["too_fast_verify"]) == sum(
            points for _, points in signals
        )

    def test_mobile_discounts_phone_normal_signals(self) -> None:
        """Zero plugins and one language are normal on phones and must not score."""
        signals = compute_automation_signals(
            {"plugins_count": 0, "languages_count": 1, "device_type": "mobile"},
            [],
        )
        assert signals == []
        assert (
            compute_automation_score(
                {"plugins_count": 0, "languages_count": 1, "device_type": "mobile"},
                [],
            )
            == 0
        )

    def test_mobile_still_scores_hard_signals(self) -> None:
        """WebDriver and headless UA score regardless of device type."""
        signals = compute_automation_signals(
            {"webdriver": True, "headless_ua": True, "device_type": "mobile"},
            [],
        )
        assert ("webdriver", 30) in signals
        assert ("headless_ua", 25) in signals


class TestAdminDisplay:
    """Admin log lines explain the score instead of printing a bogus percent."""

    def test_score_renders_out_of_100_not_percent(self) -> None:
        """A score of 10 must read 10/100, never 1000%."""
        line = _humanize_risk_factor("automation_score:10")
        assert line is not None
        assert "10/100" in line
        assert "1000%" not in line

    def test_score_includes_severity_tier(self) -> None:
        """Scores carry a low/moderate/high qualifier for admins."""
        assert "low" in _humanize_risk_factor("automation_score:10")
        assert "moderate" in _humanize_risk_factor("automation_score:30")
        assert "high" in _humanize_risk_factor("automation_score:60")

    def test_signal_factors_render_readable_lines(self) -> None:
        """automation_signal factors turn into plain-English lines with points."""
        line = _humanize_risk_factor("automation_signal:single_language:+10")
        assert line is not None
        assert "language" in line.lower()
        assert "+10" in line

    def test_elevated_risk_body_lists_signal_breakdown(self) -> None:
        """The full log body shows the score and every contributing signal."""
        body = format_elevated_risk_body(
            user_id=777,
            reason="Elevated risk - review recommended",
            risk_factors=[
                "automation_signal:zero_plugins:+15",
                "automation_signal:single_language:+10",
                "automation_score:25",
            ],
        )
        assert "25/100" in body
        assert "+15" in body
        assert "+10" in body
        assert "1000%" not in body and "2500%" not in body


class TestMatchingIntegration:
    """check_known_bad emits the breakdown factors and respects mobile discounts."""

    @pytest.mark.asyncio
    async def test_desktop_weak_signals_emit_breakdown_factors(
        self, db_session: AsyncSession
    ) -> None:
        """Desktop zero-plugins env produces named automation_signal factors."""
        result = await check_known_bad(
            db_session,
            _chain_mock(),
            telegram_user_id=9101,
            fingerprint_hash="0x" + "1a" * 32,
            ip_hash=None,
            env_flags={
                "plugins_count": 0,
                "languages_count": 1,
                "device_type": "desktop",
            },
            policy=_POLICY,
        )
        assert "automation_signal:zero_plugins:+15" in result.risk_factors
        assert "automation_signal:single_language:+10" in result.risk_factors
        assert "automation_score:25" in result.risk_factors

    @pytest.mark.asyncio
    async def test_normal_phone_is_not_flagged(self, db_session: AsyncSession) -> None:
        """A clean phone with zero plugins and one language approves cleanly."""
        result = await check_known_bad(
            db_session,
            _chain_mock(),
            telegram_user_id=9102,
            fingerprint_hash="0x" + "2b" * 32,
            ip_hash=None,
            env_flags={
                "plugins_count": 0,
                "languages_count": 1,
                "device_type": "mobile",
            },
            policy=_POLICY,
        )
        assert result.decision == Decision.APPROVE
        assert not any(f.startswith("automation") for f in result.risk_factors)
