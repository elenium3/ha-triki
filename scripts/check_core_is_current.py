#!/usr/bin/env python3
"""Fail when the tests run on an old Home Assistant.

The installed core may miss a monthly release for GRACE_DAYS, which gives the
test package time to follow. Patch releases do not count.
"""

import json
import sys
import urllib.request
from datetime import UTC, datetime, timedelta

from homeassistant.const import __version__ as installed

GRACE_DAYS = 14


def month(version: str) -> tuple[int, int]:
    """2026.12.4 -> (2026, 12)"""
    year, number = version.split(".")[:2]
    return int(year), int(number)


def overdue(core: str, releases: dict[str, list[dict[str, str]]], now: datetime) -> str | None:
    """The first monthly release newer than `core` that is past the grace period."""
    for version, files in releases.items():
        if not files or not version.endswith(".0") or month(version) <= month(core):
            continue
        released = datetime.fromisoformat(files[0]["upload_time_iso_8601"])
        if now - released > timedelta(days=GRACE_DAYS):
            return version
    return None


def main() -> int:
    """Compare the installed core with the releases on PyPI."""
    with urllib.request.urlopen("https://pypi.org/pypi/homeassistant/json", timeout=30) as reply:
        releases = json.load(reply)["releases"]
    if missed := overdue(installed, releases, datetime.now(UTC)):
        print(
            f"tests ran on Home Assistant {installed}; {missed} is out for over {GRACE_DAYS} days"
        )
        return 1
    print(f"Home Assistant {installed} is current")
    return 0


if __name__ == "__main__":
    sys.exit(main())
