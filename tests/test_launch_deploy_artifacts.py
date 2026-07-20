"""Structural checks for deploy artifacts added for launch readiness."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_env_example_documents_admin_telegram_and_trusted_proxy() -> None:
    """Production env template includes ADMIN_TELEGRAM_ID and TRUSTED_PROXY_IPS."""
    text = (REPO / ".env.example").read_text(encoding="utf-8")
    assert "ADMIN_TELEGRAM_ID=" in text
    assert "TRUSTED_PROXY_IPS=" in text
    assert "CHAIN_AUTHORIZED_SIGNER" not in text


def test_caddyfile_example_exists() -> None:
    """HTTPS reverse-proxy template is present for operators."""
    path = REPO / "deploy" / "Caddyfile.example"
    assert path.is_file()
    text = path.read_text(encoding="utf-8").lower()
    assert "reverse_proxy" in text
    assert "x-forwarded-for" in text


def test_smoke_deploy_script_exists() -> None:
    """Post-deploy smoke script documents health and verify checks."""
    path = REPO / "scripts" / "smoke-deploy.ps1"
    assert path.is_file()
    text = path.read_text(encoding="utf-8").lower()
    assert "/health" in text
    assert "/verify" in text
    assert "x-request-id" in text


def test_deploy_doc_mentions_caddy_smoke_and_admin_telegram() -> None:
    """DEPLOY.md covers Caddy, smoke script, and ADMIN_TELEGRAM_ID."""
    text = (REPO / "docs" / "DEPLOY.md").read_text(encoding="utf-8").lower()
    assert "caddyfile" in text
    assert "smoke-deploy" in text
    assert "admin_telegram_id" in text
    assert "trusted_proxy_ips" in text
    assert "log group or channel" in text or "log chat" in text


def test_compose_prod_restarts_and_hides_postgres_port() -> None:
    """Prod overlay restarts app/db and resets Postgres host publish."""
    text = (REPO / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "restart: unless-stopped" in text
    assert "ports: !reset []" in text or "ports: !reset[]" in text
    assert "127.0.0.1:8000:8000" in text
