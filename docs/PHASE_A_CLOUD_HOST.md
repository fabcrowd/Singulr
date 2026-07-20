# Phase A — Detailed cloud host + go-live (Singulr)

Do these in order. Telegram BotFather setup is assumed **already done**.  
Other channel admins install via the bot (`/start` / `/help` / @mention) — they never need this doc.

When stuck, tell Cursor Agent: *Phase A co-pilot — I’m on step X.Y: …*

---

## 0. Before you leave your PC

### 0.1 Commit and push the launch code

Your working tree still has launch-ready changes. On your PC (PowerShell):

```powershell
cd "C:\Users\daroo\Desktop\Repos\singulrbot\Singulr"
git status
```

If there are modified/untracked files, commit and push (or ask the agent: “commit the launch work”).  
The VM will `git clone` / `git pull` from GitHub — **uncommitted local files never reach the cloud**.

### 0.2 Collect values you’ll paste into `.env` on the VM

| Variable | Where to get it | Example |
|----------|-----------------|---------|
| `BOT_TOKEN` | BotFather (already have) | `123456:ABC…` |
| `ADMIN_TELEGRAM_ID` | `@userinfobot` → Id | `123456789` |
| `ADMIN_API_KEY` | Invent a long random string | `openssl rand -hex 32` on any machine |
| DuckDNS hostname | You create in §2 | `singulr.duckdns.org` |
| `PUBLIC_BASE_URL` | `https://` + hostname | `https://singulr.duckdns.org` |

Leave blank on the VM for multi-tenant install: `CHANNEL_ID`, `LOG_CHANNEL_ID`, `ADMIN_OPS_CHAT_ID`.

### 0.3 Stop relying on LAN testing after cloud is live

When HTTPS works, stop local `uvicorn` on your PC so Telegram only talks to the cloud bot (one `BOT_TOKEN` = one process).

---

## 1. Oracle Cloud — create Always Free ARM VM

### 1.1 Sign in

1. Open [https://cloud.oracle.com](https://cloud.oracle.com) and sign in (or create an account).
2. Note your **home region** (e.g. US East). Stay in that region for Always Free.

### 1.2 Create a Virtual Cloud Network (if you don’t have one)

1. Menu (☰) → **Networking** → **Virtual cloud networks**.
2. **Start VCN Wizard** → **Create VCN with Internet Connectivity** → Next → Create.
3. Wait until the VCN, public subnet, and Internet Gateway show as Available.

### 1.3 Create the compute instance (Ampere A1)

1. Menu → **Compute** → **Instances** → **Create instance**.
2. **Name:** e.g. `singulr-bot`.
3. **Placement:** home region / any AD.
4. **Image:** Canonical Ubuntu **22.04** or **24.04** (ARM).
5. **Shape:** change shape → **Ampere** → **VM.Standard.A1.Flex**.
   - OCPUs: `1` (or `2` if free capacity allows)
   - Memory: `6` GB (or `12` if available)
   - Always Free Ampere quota is shared; if create fails with capacity, retry later or try another AD.
6. **Networking:** select the public subnet from your VCN; assign a **public IPv4**.
7. **SSH keys:** upload your public key, or generate and **download the private key** now (you need it to SSH).
8. Create. Wait until state = **Running**.
9. Copy the **Public IP address** — you need it for DuckDNS and SSH.

### 1.4 Open ports 80 and 443 (and keep SSH 22)

1. Click the instance → primary VNIC → **Subnet**.
2. Open the subnet’s **Security List** (or NSG if you use one).
3. **Add Ingress Rules** (source `0.0.0.0/0` unless you prefer locked-down SSH):

| Source | Protocol | Destination port | Purpose |
|--------|----------|------------------|---------|
| `0.0.0.0/0` | TCP | 22 | SSH (optionally restrict to your home IP later) |
| `0.0.0.0/0` | TCP | 80 | HTTP (Caddy ACME + redirect) |
| `0.0.0.0/0` | TCP | 443 | HTTPS |

4. Save. (Oracle security lists are separate from Ubuntu `ufw` — do both if you enable ufw later.)

---

## 2. DuckDNS — hostname → VM IP

1. Open [https://www.duckdns.org](https://www.duckdns.org) and sign in (GitHub/Google ok).
2. Create a subdomain, e.g. `singulr` → hostname `singulr.duckdns.org`.
3. Set **current IP** to your Oracle **public IP** → update.
4. Optional but recommended: enable the DuckDNS update script/cron on the VM later if the public IP can change (Oracle public IPs are usually sticky while the instance exists).

**Check from your PC:**

```powershell
nslookup singulr.duckdns.org
```

It should return the Oracle public IP (DNS can take a minute).

---

## 3. SSH into the VM

On Windows PowerShell (path to your private key):

```powershell
ssh -i "C:\path\to\your-oracle-key.key" ubuntu@YOUR.ORACLE.PUBLIC.IP
```

First connect: type `yes` for host key. You should get an Ubuntu shell prompt.

If login fails: check key permissions, username (`ubuntu` for Canonical images), and security list port 22.

---

## 4. On the VM — Docker, Caddy, firewall

Run all commands in this section **on the VM** (SSH session).

### 4.1 System update

```bash
sudo apt update && sudo apt upgrade -y
```

### 4.2 Install Docker Engine + Compose plugin

```bash
sudo apt install -y ca-certificates curl gnupg
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker ubuntu
```

Log out and SSH back in so `docker` works without sudo:

```bash
exit
# then ssh again
docker version
docker compose version
```

### 4.3 Install Caddy

```bash
sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https curl
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update
sudo apt install -y caddy
caddy version
```

### 4.4 Optional: Ubuntu firewall

If `ufw` is active:

```bash
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
sudo ufw status
```

---

## 5. On the VM — clone Singulr and configure `.env`

### 5.1 Clone

```bash
cd ~
git clone https://github.com/YOUR_ORG_OR_USER/Singulr.git
cd Singulr
```

Use your real GitHub URL (HTTPS or SSH). If the repo is private, set up a deploy key or `gh auth` / personal access token.

### 5.2 Create `.env`

```bash
cp .env.example .env
nano .env
```

Set at least:

```env
BOT_TOKEN=paste_from_botfather
PUBLIC_BASE_URL=https://singulr.duckdns.org
ADMIN_TELEGRAM_ID=your_numeric_id
ADMIN_API_KEY=long_random_hex
LOG_JSON=true
TRUSTED_PROXY_IPS=172.17.0.1

# Leave empty for multi-tenant (other admins use /setup):
CHANNEL_ID=
LOG_CHANNEL_ID=
ADMIN_OPS_CHAT_ID=

# Leave empty unless you already deployed the chain (Phase B):
CONTRACT_ADDRESS=
WALLET_PRIVATE_KEY=
```

Replace `singulr.duckdns.org` with **your** hostname.  
`TRUSTED_PROXY_IPS=172.17.0.1` is the usual Docker bridge peer when Caddy runs on the host and proxies to `127.0.0.1:8000`. If rate limits look wrong later, check the peer IP with:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs app | head
# or from inside the app container, inspect who connects
```

Save nano: `Ctrl+O`, Enter, `Ctrl+X`.

**Never commit `.env`.**

### 5.3 Configure Caddy

```bash
sudo cp deploy/Caddyfile.example /etc/caddy/Caddyfile
sudo nano /etc/caddy/Caddyfile
```

Change `your.duckdns.org` to your real hostname (both the site block name). Keep reverse_proxy to `127.0.0.1:8000`.

```bash
sudo systemctl reload caddy
sudo systemctl status caddy
```

Caddy should request a Let’s Encrypt cert automatically once DNS points here and ports 80/443 are open. If status fails, check:

```bash
sudo journalctl -u caddy -n 50 --no-pager
```

---

## 6. Start Singulr (Docker Compose prod)

Still in `~/Singulr`:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f app
```

Expect `app` and `db` running/restarting cleanly. `Ctrl+C` stops following logs (containers keep running).

**Local health on the VM:**

```bash
curl -s http://127.0.0.1:8000/health | jq
```

Expect `"db_ok": true` and `"bot_configured": true`.

**Public HTTPS from your PC (PowerShell):**

```powershell
curl.exe -s https://singulr.duckdns.org/health
cd "C:\Users\daroo\Desktop\Repos\singulrbot\Singulr"
powershell -File scripts\smoke-deploy.ps1 -BaseUrl https://singulr.duckdns.org
```

All smoke checks should say PASSED.

If HTTPS fails but local curl works: DNS, Oracle security list 80/443, or Caddy logs.

If `bot_configured` is false: `BOT_TOKEN` empty/wrong in `.env` → fix → recreate app:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --force-recreate app
```

---

## 7. Live Telegram walkthrough (on production HTTPS)

Use **phone** for verify when possible (real mobile path).

1. Add the bot as admin to your **protected channel** (restrict members + read messages).  
   Bot DMs you → tap **🛡 Protected channel**.
2. Add bot to **admin alerts group** → **🛎 Admin alerts group**.
3. Add bot to **log group or channel** → **📋 Log chat**.
4. Open DM with the bot → `/setup` (should look complete) → `/security` (choose **balanced** unless you want stricter).
5. Channel invite link → **Request admin approval** ON.
6. Join with a **test account** → open verify link → complete on phone → expect APPROVE or sensible PENDING with readable Signals in ops.
7. In ops: **Deny & Ban** (or Ban) that test user.
8. Same phone/browser: try to rejoin/verify again → expect **BLOCK**.
9. Second Telegram account on same Wi-Fi → expect **PENDING** or **FLAG** with Signals (not a silent APPROVE).
10. Optional: change username on a watched member → post → look for `IDENTITY_CHANGE` in the log chat.

If verify links still point at `http://LAN-IP…`, the cloud `.env` `PUBLIC_BASE_URL` is wrong or the **local** bot is still running with the old token — stop the PC bot.

---

## 8. After go-live

1. Stop local uvicorn / bot on your Windows PC.
2. Confirm only the VM process uses `BOT_TOKEN`.
3. Schedule a simple backup later (example weekly):

```bash
# on VM — example one-liner dump (adjust paths)
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T db \
  pg_dump -U singulr singulr > ~/singulr-backup-$(date +%F).sql
```

4. Legal: `static/terms.html` is a template — review before inviting strangers.
5. On-chain ban registry = **optional Phase B** (`docs/DEPLOY.md` on-chain section). Not required for single-deployment launch.

---

## 9. Useful ops commands (VM)

```bash
cd ~/Singulr
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f app
docker compose -f docker-compose.yml -f docker-compose.prod.yml pull   # if you use images
git pull
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
sudo systemctl status caddy
sudo journalctl -u caddy -n 80 --no-pager
```

---

## 10. Done criteria

You can tell the agent **“Phase A live walkthrough passed”** when:

- [ ] `smoke-deploy.ps1` against HTTPS passes  
- [ ] Admin install via bot works (`/setup` complete)  
- [ ] Phone HTTPS verify works  
- [ ] Ban → same device BLOCK  
- [ ] Second account same Wi-Fi → PENDING/FLAG with Signals  

Then the agent can emit **`SINGULR_PRODUCTION_READY`** (or list residual risks).

---

## Quick map

| Step | Where |
|------|--------|
| 0 | Your PC — commit/push |
| 1 | Oracle console — VM + ports |
| 2 | DuckDNS — DNS |
| 3–6 | SSH on VM — Docker, Caddy, `.env`, compose |
| 7 | Telegram — live walkthrough |
| 8 | Cleanup + backups |

Shorter checklist: [`docs/PHASE_A_CHECKLIST.md`](PHASE_A_CHECKLIST.md).  
Generic compose/env reference: [`docs/DEPLOY.md`](DEPLOY.md).
