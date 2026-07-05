# Singulr deployment runbook

Production deployment for the FastAPI + Telegram bot stack using Docker Compose.

## Prerequisites

1. Install Docker Engine and Docker Compose v2 on the host.
2. Clone the Singulr repository and `cd` into the project root.
3. Copy `.env.example` to `.env` and fill in required values (see step 6).
4. Ensure ports `8000` (API) and `5432` (Postgres, optional external access) are available.
5. Rotate `BOT_TOKEN` in BotFather before pointing at a production channel.

## Environment

6. Set core variables in `.env`: `BOT_TOKEN`, `PUBLIC_BASE_URL`, and `DATABASE_URL` (Compose prod sets this automatically for the app service). `CHANNEL_ID` is optional — channels self-register via the multi-tenant onboarding flow (see Telegram setup); set it only to seed a single-tenant deployment. Optional: `ADMIN_API_KEY`, `LOG_JSON=true`, `VERIFY_RATE_LIMIT_PER_MINUTE=30`, chain fields (see On-chain ban registry).

### AI attack hardening (verify session)

7. **Verify session binding** (shipped): the verify page must complete precheck before submit. Precheck returns a one-time `challenge_secret`; the browser sends `challenge_proof` (HMAC-SHA256) on submit. Direct API replay without precheck returns HTTP 400 `challenge_invalid`. No extra env vars — secrets are per-token in the database (`verify_challenge_secret` column).

8. **Rate limits:** `VERIFY_RATE_LIMIT_PER_MINUTE` (default `30`) applies per client IP to both `/api/verify/precheck` and `/api/verify/submit`. Excess requests return HTTP 429.

9. **Reverse proxy:** when deployed behind a trusted load balancer, set `TRUSTED_PROXY_IPS` (comma-separated) so `X-Forwarded-For` is honored only from known proxy peers. Direct clients cannot spoof forwarded headers.

### Security presets (`/security` wizard)

10. **open** — highest auto-approve thresholds; network registry off by default.  
11. **balanced** — default production preset; moderate evasion sensitivity.  
12. **strict** — lower ban-evasion and similarity thresholds (more admin review). Upcoming automation controls (reqs 5–6) will escalate `webdriver` / synthetic keystroke signals to pending under strict channels via `automation_flag_mode`.

## Build and start

13. Build images: `docker compose -f docker-compose.yml -f docker-compose.prod.yml build`
14. Start the stack: `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d`
15. Confirm containers are healthy: `docker compose ps` (app should listen on `0.0.0.0:8000`).

## Health checks

16. Probe liveness: `curl -s http://localhost:8000/health | jq` — expect `status`, `version`, `uptime_seconds`, `db_ok`, and `bot_configured`.
17. Verify request tracing: `curl -si http://localhost:8000/health | grep -i x-request-id` — every response should include `X-Request-ID`.

## Admin API

18. When `ADMIN_API_KEY` is set, list bans: `curl -s -H "X-Admin-Key: $ADMIN_API_KEY" http://localhost:8000/api/admin/bans`
19. Requests without the header return HTTP 401; omitting `ADMIN_API_KEY` in `.env` disables the route (HTTP 503).

## Telegram setup (multi-tenant onboarding — primary path)

20. Add the bot to your protected channel as admin with permission to restrict members and read messages (for The Watcher). The bot DMs whoever added it with a role prompt — pick **Protected channel**. The channel is now a tenant owned by that user; no env vars required.
21. Add the bot to your admin group and pick **Admin alerts group**; add it to your log channel and pick **Log channel**. Each attaches to a specific protected channel (a channel picker appears if you own several). The bot confirms with a per-channel setup status.
22. Send `/setup` in a private chat with the bot at any time to re-prompt pending chats or review per-channel setup status; run `/security` to walk the policy wizard for a channel.
23. Join the channel with a test account to exercise the verify flow end-to-end.
24. **Single-tenant env fallback:** `CHANNEL_ID`, `ADMIN_OPS_CHAT_ID`, and `LOG_CHANNEL_ID` in `.env` seed the first tenant's chats when set. Registered secondary tenants never inherit these globals — they must attach their own ops/log chats via onboarding.

## On-chain ban registry (optional)

Shares ban intelligence across independent deployments via `BanRegistry.sol` on the Telcoin Adiri testnet (chain id 2017, `https://rpc.telcoin.network` — the config defaults). Only fingerprint hashes go on-chain, no PII. Skip this section to run local-only; reads/writes stay disabled until both `CONTRACT_ADDRESS` and `WALLET_PRIVATE_KEY` are set.

25. **Wallet hygiene:** create a dedicated registrar wallet for the bot, funded only with faucet TEL. Its key lives in plaintext `.env` on the host — never reuse a wallet that holds value, and never use the contract owner/deployer key as the bot's operating key in production.
26. Fund the deploying wallet with testnet TEL from the Telcoin Adiri faucet.
27. Deploy: set `WALLET_PRIVATE_KEY` (deployer) in `.env`, then `npx hardhat run scripts/deploy.js --network adiri`. The deployer becomes contract owner and a registrar automatically.
28. Set `CONTRACT_ADDRESS` to the deployed address in `.env`. If the bot operates with a different wallet than the deployer, call `setRegistrar(<botWallet>, true)` as the owner — all writes are `onlyRegistrar` — and put the bot wallet's key in `WALLET_PRIVATE_KEY`.
29. Restart the app, then confirm `curl -s http://localhost:8000/health` shows `"chain_enabled": true`.
30. Behavior once enabled: bans/fingerprints are written best-effort (a chain outage never blocks a local ban). Registry reads fail open: if the chain is unreachable during verification, the user proceeds through local checks and any approval is annotated in the ops/log output with an "on-chain registry unreachable" warning. **Sharing is on by default** — every channel contributes its bans to cross-channel intel (locally and on-chain) unless its admin opts out via the `/security` wizard's network question; opted-out channels keep their bans private to their own channel but still benefit from others' shared bans.

## Social profiling (optional)

31. Copy `data/social_blocklist.example.json` to a persistent path on the host; set `SOCIAL_BLOCKLIST_PATH` in `.env` (mounted into the app container if using Compose).
32. Optionally set `SOCIAL_API_URL` and `SOCIAL_API_KEY` for an external scoring HTTP API. Channels must opt in via the bot **`/security`** wizard (v3) — toggle **External API** on question 7.
33. Channel admins run `/security` in a private chat to set instant-ban categories (question 6) and social profiling toggles. Wizard version 3 persists `instant_ban_categories`, `social_profiling_enabled`, and `social_external_api_enabled`.

## Operations

34. Tail logs: `docker compose logs -f app` — with `LOG_JSON=true`, lines are JSON access events from `singulr.access`.
35. Rate limits: verify endpoints allow `VERIFY_RATE_LIMIT_PER_MINUTE` requests per client IP per minute; excess returns HTTP 429.
36. Database backups: snapshot the `singulr_pg` Docker volume or use `pg_dump` against the `db` service.
37. Upgrades: pull latest code, rebuild (`docker compose ... build`), and `up -d` with the same compose files.

## Rollback

38. Stop the stack: `docker compose -f docker-compose.yml -f docker-compose.prod.yml down`
39. Restore the previous image tag or git revision, restore DB backup if schema changed, then repeat build/start steps before re-enabling Telegram traffic.
