"""Client IP resolution for rate limiting and verification hashing."""

from __future__ import annotations

from fastapi import Request


def resolve_client_ip(request: Request, trusted_proxy_ips: list[str] | None = None) -> str:
    """Return the client IP, honoring X-Forwarded-For only from trusted proxy peers."""
    peer = request.client.host if request.client else "0.0.0.0"
    trusted = set(trusted_proxy_ips or [])
    if peer not in trusted:
        return peer
    # A proxy that appends keeps what the visitor sent, in front: only the entries the
    # trusted proxies wrote themselves, at the right, can be believed.
    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    if not hops:
        return peer
    return next((hop for hop in reversed(hops) if hop not in trusted), hops[0])
