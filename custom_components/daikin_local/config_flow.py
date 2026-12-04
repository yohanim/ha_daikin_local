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
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pydaikin.daikin_base import Appliance
from pydaikin.daikin_brp069 import DaikinBRP069
from pydaikin.discovery import Discovery
from pydaikin.exceptions import DaikinException
from pydaikin.factory import DaikinFactory

from .compat import DaikinUnsupportedError, is_unsupported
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
    DOMAIN,
    KEY_IS_BRP069,
    KEY_MAC,
    KEY_SUPPORTS_ENERGY,
    TIMEOUT_SEC,
)

_LOGGER = logging.getLogger(__name__)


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

    async def _create_entry(
        self,
        host: str,
        mac: str,
        connection_timeout: int = TIMEOUT_SEC,
        poll_interval_sec: int = TIMEOUT_SEC,
        *,
        is_brp069: bool = False,
        supports_energy: bool = False,
    ) -> ConfigFlowResult:
        """Register new entry."""
        if not self.unique_id:
            await self.async_set_unique_id(mac)
        self._abort_if_unique_id_configured()

        return self.async_create_entry(
            title=host,
            data={
                CONF_HOST: host,
                KEY_MAC: mac,
                CONF_CONNECTION_TIMEOUT: connection_timeout,
                CONF_POLL_INTERVAL_SEC: poll_interval_sec,
                KEY_IS_BRP069: is_brp069,
                KEY_SUPPORTS_ENERGY: supports_energy,
            },
        )

    async def _create_device(
        self,
        host: str,
        connection_timeout: int = TIMEOUT_SEC,
        poll_interval_sec: int = TIMEOUT_SEC,
    ) -> ConfigFlowResult:
        """Create device."""
        try:
            async with asyncio.timeout(connection_timeout):
                device: Appliance = await DaikinFactory(
                    host,
                    async_get_clientsession(self.hass),
                )
        except (TimeoutError, ClientError):
            self.host = None
            return self.async_show_form(
                step_id="user",
                data_schema=self.schema,
                errors={"base": "cannot_connect"},
            )
        except DaikinUnsupportedError as daikin_exp:
            _LOGGER.warning(
                "[config] Daikin adapter at %s has no local API: %s", host, daikin_exp
            )
            return self.async_show_form(
                step_id="user",
                data_schema=self.schema,
                errors={"base": "not_supported"},
            )
        except DaikinException as daikin_exp:
            _LOGGER.error(
                "[config] Daikin API error while creating device for host=%s "
                "(connection_timeout=%ss): %s",
                host,
                connection_timeout,
                daikin_exp,
            )
            return self.async_show_form(
                step_id="user",
                data_schema=self.schema,
                errors={"base": "unknown"},
            )
        except Exception:
            _LOGGER.exception(
                "[config] Unexpected error creating device for host=%s "
                "(connection_timeout=%ss)",
                host,
                connection_timeout,
            )
            return self.async_show_form(
                step_id="user",
                data_schema=self.schema,
                errors={"base": "unknown"},
            )

        mac = device.mac
        return await self._create_entry(
            host,
            mac,
            connection_timeout=connection_timeout,
            poll_interval_sec=poll_interval_sec,
            is_brp069=isinstance(device, DaikinBRP069),
            supports_energy=bool(device.support_energy_consumption),
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """User initiated config flow."""
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=self.schema)
        return await self._create_device(
            user_input[CONF_HOST],
            connection_timeout=user_input.get(
                CONF_CONNECTION_TIMEOUT, TIMEOUT_SEC
            ),
            poll_interval_sec=user_input.get(CONF_POLL_INTERVAL_SEC, TIMEOUT_SEC),
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Prepare configuration for a discovered Daikin device."""
        _LOGGER.debug("Zeroconf user_input: %s", discovery_info)
        devices = Discovery().poll(ip=discovery_info.host)
        if not devices:
            _LOGGER.debug(
                (
                    "Could not find MAC-address for %s, make sure the required UDP"
                    " ports are open (see integration documentation)"
                ),
                discovery_info.host,
            )
            return self.async_abort(reason="cannot_connect")
        device = next(iter(devices))
        await self.async_set_unique_id(device[KEY_MAC])
        self._abort_if_unique_id_configured()
        if is_unsupported(device):
            # Onecta-generation adapter (protocol DGC, firmware < 2.8) answering
            # discovery without any local API: offering it would only fail.
            return self.async_abort(reason="not_supported")
        self.host = discovery_info.host
        return await self.async_step_user()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user change host, connection timeout, and update interval."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST]
            connection_timeout = user_input.get(
                CONF_CONNECTION_TIMEOUT, TIMEOUT_SEC
            )
            poll_interval_sec = user_input.get(CONF_POLL_INTERVAL_SEC, TIMEOUT_SEC)
            try:
                async with asyncio.timeout(connection_timeout):
                    device: Appliance = await DaikinFactory(
                        host,
                        async_get_clientsession(self.hass),
                    )
            except (TimeoutError, ClientError):
                errors["base"] = "cannot_connect"
            except DaikinUnsupportedError:
                errors["base"] = "not_supported"
            except DaikinException as daikin_exp:
                _LOGGER.error(
                    "[config] Daikin API error while reconfiguring device for host=%s "
                    "(connection_timeout=%ss): %s",
                    host,
                    connection_timeout,
                    daikin_exp,
                )
                errors["base"] = "unknown"
            except Exception:
                _LOGGER.exception(
                    "[config] Unexpected error reconfiguring device for host=%s "
                    "(connection_timeout=%ss)",
                    host,
                    connection_timeout,
                )
                errors["base"] = "unknown"
            else:
                if device.mac != entry.data[KEY_MAC]:
                    errors["base"] = "wrong_device"
                else:
                    return self.async_update_reload_and_abort(
                        entry,
                        data_updates={
                            CONF_HOST: host,
                            CONF_CONNECTION_TIMEOUT: connection_timeout,
                            CONF_POLL_INTERVAL_SEC: poll_interval_sec,
                            KEY_IS_BRP069: isinstance(device, DaikinBRP069),
                            KEY_SUPPORTS_ENERGY: bool(device.support_energy_consumption),
                        },
                    )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_HOST, default=entry.data[CONF_HOST]
                ): str,
                vol.Optional(
                    CONF_CONNECTION_TIMEOUT,
                    default=entry.data.get(CONF_CONNECTION_TIMEOUT, TIMEOUT_SEC),
                ): int,
                vol.Optional(
                    CONF_POLL_INTERVAL_SEC,
                    default=entry.data.get(CONF_POLL_INTERVAL_SEC, TIMEOUT_SEC),
                ): int,
            }
        )
        suggested = {
            CONF_HOST: entry.data[CONF_HOST],
            CONF_CONNECTION_TIMEOUT: entry.data.get(
                CONF_CONNECTION_TIMEOUT, TIMEOUT_SEC
            ),
            CONF_POLL_INTERVAL_SEC: entry.data.get(
                CONF_POLL_INTERVAL_SEC, TIMEOUT_SEC
            ),
        }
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


class OptionsFlowHandler(OptionsFlow):
    """Handle options flow."""

    async def _async_dashboard_switched(self) -> bool:
        """Whether the Energy dashboard uses this adapter's Daikin series."""
        from .external_statistics import async_energy_dashboard_uses_series

        runtime = getattr(self.config_entry, "runtime_data", None)
        device = getattr(runtime, "device", None)
        mac = getattr(device, "mac", None) or self.config_entry.unique_id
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
        if user_input is not None:
            # Merge so keys absent from user_input (including fields hidden by a
            # `visible` condition) keep their stored value instead of being wiped.
            merged = {**self.config_entry.options, **user_input}
            return self.async_create_entry(title="", data=merged)

        show_domain_polling = bool(
            self.config_entry.data.get(KEY_IS_BRP069)
            and self.config_entry.data.get(KEY_SUPPORTS_ENERGY)
        )
        suggested = {
            CONF_CONNECTION_TIMEOUT: self.config_entry.options.get(
                CONF_CONNECTION_TIMEOUT
            )
            or self.config_entry.data.get(CONF_CONNECTION_TIMEOUT, TIMEOUT_SEC),
            CONF_POLL_INTERVAL_SEC: self.config_entry.options.get(
                CONF_POLL_INTERVAL_SEC
            )
            or self.config_entry.data.get(CONF_POLL_INTERVAL_SEC, TIMEOUT_SEC),
            CONF_ENERGY_GROUP_ID: self.config_entry.options.get(CONF_ENERGY_GROUP_ID, ""),
            CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER: self.config_entry.options.get(
                CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER, False
            ),
            CONF_DAIKIN_HOURLY_STATISTICS: self.config_entry.options.get(
                CONF_DAIKIN_HOURLY_STATISTICS, True
            ),
            CONF_AUTO_HISTORY_SYNC: self.config_entry.options.get(
                CONF_AUTO_HISTORY_SYNC, False
            ),
            CONF_INSERT_MISSING: self.config_entry.options.get(
                CONF_INSERT_MISSING, False
            ),
            CONF_HISTORY_SKIP_EXTRA_HOURS: self.config_entry.options.get(
                CONF_HISTORY_SKIP_EXTRA_HOURS, 1
            ),
            CONF_HISTORY_HOURS_TO_CORRECT: self.config_entry.options.get(
                CONF_HISTORY_HOURS_TO_CORRECT, 3
            ),
            CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES: self.config_entry.options.get(
                CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES, 0
            ),
        }

        schema_dict: dict = {
            vol.Optional(CONF_CONNECTION_TIMEOUT, default=TIMEOUT_SEC): int,
            vol.Optional(CONF_POLL_INTERVAL_SEC, default=TIMEOUT_SEC): int,
            vol.Optional(CONF_ENERGY_GROUP_ID, default=""): str,
            # Only meaningful once the entry belongs to an energy group.
            data_entry_flow.Optional(
                CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER,
                default=False,
                visible={"field": CONF_ENERGY_GROUP_ID, "operator": "exists"},
            ): cv.boolean,
        }
        if show_domain_polling:
            suggested.update(
                {
                    CONF_POLL_INTERVAL_STATE_SEC: self.config_entry.options.get(
                        CONF_POLL_INTERVAL_STATE_SEC, 900
                    ),
                    CONF_POLL_INTERVAL_ENERGY_SEC: self.config_entry.options.get(
                        CONF_POLL_INTERVAL_ENERGY_SEC, 90
                    ),
                }
            )
            schema_dict.update(
                {
                    vol.Optional(
                        CONF_POLL_INTERVAL_STATE_SEC,
                        default=900,
                    ): selector.NumberSelector(
                        {
                            "min": 30,
                            "max": 3600,
                            "step": 30,
                            "mode": "box",
                            "unit_of_measurement": "s",
                        }
                    ),
                    vol.Optional(
                        CONF_POLL_INTERVAL_ENERGY_SEC,
                        default=90,
                    ): selector.NumberSelector(
                        {
                            "min": 30,
                            "max": 3600,
                            "step": 30,
                            "mode": "box",
                            "unit_of_measurement": "s",
                        }
                    ),
                }
            )

        schema_dict.update(
            {
                vol.Optional(
                    CONF_DAIKIN_HOURLY_STATISTICS, default=True
                ): cv.boolean,
                vol.Optional(CONF_AUTO_HISTORY_SYNC, default=False): cv.boolean,
                vol.Optional(CONF_INSERT_MISSING, default=False): cv.boolean,
                vol.Optional(
                    CONF_HISTORY_SKIP_EXTRA_HOURS,
                    default=1,
                ): selector.NumberSelector(
                    {
                        "min": 0,
                        "max": 12,
                        "step": 1,
                        "mode": "slider",
                        "unit_of_measurement": "h",
                    }
                ),
                vol.Optional(
                    CONF_HISTORY_HOURS_TO_CORRECT,
                    default=3,
                ): selector.NumberSelector(
                    {
                        "min": 0,
                        "max": 24,
                        "step": 1,
                        "mode": "slider",
                        "unit_of_measurement": "h",
                    }
                ),
                # Auto history only: hidden while auto_history_sync is off. Hidden
                # fields are left out of user_input, so the merge on submit keeps the
                # previously stored value.
                data_entry_flow.Optional(
                    CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES,
                    default=0,
                    visible={"field": CONF_AUTO_HISTORY_SYNC, "value": True},
                ): selector.NumberSelector(
                    {
                        "min": 0,
                        "max": 59,
                        "step": 1,
                        "mode": "box",
                        "unit_of_measurement": "min",
                    }
                ),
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
                vol.Schema(schema_dict),
                suggested,
            ),
        )

