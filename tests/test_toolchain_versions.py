"""The ruff version is set once, in requirements_test.txt."""

import re
from datetime import UTC, datetime
from pathlib import Path

from scripts.check_core_is_current import overdue

ROOT = Path(__file__).parent.parent


def test_pre_commit_ruff_matches_requirements() -> None:
    """pre-commit runs the same ruff as CI, which reads requirements_test.txt."""
    pinned = re.search(r"^ruff==(\S+)$", (ROOT / "requirements_test.txt").read_text(), re.MULTILINE)
    hook = re.search(
        r"ruff-pre-commit\s+rev: v(\S+)", (ROOT / ".pre-commit-config.yaml").read_text()
    )
    assert pinned and hook
    assert hook.group(1) == pinned.group(1)


def test_ci_lint_uses_the_pinned_ruff() -> None:
    """No lint step runs an unpinned `uvx ruff`."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "uvx ruff" not in workflow
    assert "grep '^ruff==' requirements_test.txt" in workflow


def test_security_workflow_uses_the_pinned_zizmor() -> None:
    """The workflow audit runs the zizmor pinned in requirements_test.txt."""
    workflow = (ROOT / ".github" / "workflows" / "security.yml").read_text()
    assert "uvx zizmor" not in workflow
    assert "grep '^zizmor==' requirements_test.txt" in workflow
    assert re.search(r"^zizmor==\S+$", (ROOT / "requirements_test.txt").read_text(), re.MULTILINE)


def test_helpers_come_through_ha_testing() -> None:
    """Only tests/ha_testing.py names a test package: the two cores have different ones."""
    direct = re.compile(r"^\s*(?:from|import) pytest_homeassistant", re.MULTILINE)
    offenders = [
        path.name
        for path in (ROOT / "tests").glob("*.py")
        if path.name != "ha_testing.py" and direct.search(path.read_text())
    ]
    assert offenders == []


def test_an_old_core_is_reported_after_the_grace_period() -> None:
    """A monthly release counts once it is two weeks old; patches and betas never do."""
    releases = {
        version: [{"upload_time_iso_8601": f"{day}T12:00:00.000000Z"}]
        for version, day in {
            "2026.10.4": "2026-10-24",
            "2026.11.0b0": "2026-10-28",
            "2026.11.0": "2026-11-04",
            "2026.11.1": "2026-11-08",
        }.items()
    }
    early, late = datetime(2026, 11, 10, tzinfo=UTC), datetime(2026, 11, 25, tzinfo=UTC)
    assert overdue("2026.10.4", releases, early) is None
    assert overdue("2026.10.4", releases, late) == "2026.11.0"
    assert overdue("2026.11.0", releases, late) is None
    assert overdue("2026.10.4", {"2026.11.0": []}, late) is None  # a release without files
