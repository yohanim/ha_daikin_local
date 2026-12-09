"""Config entry diagnostics against Home Assistant."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant")

from datetime import timedelta
from types import SimpleNamespace

from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.daikin_local import diagnostics
from custom_components.daikin_local.const import DOMAIN

pytestmark = pytest.mark.requires_ha

MANIFEST = (
    Path(__file__).parents[1] / "custom_components" / "daikin_local" / "manifest.json"
)


@pytest.mark.asyncio
async def test_entry_diagnostics_redact_and_report_version(
    hass, enable_custom_integrations
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.0.2.10", "mac": "70:66:55:73:26:9a", "is_brp069": True},
        options={"energy_group_id": "pac", "auto_history_sync": True},
    )
    entry.add_to_hass(hass)

    data = await diagnostics.async_get_config_entry_diagnostics(hass, entry)

    version = json.loads(MANIFEST.read_text(encoding="utf-8"))["version"]
    assert data["integration_version"] == version
    assert data["data"] == {
        "host": "**REDACTED**",
        "mac": "**REDACTED**",
        "is_brp069": True,
    }
    assert data["options"] == {
        "energy_group_id": "**REDACTED**",
        "auto_history_sync": True,
    }
    assert data["flags"] == {"is_brp069": True, "supports_energy": None}
    assert data["coordinator"] is None  # not loaded


@pytest.mark.asyncio
async def test_device_diagnostics_check_the_runtime_mac(
    hass, enable_custom_integrations
) -> None:
    mac = "70:66:55:73:26:9a"
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "192.0.2.10", "mac": mac})
    entry.add_to_hass(hass)
    other = MockConfigEntry(domain=DOMAIN, data={"host": "192.0.2.11"})
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, mac)},
        name="Salon",
    )
    entry.runtime_data = SimpleNamespace(
        device=SimpleNamespace(mac=mac.upper(), values={"model": "x", "ver": "3_3_9"}),
        update_interval=timedelta(seconds=30),
        last_update_success=True,
        daily_polling_error_count=0,
    )

    data = await diagnostics.async_get_device_diagnostics(hass, entry, device)

    assert data["device_registry"]["name"] == "Salon"
    assert data["device_registry"]["matches_runtime_mac"] is True
    assert data["coordinator"]["update_interval_seconds"] == 30
    assert data["coordinator"]["device_api"] == {"model": "x", "firmware_ver": "3_3_9"}
    assert "error" in await diagnostics.async_get_device_diagnostics(
        hass, other, device
    )
