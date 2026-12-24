"""Process-wide logging: one line per record, and no secrets in it."""

from __future__ import annotations

import logging
import re

LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
# httpx logs every request URL at INFO, and Bot API URLs contain the bot token. The
# others print SQL values or whole updates at DEBUG.
_QUIET_LOGGERS = ("httpx", "httpcore", "aiosqlite", "sqlalchemy.engine", "telegram")
_BOT_TOKEN = re.compile(r"\d{6,}(?::|%3[Aa])[A-Za-z0-9_-]{30,}")
# Also as it appears inside another URL, percent-encoded.
_LINK_TOKEN = re.compile(r"((?:[?&]|%3[Ff]|%26)token(?:=|%3[Dd]))(?:(?!%26)[^&\s\"'])+")
# SQLAlchemy's own line of bound values.
_SQL_PARAMETERS = re.compile(r"(\[parameters: )[^\r\n]*")
_REDACTED = "[redacted]"


class _RedactingFormatter(logging.Formatter):
    """Joins tracebacks into one line and removes bot and verification-link tokens.

    Wraps the formatter a handler already had, so its layout is kept.
    """

    def __init__(self, secrets: tuple[str, ...], inner: logging.Formatter | None = None) -> None:
        super().__init__(LOG_FORMAT)
        self._secrets = secrets
        self._inner = inner

    def format(self, record: logging.LogRecord) -> str:
        text = self._inner.format(record) if self._inner else super().format(record)
        for secret in self._secrets:
            text = text.replace(secret, _REDACTED)
        text = _BOT_TOKEN.sub(_REDACTED, text)
        text = _LINK_TOKEN.sub(rf"\1{_REDACTED}", text)
        text = _SQL_PARAMETERS.sub(rf"\1{_REDACTED}]", text)
        return " | ".join(text.splitlines())


_secrets: tuple[str, ...] = ()


def redact_all_handlers() -> None:
    """Put the redaction on every handler there is, uvicorn's and the access log's too."""
    loggers = [logging.getLogger(), *logging.Logger.manager.loggerDict.values()]
    for logger in loggers:
        for handler in getattr(logger, "handlers", ()):
            if not isinstance(handler.formatter, _RedactingFormatter):
                handler.setFormatter(_RedactingFormatter(_secrets, handler.formatter))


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
    global _secrets
    _secrets = tuple(s for s in secrets if s)
    handler = logging.StreamHandler()
    handler._singulr = True
    handler.setFormatter(_RedactingFormatter(_secrets))
    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, "_singulr", False)]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(logging.getLevelNamesMapping().get(level.strip().upper(), logging.INFO))
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(logging.WARNING, root.level))
    logging.getLogger("uvicorn.access").addFilter(_scrub_access_record)
    redact_all_handlers()
