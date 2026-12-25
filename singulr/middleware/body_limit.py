"""Refuse oversize API requests before the app reads them."""

from __future__ import annotations

from singulr.services.keystroke_validation import MAX_SUBMIT_BODY_BYTES

# About four times the largest body the page sends for the full sentence.
MAX_VERIFY_BODY_BYTES = MAX_SUBMIT_BODY_BYTES
# Admin routes too: the app reads a body before it checks the key.
_PATH_PREFIX = "/api/"
_REFUSAL = b'{"detail":"payload_too_large"}'


def _declared_length(scope) -> int:
    """The Content-Length header, or 0 when it is absent or unreadable."""
    for name, value in scope["headers"]:
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return 0
    return 0


async def _refuse(send) -> None:
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(_REFUSAL)).encode()),
    ]
    await send({"type": "http.response.start", "status": 413, "headers": headers})
    await send({"type": "http.response.body", "body": _REFUSAL})


class VerifyBodyLimitMiddleware:
    """Answer 413 over the cap, with or without a Content-Length."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(_PATH_PREFIX):
            await self.app(scope, receive, send)
            return
        if _declared_length(scope) > MAX_VERIFY_BODY_BYTES:
            await _refuse(send)
            return
        # A chunked body declares no length, so it is counted while it arrives.
        messages = []
        size = 0
        more = True
        while more:
            message = await receive()
            messages.append(message)
            size += len(message.get("body", b""))
            if size > MAX_VERIFY_BODY_BYTES:
                await _refuse(send)
                return
            more = message["type"] == "http.request" and message.get("more_body", False)

        async def replay():
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)
