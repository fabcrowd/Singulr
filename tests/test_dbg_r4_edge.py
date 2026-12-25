"""Regression tests for debug round 4, cluster "edge": body cap."""

from __future__ import annotations

import pytest


CHUNK = b"x" * 8192
CHUNKS = 512  # 4 MiB, far over the cap


async def _post_without_key(path: str, declared: bool) -> tuple[list[int], int]:
    """Drive the real app over ASGI; returns the statuses sent and the body chunks it read."""
    from singulr.main import app

    headers = [(b"host", b"test"), (b"content-type", b"application/json")]
    if declared:
        headers.append((b"content-length", str(len(CHUNK) * CHUNKS).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    read = 0
    statuses: list[int] = []

    async def receive():
        nonlocal read
        if read >= CHUNKS:
            return {"type": "http.disconnect"}
        read += 1
        return {"type": "http.request", "body": CHUNK, "more_body": read < CHUNKS}

    async def send(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    await app(scope, receive, send)
    return statuses, read


@pytest.mark.parametrize("declared", [False, True], ids=["chunked", "content_length"])
@pytest.mark.parametrize(
    "path",
    ["/api/admin/unban", "/api/admin/reverify", "/api/admin/appeals", "/api/internal/ban"],
)
async def test_keyless_oversize_body_is_refused_unbuffered(
    api_client, path: str, declared: bool
) -> None:
    statuses, read = await _post_without_key(path, declared)

    assert statuses == [413]
    # A declared length is refused unread; a chunked body stops just past 65,536 bytes.
    assert read == (0 if declared else 9)
