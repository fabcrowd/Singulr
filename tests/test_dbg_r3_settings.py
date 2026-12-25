"""Round 3 findings about operator settings and the documents that describe a deployment."""

from __future__ import annotations

import re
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
