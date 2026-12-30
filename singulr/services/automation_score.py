"""Composite automation scoring for verify matching."""

from __future__ import annotations

from dataclasses import dataclass

from singulr.services.channel_policy import EffectivePolicy

WEBDRIVER_SCORE = 30
HEADLESS_UA_SCORE = 25
ZERO_PLUGINS_SCORE = 15
LOW_LANGUAGES_SCORE = 10
OUTER_DIMS_ZERO_SCORE = 20
SOFTWARE_RENDERER_SCORE = 15
SYNTHETIC_KEYSTROKE_SCORE = 20
TOO_FAST_VERIFY_SCORE = 15

_SOFTWARE_RENDERERS = ("swiftshader", "llvmpipe", "virtualbox")

# Signs that a script drives the browser or the typing (R9a, R9c). Every other
# signal is weak and never changes an outcome (R9b).
HARD_AUTOMATION_SIGNALS = frozenset(
    {"webdriver", "headless_ua", "synthetic_keystroke", "too_fast_verify"}
)


@dataclass(frozen=True)
class AutomationOutcome:
    """Resolved automation policy action."""

    action: str
    reason: str


def compute_automation_signals(
    env_flags: dict | None, factors: list[str]
) -> list[tuple[str, int]]:
    """Return named automation signals with their point weights.

    Zero plugins and a single configured language are normal on phones
    (mobile browsers report no plugins; most phones ship one language),
    so those two signals only score on desktop devices.
    """
    signals: list[tuple[str, int]] = []
    if env_flags:
        is_mobile = env_flags.get("device_type") == "mobile"
        if env_flags.get("webdriver"):
            signals.append(("webdriver", WEBDRIVER_SCORE))
        if env_flags.get("headless_ua"):
            signals.append(("headless_ua", HEADLESS_UA_SCORE))
        if not is_mobile:
            plugins = env_flags.get("plugins_count")
            if plugins is not None and int(plugins) == 0:
                signals.append(("zero_plugins", ZERO_PLUGINS_SCORE))
            languages = env_flags.get("languages_count")
            if languages is not None and int(languages) <= 1:
                signals.append(("single_language", LOW_LANGUAGES_SCORE))
        if env_flags.get("outer_dims_zero"):
            signals.append(("outer_dims_zero", OUTER_DIMS_ZERO_SCORE))
        renderer = str(env_flags.get("webgl_renderer") or "").lower()
        if renderer and any(token in renderer for token in _SOFTWARE_RENDERERS):
            signals.append(("software_renderer", SOFTWARE_RENDERER_SCORE))
    if "synthetic_keystroke" in factors:
        signals.append(("synthetic_keystroke", SYNTHETIC_KEYSTROKE_SCORE))
    if "too_fast_verify" in factors:
        signals.append(("too_fast_verify", TOO_FAST_VERIFY_SCORE))
    return signals


def compute_automation_score(env_flags: dict | None, factors: list[str]) -> int:
    """Sum weighted automation signals from env flags and keystroke risk labels."""
    return sum(points for _, points in compute_automation_signals(env_flags, factors))


def resolve_automation_outcome(
    signals: list[tuple[str, int]],
    *,
    policy: EffectivePolicy,
) -> AutomationOutcome | None:
    """Name the outcome of hard signs: "block" under strict or block mode, else "pending".

    The join is held for an admin either way (``check_known_bad``): no sign here is an
    earlier ban.
    """
    if not any(name in HARD_AUTOMATION_SIGNALS for name, _ in signals):
        return None
    if policy.security_preset == "strict" or policy.automation_flag_mode == "block":
        return AutomationOutcome("block", "Automation signals detected")
    return AutomationOutcome("pending", "Automation review required")
