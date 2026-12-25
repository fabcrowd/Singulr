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

## What it costs, stated plainly

- **Six of 72 legitimate people wait for an admin at the default.** They use the same phone model as a banned
  person, and no member uses that model yet. This is the price of holding rung E3 (a banned person who cleared
  their browser and changed network). Once one member has that phone model, the next person with it is admitted
  with a note. An admin clears each with one tap on Approve.
- **A banned person on a new device and a new network gets in (rung E5).** Nothing the page can observe links
  them to the ban. The watcher may later note a writing-style match; that is a note, never an action.
- **A banned person in another browser on the same device and network gets in with a note for seven days, and
  unseen after that (rung E4)**, unless other evidence adds up. Holding everyone on a banned person's network
  would hold whole households, offices and carrier addresses.
- **A scripted client that invents all its telemetry, with a new account and a new network, is not covered**
  (rung E11). Every signal the page sends comes from the client.

## Limits of the measurement

- The typing data is the CMU benchmark: a 10-key password repeated to the length of the verification sentence.
  Rhythm rates are indicative only, which is one more reason rhythm is not allowed to decide alone.
- Identical phones are modeled as an identical fingerprint. Real phones of one model usually, not always,
  produce the same open-source FingerprintJS value.
- The simulator uses an in-process fake bot. The browser suite (`scripts\e2e.ps1`) covers the same rules through
  real browser engines and a fake Bot API server; neither replaces one live walkthrough.
