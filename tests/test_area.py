"""Filing the cluster device under its own area.

Most of what this integration creates is diagnostic and stays off the default
dashboard. The switches are deliberately not diagnostic — a control buried in
diagnostics is a control nobody finds — so they surface among the lamps unless
something files them somewhere meaningful.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from custom_components.cluster_state_sync import area


class _Devices:
    def __init__(self, device):
        self._device = device
        self.updated: dict = {}

    def async_get_device(self, identifiers):  # noqa: ARG002
        return self._device

    def async_update_device(self, device_id, **kwargs):
        self.updated = {"device_id": device_id, **kwargs}


class _Areas:
    def __init__(self, existing=None):
        self._existing = existing
        self.created: list[str] = []

    def async_get_area_by_name(self, name):
        return self._existing

    def async_create(self, name, icon=None):  # noqa: ARG002
        self.created.append(name)
        return SimpleNamespace(id="area_new", name=name)


def _run(hass, entry, devices, areas, monkeypatch):
    monkeypatch.setattr(area.dr, "async_get", lambda _h: devices)
    monkeypatch.setattr(area.ar, "async_get", lambda _h: areas)
    return asyncio.run(area.async_assign_area(hass, entry))


def test_an_unfiled_device_is_put_in_the_cluster_area(monkeypatch) -> None:
    devices = _Devices(SimpleNamespace(id="dev1", area_id=None))
    areas = _Areas(existing=None)
    result = _run(object(), SimpleNamespace(entry_id="e1"), devices, areas, monkeypatch)
    assert result == "area_new"
    assert areas.created == [area.AREA_NAME]
    assert devices.updated["area_id"] == "area_new"


def test_an_existing_area_is_reused_not_duplicated(monkeypatch) -> None:
    """Two nodes, two config entries, one area — not 'Cluster' and 'Cluster 2'."""
    devices = _Devices(SimpleNamespace(id="dev1", area_id=None))
    areas = _Areas(existing=SimpleNamespace(id="area_existing", name=area.AREA_NAME))
    result = _run(object(), SimpleNamespace(entry_id="e1"), devices, areas, monkeypatch)
    assert result == "area_existing"
    assert areas.created == [], "must not create a second area with the same name"


def test_an_operator_s_own_area_is_never_overridden(monkeypatch) -> None:
    """Someone who filed this under 'Loft' or 'Servers' meant it.

    An integration that quietly moved things back on every restart would be
    worse than one that never helped at all.
    """
    devices = _Devices(SimpleNamespace(id="dev1", area_id="their_choice"))
    areas = _Areas(existing=None)
    result = _run(object(), SimpleNamespace(entry_id="e1"), devices, areas, monkeypatch)
    assert result is None
    assert devices.updated == {}, "the device must not be touched"
    assert areas.created == []


def test_a_missing_device_is_not_an_error(monkeypatch) -> None:
    """Platforms may not have created it yet. Nothing to file is not a failure."""
    devices = _Devices(None)
    areas = _Areas(existing=None)
    assert _run(object(), SimpleNamespace(entry_id="e1"), devices, areas, monkeypatch) is None


def test_failure_is_swallowed_so_setup_survives(monkeypatch) -> None:
    """Tidying a device list must never stop the cluster starting."""

    def _boom(_hass):
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(area.dr, "async_get", _boom)
    assert asyncio.run(area.async_assign_area(object(), SimpleNamespace(entry_id="e1"))) is None


# ---------------------------------------------------------------------------
# The lookup itself. Home Assistant 2026.10 stopped treating a device
# identifier as unique across config entries and deprecated
# `async_get_device` (it stops working in 2027.8.0). The replacement,
# `async_get_device_by_identifier`, does not exist on the declared floor
# (2026.6.4), so the code has to pick whichever the running core offers.
#
# The fakes above have ONLY the old method, so the five tests above are also
# the floor-path tests. The ones below cover the new path.
# ---------------------------------------------------------------------------


class _DevicesWithBoth(_Devices):
    """A registry offering both lookups, where the deprecated one must not run."""

    def __init__(self, device):
        super().__init__(device)
        self.by_identifier_calls: list[tuple] = []

    def async_get_device(self, identifiers):  # noqa: ARG002
        raise AssertionError("the deprecated lookup ran although the new one exists")

    def async_get_device_by_identifier(self, identifier, config_entry_id):
        self.by_identifier_calls.append((identifier, config_entry_id))
        return self._device


def test_the_new_lookup_is_preferred_and_scoped_to_this_entry(monkeypatch) -> None:
    devices = _DevicesWithBoth(SimpleNamespace(id="dev1", area_id=None))
    areas = _Areas(existing=None)
    result = _run(object(), SimpleNamespace(entry_id="e1"), devices, areas, monkeypatch)
    assert result == "area_new"
    assert devices.by_identifier_calls == [((area.DOMAIN, "e1"), "e1")]
    assert devices.updated == {"device_id": "dev1", "area_id": "area_new"}


async def test_against_the_real_registry_without_the_deprecated_call(hass, caplog) -> None:
    """The fakes cannot say whether the real registry accepts the call.

    Runs against whatever core is installed. On a core that has deprecated
    `async_get_device`, calling it either logs a usage report or raises (which
    `async_assign_area` swallows, returning None) -- so both assertions below
    reject the old call, by different routes.
    """
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(domain=area.DOMAIN, data={})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(area.DOMAIN, entry.entry_id)}
    )
    assert device.area_id is None, "control: the device must start unfiled"

    area_id = await area.async_assign_area(hass, entry)

    assert area_id is not None
    assert ar.async_get(hass).async_get_area(area_id).name == area.AREA_NAME
    assert dr.async_get(hass).async_get(device.id).area_id == area_id
    assert "async_get_device`, which is deprecated" not in caplog.text
