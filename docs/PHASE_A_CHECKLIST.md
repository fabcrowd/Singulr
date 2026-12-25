# Phase A — Owner deploy checklist (Singulr)

**Detailed click-by-click cloud guide:** [`PHASE_A_CLOUD_HOST.md`](PHASE_A_CLOUD_HOST.md) ← **start here for Oracle / DuckDNS / Caddy**.

Agent cannot provision cloud accounts. When checklist + live walkthrough pass, tell the agent to emit **`SINGULR_PRODUCTION_READY`**.

Prereq: commit/push launch code so the VM can clone it (`tasks/HANDOFF_SUMMARY.md`).

---

## 1. Telegram

Skip if you already configured BotFather / chats for your own testing.

**Other group admins** never need `.env`. They install by adding the bot — `/start` or `/help` in DM shows the install guide; @mention DMs setup for that chat.

---

## 2–6. Cloud host (summary)

Full detail in [`PHASE_A_CLOUD_HOST.md`](PHASE_A_CLOUD_HOST.md):

- [ ] §1 Oracle Always Free Ampere A1 Ubuntu + public IP  
- [ ] §1.4 Ingress TCP 22, 80, 443  
- [ ] §2 DuckDNS → VM IP  
- [ ] §4 Docker + Compose + Caddy on VM  
- [ ] §5 Clone repo, `.env` with HTTPS `PUBLIC_BASE_URL`, Caddyfile  
- [ ] §6 `docker compose … prod up -d --build`  
- [ ] From PC: `.\scripts\smoke-deploy.ps1 -BaseUrl https://your.duckdns.org`

---

## 7. Live walkthrough

- [ ] `/start` the bot in private, add it to the chat as admin → tap **Protect this chat** → the bot answers with the invite link  
- [ ] Optional: Alerts group / Log chat; `/setup` shows the status; `/security` changes the level  
- [ ] Join through the bot's invite link with a spare account  
- [ ] Phone HTTPS verify  
- [ ] Deny & Ban → same device **BLOCK**  
- [ ] Second account same Wi-Fi → **PENDING/FLAG** + Signals  

---

## 8. Cleanup

- [ ] Stop local LAN bot on PC  
- [ ] `PUBLIC_BASE_URL` is HTTPS only  
- [ ] Backup plan (`pg_dump`)  
- [ ] Terms legal review before strangers  
- [ ] Chain = optional Phase B  

---

## Agent co-pilot

> Phase A co-pilot: read `docs/PHASE_A_CLOUD_HOST.md`. Help me with the step I’m on: \<describe\>. Do not claim `SINGULR_PRODUCTION_READY` until live walkthrough §7 is done.
