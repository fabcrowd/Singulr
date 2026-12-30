"""The tunnel deployment must be independent and retain the shared-host database."""

from pathlib import Path

from starlette.requests import Request

from singulr.services.client_ip import resolve_client_ip

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


def test_tunnel_is_private_and_reuses_the_existing_database():
    config = (DEPLOY / "docker-compose.tunnel.yml").read_text(encoding="utf-8")
    assert "name: singulr\n" in config
    assert "singulr_pg:/var/lib/postgresql/data" in config
    assert "ports:" not in config and "external:" not in config
    assert "EDGE_" not in config and "telcoinpoker" not in config.lower()
    assert config.count("mem_limit:") == 3
    tunnel = config.split("  tunnel:\n", 1)[1].split("\nnetworks:", 1)[0]
    assert "cloudflare/cloudflared" in tunnel and "tunnel.env" in tunnel
    assert "../.env" not in tunnel and "data:" not in tunnel
    assert "FORWARDED_ALLOW_IPS: \"\"" in config
    assert config.count("${TUNNEL_IP:-172.30.58.2}") == 2
    assert "ip_range: ${TUNNEL_POOL:-172.30.58.8/29}" in config


def test_tunnel_uses_last_forwarded_address_only_from_connector():
    connector = "172.30.58.2"
    for peer, expected in [(connector, "2001:db8::1"), ("172.30.58.3", "172.30.58.3")]:
        request = Request({"type": "http", "client": (peer, 1234),
                           "headers": [(b"x-forwarded-for", b"192.0.2.1, 2001:db8::1")]})
        assert resolve_client_ip(request, [connector]) == expected
