"""Device model and sample replay used by the added balance personas."""

from __future__ import annotations

import random
import sys
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import balance_personas2 as goal2  # noqa: E402


class _Old(BaseModel):
    token: str


class _New(_Old):
    device_profile: dict | None = None


@dataclass(frozen=True)
class _Person:
    reps: tuple


def _browser(machine: str, browser: str, **extra) -> goal2.BrowserDevice:
    return goal2.BrowserDevice("windows", machine, "token", browser, "fb_1", **extra)


def test_device_profile_is_sent_only_when_the_model_has_the_field() -> None:
    device = _browser("m", "chromium")

    assert goal2.add_device_profile({"token": "t"}, _Old, device) == {"token": "t"}
    sent = goal2.add_device_profile({"token": "t"}, _New, device)
    assert tuple(sent["device_profile"]) == goal2.PROFILE_KEYS


def test_two_browsers_share_the_machine_values_and_nothing_else() -> None:
    first, second = _browser("m", "chromium"), _browser("m", "firefox")

    assert first.profile == second.profile
    assert first.visitor_id != second.visitor_id
    assert goal2.machine_profile("windows", "m|browser2") == first.profile


def test_identical_computers_and_privacy_browsers() -> None:
    original = _browser("m", "chromium")
    twin = _browser("m-twin", "chromium", like="m")

    assert twin.profile == original.profile
    assert twin.visitor_id != original.visitor_id
    assert set(_browser("m", "firefox", hidden=True).profile.values()) == {None}


def test_replay_variants_change_only_what_they_name() -> None:
    person = _Person(({"dd": [0.2], "ud": [0.1], "hold": [0.08]},))

    slow = goal2.rescaled(person, 1.25).reps[0]
    noisy = goal2.jittered(person, random.Random(1)).reps[0]

    assert slow == {"dd": [0.25], "ud": [0.125], "hold": [0.1]}
    assert noisy["dd"] == [0.2] and noisy["hold"] == [0.08]
    assert 0 < abs(noisy["ud"][0] - 0.1) <= 0.002
