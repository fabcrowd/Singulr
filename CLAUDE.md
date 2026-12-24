# Claude Code — Singulr

You are in the **Singulr** Telegram bot repo. Check agent runtime first:

```powershell
python -m orchestrator runtime
```

If not `claude-code`, the owner may be on Cursor — still follow `AGENTS.md` and task JSON.

## Claude Code autopilot

1. Read [docs/autopilot/CLAUDE-CODE-AUTOPILOT.md](docs/autopilot/CLAUDE-CODE-AUTOPILOT.md)
2. Before long autonomous work: **`/sandbox`**
3. Run tasks: `autopilot docs/autopilot/<feature>/<feature>.json`  
   **or** bridge: `python -m orchestrator autopilot use/status/next/verify/complete`
4. Quality gate: `powershell -File scripts\verify.ps1`

## Senior dev handoff ("it")

- Full loop: [docs/autopilot/REPO_LEAD_LOOP_PROMPT.md](docs/autopilot/REPO_LEAD_LOOP_PROMPT.md)
- Production bar: [docs/PRODUCTION_READINESS.md](docs/PRODUCTION_READINESS.md)
- Start command: `.\scripts\start-repo-lead.ps1`

## Shared conventions

- [AGENTS.md](AGENTS.md) — TDD, gotchas, learnings
- `tasks/NEXT_TASK.md` — current autopilot requirement (orchestrator `next`)
- `tasks/lessons.md` — do not repeat past failures
- Never commit `.env` or secrets

## Where things live

| Path | Role |
|------|------|
| `tests/e2e/EXPECTATIONS.md` | The specification: outcomes, rules R1 to R11 per preset, legitimate personas, evader ladder, attack suite. Change it before changing behavior |
| `singulr/main.py` | FastAPI app, start-up and shutdown, `/health`, runs the bot by long polling |
| `singulr/config.py` | Settings from the environment (`SINGULR_ENV_FILE` names the env file; empty means none) |
| `singulr/models.py`, `singulr/db.py` | Tables, `create_all` and hand-written migrations (no Alembic) |
| `singulr/api/verify.py` | Verification API behind the page in `static/` (`precheck`, `submit`) |
| `singulr/api/admin.py`, `api/security.py` | Operator API and its key check |
| `singulr/bot/handlers.py` | Join requests, admin buttons, `/held`, Telegram-made bans, handler registration |
| `singulr/bot/chat_setup.py`, `install_help.py`, `security_wizard.py` | Install flow, invite link, rights check, `/security` |
| `singulr/bot/appeals.py`, `ban_flow.py`, `group_gate.py` | `/appeal`, ban category steps, silence to non-admins in groups |
| `singulr/services/matching.py` | The rule engine (`check_known_bad`) |
| `singulr/services/bans.py`, `reinstatement.py`, `identity.py`, `chat_scope.py` | Bans, unbans, linked accounts, per-chat state |
| `singulr/services/telegram_actions.py`, `outbound.py` | Admit, deny, alert cards; the background alert sender |
| `singulr/services/retention.py`, `watcher.py` | Clean-up job, writing-style watcher |
| `tests/` | Unit and API tests (in-memory SQLite, never `.env`) |
| `tests/e2e/` | Browser suite against a fake Bot API server (`scripts\e2e.ps1`) |
| `scripts/balance.py` | Balance simulator: legitimate joiners and evaders per preset (`scripts\balance.ps1`) |
| `deploy/`, `docs/DEPLOY.md`, `docs/DEPLOY_SHARED_HOST.md` | Compose files and deploy steps |
| `tasks/todo.md`, `tasks/HANDOFF_SUMMARY.md` | Plan with the cycle log; current state |

## Token discipline

- Grep for a symbol before reading a file; `handlers.py`, `telegram_actions.py`, `verify.py` and `scripts/balance.py` are large.
- Never read `.env` or `singulr.db`.
- `powershell -File scripts\verify.ps1` is the gate; the browser suite takes several minutes, so run it once per change set, not per edit.

## Switching back to Cursor

```powershell
.\scripts\set-agent-runtime.ps1 cursor
```

See [docs/AGENT_RUNTIME.md](docs/AGENT_RUNTIME.md).
