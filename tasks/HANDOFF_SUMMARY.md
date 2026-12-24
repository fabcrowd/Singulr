## HANDOFF_SUMMARY (2026-12-24 — staged on the TelcoinPoker VPS)

**Read this first.** Then `docs/DEPLOY_SHARED_HOST.md`, `tasks/todo.md`, `tasks/lessons.md` (2026-12-24), `docs/PHASE_A_CHECKLIST.md` section 7.

The Oracle + DuckDNS plan of 2026-07-20 is replaced: the owner asked for the existing TelcoinPoker server instead.

---

### State

| Item | State |
|------|-------|
| `master` | `717910a` (pull request 1 merged; CI green) |
| `scripts/verify.ps1` | PASS: 466 pytest, Ruff, Hardhat compile, 6 contract tests |
| Autopilot packs | All complete |
| Singulr on the VPS | **Running, idle.** `/opt/singulr`, Compose project `singulr`, image `singulr:717910a`, `BOT_TOKEN` empty |
| Public HTTPS | **Not there yet.** No host name, and the poker stack's Caddy has no route to Singulr |
| Live Telegram walkthrough | **Never done.** Nothing in the join flow has been seen against live Telegram |
| Production bar | `REPO_LEAD_BLOCKED` on the three owner items below |

---

### What changed on 2026-12-24

- **Join approval fixed.** A verified user was never admitted: `grant_access` only called `restrict_chat_member`. It now approves the pending join request. A Telegram error becomes an `ADMIT_FAILED` alert with a retry button, and the verify page shows "under review". Details in `tasks/lessons.md`.
- **Shared-host deploy files.** `deploy/docker-compose.shared-host.yml`, `.dockerignore`, `docs/DEPLOY_SHARED_HOST.md`.
- **Ruff rule set stated** in `pyproject.toml`. CI installs the newest Ruff, and 0.17.8 reported 81 findings on `master` that 0.15.20 did not.

### The server

- The TelcoinPoker API host: 1 vCPU, 2 GB, Ubuntu 24.04. Its address and SSH access are recorded in the TelPoker repository (`tasks/handoff.md`), not here, because this repository is public.
- It is the live TelcoinPoker host (`/opt/telcoinpoker`, Compose project `telcoinpoker`). Real people play there. Never restart, edit or update anything of that stack from this repo.
- Singulr's containers: `singulr-app-1` (about 100 MB, cap 400 MB) and `singulr-db-1` (about 35 MB, cap 256 MB). `singulr-app-1` is on the Docker network `telcoinpoker_edge` under the name `singulr-app`; the poker Caddy is `172.30.57.10` there.
- `/opt/singulr/.env` (mode 600) holds `POSTGRES_PASSWORD` and `ADMIN_API_KEY`, generated on the host and never shown. `PUBLIC_BASE_URL` is the placeholder `http://singulr.localhost`.
- Shorthand on the host: `cd /opt/singulr && docker compose --env-file .env -f deploy/docker-compose.shared-host.yml ps`.
- Checked after the start: `/health` answers `db_ok: true` inside the app and from the poker Caddy container; the host listens on the same ports as before the start; `api.telcoinpoker.com/healthz` and `/readyz` answer 200.

---

### Left for the owner

1. **A host name.** A DNS A record (no AAAA) pointing at the host, for example a subdomain at the registrar.
2. **A route in the poker stack's Caddy.** It is a change to the TelPoker repository (`infra/Caddyfile` and one env line in `infra/docker-compose.yml`), written out in `docs/DEPLOY_SHARED_HOST.md`. It was not made: on 2026-12-24 another session had uncommitted edits to the same compose file (worktree `TelcoinPoker-telegram`, a Telegram help bot for the poker site). Rolling it out recreates the poker Caddy, which drops open game connections for a few seconds.
3. **The bot token and the walkthrough.** Put `BOT_TOKEN` and the HTTPS `PUBLIC_BASE_URL` in `/opt/singulr/.env`, restart with `up -d --no-build`, then do `docs/PHASE_A_CHECKLIST.md` section 7 in a channel and in a group. Singulr needs a bot token of its own: two programs polling one token conflict, so it cannot share the poker help bot's.

### Known limits (not fixed)

- `get_chat_member` for a requester who never joined has not been seen live. If Telegram refuses it, every approval lands in `ADMIT_FAILED`.
- If approve succeeds and lifting the restriction fails, the user is in the chat but shown as under review until an admin presses Approve (retry).
- The bot drops updates queued while it was down, so join requests sent during a restart stay pending in Telegram.
- With no saved `/security` policy, a channel's review cards use `LOG_CHANNEL_ID` as the alerts chat (`singulr/services/channel_policy.py:61`). Check tenant routing before a second community installs the bot.
- Findings from a read of the code on 2026-12-24, not verified one by one: the Docker image has no `artifacts/`, so the chain mirror cannot work in a container; `tokens`, `ip_sessions` and `messages` are never pruned; `/health` answers 200 when degraded; IP hashes are unsalted SHA-256.
- `README.md` "Project status" is dated 2026-06-27 and is out of date.
- P1-9 (shared rate limiter) and P1-11 (token count race) stay deferred for a single worker.
