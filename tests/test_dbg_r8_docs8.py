"""Round 8: the runbook, the privacy and terms pages, the smoke script and stale links."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import VerificationToken
from singulr.services.tokens import create_token

REPO = Path(__file__).resolve().parents[1]


# --- walk-operator:1 and :5: the runbook agrees with the compose files -----------


def _services(compose_file: str) -> set[str]:
    text = (REPO / compose_file).read_text(encoding="utf-8")
    block = re.split(r"^services:\s*$", text, maxsplit=1, flags=re.MULTILINE)[1]
    block = re.split(r"^\S", block, maxsplit=1, flags=re.MULTILINE)[0]
    return set(re.findall(r"^  ([\w-]+):\s*$", block, flags=re.MULTILINE))


def _service_commands(doc: str):
    """(command, compose files, service) for each command in a doc that names a service."""
    text = (REPO / doc).read_text(encoding="utf-8")
    for rest in re.findall(r"docker compose ([^`\n]*)", text):
        words = rest.split()
        files = []
        while words and words[0] in ("-f", "--env-file"):
            if words[0] == "-f":
                files.append(words[1])
            words = words[2:]
        if not words or words[0] not in ("logs", "exec", "up", "restart", "stop", "run"):
            continue
        named = [w for w in words[1:] if not w.startswith("-")]
        if named and re.fullmatch(r"[\w-]+", named[0]):
            yield rest, files or ["docker-compose.yml"], named[0]


@pytest.mark.parametrize("doc", ["docs/DEPLOY.md", "docs/PHASE_A_CLOUD_HOST.md"])
def test_service_names_in_doc_commands_exist_in_the_compose_files(doc: str) -> None:
    commands = list(_service_commands(doc))
    assert commands, "no command with a service name was found"
    missing = [
        f"docker compose {command}"
        for command, files, service in commands
        if not any(service in _services(f) for f in files)
    ]
    assert not missing, f"no such service in the files the command reads: {missing}"


def test_runbook_names_the_address_the_app_is_published_on() -> None:
    prod = (REPO / "docker-compose.prod.yml").read_text(encoding="utf-8")
    address = re.search(r'"([\d.]+:\d+):\d+"', prod).group(1)
    text = (REPO / "docs" / "DEPLOY.md").read_text(encoding="utf-8")
    [step] = [line for line in text.splitlines() if line.startswith("15. ")]
    assert address in step, step
    assert "0.0.0.0" not in step, step


# --- walk-operator:2: privacy and terms on a phone -------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/privacy", "/terms"])
async def test_legal_pages_are_laid_out_for_a_phone(
    api_client: httpx.AsyncClient, path: str
) -> None:
    html = (await api_client.get(path)).text
    assert '<meta name="viewport" content="width=device-width, initial-scale=1.0"' in html
    assert '<link rel="stylesheet" href="/static/verify.css' in html
    assert '<main class="card">' in html


# --- walk-operator:3: the smoke script and an unhealthy app ----------------------

POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")


def _smoke(health: dict, code: int = 200) -> subprocess.CompletedProcess[str]:
    """Run the smoke script against a stand-in app on a free port."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            is_health = self.path == "/health"
            body = json.dumps(health) if is_health else '<script src="verify.js">'
            self.send_response(code if is_health else 200)
            self.send_header("X-Request-ID", "r1")
            # Without a text type PowerShell hands the script bytes instead of the body.
            self.send_header("Content-Type", "application/json" if is_health else "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {k: v for k, v in os.environ.items() if k.upper() != "ADMIN_API_KEY"}
    # A PowerShell 7 parent hands Windows PowerShell module paths it cannot load.
    env.pop("PSModulePath", None)
    try:
        return subprocess.run(
            [
                POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(REPO / "scripts" / "smoke-deploy.ps1"),
                "-TimeoutSeconds", "0", "-BaseUrl", f"http://127.0.0.1:{server.server_address[1]}",
            ],
            env=env, capture_output=True, text=True, timeout=60,
        )
    finally:
        server.shutdown()
        server.server_close()


def _health(**changes) -> dict:
    return {
        "status": "ok", "db_ok": True, "bot_configured": True, "bot_running": True,
        "chain_enabled": False, "chain_available": False, **changes,
    }


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell is not installed")
def test_smoke_passes_a_healthy_app() -> None:
    run = _smoke(_health())
    assert run.returncode == 0, run.stdout + run.stderr
    assert "ALL SMOKE CHECKS PASSED" in run.stdout


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell is not installed")
@pytest.mark.parametrize(
    "changes, code",
    [({}, 200), ({"bot_running": False}, 503)],
)
def test_smoke_fails_a_degraded_app_and_says_what_was_reported(changes, code) -> None:
    run = _smoke(_health(status="degraded", **changes), code)
    output = run.stdout + run.stderr
    assert run.returncode != 0, output
    assert "ALL SMOKE CHECKS PASSED" not in output
    # PowerShell wraps long error lines, so compare without the line breaks.
    flat = re.sub(r"\s+", "", output)
    assert "degraded" in flat, output
    for name, value in changes.items():
        assert f'"{name}":{json.dumps(value)}' in flat, output


# --- walk-joiner:2: no Open button that cannot work ------------------------------


async def _dead_link(
    client: httpx.AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    used: bool,
    status: str | None,
    username: str | None = None,
) -> dict:
    """The refusal for a used or expired link; status None means Telegram cannot say."""
    bot = SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(username=username)),
        get_chat_member=AsyncMock(
            return_value=SimpleNamespace(status=status),
            side_effect=None if status else RuntimeError("no answer"),
        ),
    )
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: SimpleNamespace(bot=bot))
    token = await create_token(session, telegram_user_id=7, channel_id=-1004328894858)
    row = await session.get(VerificationToken, token)
    if used:
        row.used = True
    else:
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()
    response = await client.post("/api/verify/precheck", json={"token": token, "visitor_id": "v"})
    assert response.status_code == 410, response.text
    return response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("used", [True, False])
@pytest.mark.parametrize("status", ["left", "kicked", None])
async def test_no_open_button_for_a_private_chat_the_person_is_not_in(
    api_client, db_session, monkeypatch, used: bool, status: str | None
) -> None:
    detail = await _dead_link(api_client, db_session, monkeypatch, used=used, status=status)
    assert "channel_url" not in detail, detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, username, url",
    [
        ("member", None, "https://t.me/c/4328894858"),
        ("left", "harbor", "https://t.me/harbor"),
    ],
)
async def test_open_button_stays_where_it_works(
    api_client, db_session, monkeypatch, status: str, username: str | None, url: str
) -> None:
    detail = await _dead_link(
        api_client, db_session, monkeypatch, used=True, status=status, username=username
    )
    assert detail["channel_url"] == url


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell not installed")
def test_smoke_rejects_startup_grace():
    assert _smoke(_health(bot_running=False)).returncode != 0
