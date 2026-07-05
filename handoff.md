# Singulr — Handoff

**Date:** 2026-07-05 (updated end of day — see §9 for latest state)
**Author:** Cursor agent session (resumed from a Claude Code session that hit its usage limit); §8–9 by the 2026-07-05 Claude Code session
**Branch:** `master`, **fully pushed to origin** (`ee4b8a7`), working tree clean
**Verify gate:** `powershell -File scripts\verify.ps1` → **316 pytest passed, ruff clean, 5 Hardhat contract tests passed**
**Live process:** a bot server from an earlier session is still running locally; `GET /health` → `{"status":"ok","db_ok":true,"bot_configured":true,"chain_enabled":false}`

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
| Test suite | `tests/` (316 tests) |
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
