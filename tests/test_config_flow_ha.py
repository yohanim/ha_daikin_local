"""Config flow steps against the real Home Assistant flow manager."""

from __future__ import annotations

from ipaddress import ip_address
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant")

from homeassistant.const import CONF_HOST
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pydaikin.exceptions import DaikinException, DaikinUnsupportedError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.daikin_local import config_flow
from custom_components.daikin_local.const import DOMAIN, KEY_MAC

pytestmark = pytest.mark.requires_ha

MAC = "70:66:55:73:26:9a"


def _entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        data={CONF_HOST: "192.0.2.10", KEY_MAC: MAC},
        title="192.0.2.10",
    )
    entry.add_to_hass(hass)
    return entry


async def _reconfigure(hass, entry, new_host: str):
    device = SimpleNamespace(mac=MAC, support_energy_consumption=False)
    with patch.object(config_flow, "DaikinFactory", AsyncMock(return_value=device)):
        result = await entry.start_reconfigure_flow(hass)
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: new_host}
        )


async def _add(hass, factory: AsyncMock):
    with patch.object(config_flow, "DaikinFactory", factory):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert result["type"] == "form"
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.30"}
        )


@pytest.mark.asyncio
async def test_user_flow_creates_the_entry(hass, enable_custom_integrations) -> None:
    device = SimpleNamespace(mac=MAC, support_energy_consumption=True)
    with patch(
        "custom_components.daikin_local.async_setup_entry",
        AsyncMock(return_value=True),
    ):
        result = await _add(hass, AsyncMock(return_value=device))
        await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert result["title"] == "192.0.2.30"
    assert result["data"] == {
        CONF_HOST: "192.0.2.30",
        KEY_MAC: MAC,
        "connection_timeout": 30,
        "poll_interval_sec": 30,
        "is_brp069": False,
        "supports_energy": True,
    }
    assert result["result"].unique_id == MAC


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError(), "cannot_connect"),
        (DaikinUnsupportedError("no local API"), "not_supported"),
        (DaikinException("bad answer"), "unknown"),
    ],
)
async def test_user_flow_shows_connection_errors(
    hass, enable_custom_integrations, error: Exception, expected: str
) -> None:
    result = await _add(hass, AsyncMock(side_effect=error))

    assert result["type"] == "form"
    assert result["errors"] == {"base": expected}


@pytest.mark.asyncio
async def test_reconfigure_loaded_entry_lets_its_update_listener_reload(
    hass, enable_custom_integrations
) -> None:
    """No explicit reload (deprecated with an update listener): the listener does it."""
    entry = _entry(hass)
    listener = AsyncMock()
    entry.add_update_listener(listener)
    with patch.object(
        hass.config_entries, "async_schedule_reload"
    ) as schedule_reload:
        result = await _reconfigure(hass, entry, "192.0.2.20")
        await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.0.2.20"
    schedule_reload.assert_not_called()
    listener.assert_awaited_once()


@pytest.mark.asyncio
async def test_reconfigure_entry_not_loaded_reloads_it(
    hass, enable_custom_integrations
) -> None:
    """Retrying on the old address (no update listener): reload right away."""
    entry = _entry(hass)
    with patch.object(
        hass.config_entries, "async_schedule_reload"
    ) as schedule_reload:
        result = await _reconfigure(hass, entry, "192.0.2.20")

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.0.2.20"
    schedule_reload.assert_called_once_with(entry.entry_id)


async def _discover(hass, devices: list[dict]):
    info = ZeroconfServiceInfo(
        ip_address=ip_address("192.0.2.40"),
        ip_addresses=[ip_address("192.0.2.40")],
        hostname="daikin.local.",
        name="daikin._dkapi._tcp.local.",
        port=None,
        properties={},
        type="_dkapi._tcp.local.",
    )
    discovery = SimpleNamespace(poll=lambda **kwargs: devices)
    with patch.object(config_flow, "Discovery", return_value=discovery):
        return await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "zeroconf"}, data=info
        )


@pytest.mark.asyncio
async def test_zeroconf_offers_the_discovered_adapter(
    hass, enable_custom_integrations
) -> None:
    result = await _discover(hass, [{"mac": MAC, "ver": "3_3_9"}])

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    host = next(k for k in result["data_schema"].schema if k == CONF_HOST)
    assert host.default() == "192.0.2.40"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("devices", "reason"),
    [
        ([], "cannot_connect"),
        ([{"mac": MAC, "protocol": "DGC", "ver": "2_6_3"}], "not_supported"),
    ],
)
async def test_zeroconf_aborts(
    hass, enable_custom_integrations, devices: list[dict], reason: str
) -> None:
    result = await _discover(hass, devices)

    assert result["type"] == "abort"
    assert result["reason"] == reason


@pytest.mark.asyncio
async def test_zeroconf_aborts_for_a_configured_adapter(
    hass, enable_custom_integrations
) -> None:
    _entry(hass)

    result = await _discover(hass, [{"mac": MAC, "ver": "3_3_9"}])

    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"
