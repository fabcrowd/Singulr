"""Cryptographic hashing helpers."""

import hashlib
import ipaddress
import json
from typing import Any


def sha256_hex(value: str) -> str:
    """Return SHA-256 hex digest of a string."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hash_fingerprint(visitor_id: str, request_id: str | None = None) -> str:
    """Normalize FingerprintJS visitor id to a stored device hash.

    ``request_id`` is accepted for call-site compatibility but intentionally
    ignored: FingerprintJS request IDs change every session, so mixing them
    into the hash would break ban-evasion and multi-account matching.
    """
    _ = request_id
    return f"0x{sha256_hex(visitor_id)}"


def hash_device_token(device_token: str) -> str:
    """Hash a first-party localStorage device token for durable rejoin detection."""
    return f"0x{sha256_hex(f'singulr-dt:{device_token.strip()}')}"


def _ip_identity(address: str) -> str:
    """The part of an address that stays with a connection.

    A device changes the lower half of its IPv6 address by itself, so IPv6 is the /64
    network. A string that is not an address is returned as it is.
    """
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 4:
        return address
    if parsed.ipv4_mapped:
        return str(parsed.ipv4_mapped)
    return str(ipaddress.IPv6Network((int(parsed) >> 64 << 64, 64)))


def hash_ip(ip_address: str) -> str:
    """Hash client IP for storage (never store raw IP)."""
    return f"0x{sha256_hex(_ip_identity(ip_address))}"


def legacy_ip_hash(ip_address: str) -> str | None:
    """The hash of the whole address, as older bans hold it; None when nothing differs."""
    if _ip_identity(ip_address) == ip_address:
        return None
    return f"0x{sha256_hex(ip_address)}"


_DEVICE_PROFILE_KEYS = (
    "screen_w",
    "screen_h",
    "pixel_ratio",
    "color_depth",
    "time_zone",
    "platform",
    "touch_points",
)


def hash_device_profile(profile: dict[str, Any] | None) -> str | None:
    """Hash of the values every browser on one machine reports alike.

    None when any of them is missing or empty: a partial profile would match too much.
    """
    if not profile:
        return None
    values: dict[str, Any] = {}
    for key in _DEVICE_PROFILE_KEYS:
        value = profile.get(key)
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            value = round(float(value), 2) if key == "pixel_ratio" else float(value)
        values[key] = value
    return hash_payload(values)


def hash_payload(payload: dict[str, Any]) -> str:
    """Stable hash of a JSON-serializable dict."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return f"0x{sha256_hex(canonical)}"
