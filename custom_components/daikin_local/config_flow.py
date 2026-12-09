"""Config flow for the Daikin platform."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol
from aiohttp import ClientError
from homeassistant import data_entry_flow
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    callback,
)
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pydaikin.daikin_base import Appliance
from pydaikin.daikin_brp069 import DaikinBRP069
from pydaikin.discovery import Discovery, is_unsupported
from pydaikin.exceptions import DaikinException, DaikinUnsupportedError
from pydaikin.factory import DaikinFactory

from .const import (
    CONF_AUTO_HISTORY_SYNC,
    CONF_CONNECTION_TIMEOUT,
    CONF_DAIKIN_HOURLY_STATISTICS,
    CONF_ENERGY_GROUP_ID,
    CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER,
    CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES,
    CONF_HISTORY_HOURS_TO_CORRECT,
    CONF_HISTORY_SKIP_EXTRA_HOURS,
    CONF_INSERT_MISSING,
    CONF_POLL_INTERVAL_ENERGY_SEC,
    CONF_POLL_INTERVAL_SEC,
    CONF_POLL_INTERVAL_STATE_SEC,
    CONFIG_ENTRY_VERSION,
    DEFAULT_POLL_INTERVAL_ENERGY_SEC,
    DEFAULT_POLL_INTERVAL_STATE_SEC,
    DOMAIN,
    KEY_IS_BRP069,
    KEY_MAC,
    KEY_SUPPORTS_ENERGY,
    TIMEOUT_SEC,
)
from .pure import connection_timeout_sec, coordinator_poll_interval_sec

_LOGGER = logging.getLogger(__name__)


async def _async_connect(
    hass: HomeAssistant, host: str, connection_timeout: int
) -> tuple[Appliance | None, str | None]:
    """The adapter at ``host``, or None and the form error to show."""
    try:
        async with asyncio.timeout(connection_timeout):
            return await DaikinFactory(host, async_get_clientsession(hass)), None
    except (TimeoutError, ClientError):
        return None, "cannot_connect"
    except DaikinUnsupportedError as err:
        _LOGGER.warning("[config] Daikin adapter at %s has no local API: %s", host, err)
        return None, "not_supported"
    except DaikinException as err:
        _LOGGER.error(
            "[config] Daikin API error for host=%s (connection_timeout=%ss): %s",
            host,
            connection_timeout,
            err,
        )
    except Exception:
        _LOGGER.exception(
            "[config] Unexpected error for host=%s (connection_timeout=%ss)",
            host,
            connection_timeout,
        )
    return None, "unknown"


def _device_data(device: Appliance) -> dict[str, bool]:
    """Entry data flags describing the adapter (the options shown depend on them)."""
    return {
        KEY_IS_BRP069: isinstance(device, DaikinBRP069),
        KEY_SUPPORTS_ENERGY: bool(device.support_energy_consumption),
    }


class FlowHandler(ConfigFlow, domain=DOMAIN):
    """Handle a config flow."""

    VERSION = CONFIG_ENTRY_VERSION

    def __init__(self) -> None:
        """Initialize the Daikin config flow."""
        self.host: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlowHandler:
        """Get the options flow for this handler."""
        return OptionsFlowHandler()

    @property
    def schema(self) -> vol.Schema:
        """Return current schema."""
        return vol.Schema(
            {
                vol.Required(CONF_HOST, default=self.host): str,
                vol.Optional(CONF_CONNECTION_TIMEOUT, default=TIMEOUT_SEC): int,
                vol.Optional(CONF_POLL_INTERVAL_SEC, default=TIMEOUT_SEC): int,
            }
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """User initiated config flow."""
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=self.schema)
        host = user_input[CONF_HOST]
        connection_timeout = user_input.get(CONF_CONNECTION_TIMEOUT, TIMEOUT_SEC)
        device, error = await _async_connect(self.hass, host, connection_timeout)
        if device is None:
            if error == "cannot_connect":
                self.host = None
            return self.async_show_form(
                step_id="user", data_schema=self.schema, errors={"base": error}
            )
        if not self.unique_id:
            await self.async_set_unique_id(device.mac)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=host,
            data={
                CONF_HOST: host,
                KEY_MAC: device.mac,
                CONF_CONNECTION_TIMEOUT: connection_timeout,
                CONF_POLL_INTERVAL_SEC: user_input.get(
                    CONF_POLL_INTERVAL_SEC, TIMEOUT_SEC
                ),
                **_device_data(device),
            },
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Prepare configuration for a discovered Daikin device."""
        _LOGGER.debug("Zeroconf user_input: %s", discovery_info)
        host = discovery_info.host
        # Blocking UDP exchange (waits for the answers): off the event loop.
        devices = await self.hass.async_add_executor_job(
            lambda: Discovery().poll(ip=host)
        )
        if not devices:
            _LOGGER.debug(
                "Could not find MAC-address for %s, make sure the required UDP"
                " ports are open (see integration documentation)",
                host,
            )
            return self.async_abort(reason="cannot_connect")
        device = next(iter(devices))
        await self.async_set_unique_id(device[KEY_MAC])
        self._abort_if_unique_id_configured()
        if is_unsupported(device):
            # Onecta-generation adapter (protocol DGC, firmware < 2.8) answering
            # discovery without any local API: offering it would only fail.
            return self.async_abort(reason="not_supported")
        self.host = host
        return await self.async_step_user()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user change host, connection timeout, and update interval."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST]
            connection_timeout = user_input.get(CONF_CONNECTION_TIMEOUT, TIMEOUT_SEC)
            device, error = await _async_connect(self.hass, host, connection_timeout)
            if device is None:
                errors["base"] = error or "unknown"
            elif device.mac != entry.data[KEY_MAC]:
                errors["base"] = "wrong_device"
            else:
                updates = {
                    CONF_HOST: host,
                    CONF_CONNECTION_TIMEOUT: connection_timeout,
                    CONF_POLL_INTERVAL_SEC: user_input.get(
                        CONF_POLL_INTERVAL_SEC, TIMEOUT_SEC
                    ),
                    **_device_data(device),
                }
                if entry.update_listeners:
                    # Loaded: the entry's update listener reloads it when its
                    # data changes.
                    return self.async_update_and_abort(entry, data_updates=updates)
                # Not loaded (e.g. retrying on the old address): reload now.
                return self.async_update_reload_and_abort(entry, data_updates=updates)

        suggested = {
            CONF_HOST: entry.data[CONF_HOST],
            CONF_CONNECTION_TIMEOUT: entry.data.get(
                CONF_CONNECTION_TIMEOUT, TIMEOUT_SEC
            ),
            CONF_POLL_INTERVAL_SEC: entry.data.get(CONF_POLL_INTERVAL_SEC, TIMEOUT_SEC),
        }
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=suggested[CONF_HOST]): str,
                vol.Optional(
                    CONF_CONNECTION_TIMEOUT, default=suggested[CONF_CONNECTION_TIMEOUT]
                ): int,
                vol.Optional(
                    CONF_POLL_INTERVAL_SEC, default=suggested[CONF_POLL_INTERVAL_SEC]
                ): int,
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )


# Options of the sensors' history correction, hidden once the Energy
# dashboard uses this adapter's Daikin hourly statistics.
_SENSOR_HISTORY_OPTIONS = frozenset(
    {
        CONF_AUTO_HISTORY_SYNC,
        CONF_INSERT_MISSING,
        CONF_HISTORY_SKIP_EXTRA_HOURS,
        CONF_HISTORY_HOURS_TO_CORRECT,
        CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES,
    }
)

# Defaults of the options stored as they are (form defaults and values shown).
_OPTION_DEFAULTS: dict[str, Any] = {
    CONF_ENERGY_GROUP_ID: "",
    CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER: False,
    CONF_POLL_INTERVAL_STATE_SEC: DEFAULT_POLL_INTERVAL_STATE_SEC,
    CONF_POLL_INTERVAL_ENERGY_SEC: DEFAULT_POLL_INTERVAL_ENERGY_SEC,
    CONF_DAIKIN_HOURLY_STATISTICS: True,
    CONF_AUTO_HISTORY_SYNC: False,
    CONF_INSERT_MISSING: False,
    CONF_HISTORY_SKIP_EXTRA_HOURS: 1,
    CONF_HISTORY_HOURS_TO_CORRECT: 3,
    CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES: 0,
}


def _number(
    minimum: int, maximum: int, step: int, unit: str, mode: str = "box"
) -> selector.NumberSelector:
    return selector.NumberSelector(
        {
            "min": minimum,
            "max": maximum,
            "step": step,
            "mode": mode,
            "unit_of_measurement": unit,
        }
    )


def _optional(key: str, **kwargs: Any) -> vol.Optional:
    return data_entry_flow.Optional(key, default=_OPTION_DEFAULTS[key], **kwargs)


class OptionsFlowHandler(OptionsFlow):
    """Handle options flow."""

    async def _async_dashboard_switched(self) -> bool:
        """Whether the Energy dashboard uses this adapter's Daikin series."""
        from .external_statistics import async_energy_dashboard_uses_series, entry_mac

        mac = entry_mac(self.config_entry)
        if not mac:
            return False
        try:
            return await async_energy_dashboard_uses_series(self.hass, mac)
        except Exception:
            # Never block the options form: show every option when in doubt.
            _LOGGER.debug("Could not read the Energy dashboard settings", exc_info=True)
            return False

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        entry = self.config_entry
        if user_input is not None:
            # Merge so keys absent from user_input (including fields hidden by a
            # `visible` condition) keep their stored value instead of being wiped.
            return self.async_create_entry(
                title="", data={**entry.options, **user_input}
            )

        suggested = {
            key: entry.options.get(key, default)
            for key, default in _OPTION_DEFAULTS.items()
        }
        suggested[CONF_CONNECTION_TIMEOUT] = connection_timeout_sec(
            entry.data, entry.options
        )
        suggested[CONF_POLL_INTERVAL_SEC] = coordinator_poll_interval_sec(
            entry.data, entry.options
        )

        schema_dict: dict = {
            vol.Optional(CONF_CONNECTION_TIMEOUT, default=TIMEOUT_SEC): int,
            vol.Optional(CONF_POLL_INTERVAL_SEC, default=TIMEOUT_SEC): int,
            _optional(CONF_ENERGY_GROUP_ID): str,
            # Only meaningful once the entry belongs to an energy group.
            _optional(
                CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER,
                visible={"field": CONF_ENERGY_GROUP_ID, "operator": "exists"},
            ): cv.boolean,
        }
        if entry.data.get(KEY_IS_BRP069) and entry.data.get(KEY_SUPPORTS_ENERGY):
            schema_dict[_optional(CONF_POLL_INTERVAL_STATE_SEC)] = _number(
                30, 3600, 30, "s"
            )
            schema_dict[_optional(CONF_POLL_INTERVAL_ENERGY_SEC)] = _number(
                30, 3600, 30, "s"
            )
        schema_dict.update(
            {
                _optional(CONF_DAIKIN_HOURLY_STATISTICS): cv.boolean,
                _optional(CONF_AUTO_HISTORY_SYNC): cv.boolean,
                _optional(CONF_INSERT_MISSING): cv.boolean,
                _optional(CONF_HISTORY_SKIP_EXTRA_HOURS): _number(
                    0, 12, 1, "h", "slider"
                ),
                _optional(CONF_HISTORY_HOURS_TO_CORRECT): _number(
                    0, 24, 1, "h", "slider"
                ),
                # Auto history only: hidden while auto_history_sync is off. Hidden
                # fields are left out of user_input, so the merge on submit keeps
                # the previously stored value.
                _optional(
                    CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES,
                    visible={"field": CONF_AUTO_HISTORY_SYNC, "value": True},
                ): _number(0, 59, 1, "min"),
            }
        )

        if await self._async_dashboard_switched():
            # Left out of user_input, so the merge on submit keeps their values.
            schema_dict = {
                key: value
                for key, value in schema_dict.items()
                if key.schema not in _SENSOR_HISTORY_OPTIONS
            }

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(schema_dict), suggested
            ),
        )
