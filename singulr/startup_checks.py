"""Configuration mistakes that leave the app running but unfit for use."""

from __future__ import annotations

from ipaddress import ip_address
from urllib.parse import urlsplit

from singulr.config import Settings

# Compared in lower case. Anything written as <...> counts as a placeholder too.
PLACEHOLDER_ADMIN_KEYS = frozenset(
    {
        "admin", "change-me", "change_me", "changeme", "password", "placeholder",
        "replace-me", "replace_me", "secret", "test", "your-admin-key", "your_admin_key",
    }
)


def _links_open(url: str) -> bool:
    """True when a phone elsewhere could open a link built on this URL."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
    except ValueError:
        return False
    if parts.scheme != "https" or not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        address = ip_address(host)
    except ValueError:
        return True
    return not (address.is_loopback or address.is_unspecified)


def config_problems(settings: Settings) -> list[str]:
    """One plain line per problem, naming the variable and what to do."""
    problems: list[str] = []
    if settings.bot_configured and not _links_open(str(settings.public_base_url)):
        problems.append(
            "PUBLIC_BASE_URL must be the public https:// address of this app. Verification "
            "links will not open until it is."
        )
    key = str(settings.admin_api_key).strip().lower()
    if key in PLACEHOLDER_ADMIN_KEYS or (key.startswith("<") and key.endswith(">")):
        problems.append(
            "ADMIN_API_KEY is a well-known placeholder, so anyone can use the operator API. "
            "Set a long random value and restart."
        )
    elif not key and settings.bot_configured:
        problems.append(
            "ADMIN_API_KEY is empty, so the operator API is off. Set a long random value "
            "and restart."
        )
    return problems
