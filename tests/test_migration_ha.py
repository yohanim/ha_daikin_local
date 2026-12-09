"""Unique ID migration against the real device and entity registries."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant")

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.daikin_local.const import DOMAIN
from tests.coordinator_test_support import load_init_module

pytestmark = pytest.mark.requires_ha

OLD_ID = "192.0.2.10"  # legacy unique id: the host
MAC = "70:66:55:73:26:9a"


@pytest.mark.asyncio
async def test_migration_removes_this_entrys_duplicate_only(hass) -> None:
    """A device of this entry already on the new MAC is removed; others stay.

    Connections are only unique within a config entry, so another entry's
    device with the same MAC is not a duplicate of this one.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=OLD_ID, data={"host": "192.0.2.10"}
    )
    entry.add_to_hass(hass)
    other = MockConfigEntry(domain="other", data={})
    other.add_to_hass(hass)
    devices = dr.async_get(hass)
    entities = er.async_get(hass)

    old = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, OLD_ID)},
    )
    # A device registered before it had a name (new ones take the entry title).
    old = devices.async_update_device(old.id, name=None)
    duplicate = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, MAC)},
        name="Duplicate",
    )
    foreign = devices.async_get_or_create(
        config_entry_id=other.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, MAC)},
        name="Other integration",
    )
    sensor = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{OLD_ID}-inside_temperature",
        config_entry=entry,
        device_id=old.id,
    )
    entities.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{MAC}-inside_temperature_dup",
        config_entry=entry,
        device_id=duplicate.id,
    )

    await load_init_module().async_migrate_unique_id(
        hass, entry, SimpleNamespace(mac=MAC, values={"name": "Salon"})
    )

    assert devices.async_get(duplicate.id) is None
    assert devices.async_get(foreign.id) is not None
    migrated = devices.async_get(old.id)
    assert (dr.CONNECTION_NETWORK_MAC, MAC) in migrated.connections
    assert migrated.name == "Salon"
    assert entities.async_get(sensor.entity_id).unique_id == f"{MAC}-inside_temperature"
    assert entry.unique_id == MAC
