# Deep-debugging loop: fix log

Owner's goal (2026-12-25): "run deep debugging skills in loops for 10 hours or until i say stop. be thorough. log all fixes categorically, and dont try to refix something you already fixed unless proven via hyptohesis it needs fixing. work your hardest with swarm subagents".

Started 2026-12-25 12:39 (local). Planned end 22:39. Branch `debug-loop`, base `2b558f7`.

## How a round works

1. Hunters read one area through one lens and report only findings with a concrete trigger (inputs, order, state) and the code path.
2. Verifiers, who did not write the finding, try to refute each one.
3. A surviving finding is a hypothesis. A builder first writes a test that fails because of the bug. If no such test can be made to fail, the finding moves to "Refuted" and nothing is changed.
4. The fix is the smallest change that makes that test pass. `scripts\verify.ps1` must pass. A rule change is written into `tests/e2e/EXPECTATIONS.md` before the engine changes.
5. A cold review reads the round's diff before the pull request is merged.

## Rule against fixing twice

Before reporting or fixing, read the three lists below ("Fixed in this loop", "Refuted", "Known limits"). An item in any of them is closed. It may be reopened only with a new hypothesis: a concrete trigger that the existing fix or test does not cover, proven by a test that fails on the current code. A reopened item keeps its id and gets a "reopened" line that states the new hypothesis.

Earlier work (pull requests 1 to 5) is recorded in `tasks/todo.md`, `docs/BALANCE.md` and the test names under `tests/`. The same rule applies to it.

## Fixed in this loop

Categories: A data integrity and persistence; B concurrency and ordering; C security, spoofing and tenant isolation; D Telegram failure handling; E detection rules; F admin experience; G joiner page and client contract; H upgrade, retention and time; I tests and tools; J documents.

| Id | Round | Cat. | Defect | Trigger | Fix (commit) | Test |
|---|---|---|---|---|---|---|

## Raised and being fixed (closed for hunters; moves to the table above when the fix lands)

Round 1:
- `/setup` purges installs of every community when a Telegram membership check fails for any reason (`bot/chat_setup.py:525-550`); it also names other communities' purged chats to the caller, and a stale alerts or log attachment of another community can receive the primary chat's alerts (`chat_setup.py:235-253`); Skip then Protect registers a channel with no title.
- A link from `/verify` or `/start` carries no profile facts, so the profile check is skipped (`bot/handlers.py:348`); `/verify` removes an undecided entry from `/held` (`handlers.py:355`); `/reverify` does nothing for a current member (`handlers.py:441`).
- View Profile fails silently when the reply exceeds 4096 characters (`handlers.py:1323`, `telegram_actions.py:1345`); a timeout after an approval that did apply records a real member as held (`telegram_actions.py:58-68`); a failed confirmation reply after Deny or Ban skips the linked-accounts alert (`handlers.py:1254`, `1354`); the stored writing profile is a 50/50 blend with each new message (`handlers.py:963`).
- Social checks: `fail_closed` never takes effect and a broken or missing blocklist is ignored (`services/social_profile.py:218-234`); a BOM or one malformed entry disables the whole blocklist (`services/social_blocklist.py:33`); look-alike and invisible characters pass the staff-name check (`social_profile.py:129`); `/security` stores fail_open over the operator's default (`services/channel_policy.py:193`).
- Matching: the weak fallback fingerprint (`fb_`) matches other communities' bans (`services/matching.py:737-751`); one held attempt in another community adds to the score below the R10 threshold (`matching.py:805-828`); `DEFAULT_SECURITY_PRESET=Strict` is enforced as balanced (`matching.py:275`).
- Chain (off by default): a failed on-chain overturn is never retried (`services/reinstatement.py:123`); two bans of one fingerprint pushed before the first is mined store the same index (`services/blockchain.py:241`); submit holds a write transaction across the chain reads (`api/verify.py:812`).
- A denial while the configured bot is not up spends the link and lists nothing (`api/verify.py:555`); a malformed `TRUSTED_CHANNEL_IDS` raises on every ban lookup (`config.py:120`); held people of a removed chat never expire (`services/retention.py:205`); a database from the first two schema versions misses three columns (`db.py:198`); ban decay is documented but never runs (`reinstatement.py:163`); an appeal lifted by a trusted chat leaves the refusal record of the chat that refused (`bot/appeals.py:122`).
- Page: a stalled fingerprint CDN leaves the page on "Checking your link" (`static/verify.html:13`); error codes are shown raw or with advice that cannot work (`static/verify.js` submit); after a few retypes more than 500 keystrokes are sent and every submit fails with 422.

Round 2:
- Join requests are verified and approved in chats nobody chose to protect: the alerts group, a skipped chat, a left-behind install (`bot/handlers.py:744-750`).
- A held person who later passes on the other device type stays listed as held, and Deny on that entry bans an admitted member (`api/verify.py:537`, `handlers.py:1829`); a submit after the join request was withdrawn tells the admins to fix bot rights (`handlers.py:1830-1842`).
- "Keep ban" on an appeal whose ban was already lifted tells the person the ban stays (`bot/appeals.py:252-266`); an unban in the primary chat's Telegram list overturns the operator's own ban (`handlers.py:1560-1573`); the operator's unban by ban id lifts one device row only (`services/reinstatement.py:81`); the operator's unban through the API does not lift the Telegram ban (`api/admin.py:61-85`).
- `/security` buttons carry no chat id, so a tap on an older keyboard changes whichever chat was opened last, and an open wizard writes its old snapshot over a newer policy (`bot/security_wizard.py:118`, `541-604`, `745`).
- `/reset` says "reset complete" for chats it failed to remove (`bot/tenant_reset.py:195-226`); Log chat after Alerts group on one prompt removes the alerts chat (`bot/chat_setup.py:878-894`); Protect keeps a non-admin adder as installer (`chat_setup.py:951-971`); an anonymous admin who mentions the bot gets no reply (`chat_setup.py:741`).
- The watcher treats a writer with no profile as a member of the primary community (`services/watcher.py:159-160`); a discussion group linked after the first lookup is not watched until restart (`handlers.py:891`); every edit of a group message is profiled as a new message (`handlers.py:897-974`).
- The daily clean-up approves an undecided hold of a current member (`services/retention.py:229-231`) and deletes the owed-invite-link promise after 30 days (`retention.py:95`).
- A ban lifted while the chain sweep runs is still written to the chain (`services/chain_reconcile.py:48-84`).
- The client address is the leftmost `X-Forwarded-For` entry, which the visitor controls behind an appending proxy (`services/client_ip.py:11-12`).

## Refuted (do not raise again without a new trigger)

| Id | Round | Claim | Why it does not hold |
|---|---|---|---|
| REF-001 | 1 | `/security` buttons do nothing after a restart, `/cancel` or a finished wizard (`bot/security_wizard.py:793-823`) | The catch-all callback handler has a `sec_` branch (`bot/handlers.py:1420-1424`) that answers "This setup session expired. Send /security to start again." A probe with no wizard state got that reply. |

## Known limits (accepted by decision; not defects)

- A banned person on a new device and a new network is not recognized (rung E5), nor a scripted client with invented telemetry (E11).
- Rate limits and alert queues are in memory: one app process per deployment.
- A flood wait from Telegram can delay one chat's alerts by up to five minutes per message.
- A retry after a network timeout can deliver an alert twice; the buttons answer "already done".
- After a group upgrade a chat id set in the environment must be changed by hand; old alert cards work until the next restart; on-chain records keep the old chat id.
- The chat-move code uses two private hooks of python-telegram-bot (dependency held below version 23).
- A join request is lost if the process is killed or the database is down while its decision is carried out; a database error while a join request arrives still drops it. The person can ask again.
- Typing patterns: a sample between an account's first and newest attempt is not kept; 50 accounts with two patterns each can push an original out of the 100-pattern window; a replay cut to under 40 events gets the stricter 0.998 bar.
- The ban offered again on a card after a failed ban write records the account only.
- Identical machines on one address can be held for 30 days (rule R5b); 1 to 2.5 percent false typing-link holds at the Strict preset.
- Submit is about 3 ms slower than before the tuning (durability kept).

## Rounds

| Round | Lens | Raised | Survived verification | Fixed | Refuted | Pull request |
|---|---|---|---|---|---|---|
