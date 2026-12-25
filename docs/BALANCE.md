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
before, 42 ms after (the copy check reads up to 100 recent samples and compares each in two ways).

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
- **Every submit is about 15 ms slower** (42 ms against 27 ms at the 95th percentile), the price of the
  copied-sample check. A person submits once per join.
- **A replayed typing sample is only recognized against samples this community stored in the last 7 days.**
  A denied attempt stores no sample, so a replay of a denied attempt's sample is not recognized. Nor is a copy
  with one event added or removed, or with larger random changes. The rule stops the lazy replay, not a
  careful one: a script that edits its sample gets past it.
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
