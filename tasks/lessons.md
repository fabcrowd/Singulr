# Orchestrator lessons

Failures and patterns the agent must not repeat. Updated automatically on `orchestrator fail` and manually after corrections.

## Format

```
### YYYY-MM-DD — TASK_ID — short title
- **Symptom:** what broke
- **Root cause:** why
- **Fix:** what worked
- **Guard:** test or check that prevents recurrence
```

### 2026-06-25 — overnight-loop — agent stopped after each complete
- **Symptom:** Overnight run shipped 5/14 reqs then stopped; user expected continuous iteration.
- **Root cause:** Agent treated each `complete` as session end; `/loop` not armed; session-start hook said "one requirement per session".
- **Fix:** Docs/hooks now require complete → next → continue in same turn; `/loop` must use background ticker skill.
- **Guard:** `AGENTS.md` Gotcha; `session-start.js` and `autopilot.mdc` rules updated.

### 2026-06-25 — senior-dev — stopping before production-ready
- **Symptom:** Agent treated empty autopilot queue or partial pack progress as "done".
- **Root cause:** No production readiness bar; stop signal was "task file complete".
- **Fix:** `docs/PRODUCTION_READINESS.md`; stop only at `SINGULR_PRODUCTION_READY`; self-assign when no tasks.
- **Guard:** senior-singulr-dev skill + REPO_LEAD_LOOP_PROMPT + session-start hook.

### 2026-06-25 — away-mode — loop did not wake agent
- **Symptom:** Owner thought dev ran all day; only hourly `chore: sync local work` commits; backlog stuck at 7/14.
- **Root cause:** Agent used `Start-Process -WindowStyle Hidden` for `/loop` instead of Cursor monitored Shell + `notify_on_output`; owner also had Singulr GitHub Sync scheduled task (git only).
- **Fix:** `.cursor/rules/away-mode.mdc`; senior-singulr-dev away checklist; REPO_LEAD_LOOP_PROMPT owner table; start-repo-lead simplified prompt.
- **Guard:** Forbidden table in away-mode.mdc; never substitute overnight-autopilot-loop.ps1 or github sync for coding.

### 2026-06-25 — reinstatement — re-ban after overturn silently failed
- **Symptom:** Admin re-ban left `Ban.status=overturned` while profile showed banned.
- **Root cause:** `record_ban` skipped updates when a ban row already existed.
- **Fix:** Reactivate overturned/expired rows on re-ban; filter `status=active` in matching/watcher.
- **Guard:** `tests/test_reinstatement.py::test_record_ban_reactivates_overturned_row`

### 2026-06-26 — deep-harden — verify double-submit race
- **Symptom:** Concurrent verify submits could both approve the same user.
- **Root cause:** `validate_token` + late `mark_token_used` was not atomic.
- **Fix:** `claim_verification_token()` UPDATE … WHERE used=false at submit entry.
- **Guard:** `tests/test_hardening.py::test_claim_token_prevents_second_submit`, `tests/test_api_verify.py::test_submit_rejects_reused_token`

### 2026-06-26 — deep-harden — legacy approve_/ban_ callbacks
- **Symptom:** WATCHER_MATCH log-channel Approve/Ban buttons usable by any member.
- **Root cause:** `on_callback` only gated permit/deny/details, not `approve_` / `ban_*`.
- **Fix:** `_require_ops_admin()` on approve_, ban_, ban_cat_, ban_sev_ paths.
- **Guard:** `tests/test_hardening.py::test_approve_callback_rejects_non_admin`

### 2026-06-26 — overnight-loop — stale deep-harden prompt
- **Symptom:** Overnight ticks fired but agent did no work; prompt still referenced deep-harden pack (5/5 done).
- **Root cause:** Inline loop body never updated after autopilot packs completed; no IT gap audit directive.
- **Fix:** `docs/autopilot/IT_LOOP_PROMPT.md`, `tasks/overnight-it-tick-prompt.txt`, foreground `scripts/overnight-loop.ps1` (Cursor-monitored); away-mode + REPO_LEAD TICK handler point at IT_GAP_AUDIT.
- **Guard:** Re-arm with `.\scripts\overnight-loop.ps1`; stop old inline loop via `.\scripts\stop-overnight-loop.ps1` or kill stale shell.

### 2026-06-27 — overnight-loop — handoff continuity + chained turns
- **Symptom:** Ticks woke agent but work did not chain; no memory between ticks.
- **Fix:** `tasks/HANDOFF_SUMMARY.md` read on wake, overwritten on sleep; tick prompt requires ≥2 slices per turn when backlog exists.
- **Guard:** IT_LOOP_PROMPT.md build session rules; REPO_LEAD points at handoff file.

### 2026-07-19 — local-dev — PUBLIC_BASE_URL LAN override for phone testing
- **Symptom:** Verify links used `http://localhost:8000`; phone on same Wi‑Fi could not load the page.
- **Fix:** Set `.env` `PUBLIC_BASE_URL=http://<PC-LAN-IP>:8000` for LAN testing (check with `ipconfig`; was `192.168.1.242`, currently `192.168.1.22`); restart uvicorn. Allow TCP 8000 inbound in Windows Firewall (Private network) if phone still cannot connect.
- **Guard:** **Revert when done:** `PUBLIC_BASE_URL=http://localhost:8000` in `.env` + restart uvicorn. Comment in `.env` marks the temp override.

### 2026-07-19 — verify — localStorage device token for ban evasion
- **Goal:** Catch banned users rejoining with a new Telegram number on the same browser (most never clear site data).
- **Fix:** Client stores `singulr_device_token` in localStorage; server hashes it, stores on Profile/Ban, blocks on `exact_device_token_match`, holds multi-account on matching approved token.
- **Guard:** Complements FingerprintJS visitor id; lost only if site data cleared or different browser/device.

---
- **Symptom:** Same phone / FingerprintJS visitorId produced a new `fingerprint_hash` every session when `request_id` was included; auto-BLOCK without a Profile banned `hash(telegram_user_id)` instead of the device; second TG account on an already-approved device could APPROVE.
- **Fix:** `hash_fingerprint` hashes visitor_id only; verify BLOCK passes real `fingerprint_hash`+`ip_hash` into `record_ban`; matching holds PENDING on `multi_account_fingerprint` when another approved Profile shares the device hash.
- **Guard:** Regression suite `tests/test_fingerprint_stability.py`. Same-WiFi alone still only FLAGS via `ip_velocity` (by design — shared NAT).

---
- **Symptom:** Phone loads `http://192.168.x.x:8000/verify?...`, user types sentence + accepts TOS, taps Continue → button disables, nothing happens. Server logs show precheck 200s but **no** `/api/verify/submit`.
- **Cause:** (1) Mobile browsers / Telegram WebView on non-HTTPS may expose a broken `crypto.subtle` that hangs or throws before fallback. (2) Phone cached an older `verify.js` (second open often skips re-fetching `/static/verify.js`).
- **Fix:** Skip SubtleCrypto unless `isSecureContext`; always fall back to pure-JS HMAC; cache-bust `verify.js?v=…`; `Cache-Control: no-store` on `/verify`; show "Submitting…" while in flight.
- **Guard:** Hard-refresh or use a fresh join link after JS changes; check uvicorn for `POST /api/verify/submit` to confirm the click reached the server.

---
- **Symptom:** Admin risk card said "Bot/automation probability: 1000%" for a normal phone, with no explanation of why.
- **Cause:** (1) `automation_score` is 0–100 but the humanizer formatted it with `:.0%` (×100 → 10 became 1000%). (2) Score of 10 came from `languages_count <= 1`, and phones also report `plugins_count == 0` — both phone-normal, yet any factor triggers FLAG. (3) No per-signal breakdown was ever emitted.
- **Fix:** Render `N/100 (low/moderate/high)`; emit `automation_signal:<name>:+<pts>` factors with human labels; skip zero-plugins / single-language signals when `device_type == "mobile"` (verify.py now injects device_type into env_flags).
- **Guard:** `tests/test_automation_explain.py`. When adding scored signals, always add a named signal + label — never a bare number in admin output. Watch the 0–1 vs 0–100 scale mismatch when formatting percentages.

### 2026-07-20 — launch-ready — Deny&Ban without Profile + compose ports merge
- **Symptom:** Pending Deny & Ban left synthetic `hash(user_id)` bans; same-browser rejoin could APPROVE. Prod compose `ports: []` still left Postgres on host 5432.
- **Root cause:** PENDING/FLAG verify writes `IPSession` but not `Profile`; Deny called `persist_ban` with no fingerprints. Compose merges port lists by append — empty list does not clear base.
- **Fix:** Deny loads Profile or latest IPSession fingerprint before persist; persist before Telegram ban. Prod overlay uses `ports: !reset []` and binds app to `127.0.0.1:8000`.
- **Guard:** `tests/test_ban_evasion_rejoin.py` (Profile + IPSession paths); `tests/test_launch_deploy_artifacts.py` asserts `!reset`.

### 2026-12-24 — shared-host-deploy — approved users were never admitted
- **Symptom:** Found by reading the code before the first deploy: a user who passed verification stayed in the chat's join-request queue. Every test passed, because each one mocked `grant_access`.
- **Root cause:** `grant_access` only called `restrict_chat_member`. Nothing called `approve_chat_join_request`, and `restrictChatMember` is for supergroups, so in a broadcast channel it failed. The setup text also left out the Invite Users right, without which Telegram sends the bot no join requests at all.
- **Fix:** `grant_access` approves the pending request unless `get_chat_member` shows the user is already in, then lifts the restriction outside broadcast channels. A Telegram error becomes an `ADMIT_FAILED` alert with a retry button, and the verify page shows "under review" instead of success. The result DM is best-effort, because Telegram stops a bot messaging a join requester once the request is processed. `ban_member` declines the request before the ban.
- **Guard:** `tests/test_join_request_admission.py`. When a helper wraps a Telegram call, test the helper against a fake bot as well as mocking it in handler tests. Check a Telegram behaviour on https://core.telegram.org/bots/api before relying on it. Not yet seen against live Telegram: do the walkthrough of `docs/PHASE_A_CHECKLIST.md` section 7 in a channel and in a group.

### 2026-12-31 — deep-debug — a waiting-list kind reused for a state it was not made for
- **Symptom:** A cold review rejected a fix (`e337653`). It listed a banned account whose decline Telegram did not confirm as `not_removed`. Fourteen days later the clean-up told that banned person "Ask to join again to get a new link", and the card's Ban button announced a second ban.
- **Root cause:** The planner chose an existing waiting-list kind because its card had the right button, without tracing what else reads that kind (the 14-day clean-up, the Ban button, the reminder). `not_removed` means a banned person who is still in the chat. The same kind of design error was the blocker of the chain before (`36fb6f4`, a hidden marker).
- **Fix:** `b6a589e` takes the listing out; the admins get a true announcement and nothing is stored.
- **Guard:** `tests/test_dbg_r13_banned_decline.py` asserts that no waiting row is written. Before a fix writes a waiting row of an existing kind, the brief lists every reader of that kind (`grep` the constant in `singulr/`) and what each does for the new state, and the reviewer probes each one.

---

### 2026-12-31 — registry — a fact stored on a row whose life cycle clears it
- **Symptom:** A cold review rejected the registry history change (`030b550`). After "ban in a basic group, upgrade, unban, ban again" the chat's own lifted registry entry was shown to its admins as "banned once in 1 other community".
- **Root cause:** The planner stored the chat's id from before an upgrade on the ban row (`bans.chain_channel_id`) and then read the same column to answer a different question: which registry ids belong to this chat. A re-ban clears that column, correctly for its first purpose, and the second purpose lost its only source. A second reader of the same kind had been caught one step earlier: `block_ban_taxonomy` searches the joined factor text, so a category name inside the new factor could have labeled a ban.
- **Fix:** `ad19e67` keeps former chat ids in their own table, `chat_former_ids`, written by `move_chat`.
- **Guard:** `tests/test_chain_channel_after_upgrade.py::test_a_chats_old_entry_stays_its_own_after_a_new_ban` runs the whole sequence through the real functions and reads real history. Before a design reads a stored value for a second purpose, the brief lists every place that clears or rewrites it. Before a new factor is added, grep the readers of `risk_factors` for substring and prefix matches. A test that builds its state by hand where the product code should build it does not cover the sequence.

---
