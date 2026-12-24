"""Fixtures for the browser journeys. Run through scripts/e2e.ps1 (or `-m e2e`).

The default `pytest -q` run collects nothing from this directory. Keep the top-level
imports here to pytest only: that run loads this file, and CI has no Playwright.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

import pytest

EXPECTED_ROWS = {
    (journey, profile)
    for journey in ("join_supergroup", "join_channel")
    for profile in ("desktop-chromium", "desktop-firefox", "android-chromium", "iphone-webkit")
}
_rows: list[dict] = []


def _enabled(config) -> bool:
    expression = config.getoption("markexpr") or ""
    return "e2e" in expression and "not e2e" not in expression


def pytest_configure(config) -> None:
    config.addinivalue_line("markers", "e2e: browser journeys against a fake Telegram")


def pytest_ignore_collect(collection_path, config):
    if collection_path.name.startswith("test_") and not _enabled(config):
        return True
    return None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    server = getattr(item, "_app_server", None)
    if report.failed and server is not None:
        report.sections.append(("app log tail", server.tail()))
    item._seconds = getattr(item, "_seconds", 0.0) + report.duration
    result = getattr(item, "_result", "passed")
    if report.failed:
        item._result = result = "failed"
    elif report.skipped:
        item._result = result = "skipped"
    if report.when != "teardown" or "profile" not in getattr(item, "funcargs", {}):
        return
    row = {
        "journey": item.funcargs["journey"],
        "profile": item.funcargs["profile"].name,
        "outcome": result,
        "seconds": round(item._seconds, 1),
    }
    _rows.append(row)
    with open(item.config._e2e_results, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def pytest_sessionfinish(session, exitstatus) -> None:
    if not _enabled(session.config) or session.config.getoption("collectonly"):
        return
    ran = {(r["journey"], r["profile"]) for r in _rows if r["outcome"] != "skipped"}
    missing = sorted(EXPECTED_ROWS - ran)
    if missing:
        print(f"\nE2E rows missing or skipped: {missing}")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(scope="session", autouse=True)
def _e2e_prerequisites(request):
    import harness

    if not harness.FINGERPRINT_JS.is_file():
        pytest.fail(
            f"{harness.FINGERPRINT_JS} is missing. Run scripts/e2e.ps1, which downloads it.",
            pytrace=False,
        )
    harness.CACHE.mkdir(parents=True, exist_ok=True)
    harness.RESULTS.write_text("", encoding="utf-8")
    request.config._e2e_results = harness.RESULTS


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
def fake(tmp_path):
    import harness
    from fake_telegram.client import FakeTelegramClient

    server = harness.start_fake(tmp_path)
    client = FakeTelegramClient(server.url)
    try:
        yield client
    finally:
        client.close()
        server.stop()


@dataclass
class App:
    url: str
    log: object


@pytest.fixture
def app(request, tmp_path, fake):
    """The real app, fresh per journey, with its own empty database."""
    import harness
    import httpx

    port = harness.free_port()
    env = harness.app_env(tmp_path, port=port, fake_url=fake.url)
    seen = harness.prove_env_isolation(tmp_path, env)
    assert seen.pop("env_file_present") is False, "a .env is visible to the app"
    assert all(seen.values()), f"app settings differ from the harness environment: {seen}"
    if not env["DATABASE_URL"].startswith("sqlite"):
        harness.reset_external_database(tmp_path, env)

    server = harness.Server(
        ["uvicorn", "singulr.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=tmp_path, env=env, log=tmp_path / "app.log", port=port,
    )
    request.node._app_server = server
    try:
        server.wait_until(
            "app /health",
            lambda: httpx.get(f"{server.url}/health", trust_env=False).is_success,
        )
        server.wait_until("the bot's first getUpdates", lambda: fake.polls() > 0)
        yield App(server.url, server.log)
    finally:
        started = time.monotonic()
        server.stop()
        print(f"app stopped in {time.monotonic() - started:.1f}s")
    # After shutdown, so calls the bot makes while stopping are checked too.
    assert fake.unknown_calls() == []
