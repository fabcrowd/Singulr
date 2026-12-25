"""Regression tests for debug round 4, cluster "edge": body cap and staff-name check."""

from __future__ import annotations

import pytest

from singulr.services.social_profile import SocialProfileContext, TelegramNativeProvider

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


async def _score(
    *, display_name: str = "Alex", username: str = "plainperson", title: str = "Harbor"
):
    return await TelegramNativeProvider().analyze(
        SocialProfileContext(
            telegram_user_id=1,
            channel_id=42,
            username=username,
            display_name=display_name,
            channel_title=title,
        )
    )


@pytest.mark.parametrize(
    ("username", "title"),
    [
        ("harborsupport", "Harbor"),
        ("HARBORSUPPORT", "Harbor"),
        ("supportharbor", "Harbor"),
        ("harboradmin7", "Harbor"),
        ("tradersofficial", "Harbor Traders Circle"),
        ("harbortraderscirclemod", "Harbor Traders Circle"),
    ],
)
async def test_run_together_staff_username_is_held(username: str, title: str) -> None:
    result = await _score(username=username, title=title)

    assert result.risk_score == 50
    assert "display_name_brand_overlap" in result.soft_signals


@pytest.mark.parametrize(
    "hidden",
    [
        "\u034f",
        "\ufe0f",
        "\ufe00",
        "\U000e0100",
        "\u180b",
        "\u115f",
        "\u1160",
        "\u3164",
        "\uffa0",
        "\u17b4",
    ],
    ids=lambda char: f"u{ord(char):04x}",
)
async def test_invisible_character_does_not_hide_a_staff_name(hidden: str) -> None:
    for name in (f"Harbor Sup{hidden}port", f"Harbor{hidden}Support"):
        result = await _score(display_name=name)

        assert result.risk_score == 50, name
        assert "display_name_brand_overlap" in result.soft_signals


@pytest.mark.parametrize(
    "name",
    [
        "harbormodel",
        "harbormodi",
        "harborsupporta",
        "harboradminov",
        "myharborsupport",
        "harborraymond",
        "modharbors",
        "Harbor Supporter",
        "Harbor\ufe0f Fan \u2764\ufe0f",
    ],
)
async def test_longer_ordinary_word_still_passes(name: str) -> None:
    result = await _score(display_name=name, username=name if name.isalpha() else "plainperson")

    assert result.risk_score == 0
    assert result.soft_signals == []
