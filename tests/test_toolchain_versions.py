"""The ruff version is set once, in requirements_test.txt."""

import re
from pathlib import Path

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
