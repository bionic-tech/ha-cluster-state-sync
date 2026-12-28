#!/usr/bin/env python3
"""Is there a test harness for this Home Assistant release, or did pip improvise?

Each `pytest-homeassistant-custom-component` release pins one exact Home
Assistant. Ask pip for a core that has no harness yet and it does NOT fail: it
walks back to 0.2.1, which predates exact pins and accepts any core, and brings
pytest 6.2.2 with it. The suite then dies on load with a pytest traceback that
says nothing about the cause.

    python scripts/ha_harness_check.py 2026.11.3     # harness=true | harness=false

Prints a line for `$GITHUB_OUTPUT`. A release NEWER than the one we pin may
legitimately be waiting for its harness, so that is `harness=false` and the
caller skips the suite and says so. For anything else a missing harness means
the install is wrong, and this exits 1: "not published yet" and "broken" must
not look the same.
"""

from __future__ import annotations

import importlib.metadata
import json
import pathlib
import re
import sys
import urllib.request

REPO = pathlib.Path(__file__).resolve().parent.parent
HARNESS = "pytest-homeassistant-custom-component"


def pinned_core(requires: list[str]) -> str | None:
    """The exact core a harness release was built for, if it names one."""
    for requirement in requires:
        if m := re.match(r"^homeassistant\s*\(?==\s*([\w.]+)\)?", requirement):
            return m.group(1)
    return None


def our_target(fetch=None) -> str:
    """The core our own pinned harness was built for. `fetch` is for tests."""
    text = (REPO / "requirements-dev.txt").read_text(encoding="utf-8")
    m = re.search(rf"^{HARNESS}==(\S+)$", text, re.M)
    if not m:
        raise SystemExit(f"requirements-dev.txt does not pin {HARNESS}")
    if fetch is None:

        def fetch(version: str) -> str:
            url = f"https://pypi.org/pypi/{HARNESS}/{version}/json"
            with urllib.request.urlopen(url, timeout=30) as r:  # noqa: S310
                return r.read().decode()

    core = pinned_core(json.loads(fetch(m.group(1)))["info"]["requires_dist"] or [])
    if core is None:
        raise SystemExit(f"{HARNESS} {m.group(1)} names no exact Home Assistant")
    return core


def has_harness(core: str, installed_for: str | None, target: str) -> bool:
    """True if the suite can run. Raises when a missing harness is a fault."""
    if installed_for == core:
        return True

    def key(version: str) -> tuple[int, ...]:
        return tuple(int(p) for p in version.split("."))

    if key(core) > key(target):
        return False
    raise SystemExit(
        f"no harness for Home Assistant {core} was installed (got one for "
        f"{installed_for or 'no particular version'}), but {core} is not newer than "
        f"{target}, which we already test. The install is broken."
    )


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        raise SystemExit("usage: ha_harness_check.py <home assistant version>")
    installed_for = pinned_core(importlib.metadata.requires(HARNESS) or [])
    print(f"harness={str(has_harness(argv[0], installed_for, our_target())).lower()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
