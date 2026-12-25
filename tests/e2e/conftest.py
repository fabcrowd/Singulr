"""Fixtures for the browser journeys. Run through scripts/e2e.ps1 (or `-m e2e`).

The default `pytest -q` run collects nothing from this directory. Keep the top-level
imports here to pytest only: that run loads this file, and CI has no Playwright.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

import pytest

_config = None
_rows: list[dict] = []
_state: dict[str, dict] = {}


def _enabled(config) -> bool:
    expression = config.getoption("markexpr") or ""
    return "e2e" in expression and "not e2e" not in expression


def _is_worker(config) -> bool:
    return hasattr(config, "workerinput")


def _results_path() -> Path:
    import report

    return Path(os.environ.get("E2E_RESULTS") or report.CACHE / "results.jsonl")


def pytest_addoption(parser) -> None:
    parser.addoption("--shard", default="", help="I/N: run every Nth row, without xdist")


def pytest_configure(config) -> None:
    global _config
    config.addinivalue_line("markers", "e2e: browser journeys against a fake Telegram")
    if not _enabled(config) or _is_worker(config) or config.getoption("collectonly"):
        return
    import report

    _config = config
    shard = config.getoption("shard")
    if shard:  # parallel shards may not share one Postgres database
        os.environ["E2E_SHARD_WORKER"] = f"shard{shard.split('/')[0]}"
    report.CACHE.mkdir(parents=True, exist_ok=True)
    _results_path().write_text("", encoding="utf-8")
    if not config.getoption("shard"):
        for folder in ("transcripts", "observations", "logs"):
            shutil.rmtree(report.CACHE / folder, ignore_errors=True)


def pytest_ignore_collect(collection_path, config):
    if collection_path.name.startswith("test_") and not _enabled(config):
        return True
    return None


def pytest_collection_modifyitems(config, items) -> None:
    shard = config.getoption("shard")
    if shard:
        index, count = (int(part) for part in shard.split("/"))
        items[:] = items[index - 1 :: count]


def pytest_runtest_logreport(report) -> None:
    """One result row per test. Runs in the only process that writes the results file."""
    if _config is None:
        return
    state = _state.setdefault(report.nodeid, {"outcome": "passed", "seconds": 0.0})
    state["seconds"] += report.duration
    if report.failed:
        state["outcome"] = "failed"
    elif report.skipped:
        state["outcome"] = "skipped"
    if report.when != "teardown":
        return
    path, _, name = report.nodeid.partition("::")
    row = {
        "suite": Path(path).stem.removeprefix("test_"),
        "row": name,
        "outcome": state["outcome"],
        "seconds": round(state["seconds"], 1),
    }
    _rows.append(row)
    with open(_results_path(), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def pytest_sessionfinish(session, exitstatus) -> None:
    if _config is None or session.config.getoption("shard"):
        return  # sharded runs are judged by report.py over all the files
    import report

    report.combine("transcripts", "admin_install_transcript.txt")
    report.combine("observations", "observations.txt")
    config = session.config
    whole = not config.getoption("keyword") and all(
        Path(arg).name == "e2e" for arg in config.args
    )
    found = report.problems(_rows, complete=whole)
    if report.log_row()["outcome"] != "passed":
        found.append("failed: logs no_token_in_app_output")
    if found:
        print("\n" + "\n".join(found))
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    app = getattr(item, "_app", None)
    if report.failed and app is not None and app.server is not None:
        report.sections.append(("app log tail", app.server.tail()))


@pytest.fixture(scope="session", autouse=True)
def _e2e_prerequisites():
    import harness

    if not harness.FINGERPRINT_JS.is_file():
        pytest.fail(
            f"{harness.FINGERPRINT_JS} is missing. Run scripts/e2e.ps1, which downloads it.",
            pytrace=False,
        )


@pytest.fixture(scope="session")
def playwright_instance():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        yield playwright


@pytest.fixture(scope="session")
def browsers(playwright_instance):
    """One browser per engine, launched on first use."""
    launched = {}

    def get(engine: str):
        if engine not in launched:
            args = ["--disable-blink-features=AutomationControlled"] if engine == "chromium" else []
            launched[engine] = getattr(playwright_instance, engine).launch(args=args)
        return launched[engine]

    yield get
    for browser in launched.values():
        browser.close()


@pytest.fixture
def web(browsers, playwright_instance):
    from actions import Web

    web = Web(browsers, playwright_instance)
    yield web
    web.close()


@pytest.fixture
def fake(tmp_path):
    import harness
    from fake_telegram.client import FakeTelegramClient

    server = harness.start_fake(tmp_path)
    client = FakeTelegramClient(server.url)
    try:
        yield client
        restricted = [c["params"] for c in client.calls() if c["method"] == "restrictChatMember"]
        assert not restricted, f"the bot must restrict nobody, yet it called: {restricted}"
    finally:
        client.close()
        server.stop()


class App:
    """The real app for one row: one database, restartable on the same port."""

    def __init__(self, tmp_path: Path, fake, name: str) -> None:
        import harness

        self.tmp_path = tmp_path
        self.fake = fake
        self.name = name
        self.port = harness.free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = None
        self.overrides: dict[str, str] = {}
        self._runs = 0

    def env(self) -> dict[str, str]:
        import harness

        env = harness.app_env(self.tmp_path, port=self.port, fake_url=self.fake.url)
        return env | {"TRUSTED_PROXY_IPS": "127.0.0.1"} | self.overrides

    def prepare(self) -> None:
        """Prove the child sees only the harness settings, and empty an external database."""
        import harness

        env = self.env()
        seen = harness.prove_env_isolation(self.tmp_path, env)
        assert seen.pop("env_file_present") is False, "a .env is visible to the app"
        for name, check in (("CHANNEL_ID", "channel_id_unset"),
                            ("LOG_CHANNEL_ID", "log_channel_unset")):
            if name in self.overrides:  # set on purpose by this row
                seen.pop(check)
        assert all(seen.values()), f"app settings differ from the harness environment: {seen}"
        if not env["DATABASE_URL"].startswith("sqlite"):
            if os.environ.get("PYTEST_XDIST_WORKER") or os.environ.get("E2E_SHARD_WORKER"):
                harness.create_worker_database(self.tmp_path, env)
            harness.reset_external_database(self.tmp_path, env)

    def start(self) -> None:
        import harness
        import httpx

        self._runs += 1
        polls = self.fake.polls()
        self.server = harness.Server(
            ["uvicorn", "singulr.main:app", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=self.tmp_path, env=self.env(),
            log=self.tmp_path / f"app{self._runs}.log", port=self.port,
        )
        self.server.wait_until(
            "app /health with bot_running",
            lambda: httpx.get(f"{self.url}/health", trust_env=False).json()["bot_running"],
        )
        self.server.wait_until("the bot's first getUpdates", lambda: self.fake.polls() > polls)

    def stop(self) -> None:
        import report

        if self.server is None:
            return
        started = time.monotonic()
        self.server.stop()
        print(f"app stopped in {time.monotonic() - started:.1f}s")
        logs = report.CACHE / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.server.log, logs / f"{self.name}-{self._runs}.log")
        self.server = None

    def restart(self, **overrides: str) -> None:
        self.stop()
        self.overrides = self.overrides | overrides
        self.start()

    def log_text(self) -> str:
        return "\n".join(
            p.read_text("utf-8", errors="replace") for p in sorted(self.tmp_path.glob("app*.log"))
        )


@pytest.fixture
def row_name(request) -> str:
    """This test's name as a file name."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", request.node.name).strip("_")


@pytest.fixture
def start_app(request, tmp_path, fake, row_name):
    """Start the app with extra settings: start_app(TOKEN_EXPIRY_MINUTES="1")."""
    app = App(tmp_path, fake, row_name)
    request.node._app = app

    def start(**overrides: str) -> App:
        app.overrides = overrides
        app.prepare()
        app.start()
        return app

    try:
        yield start
    finally:
        app.stop()
    # After shutdown, so calls the bot makes while stopping are checked too.
    assert fake.unknown_calls() == []


@pytest.fixture
def app(start_app):
    """The real app, fresh per journey, with its own empty database."""
    return start_app()
