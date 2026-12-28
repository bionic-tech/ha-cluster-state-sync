"""Telling "no harness published yet" apart from "the install went wrong"."""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

import ha_harness_check as h  # noqa: E402


def test_a_harness_built_for_this_core_runs_the_suite() -> None:
    assert h.has_harness("2026.9.4", "2026.9.4", "2026.10.4") is True


def test_a_newer_core_without_a_harness_skips_the_suite() -> None:
    """What pip really did for 2026.11.3: 0.2.1, which names no version."""
    assert h.has_harness("2026.11.3", None, "2026.10.4") is False


@pytest.mark.parametrize("core", ["2026.6.4", "2026.9.4", "2026.10.4"])
@pytest.mark.parametrize("installed_for", [None, "2026.8.3"])
def test_a_missing_harness_we_know_exists_is_a_failure(
    core: str, installed_for: str | None
) -> None:
    """🚨 Otherwise a bad install turns every leg into a green that ran nothing."""
    with pytest.raises(SystemExit, match="install is broken"):
        h.has_harness(core, installed_for, "2026.10.4")


def test_versions_compare_as_numbers() -> None:
    """As text, 2026.9 sorts after 2026.10 and would be excused."""
    with pytest.raises(SystemExit):
        h.has_harness("2026.9.4", None, "2026.10.4")


def test_only_an_exact_pin_counts() -> None:
    assert h.pinned_core(["pytest==9.0.3", "homeassistant==2026.10.4"]) == "2026.10.4"
    assert h.pinned_core(["homeassistant", "pytest (==6.2.2)"]) is None
    assert h.pinned_core(["homeassistant>=2026.1"]) is None


def test_our_target_comes_from_the_requirements_pin() -> None:
    asked: list[str] = []

    def fetch(version: str) -> str:
        asked.append(version)
        return json.dumps({"info": {"requires_dist": ["homeassistant==2026.10.4"]}})

    assert h.our_target(fetch) == "2026.10.4"
    assert f"{h.HARNESS}=={asked[0]}" in (h.REPO / "requirements-dev.txt").read_text()
