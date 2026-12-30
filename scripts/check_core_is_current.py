#!/usr/bin/env python3
"""Fail when the installed Home Assistant is behind the newest monthly release.

Patch releases may differ: the test package can be a few days late with those.
"""

import json
import sys
import urllib.request

from homeassistant.const import __version__ as installed


def month(version: str) -> tuple[int, int]:
    """2026.12.4 -> (2026, 12)"""
    year, number = version.split(".")[:2]
    return int(year), int(number)


def main() -> int:
    """Compare the installed core with the latest stable one on PyPI."""
    with urllib.request.urlopen("https://pypi.org/pypi/homeassistant/json", timeout=30) as reply:
        latest = json.load(reply)["info"]["version"]
    if month(installed) < month(latest):
        print(f"tests ran on Home Assistant {installed}, but {latest} is out")
        return 1
    print(f"Home Assistant {installed} is current (latest: {latest})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
