"""Process-wide logging: one line per record, and no secrets in it."""

from __future__ import annotations

import logging
import re

LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
# httpx logs every request URL at INFO, and Bot API URLs contain the bot token.
_URL_LOGGERS = ("httpx", "httpcore")
_BOT_TOKEN = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")
_LINK_TOKEN = re.compile(r"([?&]token=)[^&\s\"']+")
_REDACTED = "[redacted]"


class _RedactingFormatter(logging.Formatter):
    """Joins tracebacks into one line and removes bot and verification-link tokens."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        super().__init__(LOG_FORMAT)
        self._secrets = secrets

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self._secrets:
            text = text.replace(secret, _REDACTED)
        text = _BOT_TOKEN.sub(_REDACTED, text)
        text = _LINK_TOKEN.sub(rf"\1{_REDACTED}", text)
        return " | ".join(text.splitlines())


def _scrub_access_record(record: logging.LogRecord) -> bool:
    """Drop the client address and the link token from a uvicorn access line."""
    # uvicorn.access args: client address, method, path, HTTP version, status.
    if isinstance(record.args, tuple) and len(record.args) == 5:
        _, method, path, version, status = record.args
        path = _LINK_TOKEN.sub(rf"\1{_REDACTED}", str(path))
        record.args = ("-", method, path, version, status)
    return True


def configure_logging(level: str, *, secrets: tuple[str, ...] = ()) -> None:
    """Send every logger's records to one handler. Safe to call again."""
    handler = logging.StreamHandler()
    handler._singulr = True
    handler.setFormatter(_RedactingFormatter(tuple(s for s in secrets if s)))
    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, "_singulr", False)]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(logging.getLevelNamesMapping().get(level.strip().upper(), logging.INFO))
    for name in _URL_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").addFilter(_scrub_access_record)
