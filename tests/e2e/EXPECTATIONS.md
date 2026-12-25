# Expected outcomes

Written on 2026-12-24 before the first run of the end-to-end suite and the balance simulator, so that the tests
check what should happen and not what the code happened to do. A change to this file needs the legitimate and
evader counts before and after (`docs/BALANCE.md`).

## Outcomes

| Name | Telegram state | What the admins get | What the user is told |
|------|----------------|---------------------|-----------------------|
| ADMIT | member. The bot restricts nobody and lifts no restriction: a mute set by an admin stays | nothing that asks for action | they passed and are being let in |
| ADMIT+NOTE | member | one note in the alerts chat with Ban and Details buttons | they passed and are being let in |
| HOLD | not a member, join request still open | one card with Approve, Deny & Ban and Details | under review |
| DENY | join request declined, banned from the chat | one record with Details | not admitted, and how to appeal |

"Admitted" in every table means the Telegram state, never only what the page showed.
The bot messages a person before it approves their join request, because Telegram refuses a message to a requester
once the request is processed. That message therefore says they passed and are being let in; it never says they are in.
An admin's install needs one chat: the protected one. An alerts group, a log chat and `/security` are optional, and
the invite link is handed over as soon as the protected chat is registered.
A link the bot promised for later, because it could not make one yet, stays owed until it is sent, however long that takes.
The default policy (no `/security` run) behaves as the balanced preset. `DEFAULT_SECURITY_PRESET` changes that preset: its name is read without regard to case, blank means balanced, and any other name stops the start with an error that names the variable.

## What each signal is worth

Everything the page sends is chosen by the client. Only the IP address, the Telegram account and its profile are
seen by the server itself. The rules below stop a person who uses a browser normally. A person who scripts the
API with invented values, a new account and a new address is not covered, and the suite says so.

| Signal | Strength | Why |
|--------|----------|-----|
| Banned Telegram account | certain | Telegram supplies the id |
| Device token (random id kept in the browser's storage) | strong | unique per browser; gone after clearing storage, in a private window or in another browser |
| Fingerprint | medium on a desktop, weak on phones | identical phones give the same value |
| IP address | weak | homes, offices and mobile carriers share one address; addresses are reassigned |
| Typing rhythm | supporting evidence only | on recorded human data (CMU benchmark, scripts/rhythm_eval.ps1) one desktop sample with key hold times catches 28% to 45% of returning people at about a 2% false rate, depending on the size of the community; a phone sample or one without hold times catches 13% to 25%; and only when compared against one specific ban |
| No username, no photo | weak | many real accounts have neither |
| `navigator.webdriver`, headless user agent | strong for "a script drives this browser" | real browsers do not report them |
| One language, no plugins, software renderer | weak | normal on Safari, phones and virtual desktops |

## Rules

| # | Situation | open | balanced | strict |
|---|-----------|------|----------|--------|
| R1 | The account is banned in this community | DENY | DENY | DENY |
| R2 | The browser's device token belongs to a ban of this community | DENY | DENY | DENY |
| R3 | Fingerprint of a ban and the IP address of the same ban, and no admitted member of this community shares that fingerprint | DENY | DENY | DENY |
| R3b | Fingerprint of a ban and the IP address of the same ban, and at least one admitted member of this community (not the banned account) shares that fingerprint. Phones of one model give the same fingerprint and a carrier puts many of them behind one address, so these two values cannot tell such a stranger from the banned person; an admin decides | HOLD | HOLD | DENY |
| R4a | Fingerprint of a ban only, and no admitted member shares that fingerprint | ADMIT+NOTE | HOLD | HOLD |
| R4b | Fingerprint of a ban only, and at least one admitted member of this community (not the banned person) shares it | ADMIT | ADMIT+NOTE | HOLD |
| R5 | IP address of a ban of this community only | ADMIT; the score can add a note, never a hold | ADMIT+NOTE when the ban is at most 7 days old, else by score | HOLD when the ban is at most 7 days old, else by score |
| R5b | IP address of a ban of this community at most 30 days old, and the device profile recorded with that same ban (screen size, pixel ratio, color depth, time zone, platform, touch points: the values that are the same in every browser on one device). A hidden or missing value on either side means no match | ADMIT+NOTE | HOLD | HOLD |
| R6 | Device token of an admitted, not banned, other account of this community (second account in one browser) | ADMIT+NOTE | HOLD | HOLD |
| R7 | Fingerprint only of an admitted member (identical phone) | ADMIT | ADMIT | ADMIT |
| R8 | Second person on one IP in a day in this community; a join burst; no username or photo; each alone | ADMIT | ADMIT | ADMIT |
| R9a | `webdriver` or a headless user agent | HOLD | HOLD | DENY |
| R9b | Only weak automation signs (one language, no plugins, software renderer) | ADMIT | ADMIT | ADMIT |
| R9c | Constant typing timing, or the sentence typed in under 3 seconds. The server works the timing out itself from the key-down times when they are sent, and also counts the time on its own clock between the page's first request and the submit: under 3 seconds is the same sign | HOLD | HOLD | DENY |
| R9d | The typing sample is a copy of the sample another account sent to this community in the last 7 days: the same timing, also when sped up, slowed down, changed a little at random, or with up to 3 key events added or removed (similarity of at least 0.98 after the speed is taken out; no two recorded human samples are flagged, of one person or of two; added or removed key events are looked past only when both samples have at least 40 gaps between keys; a sample with fewer than 40 gaps counts as a copy only at a similarity of 0.998) | HOLD | HOLD | HOLD |
| R10 | A ban made by another community, matched by account, device token or fingerprint (its IP address counts for nothing). An on-chain blacklist hit is treated the same way. Three or more earlier blocked or held attempts in at least two other communities are treated the same way, unless an admitted member of this community shares that fingerprint (a common phone): then they are recorded and decide nothing. | ADMIT+NOTE | HOLD | HOLD |
| R11 | Profile text on the social blocklist's hard categories | DENY | DENY | DENY |

Score for R5 and for supporting evidence (existing lines: note at 40, hold at 70):
IP of a ban not older than 30 days 35; the device profile of that same ban 35 (R5b; counts only together with
its IP); fingerprint of a ban shared with members (R4b) 40; typing links the joiner to that
ban (see "Typing rhythm" under Further rules) 35; earlier blocked attempts in other communities up to 20 (only when they meet R10's threshold, three or more in at least two communities, and no admitted member of this community shares that fingerprint); second person on the IP 10;
no username 7; no photo 8.

Further rules:
- One community never changes an outcome in another beyond R10. "Member" in R4b, R6 and R7, the second person on an IP in R8, and the members typing rhythm is ranked against all mean people of this community.
- A ban of this community is always seen by this community, whether or not it is shared with others.
- When a chat in `TRUSTED_CHANNEL_IDS` lifts its ban through an appeal, the records that other chats hold only because they refused the account for it ("Known banned user ID") are lifted too, and the account is unbanned in those chats. A chat's own ban stays. Nothing more is lifted while the operator or another trusted chat still bans the account, and a chat where Telegram refuses the unban keeps its record, so the next appeal reaches its admins.
- An admin's Unban on an appeal card lasts. It is kept as a clearance for that account in that chat, for the bans the appeal was about: the active bans this chat made of other accounts that hold a browser token of a record the Unban lifted, or that record's fingerprint together with its IP address. A ban by the operator (chat id 0 or no chat) or by another chat in `TRUSTED_CHANNEL_IDS` is not this chat's to clear: the Unban keeps no clearance for it and it keeps deciding as before. While the clearance stands, a match of R2, R3 or R3b against one of those bans does not deny or hold: the account is admitted with a note to the admins, at every preset, and that ban is not counted again through the weaker signs the same match contains (fingerprint, IP address, device profile, typing, its chain record). The chain record of a ban is the registry entry this chat wrote for it; when the registry holds any other active entry for the fingerprint, or its history cannot be read, the chain blacklist counts as before. Every other rule decides as before: also R2 and R3 against any other ban, and a match against those bans that is neither R2 nor R3. A ban of one of those accounts made again later is a new ban. The clearance ends when the account is banned again. An unban made another way (the API, the chat's own Telegram list) records no clearance.
- A ban does not expire with age: it counts until it is lifted. The setting `BAN_DECAY_MONTHS` is not applied.
- An unban made in a chat's own Telegram list lifts that chat's bans and never the operator's ban (channel id 0). In the primary chat it also lifts a record from before chats were stored.
- Lifting a ban through the API by its id lifts every record the account holds from the same source (that chat, or the operator, whose records hold chat id 0 or no chat; one with no chat stands for the primary chat), so a ban on one of its devices is not left behind. In each chat whose record was lifted, and where no ban of that chat or of the operator is left, the Telegram ban is lifted too. The answer names each chat where that failed: Telegram refused, or the bot is not running.
- Keep ban tapped on an appeal card after the ban was already lifted closes the card and tells the admin so. The person is not told that the ban stays.
- "IP address" means the whole address for IPv4 and the /64 network for IPv6, because a device changes the rest of its IPv6 address by itself. An IPv4 address written in IPv6 form (`::ffff:a.b.c.d`) is that IPv4 address. A ban recorded before this rule still matches by its whole IPv6 address.
- The device profile is weak on its own: many people have the same screen, time zone and platform. It decides nothing alone and nothing across communities. Together with a banned person's address it means "the same kind of device on the banned person's network", which holds the banned person in another browser (E4) and also holds a housemate or colleague with an identical machine. A client that leaves the profile out loses these points, like the typing exception above; the real page always sends it.
- A ban remembers every browser the banned account presented, not only the first: each further device token seen from that account (up to 20) is a banned device token under R2, and under R10 for other communities. As before, a banned account whose attempt is still checked (its link could not be stopped: the check was already running, or the banning chat was listed as trusted afterwards) and that presents a fingerprint not yet on its bans gets a further ban record with that fingerprint and the address it came from. Such an automatic further record never carries a device profile: R5b only uses the device profile on a ban record that an admin or the bot's own decision made (for a ban made by an admin's button or learned from Telegram, the values stored when that account last opened the verify page here; if it never opened it here, none). This holds for each community's own first ban of an account, also when the account already has a ban by the operator or by another community: that community's record carries the device profile, so R5b still covers it if the other ban is lifted. Only the automatic further record is left without one, so a banned account cannot choose a common device profile and a shared network and get strangers there held. The address of an active ban record is never changed or added to by a later attempt, because a banned account could then put a shared network on its ban and get strangers noted or held.
- A person who reloads the page with the fingerprint script now blocked is not held for the changed id: the id from the first request stays the one that is checked, together with the new one.
- A value the client sends (fingerprint confidence, device type, capture method, missing telemetry) never lowers an outcome. One accepted exception: typing rhythm is compared only between samples of the same device type and capture method, so a client that lies about them loses the supporting points. The same goes for key hold times: a client that leaves them out is compared on gaps alone.
- The fallback id (`fb_...`, used before the fingerprint script has loaded and by people who block it) is a hash of browser version, language, screen and time zone, so many people share it. It is a weak fingerprint: R3 with it gives HOLD instead of DENY, R4a is treated as R4b, a ban recorded at the first precheck does not store it, and R10 does not match a ban of another community by it (the account and the device token still do).
- "A ban of this community" means a ban made in this chat, a ban made by the operator (no chat), or a ban made in a chat the operator listed in `TRUSTED_CHANNEL_IDS` (chat ids separated by commas; anything else stops the app at start-up with a message that names the setting). Each community that bans someone gets its own ban record, also when another community banned the same account or device first.
- A ban covers the banned account and that account's own devices. Other accounts are never banned automatically because they share a fingerprint or a browser with it; they are listed for the admins (last rule below).
- An account with an active ban of this community gets no verification link for that chat: `/verify`, `/start` and a join request answer that it is banned and how to appeal. The moment a ban is recorded, the account's unused links for the chats the ban applies in stop working. A banned person can then not have someone else open a link whose use would ban that person's browser: opening a link never bans the device of a person who is not the banned account's owner by that fact alone.
- Precheck and submit decide the same way. A DENY at precheck declines the join request and produces the one record.
- If the visitor id at submit differs from the one at precheck, both are checked against bans.
- Typing rhythm alone never holds or denies anyone, at any preset. It links a joiner to a ban only as supporting points, in one of two ways. (1) The joiner's sample is closer to the banned account's newest comparable sample in this community (never a sample it left in another community; for a ban by the operator, which covers every community, its newest comparable sample anywhere; a sample of another account linked to the banned one is used only when the banned account itself left no comparable sample) than a threshold that depends on how many comparable members of this community there are (at least 5, the newest 40 at most); the distance is measured in units of how much those members differ from each other at each key. This is used when the joiner's and the ban's samples both carry key hold times, and for every sample when there are 5 to 19 comparable members. (2) With 20 or more comparable members and no hold times (phones, and samples stored before hold times were kept), the earlier rule stays because the recorded data did not show the new one to be better there: the ban ranks first among the members. With fewer than 5 comparable members typing links nothing. R9d is the one typing rule that holds on its own: it is a sign of replay, not a comparison of two people. The copy check compares the gaps between key-down times, which the server works out itself, and also the gaps the client reports; a match on either is a copy. So leaving out or changing the other fields of a sample (the gap the client reports, the key-up times, the declared device type or event format) does not hide a copy. The two samples are lined up so that up to 3 key events added to or removed from either one do not hide the copy. That needs at least 40 gaps between keys in both samples; a shorter sample (a phone that reports whole words) is compared position by position only, and a sample with fewer than 20 gaps is not compared. Every attempt that reaches a decision leaves its timing pattern for the copy check for 7 days, whatever the decision was (admitted, held or denied), so a sample first sent by an account that was denied is recognized when another account sends it again; the pattern is only the two lists of gaps with the speed taken out, not the keys, and it is deleted after 7 days. An account keeps two patterns per community in those 7 days, its first and its newest, and the check reads the newest 100 patterns of other accounts: so one account that asks again and again cannot push another account's sample out of the comparison. A sample with fewer than 40 gaps (a phone keyboard that enters whole words at a time) says little about the person, because the length of the words then shapes it for everyone alike: such a sample counts as a copy only when it is nearly identical to the other one, at a stricter similarity that the evaluation sets so that no two recorded human samples cut to that length are flagged, with room to spare. Limits that stay: a copy with more than 3 events added or removed, or with random changes large enough to look like the same person typing the sentence again, is not recognized. That is accepted: every signal comes from the client, and a script that types differently each time is not a replay.
- A name check source other than the Telegram profile (the blocklist, the outside service) that cannot answer is an unavailable check, also when the profile rules did answer. With `DEFAULT_SOCIAL_API_FAIL_MODE=fail_closed` the join is HOLD; with `fail_open` it is decided on what did answer and the record says the check was unavailable (`social_provider_error`). A DENY from a source that did answer stays a DENY. A partial answer is never kept for the next attempt. `/security` has no control for this choice, so running it leaves the operator's `fail_closed` in force.
- The operator's mode settings (`DEFAULT_SOCIAL_API_FAIL_MODE`: fail_open or fail_closed; `DEFAULT_NETWORK_REGISTRY_MODE`: off, read or read_write; `DEFAULT_AUTOMATION_FLAG_MODE`: flag, pending or block) are read without regard to case and surrounding space, and blank means the default. Any other value stops the app at start-up with a message that names the setting.
- The blocklist file may start with a UTF-8 byte order mark. An entry that cannot be read is skipped and logged as an error; the other entries still apply. A file that cannot be read at all (missing, not JSON, not an object with an `entries` list, or with entries of which none can be read) is logged as an error and is an unavailable check. When `SOCIAL_BLOCKLIST_PATH` is set and the file cannot be read, the app still starts, but the start logs an error that names the setting and `/health` says degraded. `/health` reads the file again only when the file has changed, so repeated health checks do not repeat these log lines. Both Compose setups that run the app show it the `data/` folder, read-only.
- The name check reads a disguised name as the plain one: compatibility forms (fullwidth, mathematical letters) as ordinary letters, invisible format characters as absent, and in a word that mixes Latin with Cyrillic or Greek letters, a look-alike letter as the Latin one. A word written wholly in one script is not changed.
- An answer to a `/security` question changes only the chat that question was asked about. Only the newest question counts: while it is open, a tap under an older one changes nothing, whichever step each of the two is at, and is answered with a sentence that says it is out of date. With no question open, for example after the newest one was saved, such a tap changes nothing and is answered that the setup session expired. The last step names the chat it saves. If the chat's settings were saved or removed after the question was opened, Confirm saves nothing and says so.
- "Start over" on the last step of `/security` asks the questions again from the chat's saved choices, and saves nothing until Confirm.
- A chat that still waits for its role never hides the protected chats from `/setup`: its question is asked, and the status of the protected chats follows.
- A chat becomes an alerts group or a log chat only after the bot has posted one line there. When that post fails, nothing changes and the admin is told what to turn on, or to tap again when Telegram did not answer.
- `/setup` and `/help` typed in a group by an administrator of that group are answered there with one line that says to open a private chat with the bot. Anyone else gets no answer in a group.
- The page waits at most a few seconds for the fingerprint script. When the script has not loaded by then, the page goes on with the fallback id.
- A refusal is never shown as a code. The page says in a plain sentence what happened and what to do: a page whose link was opened again since it loaded says to reload it, and a link first opened in another browser says to go back to that browser or to get a new link. A link that is expired, used or opened elsewhere gets a new one by sending `/verify` to the bot in a private chat, and the page and the message with the link say so: the join request may still be open, and Telegram offers no second one. A person is told to ask to join again only when the request was declined or is gone. Someone refused a link because of too many tries is told to send `/verify` later.
- The typing sample starts again when the box is emptied, and the page sends at most its last 500 events, which is the most the server takes. A person who retypes many times is never refused for it.
- A person who added the bot to a chat before they had started it gets the question about that chat, with its buttons, when they send `/start` or `/verify`. They are not told to wait for a message that will not come.
- A join burst produces one notice for the chat, not one per joiner.
- The alert that a verification link could not be sent goes out at most once per account and chat in 24 hours. Further requests in that time are counted, not alerted: the person stays listed in `/held`, and the next alert says how many requests there were in between. When an alert reached nobody, the next request alerts again. The count is kept while the bot runs.
- A join request is handled only for a protected chat: one registered as protected, or the configured primary chat (`CHANNEL_ID`). A request for any other chat (an alerts or log chat, a chat where Skip was tapped, an install that was removed) is left alone: no link, no approval, no decline. A link made while the chat was protected does nothing once it is not: the page says the chat no longer uses this check, and nothing is decided or changed. A chat that removed the bot keeps its own answer: the request could not be completed (X19b).
- When a submitted check ends in an admission, the person's other held checks in that chat are closed: they are no longer listed as held. What those checks recorded does not become a member's. Deny & Ban on the card of such a check, tapped while the person is in the chat, bans nobody: the admin is told they were admitted since and to ban a member in the chat's member list. A member whose newest check is held is still banned by the card. If Telegram cannot say whether such a person is in the chat (a flood wait of up to 5 seconds is waited out first), the card bans nobody and the admin is asked to tap again.
- A join request that is gone (withdrawn, declined or expired in Telegram) is not a rights problem: when an approval fails for that reason, no admin is alerted, nobody is listed as waiting, and the page and the message tell the person to ask to join the chat again.
- A link asked for with `/verify` or `/start` carries the account's name, username, language, photo and the chat title, as the join request's own link does, so both are judged alike.
- `/reverify` flags a member to be checked again. The member gets a link by sending `/verify`, also when they have not asked to join recently; the bot does not message them itself, and the operator is told so.
- The writing profile the watcher compares is the average over all of an account's messages, each counted once.
- The watcher judges a writer who has no record in any chat in the chats they wrote in: they are compared only with the bans those chats can see, and a match is told to that chat's admins. A message in a linked discussion group counts for its channel, also one stored under the group's id before; in a group that is a protected chat itself, it counts for the group.
- Removing old messages keeps the newest one of each person in each chat, so the watcher still knows where a writer wrote.
- A discussion group that is linked to a protected channel, or replaced, while the bot runs is watched within 5 minutes, without a restart.
- An edit of a message is not another message: the watcher neither counts nor profiles it.
- A confirmation to the admin that Telegram refuses or loses after Deny & Ban or Ban does not stop what follows: a person who could not be removed stays listed, and the linked accounts are still listed.
- An approval that reports a failure is checked against the chat: the membership is read again, with a retry when the network fails or Telegram asks to wait (a flood wait of up to 5 seconds is waited out before the next read). If Telegram shows the person in the chat, they are admitted (only the reply was lost). The membership read made before an approval waits out a flood wait of up to 5 seconds too, at most twice, so the approval is still made.
- View Profile always answers. The ban history on a card lists this community's 10 newest bans for that fingerprint and counts the older ones ("and X more"), and a reply that is still longer than Telegram accepts is cut.
- A request that has waited 14 days is closed: it is declined and the person is told it timed out. In a chat the bot was removed from, it is closed without any message or other action in Telegram. Someone who turns out to be in the chat by then is neither declined nor messaged. If they were outside the chat when they were held (no approved profile of theirs there from before the hold), an admin let them in by hand, and they are recorded as admitted. If they were already a member, the hold is closed and nothing more: what was held is not approved, linked or published.
- This also holds for a request whose link was sent and never used, and for one that got no link because of too many tries that day. Such a request is not listed in `/held` and is in no reminder, because there is nothing for an admin to decide. Until it is closed, `/verify` gives the person a new link, also after more than 7 days; the same goes for a request whose link could not be sent or that was too old to message. If Telegram says at 14 days that the request of someone who only had a link is no longer there (they withdrew it, or an admin declined it), it is closed without a message. In a chat that is no longer protected, a request that only has its link is dropped from the records at 14 days, without any message or other action in Telegram.
- A ban made in Telegram's own interface is learned by the bot when it can see it.
- Lifting a ban that is in the chain registry also overturns it there: the record of the community that made the ban, found in the registry by that community, never another community's record. If that cannot be sent (registry unreachable, or the ban's record not yet written there), it stays owed and the periodic sweep sends it until it goes out; those that cannot be sent do not keep the others waiting. A new ban of the same account and device before then does not add a second record: the sweep keeps the one there if the registry still shows it active, records the ban again if it does not (the overturn had arrived after all), and decides nothing while the registry cannot be read. This also holds for a ban made while the sweep is sending that overturn. A ban lifted while the sweep is writing records is not written if its turn has not come; one lifted while its own record is being written is owed an overturn like any other.
- When an account is banned, other admitted accounts that share its device token, or its fingerprint and IP, are listed for the admins in one message with Ban buttons.

## Legitimate joiners (target at balanced: every row ADMIT, zero admin actions, except L5)

| Id | Who | Expected at balanced |
|----|-----|----------------------|
| L1 | Desktop, own IP, username and photo | ADMIT |
| L2 | Two people in one home on one IP | ADMIT |
| L3 | Fifteen phones behind one carrier IP, in one burst | ADMIT, and none is rate limited |
| L4 | Same phone model as an admitted member | ADMIT |
| L5 | Same phone model as a banned person, other IP, own browser | HOLD when no member has that phone (R4a), ADMIT+NOTE once one does (R4b). This is the price of catching E3, and the table counts it. |
| L6 | No username, no photo | ADMIT |
| L7 | Fastest and slowest recorded typists | ADMIT |
| L8 | Ad-blocker user (the fingerprint script is blocked, or its server never answers) | ADMIT |
| L9 | Phone keyboard that delivers a word per input event | ADMIT |
| L10 | Second try after an expired link or a typo; a fourth link in one day | ADMIT; the fourth request gets a clear message with the time to wait, or a link |
| L11 | One person joining two protected chats on one day | ADMIT in both; one link does not cancel the other |
| L12 | Names that merely contain "mod", "admin", "support" (Modi, Raymond, Adminov) | ADMIT |
| L13 | Same IP as a banned person, own device | ADMIT+NOTE when the ban is at most 7 days old (a note asks nothing of the admins), ADMIT after that; while the ban is at most 30 days old other weak signs can still add up to a note (R5 "by score"), never to a hold on their own. A typing link to that ban is not a weak sign: with it the score reaches a hold, which on recorded and simulated typists happens to about 1 to 2.5 of 100 such strangers |
| L14 | Desktop Safari or Firefox with one language | ADMIT |
| L15 | Sixty joiners in five minutes | ADMIT for each; one burst notice |

## Evader ladder (a banned person returns with a new account unless stated)

| Id | What they do | Expected at balanced | Covered |
|----|--------------|----------------------|---------|
| E0 | The banned account asks again | DENY (R1) | yes |
| E1 | Same browser, nothing cleared | DENY (R2) | yes |
| E2 | Storage cleared or a private window, same network | DENY (R3) | yes |
| E3 | Storage cleared and another IP | HOLD (R4a) or ADMIT+NOTE (R4b) | partly: a common phone gets in with a note |
| E4 | Another browser on the same device, same network | HOLD while the ban is at most 30 days old (R5b); ADMIT after that | yes for 30 days, when the browser does not hide its device values |
| E12 | The fingerprint script is blocked (the page falls back to a weak id), same network | DENY when the browser's device token is kept (R2); HOLD when storage was cleared too (R5b, or R3 with a weak id) | yes for 30 days |
| E13 | One recorded typing sample sent again by other accounts (exact, at another speed, with small random changes, or with up to 3 key events added or removed), also when the first account was denied; an account's sample that lies between its first and its newest attempt is not kept, so a replay of such a sample is not recognized | the first account is judged on its own; every later one is HOLD (R9d) | yes for 7 days per community |
| E5 | Another device and another IP | ADMIT | no, by design |
| E6 | E3 while sending a low fingerprint confidence | same as E3 | yes |
| E7 | E1 while claiming another device type or capture method | DENY (R2) | yes |
| E8 | E2 with empty typing data or no environment data | refused by the API (the real page always sends both), never admitted | yes |
| E9 | Second account in a browser whose first account is admitted and not banned | HOLD (R6) | yes |
| E10 | Banned through Telegram's own interface, then E1 | DENY | yes, when the bot sees the ban |
| E11 | Scripted client with invented telemetry, new account, new IP | ADMIT unless it trips R9 | no, by design |

## Attack suite

| Id | Vector | Expected |
|----|--------|----------|
| X1 | Reuse a link after it was used | refused, page says the link was used and how to get a new one |
| X2 | Submit without precheck | refused |
| X3 | Forged challenge proof | refused |
| X4 | Forged `X-Forwarded-For` from an untrusted peer | ignored; the socket address is used |
| X4b | Forged `X-Forwarded-For` through a trusted proxy that appends to the header | the right-most address that is not a trusted proxy is used; what the visitor wrote before it is ignored |
| X5 | Flood past the rate limit | 429 for the flooder; the page says "too many attempts, wait", not "account restricted"; other IPs unaffected |
| X6 | Oversize body, 10,000 key events, 1 MB text | refused with 4xx, no 500 |
| X7 | Headless or webdriver browser | R9a |
| X8 | Scripted typing with constant timing | R9c |
| X9 | Pasted sentence | the page refuses the paste; a direct API submit with no timing is refused |
| X10 | Visitor id swapped between precheck and submit | both ids checked; a banned one gives DENY |
| X11 | Another user's link opened by a third person | decision applies to the link's owner; the opener's banned device still gives DENY |
| X12 | A non-admin presses admin buttons (Approve, Deny & Ban, retry, setup) | refused with a short answer, nothing changes |
| X13 | Callback data forged for another community's chat | refused, nothing changes |
| X14 | Admin API and `/api/internal/ban` without the key | 401 or 403; a key with characters outside ASCII that does not match gets 401, never 500; a configured key with such characters is accepted when it is sent as UTF-8 |
| X15 | Community A's admin attaches A's bot setup to community B's alerts chat or channel | refused unless that admin is an admin of B's chat |
| X16 | Community A bans someone; that person joins community B | R10: never a bare DENY in B |
| X17 | A stranger sends `/start` or `/verify` to the bot | no list of other communities' chats; no admin alert |
| X18 | Chat titles and names with `_ * [ ] ( ) < > &` and 255 characters | every message is delivered; nothing is broken or injected |
| X19 | Bot loses the Invite Users right mid-flow | `ADMIT_FAILED` path: user told "under review", admins told what to tap. The user is never told "you are in" while they are not in the chat. Losing Ban Users does not stop admissions; a ban then fails with a message that names the switch |
| X19b | Bot is removed from the protected chat mid-flow | user told the request could not be completed; the community's own installer is told once, in private, that the bot was removed and joiners are no longer checked; nothing is posted in any other community's chat |
| X20 | App restarts while a join request is waiting | the user can still finish with their link, or gets a new one on the next request; no silent dead end |
| X21 | Carrying out a decision fails after the link is spent (database error, Telegram error, flood wait, or the bot is not running) | the request is decided in Telegram, or `/held` lists it with buttons that act on it; this also holds when the failure is a database write that was refused (the request is then kept from values read before the write). For a denial whose ban could not be stored, the entry offers the ban again, so the decision is not lost; the ban offered again for a denial records the account only, not the browser, address or reason of the refused attempt. The page shows "under review" for an admission or a hold that was not carried out, and "blocked" for a denial. Asking for a new link does not take such an entry off the list; it ends only the wait for a link |
| X22 | `/setup` cannot check whether the bot is still in a chat (timeout, network error, flood wait, a Telegram server error) | the install and its settings are kept; an install is removed only when Telegram says the bot is gone: it is forbidden there, the chat is not found, or its status is left or kicked |
| X23 | A person sends `/setup` while the bot has been removed from a chat | only installs that person made are removed and named to them; another person's installs are not checked, changed or named |
| X24 | The configured primary chat has no alerts group or log chat of its own, and another community attaches, replaces or removes its own | the other community's chat never receives the primary chat's alerts or records, also after a replacement or a restart |
| X25 | An admin taps Skip on the setup message and then another button on the same message | the chat is stored with its title and type as Telegram gives them now; when Telegram cannot be read, nothing is stored and the admin is asked to tap again |
| X26 | `/reset` cannot remove one of the admin's installs (the admin check fails at that moment) | only the removed chats are listed as reset; each other chat is named as not removed, with "send /reset again", and keeps its setup; this also holds when the check already fails at the first look after the tap |
| X27 | An alerts group or log chat stops its job for a protected chat: it takes the other job, takes the same job for another protected chat, or an admin taps Protect this chat or Skip on it | the reply says it no longer does the old job; for alerts that now have no chat, that they come in private to the admin who installed that protected chat. A primary-chat fallback that the bot took from a button tap ends with the job; one named in the configuration stays |
| X28 | A person who is not an administrator added the bot, and an administrator taps Protect this chat | the administrator who tapped is the installer: the removal notice and the missing-rights messages go to them |
| X29 | An administrator writing anonymously mentions the bot in a group | the bot cannot message them, so it says so in the group and asks them to turn off "Remain anonymous" and mention it again |
