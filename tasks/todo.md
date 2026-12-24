# Deploy on the TelcoinPoker VPS (2026-12-24)

Owner request: deploy Singulr on the existing TelcoinPoker server "if possible and if needed".
Branch `shared-host-deploy`.

Findings that shape the plan:

- The VPS (Spaceship, 1 vCPU, 2 GB, Ubuntu 24.04) has about 900 MB of memory and 15 GB of disk free. Its ports 80 and 443 belong to the poker stack's Caddy container, whose config is tracked in the TelPoker repo.
- **Blocker in the bot:** an approved user is never admitted. `grant_access` only calls `restrict_chat_member`; nothing calls `approve_chat_join_request` (Telegram docs: a join request is completed only by that method, and `restrictChatMember` is for supergroups).

Slices:

- [x] A. Admit on approve: `grant_access` approves the pending join request unless the user is already in, then lifts the restriction outside broadcast channels; a Telegram error becomes an `ADMIT_FAILED` alert and "under review" on the verify page; `ban_member` declines a pending request. Check: new tests failed first, then `scripts/verify.ps1` passed (466 pytest, Ruff, 6 Hardhat).
- [x] B. Shared-host deploy files: `deploy/docker-compose.shared-host.yml` (no published ports, joins the host's proxy network, generated database password, memory caps), `.dockerignore`, `docs/DEPLOY_SHARED_HOST.md`, tests in `tests/test_launch_deploy_artifacts.py`. Check: `docker compose config --quiet` exit 0; the stack started locally on Postgres twice with a blank `BOT_TOKEN`, and `/health` reported `db_ok: true` directly and through a Caddy with the documented site block.
- [x] C. Cold review of A and B (three rounds: two rejections fixed, then accepted), pull request 1, CI green, merged as `717910a`. CI first failed on Ruff 0.17.8's larger default rule set; the rule set is now stated in `pyproject.toml`.
- [ ] D. TelPoker repo: a Caddy site block for Singulr behind an env value, as a pull request there. Rolled out with a poker host update, never by a hand edit on the host. Not started: it is outside this repo, and another session had uncommitted edits to the same compose file on 2026-12-24. Waits for the owner's word.
- [x] E. Staged on the VPS with a blank `BOT_TOKEN` (image built on the PC and loaded over SSH). `/opt/singulr`, both containers healthy, `/health` `db_ok: true` from inside and from the poker Caddy container, no new host port, poker `healthz` and `readyz` 200 before and after.
- [ ] F. Owner: a host name with a DNS A record to the VPS, the bot token on the host, the live walkthrough of `docs/PHASE_A_CHECKLIST.md` section 7.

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
