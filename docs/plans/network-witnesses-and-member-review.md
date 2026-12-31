# Design: network witnesses and member review

Proposed on 2026-12-30. **Nothing in this file is built.** No behavior changes until
`tests/e2e/EXPECTATIONS.md` changes, with the legitimate and evader counts before and after
(`docs/BALANCE.md`). Every number below is a starting value for the balance simulator, not a tuned one.
No count yet shows how many evaders this catches.

## The goal and how it is proved

- **End state.** One design that (1) tells admins in plain words when an applicant's network is hidden, and
  uses that fairly, and (2) finds probable returns of removed people among members who joined before the bot,
  in a chat where the bot holds no ban history.
- **Proof.** This file is on `master`, every claim about Telegram carries a source or the word "untested",
  and a cold review found no conflict left with "Limits that do not move".
- **Bound.** Two review rounds. Building is separate work, in the order under "Build order".

## Limits that do not move

From `tests/e2e/EXPECTATIONS.md`, `tasks/DETECTION_HANDOFF.md` and the owner's rule of 2026-12-30.

1. An automatic denial needs a match to an earlier ban. Everything new here ends in a note or a hold for an
   admin, never in a ban. Leaving and returning is never a ban.
2. A VPN adds no points anywhere and never holds or denies. It only removes weight from an address.
3. The verify page reads nothing before the consent box is ticked and Verify is pressed. What Telegram
   itself shows of an account (names, photo, bio) is handled as the watcher's records are today: named in
   `/privacy` with its purpose and period before any of it is stored.
4. A card says why in words and carries no address, phone number or hash.
5. One community never changes an outcome in another beyond R10. Every "ban" below means "a ban of this
   community" as the specification defines it, and every count of what is common or rare is this community's own.
6. A value the client sends never lowers an outcome.
7. New features start per chat in Off, then Observe, then Enforce.
8. No raw applicant address is sent to an outside service.

## The design in short

The repo today has no network intelligence, stores nothing about a banned account that never verified, and
cannot look at members who were there before the bot. Three ideas address that.

1. **Network witnesses.** Several sources each say where the applicant is: the address, the device, a
   second address, the path. A VPN shows as a disagreement between them, and the card states it in one
   sentence. A listed VPN or relay exit stops counting as evidence against a stranger, and every address a
   device shows is checked against bans, so a banned person behind a leaking VPN is matched on the home
   address again.
2. **A ban takes a picture.** At the moment of any ban, the bot stores what Telegram itself shows of the
   account: names, photo, bio, personal channel. The server sees these values; the browser does not choose
   them. A person who returns on a new device and network (E5, all four misses of the current simulation)
   is caught by this only if they reuse something visible. Changing the name and photo defeats it.
3. **The ban shadow.** For 30 days after a removal, each newcomer is compared with the removed account's
   picture. At install, the same comparison runs once over members already in the chat, against a history
   rebuilt from Telegram's own Removed users list.

## What Telegram lets a bot see

Checked on 2026-12-30 against Bot API 10.5 (2026-11-22) and the MTProto method pages. "Untested" means the
documentation does not settle it; see "Live tests before building".

| Fact | Status | Source |
|------|--------|--------|
| No Bot API method lists members or banned users. `getChatMember` answers for one known id and reports a banned account as `kicked`, with no date and no admin | documented | core.telegram.org/bots/api |
| `chat_member` updates carry the invite link used and whether the join came through a request | documented | same |
| Over MTProto with the same bot token, `channels.getParticipants`, `channels.getMessages`, `users.getFullUser` and `photos.getUserPhotos` say "Both users and bots can use this method" | documented | core.telegram.org/method/... |
| The Removed users filter of `channels.getParticipants` answers a bot that is an admin | **untested** | TDLib: "can be used only by administrators" |
| The `date` on a removed participant is the removal date. The constructor page calls it the join date | **untested** | core.telegram.org/constructor/channelParticipantBanned |
| `channels.getParticipants` returns at most 200 per call. A total near 10,000, and 200 on a broadcast channel, are community reports | partly documented | TDLib source; Telethon issue 580 |
| A supergroup member record has the join date and no inviter | documented | core.telegram.org/constructor/channelParticipant |
| `channels.getAdminLog` and `messages.getHistory` are for users only, so a bot cannot read the admin log | documented | method pages |
| A bot can fetch messages older than its own arrival by id | **untested** | `channels.getMessages` allows bots |
| `getChat` on a person returns bio, birthdate and personal channel. Whether it or `getUserProfilePhotos` answers for someone who never wrote to the bot | **untested** | Bot API `ChatFullInfo` |
| User ids rise with registration time | **no official statement** | open datasets only |
| A page opened inside Telegram uses the device's network, not Telegram's built-in proxy | secondary source only | to be tested |
| Bot developer terms 4.3 forbid collecting data "beyond what is essential" and building large datasets or machine learning models from it. API terms 1.5 forbid training models on platform data | documented | telegram.org/tos/bot-developers, core.telegram.org/api/terms |

The terms shape the design. Scoring uses fixed weights set by hand from the simulator and from published
research. Nothing is trained on what the bot sees in Telegram, and only the values a comparison needs are
stored. The owner should have the terms read by someone qualified before the import in Part 2 goes live.

## Part 1. Network witnesses

Telegram never shows a bot an address. A hidden network can only be seen on the verify page, after consent.

### The witnesses

| Witness | What it says | Who controls it | Evidence |
|---------|--------------|-----------------|----------|
| **The address** | Its kind, from a local, versioned database: home or carrier, hosting company, known VPN range, Tor exit, Apple Private Relay, Cloudflare WARP. Also its country | the server sees it | Lists are authoritative only for Tor and Private Relay. Paid feeds publish no independent accuracy. In one study 95% of residential proxy addresses looked residential |
| **The device** | The device's time zone, which the page already reads | the client | No published accuracy. A traveler fails it too |
| **A second address** | The address the device shows on the other IP family: the page fetches one small file from an IPv4-only and one from an IPv6-only host name of Singulr | the server sees it | RFC 8828 describes a split-tunnel VPN exposing "the ISP public address over which the VPN is running" |
| **The path** | The round trip through the browser minus the round trip from the server to the address itself. Over 50 ms means the device is far behind its address | measured by the server, but a client can add delay | CalcuLatency, USENIX Security 2024: 98% of direct visitors are under 50 ms; it finds 89% of VPNs on a testbed, 64% in the wild, and misses an exit within about 650 miles |

A WebRTC candidate would be a fifth witness. It is left out of the first version: it needs a STUN server
on Singulr's own host (an outside one would receive the address, against limit 8), the page would report
the value itself, and it is untested inside Telegram's browser.

### Two results, kept apart

**The class** comes from the address database alone, so no client value can change it. It is stored with
the address hash for the 30 days an address session is kept. The address itself is still never stored.

| Class | When | Meaning |
|-------|------|---------|
| `direct` | a home or carrier network | as today |
| `listed` | on the Tor, VPN, hosting, Private Relay or WARP list | a shared exit: it says nothing about who or where the person is |
| `unknown` | the database is missing or expired | as today |

**The remark** is one sentence for a card, built from all four witnesses. It changes no outcome and adds no
points. A device clock that disagrees with the address, with nothing else, is worded as "traveling or VPN".

### What changes

| # | Proposed rule |
|---|---------------|
| N1 | A `listed` address is not a person's address. Where a rule needs "the IP address of a ban" and that address is `listed`: R3 is decided as R3b (hold, or deny at strict); R5 gives no outcome and no points; R5b gives 40 points, a note, instead of a hold; the second-person-on-one-address points are not given |
| N2 | A second address that the server saw itself is checked against bans exactly like the first, when it is `direct`. It is never used to lift a match the first address made. It is stored on the address session beside the first, and a ban made later records both addresses of the banned account's last verification. As today, no attempt after a ban adds an address to that ban |

Nothing else. Because the class comes from the server's own database, N1 does not let a client lower its
outcome: a banned person at home is on a `direct` address and R3 denies as before. N2 only adds matches.
A person who opens the second-address file from another machine gains nothing, since N2 never removes a match.

### Existing rows that N1 changes

These must be written into the specification with counts before N1 is turned on.

| Row | Today | With N1 |
|-----|-------|---------|
| E2 where the ban's address is a listed exit and the person returns through that same exit | DENY (R3) | HOLD at open and balanced, DENY at strict (R3b) |
| E4 through the same listed exit | HOLD (R5b) | ADMIT+NOTE |
| L13 where the shared address is a listed exit | ADMIT+NOTE | ADMIT |
| Strict, a stranger on the listed exit of a ban at most 7 days old | HOLD (R5) | ADMIT |

The price is the first two rows: a returning person who stays on one VPN exit is held or noted instead of
denied or held. The gain is that strangers on a popular VPN stop being held and noted for it.

### What the admin sees

On a card that exists for another reason, with no address in it:

> Network: a hosting company in Germany. Device clock: New York time. This looks like a VPN, so the address
> is not counted for or against this person.

### Why a VPN can never decide

About 23% of internet users use a VPN. In Russia a 2026 poll found about 40%, and over half of people aged
18 to 45. In Iran a 2026 survey found 74% use a circumvention tool. One carrier address can stand for
thousands of phones. In many Telegram communities a VPN is the ordinary way to reach Telegram at all.

## Part 2. Member review

### Step 1. A ban takes a picture

Today a ban made in Telegram of a member who never verified stores no evidence, and a ban record has no
field for who made it or how. On every ban the bot stores:

- display name and username, read through the existing name normalization;
- a perceptual hash of the small profile photo;
- bio and personal channel, where Telegram answers;
- who removed the account and how the ban was learned (rule, admin button, Telegram, import, operator);
- the account's id, and this community's id mark at that moment.

**The id mark** is the highest account id this community had seen (as a member, an applicant or a removed
account) by a given moment. An account whose id is above the mark of a removal, by a margin, did not exist
when the removal was made. For a removal from before the bot, the mark is rebuilt from the member list: the
highest id among the accounts that joined before the removal. Telegram does not promise that ids rise with
time, so this is a supporting sign, never an identity sign, and live test 6 checks it.

A member's photo and bio text are not kept. They are read when a comparison runs. What is kept on the
member's record is the photo hash and keyed digests of the normalized name and the bio, because counting
how many accounts share a value ("rare", Step 4) needs them. The privacy text names them.

### Step 2. Rebuild the history at install

An admin starts this by hand from `/setup`. The bot says first what it will read and reports what it could not.

1. **Removed users.** If live test 1 passes, the bot reads the chat's Removed users list over MTProto with
   its own bot token (the operator's `api_id` and `api_hash`; no user account). A permanent removal by a
   human admin is recorded as a ban of this community, source "import", not shared, with a picture. It
   carries the removal date when Telegram gives one and is otherwise undated, never dated to the import:
   an undated ban is never "at most N days old" for R5, R5b or R12. Left
   out: a restriction with an end date (the bot ignores temporary bans today), and a removal by this bot.
   A removal by another bot is listed apart and counts only if the admin includes it.
2. **The picture of an imported removal** shows the account as it is on the day of the import, not as it
   was when removed. It is weaker for that, and the card says so.
3. **Publication.** The specification says every ban is published with its reason. An import of hundreds
   would flood the alerts chat. This needs a written exception: an import is published as one summary with
   its count, and Details lists the accounts.
4. **Members.** The same session reads the member list with join dates, up to Telegram's cap. Over the cap,
   the report says how many members were not read. It never says the whole chat was reviewed.
5. **If the list cannot be read.** Admins can teach the bot a past removal by sending the account's
   numeric id, which the bot confirms with `getChatMember`. Whether a bot can resolve a private person's
   username is untested, so only ids are taken. Such a ban has no date and no admin, and its card says
   "removed before Singulr was installed". Members become known as they write or change, and are compared then.

### Step 3. The return estimate

Where the import gives removal dates and the member list gives join dates, the bot counts, for each
removal, the members who joined in the following 14 days on an account above that removal's id mark, and
compares the count with the chat's ordinary 14 days. The install report gives one line, for example:

> Of 312 removals, 41 were followed within 14 days by a join from an account that did not exist at the
> removal. In an ordinary 14 days this chat gets 6 such joins.

It measures how much evasion the chat has before naming anyone, and it only sees people who are still
members. Published work found timing alone close to chance for naming a person, so Step 4 never uses it alone.

### Step 4. Compare an account with a removed account

**Who is compared.** A candidate is compared with a removal only when both hold: the candidate joined or
asked to join after the removal, and the candidate's account id is higher than the removed account's id.
This is the guard against framing. Someone who copies a member's name and photo onto a new account and gets
that copy banned does not get the member flagged, because the member was there first and their account is
older. The cost is that a second account the removed person already had in the chat is not found this way;
R6 and the linked-accounts list cover that case when devices are shared.

For an undated removal the first condition cannot be checked. Only the id condition applies, no supporting
sign is counted, and the line is 80 whatever N is. Two identity signs short of 80, such as a personal
channel and a name (65), give no card.

**Identity signs.** At least one is needed, or the score is zero.

| Identity sign | Points |
|---------------|--------|
| Same personal channel | 40 |
| Same profile photo, and the photo is rare | 35 |
| Same display name after normalization, and the name is rare (a common name is no sign and gives nothing) | 25 |
| Same bio text of 20 characters or more | 25 |
| Username one edit away, or the same stem with other digits | 20 |
| Writing matches under the watcher's existing rules | 20 |

| Supporting sign, counted only with an identity sign | Points |
|-----------------------------------------------------|--------|
| Account above the removal's id mark | 25 |
| Joined or asked within 1 day of the removal (within 7 days: 12; within 30 days: 5) | 20 |
| Came by the same rare invite link | 10 |
| The removed account now shows as deleted, and this one is above the id mark | 10 |

"Rare" means that at most two other accounts this community has seen share the value, once it has seen at
least 50. Before that nothing is rare, and a fixed list of common first names is never rare.

**The line.** A card needs 60 when one removal is compared. Comparing one account with N removals gives
about N times the false matches, so the line rises by 5 for each doubling of N, to 80 at 16 or more. N is
the number of removals the candidate is compared with under "Who is compared". The best match must lead the
second best by 15; otherwise the card says the person resembles several removed accounts. At most three
cards per removal, and one digest per chat per day.

Evidence behind the weights: on Wikipedia the median return was 4 days 20 hours after the ban; linked
usernames differ by 4 edits on average and random ones by 12; text alone ranks the right author first 16%
of the time with 400 words and 65% with 1,000. No study measures photo or name matching on Telegram.

### Step 5. What happens

A new outcome, **MEMBER NOTE**: the person stays a member and nothing in Telegram changes. The alerts chat
gets one card that names the member and the removal, lists the signs in words, and offers one main action,
**Ask to verify**, with Ban, Not the same person and Details beside it. "Not the same person" is remembered
for that pair. A removal that is lifted leaves every comparison, and its open cards are closed.

Ask to verify depends on the reverification work in `tasks/DETECTION_HANDOFF.md` and uses the consequence
the admin chose there. For a removal imported from before the bot there is no device evidence, so verifying
cannot prove the link: the card and the admin decide. Verifying enrolls the member's device, so a second
account in the same browser is seen (R6) and a later return meets the strong rules.

### Step 6. After install: the shadow in the join flow

Proposed rule R12: a join request at most 30 days after a ban of this community, from an account that is a
candidate under Step 4, is above that ban's id mark, and whose score against that ban reaches the line, is
ADMIT+NOTE at open and HOLD at balanced and strict. An account that reaches the line but is not above the
id mark is ADMIT+NOTE at every preset: a name, photo and username can be copied onto an older account
before it is banned, but the copier cannot make a real person's account newer than that ban. With an
identity sign and a score of 40 or more below the line, it adds 35 supporting points. It is a hold at most: a resemblance is not a match to the banned account, device or address. An
account with an appeal clearance for that ban is not compared with it. A person who joins a public group
without a request gets a MEMBER NOTE instead.

### Not covered

- A return on an account older than the removed one, or with a new name, photo and bio.
- A return after 30 days through the join flow; the member comparison at install has no such limit, but
  gives no timing points after 30 days.
- Framing by an older account. Someone whose account is older than a real person's can copy that person's
  name and photo and get the copy banned. The real person then gets a card as a member, or a note when
  asking to join, and "Not the same person" answers it. They are never held for it by R12 unless their own
  account was created after that ban.
- Hours of activity, sticker packs and reply targets. No study measures them, and storing them for every
  member is more than the comparison needs under Telegram's terms.

## Proposed additions to the specification

| Id | Who | Expected at balanced |
|----|-----|----------------------|
| L16 | Own device, commercial VPN | ADMIT |
| L17 | Apple Private Relay | ADMIT |
| L18 | Traveler: device clock at home, address abroad | ADMIT |
| L19 | Own device with another device profile, same listed exit as a ban at most 7 days old | ADMIT, no note (N1). With the same device profile: ADMIT+NOTE (40) |
| L23 | Real person whose name and photo an older account copied before being banned, asks to join the next day | ADMIT+NOTE, never a hold (not above the id mark) |
| L20 | Month-old account, joins the day after an unrelated removal | ADMIT, no card (no identity sign) |
| L21 | Same common first name as a removed account, joins the next day on a new account | ADMIT, no card (a common name is no identity sign) |
| L22 | Member whose name and photo were copied by an account that was then removed | no card (joined first, older account) |
| E14 | Storage cleared, VPN on, home address still shown on the other IP family | DENY (R3 through N2) when the ban recorded the home address of that family, which a ban made after N2 exists does |
| E15 | Removed before install, back the next day on a new account with the same rare photo, 16 or more removals imported | MEMBER NOTE (35 + 25 + 20 = 80) when the import gives dates; with no dates, no card (35) |
| E16 | E5 within a day, same rare photo and near-same username, new account | HOLD (R12: 35 + 20 + 25 + 20 = 100) |
| E17 | E5 with a new name, photo and bio | ADMIT, not covered |

## Before slice 2 can start

A builder needs these settled, and the list is part of slice 1:

- the ban columns (source, removing admin, id mark) and the picture table, as additive migrations in `singulr/db.py`;
- the photo hash (a 64-bit difference hash of the smallest photo size, a match at 6 differing bits or fewer) and a test set for it;
- the common-names list and the "rare" count, with tests at the 50-account boundary;
- the id mark's margin, from live test 6;
- the text for `/privacy`, `/terms` and `docs/TERMS.md`, published before anything is stored;
- what Observe records: the proposed outcome and its named signs per attempt, with no identifier in any metric.

## Data and retention

- On a ban: source, removing admin, id mark, the picture. Kept as long as the ban and removed when it is lifted.
- Per member and chat: join date and where it came from, invite link digest, the photo hash, keyed digests
  of the normalized name and the bio, and the proposed links to removals with their named signs and state.
  Deleted 30 days after the member leaves.
- On an address session: the class, the country, and the hash of a second address the server saw. Deleted
  with the session at 30 days.
- Found during the review, not part of this design: address hashes are plain SHA-256 with no key, and the
  IPv4 space is small enough to reverse them. A keyed hash would fix it.

## Build order

Each slice starts in Observe, is written test first, and ends with `powershell -File scripts\verify.ps1`
and the balance counts before and after.

1. The specification rows, the simulator personas, the privacy texts, and the list above.
2. A ban takes a picture; ban source and admin; the id mark. Bot API only, no new permission. R12 in Observe.
3. The address database, the class, N1, the remark.
4. The second address (N2), with the consent text naming it.
5. The member table from updates, the MEMBER NOTE card, and Ask to verify once reverification exists.
6. The import and the return estimate, if their live tests pass.
7. The path witness in the remark, if its live test passes.

## Live tests before building

These need a real supergroup and real accounts, which only the owner can supply.

1. Over MTProto as the bot: does the Removed users filter answer, what is `date`, and where is the cap?
2. Can the bot fetch a message sent before it joined, by id? (Not used in this version.)
3. Do `getChat` and `getUserProfilePhotos` answer for a member who never wrote to the bot, and for a removed account?
4. Does a page opened in Telegram show the device's network when Telegram's own proxy is on?
5. Do account ids in the bot's own records rise with first-seen dates, and with what spread?
6. From that spread, what margin makes "above the id mark" wrong less than once in a hundred?
7. Can the host measure the round trip to an applicant's address (ICMP from the container, or the edge's value)?
8. Can the bot resolve a private person's username to an id?

## Defaults taken, for the owner to change

- A permanent removal by a human admin found at import counts as a ban; one by another bot does not unless included.
- A VPN adds no points. A rule that added points for "hidden since the ban" was considered and dropped.
- Matching by VPN provider was considered and dropped: a banned account could pick a popular one.
- Reading old messages is left out even if live test 2 passes.
- The shadow lasts 30 days, as R5b does.

## Sources

- Telegram: core.telegram.org/bots/api, /bots/api-changelog, /bots/webapps, /method/channels.getParticipants,
  /method/channels.getMessages, /method/channels.getAdminLog, /constructor/channelParticipant,
  /constructor/channelParticipantBanned, /api/terms; telegram.org/tos/bot-developers; github.com/tdlib/td.
- Ramesh et al., "CalcuLatency", USENIX Security 2024: usenix.org/system/files/usenixsecurity24-ramesh.pdf
- RFC 8828, WebRTC IP address handling: rfc-editor.org/rfc/rfc8828.html
- Mi et al., residential proxies, IEEE S&P 2019: www-users.cse.umn.edu/~fengqian/paper/rpaas_sp19.pdf
- Apple, iCloud Private Relay egress ranges; check.torproject.org/torbulkexitlist; github.com/X4BNet/lists_vpn
- Niverthi, Verma, Kumar, "Characterizing, Detecting, and Predicting Online Ban Evasion", WWW 2022: arxiv.org/abs/2202.05257
- Kumar et al., "An Army of Me", WWW 2017: arxiv.org/abs/1703.07355
- Perito et al., "How Unique and Traceable are Usernames?": arxiv.org/abs/1101.5578
- Authorship on Reddit, ICDCS 2020: massimolamorgia.com/assets/pdf/Authorship_Attribution___ICDCS_2020.pdf
- NIST IR 8280 on one-to-many false matches
- VPN use: GWI 2025 (secondhand); Carnegie Endowment 2026 on Russia; ISPA 2026 survey on Iran. Several
  vendor and survey pages were read through summaries, so check the wording before quoting them elsewhere.
