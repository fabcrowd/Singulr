**Live — 2027-01-01.** The live bot runs image `singulr:f8376bc` since 2027-01-01 02:39 UTC, which holds everything on `master` up to pull request 28: the debugging fixes of 2026-12-31, the unban reach and the registry history. The settings from before are in `.env.bak-c160135` on the host, and a database backup from just before the deploy is `/var/backups/singulr/day-5.dump`. Going back to `singulr:c160135` needs no restore, because the deploy only added one nullable column and one empty table. Before that it ran `singulr:c160135`: the action log and the operator's `/dashboard` (pull request 22). The table `action_log` exists on the live database and started empty at 18:47 UTC on 2026-12-31. **`ADMIN_TELEGRAM_ID` is set on the host since 2027-01-01 03:36 UTC** to the owner's account, which the owner named that day; the app container was recreated and reads it, so `/dashboard` and `/reverify` answer that account. The id is kept out of this public repository, and the settings from before that change are in `.env.bak-before-admin-id` on the host. Nobody has yet confirmed `/dashboard` on the live bot from a Telegram account. Plan, review rounds and gate results: `tasks/todo.md`, "Chain: operator dashboard and action log".

**Live since 2027-01-01 — unban reach and registry history.** Three changes by the owner's order are on `master` and in the live image `singulr:f8376bc`. (1) An unban in Telegram's own list or by the operator's ban id now reaches as far as an appeal: the "Known banned user ID" records other chats hold only for that ban are lifted and the account is unbanned there, unless the operator or another trusted chat still bans it or a chat's admins kept the ban on an appeal. (2) With the on-chain registry on, a ban written before a group upgrade can be overturned again (`bans.chain_channel_id`, table `chat_former_ids`), and a ban whose fingerprint is only the hash of the account id is never written to the registry. (3) The admin card lists a device's registry history from other communities: bans, communities, categories, and how many bans were lifted; a history in which every ban was lifted admits with that note. The deploy created the column and the table at start; the registry is off on the live bot (`chain_enabled: false`), so the registry parts do nothing there until it is turned on. Open and recorded in `tasks/todo.md` under "Chain: unban reach, registry history, keyed hashes plan": duplicate ban rows dropped by a group upgrade can lose a registry record; upgrades from before this change have no stored former id; the clearance of an appeal is not recorded by the other unban paths. **The plan for keyed address hashes is written and not built:** `docs/plans/keyed-address-hashes.md`. **The registry contract is not deployed on Telcoin mainnet:** that needs the owner's funded wallet and an OpRail key, and the bot has no mainnet client yet.

**Live since 2027-01-01 — the five debugging rounds of 2026-12-31.** Three defects found outside the dashboard are fixed on `master`, and the fixes are in the live image `singulr:f8376bc`: (1) a member removed by another admin bot was recorded as banned by an admin and declined at the next request (live since the commit of 2026-12-30; fixed in `89b5482`); (2) the 14-day clean-up dropped a banned person the bot could not remove from the admins' list (`fa95cf6`); (3) a ban from a card whose removal never ran, or was refused in the Ban flow, left the person unlisted (`36fb6f4`, `15fd823`). A deploy of `master` is needed for them to take effect; the owner has not asked for it. The load run now has an eighth invariant that reconciles the action log with every decision. Hypotheses, probes, review rounds and what was left alone: `tasks/todo.md`, "Chain: five debugging rounds".

**Live since 2027-01-01 — the deep debugging with three skills of 2026-12-31.** A bug hunt, a security review and a code review of the code the five rounds did not cover found three defects, fixed on `master` and in the live image `singulr:f8376bc`: (1) a join request whose inbox write was committed but whose reply was lost was stored and not handled until a restart (`eeb9955`); (2) when Telegram did not confirm the decline of an already banned account's new request, the admins were told it was declined (`e337653`, corrected in `b6a589e`); (3) a group listed in `TRUSTED_CHANNEL_IDS` lost its trusted standing when Telegram upgraded it, so its bans stopped counting in the other chats (`4d3dba6`; a restart brings the old id back until the environment is changed). The Readme no longer says `FINGERPRINT_PUBLIC_KEY` turns on the Pro service: the page never used the key (`632f971`). **Open, for the owner:** (a) address hashes are SHA-256 with no key, so a leaked database gives up every IPv4 address in about 1.4 hours on one core; the fix needs a new server secret and a period of matching both hashes; (b) with the on-chain registry on, a ban written before a group upgrade can never be overturned on the chain (fix design in the plan: a `bans.chain_channel_id` column); (c) an unban made in Telegram's list or by the operator's ban id does not lift the refusals other chats stored because of that ban, only an appeal does, as the specification says. Lanes, probes, the rejected first version of fix (2) and the watch items: `tasks/todo.md`, "Chain: deep debugging with three skills".

**Next build — 2026-12-28.** Start with the [detection upgrade handoff](DETECTION_HANDOFF.md). The older deployment notes below are historical.

## HANDOFF_SUMMARY (2026-12-25, after the end-to-end suite, the detection tuning and its follow-up)

**Read this first.** Then `tests/e2e/EXPECTATIONS.md` (who must be admitted, noted, held or denied), `docs/BALANCE.md` (what was measured and what it costs), `tasks/todo.md` (Goal 2 status at the top, Goal 1 below it), `docs/DEPLOY_SHARED_HOST.md`.

---

### State

| Item | State |
|------|-------|
| `master` | Pull request 3 (end-to-end suite, hardening, install flow), pull request 4 (detection tuning) and pull request 5 (follow-up) merged, CI green on each |
| Unit tests | `python -m pytest -q`: 1800 passed; `scripts\verify.ps1`: ALL CHECKS PASSED |
| Load run | `powershell -File scripts\stress.ps1` (needs Docker): 666 joiners against the real app, Postgres and the fake Telegram server; all seven invariants pass, 0 server errors |
| Upgrade at size | `python scripts\upgrade_at_size.py` (needs Docker): 0.57 s on 50,000 profiles, 5,000 bans, 200,000 address sessions |
| Browser suite | `powershell -File scripts\e2e.ps1`: `E2E: PASS`, 237 rows, about 16 minutes on 8 shards; also runs in CI (job `e2e`, about 35 minutes) |
| Balance simulator | `powershell -File scripts\balance.ps1`: 64 of 72 legitimate joiners in with no admin action, 2 with a note, 6 held, 0 denied |
| Singulr on the VPS | **Running, idle.** `/opt/singulr`, Compose project `singulr`, image built from `master` after pull request 5 (`docker inspect singulr-app-1 --format '{{.Config.Image}}'` shows the tag), `BOT_TOKEN` empty |
| Public HTTPS | **Not there yet.** No host name, and the poker stack's Caddy has no route to Singulr |
| Live Telegram walkthrough | Admin side done on a PC with a local bot and three test groups (add the bot, rights, Protect, upgrade to a supergroup). **Joiner side never done**: it needs a second Telegram account and a public HTTPS address |

---

### What the two pull requests did

- **Pull request 3.** A fake Bot API server and a Playwright suite (desktop Chromium, Firefox, WebKit, Android Chromium, iPhone WebKit) that runs the real app as its own process; a balance simulator; the join check reworked so that legitimate people get in without an admin (1 of 72 before, 64 of 72 after); a one-chat install; group-to-supergroup upgrades followed; many attack vectors closed. Nine cold reviews.
- **Pull request 4.** Cross-community bugs fixed; IPv6 matched by /64; the server times the verification and recomputes typing gaps itself; a device profile that with a banned address holds another browser on the banned machine (R5b); a ban remembers further browser tokens; a typing link with thresholds by community size, evaluated on recorded human typing (`scripts\rhythm_eval.ps1`); a copied typing sample is held (R9d); a common phone model on a banned address holds instead of denies when members share it (R3b); the slow decision path went from 127 ms to 51 ms at the 95th percentile (`scripts\bench.ps1`). Four cold reviews, the last one ACCEPT.
- **Pull request 5.** A load run found that many denials at once exhausted the database connections and lost join requests; no connection is now held across a bot action, and a decision that cannot be carried out leaves the request listed under `/held`. The copied-typing rule also finds copies with up to 3 key events added or removed and copies of a denied account's sample, from a small pattern table kept for 7 days. Ban records keep the device profile and typing sample the rules need. Every request is back at or below its speed from before pull request 4 except submit (about 3 ms slower). Two cold reviews, the second one ACCEPT.
- **A live test with throwaway Telegram accounts is not possible.** Telegram disabled test accounts on its test servers (tdlib/td issue 3083); a real phone number is needed for each account. A driver for it sits on the local branch `live-sandbox`, unverified after sign-in and not merged.

### The server

- The TelcoinPoker API host: 1 vCPU, 2 GB, Ubuntu 24.04. Its address and SSH access are recorded in the TelPoker repository (`tasks/handoff.md`), not here, because this repository is public.
- It is the live TelcoinPoker host (`/opt/telcoinpoker`, Compose project `telcoinpoker`). Real people play there. Never restart, edit or update anything of that stack from this repo.
- Singulr's containers: `singulr-app-1` and `singulr-db-1`. `singulr-app-1` is on the Docker network `telcoinpoker_edge` under the name `singulr-app`.
- `/opt/singulr/.env` (mode 600) holds `POSTGRES_PASSWORD` and `ADMIN_API_KEY`, generated on the host and never shown. `PUBLIC_BASE_URL` is the placeholder `http://singulr.localhost`. A copy of the file from before each image change is beside it (`.env.bak-<old tag>`), and a database dump from before each change is in `/opt/singulr/data/`.
- Update: build with `docker build --platform linux/amd64 -t singulr:<commit> .` from a clean checkout, load it on the host, set `SINGULR_IMAGE` in `/opt/singulr/.env`, then `docker compose --env-file .env -f deploy/docker-compose.shared-host.yml up -d --no-build`. Check `/health` (`db_ok: true`) and the poker server's `healthz` and `readyz` before and after.

---

### Left for the owner

1. **A host name.** A DNS A record (no AAAA) pointing at the host, for example a subdomain at the registrar.
2. **A route in the poker stack's Caddy.** It is a change to the TelPoker repository (`infra/Caddyfile` and one env line in `infra/docker-compose.yml`), written out in `docs/DEPLOY_SHARED_HOST.md`. It was not made from this repo. Rolling it out recreates the poker Caddy, which drops open game connections for a few seconds.
3. **The bot token and the joiner-side walkthrough.** Put `BOT_TOKEN` and the HTTPS `PUBLIC_BASE_URL` in `/opt/singulr/.env`, restart with `up -d --no-build`, then join a protected group and a channel with a second Telegram account, on a phone and on a PC. Singulr needs a bot token of its own: two programs polling one token conflict.
4. **Three test groups** named "Singulr live test ..." were left in the owner's Telegram account by the admin-side walkthrough. They can be deleted.

### Known limits

The current list is in `docs/BALANCE.md` ("What it costs, stated plainly" and "Limits of the measurement") and in `tasks/todo.md` ("Goal 2 status", "Known limits"). The main ones:

- No physical phone was used: phones are Playwright device profiles of real browser engines.
- A banned person on a new device and a new network gets in; a scripted client that invents all its telemetry on a new account and network is not covered. Every signal the page sends comes from the client.
- Identical machines on a banned person's network are held for 30 days; identical phones behind a banned person's carrier address are denied unless a member has that phone model, then held.
- The submit request is about 3 ms slower than before pull request 4 (28 ms against 26 ms at the median) because of the copied-sample check.
- A join request is still lost if the app process is killed, or the database is down, while its decision is being carried out; the person can ask again.
- The load run was made on a development machine, not on the 1 vCPU host.
- Rate limits and queues are in memory, for a single worker.
