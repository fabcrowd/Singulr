"""Shared API authentication helpers."""

from __future__ import annotations

import secrets

from fastapi import Header, HTTPException

from singulr.config import get_settings
from singulr.startup_checks import is_placeholder_admin_key


def require_admin_key(x_admin_key: str | None = Header(default=None)) -> None:
    """Reject requests without a valid admin API key."""
    expected = get_settings().admin_api_key
    if not expected.strip() or is_placeholder_admin_key(expected):
        raise HTTPException(
            status_code=503,
            detail="admin_api_disabled: set ADMIN_API_KEY to a long random value and restart",
        )
    # Bytes: compare_digest raises on text with non-ASCII characters. Header text was decoded as
    # latin-1, so encoding it back gives what the client sent.
    if not x_admin_key or not secrets.compare_digest(x_admin_key.encode("latin-1"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="unauthorized")
