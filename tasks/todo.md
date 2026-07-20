# Launch-ready gaps (2026-07-20)

Self-assigned per PRODUCTION_READINESS (all autopilot packs complete).

- [x] Bootstrap: verify.ps1 green (venv recreated; 430 pytest + ruff + 6 Hardhat)
- [x] P0: Deny & Ban persists Profile/IPSession device fingerprints + ban→rejoin tests
- [x] P0: BLOCK ops cards get risk_factors + human labels
- [x] Deploy: Caddyfile.example, .env.example sync, DEPLOY.md HTTPS, compose `!reset` + localhost bind, smoke-deploy.ps1
- [x] Admin UX: remove Singulr-test-main, setup checklist, ban Cancel (+ admin gate), DEPLOY log group/channel
- [x] Evasion tests: rejoin journeys + FLAG band score + IPSession deny path
- [x] HANDOFF_SUMMARY REPO_LEAD template + IT_GAP_AUDIT header + readiness notes (2026-07-20)
- [x] security-review + deep-bug-hunt + verify.ps1; fixes applied for HIGH/CRITICAL findings
- [x] Owner Phase A (agent deliverable): `docs/PHASE_A_CHECKLIST.md` — live Oracle/DuckDNS/walkthrough awaits owner

## Review

**Shipped:** Deny&Ban now blocks device rejoin (Profile or IPSession fingerprint); BLOCK cards explain signals; deploy copy-paste path (Caddy + smoke + env); admin UX polish; Phase A owner checklist.

**Security/bug-hunt follow-ups fixed this session:**
- Compose prod Postgres port: `ports: !reset []`
- App bind: `127.0.0.1:8000:8000`
- Deny without Profile: fingerprint from latest IPSession; persist before Telegram ban
- ban_cancel requires ops admin

**Verdict:** `REPO_LEAD_BLOCKED` — owner must complete `docs/PHASE_A_CHECKLIST.md` (Oracle + DuckDNS + Caddy + live walkthrough).

**Deferred:** P1-9 Redis limiter, P1-11 token race; device_token not on IPSession (PENDING deny blocks via fingerprint only).
