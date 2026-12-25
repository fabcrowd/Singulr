# Phase A — Detailed cloud host + go-live (Singulr)

Do these in order. Telegram BotFather setup is assumed **already done**.  
Other channel admins install via the bot (`/start` / `/help` / @mention) — they never need this doc.

When stuck, tell Cursor Agent: *Phase A co-pilot — I’m on step X.Y: …*

---

## 0. Before you leave your PC

### 0.1 Commit and push the launch code

Already done if you pushed `85f4346` (`feat: launch-ready…`). Confirm:

```powershell
cd "C:\Users\daroo\Desktop\Repos\singulrbot\Singulr"
git status
git log -1 --oneline
```

Working tree should be clean and match `origin/master`. The VM will clone from GitHub.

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

## 1. Oracle Cloud — sign up + create a free ARM VM

Do **1A** only if you have no Oracle account yet. Skip to **1B** if you already signed in once.

---

### 1A. Create a Free Tier account (first time only)

Oracle’s site is dense. Ignore upsells. You want **Free Tier** / **Always Free**.

#### 1A.1 Open the signup page

1. In your browser go to: **https://signup.cloud.oracle.com/**
   - Or: **https://www.oracle.com/cloud/free/** → big blue button **Start for free** / **Sign up**.
2. You should see a form: Country, name, email — **not** the confusing main Console yet.

#### 1A.2 Fill the account form

1. **Country/Territory:** your country.
2. **First / Last name**, **Email** → click **Verify my email** (check inbox; click Oracle’s link).
3. Create a **Cloud Account Name** (this is your tenancy nickname, e.g. `singulrbot`) — letters/numbers, no spaces.
4. Choose a **password** for the Oracle cloud login.
5. **Home region:** pick one close to you (e.g. **US East (Ashburn)**).  
   **Important:** Always Free VMs only work in this home region. You cannot change it later. Write it down.
6. Accept terms if asked → continue.

#### 1A.3 Phone + credit card (required for signup)

Oracle usually asks for:

1. **Mobile phone** → enter number → get SMS code → verify.
2. **Credit/debit card** for identity check.  
   - This does **not** mean they will charge you for Always Free if you stay on Free Tier.  
   - They may place a small temporary authorization (like hotels).  
   - Do **not** click “Upgrade to Paid” unless you intend to pay.
3. Finish signup. Wait for email: account is ready / “Get Started”.

#### 1A.4 First login to the Console

1. Go to **https://cloud.oracle.com/** → **Sign In**.
2. Cloud Account Name = the nickname you chose (e.g. `singulrbot`).
3. User = your email (or the admin user they emailed you).
4. Password = the one you set.
5. You land in the **Oracle Cloud Console** (grey/white dashboard).  
   Top-right or top bar shows your **region** — must match the home region you picked.

If you see “trial credits $300”: fine. Always Free compute still works after the trial if you stay within free Ampere limits (about **2 OCPUs + 12 GB RAM** total).

---

### 1B. Create a Virtual Cloud Network (one-time network box)

You need a VCN before a VM. Think of it as “virtual Wi‑Fi + internet for your server.”

1. Top-left **☰ hamburger menu** (three lines).
2. Click **Networking**.
3. Click **Virtual cloud networks**.
4. Button **Start VCN Wizard** (or **Create VCN**).
5. Choose **Create VCN with Internet Connectivity**.
6. Name can stay default or `singulr-vcn`.
7. Click **Next** → **Create**.
8. Wait until status shows **Available** / green. You now have a VCN + **public subnet**.

If the wizard is missing: Menu → Networking → Virtual cloud networks → **Create VCN** → use the option that includes an **Internet Gateway** and a **public subnet**.

---

### 1C. Create the Ubuntu ARM virtual machine

1. ☰ → **Compute** → **Instances**.
2. Big blue button **Create instance**.

Fill the form **from top to bottom**:

#### Name & region
3. **Name:** `singulr-bot`.
4. **Create in compartment:** leave default (usually your root compartment).
5. Confirm the **region** at the top of the page is your **home region**.

#### Image (operating system)
6. Under **Image and shape**, find **Image**.
7. Click **Change image** (or Edit).
8. Pick **Canonical Ubuntu**.
9. Version: **22.04** or **24.04** Minimal/standard — either is fine.
10. Select → **Select image**.

#### Shape (CPU type) — this is the important Always Free part
11. Click **Change shape**.
12. **Shape series / processor:** choose **Ampere** (ARM), **not** AMD, **not** Intel.
13. Shape name must be **`VM.Standard.A1.Flex`**.
14. Set:
    - **OCPU:** `2` (or `1` if 2 fails)
    - **Memory (GB):** `12` (or `6` if using 1 OCPU)
15. Click **Select shape**.

If it says **Out of capacity** / unavailable: try another **Availability domain** on the same form, or wait and retry later. Free Ampere is often busy.

#### Networking
16. **Primary network:** select the VCN you created.
17. **Subnet:** the **public** subnet (name often contains `public`).
18. **Public IPv4 address:** choose **Assign a public IPv4 address** (ON). Without this you cannot SSH or host the bot from the internet.

#### SSH keys (so you can log in later)
19. Under **Add SSH keys**:
    - Easiest on Windows: choose **Generate a key pair for me**.
    - Click **Download private key** and **Download public key**.  
      Save the `.key` file somewhere safe (e.g. `Documents\oracle-singulr.key`). **You only get this once.**
20. If you already have an SSH public key (`.pub` file), choose **Upload public key files** instead.

#### Create
21. Scroll to the bottom → **Create**.
22. Wait 1–3 minutes until **State = Running** (green).
23. On the instance details page, copy **Public IP address** (looks like `129.146.x.x`).  
    Paste it into Notepad — you need it for DuckDNS and SSH.

---

### 1D. Open firewall ports so HTTPS works (Security List)

Oracle blocks ports until you open them. This is **not** optional.

1. Still on the instance page, scroll to **Instance access** / **Primary VNIC**.
2. Click the **Subnet** link (blue text).
3. On the subnet page, find **Security Lists** → click the default security list name.
4. Click **Add Ingress Rules** (or **Security rules** → Ingress → Add).

Add **three** rules (one at a time or as allowed):

**Rule A — SSH**
- Source CIDR: `0.0.0.0/0`
- IP Protocol: **TCP**
- Destination port: **22**
- Description: `ssh`

**Rule B — HTTP (Let’s Encrypt / Caddy)**
- Source CIDR: `0.0.0.0/0`
- IP Protocol: **TCP**
- Destination port: **80**
- Description: `http`

**Rule C — HTTPS**
- Source CIDR: `0.0.0.0/0`
- IP Protocol: **TCP**
- Destination port: **443**
- Description: `https`

5. Click **Add** / **Save**.

You now have a running free ARM Ubuntu box with a public IP and open web ports. Continue to **§2 DuckDNS**.

---

### 1E. If you’re lost on Oracle’s site

| You want… | Click… |
|-----------|--------|
| Main menu | Top-left **☰** |
| Your VM list | ☰ → **Compute** → **Instances** |
| Network | ☰ → **Networking** → **Virtual cloud networks** |
| Region | Top bar region name — must be home region |
| Sign out / account | Top-right person icon |

Tell the agent: *Phase A co-pilot — I’m stuck on Oracle 1A / 1C / 1D: \<what you see\>*.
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
TRUSTED_PROXY_IPS=

# Leave empty for multi-tenant (other admins use /setup):
CHANNEL_ID=
LOG_CHANNEL_ID=
ADMIN_OPS_CHAT_ID=

# Leave empty unless you already deployed the chain (Phase B):
CONTRACT_ADDRESS=
WALLET_PRIVATE_KEY=
```

Replace `singulr.duckdns.org` with **your** hostname.  
Leave `TRUSTED_PROXY_IPS` empty for now. Its value is the address of the Compose network's gateway, which exists only after the first start: set it in §6.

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

**Tell the app which proxy to believe.** Caddy runs on the host, so the app sees its requests come from the gateway of the Compose network. Read that address:

```bash
docker network inspect singulr_default --format '{{(index .IPAM.Config 0).Gateway}}'
```

(`docker network ls` shows the name if your clone folder is not `Singulr`.) Put the address it prints into `.env` as `TRUSTED_PROXY_IPS=<that address>`, then recreate the app:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --force-recreate app
```

With a wrong or empty value every visitor looks like one address, and nothing reports it. Read the gateway again after `docker compose down`, which removes the network.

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

1. Send `/start` to the bot in private. Add the bot as admin to the chat you want to protect (Invite Users via Link; in a group also Ban Users).  
   Bot DMs you → tap **🛡 Protect this chat**. The bot answers with the invite link (it already requires approval).
2. Optional: add bot to a staff group → **🛎 Alerts group**. Without it, decisions come to you in private.
3. Optional: add bot to a log group or channel → **📋 Log chat**.
4. Open DM with the bot → `/setup` shows the status. `/security` is optional (the level starts at **Balanced**).
5. Share the bot's invite link with the test account.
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
