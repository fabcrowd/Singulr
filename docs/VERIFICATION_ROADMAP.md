# Verification roadmap

## Baseline and release decision

Use Balanced as the default. The browser requires consent and one Verify action.
Keep the one-use link, server challenge, elapsed-time floor, device token,
fingerprint, IP history and account checks. A valid web challenge proves neither
human presence nor Telegram account ownership. The new form cannot detect
copied typing samples, mechanical timing or similarity to old typing profiles.
Keep legacy support for open pages during rollout. Never invent replacement samples.

On 2026-12-28, the core simulation matched the legacy outcome counts for
all 92 groups across default, Open, Balanced and Strict configurations. Under
Balanced, 64 of 72 legitimate attempts entered quietly, two received a note,
six were held and none were denied. Of 40 evasion attempts, 20 were blocked,
16 held and four admitted (E5, a new device and network). The simulator
disables the real-time floor and uses the original virtual arrival schedule.
These counts exclude the extended typing and replay scenarios.

Repeat the core simulation with and without typing, using identical personas.
Compare individual outcomes, including returning accounts, shared devices and
carrier networks. Separately test scripts that wait out the time floor and reuse
fresh links. Track clean admissions, notes, holds, false denials, missed evaders,
abandonment and median completion time. A simulator pass alone cannot establish
equivalent automation protection. Pilot privately before changing public enrollment.

## Implementation sequence

1. **Bind identity to Telegram.** Add a feature flag per chat for the
   [guard bot flow](https://core.telegram.org/bots/api#sendchatjoinrequestwebapp).
   Upgrade the pinned library or add a tested Bot API adapter. Persist the query ID
   before acknowledging the update. Launch the Mini App within ten seconds or
   queue for review. Validate signed init data, freshness, account, chat and query
   server-side against the outstanding request. Consume once. Test forwarding,
   tampering, timeout and restarts. Preserve ordinary links for non-guard chats.
2. **Replace typing-based automation checks.** Rate-limit repeated attempts
   by account, community and network, with allowances for shared networks.
   Require an accessible server-verified anti-bot challenge only on suspicious
   bursts. Bind its result to the attempt and reject expired or reused proofs.
   Route inconclusive challenges to review. Test fresh-token scripts, replay
   and legitimate mobile retries before enabling automatic decisions.
3. **Recognize verified numbers.** Offer Off, On suspicion and Every join as
   separate phone settings. Start with On suspicion for opted-in pilots.
   Use [Telegram Login](https://core.telegram.org/bots/telegram-login) with
   explicit phone consent. Validate signature, issuer, audience, expiry,
   state, nonce, verified phone claim and Telegram account ID. Reject mismatched
   accounts. Normalize to E.164 in memory, store a versioned per-community
   HMAC with a key kept outside the database and redact logs. Never accept
   typed numbers. Hold matches for review because numbers are recycled.
   Allow manual review on refusal. Test re-registration and number reassignment.
   Historical bans without a prior verified number cannot match retroactively.
4. **Recognize returning devices.** With disclosure, use a random scoped
   enrollment token in Telegram SecureStorage where supported. Compare with a
   server-side digest. Retain the browser fallback. Test iOS, Android and desktop
   through account switching, reinstall and storage reset. Treat client-reported
   identifiers as supporting evidence. Never assume they survive account deletion.
   Evaluate passkeys only for voluntary trusted-member return visits.
5. **Add network context and relationship history.** Resolve ASN, hosting,
   VPN and residential proxy flags locally. Reduce IP confidence on shared
   networks. Store time-limited observations per community. Show administrators
   direct links to a specific ban with timestamp and reason. Never propagate
   a ban through a chain of shared addresses. Test unrelated households, mobile
   carriers, VPN users, disputed bans and cross-community isolation.

## Rollout gates

Before collecting new signals, publish the purpose, retention period, consent
and deletion process. Keep raw identifiers out of logs and admin cards.
Run each feature in observation mode first. Compare decisions with the baseline
on the same attempts. Require no additional missed known evaders, false denials
or unnecessary holds and verify the automation tests independently. Disable
regressing features per chat. If equivalent protection is unproven, retain
manual review for high-risk joins and defer public rollout.
