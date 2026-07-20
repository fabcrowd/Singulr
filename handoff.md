# Singulr — Handoff

**Date:** 2026-07-20 (§11 added — verify hardening + mobile evasion scoring session)
**Author:** Cursor agent sessions (Jul 4–5 chain/trust model; Jul 18 deploy review; Jul 19–20 verify/evasion work)
**Branch:** `master` — **uncommitted work in this session**; push after §11 lands
**Verify gate:** `powershell -File scripts\verify.ps1` → **418 pytest passed, ruff clean, 6 Hardhat contract tests passed** (re-verified 2026-07-19)
**Live process:** local uvicorn on port 8000 during LAN testing; **revert `PUBLIC_BASE_URL` to production HTTPS before cloud deploy**; stop local bot once Oracle VM is live

---

## 1. What this repo is

**Singulr** is a Telegram anti-ban-evasion bot. Purpose: when someone joins a protected channel, verify they're a real, unique human (not a return visit from a banned actor, not a bot/automation) before granting access — and if they get banned, make it hard for the same person to quietly rejoin under a new account.

Core loop:

1. User requests to join a protected channel → bot restricts them and DMs a one-time verification link (`/verify?token=...`).
2. User opens the link → browser page collects a device fingerprint (FingerprintJS) + keystroke rhythm while they type a fixed sentence → submits to `POST /api/verify/submit`.
3. Server (`singulr/services/matching.py::check_known_bad`) runs tiered checks: exact banned user-ID, exact banned fingerprint, on-chain ban registry lookup, IP velocity, keystroke/stylometry similarity to known-banned profiles, social profile signals, automation/bot detection, join-burst velocity.
4. Outcome is one of **approve / flag (hold) / pending (admin review) / block** — routed to the channel's admin ops chat and/or log channel with inline Approve/Ban buttons.
5. A periodic **watcher** job re-scans current channel members: compares their writing style (stylometry) against banned profiles, and cross-references their device fingerprints against the shared on-chain ban registry — catching people banned elsewhere who are already sitting in the channel.
6. Bans optionally propagate to a shared on-chain registry (`BanRegistry.sol`, Telcoin Adiri testnet, chain id 2017) so multiple independent channels can share ban intelligence without sharing PII (only fingerprint hashes go on-chain).

## 2. Architecture map

| Area | Path |
|---|---|
| FastAPI app entrypoint | `singulr/main.py` |
| Config (env vars) | `singulr/config.py` |
| DB models (SQLAlchemy async) | `singulr/models.py`, engine/session in `singulr/db.py` |
| Telegram bot handlers | `singulr/bot/handlers.py` |
| Multi-tenant onboarding (chat roles) | `singulr/bot/chat_setup.py` |
| `/security` policy wizard | `singulr/bot/security_wizard.py` |
| Admin ban inline-keyboard flow | `singulr/bot/ban_flow.py` |
| Verify API (fingerprint/keystroke submit) | `singulr/api/verify.py` |
| Decision engine (tiered risk checks) | `singulr/services/matching.py` |
| Ban persistence (local + chain) | `singulr/services/bans.py` |
| On-chain client | `singulr/services/blockchain.py` |
| Solidity contract | `contracts/BanRegistry.sol` (Hardhat project) |
| Watcher (re-scan current members) | `singulr/services/watcher.py` |
| Admin messaging / alert formatting | `singulr/services/telegram_actions.py` |
| Channel-scoped security policy | `singulr/services/channel_policy.py` |
| Stylometry / keystroke scoring | `singulr/services/stylometry.py`, `keystroke.py`, `keystroke_validation.py` |
| Social profile signals | `singulr/services/social_profile.py`, `social_blocklist.py`, `social_external.py` |
| Orchestrator / autopilot CLI | `orchestrator/` (`python -m orchestrator autopilot ...`) |
| Combined evasion evidence score | `singulr/services/evasion_score.py` |
| Automation signal breakdown | `singulr/services/automation_score.py` |
| Tenant reset (`/reset`) | `singulr/bot/tenant_reset.py` |
| Test suite | `tests/` (418 tests) |
| Verify gate script | `scripts/verify.ps1` (compileall → pytest → ruff → hardhat compile/test) |

**Agent workflow docs** (repo-specific, not product code): `AGENTS.md`, `CLAUDE.md`, `docs/AGENT_RUNTIME.md`, `docs/PRODUCTION_READINESS.md`, `docs/autopilot/*`, `.cursor/skills/senior-singulr-dev/SKILL.md`. These define how autonomous coding sessions ("autopilot", "repo lead / it", overnight loops) operate on this repo — read them if you're an agent picking this up, otherwise ignore.

## 3. What changed in this session (picking up from Claude Code)

Claude Code had been running a "senior dev" session and hit its usage limit mid-task. I read its terminal transcript, verified the repo state (`git status` clean, 297 tests passing at handoff point), and continued its two open threads to completion.

### 3a. Chain registry write path (commit `f5be923`)

Claude's own audit (visible in the terminal transcript before it ran out of quota) had found: the on-chain ban registry's **write path was entirely stubbed** — `record_ban`, `register_fingerprint`, `overturn_ban` in `singulr/services/blockchain.py` built contract calls but never signed or broadcast them. Every deployment would have read an empty registry.

Fixed, TDD-first (13 new tests, `tests/test_blockchain.py`, `tests/test_watcher.py`, `tests/test_chain_mapping.py`):

- `ChainClient` now signs and broadcasts real transactions via `eth_account` (`WALLET_PRIVATE_KEY`), targeting Telcoin **Adiri testnet** (chain id 2017 — already the config default, `rpc.telcoin.network`). Writes are **best-effort**: a chain outage logs a warning and returns `None` rather than blocking a local ban. Reads still **fail closed** (pause for review) on outage.
- `register_fingerprint` checks the on-chain `fingerprints` mapping first, since the contract reverts on re-registration.
- Added `singulr/domain/chain_mapping.py::channel_id_to_chain()` — Telegram channel IDs are negative and the contract's `channelId` is `uint64`; mapped via `abs()` with a bounds check. **Documented as permanent registry data** — do not change this encoding once a contract holds real records.
- All `web3.py` calls (sync HTTP under the hood) now run via `asyncio.to_thread` so they don't block the bot's event loop.
- The **watcher** (`singulr/services/watcher.py`) now cross-references every current channel member's fingerprint against the on-chain registry each cycle (`_network_ban_matches`), not just at join time. A hit surfaces as a `network_ban_match` `WATCHER_MATCH` alert. This closes the gap where someone banned in a *different* channel, already sitting in *this* one, was never checked.

### 3b. Security hardening sweep (commit `ed967ee`)

Ran a `security-review` subagent against the branch, verified every finding against the code myself, fixed four issues (TDD, all guarded by new/updated tests):

| ID | Severity | Issue | Fix |
|---|---|---|---|
| F1 | High | Approve/Ban inline buttons on risk alerts authorized and acted against the **global** `settings.channel_id`, not the channel the alert was actually for. In multi-tenant setups this could grant a flagged user into the *wrong* channel, and non-primary admins couldn't action their own flagged users. | Encoded `channel_id` into `approve_{channel}_{user}` / `ban_{channel}_{user}` callback data (mirrors the existing `permit_`/`deny_` pattern); threaded the channel through the multi-step ban flow via a new `PENDING_BAN_CHANNEL_KEY`. |
| F2 | Med/High | On-chain ban **overturns always targeted history index 0** because `chain_ban_index` was never populated on write. Overturning one minor appeal could erase a fingerprint's first (possibly severe) ban record on-chain, dropping its reputation score and letting a still-banned actor pass network checks in *other* channels. | `record_ban` now reads `banHistoryLength` before writing and returns `(tx_hash, ban_index)`; `bans.py` persists the real index into `Ban.chain_ban_index`. |
| F3 | Medium | A second tenant (channel owner) who registered a channel but hadn't attached their own ops/log chat **inherited the first installer's global ops/log chat** via env fallback — leaking another community's user IDs, fingerprints, and ban history. | Added `_is_secondary_tenant_channel()` guard in `telegram_actions.py`: a registered non-primary channel resolves ops/log **only** from its own attachment, never the global env/policy fallback. |
| F4 | Low | With no channel configured yet, `_is_watched_chat()` returned `True`, so the bot profiled (stylometry) every group/channel it happened to be sitting in. | Changed to fail closed (`return False` when nothing is configured). |

**Known residual gap (documented, not fixed):** `WATCHER_MATCH` alerts still can't be attributed to a specific tenant channel, because `Profile` rows aren't channel-scoped in the schema. Their Approve/Ban buttons and log routing fall back to the primary channel. Low impact until multiple tenants share one watcher process; would need a schema change (`Profile` → channel association) to fully close. Logged in `docs/autopilot/network-trust-registry/network-trust-registry-notes.md`.

### 3c. Earlier in the session (Claude Code, before hitting its limit)

Also shipped and committed before the handoff (commit `7fb9f81`, not modified further by me): **multi-tenant onboarding** — any channel owner can now install the bot without env-var setup. Each protected channel is its own tenant (`ChatRole` table); admin-alerts groups and log channels attach to a specific channel via inline-button flow (`singulr/bot/chat_setup.py`); `/start` and `/security` offer a channel picker when multiple channels are registered; env vars remain the single-tenant fallback for the first-configured deployment.

## 4. Test / quality state

```
316 passed, 2 warnings   (pytest)
ruff check                All checks passed
hardhat compile/test      5 passing (BanRegistry.sol)
```

Run the full gate: `powershell -File scripts\verify.ps1`

Test count trajectory this session: 297 (Claude Code handoff point) → 309 (chain write path) → 316 (hardening sweep).

## 5. Commits made this session

```
ed967ee fix: close multi-tenant and chain circumvention gaps found in security sweep
f5be923 feat: chain registry goes live — signed writes, watcher network sweep
```

Both are on top of Claude Code's `7fb9f81` (multi-tenant onboarding) and `224644d` (invite-to-setup onboarding). **None of these 6 commits ahead of `origin/master` have been pushed** — push is a human/explicit-request action per repo convention.

## 6. What's NOT done / open threads

1. **Live Telegram walkthrough was never completed.** Claude Code asked the owner to test the multi-tenant flow manually (add bot to an admin group → tap "Admin alerts group" → add to a log channel → tap "Log channel" → confirm the "Setup complete" message and `/security` wizard). The bot server has been running throughout (`/health` shows `db_ok: true, bot_configured: true`) but no one confirmed the manual flow worked end-to-end.
2. **Chain integration is coded but not deployed.** `chain_enabled: false` in `/health` — `.env` has no `CONTRACT_ADDRESS` or `WALLET_PRIVATE_KEY`. To go live:
   - Get a wallet funded with testnet TEL from the Telcoin Adiri faucet.
   - Deploy `contracts/BanRegistry.sol` via `scripts/deploy.js` (Hardhat, already configured for chain 2017).
   - Set `CONTRACT_ADDRESS` and `WALLET_PRIVATE_KEY` in `.env`.
   - If the deploying wallet differs from the bot's operating wallet, call `setRegistrar()` on the contract to allowlist the bot's wallet — writes are `onlyRegistrar`.
   - Restart the bot process (the currently-running one predates all of today's code).
3. **Profile→channel association** (the F1/F3 residual gap above) — needed for the watcher's `WATCHER_MATCH` alerts to be fully multi-tenant-correct. Not urgent; single-tenant and even most multi-tenant deployments are unaffected in practice since most communities run one channel.
4. **Production readiness checklist** (`docs/PRODUCTION_READINESS.md`) has not been formally re-run end-to-end this session — I did a security-review + deep-bug-hunt-style pass focused specifically on ban-evasion circumvention (per explicit request), not the full 8-item mandatory checklist (deploy doc accuracy, full ops-path walkthrough, etc.). Worth a full pass before calling this `SINGULR_PRODUCTION_READY`.

## 7. How to pick this back up

```powershell
cd "C:\repos\Telegram bot"
powershell -File scripts\verify.ps1                  # confirm still green
python -m orchestrator autopilot status               # check active task pack
```

Read in order: this file → `docs/autopilot/network-trust-registry/network-trust-registry-notes.md` (has the detailed "Lead decision" and "Security hardening" entries for everything in §3 above, plus prior history) → `docs/PRODUCTION_READINESS.md` → `tasks/HANDOFF_SUMMARY.md` (older, pre-dates this session's work, kept for history).

If continuing as an autonomous agent session: `.cursor/skills/senior-singulr-dev/SKILL.md` defines the operating mode (own the product, TDD, verify-before-done, don't stop mid-backlog).

---

## 8. Session 2026-07-05 (Claude Code) — open threads closed / owner actions

Work done this session (commits `07c50d5`, `95457dd`, `94151a6`; gate green — 324 pytest + ruff + 5 Hardhat):

- **§6.3 closed:** `Profile.channel_id` shipped — WATCHER_MATCH alerts now route to the correct tenant's ops/log chat with channel-encoded Approve/Ban buttons. Legacy profiles backfill on their next re-verification.
- **DEPLOY.md refreshed:** multi-tenant onboarding is now the documented primary path; new "On-chain ban registry" section covers the full deploy procedure (readiness checklist #8 passes again).
- **IT_GAP_AUDIT reconciled:** all rows verified against the suite; P2-10 (verify-page Referer token leak) and P2-9 fixed. Still open: P1-9 (shared rate limiter for multi-worker) and P1-11 (create_token count race) — both scoped, non-blocking.
- **Bot server restarted on current code.** The process from the old session was already gone; a fresh one is running (`uvicorn singulr.main:app`, port 8000), `/health` → `db_ok: true, bot_configured: true, chain_enabled: false`.

### Owner checklist (everything left needs you)

1. **Live multi-tenant walkthrough** (§6.1) — bot is now running current code:
   - Add the bot to a test channel as admin → answer the role prompt with "Protected channel".
   - Add it to an admin group → "Admin alerts group"; add to a log channel → "Log channel"; confirm the "Setup complete" status message.
   - `/security` in DM → walk the wizard; join with a test account → verify → confirm the alert lands in *that channel's* ops chat.
2. **Chain deployment** (§6.2) — follow the new "On-chain ban registry" section in `docs/DEPLOY.md` steps 25–30: faucet-fund a dedicated registrar wallet, `npx hardhat run scripts/deploy.js --network adiri`, set `CONTRACT_ADDRESS` + `WALLET_PRIVATE_KEY` in `.env`, restart, check `chain_enabled: true`.
3. **Set `ADMIN_TELEGRAM_ID` in `.env`** — until then the `/reverify` bot command stays disabled (API path works via `ADMIN_API_KEY`).
4. **Push decision** — master is now **9 commits ahead of `origin/master`** on this machine only. Say the word and they go up; until then there is no off-machine backup of this work. *(Resolved later in the session — see §9; everything is pushed.)*

---

## 9. Session 2026-07-05 (Claude Code, part 2) — Trust Model v2 shipped

**State at end of session:** all work **pushed to `origin/master` (`ee4b8a7`)**, working tree clean, gate green (**366 pytest + ruff + 6 Hardhat tests**). Local bot server running the latest code on port 8000 (`db_ok: true, bot_configured: true, chain_enabled: false`). Agent runtime switched to `claude-code`.

### 9a. Product decisions locked with the owner

- **Distribution model:** one central deployment (operator = owner), any channel admin installs by adding the bot — same UX as commercial Telegram AI bots. Hosting decision: **Oracle Cloud Always Free ARM VM + DuckDNS subdomain + Caddy for HTTPS** (bot polls, so compute must be always-on; sleep-on-idle free tiers don't work).
- **Master identity profiles** are deployment-wide (all channels share one profile store) — this is the product's engine, non-negotiable, disclosed in TOS.
- **Bans are per-channel judgments; sharing is per-channel, DEFAULT ON**, opt-out via `/security`. Opt-out stops **contribution only** — opted-out channels still consume shared intel.
- **The chain is the canonical shared ban ledger**; local DB is the operational store. Attempts never go on-chain; only adjudicated bans do.
- **Chain reads now FAIL OPEN** (owner reversal of the earlier fail-closed design): an outage lets a clean user through, but the APPROVED ops message carries an explicit "on-chain registry unreachable" warning. The hourly watcher sweep re-checks members once the chain recovers.
- **FingerprintJS:** open-source version needs no signup and is already wired; Fingerprint Pro is an optional accuracy upgrade (set `FINGERPRINT_PUBLIC_KEY`; leave the secret key empty — the server-side path isn't built).

### 9b. What shipped (one commit per phase)

| Commit | Phase |
|---|---|
| `07c50d5` | Profile→channel scoping (closed §6.3 — WATCHER_MATCH alerts route to the right tenant) |
| `95457dd` | DEPLOY.md rewritten (multi-tenant onboarding primary; chain-deploy section added) |
| `94151a6` | IT_GAP_AUDIT reconciled; verify-page Referer token leak fixed (page-wide no-referrer) |
| `1648d04` | Production readiness review 2026-07-05 → REPO_LEAD_BLOCKED on owner inputs |
| `1feb31f` | Chain reads fail open + admin warning (owner decision) |
| `7b7c06d` | v2 P1: channel-scoped bans (`Ban.channel_id`+`shared`), sharing defaults ON everywhere |
| `139436c` | v2 P2: `ban_evasion` category — contract enum (pre-deployment, ordinals shifted OTHER 8→9), taxonomy, auto-ban mapping |
| `bdcdfe8` | v2 P3: origin story — `ChainClient.get_ban_history`, `network_ban:{cat}:{sev}` factors, humanized cards |
| `b090a49` | v2 P4: attempt intel — `IPSession.fingerprint_hash`+`shared`, `prior_blocks:N` factor, 3 catches across ≥2 channels → auto ban_evasion BLOCK |
| `6e6670e` | v2 P5: hourly chain reconciliation job (re-pushes shared bans missing `chain_tx`, cap 20/run) |
| `f914543` | v2 P6: **identity clustering** — `Identity`/`IdentityMergeLog` tables, hard links (shared fingerprint/account), merges audited+reversible, `record_ban` bans the whole identity, "Linked accounts" on View Profile card. Identity IDs never leave the deployment. |
| `f5aa993` | v2 P7: TOS — `/terms` page + `docs/TERMS.md`, consent checkbox links it, install prompt discloses shared intel |

Detailed rationale per phase: Lead-decision entries in `docs/autopilot/network-trust-registry/network-trust-registry-notes.md`.

### 9c. Owner runbook — everything left is a human action

1. **Telegram (do first, free):** BotFather `/revoke` (fresh token) + `/setprivacy` Disable + description/about/pic; get own numeric ID from @userinfobot (→ `ADMIN_TELEGRAM_ID`); create channel + admin group + log channel; channel invite link must use **"Request admin approval"**.
2. **Hosting:** Oracle Always Free signup → Ampere A1 Ubuntu VM (open ports 80/443) → DuckDNS subdomain → agent can take over from SSH access onward.
3. **Server:** Docker + clone repo + `.env` (`BOT_TOKEN`, `PUBLIC_BASE_URL`, `ADMIN_API_KEY`, `ADMIN_TELEGRAM_ID`, `LOG_JSON=true`, `TRUSTED_PROXY_IPS`; leave channel IDs empty) + Caddy reverse proxy → compose up → `/health`.
4. **Chain (optional at launch, DEPLOY.md §25–30):** two wallets (deployer + throwaway registrar), faucet TEL, `npx hardhat run scripts/deploy.js --network adiri`, `setRegistrar(botWallet, true)`, set `CONTRACT_ADDRESS`/`WALLET_PRIVATE_KEY`.
5. **Live walkthrough (the last readiness blocker):** add bot to all three chats answering role prompts → `/security` wizard → verify with a second account → ban it → confirm same-device retry is blocked.
6. **Before inviting strangers:** legal review of `static/terms.html` (it's a template); nightly `pg_dump` backup off-VM.

### 9d. Known deferred / backlog

- Soft-link identity merges (keystroke/stylometry-suggested, admin-confirmed) — architecture ready, not built.
- Overturn reconciliation (chain overturns that failed to broadcast are not retried).
- P1-9 shared rate limiter (needed only for multi-worker deploys); P1-11 token-count race (over-issue only).
- Fingerprint Pro server-side validation (`FINGERPRINT_SECRET_KEY` unused).
- Contract ordinals freeze at first deployment — any further enum changes must happen **before** `scripts/deploy.js` is run for real, or be strictly appended after.

---

## 10. Session 2026-07-18 (Cursor) — deploy readiness review

**Question:** Are we ready to begin deploying? **Answer: yes — start infrastructure deploy now; do not call it production-ready until the owner checklist below is done.**

### 10a. What this session did

- Re-read `handoff.md` §8–9, `docs/PRODUCTION_READINESS.md`, `docs/DEPLOY.md`, and the 2026-07-05 production readiness review in `network-trust-registry-notes.md`.
- Cross-checked the last Claude Code conversation ([multi-tenant + chain + trust model v2 transcript](3ad975cd-5382-4a3e-8603-84a1f344cb41)): owner locked distribution model (one central deployment), Oracle Always Free + DuckDNS + Caddy, chain as canonical shared ledger, sharing default ON with `/security` opt-out, chain reads **fail open** with admin warning (reversal of earlier fail-closed design).
- Re-ran `scripts\verify.ps1` on current `master` @ `f290c6b`: **ALL CHECKS PASSED** (363 pytest, ruff, 6 Hardhat).
- Confirmed git: clean, synced with `origin/master`; no unpushed work.
- No product code changes this session — review only.

### 10b. Production checklist (2026-07-18 refresh)

| # | Gate | Status | Notes |
|---|---|---|---|
| 1 | Green suite | **PASS** | 363 pytest + ruff + 6 Hardhat (2026-07-18) |
| 2 | PRD shipped | **PASS** | `network-trust-registry` 14/14 |
| 3 | Improvement backlog | **PASS** | `overnight-improve` 7/7 |
| 4 | Core flows (code) | **PASS** | Trust model v2 adds channel-scoped bans, identity clustering, attempt intel, origin-story cards — all test-guarded |
| 4b | Core flows (live) | **BLOCKED — you** | Live Telegram walkthrough never confirmed (see §9c step 5) |
| 5 | Ops path | **PASS** | Permit/Deny, tenant-scoped approve/ban buttons, denial DMs |
| 6 | Security pass | **PASS** | F1–F4 (2026-07-04) + Profile→channel + Referer leak fix; no open critical findings |
| 7 | Correctness pass | **PASS** | Trust model v2 phases TDD'd; reconciliation job shipped |
| 8 | Deploy path | **PASS** | `docs/DEPLOY.md` matches shipped reality |

**Verdict:** still **`REPO_LEAD_BLOCKED`** for *production launch*, but **`READY TO BEGIN DEPLOY`** for staging — all engineering gates pass; remaining blockers are owner/ops actions, not code.

### 10c. Recommended deploy sequence (start here)

**Phase A — staging (no chain required, do first)**

1. **Telegram:** BotFather `/revoke` + fresh token → `.env`; `/setprivacy` Disable; set description/about; get your numeric ID → `ADMIN_TELEGRAM_ID`; create test channel (invite link with **Request admin approval**), admin group, log channel.
2. **Hosting:** Oracle Always Free ARM VM (Ubuntu) + DuckDNS subdomain + open 80/443; SSH in.
3. **Server:** clone repo, copy `.env` (`BOT_TOKEN`, `PUBLIC_BASE_URL=https://your.duckdns.org`, `ADMIN_API_KEY`, `ADMIN_TELEGRAM_ID`, `LOG_JSON=true`, `DATABASE_URL` via compose prod); Caddy reverse proxy → `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d`.
4. **Health:** `curl https://your.duckdns.org/health` → `db_ok: true`, `bot_configured: true`, `chain_enabled: false` (expected).
5. **Onboarding walkthrough:** add bot to channel/group/log channel → answer role prompts → `/security` → join with test account → verify → confirm alert in *your* ops chat → ban → retry same device → confirm block. **This is the last code-confidence gate.**

**Phase B — chain (optional at launch, do before relying on cross-channel intel)**

Follow `docs/DEPLOY.md` §25–30. **Deploy the contract only once** — `ban_evasion` enum shifted ordinals; no redeploy after real records exist without a migration plan. Two wallets (deployer + throwaway registrar), faucet TEL, `npx hardhat run scripts/deploy.js --network adiri`, `setRegistrar`, set `CONTRACT_ADDRESS` + `WALLET_PRIVATE_KEY`, restart → `chain_enabled: true`.

**Phase C — before inviting strangers**

- Legal review of `static/terms.html` / `docs/TERMS.md` (template, not lawyer-reviewed).
- Nightly `pg_dump` off-VM.
- Rotate `BOT_TOKEN` if it was ever used in dev chats.

### 10d. What NOT to wait on

- Chain deployment — local-only mode is fully functional; sharing defaults ON locally even without chain (chain adds cross-deployment intel).
- Fingerprint Pro — open-source FingerprintJS works without signup.
- P1-9 / P1-11 — only matter at multi-worker scale.

### 10e. Next session should pick up at

1. Owner completes Phase A steps 1–5 (or reports blockers).
2. If walkthrough passes → Phase B chain deploy (if desired) → Phase C legal/backup.
3. After live confirmation → update production readiness review to **`SINGULR_PRODUCTION_READY`** (or document residual risks).

---

## 11. Session 2026-07-19/20 (Cursor) — verify hardening, mobile evasion, identity audit

**Focus:** Fix broken LAN/mobile verify flow, strengthen ban-evasion detection for fake/second-number rejoins (mobile-first), improve admin explainability, retain identity after account deletion, prepare for cloud deploy.

### 11a. Verify page + fingerprint stability (critical bugs fixed)

| Issue | Fix | Guard |
|---|---|---|
| Continue button greyed out on phone over LAN HTTP | Pure-JS HMAC fallback when `crypto.subtle` unavailable; cache-bust `verify.js?v=20260719d`; `Cache-Control: no-store` on `/verify`; submit UI feedback | `tests/test_verify_ui.py`, `tasks/lessons.md` |
| Stale link showed "Account restricted" | Dedicated expired-link UI + structured API 410 with channel URL | `tests/test_api_verify.py`, `tests/test_verify_ui.py` |
| `request_id` made device hash unstable → weak multi-account defense | `hash_fingerprint` ignores `request_id`; auto-BLOCK stores real device fingerprint on ban | `tests/test_fingerprint_stability.py`, `tests/test_hashing.py` |
| Auto-ban used `hash(telegram_user_id)` when no Profile existed | `record_ban` receives submit-time `fingerprint_hash` + `device_token_hash` | `tests/test_fingerprint_stability.py` |
| Second account on same approved device could APPROVE | `multi_account_fingerprint` → PENDING | `tests/test_fingerprint_stability.py` |

**New durable client ID:** `localStorage` device token (`singulr_device_token`) hashed server-side; blocks rejoin after ban even when visitor_id changes. Lost only if user clears site data.

### 11b. Automation scoring explainability

| Issue | Fix |
|---|---|
| Admin card showed "Bot/automation: 1000%" | Score is 0–100; formatter was treating it as 0–1 fraction |
| Normal phones falsely flagged | Skip `zero_plugins` / `single_language` signals when `device_type == mobile` |
| No breakdown in admin cards | Emit `automation_signal:<name>:+<pts>` factors; human labels in `telegram_actions.py` |

Regression suite: `tests/test_automation_explain.py`.

### 11c. Mobile-first ban-evasion scoring (new)

**Threat:** same person rejoins with a fake/second phone number on mobile (primary use case).

| Feature | Implementation |
|---|---|
| Mobile keyboard timing | `input` event fallback when keydown data sparse; `capture_method: key_events \| input_timing` |
| FingerprintJS confidence | Stored on Profile; low confidence (<0.70) → PENDING not auto-BLOCK on fingerprint match |
| Dual-device matching | Ban keystroke checks walk all Profiles on banned identity (mobile + desktop rows) |
| Combined evasion score | `singulr/services/evasion_score.py` — IP ban match + moderate rhythm + velocity + prior blocks + no username/photo; ≥70 PENDING, ≥40 FLAG; never auto-BLOCK alone |
| Account newness | `join_has_profile_photo` captured at join; **no** user-id magnitude age heuristic (unreliable via Bot API) |

New tests: `tests/test_evasion_score.py`, `tests/test_matching.py` (combined evidence + dual-device).

**Live test (2026-07-19):** Friend on phone over Wi-Fi → clean **APPROVE** (was false FLAG before fix). Fingerprint confidence 0.30 stored; 167 keystrokes, human-like rhythm. Evasion paths not yet exercised (no bans in DB).

### 11d. Identity retention + username change audit

| Feature | Where |
|---|---|
| `username_snapshot` / `display_name_snapshot` on Profile, Ban, MessageLog | Survives Telegram "Deleted Account" in admin cards |
| `IDENTITY_CHANGE` log event | Username/display name change detected on next watched-chat message |
| Ban history shows retained names | `singulr/services/ban_history.py` |
| Watcher match includes banned identity labels | `singulr/services/watcher.py`, `handlers.py` |

Tests: `tests/test_bot_handlers.py`, `tests/test_bans.py`, `tests/test_log_format.py`.

### 11e. Bot UX / setup (same session)

- **Log chat** can be a group or channel (not channel-only).
- **@mention** in a group sends full setup help via DM, short ack in group.
- **`/setup`** empty state explains how to re-register chats after DB reset.
- **`/reset`** tenant wipe command (`singulr/bot/tenant_reset.py`) — tests in `tests/test_tenant_reset.py`.
- Security wizard and chat_setup expanded (large diff in `chat_setup.py`, `security_wizard.py`).

### 11f. Local dev notes

- For phone testing over Wi-Fi: set `PUBLIC_BASE_URL=http://<PC-LAN-IP>:8000` in `.env`, open Windows Firewall port 8000, restart uvicorn.
- **Before cloud deploy:** revert to `PUBLIC_BASE_URL=https://your.duckdns.org` (or production domain).
- Dev DB is SQLite (`singulr.db`); production uses Postgres via `docker-compose.prod.yml`.
- Do **not** commit `.env` (secrets).

### 11g. Cloud deploy — next owner action

Engineering is ready; **hosting not deployed yet**. Agreed plan (§9–10, unchanged):

1. **Oracle Cloud Always Free** ARM Ubuntu VM (always-on — bot polls, cannot sleep).
2. **DuckDNS** subdomain + **Caddy** HTTPS.
3. `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d`.
4. Smoke test: `/health` → onboard via `/setup` → join/verify/ban/rejoin.

Chain deploy remains **optional Phase B** (`docs/DEPLOY.md` §25–30).

### 11h. Tests not yet run in production

| Test | Status |
|---|---|
| Ban friend → rejoin same phone/browser | Not done (no ban in DB yet) |
| Second Telegram account same Wi-Fi | Not done |
| Username change → `IDENTITY_CHANGE` log | Not done |
| Cloud HTTPS verify on real phone | Blocked on deploy |

### 11i. Next session picks up at

1. **Push this commit** → deploy Oracle VM (§10c Phase A).
2. **Ban-evasion Wi-Fi test** on production URL: ban → same device BLOCK → second account scored PENDING/FLAG with readable breakdown.
3. Optional: username change + post message → confirm log channel alert.
4. After live walkthrough passes → consider `SINGULR_PRODUCTION_READY` or document residual risks.

**Key files changed this session:** `static/verify.js`, `singulr/api/verify.py`, `singulr/services/matching.py`, `singulr/services/evasion_score.py`, `singulr/services/automation_score.py`, `singulr/services/hashing.py`, `singulr/bot/handlers.py`, `singulr/bot/chat_setup.py`, `singulr/models.py`, `singulr/db.py`, + new/updated tests across 8 test modules.
