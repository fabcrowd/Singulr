"""Structural checks for GitHub Actions CI workflow."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CI_PATH = REPO / ".github" / "workflows" / "ci.yml"
PAGE_TESTS = "tests/test_dbg_r1_page.py"


def test_ci_workflow_file_exists() -> None:
    """CI workflow is present."""
    assert CI_PATH.is_file()


def test_ci_workflow_runs_pytest_ruff_and_compile() -> None:
    """Workflow mirrors local verify suite."""
    text = CI_PATH.read_text(encoding="utf-8").lower()
    assert "pytest" in text
    assert "ruff" in text
    assert "compile" in text or "hardhat" in text


def test_ci_workflow_uses_python_and_node() -> None:
    """Toolchain versions are pinned for CI."""
    text = CI_PATH.read_text(encoding="utf-8")
    assert "python-version" in text
    assert "'3.12" in text or '"3.12' in text or "3.11" in text
    assert "node-version" in text
    assert "'20" in text or '"20' in text


def test_ci_workflow_triggers_on_push_and_pr() -> None:
    """Workflow runs on push and pull_request."""
    text = CI_PATH.read_text(encoding="utf-8")
    assert "push:" in text
    assert "pull_request:" in text


def test_the_browser_job_runs_the_page_tests_and_requires_the_browser() -> None:
    workflow = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    unit_job, browser_job = workflow.split("\n  e2e:\n")

    steps = [step for step in browser_job.split("\n      - ") if PAGE_TESTS in step]

    assert len(steps) == 1
    assert 'PAGE_TESTS_REQUIRE_BROWSER: "1"' in steps[0]
    assert "playwright" not in unit_job


def test_a_required_page_test_run_without_playwright_fails(tmp_path) -> None:
    broken = tmp_path / "playwright"
    broken.mkdir()
    (broken / "__init__.py").write_text("raise ModuleNotFoundError('no playwright', name='playwright')\n", "utf-8")
    env = os.environ | {"PYTHONPATH": str(tmp_path), "PAGE_TESTS_REQUIRE_BROWSER": "1"}

    run = subprocess.run(
        [sys.executable, "-m", "pytest", PAGE_TESTS, "-q", "-p", "no:cacheprovider"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    # 5 is "nothing collected", which is what a skipped module gives.
    assert run.returncode not in (0, 5), run.stdout
