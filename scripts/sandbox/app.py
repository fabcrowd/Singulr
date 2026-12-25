"""The local Singulr app the sandbox runs, pointed at the Bot API test environment."""

from __future__ import annotations

import secrets
import subprocess
import sys
from contextlib import contextmanager

import httpx

from scripts.sandbox import guard

sys.path.insert(0, str(guard.REPO / "tests" / "e2e"))
import harness  # noqa: E402  the browser suite's process and browser helpers

HOSTS = ("127.0.0.1", "127.0.0.1.nip.io")
DATABASE = guard.SANDBOX / "sandbox.db"


def write_env(token: str, port: int, host: str) -> None:
    """The scratch env file of the app; the only place the bot token is stored."""
    kept = guard.read_env(guard.APP_ENV).get("ADMIN_API_KEY")
    values = {
        "BOT_TOKEN": token,
        "PUBLIC_BASE_URL": f"http://{host}:{port}",
        "DATABASE_URL": f"sqlite+aiosqlite:///{DATABASE.as_posix()}",
        "ADMIN_API_KEY": kept or secrets.token_urlsafe(32),
        "TELEGRAM_API_BASE_URL": guard.TEST_BOT_API,
        "TRUSTED_PROXY_IPS": "127.0.0.1",
        "CHAIN_RPC": "http://127.0.0.1:9",
    }
    guard.SANDBOX.mkdir(parents=True, exist_ok=True)
    guard.APP_ENV.write_text(
        "".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8"
    )


class App:
    def __init__(self, state: dict, save) -> None:
        self.state, self.save = state, save
        self.server = None

    @property
    def url(self) -> str:
        return guard.read_env(guard.APP_ENV)["PUBLIC_BASE_URL"]

    def start(self) -> None:
        guard.check_bot_api(guard.read_env(guard.APP_ENV).get("TELEGRAM_API_BASE_URL", ""))
        stop_leftover(self.state)
        port = self.state["port"]
        number = len(list(guard.SANDBOX.glob("app-*.log"))) + 1
        env = harness.child_env(
            {"PYTHONPATH": str(guard.REPO), "SINGULR_ENV_FILE": str(guard.APP_ENV)}
        )
        self.server = harness.Server(
            ["uvicorn", "singulr.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=guard.SANDBOX, env=env, log=guard.SANDBOX / f"app-{number}.log", port=port,
        )
        self.state["app_pid"] = self.server.process.pid
        self.save()
        self.server.wait_until("the bot to start polling", self._polling, timeout=90)

    def _polling(self) -> bool:
        health = httpx.get(f"{self.server.url}/health", trust_env=False).json()
        return bool(health.get("bot_running"))

    def stop(self) -> None:
        if self.server:
            self.server.stop()
            self.server = None
            self.state.pop("app_pid", None)
            self.save()

    def restart(self) -> None:
        self.stop()
        self.start()


def stop_leftover(state: dict) -> bool:
    """Stop an app an earlier command of this driver left running, and only that."""
    pid = state.get("app_pid")
    if not pid or sys.platform != "win32":
        return False
    query = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"
    line = subprocess.run(
        ["powershell", "-NoProfile", "-Command", query], capture_output=True, text=True,
        timeout=60,
    ).stdout
    if "singulr.main:app" not in line or str(state.get("port")) not in line:
        return False
    subprocess.run(["taskkill", "/PID", str(int(pid)), "/F"], capture_output=True, timeout=60)
    return True


@contextmanager
def running(state: dict, save):
    app = App(state, save)
    try:
        app.start()
        yield app
    finally:
        app.stop()
