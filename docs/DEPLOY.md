# Singulr deployment runbook

Production deployment for the FastAPI + Telegram bot stack using Docker Compose.

## Prerequisites

1. Install Docker Engine and Docker Compose v2 on the host.
2. Clone the Singulr repository and `cd` into the project root.
3. Copy `.env.example` to `.env` and fill in required values (see step 6).
4. Ensure port `8000` (API) is available on the host (Postgres stays internal in the prod overlay).
5. Rotate `BOT_TOKEN` in BotFather before pointing at a production channel.

## Environment

6. Set core variables in `.env`: `BOT_TOKEN`, `PUBLIC_BASE_URL`, and `DATABASE_URL` (Compose prod sets this automatically for the app service). `CHANNEL_ID` is optional — channels self-register via the multi-tenant onboarding flow (see Telegram setup); set it only to seed a single-tenant deployment. Optional: `ADMIN_API_KEY`, `ADMIN_TELEGRAM_ID` (numeric id for `/reverify`), `LOG_JSON=true`, `VERIFY_RATE_LIMIT_PER_MINUTE=30`, chain fields (see On-chain ban registry).

### AI attack hardening (verify session)

7. **Verify session binding** (shipped): the verify page must complete precheck before submit. Precheck returns a one-time `challenge_secret`; the browser sends `challenge_proof` (HMAC-SHA256) on submit. Direct API replay without precheck returns HTTP 400 `challenge_invalid`. No extra env vars — secrets are per-token in the database (`verify_challenge_secret` column).

8. **Rate limits:** each verification link allows 10 prechecks and 10 submits per minute. `VERIFY_RATE_LIMIT_PER_MINUTE` (default `30`) applies per client IP only to requests that carry no valid link, so many people behind one mobile carrier address are not blocked. Excess requests return HTTP 429. A request body over 65,536 bytes returns HTTP 413. The limits are held in memory: run one app process per deployment.

9. **Reverse proxy:** when deployed behind a trusted load balancer or Caddy, set `TRUSTED_PROXY_IPS` (comma-separated) so `X-Forwarded-For` is honored only from known proxy peers. Direct clients cannot spoof forwarded headers. The client address is the first `X-Forwarded-For` entry from the right that is not in the list, so list every proxy between the visitor and the app (a load balancer and Caddy behind it are two), each by its exact address: a hop left out becomes every visitor's address. See `deploy/Caddyfile.example` for a DuckDNS/HTTPS template.

### Security presets (`/security` wizard)

A chat whose admin never runs `/security` behaves as **balanced**. At every level a banned account, a banned browser, and a banned device on the same network as its ban are refused, and everyone else not listed below is let in. The rules are specified in `tests/e2e/EXPECTATIONS.md` and measured in `docs/BALANCE.md`.

10. **open** — holds automated browsers and typing scripts for the admin. A device like a banned one that no member has, a second account in one browser, and a ban from another community are let in with a note.  
11. **balanced** — holds a device like a banned one that no member has, a second account in one browser, a ban from another community, automated browsers, and many warning signs together. A common device like a banned one, and a network used by someone banned in the last 7 days, are let in with a note.  
12. **strict** — holds every device like a banned one and every network used by someone banned in the last 7 days. At every level, automation signals and profile list matches go to an admin for review. Only a match to an earlier ban can trigger automatic denial.

## Build and start

13. Build images: `docker compose -f docker-compose.yml -f docker-compose.prod.yml build`
14. Start the stack: `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d`
15. Confirm containers are healthy: `docker compose -f docker-compose.yml -f docker-compose.prod.yml ps` (the app is published on `127.0.0.1:8000`, so only the host itself reaches it; other machines go through the proxy of step 20).

## Health checks

16. Probe liveness: `curl -s http://localhost:8000/health | jq` — expect `status`, `version`, `uptime_seconds`, `db_ok`, and `bot_configured`.
17. Verify request tracing: `curl -si http://localhost:8000/health | grep -i x-request-id` — every response should include `X-Request-ID`.

### Check it is working

`/health` returns HTTP 200 and `"status": "ok"` when all is well. HTTP 503 means the database or the bot is down, so the Docker healthcheck fails. A configuration mistake gives `"status": "degraded"` with HTTP 200. The start-up log (`docker compose -f docker-compose.yml -f docker-compose.prod.yml logs app`) names the variable to fix.

| Field | Meaning | When it is wrong |
|-------|---------|------------------|
| `status` | `ok` or `degraded` | Read the other fields, then the log |
| `db_ok` | The database answers | `false` (503): check `DATABASE_URL` and the `db` container |
| `bot_configured` | `BOT_TOKEN` is set | `false` is normal while a host waits for its token; the app is healthy |
| `bot_running` | The bot is receiving updates | `false` with a token, after 60 seconds (503): see below |
| `chain_enabled` | `CONTRACT_ADDRESS` and `WALLET_PRIVATE_KEY` are set | `false` is the default |
| `chain_available` | The contract could be loaded | `false` with the chain enabled: `artifacts/` is missing (run `npm run compile`, rebuild) or the address or key is invalid |
| `version`, `uptime_seconds` | Build version and age | A small age again and again means the app is restarting |

Log lines behind a bot or configuration failure:

- `BOT_TOKEN is malformed or was rejected`: copy the token from @BotFather again and restart. The web side stays up.
- `Another program is polling Telegram with the same BOT_TOKEN`: stop the other copy. It clears by itself about two minutes after the other copy stops.
- `PUBLIC_BASE_URL must be the public https:// address`: verification links would not open.
- `ADMIN_API_KEY is empty` or `a well-known placeholder`: set a long random value. A placeholder lets anyone use the operator API.

Logs never contain the bot token or verification-link tokens, and web access lines carry no client address. `LOG_LEVEL` sets the detail (default `INFO`). Once a day the app deletes links 8 days after they expire, IP session rows older than 30 days (or `ATTEMPT_INTEL_WINDOW_DAYS` when that is longer, keeping each member's last admission), and logged message features older than 30 days (keeping each person's newest message in each chat). With the chain on, a link used with the fallback id (a blocked fingerprint script) is not deleted: at the same 8 days it is stripped of the account id, names, language, photo flag, chat title, profile analysis and challenge secret, so that only the fallback id, the chat id, the dates and the dead link string stay for the watcher. Bans, profiles and chat registrations are never deleted.

## Smoke test

18. After compose is up (or after pointing Caddy at the app), run `powershell -File scripts\smoke-deploy.ps1` locally, or `powershell -File scripts\smoke-deploy.ps1 -BaseUrl https://your.duckdns.org` against the public HTTPS URL. Expect health, `/verify`, and static CSS to pass; with `ADMIN_API_KEY` set, the admin bans probe runs too.

## HTTPS / hosting (Oracle + DuckDNS + Caddy)

19. Provision an always-on VM (Oracle Cloud Always Free ARM Ubuntu is the agreed plan), open ports 80/443, and point a DuckDNS (or other) hostname at the VM. Use the checkbox runbook in `docs/PHASE_A_CHECKLIST.md`.
20. Install Caddy and use `deploy/Caddyfile.example` (replace the hostname). Set `PUBLIC_BASE_URL=https://your.duckdns.org` and `TRUSTED_PROXY_IPS` to the proxy peer IP(s) seen by the app container.
21. Re-run smoke against the HTTPS base URL before inviting strangers.

## Admin API

22. When `ADMIN_API_KEY` is set, list bans: `curl -s -H "X-Admin-Key: $ADMIN_API_KEY" http://localhost:8000/api/admin/bans`
23. Requests without the header return HTTP 401; omitting `ADMIN_API_KEY` in `.env` disables the route (HTTP 503).

**Appeals only you can answer.** A `/appeal` about your own ban, or about the ban of a community that no longer uses the bot, goes to no chat admin. The app logs a warning with the appeal's number, and posts a short notice in the alerts group of `CHANNEL_ID` when that chat has one. Both routes below take the header `X-Admin-Key`.

- List appeals: `curl -s -H "X-Admin-Key: $ADMIN_API_KEY" http://localhost:8000/api/admin/appeals`
- Lift a ban: `curl -s -X POST -H "X-Admin-Key: $ADMIN_API_KEY" -H "Content-Type: application/json" -d '{"ban_id": 1}' http://localhost:8000/api/admin/unban` (use the `ban_id` of the appeal). It closes the appeal and tells the person; the answer says whether they could be told.
- There is no route that refuses an appeal: leaving the ban in place is the refusal, and the person can ask again after 7 days.

## Telegram setup (multi-tenant onboarding — primary path)

An install needs one chat. The admin must have started the bot in private once, so it can message them.

24. Add the bot to the chat you want to protect, as an administrator with **Invite Users via Link** (some apps call it Add Users, a channel calls it Add Subscribers). In a group also turn on **Ban Users**. Giving a bot these rights in an ordinary group makes Telegram upgrade it to a supergroup with a new chat id; the bot moves its records to the new id and sends the admin a new invite link. Telegram sends join requests only to a bot that has the invite right, and the bot needs it to approve them. The bot never restricts or unmutes anyone, so it does not need Restrict Members for admissions. The bot messages whoever added it in private: tap **Protect this chat**. No env vars are required.
25. The bot answers with the invite link (it already requires approval). Share it. Everyone who uses it is checked before they get in. Anything that needs a decision comes to the installing admin in private.
26. Optional: add the bot to a staff group and pick **Alerts group** so decisions go there instead; add it to a **log group or channel** and pick **Log chat**. The bot posts there a record of every decision: one line each time someone is let in, held, refused, approved, declined, banned or unbanned, an appeal is opened or answered, a join request is closed after 14 days or a name changes. `/held` lists who is waiting. Each attaches to one protected chat (a picker appears if you own several).
27. Send `/setup` in private at any time to see each chat's status or get the invite link again; `/security` changes the level; `/held` lists everyone who is waiting for a decision; a banned person can send `/appeal` to the bot. Join with a spare account through the link to try the flow end to end.
28. **Single-tenant env fallback:** `CHANNEL_ID`, `ADMIN_OPS_CHAT_ID`, and `LOG_CHANNEL_ID` in `.env` seed the first protected chat when set. Chats added through the bot never inherit these: they use their own alerts and log chats, or the installing admin's private chat. If Telegram upgrades a group named here to a supergroup, its id changes: the bot logs an error that names the variable and the new id, and you must set the new id in `.env`. The same holds for a group listed in `TRUSTED_CHANNEL_IDS`, and until `.env` is changed its bans stop counting in the other chats after each restart.

## On-chain ban registry (optional)

Shares ban intelligence across independent deployments via `BanRegistry.sol` on the Telcoin Adiri testnet (chain id 2017, `https://rpc.telcoin.network` — the config defaults). Only fingerprint hashes go on-chain, no PII. Skip this section to run local-only; reads/writes stay disabled until both `CONTRACT_ADDRESS` and `WALLET_PRIVATE_KEY` are set.

29. **Wallet hygiene:** create a dedicated registrar wallet for the bot, funded only with faucet TEL. Its key lives in plaintext `.env` on the host — never reuse a wallet that holds value, and never use the contract owner/deployer key as the bot's operating key in production.
30. Fund the deploying wallet with testnet TEL from the Telcoin Adiri faucet.
31. Deploy: set `WALLET_PRIVATE_KEY` (deployer) in `.env`, then `npx hardhat run scripts/deploy.js --network adiri`. The deployer becomes contract owner and a registrar automatically.
32. Set `CONTRACT_ADDRESS` to the deployed address in `.env`. If the bot operates with a different wallet than the deployer, call `setRegistrar(<botWallet>, true)` as the owner — all writes are `onlyRegistrar` — and put the bot wallet's key in `WALLET_PRIVATE_KEY`.
33. Restart the app, then confirm `curl -s http://localhost:8000/health` shows `"chain_enabled": true`.
34. Behavior once enabled: bans/fingerprints are written best-effort (a chain outage never blocks a local ban). Registry reads fail open: if the chain is unreachable during verification, the user proceeds through local checks and any approval is annotated in the ops/log output with an "on-chain registry unreachable" warning. **Sharing is on by default** — every channel contributes its bans to cross-channel intel (locally and on-chain) unless its admin opts out via the `/security` wizard's network question; opted-out channels keep their bans private to their own channel but still benefit from others' shared bans. The admin card of a person whose device has registry entries from other communities counts those bans (times, communities, categories) and how many were lifted (the latest 50 entries; this chat's own are left out); when all of them were lifted the person is admitted with that note, at every preset. The registry holds no reason for an unban.

## Social profiling (optional)

35. Copy `data/social_blocklist.example.json` to `data/social_blocklist.json` on the host, fill it in, and set `SOCIAL_BLOCKLIST_PATH=data/social_blocklist.json` in `.env`. Both Compose setups mount the `data/` folder read-only into the app container, so keep the file there; it must be readable by other users (`chmod 644`), because the app runs as its own user. Recreate the app, then check the start-up log: a blocklist that cannot be read is reported there, and `/health` says `degraded`.
36. Optionally set `SOCIAL_API_URL` and `SOCIAL_API_KEY` for an external scoring HTTP API. Each chat must opt in: step 3 of the `/security` wizard shows an **Outside risk service** switch when the URL is set.
37. Chat admins run `/security` in a private chat. Step 3 turns name checks on or off and, when a blocklist is loaded, picks the instant-ban categories. The wizard stores `instant_ban_categories`, `social_profiling_enabled`, and `social_external_api_enabled`.

## Operations

38. Tail logs: `docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f app` — with `LOG_JSON=true`, lines are JSON access events from `singulr.access`.
39. Rate limits: see step 8; excess returns HTTP 429.
40. Database backups: snapshot the `singulr_pg` Docker volume or use `pg_dump` against the `db` service.
41. Upgrades: pull latest code, rebuild (`docker compose ... build`), and `up -d` with the same compose files.

## Rollback

42. Stop the stack: `docker compose -f docker-compose.yml -f docker-compose.prod.yml down`
43. Restore the previous image tag or git revision, restore DB backup if schema changed, then repeat build/start steps before re-enabling Telegram traffic.
