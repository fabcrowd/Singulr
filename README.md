# Singulr

Singulr checks Telegram join requests for signs that a banned person is returning on a new account.
One deployment can protect multiple independent communities.

When a person asks to join through the bot's invite link, the bot sends them a one-time link to a short web page.
The applicant accepts the privacy policy and terms, then taps **Verify**. Only then does the page check the
browser fingerprint and device characteristics such as screen size, time zone and platform. Opening the page sends a normal HTTPS request. The page waits for consent before
loading third-party code, storing the device token or submitting verification data. The server compares
that with the community's bans and decides. Most people are let in within a few seconds and the admins hear
nothing.

## What an admin sees

Every join ends in one of four ways:

| Outcome | The person | The admins |
|---|---|---|
| Admit | is let in | nothing |
| Admit with a note | is let in | one note with Ban and Details buttons; nothing to do |
| Hold | waits, and is told the request is under review | a review card or, during bursts, a summary with each ID and reason. Use `/held` to decide |
| Deny | gets `denied` in Telegram and can use `/appeal` | one record |

The rules behind these outcomes are written down in [tests/e2e/EXPECTATIONS.md](tests/e2e/EXPECTATIONS.md).
How they treat legitimate people and returning banned people is measured in [docs/BALANCE.md](docs/BALANCE.md):
at the default setting 64 of 72 simulated legitimate joiners get in with no admin action, 2 more with a note,
and 6 wait for one tap because they use the same phone model as a banned person.

What the check can and cannot do:

- A banned account, a banned browser, or a banned device on the banned person's network is refused.
- Automatic denial requires a match to a prior ban. A shared browser can match a different person. Automation signs and a name on the
  blocklist hold the person for an admin instead, at every level. Leaving a chat and returning is not a ban.
- A device that looks like a banned one is held or noted, never refused on that alone: identical phones are
  different people.
- The current page captures no typing. Older clients can still submit samples. Their replay patterns
  expire after 7 days and daily cleanup removes them after about 8 days at most.
- Someone who deletes and recreates their Telegram account can appear as a new user. Singulr currently
  does not collect phone numbers. If the person also changes devices and networks, the check can miss them.

## Install it in your chat

You need the bot running somewhere (next section). Then, in Telegram:

1. Send `/start` to the bot in a private chat, so it can message you.
2. Add the bot to your group or channel as an administrator with **Invite Users via Link** (some apps call it
   Add Users, a channel calls it Add Subscribers) and, in a group, **Ban Users**. The bot tells you in plain words if
   a switch is missing. If Telegram upgrades an ordinary group to a supergroup when you do this, the bot follows
   the chat to its new id and sends you the link again.
3. The bot messages you in private. Tap **Protect this chat**. It answers with your invite link. If a switch is
   still off, it says which one and sends the link by itself once you turn it on.
4. Share that link. Everyone who uses it is checked before they get in.

That is the whole install: one chat, one tap. Anything that needs a decision comes to you in private, and so does
the record of every ban with its reason: an automatic refusal, and a ban made with a button, in Telegram or through
the operator API. If you set up a log chat, it records your button actions and overflow from private alerts.
Without one, the installer also gets those ban reasons. Telegram delivery still depends on permissions.
A voluntary departure creates no ban. A confirmed admin removal counts as a local ban. A time-limited
Telegram restriction expires on its original schedule.

Optional settings

- Add the bot to a staff group and tap **Alerts group**, so decisions go there instead.
- Add the bot to a group or channel and tap **Log chat**. The bot posts there a record of every decision: one line each time someone is let in, held, refused, approved, declined, banned or unbanned, an appeal is opened or answered, a join request is closed after 14 days or a name changes. `/held` lists who is waiting.
- Send `/security` to pick how careful the bot should be: Open, Balanced or Strict. It is four taps and a
  confirmation. Without it you get Balanced.
- Send `/setup` to see the status of each chat or to get the invite link again.

Commands:

| Command | Who | What |
|---|---|---|
| `/setup` | admins, in private | install, status, invite link |
| `/security` | admins, in private | choose the level |
| `/held` | admins | go through everyone who is waiting for a decision |
| `/appeal` | a banned person, in private | ask the admins of that chat to look again |
| `/help` | anyone | short guide |
| `/readme` | anyone | What Singulr does for admins, in short. |
| `/dashboard` | operator | Chats the bot serves, the latest actions in each, and each chat's full log. Private chat only. |

The bot stays silent in groups for anyone who is not an administrator of that group.

## Run it

Requirements: Python 3.11 or newer, and PostgreSQL for production (SQLite works for local use).

```bash
cp .env.example .env        # then set at least BOT_TOKEN, PUBLIC_BASE_URL and ADMIN_API_KEY
python -m venv .venv
.venv\Scripts\activate       # Windows
pip install -c constraints.txt -e ".[dev]"
uvicorn singulr.main:app --host 0.0.0.0 --port 8000
```

- `BOT_TOKEN`: from [@BotFather](https://t.me/BotFather). Use a token no other program is polling with.
- `PUBLIC_BASE_URL`: the https address people's phones can reach. The verification links point there.
- `ADMIN_API_KEY`: a long random value. The operator API refuses every request while this is empty or a placeholder.
- `DATABASE_URL`: PostgreSQL in production.
- `CHANNEL_ID`, `LOG_CHANNEL_ID`, `ADMIN_OPS_CHAT_ID`: optional. Communities are normally added through `/setup`.

Every setting is described in [.env.example](.env.example). Never commit `.env`.

For the shared VPS, use the [independent Cloudflare Tunnel](docs/DEPLOY_TUNNEL.md).
It leaves the poker proxy running. Other Docker options include a [dedicated host](docs/DEPLOY.md)
or [sharing another stack's reverse proxy](docs/DEPLOY_SHARED_HOST.md). The image runs as a non-root user.

Check `/health` on the public HTTPS hostname, or run `curl http://localhost:8000/health` for local development.
`bot_running: true` means the bot is polling. The
endpoint answers 503 when the database is down or when a token is set but the bot is not polling. Start-up
problems (a rejected token, another program using the token, a bad public address) are logged once each, in
plain words, and never include the token.

### Dependency versions

`constraints.txt` pins every package, so a local environment, CI and the image install the same versions.
`pyproject.toml` still says what is needed; the pins say which version. To move to newer versions, upgrade
them in `.venv`, then write the file again (PowerShell):

```powershell
.venv\Scripts\python.exe -m pip freeze --exclude-editable | Set-Content -Encoding ascii constraints.txt
```

Windows does not install `uvloop`, so it is missing from that output, as are `pytest-xdist` and `execnet` when
the `e2e` extra is not installed. Restore those lines and the comment at the top (`git diff constraints.txt`
shows what was dropped), then run `scripts\verify.ps1`.

## How it is built

| Layer | Tech |
|---|---|
| Bot | python-telegram-bot, long polling, inside the web app's process |
| Web | FastAPI; one static verification page in `static/` |
| Database | PostgreSQL (SQLite locally); tables created at start-up, migrations in `singulr/db.py` |
| Fingerprint | FingerprintJS open source; a weak built-in fallback when scripts are blocked. `FINGERPRINT_PUBLIC_KEY` has no effect yet: the page does not use the Pro service |
| Chain (optional) | A ban registry contract on Telcoin's Adiri testnet; off unless `CONTRACT_ADDRESS` and `WALLET_PRIVATE_KEY` are set |

A file map is in [CLAUDE.md](CLAUDE.md). Points worth knowing:

- A person's state and device evidence are kept per chat. A ban in one community changes nothing in another;
  a ban shared by another community can hold a joiner but never refuses one by itself.
- Admin alerts are sent by a background sender, so a slow or flooded chat cannot stall the bot. People who wait
  for a decision are stored, listed by `/held`, and a reminder goes out if no admin has been shown them.
- IP addresses are stored as hashes. Logs never contain the bot token or a verification link.
- Old links, sessions and message logs are removed by a daily clean-up.

## Tests

```powershell
powershell -File scripts\verify.ps1    # unit and API tests, lint, contract tests
powershell -File scripts\e2e.ps1       # browser suite against a fake Bot API server; ends with E2E: PASS or E2E: FAIL
powershell -File scripts\balance.ps1   # the balance table in docs/BALANCE.md
```

The browser suite drives real browser engines (desktop Chromium, Firefox and Safari's engine, Android Chromium,
iPhone WebKit) through the unpatched app. It never calls the real Telegram API and never reads `.env`. It cannot
replace one walkthrough with a real phone and a real chat: see [docs/PHASE_A_CHECKLIST.md](docs/PHASE_A_CHECKLIST.md).

## Social profiling

When name checks are on for a chat (step 3 of `/security`), the bot also looks at the joiner's Telegram name
and username for names that pose as staff, such as "Harbor Support". A hit adds to the score; it does not refuse
anyone by itself.

Two optional sources can name known bad accounts:

- **Self-hosted blocklist**: copy `data/social_blocklist.example.json`, add `telegram_user_id` entries, and set
  `SOCIAL_BLOCKLIST_PATH`.
- **External service**: set `SOCIAL_API_URL` and `SOCIAL_API_KEY`; each chat opts in through `/security`. The
  service receives the user id, username and display name only, never fingerprint or IP data.

## Verification without typing

The current form sends no text or keystroke data. One-time links, challenge validation,
server timing, device matching, network checks and rate limits still apply.
Typing replay and rhythm checks apply only to legacy submissions. A valid challenge alone
cannot establish that a human completed the check.

In the core simulation, all 92 scenario groups had the same outcome counts with and without
typing. Under Balanced, Singulr blocked 20 of 40 simulated evasion attempts, held 16 for review
and admitted 4 on a new device and network. The simulation excludes typing-specific attacks
and disables the timing minimum, so it cannot establish equivalent protection against automation.

Run the original balance script to prepare the dataset and measure legacy clients.
Compare the same core scenarios with the current form using
`python scripts/balance.py --no-typing --out cache/balance/no-typing.md`.

## Planned detection upgrades

The [verification roadmap](docs/VERIFICATION_ROADMAP.md) covers Telegram identity binding,
automation checks, verified phone matching, native device recognition, network intelligence
and account relationships. These features are planned. The default journey should stay short,
with extra checks reserved for suspicious attempts.

Phone matching requires consent and a verified number from the earlier account. It cannot
recover missing numbers from historical bans. A number match should go to review because
numbers can change owners. A shared network or VPN alone should never trigger a ban.

Start implementation with the [detection handoff](tasks/DETECTION_HANDOFF.md).
It defines the comparison cases, release targets and rollback steps.

## Agent tooling

The repo carries task files and a shared gate for Cursor and Claude Code: see [docs/AGENT_RUNTIME.md](docs/AGENT_RUNTIME.md),
[AGENTS.md](AGENTS.md) and [CLAUDE.md](CLAUDE.md). The current plan and state are in `tasks/todo.md` and
`tasks/HANDOFF_SUMMARY.md`.
