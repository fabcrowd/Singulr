# Singulr Terms of Service — source document

> **Template notice:** starting template only, not lawyer-reviewed. Obtain legal
> review before commercial use. The served copy lives at `static/terms.html`
> (route `/terms`); keep the two in sync when editing.

## What the terms must always disclose

1. **Data collected at verification** — device fingerprint (hash only), device
   values (screen size, pixel ratio, color depth, time zone, platform, touch
   points; one combined hash only), typing rhythm (numeric profile), writing
   style (statistical summaries, never raw messages), IP hash, Telegram account
   details, and per-attempt outcomes. To catch a sample sent again, at most two
   timing patterns per account and community are also kept for 7 days, from the
   first and the newest attempt that reached a decision, whatever the outcome:
   two lists of gaps between key presses with the typing speed taken out, no
   keys and no text. A daily clean-up removes these patterns after the 7 days,
   so they are kept for about 8 days at most. Also the random identifier that the verify page keeps in
   the browser's storage: only its hash is stored on the server, to recognise a
   banned device that returns and a second account in the same browser. It stays
   on the device until you clear the site's data; on the server the hash is kept
   with your profile and any ban record, which are not deleted automatically.
   Logged messages are removed after 30 days, except the newest logged message
   of each person in each chat, which is kept longer with the username and
   display name of that time. The record that an approved appeal cleared an
   account of some bans is kept until your account is banned again. A request to
   join whose link you never use is closed after 14 days.
   Action record — each action the bot or an admin took about your request or
   membership in a community (for example admitted, held, declined, banned),
   with your name at that time and the reason. It is removed after 365 days.
   For an admin, it also holds the admin's name and account id beside each
   action they took, for the same time.
2. **One profile across communities** — the verification profile is
   deployment-wide; accounts/devices proven to belong to the same person are
   linked internally, and banning one linked account may restrict all.
3. **Ban sharing** — on by default across participating communities; admins
   opt out per chat via `/security` (opt-out stops contribution only).
4. **Blockchain permanence** — ban records (fingerprint hash + category +
   severity + community id only, no PII) may be published to a public chain
   registry shared across operators; entries cannot be deleted, only marked
   overturned. When a person is let into a community that shares its bans, the
   hash of their device fingerprint and that community's id (its Telegram chat
   ID) may be published to the same registry, also if they were never banned.
   It is public and cannot be deleted. Nothing is published about the members of
   a community that keeps its bans private.
5. **Appeals & deletion** — appeal via the community's admins (reinstatement
   marks registry records overturned); local data deletion on request;
   on-chain records excluded.
6. **Acceptable use** — no automation/probing of verification, no ban evasion,
   penalty is a permanent network-wide ban.

## Where it is surfaced

- Verify page consent checkbox links `/privacy` and `/terms` (`static/verify.html`).
- Install prompt tells admins the chat participates in shared moderation
  intel unless opted out (`singulr/bot/chat_setup.py::_prompt_text`).
