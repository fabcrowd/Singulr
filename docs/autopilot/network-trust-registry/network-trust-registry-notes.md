# network-trust-registry Progress Notes

## Current State
- Last completed: requirement 5 (verify API + channel policy)
- Working on: requirement 6
- Blockers: none

## Files Modified
- singulr/domain/ban_taxonomy.py — BanCategory, BanSeverity enums
- singulr/domain/__init__.py — package marker
- singulr/models.py — Ban.category/severity; ChannelSecuritySettings
- singulr/services/bans.py — record_ban() accepts category/severity
- singulr/services/channel_policy.py — EffectivePolicy + get_effective_channel_policy()
- singulr/config.py — ban_evasion_auto_deny_threshold, local_similarity_flag_threshold defaults
- singulr/api/admin.py — list_bans returns category/severity
- tests/test_ban_taxonomy.py — enum, persistence, defaults, admin API tests
- singulr/services/matching.py — Decision.PENDING, dual-threshold ban evasion, policy param
- singulr/api/verify.py — pending decision payload
- singulr/bot/handlers.py — pending review handler
- tests/test_matching.py — auto-deny + pending cases
- singulr/services/telegram_actions.py — log_to_ops_channel, resolve_admin_ops_chat_id, notify_user_denied
- singulr/bot/handlers.py — permit_/deny_ callbacks, pending/block ops routing
- singulr/config.py — admin_ops_chat_id env
- tests/test_bot_ops_workflow.py — ops channel Permit/Deny workflow
- orchestrator/verifier.py — fix false-positive on prose containing "exists"
- tests/test_orchestrator.py — regression for verifier prose parsing

## Lead decision (2026-06-25)
- Context: req 1 needs legacy-safe defaults for existing ban rows.
- Chose: `category=other`, `severity=medium` as ORM column defaults (Python + server_default) so inserts without taxonomy still satisfy non-null columns.
- Deferred: ban callback UI and chain category mapping (req 6, 8–9).

## Lead decision (2026-06-25) — req 2
- Context: per-channel policy loader needs env fallbacks before wizard ships (req 7).
- Chose: `balanced` preset defaults — auto-deny 0.92, flag 0.85, network mode `read`; nullable threshold columns on DB row fall back to config when partially set.
- Deferred: network score thresholds, auto-reject categories, wizard persistence (req 7, 10–12).

## Lead decision (2026-06-25) — req 3
- Context: ban-evasion needs BLOCK vs PENDING split; existing FLAG retained for IP/env signals.
- Chose: `Decision.PENDING` for medium similarity on a *different* `telegram_user_id`; stylometry loop fixed to attribute `matched_ban` per banned user row.
- Deferred: full ops Permit/Deny workflow (req 4); verify submit still returns pending payload for bot wiring.

## Lead decision (2026-06-25) — req 4
- Context: ops chat separate from audit log channel; pending must not ban until Deny.
- Chose: `log_to_ops_channel()` resolves chat from `ADMIN_OPS_CHAT_ID` env → channel policy `admin_ops_chat_id`; callbacks `permit_{channel_id}_{user_id}` / `deny_{channel_id}_{user_id}`; auto-deny audit posts without keyboard.
- Deferred: category-aware denial templates (req 5+).

## Session Log
- [2026-06-25] Task JSON generated from PRD via /tasks
- [2026-06-25 05:03 UTC] Assigned req 1 to Cursor (NEXT_TASK)
- [2026-06-25] Req 1 shipped: ban taxonomy enums, Ban model columns, record_ban + admin list_bans; verify.ps1 green (74 tests)
- [2026-06-25] Req 2 shipped: ChannelSecuritySettings, EffectivePolicy loader, config thresholds; verify.ps1 green (78 tests)
- [2026-06-25] Req 3 shipped: dual-threshold ban evasion, Decision.PENDING, policy-aware check_known_bad; verify.ps1 green (80 tests)
- [2026-06-25] Req 4 shipped: ops channel Permit/Deny, audit-only auto-deny; verify.ps1 green (85 tests)
- [2026-06-25] Req 5 shipped: verify API wired to channel policy + pending/block payloads; verify.ps1 green (87 tests)

## Dependency summary

## Dependency summary

```
1 Ban taxonomy
2 ChannelSecuritySettings ──► 3 Dual-threshold matching ──► 4 Ops workflow ──► 5 Verify API
         │                           │
         └──► 7 Security wizard      └──► 14 Reverification
         │
8 BanRegistry.sol ──► 9 ChainClient ──► 10 Network score ──► 11 Network write
                              │
6 Ban callback (from 1)       └──► 13 Reinstatement
7 + 10 ──► 12 Wizard network steps
```

## already-done (no task required)

- Profile model with status, fingerprint_hash, keystroke_profile
- Basic check_known_bad with BLOCK for exact match and chain boolean
- apply_verification_decision approve/flag/block paths
- log_to_channel formatters and internal ban API auth

- [2026-06-25 05:03 UTC] Assigned req 1 to Cursor (NEXT_TASK)

- [2026-06-25 05:03 UTC] Assigned req 1 to Cursor (NEXT_TASK)

- [2026-06-25 05:03 UTC] Assigned req 1 to Cursor (NEXT_TASK)

- [2026-06-25 05:03 UTC] Assigned req 1 to Cursor (NEXT_TASK)

- [2026-06-25 05:04 UTC] Assigned req 1 to Cursor (NEXT_TASK)

- [2026-06-25 05:04 UTC] Completed req 1

- [2026-06-25 05:04 UTC] Assigned req 2 to Cursor (NEXT_TASK)

- [2026-06-25 05:04 UTC] Assigned req 2 to Cursor (NEXT_TASK)

- [2026-06-25 05:04 UTC] Assigned req 2 to Cursor (NEXT_TASK)

- [2026-06-25 05:05 UTC] Assigned req 2 to Cursor (NEXT_TASK)

- [2026-06-25 05:05 UTC] Assigned req 2 to Cursor (NEXT_TASK)

- [2026-06-25 05:05 UTC] Assigned req 2 to Cursor (NEXT_TASK)

- [2026-06-25 05:05 UTC] Assigned req 2 to Cursor (NEXT_TASK)

- [2026-06-25 05:05 UTC] Assigned req 2 to Cursor (NEXT_TASK)

- [2026-06-25 05:05 UTC] Completed req 2

- [2026-06-25 05:05 UTC] Assigned req 3 to Cursor (NEXT_TASK)

- [2026-06-25 05:07 UTC] Assigned req 3 to Cursor (NEXT_TASK)

- [2026-06-25 05:07 UTC] Assigned req 3 to Cursor (NEXT_TASK)

- [2026-06-25 05:07 UTC] Assigned req 3 to Cursor (NEXT_TASK)

- [2026-06-25 05:07 UTC] Completed req 3

- [2026-06-25 05:07 UTC] Assigned req 4 to Cursor (NEXT_TASK)

- [2026-06-25 05:07 UTC] Assigned req 4 to Cursor (NEXT_TASK)

- [2026-06-25 05:09 UTC] Assigned req 4 to Cursor (NEXT_TASK)

- [2026-06-25 05:09 UTC] Assigned req 4 to Cursor (NEXT_TASK)

- [2026-06-25 05:09 UTC] Assigned req 4 to Cursor (NEXT_TASK)

- [2026-06-25 05:09 UTC] Completed req 4

- [2026-06-25 05:09 UTC] Assigned req 5 to Cursor (NEXT_TASK)

- [2026-06-25 05:10 UTC] Assigned req 5 to Cursor (NEXT_TASK)

- [2026-06-25 05:10 UTC] Assigned req 5 to Cursor (NEXT_TASK)

- [2026-06-25 05:10 UTC] Assigned req 5 to Cursor (NEXT_TASK)

- [2026-06-25 05:10 UTC] Completed req 5

- [2026-06-25 10:41 UTC] Assigned req 14 to Cursor (NEXT_TASK)

- [2026-06-25 10:41 UTC] Assigned req 14 to Cursor (NEXT_TASK)

- [2026-06-25 10:42 UTC] Assigned req 14 to Cursor (NEXT_TASK)

- [2026-06-25 10:42 UTC] Assigned req 14 to Cursor (NEXT_TASK)

- [2026-06-25 11:04 UTC] Assigned req 14 to Cursor (NEXT_TASK)

- [2026-06-25 11:04 UTC] Assigned req 14 to Cursor (NEXT_TASK)

- [2026-06-25 11:07 UTC] Assigned req 14 to Cursor (NEXT_TASK)

- [2026-06-25 11:07 UTC] Assigned req 14 to Cursor (NEXT_TASK)

- [2026-06-25 11:07 UTC] Assigned req 14 to Cursor (NEXT_TASK)

- [2026-06-25 11:07 UTC] Assigned req 14 to Cursor (NEXT_TASK)

- [2026-06-25 11:07 UTC] Completed req 14

## Owner decisions (2026-06-25)

- **Reverification:** Option A — clean reverification auto-approves and clears the flag; elevated risk stays pending.
- **Build order:** Default autopilot sequence (req 6 → 7 → 8…).
- **`ADMIN_TELEGRAM_ID`:** Owner will set in `.env` later; API path works via `ADMIN_API_KEY` meanwhile.
- **Agent policy:** Categorize open questions under "Owner review" below; keep shipping unless `REPO_LEAD_BLOCKED`.

## Owner review (flagged — non-blocking)

| Category | Item | Agent assumption |
|----------|------|------------------|
| Config | `ADMIN_TELEGRAM_ID` unset | `/reverify` bot command disabled until env set; `POST /api/admin/reverify` works |
| UX | Reverification strictness | Option A (auto-approve on clean re-verify) |

- [2026-06-25] Completed req 6 — ban callback two-step flow (`ban_flow.py`, category → severity → `record_ban` with enums); tests/test_ban_callback.py.

- [2026-06-25] Completed req 7 — `/security` wizard (`security_wizard.py`, preset/evasion/ops flow, `wizard_completed_at`); tests/test_security_wizard.py.

- [2026-06-25 11:40 UTC] Assigned req 6 to Cursor (NEXT_TASK)

- [2026-06-25 11:41 UTC] Assigned req 6 to Cursor (NEXT_TASK)

- [2026-06-25 11:41 UTC] Assigned req 6 to Cursor (NEXT_TASK)

- [2026-06-25 11:41 UTC] Assigned req 6 to Cursor (NEXT_TASK)

- [2026-06-25 11:41 UTC] Completed req 6

- [2026-06-25 17:15 UTC] Assigned req 7 to Cursor (NEXT_TASK)

- [2026-06-25 17:15 UTC] Assigned req 7 to Cursor (NEXT_TASK)

- [2026-06-25 17:17 UTC] Assigned req 7 to Cursor (NEXT_TASK)

- [2026-06-25 17:18 UTC] Assigned req 7 to Cursor (NEXT_TASK)

- [2026-06-25 17:18 UTC] Assigned req 7 to Cursor (NEXT_TASK)

- [2026-06-25 17:18 UTC] Assigned req 7 to Cursor (NEXT_TASK)

- [2026-06-25 17:18 UTC] Completed req 7

- [2026-06-25 17:27 UTC] Assigned req 8 to Cursor (NEXT_TASK)

- [2026-06-25 17:27 UTC] Assigned req 8 to Cursor (NEXT_TASK)

- [2026-06-25 17:27 UTC] Completed req 8

- [2026-06-25 17:28 UTC] Assigned req 9 to Cursor (NEXT_TASK)

- [2026-06-25 17:30 UTC] Assigned req 9 to Cursor (NEXT_TASK)

- [2026-06-25 17:30 UTC] Assigned req 9 to Cursor (NEXT_TASK)

- [2026-06-25 17:30 UTC] Assigned req 9 to Cursor (NEXT_TASK)

- [2026-06-25 17:30 UTC] Completed req 9

- [2026-06-25 17:30 UTC] Assigned req 10 to Cursor (NEXT_TASK)

- [2026-06-25 17:30 UTC] Completed req 10

- [2026-06-25 17:30 UTC] Assigned req 11 to Cursor (NEXT_TASK)

- [2026-06-25 17:30 UTC] Completed req 11

- [2026-06-25 17:30 UTC] Assigned req 12 to Cursor (NEXT_TASK)

- [2026-06-25 17:32 UTC] Assigned req 12 to Cursor (NEXT_TASK)

- [2026-06-25 17:32 UTC] Assigned req 12 to Cursor (NEXT_TASK)

- [2026-06-25 17:32 UTC] Completed req 12

- [2026-06-25 17:32 UTC] Assigned req 13 to Cursor (NEXT_TASK)

- [2026-06-25 17:34 UTC] Assigned req 13 to Cursor (NEXT_TASK)

- [2026-06-25 17:34 UTC] Assigned req 13 to Cursor (NEXT_TASK)

- [2026-06-25 17:34 UTC] Completed req 13

## Security hardening (2026-07-04) — multi-tenant + chain circumvention sweep

Security-review + deep-bug-hunt on the 6-commit branch (onboarding, chain writes, watcher sweep). Core join gate (`check_known_bad`: exact user/fingerprint, chain `is_banned`, fail-closed reads) confirmed intact. Four surrounding weaknesses found and fixed:

- **F1 (High) — review buttons acted on the global channel.** `approve_`/`ban_` buttons on ELEVATED_RISK/WATCHER_MATCH alerts authorized and acted against `settings.channel_id`, so in multi-tenant a flagged user could be approved into the wrong channel and non-primary admins couldn't action their own evaders. Fix: encode channel into `approve_{channel}_{user}` / `ban_{channel}_{user}` (mirrors `permit_`/`deny_`); ban flow threads the channel through `PENDING_BAN_CHANNEL_KEY`. Guards: `tests/test_hardening.py::{test_approve_callback_grants_into_alert_channel,test_ban_flow_bans_in_alert_channel,test_log_channel_buttons_encode_tenant_channel}`.
- **F2 (Med/High) — on-chain overturn always hit ban index 0.** `chain_ban_index` was never populated, so overturning any appeal decremented the fingerprint's first (possibly severe) record, dropping its active count/score and letting a still-banned actor pass network checks elsewhere. Fix: `record_ban` now reads `banHistoryLength` and returns `(tx, index)`; `bans.py` persists the real `chain_ban_index`. Guards: `tests/test_blockchain.py::test_record_ban_returns_appended_history_index`, `tests/test_network_write.py`.
- **F3 (Med) — cross-tenant moderation-queue leak.** A second tenant without its own ops/log chat inherited the first installer's global via env fallback, leaking user IDs/fingerprints/ban history. Fix: `_is_secondary_tenant_channel` guard — a registered non-primary channel resolves ops/log only from its own attachment, never the env/policy global. Guards: `tests/test_chat_setup.py::{test_ops_alerts_not_leaked_to_other_tenant,test_log_not_leaked_to_other_tenant}`.
- **F4 (Low) — fail-open stylometry ingestion.** With nothing configured, `_is_watched_chat` returned True and profiled every group the bot sat in. Fix: fail closed (`return False`). Guard: `tests/test_bot_handlers.py::test_message_ignored_when_no_channel_configured`.

Residual watch item (no fix, documented): WATCHER_MATCH alerts have no channel attribution because `Profile` isn't channel-scoped, so their approve/ban buttons still fall back to the primary channel and the alert routes to the global log. Needs Profile→channel association to be fully multi-tenant; low impact until multiple tenants run one watcher.

## Lead decision (2026-07-04) — chain write path + watcher network sweep

- Context: owner audit found the registry write half was stubbed (`record_ban`/`register_fingerprint`/`overturn_ban` returned None without signing), the watcher never consulted the chain for members already in the channel, and negative Telegram channel ids would fail uint64 ABI encoding. Target network: Telcoin Adiri testnet (chain 2017, rpc.telcoin.network) — already the config default.
- Chose:
  - `ChainClient` now signs and broadcasts real transactions with `eth_account` (`WALLET_PRIVATE_KEY`), nonce from `pending`, `chainId` from settings. Writes stay **best-effort** (log + return None on failure) so a chain outage never blocks a local ban; reads still fail closed.
  - All web3 calls (reads and writes) moved off the event loop via `asyncio.to_thread`.
  - `register_fingerprint` checks the `fingerprints` mapping first because the contract reverts on re-registration.
  - Channel-id encoding: `channel_id_to_chain()` = `abs(chat_id)` with uint64 bounds check, documented as permanent registry data (`singulr/domain/chain_mapping.py`).
  - Watcher runs a network sweep before stylometry: every non-banned member fingerprint is checked against `isBanned`; hits surface as `network_ban_match` WATCHER_MATCH events. Chain outage mid-sweep returns partial results instead of crashing the job.
- Deferred: `chain_ban_index` is still not derived from the receipt (overturn of a fingerprint's 2nd+ network ban would target index 0); verify-submit awaits the fingerprint registration write inline — acceptable at current volume, consider fire-and-forget queueing post-launch.
- Guards: `tests/test_blockchain.py` (7 new signing tests), `tests/test_watcher.py` (4 network-sweep tests), `tests/test_chain_mapping.py` (channel-id encoding).

## Lead decision (2026-07-05) — Profile→channel association

- Context: residual gap from the 2026-07-04 hardening sweep — WATCHER_MATCH alerts had no tenant attribution because `Profile` wasn't channel-scoped, so approve/ban buttons and log routing fell back to the primary channel.
- Chose: nullable `Profile.channel_id` (BigInteger) stamped from the verification token's `channel_id` on create **and** on re-verify (backfills legacy rows on their next verification). Watcher matches carry `channel_id` (network sweep: straight off the profile; stylometry: first channel-scoped profile row for the member); `run_watcher_job` forwards it to `log_to_channel`, which already routes tenant logs and encodes `approve_{channel}_{user}` buttons. NULL channel keeps the pre-existing primary-channel fallback, so legacy rows behave exactly as before.
- Schema: additive patch in `db.py` (`ALTER TABLE profiles ADD COLUMN channel_id BIGINT`, Postgres + SQLite variants) — same mechanism as `chain_ban_index`.
- Guards: `tests/test_watcher.py::{test_network_match_carries_profile_channel,test_legacy_profile_without_channel_yields_none_channel,test_stylometry_match_carries_member_channel,test_run_watcher_job_forwards_channel_to_log}`, `tests/test_api_verify.py::{test_submit_stamps_profile_with_token_channel,test_reverify_updates_legacy_profile_channel}`.
- This closes the "residual watch item" documented under the 2026-07-04 hardening entry.

## Owner decision (2026-07-05) — chain reads fail OPEN with admin note

- Context: owner explicitly requested that a chain outage during join verification must not hold users (was: PENDING, fail-closed), but admins must see that the network check was skipped.
- Implemented: `check_known_bad` appends a `chain_unavailable` risk factor on `ChainUnavailableError` and continues local checks instead of returning PENDING; a lone outage factor still yields APPROVE. The approve executor appends "⚠️ On-chain registry was unreachable — the network ban check was skipped for this approval." to the APPROVED ops/log message; on FLAG/PENDING cards the factor renders via `_RISK_FACTOR_LABELS`. Local risk factors are never masked by an outage.
- Tradeoff (accepted by owner): an actor banned only in *other* channels can slip in during a chain outage; the hourly watcher network sweep re-checks members once the chain recovers, and the admin note enables manual follow-up.
- Guards: `tests/test_matching.py::{test_chain_unavailable_on_is_banned_approves_with_warning,test_chain_unavailable_on_reputation_approves_with_warning,test_chain_unavailable_does_not_mask_other_risk}`, `tests/test_api_verify.py::test_submit_approves_when_chain_unavailable_with_admin_note`, `tests/test_bot_ops_workflow.py::test_approve_with_chain_outage_warns_admins`.

## Lead decision (2026-07-05) — v2 phase 1: channel-scoped bans, sharing default ON

- Context: owner defined the trust model — bans are per-channel judgments; sharing is per-channel, default ON, opt-out stops contribution only (opted-out channels still consume shared intel). Master profiles stay deployment-wide.
- Implemented: `Ban.channel_id` (NULL = legacy) + `Ban.shared` (snapshot of `share_bans_to_network` at ban time, server_default true so legacy rows keep deployment-wide effect). `check_known_bad` ban lookups (user/fingerprint/IP/evasion list) filter to `shared OR own-channel`; watcher stylometry sweep applies the same visibility per member. Defaults flipped: all `PRESET_BUNDLES` → `read_write`, config `default_network_registry_mode` → `read_write`, no-row policy fallback `share_bans_to_network` → True. The wizard network question remains the opt-out lever.
- Guards: `tests/test_bans.py` (stamping incl. reactivation), `tests/test_matching.py` (private ban blocks only own channel; shared/legacy block everywhere; scoped IP factor), `tests/test_watcher.py::test_stylometry_sweep_ignores_foreign_private_bans`, `tests/test_channel_policy.py` defaults.

## Lead decision (2026-07-05) — v2 phases 2–4: ban_evasion, origin story, attempt intel

- **Phase 2 (`139436c`)**: `BAN_EVASION` added to `BanRegistry.sol` enum (ordinal 8, before OTHER→9 — safe only pre-deployment) with scam-tier weight 50; mirrored in Python taxonomy/ordinal map; evasion auto-blocks now categorize as `ban_evasion` instead of `other`; category button appears automatically in the admin ban flow.
- **Phase 3 (`bdcdfe8`)**: `ChainClient.get_ban_history` reads structured records via `banHistoryLength`+`getBanRecord` (best-effort, [] on any failure). Network PENDING decisions append `network_ban:{category}:{severity}` for active entries (cap 3); cards render "Banned on another channel: scam fraud (high)". Local ban-history lines name the origin channel.
- **Phase 4**: attempt intelligence. `IPSession` gains `fingerprint_hash` + `shared` (sharing snapshot; opted-out channels' attempts stay private). New tier in `check_known_bad`: recent (30d, `attempt_intel_window_days`) block/pending outcomes for the device in *other* channels → `prior_blocks:{N}` factor (FLAG); N ≥ `attempt_escalation_threshold` (3) across ≥2 channels → BLOCK "Repeated ban-evasion attempts across protected channels", which the existing submit auto-ban path persists as `ban_evasion`/high (and hence on-chain when shared). Current attempt can't self-count: decision rows are logged after the check. Attempts never go on-chain — only escalated bans do.
- Guards: `tests/test_matching.py` (flag/escalation/opt-out+window exclusion), `tests/test_api_verify.py::test_verification_sessions_stamped_with_fingerprint`, `tests/test_blockchain.py` history tests, `tests/test_log_format.py` card rendering, Hardhat weight test (6 passing).

## Lead decision (2026-07-05) — v2 phases 5–7: reconciliation, identity, TOS

- **Phase 5 (`6e6670e`)**: `chain_reconcile.reconcile_chain_writes` re-pushes shared active bans missing `chain_tx` (cap 20/run, halts batch on first failure); scheduled hourly beside the watcher. Makes the canonical ledger eventually complete after outages.
- **Phase 6 (`f914543`)**: internal identity clustering. `Identity` + `IdentityMergeLog` tables, `Profile.identity_id`; `resolve_identity` links by hard evidence only (shared fingerprint or account), merges bridged identities with audit evidence (reversible by hand); `init_db` backfills legacy profiles idempotently. `record_ban` now bans every device/account on the identity; View Profile card shows "Linked accounts: N". Identity IDs never leave the deployment (not in chain writes, DMs, or client JSON). Deferred: soft-link (keystroke/stylometry) merge suggestions.
- **Phase 7**: TOS + disclosures. `/terms` route + `static/terms.html` (template — needs legal review; source doc `docs/TERMS.md`); verify consent checkbox links privacy + terms; privacy fallback now discloses cross-community sharing, identity linking, and on-chain permanence; install prompt tells admins about shared moderation intel and the `/security` opt-out.

## Production readiness review (2026-07-20)

Supersedes the 2026-07-05 review for deploy artifacts and Deny&Ban device persistence.

- Checklist:
  1. **Green suite — PENDING this review.** Re-run `scripts/verify.ps1` after launch-gap slice (expect pytest + ruff + Hardhat).
  2. **Active PRD shipped — PASS.** `network-trust-registry` 14/14.
  3. **Improvement backlog — PASS.** `overnight-improve` 7/7; all packs complete.
  4. **PRD core flows — PASS (code), PENDING (live).** Deny & Ban now persists Profile device hashes; ban→rejoin covered by `tests/test_ban_evasion_rejoin.py`. Live HTTPS walkthrough still owner.
  5. **Ops path — PASS (code).** BLOCK cards include humanized risk factors; Permit/Deny + ban Cancel.
  6. **Security pass — PARTIAL.** Prior F1–F4 stand; proxy trust documented via `TRUSTED_PROXY_IPS` + Caddyfile example. Fresh review of this session's handler changes recommended at ship gate.
  7. **Correctness pass — PARTIAL.** Rejoin journey tests added; live ban→rejoin / second-account Wi-Fi still unconfirmed (handoff §11h).
  8. **Deploy path — PASS (docs/artifacts).** `DEPLOY.md` + `deploy/Caddyfile.example` + `scripts/smoke-deploy.ps1` + `.env.example` (`ADMIN_TELEGRAM_ID`, `TRUSTED_PROXY_IPS`) + prod compose restart / no Postgres host publish.
- Residual risks: P1-9 / P1-11 deferred (single-worker); sharing default ON; chain fail-open; terms template not lawyer-reviewed.
- **Owner review:** Oracle VM + DuckDNS + Caddy; smoke HTTPS; live setup→verify→ban→rejoin.
- **Verdict: `REPO_LEAD_BLOCKED`** until owner Phase A live walkthrough.

## Production readiness review (2026-07-05)

Supersedes the 2026-06-25 review (which pre-dated multi-tenant onboarding and live chain writes).

- Checklist:
  1. **Green suite — PASS.** `verify.ps1`: 324 pytest + ruff clean + 5 Hardhat contract tests.
  2. **Active PRD shipped — PASS.** `network-trust-registry` 14/14 requirements done.
  3. **Improvement backlog — PASS.** `overnight-improve` 7/7 done; IT_GAP_AUDIT reconciled 2026-07-05 (only P1-9 shared limiter and P1-11 token-count race remain open, both scoped and non-critical).
  4. **PRD core flows — PASS (code), PENDING (live).** Join → verify → approve/pending/auto-deny, ban with category, wizard persistence all test-guarded (`test_api_verify`, `test_bot_ops_workflow`, `test_ban_callback`, `test_security_wizard`). Live Telegram walkthrough on the freshly restarted server is an owner action (handoff.md §8).
  5. **Ops path — PASS.** Pending → Permit/Deny, auto-deny audit-only, denial DMs guarded by `test_bot_ops_workflow`.
  6. **Security pass — PASS.** 2026-07-04 circumvention sweep (F1–F4 fixed) + 2026-07-05: Profile→channel closes the last multi-tenant routing gap; verify-page Referer token leak closed (P2-10). No open critical findings.
  7. **Correctness pass — PASS.** Deep-bug-hunt-style pass 2026-07-04 on the branch; this session's changes TDD'd with order-independence verified across the full suite.
  8. **Deploy path — PASS.** `DEPLOY.md` rewritten 2026-07-05 to match shipped reality (multi-tenant onboarding primary, chain deploy section added).
- Residual risks (non-blocking): P1-9 in-process rate limiter is per-worker (fine at single-replica); P1-11 token-issuance count race (over-issue only, not an auth bypass); verify-submit awaits the fingerprint chain write inline (latency at scale).
- **Verdict: `REPO_LEAD_BLOCKED`** — code/doc bar is met, but launch needs owner-only inputs: (a) live multi-tenant walkthrough confirmation, (b) chain deployment secrets (`CONTRACT_ADDRESS`, `WALLET_PRIVATE_KEY`, funded registrar wallet), (c) `ADMIN_TELEGRAM_ID`, (d) push decision for the 9 local commits. Full checklist in handoff.md §8.

## Production readiness review (2026-06-25)

- Checklist 1–8: **pass** — `verify.ps1` 144 pytest + ruff + compile; Hardhat 5 tests; `network-trust-registry` 14/14; `overnight-improve` 7/7; core flows covered by `test_api_verify`, `test_bot_ops_workflow`, `test_security_wizard`, `test_reinstatement`; security-review critical finding (permissionless BanRegistry) fixed with `onlyRegistrar`; deep-bug-hunt items fixed (re-ban, inactive unban, schema patches); `DEPLOY.md` unchanged and still accurate.
- Residual risks (non-blocking for staging): chain write/read client stubs until wallet wiring; `ADMIN_TELEGRAM_ID` unset; production deploy needs registrar address on contract.
- Deferred post-launch: watcher deduplication; `TRUSTED_PROXY` for rate-limit IP; align verify auto-block chain write with wizard network policy.
