"""Processes, device profiles and human-like typing for the journeys.

Imports nothing from `singulr`: the app only ever runs as a child process, so this
process never loads the repo's settings for it.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import random
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

E2E_DIR = Path(__file__).resolve().parent
REPO = E2E_DIR.parents[1]
CACHE = REPO / "cache" / "e2e"
FINGERPRINT_JS = CACHE / "fingerprintjs.iife.min.js"
FINGERPRINT_URL_PREFIX = "https://openfpcdn.io/fingerprintjs/"
RESULTS = CACHE / "results.jsonl"
BOT_TOKEN = "123456789:E2E-fake-token-never-valid-at-telegram"
ADMIN_KEY = secrets.token_urlsafe(32)  # a new operator key for each test process
# The only variables the child processes inherit; everything else is set explicitly.
_INHERITED_ENV = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOME", "LANG",
)


def free_port() -> int:
    """A random unused port below the range the system hands to outgoing connections.

    A port from bind(0) was taken again by another worker before the child could listen.
    """
    while True:
        port = 20_000 + secrets.randbelow(12_000)
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port


def child_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: os.environ[k] for k in _INHERITED_ENV if k in os.environ}
    env |= {"PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "NO_PROXY": "127.0.0.1,localhost"}
    return env | extra


class Server:
    """A child process serving HTTP, with its output captured to a file."""

    def __init__(self, args: list[str], *, cwd: Path, env: dict, log: Path, port: int) -> None:
        self.url = f"http://127.0.0.1:{port}"
        self.log = log
        self._out = log.open("wb")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        self.process = subprocess.Popen(
            [sys.executable, "-m", *args], cwd=cwd, env=env, stdout=self._out,
            stderr=subprocess.STDOUT, creationflags=flags,
        )

    def tail(self, lines: int = 60) -> str:
        return "\n".join(self.log.read_text("utf-8", errors="replace").splitlines()[-lines:])

    def wait_until(self, what: str, probe, timeout: float = 60) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                break
            try:
                if probe():
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        raise AssertionError(f"{what} did not happen; log tail:\n{self.tail()}")

    def stop(self) -> None:
        """Ask for a graceful shutdown so the bot's shutdown calls happen; then kill."""
        if self.process.poll() is None:
            try:
                if sys.platform == "win32":
                    self.process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    self.process.send_signal(signal.SIGINT)
                self.process.wait(timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                self.process.kill()
                self.process.wait(timeout=10)
        self._out.close()


def start_fake(workdir: Path) -> Server:
    port = free_port()
    server = Server(
        ["fake_telegram", "--port", str(port), "--token", BOT_TOKEN],
        cwd=workdir, env=child_env({"PYTHONPATH": str(E2E_DIR)}),
        log=workdir / "fake_telegram.log", port=port,
    )
    server.wait_until(
        "fake server start",
        lambda: httpx.get(f"{server.url}/_control/status", trust_env=False).is_success,
    )
    return server


def database_url(workdir: Path) -> str:
    external = os.environ.get("E2E_DATABASE_URL")
    if not external:
        return f"sqlite+aiosqlite:///{(workdir / 'e2e.db').as_posix()}"
    # Parallel workers may not share one schema: each gets its own database.
    worker = os.environ.get("PYTEST_XDIST_WORKER") or os.environ.get("E2E_SHARD_WORKER")
    return f"{external}_{worker}" if worker else external


def create_worker_database(workdir: Path, env: dict[str, str]) -> None:
    """Create this worker's Postgres database when it does not exist yet."""
    code = (
        "import asyncio, asyncpg, os\n"
        "base, name = os.environ['DATABASE_URL'].replace('+asyncpg', '').rsplit('/', 1)\n"
        "async def main():\n"
        "    conn = await asyncpg.connect(base + '/postgres')\n"
        "    if not await conn.fetchval('select 1 from pg_database where datname=$1', name):\n"
        "        await conn.execute(f'create database \"{name}\"')\n"
        "    await conn.close()\n"
        "asyncio.run(main())\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=workdir, env=env, timeout=60, check=True)


def app_env(workdir: Path, *, port: int, fake_url: str) -> dict[str, str]:
    return child_env(
        {
            "PYTHONPATH": str(REPO),
            "BOT_TOKEN": BOT_TOKEN,
            "TELEGRAM_API_BASE_URL": f"{fake_url}/bot",
            "PUBLIC_BASE_URL": f"http://127.0.0.1:{port}",
            "DATABASE_URL": database_url(workdir),
            "CHAIN_RPC": "http://127.0.0.1:9",
            "SINGULR_ENV_FILE": "",  # no env file at all
            "ADMIN_API_KEY": ADMIN_KEY,
        }
    )


def prove_env_isolation(workdir: Path, env: dict[str, str]) -> dict:
    """Load Settings exactly as the app will (same cwd and env) and report what it sees."""
    code = (
        "import json, os, pathlib, singulr; "
        "from singulr.config import get_settings; s = get_settings(); "
        "print(json.dumps({'env_file_present': pathlib.Path('.env').exists(), "
        "'code_is_this_checkout': pathlib.Path(singulr.__file__).resolve().parents[1] "
        "== pathlib.Path(os.environ['PYTHONPATH']).resolve(), "
        "'public_base_url_ok': s.public_base_url == __import__('os').environ['PUBLIC_BASE_URL'], "
        "'bot_api_ok': s.telegram_api_base_url == "
        "__import__('os').environ['TELEGRAM_API_BASE_URL'], "
        "'channel_id_unset': s.channel_id == 0, 'log_channel_unset': s.log_channel_id == 0, "
        "'chain_off': not s.chain_enabled}))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=workdir, env=env, capture_output=True, text=True,
        timeout=60, check=True,
    )
    return json.loads(done.stdout)


def reset_external_database(workdir: Path, env: dict[str, str]) -> None:
    """Give each journey an empty schema on E2E_DATABASE_URL. Destroys the app's tables."""
    name = env["DATABASE_URL"].rsplit("/", 1)[-1].lower()
    if "e2e" not in name and "test" not in name:
        raise AssertionError("E2E_DATABASE_URL database name must contain 'e2e' or 'test'")
    code = (
        "import asyncio; from singulr import models; from singulr.db import Base, engine\n"
        "async def main():\n"
        "    async with engine.begin() as conn:\n"
        "        await conn.run_sync(Base.metadata.drop_all)\n"
        "    await engine.dispose()\n"
        "asyncio.run(main())\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=workdir, env=env, timeout=60, check=True)


# -- device profiles -------------------------------------------------------


@dataclass(frozen=True)
class Profile:
    name: str
    engine: str
    device: str
    mobile: bool
    webgl_renderer: str


_NVIDIA = "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"

PROFILES = {
    p.name: p
    for p in (
        Profile("desktop-chromium", "chromium", "Desktop Chrome", False, _NVIDIA),
        Profile("desktop-firefox", "firefox", "Desktop Firefox", False, _NVIDIA),
        Profile("android-chromium", "chromium", "Pixel 7", True, "Mali-G710"),
        Profile("iphone-webkit", "webkit", "iPhone 14", True, "Apple GPU"),
        Profile("desktop-safari", "webkit", "Desktop Safari", False, "Apple GPU"),
    )
}

_addresses = itertools.count(1)


def new_address() -> str:
    """A client address nobody else in this test process has (documentation ranges)."""
    number = next(_addresses)
    return f"10.{number // 65025 % 255}.{number // 255 % 255}.{number % 255 or 1}"


@dataclass(frozen=True)
class Persona:
    """A person joining. Defaults describe an ordinary, legitimate member."""

    first_name: str = "Alex"
    username: str = "alex_rivera"
    language_code: str = "en"
    has_photo: bool = True
    typing_seed: int = 7
    blocks_fingerprint_script: bool = False
    mask_automation: bool = True  # False leaves the browser as Playwright made it
    one_language: bool = False  # True: the browser is set up with a single language
    wpm: int = 80


def _mask_script(profile: Profile, one_language: bool) -> str:
    """Report what a real browser of this kind reports to collectEnvFlags().

    WebKit keeps the engine's own language list: real Safari reports one language.
    """
    languages = "" if one_language or profile.engine == "webkit" else """
      Object.defineProperty(Navigator.prototype, 'languages',
        { get: () => ['en-US', 'en'], configurable: true });"""
    desktop_plugins = "" if profile.mobile else """
      if (navigator.plugins.length === 0) {
        Object.defineProperty(Navigator.prototype, 'plugins',
          { get: () => ({ length: 5 }), configurable: true });
      }"""
    return f"""
    (() => {{
      Object.defineProperty(Navigator.prototype, 'webdriver',
        {{ get: () => false, configurable: true }});
      {languages}
      {desktop_plugins}
      for (const name of ['WebGLRenderingContext', 'WebGL2RenderingContext']) {{
        const proto = window[name] && window[name].prototype;
        if (!proto) continue;
        const original = proto.getParameter;
        proto.getParameter = function (parameter) {{
          if (parameter === 0x9246) return {json.dumps(profile.webgl_renderer)};
          return original.call(this, parameter);
        }};
      }}
    }})();
    """


def new_context(
    browser, playwright, profile: Profile, persona: Persona, app_url: str, *,
    address: str | None = None, storage_state: dict | None = None,
):
    """A browser context for this person. Only the app and the cached script are reachable.

    `address` is what the app sees as the client, through X-Forwarded-For.
    """
    options = dict(playwright.devices[profile.device])
    options.pop("default_browser_type", None)
    context = browser.new_context(**options, locale="en-US", storage_state=storage_state)
    if persona.mask_automation:
        context.add_init_script(_mask_script(profile, persona.one_language))
    script = FINGERPRINT_JS.read_bytes()
    address = address or new_address()

    def route(route_) -> None:
        url = route_.request.url
        if url.startswith(app_url + "/"):
            route_.continue_(
                headers={**route_.request.headers, "x-forwarded-for": address}
            )
        elif url.startswith(FINGERPRINT_URL_PREFIX) and not persona.blocks_fingerprint_script:
            route_.fulfill(status=200, content_type="application/javascript", body=script)
        else:
            route_.abort("blockedbyclient")

    context.route("**/*", route)
    return context


# -- typing ----------------------------------------------------------------


def typing_delays(text: str, persona: Persona) -> list[float]:
    """Milliseconds before each key: seeded lognormal around the persona's speed.

    A word is five characters, so the mean gap is 12000 / wpm milliseconds.
    """
    rng = random.Random(persona.typing_seed)
    sigma = 0.4
    median = 12_000 / persona.wpm / math.exp(sigma**2 / 2)
    return [
        min(median * 4, max(median * 0.4, rng.lognormvariate(math.log(median), sigma)))
        for _ in text
    ]


def type_sentence(
    page, profile: Profile, delays_ms: list[float], text: str | None = None,
    *, by_word: bool = False,
) -> None:
    """Type the on-screen sentence, one key per delay.

    Desktop presses real keys. Mobile inserts text without keydown/keyup, as a soft
    keyboard does, so the page records `input` events only. `by_word` delivers a whole
    word per input event, as swipe and predictive keyboards do.
    """
    if text is None:
        text = page.inner_text("#sentence").strip().removeprefix('"').removesuffix('"')
    if len(delays_ms) != len(text):
        raise ValueError(f"need {len(text)} delays, got {len(delays_ms)}")
    page.click("#typed")
    if by_word:
        start = 0
        for word in re.findall(r"\S+\s*", text):
            page.wait_for_timeout(sum(delays_ms[start : start + len(word)]))
            start += len(word)
            page.keyboard.insert_text(word)
        return
    held = 0.0
    for char, delay in zip(text, delays_ms, strict=True):
        page.wait_for_timeout(max(1.0, delay - held))
        if profile.mobile:
            page.keyboard.insert_text(char)
            continue
        held = min(90.0, delay * 0.45)
        page.keyboard.down(char)
        page.wait_for_timeout(held)
        page.keyboard.up(char)
