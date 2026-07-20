## HANDOFF_SUMMARY (2026-07-20 — Verify hardening + mobile evasion)

**Read this file first.** Then `handoff.md` §11, `tasks/lessons.md`, and `docs/PRODUCTION_READINESS.md`.

---

### Session summary (2026-07-19/20)

Shipped a large verify/evasion slice after LAN/mobile testing exposed critical bugs.

#### Verify + fingerprint (fixed)

- Continue button on phone over HTTP LAN (HMAC fallback, cache-bust, no-store).
- Stable fingerprint hash (ignore `request_id`); durable `localStorage` device token.
- Expired-link UX; multi-account same device → PENDING.

#### Scoring (new / fixed)

- Automation "1000%" display bug → `N/100` + per-signal breakdown; mobile discounts.
- **`evasion_score.py`** — combined circumstantial evidence (never auto-BLOCK alone).
- FingerprintJS confidence stored; low confidence → PENDING not BLOCK.
- Dual-device ban matching (mobile + desktop profiles per user).

#### Identity + ops

- Username/display snapshots on Profile, Ban, MessageLog; `IDENTITY_CHANGE` log event.
- Log chat can be group; @mention help via DM; `/reset` tenant wipe.
- **418 pytest** pass via `scripts/verify.ps1`.

#### Live test

Friend on phone → **APPROVE** (was false FLAG). Evasion rejoin paths **not** tested yet.

---

### Next actions

1. **Deploy** Oracle VM + DuckDNS + Caddy (`handoff.md` §10–11g).
2. Revert `PUBLIC_BASE_URL` from LAN IP to HTTPS before prod.
3. Ban-evasion E2E: ban → rejoin same device → second account on same Wi-Fi.
4. Stop local bot once cloud is live.

---

### Key files

| Area | Path |
|------|------|
| Decision engine | `singulr/services/matching.py` |
| Evasion score | `singulr/services/evasion_score.py` |
| Verify UI | `static/verify.js`, `static/verify.html` |
| Verify API | `singulr/api/verify.py` |
| Full handoff | `handoff.md` §11 |
