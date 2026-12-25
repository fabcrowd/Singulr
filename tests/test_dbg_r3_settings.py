"""Round 3 findings about operator settings and the documents that describe a deployment."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from singulr.config import Settings, get_settings
from singulr.startup_checks import config_problems

REPO = Path(__file__).resolve().parents[1]


def _doc(name: str) -> str:
    return (REPO / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("field", "written", "read"),
    [
        ("default_social_api_fail_mode", "FAIL_CLOSED", "fail_closed"),
        ("default_social_api_fail_mode", " Fail_Closed ", "fail_closed"),
        ("default_social_api_fail_mode", "", "fail_open"),
        ("default_network_registry_mode", " OFF ", "off"),
        ("default_network_registry_mode", "Read_Write", "read_write"),
        ("default_network_registry_mode", "", "read_write"),
        ("default_automation_flag_mode", "Block ", "block"),
        ("default_automation_flag_mode", "PENDING", "pending"),
        ("default_automation_flag_mode", "", "flag"),
    ],
)
def test_a_mode_setting_is_read_without_regard_to_case_and_space(
    field: str, written: str, read: str
) -> None:
    assert getattr(Settings(**{field: written}), field) == read


@pytest.mark.parametrize(
    ("variable", "written"),
    [
        ("DEFAULT_SOCIAL_API_FAIL_MODE", "fail-closed"),
        ("DEFAULT_SOCIAL_API_FAIL_MODE", "closed"),
        ("DEFAULT_NETWORK_REGISTRY_MODE", "read-write"),
        ("DEFAULT_AUTOMATION_FLAG_MODE", "blocked"),
    ],
)
def test_an_unknown_mode_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, variable: str, written: str
) -> None:
    monkeypatch.setenv(variable, written)

    with pytest.raises(ValidationError, match=variable):
        get_settings()


@pytest.mark.parametrize(
    ("configured", "sent"),
    [
        ("a-long-random-key", b"cl\xe9"),
        ("a-long-random-k\xe9y", b"wrong"),
        ("a-long-random-k\xe9y", "a-long-random-k\xe9y".encode("latin-1")),
    ],
)
async def test_a_non_ascii_admin_key_is_refused_not_an_error(
    api_client, monkeypatch: pytest.MonkeyPatch, configured: str, sent: bytes
) -> None:
    monkeypatch.setenv("ADMIN_API_KEY", configured)
    get_settings.cache_clear()

    response = await api_client.get("/api/admin/bans", headers={"X-Admin-Key": sent})

    assert response.status_code == 401


async def test_a_non_ascii_admin_key_sent_as_utf_8_is_accepted(
    api_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_API_KEY", "a-long-random-k\xe9y")
    get_settings.cache_clear()

    response = await api_client.get(
        "/api/admin/bans", headers={"X-Admin-Key": "a-long-random-k\xe9y".encode()}
    )

    assert response.status_code == 200


def test_the_blocklist_is_read_again_only_when_it_changes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "blocklist.json"
    path.write_text('{"entries": [{"telegram_user_id": 1}, {}]}', encoding="utf-8")
    settings = Settings(bot_token="", social_blocklist_path=str(path))

    def skipped() -> int:
        return sum("is skipped" in record.getMessage() for record in caplog.records)

    assert config_problems(settings) == config_problems(settings) == []
    assert skipped() == 1

    path.write_text("not json", encoding="utf-8")

    assert len(config_problems(settings)) == 1
    assert len(config_problems(settings)) == 1
    assert sum("cannot be loaded" in record.getMessage() for record in caplog.records) == 1


def test_the_operator_blocklist_cannot_be_committed_by_accident() -> None:
    def ignored(name: str) -> bool:
        command = ["git", "check-ignore", "--no-index", "-q", name]
        return subprocess.run(command, cwd=REPO, check=False).returncode == 0

    assert ignored("data/social_blocklist.json")
    assert not ignored("data/social_blocklist.example.json")


@pytest.mark.parametrize("content", [None, "not json", '{"entires": []}'])
def test_a_blocklist_that_cannot_be_read_is_reported_at_start(
    tmp_path: Path, content: str | None
) -> None:
    path = tmp_path / "blocklist.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    [problem] = config_problems(Settings(bot_token="", social_blocklist_path=str(path)))

    assert "SOCIAL_BLOCKLIST_PATH" in problem
    assert str(path) in problem
    assert "\n" not in problem


def test_a_readable_blocklist_is_not_a_problem() -> None:
    path = REPO / "data" / "social_blocklist.example.json"

    assert config_problems(Settings(bot_token="", social_blocklist_path=str(path))) == []


@pytest.mark.parametrize(
    ("compose", "mount"),
    [
        ("docker-compose.prod.yml", "./data:/app/data:ro"),
        ("deploy/docker-compose.shared-host.yml", "../data:/app/data:ro"),
    ],
)
def test_the_app_container_sees_the_blocklist_folder(compose: str, mount: str) -> None:
    app_service = _doc(compose).split("\n  app:\n")[1].split("\n  db:\n")[0]

    # A folder, not the file: Docker makes a folder in place of a missing file.
    assert f"volumes:\n      - {mount}\n" in app_service


def test_the_deploy_step_gives_the_path_inside_the_container() -> None:
    assert "SOCIAL_BLOCKLIST_PATH=data/social_blocklist.json" in _doc("docs/DEPLOY.md")


def test_the_cloud_guide_reads_the_proxy_address_from_the_compose_network() -> None:
    guide = _doc("docs/PHASE_A_CLOUD_HOST.md")

    # 172.17.0.1 is the default bridge; the Compose app is on its project's own network.
    assert "172.17.0.1" not in guide
    assert "docker network inspect singulr_default" in guide
    assert "172.17.0.1" not in _doc("deploy/Caddyfile.example")


def test_the_shared_host_runbook_says_queued_join_requests_are_handled() -> None:
    update = _doc("docs/DEPLOY_SHARED_HOST.md").split("\n## Update\n")[1].split("\n## ")[0]

    assert "drop_pending_updates=True" not in update
    assert "5 minutes" in update


@pytest.mark.parametrize("name", ["docs/DEPLOY.md", ".env.example"])
def test_the_proxy_rule_says_to_list_every_hop(name: str) -> None:
    assert "every proxy" in _doc(name).lower()


def test_the_browser_job_has_90_minutes() -> None:
    browser_job = _doc(".github/workflows/ci.yml").split("\n  e2e:\n")[1]

    assert re.search(r"^    timeout-minutes: 90$", browser_job, flags=re.MULTILINE)
