# Goal 2: detection debugged and enhanced, thresholds tuned, fringe cases hardened, faster (owner, 2026-12-24)

Owner's words: "debug and further enhance the detection process, fine tune thresholds, and work on any fringe case hardening and speed". Branch `detection-tuning`, started from the tip of `e2e-harness` (pull request 3).

## End state (each line has the command that proves it)

1. **Debug.** Findings come from reviewers who did not write the code and are kept in the list "Goal 2 findings" below. Each fix has a test that fails on the parent commit, or the finding is listed as not fixed with the reason. Found so far (file and line in the list): an IPv6 address is hashed whole, so a person whose address changes inside their own network (normal on IPv6) is not matched by the network rules R3 and R5; a one-event typing sample and a sample without `flight` values skip both script checks (R9c); the typing duration is only what the client claims, the server does not look at the time since the precheck; a member of any other community downgrades R4a to R4b, and R6 fires on a member of another community (both let one community change outcomes in another); blocking the fingerprint script changes the id, so a banned person with an ad-blocker is not matched by R3 or R4; R3 knows only the one address stored on the ban, not the banned account's other recent addresses. Proof: `pytest -q`.
2. **Enhance.** Measured by `powershell -File scripts\balance.ps1` at the balanced preset, with new personas added before any rule changes:
   - a banned person who returns over IPv6 from the same network with cleared storage is denied (R3), as on IPv4;
   - rung E4 (another browser on the same device and network) is held, not admitted, for all four evaders, also after seven days while the ban is at most 30 days old. The device values of each browser in the simulator are taken from captures of real Chromium, Firefox and WebKit on one machine, including the values a browser hides, not invented; a hidden or missing value never counts as a match;
   - a banned person who returns with the fingerprint script blocked, same network, is held or denied, not admitted;
   - the same typing sample sent by several accounts (exact, rescaled, and with small random changes) is held from the second account on, and no two different recorded human samples in the CMU data trigger that rule. This is an exception to "no decision rests on typing rhythm alone" and is written into `tests/e2e/EXPECTATIONS.md` as such: it is evidence of a copied sample, not of who the person is;
   - the original 72 legitimate joiners: no fewer than 64 get in with no admin action, no more than 6 are held, none is denied;
   - new legitimate personas, added before the rules change and reported with before and after: an identical office computer on a banned colleague's address in another browser; the same phone model behind a carrier address that a banned person used; two privacy browsers that hide their device values behind that address; a family computer shared with a banned person's sibling; identical phones in one IPv6 /64 next to a banned one; a member of community A who joins community B with a second account in the same browser. Of these, only the ones that share BOTH the address and the device with a banned person may be held or denied, and each such outcome is stated as a cost; every other one gets in with no admin action.
3. **Tune.** A committed script reports, for typing rhythm on the CMU data, the catch rate of a returning person at a false rate of at most 3%, on tuning subjects and once on held-out subjects, for the current method and for each candidate. The candidate is picked on the tuning subjects only and the held-out subjects are scored once. The method is changed only if the held-out catch rate gains at least 10 percentage points with a held-out false rate of at most 3%; otherwise it stays and the table says so. Added on 2026-12-24 before the per-pool numbers for phones were seen: the method is also replaced where today's rule is above 3% false on held-out data and the candidate is not, while catching no more than 3 points fewer (today's rule measured 4.0% to 5.6% false with exactly 20 members). The script-detection thresholds (timing variation 0.08, 3 second floor) are checked both ways: zero recorded humans flagged, and the catch rate on scripted samples (constant timing, timing with small random changes, instant submit) reported before and after.
4. **Fringe cases.** Each has a test: non-finite, negative and absurd numbers in typing data; IPv4-mapped IPv6 addresses; two submits of one link at the same moment; timestamps that go backwards; empty and one-key samples; a profile stored before this change (no new fields) compared with a new one.
5. **Speed.** A committed benchmark seeds Postgres 16 with 50,000 profiles, 5,000 bans and 200,000 address sessions and reports the median and 95th percentile of one full decision (`check_known_bad`) and of the HTTP submit, for a stated mix of joiners that includes the slow paths (a fingerprint match, an address match with the rhythm comparison, a device-token match). Target: the 95th percentile of the slowest joiner kind is at most half of the baseline measured first; if every kind is already under 50 ms at baseline, that is recorded as "no speed work needed" and only regressions are guarded. The new rules of this goal must not raise the 95th percentile of any kind above its baseline. The page: time from opening the link to the first precheck request in a real browser (`scripts\e2e.ps1` records it per profile) is reported before and after and does not grow by more than 10%.
6. Gates: `pytest -q`, `ruff check singulr tests orchestrator scripts`, `powershell -File scripts\verify.ps1`, `powershell -File scripts\e2e.ps1` ends `E2E: PASS`, the Postgres upgrade check for any schema change, a cold review with verdict ACCEPT, the pull request merged with CI green, the final image on the VPS.

Constraints: a detection is loosened or tightened only with the legitimate and evader counts before and after; a rule change is written into `tests/e2e/EXPECTATIONS.md` first; a value the client sends never lowers an outcome; no decision rests on typing rhythm alone; tests never call real Telegram and never read `.env`; nothing of the TelcoinPoker stack is touched.

Bound: four cycles (measure, change, review, merge). The work stops after four cycles even if a target is not met; anything still open is reported as not done, with its evidence.

Audit of this goal before the start (independent reviewer): REVISE; its points are worked into the lines above. Known limits it named, accepted: a carrier that changes a phone's whole IPv6 /64 still breaks the network rules; old full-address hashes of IPv6 bans cannot be converted, so bans are matched by both the prefix hash and the old full hash.

## Goal 2 status (2026-12-24, branch `detection-tuning`, pull request 4)

End state, line by line:

1. **Debug.** Done. All 18 findings below are fixed or decided, each with a test.
2. **Enhance.** Done, measured by `scripts\balance.ps1` at balanced: IPv6 return denied (4 of 4); another browser on the banned machine held at 1, 10 and 25 days (4 of 4 each); fingerprint script blocked held or denied (8 of 8); a replayed typing sample held from the second account on (4 of 5 per kind, the first is judged on its own); original 72 legitimate joiners 64 no action, 2 with a note, 6 held, 0 denied. New legitimate personas: the ones that share both the address and the device with a banned person are held or denied (identical office computer, sibling on the family computer, identical phone on the carrier address or in one /64); the others get in. One exception stated as a cost: 1 of 4 strangers on a banned address in a community of 8 is held by a false typing link (measured rate 1 to 2.5 in 100).
3. **Tune.** Done. `scripts\rhythm_eval.ps1`: the new typing link replaces the old rule for desktop samples with hold times at every community size and for all samples with 5 to 19 members; the old rule stays for phones and samples without hold times at 20 members and up, where neither written condition was met. Script threshold 0.12 from 10 gaps, 0.08 below: zero recorded humans flagged.
4. **Fringe cases.** Done, each with a test (`tests/test_verify_hardening2.py`, `tests/test_review10.py`, `tests/test_device_profile.py`).
5. **Speed.** Partly met. `scripts\bench.ps1 --label final --compare baseline.json`, Postgres, 95th percentile: banned address with typing 127.3 ms to 50.6 ms (target 64: met). Not met: "no kind above baseline". HTTP submit went from 27.4 ms to 42.1 ms because the copied-sample check reads up to 100 samples and compares each in two ways; kinds (b) and (d) are about 1 ms above baseline (one added statement for remembered browser tokens).
6. **Gates.** `pytest -q`: 1687 passed. Ruff: clean. `scripts\verify.ps1`: ALL CHECKS PASSED (at `c65c206`). `scripts\e2e.ps1`: `E2E: PASS`, 237 rows (at `d7d8fa9`; later commits are covered by CI on the pull request). Postgres upgrade check: passed (helper run, spot-checked). Cold reviews: three rounds of REVISE, each reproduced finding fixed or written down as a limit (see below); the fourth round, on `5278dad`, is ACCEPT.

Decisions taken without asking (owner rule: never ask):
- A further ban record of an already banned account keeps its fingerprint, address and browser token as before this branch, but never a device profile.
- No address is added to or changed on an active ban record.
- Device profile limited to seven values that a capture of three browser engines showed to be equal on one machine.
- Typing thresholds designed for a 2% false rate on the tuning people.
- The copied-sample rule holds at every preset and is not chased further: it stops a lazy replay only.
- R3b: fingerprint plus address of a ban holds instead of denies when members share the fingerprint (strict still denies).
- The time zone and GPU names in the committed browser capture were replaced with neutral values because the repository is public.

Known limits (also in `docs/BALANCE.md`, "What it costs"):
- The copied-sample rule compares position by position: one event added or removed, or larger random changes, get past it. A denied attempt stores no sample.
- An operator or trusted-chat ban counts as the account's first ban, so a later ban by this chat stores no device profile; if the other ban is lifted, R5b does not cover this one.
- An identity-linked account's newer sample in this community can become "the ban's newest sample" for the typing link.
- A dropped duplicate ban's own browser token column is not handed over in a chat move (pinned by an existing test); remembered tokens are.
- A banned account that is declined without a link teaches no new browser token.
- The Postgres upgrade check used a tiny data set: index build time at production size was not measured.
- Typing numbers rest on the CMU data: one practiced password on one keyboard.

## Goal 2 follow-up (2026-12-25, branch `detection-followup`): the open items closed

The owner did not accept the open items of the status above. Targets, written before any number was measured:

1. **Copy rule (R9d).** A copy with 1, 2 or 3 key events added or removed (on top of exact, another speed, and small random changes) is found, every one in the evaluation set of `scripts\rhythm_eval.ps1`. At the same setting no pair of different recorded human samples is flagged: 0 same-person pairs and 0 different-people pairs, both capture kinds. If no setting gives both, the tolerance drops to the largest number of events for which both hold; if that is 0, the rule stays as it was and the specification line is restored. The sample of a denied attempt is found too (a pattern is kept for 7 days for every decided attempt).
2. **Speed.** `scripts\bench.ps1`, Postgres, same quiet machine, median of three runs: the HTTP submit request and decision kinds (b) and (d) are at or below the baseline of before the tuning (submit 25.6 ms median, 27.4 ms at the 95th percentile; (b) 11.7 / 12.6; (d) 10.3 / 10.8), and no other kind gets slower than the `final` numbers. A miss is reported with its numbers.
3. **Ban records.** A community's own first ban of an account that already has an operator or other-community ban carries the stored device profile. The ban's typing sample is the banned account's own; a linked account's sample is used only when the banned account left none. A duplicate ban row dropped in a chat move hands its browser token to the kept row's remembered tokens.
4. **Upgrade at size.** The schema upgrade from `a63b74e` runs on the benchmark data (50,000 profiles, 5,000 bans, 200,000 address sessions) in Postgres 16; the time of each index build and the whole start are reported, and the app answers `/health` with `db_ok: true` afterwards.
5. **Load.** A committed stress run drives the real app (own process, Postgres, the fake Telegram server) with at least 300 joiners, bans and rejoin attempts at the same time. It must show: no banned account admitted, no join request lost or decided twice, no server error, and the request times.
6. **Live sandbox.** The join, ban and rejoin run against Telegram's test servers with throwaway test accounts, by whichever route works without a key from the owner; if none does, the evidence of what was tried.
7. Gates as before: unit suite, ruff, `scripts\verify.ps1`, `scripts\e2e.ps1` ends `E2E: PASS`, balance report with the original 72 legitimate joiners no worse (64 no action, at most 6 held, 0 denied), cold review ACCEPT, pull request merged with CI green, image on the VPS.

Not changed, and why: "a banned account that is declined without a link teaches no new browser token" is not a defect (no page is opened, so there is no browser to learn); the typing numbers still rest on the CMU data.

Status of the follow-up (numbers and tables in `docs/BALANCE.md`, "Follow-up of 25 December 2026"):

1. **Copy rule.** Met with 3 events. Every edited copy found; 0 of 748,476 recorded human pairs per capture kind flagged. Added after the first cold review: an account keeps its first and newest pattern, so repeated attempts cannot push another sample out; a sample with fewer than 40 gaps counts only at 0.998 (highest recorded pair 0.9942 of 1,000,000 per length).
2. **Speed.** Met for every kind except the submit request: 28.2 / 31.1 ms against 25.6 / 27.4 (it was 39.2 / 42.1). Not taken, by decision: merging the commit that makes the spent link durable into the profile commit (about 1.7 ms), and writing the identity record after the response (about 4 ms); both would change what is durable when.
3. **Ban records.** Done, each with a test. The builder found and closed a hole in its own first version: a record written for a refusal on an existing ban would have stored a device profile the account chose.
4. **Upgrade at size.** 0.56 s in all, longest wait of another connection 0.26 s, second run changes nothing, app healthy.
5. **Load.** The run found a defect: the deny path kept its database connection while the bot action took a second one, so the pool ran dry (23 and 16 requests without an outcome, waits up to 210 s). Fixed on every decision path; 666 joiners now pass all seven invariants with 0 server errors.
6. **Live sandbox.** Not possible with throwaway accounts: Telegram disabled test accounts (login code refused on nine numbers; tdlib/td issue 3083). The driver is kept on local branch `live-sandbox`, unverified after sign-in, and is not part of this pull request.

Cold review round 1 (REVISE): the failed-write recovery crashed on a real refused write (high); one account could push a sample out of the copy window (medium); a failed ban write was listed with Decline only (low). All three fixed with tests that use a write that is really refused.

Cold review round 2 on `c8f283f`: ACCEPT, no high or medium defect; all five earlier fixes confirmed with the reviewer's own probes (writes really refused by triggers on eight tables). Its low findings: fixed in `6c0295b` (the refusal marker text defined once; an admin's ban takes a refusal record over; tests that a refused attempt write leaves the link unspent; privacy text; specification rows), or written down below.

Gates on `c8f283f`, run by the lead: `scripts\verify.ps1` ALL CHECKS PASSED (1795 passed); `scripts\e2e.ps1` `E2E: PASS`, 237 rows, 972 s; `scripts\balance.ps1` 64 of 72 with no admin action, 2 with a note, 6 held, 0 denied, every E13 kind 4 of 5 held; `scripts\stress.ps1` all seven invariants, 0 server errors; `scripts\upgrade_at_size.py` 0.57 s; `scripts\bench.ps1` three runs. After the cleanup `6c0295b`: `pytest -q` 1800 passed, ruff clean; the browser suite on that commit is CI's.

Known limits of the follow-up: an account's sample that lies between its first and newest attempt is not kept, so its replay is not recognized; 50 accounts with two patterns each can push an original out of the 100-pattern window; a replay cut to fewer than 40 events falls under the stricter short-sample bar; the ban offered again after a failed ban write records the account only, not the browser or address of the refused attempt; a join request is still lost if the app process is killed, or the database is down, while a decision is carried out or recovered; a database error while a join request arrives still drops it (as before); the copy rule's margin for two honest people who copy the same sentence rests on synthetic typists and the CMU data, not on recordings of sentence typing on phones; the load run was on a Windows development machine, not on the 1 vCPU Linux host.

## Goal 2 findings (kept as they come in)

- [x] IPv6 hashed whole: `singulr/services/hashing.py:29`, used by `singulr/api/verify.py:530,650`. Fixed in b36bcd7.
- [x] One-event sample passes submit: `singulr/api/verify.py:623`; script checks skipped: `singulr/services/keystroke_validation.py:85-90`; omitted or all-zero `flight` skips the variation check. Fixed in b36bcd7.
- [x] No server-side time since precheck: `singulr/api/verify.py:592-594`. Fixed in b36bcd7.
- [x] R4b counts a member of any community: `singulr/services/matching.py:440-449`. Fixed in a0b114c.
- [x] R6 counts a member of any community: `singulr/services/matching.py:460-470`. Fixed in a0b114c.
- [x] Fallback id discarded when the real id arrives, so blocking the script changes the id: `singulr/api/verify.py:273-275`. Fixed in b36bcd7 (reload) and 4a9fda5 (R5b holds the banned person).
- [x] R3 compares only the ban's own address: `singulr/services/matching.py:415-420`. Decision: not changed. Addresses added after the ban would let a banned account put a shared network (a campus, a carrier address) on its own ban and get strangers held or denied; the case is still held by R4a. Before the ban an account normally has one verify session, so there is little earlier data to draw on.

From the cold bug hunt (probes in the session scratch folder `hunt1`; each was run):
- [x] High: R4a/R4b counts a member of any chat (`matching.py:440`): a second account in another community turns HOLD into ADMIT+NOTE here. Fixed in a0b114c.
- [x] High: a repeat denial never stores a second device token on an existing ban row (`services/bans.py:92`): a later new account in that browser on another address gets ADMIT, expected DENY (R2). Fixed in 4a9fda5.
- [x] High: a banned person with the fingerprint script blocked, same address, ban 8 days old, gets ADMIT+NOTE (`api/verify.py:556`): the `fb_` id cannot match the stored real fingerprint. Fixed in 4a9fda5 (R5b: held).
- [x] Medium: R6 is not chat-scoped (`matching.py:460`). Fixed in a0b114c.
- [x] Medium: unshared operator and trusted-chat bans are dropped by the visibility filter (`matching.py:118`, `bans.py:59`): the banned account gets ADMIT, expected DENY (R1). Fixed in a0b114c, watcher and linked list in b36bcd7.
- [x] Medium: repeat denials never refresh the ban's address (`bans.py:92`). Decision: not changed, same reason as the R3 line above.
- [x] Medium: three holds of strangers with the same phone fingerprint in two other chats HOLD an identical-phone joiner (`matching.py:56`). Rule R10 now says: not when a member of this community shares the fingerprint. Fixed in a0b114c.
- [x] Low: `ip_velocity` counts people of other chats (`matching.py:324`), which pushed an L13 joiner to a note. Fixed in a0b114c.
- [x] Low: an innocent person who reloads with the fingerprint script now blocked is HELD for a visitor mismatch (`api/verify.py:638`). Fixed in b36bcd7.
- [x] Low, direct API only: constant key-down spacing with no `flight` or a negative `flight`, and two keys 1 ms apart, are admitted (`services/keystroke_validation.py:81`). Fixed in b36bcd7.
- [x] Read only: the rhythm pool is not chat-scoped (`matching.py:295-312`); it is also the slowest query (66% of database time in the benchmark). Fixed in a0b114c, index in b36bcd7.
- Not checked by the hunt: two submits at the same moment, Postgres-only behavior, a submit after the join request was decided, the blocklist, on-chain paths, appeals.

Speed baseline (Postgres 16, 50,000 profiles, 5,000 bans, 200,000 sessions; `cache/bench/baseline.json`): decision median / 95th percentile in ms: clean newcomer 11.7 / 18.9; shared fingerprint of a ban 11.7 / 12.6; banned address with typing 98.8 / 127.3; member's device token 10.3 / 10.8. HTTP precheck 17.7 / 19.0, submit 25.6 / 27.4. Target: the banned-address kind at 64 ms or less at the 95th percentile.

Not doing: account-age estimates from Telegram user ids (Telegram does not document that ids grow with time, so a rule on it would rest on field knowledge); paid fingerprint or IP-reputation services; vendoring the fingerprint library into this public repository without checking its license.

---

# Goal 1: tested end to end, attacked, hardened, easy for admins (owner, 2026-12-24)

Owner's words: "fully test this bot, end to end, multiple times on mobile and PC, improving and fixing all issues and bugs so it works flawlessly and can be deployed by any admin on any telegram server. you must use all your logic, multiple test and attack/spoofing vectors, and harden. above all else, finding a balance of detection and ease of use for admins is the most important. Do not stop until completed".

## End state (revised after a cold audit rejected the first version)

"Admitted" always means the fake Telegram server shows the user as a member of the chat, never only that the page said so.

1. **The harness is honest.** `powershell -File scripts\e2e.ps1` exits 0 and ends with `E2E: PASS`, three runs in a row, and the same suite runs in CI.
   - The app is not patched: it runs as its own process (uvicorn), with the bot polling a fake Bot API server through a `TELEGRAM_API_BASE_URL` setting.
   - Every refusal the fake server makes carries the sentence from https://core.telegram.org/bots/api that justifies it. A refusal that rests on field knowledge instead is marked as such. A method or field the fake does not know fails the run.
   - Admin buttons are pressed only if the bot sent them to a chat that admin can see.
   - The run writes one row per journey and device profile to a results file and fails on a missing or skipped row.
   - One full run uses Postgres (the production database).
2. **Devices.** Real browser engines through Playwright: desktop Chromium, desktop Firefox, Android Chromium, iPhone WebKit. Mobile profiles type through input events without key events, as a soft keyboard does.
3. **Journeys**, each on every profile: join request to member, in a supergroup and in a broadcast channel; held then Approve; held then Deny & Ban; `ADMIT_FAILED` then retry; expired link; reused link; restart of the app while a join request is waiting.
4. **Admin ease.** A scripted admin who reads only what the bot sends finishes the install (add the bot, rights, `/setup`, `/security`) without a document. Every held or blocked user produces exactly one alert that carries the buttons needed to act on it. A missing right or a missing alerts chat is reported to the admin in words that say what to tap. No admin action is needed for a legitimate joiner.
5. **Any server.** Two communities with hostile admins: neither can ban in, read alerts of, or take over the other. A clean host installed by following `docs/DEPLOY_SHARED_HOST.md` (already done once on the VPS; repeated with the final image).
6. **Evasion ladder and attack suite.** Before the first run, `tests/e2e/EXPECTATIONS.md` states for each rung and each vector the expected engine decision, the Telegram state and the admin message. The list is the one in the first version of this goal plus the audit's additions (see "Audit findings to verify").
7. **Balance table**, printed by `scripts\balance.ps1` and kept in `docs/BALANCE.md` with the before and after numbers:
   - at least 20 banned members who have stored device, rhythm and writing profiles, at every preset and with no wizard run;
   - at least 60 legitimate joiners arriving in one burst through fake-server join requests: identical phone models that are different people, two people on one home IP, many on one carrier IP, no username or photo, slow and fast typists;
   - typing timings come from recorded human data (the CMU keystroke benchmark), not from a generator tuned by the author;
   - the fixture set used to choose a threshold is fixed first, and a held-out set is scored once afterwards;
   - emulated fingerprints are not individually faked: two identical phones get whatever the page really computes.
   - Target: every legitimate joiner becomes a member with zero admin actions at the default preset; no evader on a covered rung becomes a member without an admin; uncovered rungs are named.
8. `powershell -File scripts\verify.ps1` passes, CI is green, every change reached `master` through a pull request, and each pull request body names its cold review verdict.
9. The VPS runs the final image: `docker inspect singulr-app-1 --format '{{.Config.Image}}'` on the host names the final commit, and `/health` answers `db_ok: true`.

## What this cannot prove, and the stand-in

- A physical phone and live Telegram are not available to the agent. Stand-ins: device emulation in real browser engines and a fake Bot API bound to the documentation. One live walkthrough by the owner (`docs/PHASE_A_CHECKLIST.md` section 7) stays the last proof.
- Every signal the verify page sends is supplied by the client. A person who scripts the API with invented telemetry, a new account and a new IP cannot be told apart from a new member. The table reports that rung as not covered.

## Constraints

- A detection is loosened only with the legitimate and evader counts before and after. A test that fails on a real defect leads to a fix in the app, not to a softer assertion.
- Tests never call the real Telegram API and never read `.env`.
- Nothing of the TelcoinPoker stack is touched.

## Bound

A cycle is: run the suites, triage, fix, cold review, merge. After six cycles, anything still open is reported as not done, with its evidence.

## Cycle log (branch `e2e-harness`)

- Cycle 1: rule table, FLAG admits with a note, rhythm demoted, bot-side and API-side fixes. Balance 1 of 72 to 66 of 72. Cold review rejected the engine commit; findings fixed.
- Cycle 2: one ban record per community, a ban covers one account, Telegram-made bans learned, admin install from the bot's own messages (bot-made invite link, rights check, four-tap wizard). Cold review rejected (a forged attach button took over another community); fixed in `191718a`.
- Cycle 3: third review rejected (a waiting joiner's alert could be dropped; admins could act on strangers); fixed in `c585ce3`. Operations slice: tests no longer load `.env` or the developer database, truthful `/health`, logs without tokens, clear start-up errors, clean-up job, non-root container.
- Cycle 4: fourth review rejected (anyone could stall the bot; held people missing from `/held`). Two root causes fixed instead of more patches: a profile is one person on one device type in ONE chat (`fdf6737`, with a migration proved on a real Postgres 16 upgrade from the `master` schema), and admin alerts are sent by a background sender (`bea1cd3`). Fifth review: no tenant or stall defect left; rejected on visibility of waiting people (see open items).
- Browser suite (in its own worktree): 149 rows on five browser profiles, 136 passed on `191718a`. The 13 failures were five app defects (no appeal path, used-link text, oversize bodies accepted, per-network limit hitting carrier addresses, "You're in!" for a muted member), now in work, and test problems, fixed.

- Cycle 5: browser-found defects fixed (`896dc13`: `/appeal`, used-link text, 64 KB body cap, per-address limit only without a valid link, no restriction of people who only asked to join). Waiting people became stored state with a reminder digest (`3616d0e`). Sixth review: no critical defect; two high findings (the bot lifted mutes it had not set; the 14-day close dropped a person when the decline failed) and three medium, all fixed (`5aeaf19`, `98c63e3`, `17c1a66`).
- Cycle 6: sign-off review of the last fixes: ACCEPT, no critical or high defect. Its medium and low items were fixed anyway (`5010dd3`): nobody is told they are in before they are in, `/start` only in private, the 14-day close checks bans. The browser suite's last full run (on `896dc13`) had one app defect left, an admin's Approve telling the joiner nothing; fixed in the same commit.

Done since the fifth review:
- [x] A waiting person is stored state: `/held` lists held people of any age, people who could not be sent a link, people who asked while the bot was down, and pending appeals; unannounced waiting people get a reminder digest; a request older than 14 days is declined with a message.
- [x] The sender retries network errors and waits out flood answers; the link DM is retried once on a short flood wait.
- [x] The primary chat is only the configured one, never guessed.
- [x] Postgres: the constraint swap runs only when the old constraint exists (read-checked; the upgrade test ran on the commit before this guard and is rerun on the final code).
- [x] `docs/BALANCE.md`, README, "Where things live" map in `CLAUDE.md`.

- Cycle 7 (past the six-cycle bound, because a live run found defects the fake server could not): one-chat install (`0f4f5d2`). Then an admin-side walkthrough against real Telegram, in Telegram Web, with three test groups. It found that promoting a bot upgrades a basic group to a supergroup with a new id, which left the install stuck; the bot now follows the move (`cf3eee3`, `cbd21ba`). Also from the live run: a second chat can be protected (`0d63264`), the rights steps name each switch once (`53db0cb`). Eighth review: ACCEPT; its medium and low items fixed (`91dd970`), together with a browser-suite finding (a ban with Ban Users turned off recorded nothing and told the admin nothing). Last install polish (`253980b`): "protected" is said only when the invite link exists, the link is sent by itself once the right is turned on, and no role question is asked while a group is being upgraded. Confirmed live on `253980b`: one message with one working join-request link after the promotion.

Done in cycle 7:
- [x] One-chat install: the guide asks for one chat; alerts group and log chat are optional.
- [x] Postgres upgrade test rerun on `53db0cb`: old schema upgrades without error, twice, rows kept, upgraded equals fresh, app boots with `db_ok: true`.
- [x] Balance simulator on the final code: unchanged from `docs/BALANCE.md` (64 of 72 with no admin action at the default level, 2 with a note, 6 held, none refused).

Still open:
- [ ] Browser suite on the final code: three passing runs in a row (the suite takes about ten minutes on eight shards), then its branch merged here.
- [ ] `scripts\verify.ps1`; pull request with the review verdicts; CI including the new `e2e` job; merge; final image on the VPS.
- [ ] Owner: joiner-side live walkthrough with a second Telegram account (`docs/PHASE_A_CHECKLIST.md` section 7). It needs the public address and the bot token on the VPS.

Known limits after the sign-off review (not fixed, by decision):
- A banned person on a new device and a new network is not recognised (rung E5), nor a scripted client with invented telemetry (E11).
- Rate limits and the alert queues are in memory: one app process per deployment. A second worker would need a shared store.
- A flood wait from Telegram can delay one chat's alerts by up to five minutes per message; the stored waiting list and the reminder cover a lost alert.
- A retry after a network timeout can deliver an alert twice; the buttons answer "already done".
- Whether Telegram lets a current member send a join request, and the exact error text for a vanished join request, rest on field knowledge, not documentation.
- After a group upgrade: a chat id set in the environment (`CHANNEL_ID` and the like) must be changed by hand (the bot logs which variable); old alert cards work until the next restart, after which the admin is pointed to `/held`; on-chain ban records keep the old chat id.
- The chat-move code uses two private hooks of python-telegram-bot, so the dependency is held below version 23.

## Audit findings to verify (each gets a failing test first; none is confirmed until then)

Detection that may hit innocent people:
- [x] Rhythm similarity is a cosine of all-positive vectors, so unrelated typists may score above the 0.92 auto-deny line (`services/keystroke.py:30`). Checked against recorded human data. Confirmed on recorded data and fixed (cycle 1): rhythm is supporting evidence only.
- [x] `FLAG` holds the user (confirmed by reading `bot/handlers.py:786`), and any single factor gives `FLAG`: a second person on one IP in 24 hours, or 10 joins in 5 minutes (`services/matching.py:213,243,580`). Fixed (cycle 1): FLAG admits with a note; single weak factors admit.
- [x] Identical phones may share a fingerprint, so one ban blocks a phone model and a second member with the same phone is held (`services/matching.py:264,305`, `static/verify.js:188`). Confirmed and fixed (cycle 1): rules R3, R4a, R4b, R7.
- [x] Three links a day; one chat's link cancels another's (`services/tokens.py:14,35`). Fixed (cycle 1): five links per chat per day; links are per chat.
- [x] Rate limits and server errors show "Account restricted" on the page (`static/verify.js:92`). Fixed (cycle 1).

Evasion and attack:
- [x] Precheck `BLOCK` sends no alert, records nothing and leaves the join request open (`api/verify.py:313`). Fixed (cycle 1).
- [x] A client-sent low confidence turns a fingerprint `BLOCK` into `PENDING` (`services/matching.py:272`). Fixed (cycle 1): confidence is ignored.
- [ ] Changing `device_type` or the capture method defeats rhythm matching (`services/keystroke.py:83`).
- [x] Empty keystrokes and omitted `env_flags` skip those checks (`api/verify.py:81,341`). Fixed (cycle 1): both are required.
- [x] A visitor-id mismatch skips all ban checks (`api/verify.py:384`). Fixed (cycle 1): both ids are checked.
- [ ] Bans made in Telegram's own interface are never learned (`bot/handlers.py:680`).
- [x] Admin-approved `FLAG` users get no profile, so a later ban stores only a hash of the user id (`api/verify.py:453`, `bot/handlers.py:550`). Fixed (cycle 1): held evidence is kept.

Tenants:
- [x] One community's "Deny & Ban" bans across all communities by default (`bot/handlers.py:444`, `services/matching.py:99`). Fixed (cycle 1): rule R10, never a deny.
- [ ] Forged `chatattach_` data can take another community's alerts group (`bot/chat_setup.py:888`).
- [ ] `/start` lists every community's channel; strangers can generate admin alerts (`bot/handlers.py:110`).

Admin experience:
- [ ] No command bans an approved member; approval messages have no Ban button (`services/telegram_actions.py:627`).
- [ ] Alerts-group `FLAG` cards lack Approve and Deny (`services/telegram_actions.py:546`); with no alerts group, held users vanish silently (`:522`).
- [ ] "Flag only" in the wizard says verification proceeds, but `FLAG` holds (`bot/security_wizard.py:223`).
- [x] A failed link DM tells nobody (`bot/handlers.py:240`). Fixed (cycle 1): the admins get one alert.
- [ ] A restart drops join requests that arrived while the app was down (`main.py:47`).
- [x] Markdown in DMs breaks on chat titles with `_` or `*`. Confirmed by the browser harness and fixed (cycle 1).

Found during cycle 1 (not in the audit):
- [x] A verified supergroup member stayed restricted (not every permission was passed).
- [x] The admitted and denied DMs were sent after Telegram closes the messaging window.
- [x] Constant timing was accepted when the client named the other capture method.
- [ ] Banning one account banned every member with an identical phone (identity clusters on fingerprint). In work, cycle 2.
- [ ] One ban record per fingerprint for the whole deployment, so a second community's ban was not stored. In work, cycle 2.
- [ ] The page's first check uses a weak fallback id shared by many people. Handled as a weak fingerprint (cycle 1); chain and cross-community use in work, cycle 2.
- [ ] The bot never creates the join-request invite link; the admin must know to make one. Cycle 3.
- [ ] With no `/security` run, alerts go to the log chat even when an alerts group is attached. Cycle 3.

Balance at the default policy (simulator, 72 legitimate join attempts): 1 admitted with no admin action before, 66 after cycle 1. The other 6 share a phone model with a banned person (rule R4a).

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

## Chain: Readme option for admins (owner, 2026-12-30)

Owner's words: "ok make this a readme option for admins", about a short summary of what the bot does for admins. Branch `feature/admin-readme`, stacked on pull request 18 (`feature/admin-guide-and-group-setup`).

1. Carry the four-file fix that sat uncommitted in the main working copy (the "Other commands" heading that 17 browser tests wait for, the new install pitch and its test). Gate: `python -m pytest tests/test_admin_install_guide.py -q`. Result: `4 passed in 0.34s`.
2. Builder adds the `/readme` command, the Readme button under `/help`, the guide line and the specification sentence. Gate: `python -m pytest -q` and `ruff check singulr tests orchestrator scripts`. Result, run by the main session after the review fixes: `2442 passed, 1 skipped, 263 warnings in 320.78s`; `All checks passed!`.
3. Main session runs `powershell -File scripts\verify.ps1`. Not run as a script: the worktree has no `.venv` or `node_modules` of its own. Its two Python steps are the result under step 2, run with the main copy's interpreter from the worktree. Its two contract steps are left to the `verify` job in CI; no contract or schema file changed (`git diff --name-only HEAD -- contracts hardhat.config.js package.json singulr/models.py singulr/db.py` lists none).
4. Cold review of the diff. Gate: no blocker. Result: first round REJECT with no blocker and eight findings. Fixed: the Readme button answers only in a private chat; four sentences of the summary that claimed more than the specification; the `/readme` rows in `README.md` and `tests/test_no_stall.py`. Left for the owner, because the text came from the owner's other session: "two buttons" in the install pitch (the hold card has three), and three disclosures no longer in the first message an admin sees (consent, a match cannot prove identity, direct joiners skip the check).
   Second review round, after the fixes: ACCEPT.
5. Pull request. Gate: `gh pr checks <n>` shows `e2e` and `verify` pass. Result for pull request 20 on commit `4f7c938`: `e2e pass 33m27s`, `verify pass 4m48s`.
6. Merge. Gate: the CI run on `master` for the merge commit succeeds. Result: pull request 20 merged as `aa7dd60`, which also closed pull request 18 as merged; run 52894117565 on `aa7dd60` ended `completed success` (`verify success`, `e2e success`).
7. Deploy to the live bot, as the owner asked ("push everything to the live bot"). Gate: `/health` reports `ok` and the poker stack's health checks are unchanged. Result, 2026-12-31 04:06 UTC: image `singulr:aa7dd60` built on the PC, loaded on the host with the same image id, `SINGULR_IMAGE` set, and only the app container recreated from `deploy/docker-compose.tunnel.yml`. `/health` on the host: `"status":"ok"`, `"db_ok":true`, `"bot_running":true`. `scripts\smoke-deploy.ps1` against the public address: `ALL SMOKE CHECKS PASSED`. Poker stack before and after: all eight containers up, `healthz 200`, `readyz 200`. The image before was `singulr:ece9173` (the tip of pull request 18, deployed earlier that day); the settings from before are in `.env.bak-ece9173` on the host for a rollback. Not checked: nobody sent `/readme` to the live bot from a Telegram account.

## Chain: operator dashboard and action log (owner, 2026-12-31)

Owner's words: "i want some sort of way to view an admin dashboard for this that will show what servers the bot is active on, the latest actions it took on that server, and a full log of the actions on that server. is that possible?" Branch `feature/operator-dashboard`, cut from `master` at `7c8d595`, in the working copy `Telegram-bot-dashboard-wt`.

Defaults taken, for the owner to change:

- The dashboard is the `/dashboard` command in the operator's private chat with the bot, not a web page. Reason: the public gateway (`deploy/worker.mjs`) passes only the verification page and two posts, and `tests/worker.test.mjs` pins that the operator API answers 404 through it. A web page would open that gateway to member names.
- Only the account in `ADMIN_TELEGRAM_ID` gets an answer. Group admins get nothing new.
- A new table `action_log` holds one row per action. It starts empty: earlier admits and holds were never stored, and earlier bans are not copied in (the chat screen shows the count of active bans from the `bans` table instead).
- Rows are deleted after 365 days by the daily clean-up.
- Writing a log row is best effort: a failure is logged and never stops the action itself.

Steps. Each builder runs on `model: sonnet`, one at a time, in this working copy. Tests run with the main copy's interpreter from this folder.

1. Builder: table `action_log`, the recorder `singulr/services/action_log.py`, the clean-up rule, the chat-move column, and a row for each action about a person (admitted, flagged, held, denied, approved, declined, banned, unbanned, appeal filed, appeal refused, expired). Gate: `python -m pytest tests -q -x -k "action_log"` passes and `ruff check singulr tests` is clean, then the main session reruns both and reads the diff. Result, rerun by the main session after one round of four fixes: `36 passed, 2443 deselected, 8 warnings in 2.70s` and `All checks passed!`. The fixes: a removal Telegram refuses is logged `held`, not `denied`; choosing a category for an existing ban writes no second `banned` row; automatic reasons are stored as the cards word them; a test for the flag that prevents a double `held` row.
2. Builder: a row for each action about a chat (bot added, bot removed, rights changed, protection turned on, alerts or log chat set, chat moved, settings changed, set-up removed). Gate: same two commands, rerun by the main session. Result, rerun by the main session after one round of three fixes: `53 passed, 2443 deselected in 3.67s` and `All checks passed!`. The fixes: `rights_changed` is written only when the status or the needed rights really changed; the reason for an alerts or log chat no longer speaks as the bot; the slice 1 test of a chat move now expects the `chat_moved` row. Known gaps, accepted: a bot added again while its old set-up row still exists writes no `bot_added`; a chat that stops being an alerts or log chat writes no row.
3. Builder: the `/dashboard` command and its buttons, the specification text, the terms and privacy text, and the docs. Gate: `python -m pytest tests -q -x -k "dashboard or action_log or setupbtn or no_stall"` passes and ruff is clean, rerun by the main session. Result, rerun by the main session: `191 passed, 2358 deselected in 42.93s` and `All checks passed!`.
4. Main session: the whole unit suite, `python -m pytest -q`, and `ruff check singulr tests orchestrator scripts`. Gate: zero failures, ruff clean. Result on `10a3c89` (three slices): `2548 passed, 1 skipped in 302.29s`, `All checks passed!`. Result on `b92ea19` (after the first review's fixes): `2563 passed, 1 skipped in 302.84s`, `All checks passed!`. The run on the final commit is under step 5.
5. Cold review of the whole diff by `adversary`. Gate: no blocker left open. Round 1 on `10a3c89`: REJECT, no blocker, five major and eight minor findings. Fixed in `b92ea19`: `held` rows for late and undeliverable requests and for a card ban that could not be removed; `approved` for a waiting person already in the chat; `unbanned` for refusals the bot lifts for other accounts; the operator's unban logging made best effort; an operator's typed reason scrubbed; alerts and log chat lines taken from the bot's own resolvers; alerts and log chats with rows of their own listed; reordering characters stripped; two more CSV prefixes guarded; three specification sentences narrowed; the privacy text names the admin's name and id. Round 2 on `b92ea19`: REJECT narrowly, no blocker and no major; each round 1 fix confirmed by undoing it and seeing its test fail; six minor findings, of which two are code (a second tap to ban wrote rows again; a hold recovered at start-up wrote no row) and four are specification sentences. Not done, by decision: old `dash_` buttons are not rewritten after a chat moves; no test makes the rollback in `_record_unbanned` matter. The six round 2 findings are fixed in `119e1d1`; the main session read that diff and did not run a third review round. Whole unit suite on `119e1d1`: `2569 passed, 1 skipped in 296.44s`, `All checks passed!`.
6. Pull request. Gate: `gh pr checks <n>` shows `e2e` and `verify` pass. Result for pull request 22 on commit `c12b83c`: `e2e pass 34m30s`, `verify pass 4m11s`.
7. Merge. Gate: the CI run on `master` for the merge commit succeeds. Result: pull request 22 merged as `c160135`; run 53012899965 on that commit ended `completed success` (`verify success`, `e2e success`). The live bot still runs image `singulr:aa7dd60`.

8. Deploy, added when the owner said "add and deploy" on 2026-12-31. Gate: `/health` reports `ok`, the table `action_log` exists, and the poker stack's health checks are unchanged. Result, 2026-12-31 18:47 UTC: image `singulr:c160135` built on the PC, loaded on the host with the same image id (`49149d1156d2`), `SINGULR_IMAGE` set, and only the app container recreated. `/health` on the host: `"status":"ok"`, `"db_ok":true`, `"bot_running":true`; restarts 0; error lines in the app log 0. The live database has `action_log` with `action_log_pkey`, `ix_action_log_at` and `ix_action_log_chat_at`, 0 rows. `scripts\smoke-deploy.ps1` against the public address: `ALL SMOKE CHECKS PASSED`. Poker stack before and after: all eight containers up, `healthz 200`, `readyz 200`. The settings from before are in `.env.bak-aa7dd60` on the host. Found, not fixed: `ADMIN_TELEGRAM_ID` is empty on the host, so `/dashboard` answers nobody until the owner names the operator's account. Not checked: `/dashboard` from a real Telegram account.

## Chain: five debugging rounds (owner, 2026-12-31)

Owner's words: "once completed use /deep-bug-hunt and other debugging to run 5 rounds of debugging. be thorough and do not fix something you already have a fix for unless it somehow breaks again. double check your work, and use subagents to execute the coding while you handle the architecture design and theorycrafting." Branch `fix/debug-rounds`. Scope: commits `9286281..c160135` first (pull requests 18, 20 and 22), then wider.

How a round runs: the main session writes the hypotheses; read-only hunters on `model: sonnet` trace them and must give a concrete trigger for each finding; the main session judges each finding against the deep bug hunt bar (a real trigger and real impact); a builder on `model: sonnet` makes each accepted fix with a test that fails without it; the main session reads the diff and reruns the round's gate. At most two workers at a time: this PC is short of memory. A fix made earlier in this session is not redone unless a check shows it broken.

1. Round 1, deep bug hunt on the recent commits. Hypotheses: (a) a log row is written through a second database connection while the caller still holds one, so 15 concurrent handlers could wait on each other until the pool times out; (b) the new code at the top of `on_my_chat_member` can raise for a membership kind that has no rights fields and stop the install flow; (c) the install recovery of pull request 18 can attach a set-up to the wrong person or chat; (d) the dashboard's file and screens fail against a real Bot API call path that mocks hide. Gate: each finding has a trigger and a verdict; accepted fixes pass `python -m pytest tests -q -p no:warnings -k "<their tests>"` and ruff. Result: **no critical bug; all hypotheses refuted.** Two hunters, twelve hypotheses. (a) refuted: all 29 `record_action` call sites write through their own session and none runs while the same task holds a connection in a transaction; a pytest plugin that flags a write made while another session of the task is in a transaction saw 0 findings over 424 writes in 34 test files, with a positive control flagged. (b) refuted: the real `on_my_chat_member` called with real `telegram` objects over 2880 combinations of chat type, stored row, old and new member class and sender: `calls ok 2880 of 2880 raised 0`. (c) refuted by reading: every button that carries a chat id asks Telegram about the presser at the press; `/start` reads no payload. (d) refuted: home screen 1041 UTF-16 units and 9 buttons at 1000 chats, full log page 3925 units, longest `callback_data` 50 bytes, a 10,000 row file of worst-case rows is 36.5 MB (limit 50 MB) at a peak of 299 MB of memory. On a real Postgres 16: the four read helpers run for a chat id and for no chat; the clean-up removed exactly the 8 old rows of 13; moving a chat twice wrote one `chat_moved` row; a NUL character or an out-of-range integer loses only the log row, never the action. No account passes the operator check while `ADMIN_TELEGRAM_ID` is empty. Watch items, no trigger shown: the `session=` branch of `record_action` has no caller and would store its row at the caller's commit, outside the `try` (decision: remove it in round 4); a worst-case file export peaks near 300 MB (round 3 measures a realistic one against the host's free memory); `/setup` sent in the settings' primary chat, when it has no role row, creates a pending row (join requests there are still handled, `handlers.py:1074`; the live host has no primary chat); a dashboard button from before a group upgrade shows an empty chat (known). The help text's length is already pinned by `tests/test_admin_install_guide.py:155`.
2. Round 2, flows end to end. Drive whole flows through a real bot application against the fake Bot API and compare the action log with what really happened, row by row. Gate: the scenario tests pass, and every mismatch found is fixed or recorded with a reason. Result: `tests/test_action_log_flows.py`, 12 flows through `app.process_update` and the HTTP API (install, joins, holds, bans and their category, appeals, Telegram-made bans, operator bans, a group upgrade, removal, the dashboard screens and file). Main session's rerun: `12 passed in 8.68s`, ruff clean. **No mismatch**: 3 `banned` rows for 3 ban records, 3 `unbanned` rows for 3 lifted records, approvals match the approve calls person for person, every row under the protected chat and under the new id after the upgrade, the screens and the file list the table's rows in the table's order, and no address, hash or token in any reason, screen or file. Not covered by these flows: `expired`, holds interrupted by a restart, a refused removal. Noticed, both older than this chain and as the specification has them: a one-tap Deny & Ban is stored with category "other" and its category cannot be chosen afterwards; a ban through the operator's API does not remove a current member.
3. Round 3, real Postgres and load. Run the new table, queries and clean-up on Postgres 16, and the repo's load run (`scripts\stress.ps1`), which is the test for hypothesis (a). Gate: the load run's seven invariants pass with 0 server errors, and the dashboard queries return the same on Postgres as on SQLite. Result: the load run gained an eighth invariant in `ab3e3a4`, "I8 the action log matches what happened" (per joiner: `admitted` + `flagged` + `approved` rows equal the approve calls; `banned`, `denied` and `held` rows as the joiner's kind requires; no person row under a chat that is not protected; the table is not empty). `powershell -File scripts\stress.ps1` on `ab3e3a4`, Postgres 16: `stress_exit=0`, 666 joiners across 3 chats, 345 verifying at once, 1935 requests answered, `Admin actions that did not work: 0`, `Tracebacks by exception and place: none`, app peak memory 334 MB, **PASS I1 to I8**. The read helpers, the clean-up rule and the chat move on a real Postgres are under round 1.
4. Round 4, failure injection. Run the whole unit suite twice more: once with the log writer made to fail, once with it made to do nothing. Any test that changes result shows a flow that depends on the log. Then Telegram errors and hostile input at each new call site. Gate: both runs show no changed result outside the action log's own tests. Result on `36fb6f4`, with a pytest plugin kept outside the repository that replaces `singulr.services.action_log._add`. Every write made to fail: `75 failed, 2543 passed, 1 skipped in 308.88s`; the 75 are 37 in `test_action_log.py`, 16 in `test_action_log_chats.py`, all 12 in `test_action_log_flows.py`, 9 in the three `test_dbg_r12_*` files (they read log rows) and `test_chat_migration.py::test_a_chat_named_only_by_the_database_is_not_logged` (it asserts that no error line was logged, and the injected failure logs one). **No flow changes its outcome when the log cannot be written.** Every write slowed by 50 ms: `2618 passed, 1 skipped in 358.82s`. The second mode was changed from "do nothing" to "slow", because a write that does nothing is the same as one that fails. The unused `session=` mode was removed in `5062fec` (slice D below).
5. Round 5, wider sweep and confirmation. Deep bug hunt on the code next to the recent commits, a cold review of every fix from rounds 1 to 4, the live app's log since the deploy, and the whole suite. Gate: `python -m pytest -q` with zero failures, ruff clean, no finding above the bar left open. Result: the wider hunt and its three fixes, the cold review, its rejection of one fix and the re-review that accepted the correction are under "Findings of the wider hunt" below. Whole unit suite on `15fd823`, the final product files: `2626 passed, 1 skipped in 322.91s`, `ruff check singulr tests orchestrator scripts`: `All checks passed!`. Load run again on `74462d0` (the fixed ban steps under load, Postgres 16): `stress_exit=0`, 666 joiners, `Admin actions that did not work: 0`, `Tracebacks by exception and place: none`, app peak memory 330 MB, PASS I1 to I8. The live app, 49 minutes after the deploy: `singulr:c160135`, healthy, 0 restarts, 29 INFO lines, 0 warnings, 0 errors, 0 tracebacks, 0 rows in `action_log` (nothing has happened in a protected chat yet), 83 MiB of a 400 MiB limit.
6. Pull request, CI, merge. Gates as in the chain above. Result: pull request 24 on commit `abfb056`: `e2e pass 35m57s`, `verify pass 6m7s`; merged as `dc948a3`; run 53033378140 on that commit ended `completed success` (`verify success`, `e2e success`). Pull request 23 (the records of the dashboard chain) merged as `c63e6b1`; run 53025753477 ended `completed success`. Not deployed: the live bot still runs `singulr:c160135`, which has the three defects.

### Findings of the wider hunt (round 5, started early) and their fixes

The hunt refuted four hypotheses with probes: the bot's own bans and unbans do not echo into records (`handlers.py:2099`, `2113`); two admins on one card run one after the other under `account_lock`; a verification link is claimed by one conditional update; the operator API answers 503 with no key configured and 401 for a wrong one on all six routes. It confirmed three defects. None is in the action log or the dashboard.

- **F1, a removal by another bot is recorded as a ban.** `on_chat_member` in `singulr/bot/handlers.py` counts a `member -> left` change made by anyone whose status is administrator, which includes another admin bot (a captcha or moderation bot that kicks with `unbanChatMember`). Effect: an active ban, an announcement, and the person's next request declined, with no human ban. Against the owner's rule (only a human admin's removal counts). Came in with `8bfbd47` (2026-12-30); live. Fix slice A. Write list: `singulr/bot/handlers.py`, `tests/e2e/EXPECTATIONS.md`, `tests/test_dbg_r12_removals.py`. Model sonnet. Gate: `python -m pytest tests/test_dbg_r12_removals.py tests/test_action_log_flows.py -q` and the files that drive `on_chat_member`.
- **F2, a ban whose removal never ran leaves the person unlisted.** In the Deny and Ban steps the ban is committed (and the waiting row deleted) before the announcement, the message to the person and the removal. A process that stops in between leaves a banned member in the chat with no row for `/held`. Older than this chain. Fix slice C (after A, same file). Write list: `singulr/bot/handlers.py`, `singulr/services/waiting.py`, `tests/e2e/EXPECTATIONS.md`, `tests/test_dbg_r12_interrupted_ban.py`. Model sonnet.
- **F3, the 14-day clean-up drops a banned person who is still in the chat.** `_record_let_in` in `singulr/services/retention.py` ends the wait of anyone who is in the chat and banned, which includes a person the bot could not remove. Against `EXPECTATIONS.md` line 154. Older than this chain. Fix slice B (parallel with A). Write list: `singulr/services/retention.py`, `tests/test_dbg_r12_cleanup.py`. Model sonnet.
- **Hardening, slice D** (parallel with C): remove the unused `session=` mode of `record_action`. Write list: `singulr/services/action_log.py`, `tests/test_action_log.py`. Model haiku.

Results. Slice A, commit `89b5482`: one added condition in `on_chat_member` (`not change.from_user.is_bot or change.from_user.id == ChatID.ANONYMOUS_ADMIN`) and three sentences in the specification. Its test failed before the fix (`assert [<Ban>] == []`, 2 failed) and passes after; main session's rerun of `tests/test_dbg_r12_removals.py tests/test_action_log_flows.py tests/test_dbg_r2_bans2.py tests/test_ban_publishing.py tests/test_dbg_r8_setupbtn.py`: `92 passed in 34.57s`, ruff clean; the builder's wider run: `519 passed`. Slice B, commit `fa95cf6`: `_record_let_in` keeps a `not_removed` row of a banned person who is in the chat. Its test failed before the fix (`assert [] == [(4001, 'not_removed')]`, 2 failed) and passes after; main session's rerun of `tests/test_dbg_r12_cleanup.py tests/test_dbg_r2_cleanup.py tests/test_waiting.py tests/test_waiting_gaps.py`: `69 passed in 3.78s`.

Slice C, commit `36fb6f4`: `mark_refusing` in `singulr/services/waiting.py` turns the person's waiting row into a refusal in progress on the caller's session, and the `deny_` and `ban_sev_` steps call it before `persist_ban`, so the row and the ban are stored by one commit. Its stop tests failed before the fix (`assert [] == [(5004, 'not_removed')]`; 6 failed, 6 passed) and pass after; main session's rerun of `tests/test_dbg_r12_interrupted_ban.py tests/test_action_log_flows.py tests/test_ban_callback.py tests/test_waiting.py tests/test_waiting_gaps.py tests/test_dbg_r12_cleanup.py tests/test_dbg_r12_removals.py tests/test_ban_scoping.py tests/test_join_inbox.py`: `144 passed in 26.76s`, ruff clean; the builder's wider runs: `546 passed` and `721 passed`. A refused removal now stores the person's name on the row (it was empty). Still so, by decision: an ordinary exception between the ban and the removal leaves the row hidden until the next start, which then lists it; a stop after a successful removal but before the row is dropped lists a person who is already gone. Slice D, commit `5062fec`: the `session` parameter of `record_action` is gone; main session's rerun of `tests/test_action_log.py tests/test_action_log_chats.py tests/test_dashboard.py`: `118 passed in 5.35s`. A probe by a builder created a scratch `singulr.db` in this working copy (ignored by git, never read); the main working copy's file is untouched.

Cold review of the four fix commits (round 5): REJECT, one blocker and one major, both in `36fb6f4`; the other three hold. Undoing each fix in an exported copy made its tests fail: `89b5482` 2 failed, `fa95cf6` 2 failed, `36fb6f4` 6 failed, `5062fec` 1 failed. The blocker was an error in the main session's design: only Deny & Ban listed a person Telegram refused to remove, the Ban flow never did, so in the Ban flow the new marker stayed hidden; after the admin removed the person by hand, the 14-day clean-up told the banned person their request had timed out and wrote an `expired` row, or the next start listed them falsely. Slice E, commit `15fd823`, corrects it: the Ban flow lists a refused removal as Deny & Ban does (helper `_list_not_removed`); a `try/finally` in both steps turns the marker into a `not_removed` listing when a step fails while the bot runs on; no marker when only a category is chosen for a ban made in Telegram; the Ban flow's `banned` row is written only when the chat had no ban of its own on the person (a repeated tap wrote a second row before). All 8 new test cases failed on `36fb6f4` and pass now; main session's rerun of nine files: `228 passed in 67.22s`, ruff clean; the builder's wider run: `631 passed`. Two specification sentences were tightened to what the code does. Left as they are: a database error inside `record_waiting` or `remove_waiting` (both swallow it) can leave a marker until the next start; a stop after a successful removal but before the row is dropped lists a person who is gone.

Re-review of `15fd823` by the same reviewer: ACCEPT, 0 blockers, 0 majors, 4 minors. Its blocker scenario now prints `rows=[]` after the hand removal, `closed=0` with no message at 14 days, and no false row after a restart. Undoing each of the correction's five pieces in an exported copy fails at least one test (`2 failed`, `5 failed`, `2 failed`, `1 failed`, `1 failed`). Whole unit suite on `15fd823`: `2626 passed, 1 skipped in 322.91s`, `All checks passed!`. Minor 1 was tried as slice F and **not taken**: an admin's ban of an account the chat had only refused is announced but gets no `banned` row, in both steps (in Deny & Ban since `119e1d1`). The builder's change wrote the row, but it failed `tests/test_action_log.py::test_a_tap_on_the_bots_own_refusal_writes_no_row`, which pins the opposite on purpose for a tap that only retries the bot's own refusal, and it made a repeated tap on a retried refusal write its rows twice. The two cases hold the same records, so telling them apart needs a change to what a retried ban stores, which is more than a minor finding justifies. The owner's rule for this chain also says not to redo a fix that exists unless it breaks. The change is kept as a patch outside the repository; the three files were returned to `15fd823`, so the whole-suite result above is the result for the final product files. Minors recorded, not changed: the missing `banned` row just described; a refused removal turns a pending appeal row into a not-removed listing (Deny & Ban did so before); a handler cancelled just after a successful removal lists a person who is gone; a database error in `record_waiting` or `remove_waiting` can leave a marker.

Overlap check: A and C share `handlers.py` and the specification, so C starts from A's commit. B and D share no file with any other slice. Watch items kept, no trigger shown: a failed `get_chat_member` on the remover drops a real admin's removal with a warning (`handlers.py:2101`); what Telegram reports for an anonymous admin's removal is not verified; a Deny that lands between the check and the approval in `verify.py` is not checked again; another bot's ban followed by its unban writes a `banned` and an `unbanned` row and two announcements.
