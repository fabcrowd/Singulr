"""Configuration mistakes that leave the app running but unfit for use."""

from __future__ import annotations

from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from singulr.config import Settings
from singulr.services.blockchain import invalid_chain_settings
from singulr.services.social_blocklist import load_blocklist
from singulr.services.social_profile import SocialProfileProviderError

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


def is_placeholder_admin_key(value: str) -> bool:
    """True for a well-known placeholder, which protects nothing."""
    key = value.strip().lower()
    return key in PLACEHOLDER_ADMIN_KEYS or (key.startswith("<") and key.endswith(">"))


def _file_stamp(path: str) -> tuple[int, int, int] | None:
    """What changes when the file is written, replaced or has its permissions changed."""
    try:
        status = Path(path).stat()
    except OSError:
        return None
    return status.st_mtime_ns, status.st_ctime_ns, status.st_size


# /health is open to anyone, so an unchanged file is not read and logged again for each call.
@lru_cache(maxsize=1)
def _blocklist_readable(path: str, stamp: tuple[int, int, int] | None) -> bool:
    try:
        load_blocklist(path)
    except SocialProfileProviderError:
        return False
    return True


def config_problems(settings: Settings) -> list[str]:
    """One plain line per problem, naming the variable and what to do."""
    problems: list[str] = []
    if settings.bot_configured and not _links_open(str(settings.public_base_url)):
        problems.append(
            "PUBLIC_BASE_URL must be the public https:// address of this app. Verification "
            "links will not open until it is."
        )
    key = str(settings.admin_api_key).strip().lower()
    if is_placeholder_admin_key(key):
        problems.append(
            "ADMIN_API_KEY is a well-known placeholder, so the operator API is off. "
            "Set a long random value and restart."
        )
    elif not key and settings.bot_configured:
        problems.append(
            "ADMIN_API_KEY is empty, so the operator API is off. Set a long random value "
            "and restart."
        )
    path = settings.social_blocklist_path
    if path.strip() and not _blocklist_readable(path, _file_stamp(path)):
        problems.append(
            f"SOCIAL_BLOCKLIST_PATH is set to {path} but the blocklist there "
            "cannot be read, so nobody is checked against it. In Docker the file must be in the data/ "
            "folder and the value data/<file name>."
        )
    for name, error in invalid_chain_settings(settings):
        problems.append(
            f"{name} is not valid ({error}), so the chain registry is unavailable. "
            "Correct it and restart."
        )
    return problems
