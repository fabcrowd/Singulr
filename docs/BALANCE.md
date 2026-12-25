# Balance: who gets in, who is held, who is caught

This page records how the join check treats legitimate people and returning banned people, before and after the
December 2026 rework. The numbers come from `powershell -File scripts\balance.ps1`, which runs every persona
through the real join-request handler, the real verify API and the real admin buttons against an in-process fake
bot. The full output of the last run is written to `cache/balance/latest.md`.

The rules themselves are in `tests/e2e/EXPECTATIONS.md`. This page is the measurement.

## The short version

| | Before | After |
|---|---|---|
| Legitimate joiners admitted with no admin action, default policy | 1 of 72 | 64 of 72 |
| Legitimate joiners admitted with a note that asks nothing of the admins | 0 | 2 more |
| Legitimate joiners held for an admin or denied | 71 of 72 | 6 of 72 held (identical phone to a banned person), 0 denied |
| Banned account asks again | handled | declined at once, no link, no alert |
| Same browser, same device and network | caught | caught (denied) |

"Admitted" means the fake Telegram server shows the person as a member of the chat.

## What was wrong before

The old engine treated typing rhythm as proof. Measured on the CMU keystroke benchmark (51 people, 400
repetitions each), with 20 banned members on file:

- 92% of innocent desktop newcomers were held or denied at the balanced preset, and 72% were denied outright.
- On phone-style timing it was 98%.
- At the length of the verification sentence it was still 36% on desktop and 87% on phones.

Unrelated typists look alike to a cosine of all-positive timing vectors. Three more causes stacked on top: a
"flag" outcome held the person instead of admitting them, any single weak signal produced a flag, and an
identical phone model counted as the banned person's own device and was denied.

## What changed

- An outcome is one of four: admit; admit with one note for the admins; hold for an admin; deny.
- Typing rhythm is supporting evidence only. It can add points when one linked ban is the nearest of at least
  20 comparable members. Alone it never holds or denies anyone.
- A device fingerprint alone never denies. It denies together with the banned person's network, holds when no
  member shares that device, and adds a note when a member does.
- A banned browser (the stored device token) still denies on its own: that is the banned person's own browser.
- A ban from another community never denies on its own. It holds at balanced and strict, and adds a note at open.
- Client-sent values can raise an outcome, never lower it.

## After: default policy (balanced, also used when the security wizard was never run)

72 legitimate join attempts in one burst, 20 banned identities on file (10 banned one day ago, 10 banned ten
days ago), four evader identities per rung.

| Group | Who | Count | Member | Member with note | Held | Denied |
|---|---|---|---|---|---|---|
| L1 | Desktop, own network, username and photo | 10 | 10 | | | |
| L2 | Two people in one home on one network | 4 | 4 | | | |
| L3 | Fifteen phones behind one carrier address | 15 | 15 | | | |
| L4 | Same phone model as an admitted member | 6 | 6 | | | |
| L5 | Same phone model as a banned person | 6 | | | 6 | |
| L6 | No username, no photo | 5 | 5 | | | |
| L7 | Fastest and slowest recorded typists | 4 | 4 | | | |
| L8 | Ad-blocker user | 4 | 4 | | | |
| L9 | Phone keyboard that sends a word per event | 4 | 4 | | | |
| L10 | Second try after an expired link or a typo | 4 | 4 | | | |
| L11 | One person joining two chats in a day | 2 | 2 | | | |
| L12 | Names that merely contain "mod" or "admin" | 4 | 4 | | | |
| L13 | Same network as a banned person, own device | 4 | 2 | 2 | | |
| E0 | The banned account asks again | 4 | | | | 4 |
| E1 | Same browser, nothing cleared | 4 | | | | 4 |
| E2 | Storage cleared or private window, same network | 4 | | | | 4 |
| E3 | Storage cleared and another network | 4 | | | 4 | |
| E4 | Another browser, same device and network | 4 | 2 | 2 | | |
| E5 | Another device and another network | 4 | 4 | | | |
| E6 | E3 while claiming a low fingerprint confidence | 4 | | | 4 | |
| E7 | E1 while claiming another device type | 4 | | | | 4 |
| E8 | E2 with empty typing or environment data | 4 | | | | 4 |
| E9 | Second account in a member's browser | 4 | | | 4 | |

The two L13 notes and the two E4 notes are the same rule (R5): someone joined from the network of a person
banned within the last seven days. The admins see one note with Ban and Details buttons and need do nothing.

## After: the three presets

| Preset | Legitimate in, no admin action | Legitimate in with a note | Legitimate held | Evader rungs that got in unseen |
|---|---|---|---|---|
| Open | 68 of 72 | 4 | 0 | E3 and E6 on a common phone, E4, E5 |
| Balanced (default) | 64 of 72 | 2 | 6 | E4 after seven days, E5 |
| Strict | 64 of 72 | 0 | 8 | E4 after seven days, E5 |

At open, E3, E6 and E9 on other devices get in with a note instead of being held. At strict, the people on a
recently banned person's network are held instead of noted, which is why two more legitimate people wait.

## Detection tuning of 24 December 2026: before and after

New personas were added to the simulator before any rule changed, so each change has a before and an after.
Default policy (balanced); "in" means admitted with no admin action. Four attempts per row unless stated.

Returning banned people:

| Who comes back | Before | After | Rule |
|---|---|---|---|
| Same device, storage cleared, same network over IPv6 (the device changed its own address) | 4 held | 4 denied | R3, IPv6 matched by /64 network |
| Another browser on the same machine and network, ban 1 day old | 2 in with a note, 2 held | 4 held | R5b |
| The same, ban 10 or 25 days old | 2 in unseen, 2 held | 4 held | R5b |
| Fingerprint script blocked, browser storage kept | 4 denied | 4 denied | R2 |
| Fingerprint script blocked, storage cleared | 1 in unseen, 1 in with a note, 2 held | 4 held | R5b |
| One typing sample replayed by five new accounts (exact, 1.25 times faster, with small random changes; 5 each) | 5 in | first in, 4 held | R9d |
| Banned account that still has a link opens it in a second browser, then a new account uses that browser | held | held | R4a (R2 by remembered token when storage is kept) |
| Same phone and carrier address, and three members have that phone model | 4 denied | 4 held | R3b |

Legitimate people near a ban:

| Who joins | Before | After | Rule |
|---|---|---|---|
| A member of one community joins another with a second account in the same browser | 4 held | 4 in | one community no longer changes outcomes in another |
| An identical office computer on a banned colleague's address, in another browser | 2 in, 2 in with a note | 4 held | R5b: the cost of holding the banned person in another browser |
| A sibling on the banned person's own computer | 2 in, 2 in with a note | 4 held | R5b: the same machine cannot be told apart |
| The same phone model behind the banned person's carrier address (IPv4), no member has that model | 4 denied | 4 denied | R3, unchanged |
| The same, and three members have that phone model | 4 denied | 4 held | R3b |
| Identical phones in one IPv6 /64 next to a banned one, no member has that model | 4 held | 4 denied | R3: one /64 is one home or office network |
| Two privacy browsers that hide their device values, on the banned address (2) | 2 in with a note | 2 in with a note | R5 |
| A housemate with a different screen on the banned address | 2 in, 2 in with a note | 2 in, 2 in with a note | R5 |
| A stranger on the banned address in a community of 8 | 2 in, 2 in with a note | 2 in, 1 in with a note, 1 held | typing link, see below |

The original 72 legitimate joiners are unchanged: 64 in with no admin action, 2 with a note, 6 held, none denied.

Typing rhythm, measured with `powershell -File scripts\rhythm_eval.ps1` on recorded human typing (CMU
benchmark; the method and its thresholds were chosen on 20 people and scored once on 31 others). Share of
returning banned people linked to their ban by typing, and share of strangers linked falsely, by the number of
comparable members in the community:

| Members | Desktop with key hold times: before | after | Phone, or a sample without hold times: before | after |
|---|---|---|---|---|
| 5 | 0% / 0% | 28% / 2.3% | 0% / 0% | 13% / 1.7% |
| 10 | 0% / 0% | 38% / 2.3% | 0% / 0% | 14% / 1.2% |
| 20 | 24% / 5.6% | 44% / 2.4% | 26% / 4.0% | 26% / 4.0% (rule kept) |
| 40 | 19% / 2.9% | 45% / 2.0% | 19% / 2.1% | 19% / 2.1% (rule kept) |

A typing link is supporting evidence worth 35 points: it never holds anyone alone, and holds together with a
banned person's address. Copied samples: every exact, rescaled and noisy copy in the evaluation was found, and
none of about 750,000 pairs of different people's samples reached the copy threshold.

Speed, measured with `powershell -File scripts\bench.ps1` on Postgres 16 with 50,000 profiles, 5,000 bans and
200,000 address sessions (95th percentile of one decision): a joiner on a recent ban's address with a typing
profile 127 ms before, 51 ms after; a clean newcomer 12 ms at the median before and after; the whole submit request 27 ms
before, 42 ms after (the copy check reads up to 100 recent samples and compares each in two ways). The follow-up
below brought these down again.

## Follow-up of 25 December 2026: the open items

**The copy rule.** A replayed typing sample is now also held when up to 3 key events were added or removed, and
when the account that sent it first was denied: every decided attempt leaves a small timing pattern (two lists
of gaps with the speed taken out, no keys) for 7 days, and an account keeps two of them per community, its first
and its newest. Measured with `scripts\rhythm_eval.ps1`: every copy with 1, 2 or 3 events added or removed, on
top of exact, another speed and 2% random change, was found; of 748,476 pairs of different recorded human
samples per capture kind, none was flagged. A sample with fewer than 40 gaps (a phone keyboard that enters whole
words) counts as a copy only at a similarity of 0.998: of 1,000,000 recorded pairs per length the highest
reached 0.9942, and none was flagged. In the simulator the second to fifth account of each replay kind are held
(4 of 5; the first is judged on its own), including the kinds with added or removed events, and the second
account after a denied first one.

**How alike two honest people may be.** Two synthetic typists who share the sentence's structure (long pauses
between words) and each vary around it by a given share, flagged as copies of each other, long samples:

| Each person's variation | 10% | 12% | 15% | 17% | 20% and more |
|---|---|---|---|---|---|
| Pairs flagged | 96% | 19% | 0.08% | 0% | 0% |

So two honest people would be held only if both kept every gap within about one eighth of a common pattern. In
the recorded data two samples of the same practiced person reach at most 0.96 against the 0.98 line, which
corresponds to more variation than that. No recording of people copying a full sentence on a phone was
available, so this margin is the evidence for that case, not a measurement of it.

**Ban records.** A community's own first ban of an account stores the device profile also when the operator or
another community banned the account before; the record the bot writes only because an account was refused for
an existing ban never stores one. The ban's typing sample is the banned account's own. A group that becomes a
supergroup keeps the browser token of a duplicate ban row that is folded away.

**Under load.** `powershell -File scripts\stress.ps1` drives the real app as its own process with Postgres 16 and
the fake Telegram server: 666 joiners in 3 chats, 345 verifying at once, with bans, rejoin attempts, held
joiners that an admin decides, double submits and a restart in the middle. Before: when many joiners were
denied at once the app ran out of database connections; 23 and 16 join requests in two runs were left with no
outcome, and others waited up to 210 seconds. Cause: the request kept its connection while the bot action took a
second one. After: no connection is held across a bot action or a Telegram call, on any decision path.

| Run of 666 joiners | Before | After |
|---|---|---|
| Join requests without exactly one outcome | 23 and 16 | 0 |
| Server errors | 1,144 and 2,242 | 0 |
| Join request to decision, median / 95th percentile / worst | 14 s / 205 s / 210 s | 12 s / 18 s / 19 s |
| Banned or must-deny accounts admitted | 0 | 0 |
| Clean newcomers admitted with no admin action | all | all |

The remaining seconds are one busy processor core on the test machine, not waiting: a single app process serves
every joiner. If carrying out a decision fails after the link is spent (a refused database write, a Telegram
error, a flood wait), the request is decided in Telegram or listed under `/held` with buttons that act on it.
A page request that cannot get a database connection within 20 seconds (`VERIFY_BUSY_AFTER_SECONDS`) is told to
try again before its link is spent.

**Upgrade at size.** `python scripts\upgrade_at_size.py`: the schema upgrade from the release before the tuning,
on 50,000 profiles, 5,000 bans and 200,000 address sessions in Postgres 16, takes 0.56 seconds in all; the
longest that a read or write of another connection waited was 0.26 seconds; a second run changes nothing.

**Speed after the follow-up** (`scripts\bench.ps1`, Postgres 16, median of three runs on a quiet machine,
median / 95th percentile in ms):

| Request | Before the tuning | After the tuning | After the follow-up |
|---|---|---|---|
| Clean newcomer | 11.7 / 18.9 | 11.9 / 12.5 | 10.9 / 11.3 |
| Shared phone fingerprint of a ban | 11.7 / 12.6 | 12.7 / 13.3 | 11.5 / 11.9 |
| Recent ban's address with a typing profile | 98.8 / 127.3 | 44.3 / 50.6 | 27.2 / 35.9 |
| Member's browser token | 10.3 / 10.8 | 11.2 / 11.9 | 10.0 / 10.3 |
| Precheck request | 17.7 / 19.0 | 17.0 / 17.7 | 16.7 / 17.4 |
| Submit request | 25.6 / 27.4 | 39.2 / 42.1 | 28.2 / 31.1 |

Every kind is at or below its speed from before the tuning except the submit request, which is 2.6 ms slower at
the median. What is left there is the copy check itself (about 2 ms and two statements) and one commit that
makes the spent link durable before the decision is carried out; both were kept on purpose.

**A live test with throwaway Telegram accounts was not possible.** Telegram's test servers no longer accept the
documented test numbers: the fixed login code was refused on nine numbers across three data centers, and a
Telegram maintainer states that test accounts were disabled and a real phone number is now required
(tdlib/td issue 3083, 2026-01-05). The load run above, against the fake Telegram server, stands in for it. A
live joiner-side run needs real phone numbers.

## What it costs, stated plainly

- **Six of 72 legitimate people wait for an admin at the default.** They use the same phone model as a banned
  person, and no member uses that model yet. This is the price of holding rung E3 (a banned person who cleared
  their browser and changed network). Once one member has that phone model, the next person with it is admitted
  with a note. An admin clears each with one tap on Approve.
- **A banned person on a new device and a new network gets in (rung E5).** Nothing the page can observe links
  them to the ban. The watcher may later note a writing-style match; that is a note, never an action.
- **A banned person in another browser on the same device and network is held while the ban is at most 30
  days old (rung E4), and so is anyone else with an identical machine on that network**: a colleague with the
  same office computer, a sibling on the family computer. The page cannot tell them apart, so an admin decides.
  A browser that hides its device values is not matched this way.
- **An identical phone behind a banned person's carrier address is denied automatically when no member has
  that phone model, and held when a member does.** Phones of one model give the same fingerprint. In a community
  where the model is already known to be common, an admin decides; the banned person on such a phone is then
  also held instead of denied. At the strict level both are denied.
- **About 1 to 2.5 of 100 strangers on a banned person's address are held instead of noted**, because their
  typing falsely links to the ban. An admin clears each with one tap.
- **Every submit is about 3 ms slower than before the tuning** (28 ms against 26 ms at the median, 31 ms
  against 27 ms at the 95th percentile), the price of the copied-sample check. A person submits once per join.
- **A replayed typing sample is only recognized against patterns this community stored in the last 7 days**,
  the newest 100 of other accounts. A copy with more than 3 key events added or removed is not recognized, nor
  one with random changes of roughly an eighth and more, which looks like a person typing the sentence again. A
  word-at-a-time sample is recognized only when nearly identical (2% random change is still found, 5% in about
  two of three cases). An account that sends a second and a third different sample leaves its second one forgotten. A script
  that types differently each time is not a replay and is not covered by this rule.
- **A timing pattern of every decided attempt is kept for 7 days**, also of people who were held or denied:
  two lists of gaps with the speed taken out, no keys and no text. The daily clean-up deletes it after that, so
  it can be stored for about 8 days at most.
- **A join request can still be lost in two cases**: the app process is killed, or the database is down, at the
  moment a decision is being carried out or recovered. The next start does not find such a request; the person
  can ask to join again.
- **A person who gets banned on purpose from a shared network leaves that network's identical machines held
  for 30 days in that one community** (R5b). Before, they were noted for 7 days. A banned account cannot add
  a device profile to its ban afterwards, so it cannot extend this to other networks. A ban made
  in Telegram's own interface, which the bot only learns about, uses the device values stored when that account
  last opened the verify page here; an account that never opened it here has none, and another browser on that person's machine is
  then noted for 7 days as before, not held.
- **A scripted client that invents all its telemetry, with a new account and a new network, is not covered**
  (rung E11). Every signal the page sends comes from the client.

## Limits of the measurement

- The typing data is the CMU benchmark: a 10-key password repeated to the length of the verification sentence.
  Rhythm rates are indicative only, which is one more reason rhythm is not allowed to decide alone.
- Identical phones are modeled as an identical fingerprint. Real phones of one model usually, not always,
  produce the same open-source FingerprintJS value.
- The simulator uses an in-process fake bot. The browser suite (`scripts\e2e.ps1`) covers the same rules through
  real browser engines and a fake Bot API server; neither replaces one live walkthrough.
