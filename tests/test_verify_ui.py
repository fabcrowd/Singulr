"""Static verify page copy tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from singulr.services.verify_session import compute_challenge_proof

REPO = Path(__file__).resolve().parents[1]


def test_verify_html_shows_account_restricted() -> None:
    """Blocked state uses generic restricted copy."""
    html = (REPO / "static" / "verify.html").read_text(encoding="utf-8")
    assert "Account restricted" in html
    assert "fraud prevention" not in html.lower()


def test_verify_html_has_pending_state() -> None:
    """Under-review state is distinct from restricted."""
    html = (REPO / "static" / "verify.html").read_text(encoding="utf-8")
    assert 'id="pending"' in html
    assert "Verification under review" in html


def test_verify_html_has_expired_state() -> None:
    """Stale links show expired instructions, not account restricted."""
    html = (REPO / "static" / "verify.html").read_text(encoding="utf-8")
    assert 'id="expired"' in html
    assert "Link expired" in html
    assert 'id="channel-link"' in html


def test_verify_js_routes_expired_link_response() -> None:
    """Client shows expired panel for 410 link_expired responses."""
    js = (REPO / "static" / "verify.js").read_text(encoding="utf-8")
    assert 'show("expired")' in js
    assert "showExpiredLink" in js
    assert "link_expired" in js


def test_verify_js_routes_pending_decision() -> None:
    """Client shows pending panel for pending/flag decisions."""
    js = (REPO / "static" / "verify.js").read_text(encoding="utf-8")
    assert 'show("pending")' in js
    assert "result.decision === \"pending\"" in js


def test_verify_js_persists_device_token() -> None:
    """Client stores a durable localStorage device token for ban-evasion."""
    js = (REPO / "static" / "verify.js").read_text(encoding="utf-8")
    assert "singulr_device_token" in js
    assert "getOrCreateDeviceToken" in js
    assert "device_token" in js


def test_verify_js_has_mobile_input_timing_fallback() -> None:
    """Virtual keyboards can submit input-event rhythm when key events are sparse."""
    js = (REPO / "static" / "verify.js").read_text(encoding="utf-8")
    assert 'addEventListener("input"' in js
    assert "input_timing" in js
    assert "capture_method" in js
    assert "MIN_KEY_EVENTS_FOR_RHYTHM" in js


def test_verify_js_sends_fingerprint_confidence() -> None:
    """FingerprintJS confidence accompanies the visitor id for server weighting."""
    js = (REPO / "static" / "verify.js").read_text(encoding="utf-8")
    assert "result.confidence?.score" in js
    assert "fingerprint_confidence: session.fingerprintConfidence" in js


def test_verify_js_has_hmac_fallback_for_insecure_context() -> None:
    """LAN HTTP verify must not rely solely on crypto.subtle."""
    js = (REPO / "static" / "verify.js").read_text(encoding="utf-8")
    assert "pureHmacSha256Hex" in js
    assert "canUseSubtleCrypto" in js
    assert "isSecureContext" in js
    assert "Could not submit verification" in js


def test_verify_html_cache_busts_script() -> None:
    """Verify page must bust browser cache for JS after LAN HTTP fixes."""
    html = (REPO / "static" / "verify.html").read_text(encoding="utf-8")
    assert "verify.js?v=" in html
    assert "Cache-Control" in html or 'http-equiv="Cache-Control"' in html


def test_pure_js_hmac_matches_python_challenge_proof() -> None:
    """JS fallback HMAC must match server verify_challenge_proof."""
    js_path = REPO / "static" / "verify.js"
    js = js_path.read_text(encoding="utf-8")
    start = js.index("function pureHmacSha256Hex")
    end = js.index("async function loadFingerprint")
    snippet = js[start:end]

    cases = [
        ("dev-secret-abc", "tok123", "visitor-xyz"),
        ("x" * 80, "long-token", "v1"),
        ("short", "t", "v"),
    ]
    for secret, token, visitor_id in cases:
        expected = compute_challenge_proof(secret, token=token, visitor_id=visitor_id)
        message = f"{token}:{visitor_id}"
        node_script = f"""
{snippet}
console.log(JSON.stringify(pureHmacSha256Hex({json.dumps(secret)}, {json.dumps(message)})));
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            check=True,
            capture_output=True,
            text=True,
            cwd=REPO,
        )
        actual = json.loads(proc.stdout.strip())
        assert actual == expected
