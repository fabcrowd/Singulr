# Singulr on the poker VPS

Run one Compose project named `singulr` with the app, PostgreSQL and a dedicated
Cloudflare Tunnel connector. The connector reaches `http://app:8000` over a private
Docker network. Only the app joins the database network. No host ports are published.
Leave the poker repository, proxy, firewall inbound rules and containers alone.
The VPS still shares CPU, memory and uptime. Check available capacity before starting.

## Existing Pages pilot

The public Pages project forwards requests over a private service binding to the verification Worker. Keep the Pages hostname in PUBLIC_BASE_URL on the server. Leave the Worker's public and preview URLs disabled.
The Worker reaches the `singulr-pilot` HTTP VPC service over the tunnel at
`app:8000`. This setup uses Docker DNS and needs no custom hostname or DNS changes.
Skip the custom hostname instructions below. Keep the connector token on the host.

Run `node --test tests/worker.test.mjs` before publishing changes with
`npx wrangler@4.177.0 deploy --config deploy/wrangler.jsonc` from an authorized account.
The VPC binding ID identifies the service in that account. Change it if the service
is replaced. The public Worker permits only verification endpoints, their assets,
terms, privacy and health. Leave ADMIN_API_KEY out of the public smoke test environment.
Keep the pilot private while Workers VPC is in beta.

## Optional custom hostname

1. Use a hostname in a Cloudflare-managed zone. Create a dedicated remotely managed
   [Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/) for Singulr.
   Set its published application route to HTTP service `http://app:8000`.
   Use a new hostname so existing poker DNS stays unchanged. Allow outbound tunnel
   traffic on port 7844 (TCP and UDP) and DNS resolution.
2. Redirect HTTP to HTTPS for this hostname only. Bypass caching on this hostname.
   Keep the verification page reachable from Telegram without an Access login.
   Preserve the normal forwarded client IP headers. Cloudflare processes verification
   traffic, so review the privacy notice before inviting people.
3. As the deployment user, store a single line `TUNNEL_TOKEN=<connector token>`
   in a private file outside the checkout at `/etc/singulr/tunnel.env`. Use a
   private editor and mode 600. Only the connector loads this file. Anyone with
   Docker administrator access can inspect container environment variables.
   Follow the [connector token instructions](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/run-parameters/).

## Prepare the existing installation

Run from `/opt/singulr`. Keep the old image, Compose file and a private copy of
the old settings. Use the [backup and restore drill](DEPLOY_SHARED_HOST.md#backup-and-restore-drill)
before upgrading. Confirm the existing database mount before proceeding.

```sh
docker inspect singulr-db-1 --format '{{range .Mounts}}{{println .Name .Destination}}{{end}}'
docker network ls -q | xargs -r docker network inspect --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}'
docker stats --no-stream
```

Expect `singulr_singulr_pg /var/lib/postgresql/data`. Stop on a different mount
and reconcile the volume name first. Check that `172.30.58.0/28` is unused on
the host and in Docker. On conflict, set `TUNNEL_SUBNET` to a free /28 and
`TUNNEL_POOL` to its upper /29 for dynamic allocation. Set `TUNNEL_IP` to a
free address in the lower half, excluding the network address and gateway.
Compose trusts that connector address alone for forwarded visitor IPs.

Build the reviewed Linux amd64 image off-host and load it using the
[image transfer instructions](DEPLOY_SHARED_HOST.md#build-the-image-off-the-host).
Include the new inbox and moderation modules. Copy the corresponding deployment
files to the VPS. Keep the host's existing `.env` private (mode 600).

| Setting | Value |
| --- | --- |
| `POSTGRES_PASSWORD` | Preserve the existing database password. For a fresh volume use `openssl rand -hex 24`. |
| `SINGULR_IMAGE` | Exact local tag of the loaded image |
| `CLOUDFLARED_VERSION` | Pinned [cloudflared release](https://github.com/cloudflare/cloudflared/releases) available on Docker Hub |
| `PUBLIC_BASE_URL` | Public HTTPS URL without a trailing slash |
| `ADMIN_API_KEY` | Preserve the existing secret or generate with `openssl rand -hex 32` |
| `LOG_JSON` | `true` |
| `BOT_TOKEN` | Initially empty for the idle installation |

## Switch just Singulr

Use the following shell function for every operation from the repository root.
Do not combine this file with the base or shared-proxy Compose files.

```sh
sdc() {
  docker compose -p singulr --env-file .env -f deploy/docker-compose.tunnel.yml "$@"
}
sdc config --quiet && sdc pull tunnel && sdc up -d --no-build
sdc ps
```

The same project and service names allow Compose to replace the old app and
detach it from the poker network. Verify with
`docker inspect singulr-app-1 --format '{{range $n, $v := .NetworkSettings.Networks}}{{println $n}}{{end}}'`.
Expect only `singulr_ingress` and `singulr_data`. Check the database mount again.
Check public `/health` for `db_ok: true` and load `/verify` from a phone.

Stop any other poller for this token. Set `BOT_TOKEN` on the VPS and run
`sdc up -d --no-build --no-deps app`. From Windows run
`./scripts/smoke-deploy.ps1 -BaseUrl https://<hostname>`. Require a healthy
database, configured bot and active polling. Confirm two different networks
produce distinct IP signals, then complete the [live walkthrough](PHASE_A_CHECKLIST.md#7-live-walkthrough)
and [48-hour private pilot](DEPLOY_SHARED_HOST.md#private-pilot-and-monitoring).
Revoke direct invites that skip join approval before sharing the protected link.

## Scheduled backups

On the Linux host, run these commands from the reviewed checkout as root.

```sh
install -D -m 700 deploy/backup.sh /usr/local/lib/singulr/backup.sh
install -m 644 deploy/singulr-backup.service deploy/singulr-backup.timer /etc/systemd/system/
systemctl daemon-reload
systemctl start singulr-backup.service
systemctl enable --now singulr-backup.timer
systemctl list-timers singulr-backup.timer
```

At 07:25 UTC the timer replaces the corresponding weekday slot in
`/var/backups/singulr` after checking the archive contents. A failed dump or archive
check preserves the previous file. Inspect failures with
`journalctl -u singulr-backup.service`. Keep an encrypted copy off-host for VPS loss.
Test the script with `sh tests/backup-check.sh` in a disposable Linux container.

## Updates and rollback

After loading a new app tag, update `SINGULR_IMAGE` and run
`sdc up -d --no-build --no-deps app`. Repeat the smoke check. For a connector-only
update, change the pinned version, then `sdc pull tunnel && sdc up -d --no-deps tunnel`.
Rotate the token by editing its private file and running
`sdc up -d --no-deps --force-recreate tunnel`.

To pause enrollment, stop sharing the invite and run `sdc stop app tunnel`.
Restore the previous compatible image and settings. If the schema changed, restore
the verified backup before starting the previous app. For an initial failed migration
back to the idle state, keep polling off and the tunnel stopped. Never remove the
database volume or restart the poker proxy during rollback.
