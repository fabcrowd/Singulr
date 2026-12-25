# Singulr Terms of Service — source document

> **Template notice:** starting template only, not lawyer-reviewed. Obtain legal
> review before commercial use. The served copy lives at `static/terms.html`
> (route `/terms`); keep the two in sync when editing.

## What the terms must always disclose

1. **Data collected at verification** — device fingerprint (hash only), device
   values (screen size, pixel ratio, color depth, time zone, platform, touch
   points; one combined hash only), typing rhythm (numeric profile), writing
   style (statistical summaries, never raw messages), IP hash, Telegram account
   details, and per-attempt outcomes. The timing between key presses of every
   decided attempt is also kept for 7 days, to catch a sample sent again.
2. **One profile across communities** — the verification profile is
   deployment-wide; accounts/devices proven to belong to the same person are
   linked internally, and banning one linked account may restrict all.
3. **Ban sharing** — on by default across participating communities; admins
   opt out per channel via `/security` (opt-out stops contribution only).
4. **Blockchain permanence** — ban records (fingerprint hash + category +
   severity + community id only, no PII) may be published to a public chain
   registry shared across operators; entries cannot be deleted, only marked
   overturned.
5. **Appeals & deletion** — appeal via the community's admins (reinstatement
   marks registry records overturned); local data deletion on request;
   on-chain records excluded.
6. **Acceptable use** — no automation/probing of verification, no ban evasion,
   penalty is a permanent network-wide ban.

## Where it is surfaced

- Verify page consent checkbox links `/privacy` and `/terms` (`static/verify.html`).
- Install prompt tells admins the channel participates in shared moderation
  intel unless opted out (`singulr/bot/chat_setup.py::_prompt_text`).
