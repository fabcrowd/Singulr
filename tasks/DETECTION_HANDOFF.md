# Singulr detection upgrade handoff

Prepared 2026-12-28. **Status — planned.** Start at milestone 0. None of the six enhancements below is complete.

## Goal and starting point

Improve recognition of returning banned accounts while keeping the ordinary journey to consent and **Verify**. Keep Balanced as the default. No mandatory typing. Explain data use before collection, keep detection thresholds private and offer review when a person cannot complete an extra check.

The starting point is the **working tree** on top of `756e0c5`. It includes uncommitted verification, recovery and deployment changes. A clean checkout of that commit lacks them. Preserve the working tree, including the new inbox, moderation service, tests and [roadmap](../docs/VERIFICATION_ROADMAP.md). Check the diff before staging. Leave unrelated hooks, gaming scripts, scratch files and secrets alone.

Read [README](../README.md), [expected decisions](../tests/e2e/EXPECTATIONS.md), [balance methodology](../docs/BALANCE.md) and [shared-host runbook](../docs/DEPLOY_SHARED_HOST.md). Prior verification recorded 2,387 Python tests, six contract tests and 237 browser cases passing. No live deployment or real-phone walkthrough is confirmed.

| Balanced core simulation | Current | Release target |
|---|---:|---:|
| Evasion attempts blocked or held | 36/40 (20 blocked, 16 held) | At least 38/40, stretch 40/40 |
| Legitimate applicants denied | 0/72 | 0/72 |
| Legitimate applicants held | 6/72 | At most 6/72 |
| Legitimate admissions | 64 quiet, 2 with a note | At least 64 quiet and 66 total |

The four misses are E5, a new device and network. The original simulation has no verified phone history. Do not give those accounts invented evidence or silently alter the denominator. Report the original benchmark unchanged and a separate paired benchmark with realistic enrollment histories. If a target is missed, report it. A person with no shared evidence may remain unrecognizable.

## Milestone 0 — establish the comparison before tuning

- [ ] Reproduce both baselines using the commands below. Save results by scenario, account, preset and decision. Compare individual outcomes as well as totals. Keep the original 92 groups fixed.
- [ ] Add deterministic paired cases in `scripts/balance.py` and the fake Telegram harness. Cover account deletion and re-registration with the same verified number, a new number, a recycled number, no earlier enrollment and refusal to share. Cross these with retained or cleared storage and changed devices and networks.
- [ ] Add automated attempts using fresh links after the server minimum, concurrent submissions and forwarded links. Include legitimate shared phones, carrier NAT, VPNs, households and assistive technology. Keep a separate holdout set for final evaluation. The current simulator skips real-time checks.
- [ ] Add per-chat feature modes Off, Observe and Enforce to channel policy and `/security`. Default new features to Off. Observe records a proposed decision and reason without changing admission or silently requesting new permissions. Track challenges, completion, abandonment, admin overrides and median and p95 elapsed time. Keep identifiers out of metrics.

## Build order

### 1. Native Telegram guard and identity binding

- [ ] Check current [Bot API support](https://core.telegram.org/bots/api#sendchatjoinrequestwebapp) against the pinned Python library. Version 22.8 lacked query support when inspected. Prefer a supported upgrade and test compatibility with the migration bot and polling hooks. Keep guard mode disabled until the client and fake server handle the full protocol.
- [ ] Preserve query IDs in `singulr/bot/inbox.py` and route guard updates before ordinary DM work. Launch the Mini App or queue for admin review within Telegram's ten-second initial window. Resolve each query once. Keep existing DM links for ordinary installations.
- [ ] Validate signed Mini App initialization data on the server, check freshness and bind the account, chat, query and one-use attempt. Reject mismatches before granting membership. Test tampering, forwarding, duplicate delivery, timeout and restart. Never downgrade a failed guard identity check to an unbound link.

### 2. Automation and replay protection

- [ ] Retain challenge proof, atomic link consumption and server timing. Add rate and failure counters scoped to account, community and network. Discount shared networks. Start by observing suspicious bursts and repeated failures without new user actions.
- [ ] For flagged attempts only, issue a short-lived one-use challenge tied to the attempt. Require server validation and offer accessible manual review on failure or provider outage. Use a fake verifier for tests. Select a production provider only after privacy and accessibility review. Never treat waiting three seconds as proof of humanity.

### 3. Verified phone continuity

- [ ] Expose Off, On suspicion and Every join independently of the preset. Pilot On suspicion for low friction. Run a separate consenting Every join cohort to measure coverage. On suspicion alone misses clean-looking replacement accounts and people whose numbers were never enrolled.
- [ ] Use [Telegram Login](https://core.telegram.org/bots/telegram-login) with consent for the verified phone scope. Validate signatures using an established OpenID Connect library, issuer, audience, expiry, state, nonce, verified number and matching Telegram user ID. Never accept free text or another person's contact.
- [ ] Normalize to E.164 in memory. Store only a versioned community-scoped HMAC using a dedicated secret outside the database. Never log tokens, numbers or digests. Link enrolled evidence to a later ban. Hold an exact match for review and explain possible reassignment to admins. No automatic ban on a number alone.

### 4. Device recognition

- [ ] Pilot random enrollment credentials in supported Telegram SecureStorage with the existing browser token fallback. Store only scoped digests. Require clear disclosure. Treat missing storage as unknown. Avoid counting the same browser twice.
- [ ] Test Android, iOS and desktop across switching accounts, clearing data, reinstalling and changing phones. Record observed persistence per client. Treat client-reported device IDs as weak evidence. Do not require biometrics. Evaluate optional passkeys only for returning trusted members.

### 5. Network intelligence

- [ ] Validate trusted proxy forwarding first. Add a local, versioned IP database lookup for ASN, carrier, hosting, VPN and proxy classifications. Retain existing IPv6 normalization. Expired or unavailable data yields unknown. Never send raw applicant IPs to an external lookup by default.
- [ ] Reduce confidence on shared infrastructure. Never deny on a network or VPN signal alone. Test office networks, mobile address rotation, home Wi-Fi, proxy changes and missing database files.

### 6. Account relationships and admin evidence

- [ ] Extend `singulr/services/matching.py` with direct, community-scoped evidence linking an attempt to an active ban. Deduplicate correlated browser and network signals. No transitive bans. Keep existing high-confidence rules intact. New ambiguous links should trigger a note or review.
- [ ] Show reason, evidence age and relevant ban reference in Details. Hide raw identifiers. Recheck authorization and current ban status before acting. Test simultaneous appeals, unbans, stale cards, chat migration and isolation between communities.

## TODO — Admin-requested channel-wide reverification

- [ ] Let an authorized channel admin require every current member to verify again, including members who previously passed. Keep the existing single-user `/reverify` command. Confirm the target channel and explain the consequences before starting.
- [ ] Check Telegram's membership and messaging limits before designing enforcement. Cover members missing from Singulr's records and those the bot cannot DM. Report any coverage gaps to the admin and never claim everyone has verified when membership is unknown.
- [ ] Use the no-typing flow. Track pending and completed checks per channel across restarts. Show progress and let the admin cancel. Define the grace period and consequences for noncompletion before enabling enforcement.
- [ ] Test admin permissions, repeated requests, unreachable members, late joins and restarts. Verify that earlier passes do not satisfy a new request and other communities remain unaffected.
- [ ] Owner decision, 2026-12-30: make the consequence a setup option the admin chooses for members who have not reverified by the deadline:
  - **Flag only:** give the admins the list and change nothing.
  - **Mute:** restrict posting until they verify (groups only; a broadcast channel has nothing to mute).
  - **Kick without a ban:** remove them so they must ask to join and verify again. In Telegram this is a ban followed at once by an unban, so the bot must not record its own kick as a Telegram-made ban.

## Data lifecycle and rollout

Use additive migrations in `singulr/db.py` for SQLite and PostgreSQL. Store chat, account, evidence type, scoped digest, key version, timestamps, expiry and associated ban reference. Keep temporary challenges separate. Proposed pilot defaults are five minutes for challenges and 30 days for unlinked observations. Review active-ban retention before enabling collection. Support withdrawal, deletion, daily cleanup and removal of overturned links from matching. Publish notices and verify encryption and key separation first.

For each milestone, write failing tests first, implement the smallest change and run the repository checks sequentially. Track results in this file with commit, changed outcomes and unresolved risks.

```powershell
.\.venv\Scripts\python -m compileall -q singulr orchestrator
powershell -File scripts\verify.ps1
powershell -File scripts\balance.ps1
.\.venv\Scripts\python scripts\balance.py --no-typing --out cache/balance/no-typing.md
powershell -File scripts\e2e.ps1
.\.venv\Scripts\python scripts\upgrade_at_size.py
powershell -File scripts\stress.ps1
```

Run the Docker load test separately from other heavy suites. Require all seven invariants. Compare each feature alone and then together. Reject increases in missed known evaders, false denials or unnecessary reviews. Record completion times and abandonment separately for clean joins and challenged joins. Require a successful real-phone walkthrough and a 48-hour private pilot before public enrollment.

Roll back by disabling the affected feature per chat, keeping unresolved cases in `/held` and reverting to the previous tested image if needed. Never auto-approve on an error. Confirm the hostname, authorized deployment access, backup restore and monitoring before launch. Do not change the shared poker stack from this repository.
