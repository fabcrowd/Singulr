## HANDOFF_SUMMARY (2026-12-24, after the end-to-end suite and the detection tuning)

**Read this first.** Then `tests/e2e/EXPECTATIONS.md` (who must be admitted, noted, held or denied), `docs/BALANCE.md` (what was measured and what it costs), `tasks/todo.md` (Goal 2 status at the top, Goal 1 below it), `docs/DEPLOY_SHARED_HOST.md`.

---

### State

| Item | State |
|------|-------|
| `master` | Pull request 3 (end-to-end suite, hardening, install flow) and pull request 4 (detection tuning) merged, CI green on both |
| Unit tests | `python -m pytest -q`: 1687 passed; `scripts\verify.ps1`: ALL CHECKS PASSED |
| Browser suite | `powershell -File scripts\e2e.ps1`: `E2E: PASS`, 237 rows, about 16 minutes on 8 shards; also runs in CI (job `e2e`, about 35 minutes) |
| Balance simulator | `powershell -File scripts\balance.ps1`: 64 of 72 legitimate joiners in with no admin action, 2 with a note, 6 held, 0 denied |
| Singulr on the VPS | **Running, idle.** `/opt/singulr`, Compose project `singulr`, image built from `master` after pull request 4 (`docker inspect singulr-app-1 --format '{{.Config.Image}}'` shows the tag), `BOT_TOKEN` empty |
| Public HTTPS | **Not there yet.** No host name, and the poker stack's Caddy has no route to Singulr |
| Live Telegram walkthrough | Admin side done on a PC with a local bot and three test groups (add the bot, rights, Protect, upgrade to a supergroup). **Joiner side never done**: it needs a second Telegram account and a public HTTPS address |

---

### What the two pull requests did

- **Pull request 3.** A fake Bot API server and a Playwright suite (desktop Chromium, Firefox, WebKit, Android Chromium, iPhone WebKit) that runs the real app as its own process; a balance simulator; the join check reworked so that legitimate people get in without an admin (1 of 72 before, 64 of 72 after); a one-chat install; group-to-supergroup upgrades followed; many attack vectors closed. Nine cold reviews.
- **Pull request 4.** Cross-community bugs fixed; IPv6 matched by /64; the server times the verification and recomputes typing gaps itself; a device profile that with a banned address holds another browser on the banned machine (R5b); a ban remembers further browser tokens; a typing link with thresholds by community size, evaluated on recorded human typing (`scripts\rhythm_eval.ps1`); a copied typing sample is held (R9d); a common phone model on a banned address holds instead of denies when members share it (R3b); the slow decision path went from 127 ms to 51 ms at the 95th percentile (`scripts\bench.ps1`). Four cold reviews, the last one ACCEPT.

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
- The submit request is about 15 ms slower than before pull request 4 (42 ms against 27 ms at the 95th percentile) because of the copied-sample check.
- Rate limits and queues are in memory, for a single worker.
