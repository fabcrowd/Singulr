# Singulr on a shared host

For the poker VPS, use the [independent tunnel](DEPLOY_TUNNEL.md) to avoid changing or restarting Caddy.
The instructions below describe the alternative that shares a proxy.

Use this runbook when the server already runs another Docker Compose stack whose reverse proxy owns ports 80 and 443.
`docs/DEPLOY.md` is the runbook for a server of Singulr's own.

Written 2026-12-24 for the TelcoinPoker API host (Spaceship VPS, 1 vCPU, 2 GB, Ubuntu 24.04). There the proxy is the
`caddy` service of the TelPoker repository's `infra/docker-compose.yml`, on the Docker network `telcoinpoker_edge` at
the fixed address `172.30.57.10`.

## How it fits together

```
visitor --https--> the host's Caddy (ports 80/443, other stack)
                        |  site block for Singulr's host name
                        v
                   singulr-app:8000  (this stack, no published port)
                        |
                        v
                   db (Postgres 16, internal network, no way out)
```

- `deploy/docker-compose.shared-host.yml` starts two containers, `app` and `db`, as the Compose project `singulr`.
- `app` joins the proxy's network under the name `singulr-app`. Nothing of Singulr listens on the host itself.
- The bot talks to Telegram by long polling, so Telegram never calls the server. Only the verify page needs the proxy.
- Memory is capped (`app` 400 MB, `db` 256 MB), so Singulr is stopped before it can starve the host's first tenant.

## What the other stack must provide

Two things, both changes to that stack's repository. They go out with that stack's own update procedure, never as a
hand edit on the host.

First, the proxy container must receive the host name. In the proxy service of that stack's compose file:

```
    environment:
      SINGULR_SITE_ADDRESS: ${SINGULR_SITE_ADDRESS:-http://singulr.localhost}
```

Second, one site block in its Caddyfile:

```
{$SINGULR_SITE_ADDRESS:http://singulr.localhost} {
	encode
	request_body {
		max_size 256KB
	}
	header {
		Strict-Transport-Security "max-age=31536000"
		-Server
	}
	reverse_proxy singulr-app:8000
}
```

- Caddy must not set `trusted_proxies`. It then ignores an `X-Forwarded-For` sent by the visitor and writes the address
  of the TCP peer, which is what Singulr reads.
- While `SINGULR_SITE_ADDRESS` is unset the block answers only for `singulr.localhost`, so it changes nothing.
- While Singulr is stopped the block answers 502 for Singulr's name only.

## Values in `.env` on the host

Copy `.env.example` to `.env`, `chmod 600 .env`, and set these besides the values `docs/DEPLOY.md` lists:

| Value | Meaning |
|---|---|
| `POSTGRES_PASSWORD` | Generate on the host: `openssl rand -hex 24`. Hex only, because it is placed in a database URL |
| `EDGE_NETWORK` | The proxy's Docker network, for example `telcoinpoker_edge` (`docker network ls`) |
| `EDGE_PROXY_IP` | The proxy's address on that network, for example `172.30.57.10` |
| `SINGULR_IMAGE` | The image tag loaded on the host, for example `singulr:<commit>` |
| `PUBLIC_BASE_URL` | `https://<Singulr's host name>`, no trailing slash |
| `ADMIN_API_KEY` | Generate on the host: `openssl rand -hex 32` |
| `LOG_JSON` | `true` |
| `BOT_TOKEN` | Leave empty for the first start. Set it last, when the host name answers over HTTPS |

Check `EDGE_PROXY_IP` against the running proxy; a wrong value does not stop the app, it makes every visitor look like
one address:

```
docker inspect <proxy container> --format '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}'
```

## Build the image off the host

A one-core host should not compile Python packages beside a live service. Build on your own computer and load the
image over SSH:

```
docker build --platform linux/amd64 -t singulr:<commit> .
docker save singulr:<commit> | gzip | ssh -p <port> <user>@<host> 'gunzip | docker load'
```

## Start

On the host, in the cloned repository:

```
alias sdc='docker compose --env-file .env -f deploy/docker-compose.shared-host.yml'
sdc config --quiet          # prints nothing when every value is set
sdc up -d --no-build
sdc ps                      # both services healthy
docker exec singulr-app-1 curl -s http://127.0.0.1:8000/health
```

Expect `"db_ok": true`. `"bot_configured"` is `false` until `BOT_TOKEN` is set.

Then, in order:

1. Point a DNS A record for Singulr's host name at the host. No AAAA record when the proxy is published on IPv4 only.
2. Set `SINGULR_SITE_ADDRESS` to that host name in the other stack's settings and recreate its proxy container by that
   stack's runbook. A plain restart is not enough: a container reads its environment only when it is created. The
   proxy gets the certificate by itself.
3. Once `https://<host name>/health` answers, set `BOT_TOKEN` in `.env`, run `sdc up -d --no-build`, and check
   `/health` shows both `"bot_configured": true` and `"bot_running": true`.
4. From your own computer: `.\scripts\smoke-deploy.ps1 -BaseUrl https://<host name>`. It fails while `BOT_TOKEN`
   is empty, which is why it comes after step 3.
5. Do the live walkthrough of `docs/PHASE_A_CHECKLIST.md` section 7.

## Update

Build and load the new image, set `SINGULR_IMAGE` to its tag, then `sdc up -d --no-build`. Join requests sent
while the app restarts are kept by Telegram and handled when it is back, so do not approve them by hand right
after an update: an approval by hand skips the device and ban checks. A request up to 5 minutes old gets its
verification link. Older ones are listed to the admins by the bot, which says what to do with them.

## Roll back

Set `SINGULR_IMAGE` to the earlier tag and run `sdc up -d --no-build`. Restore a database dump first if the newer
version changed the schema.

To take Singulr off the host: `sdc down` (add `--volumes` to delete the database too), then unset
`SINGULR_SITE_ADDRESS` in the other stack. `sdc down` never removes the proxy's network, because that network is
declared external here.

## What sharing the host costs

- The other stack cannot run `docker compose down` cleanly while `singulr-app` is attached to its network: Docker
  refuses to remove a network that has a container on it. Its `up -d` updates are not affected.
- `singulr-app` can reach the other stack's containers on the shared network directly, past the proxy. Keep on that
  network only services that authenticate their own callers.
- A restart of the proxy interrupts the verify page for a few seconds.
- Back up the database yourself: `docker exec singulr-db-1 pg_dump -U singulr -Fc singulr > singulr.dump`, and copy the
  file off the host.

## Private pilot and monitoring

Keep enrollment private for the first 48 hours. Use Balanced settings. Test from a phone
whose account has never started the bot. Check that the invitation opens over HTTPS,
the link arrives in private and a successful verification admits the right account.
Repeat with a hold, decline, ban, appeal and a legitimate second user on shared Wi-Fi.
Compare outcomes to `tests/e2e/EXPECTATIONS.md`. Check that old direct invites cannot
admit applicants without approval.

Run one polling process per bot and database. The update inbox stores the minimum
request data needed to resume delivery. Completion clears the payload. Daily retention
removes completed update IDs after seven days. After a restart, check `/held` against
Telegram's open requests. Confirm membership and active bans before acting on an
interrupted decision. A failed refusal can retain evidence for the retry. Use the
Ban button on the current card. Check the log and the Telegram member list afterward.

Probe the public HTTPS health endpoint every minute from outside the host. Require
HTTP 200, status ok, db_ok, bot_configured and bot_running. Alert the operator after
three consecutive failures. The deployment smoke script waits up to 90 seconds for
polling during startup. Use `-TimeoutSeconds 0` for a single check. Also monitor failed
link deliveries, failed bans and the oldest unresolved request. Send `/setup` after
permission changes to check both protected chats and posting destinations.

## Backup and restore drill

Run the following from a private backup directory on the Linux host daily and before
an upgrade. Store an encrypted copy off-host. Keep the previous image tag and settings.

```sh
set -eu
umask 077
dump="singulr-$(date -u +%Y%m%dT%H%M%SZ).dump"
docker exec singulr-db-1 pg_dump -U singulr -Fc singulr > "$dump.part"
docker exec -i singulr-db-1 pg_restore --list < "$dump.part" > /dev/null
mv "$dump.part" "$dump"
```

On an isolated test host, restore the archive into a new empty PostgreSQL database.
Use `pg_restore --exit-on-error --no-owner -d singulr_drill "$dump"` with credentials
for that test database. Compare counts for bans, profiles, chat_roles and waiting_people
with the source at backup time. Start the test image with an empty bot token and check
database health. Never run a second poller against the production token.
