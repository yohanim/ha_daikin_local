"""Services for Daikin integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .const import (
    ATTR_TOTAL_ENERGY_TODAY,
    CONF_HISTORY_HOURS_TO_CORRECT,
    CONF_HISTORY_SKIP_EXTRA_HOURS,
    CONF_INSERT_MISSING,
    DOMAIN,
)
from .entity import async_execute_daikin_command
from .external_statistics import (
    async_switch_energy_dashboard,
    loaded_entries,
    sensor_enabled,
)
from .pure import (
    ATTR_ENTITY_ID,
    build_service_schema,
    energy_group,
    group_has_master,
    is_group_master,
)

_LOGGER = logging.getLogger(__name__)

SERVICE_SYNC_HISTORY = "sync_history"
SERVICE_SYNC_TOTAL_HISTORY = "sync_total_history"
SERVICE_SCHEMA = build_service_schema(cv.boolean)

SERVICE_SET_DEMAND_CONTROL = "set_demand_control"
ATTR_EN_DEMAND = "en_demand"
ATTR_MAX_POW = "max_pow"
ATTR_MODE = "mode"
SET_DEMAND_CONTROL_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTITY_ID): vol.Coerce(str),
        vol.Optional(ATTR_EN_DEMAND): cv.boolean,
        vol.Optional(ATTR_MAX_POW): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
        vol.Optional(ATTR_MODE): vol.All(vol.Coerce(int), vol.Range(min=0, max=2)),
    }
)

SERVICE_SWITCH_ENERGY_DASHBOARD = "switch_energy_dashboard"
ATTR_REVERT = "revert"
ATTR_DRY_RUN = "dry_run"
SWITCH_ENERGY_DASHBOARD_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_REVERT, default=False): cv.boolean,
        vol.Optional(ATTR_DRY_RUN, default=False): cv.boolean,
    }
)

SERVICE_SET_BRP084_OPTIONS = "set_brp084_options"
ATTR_VERTICAL_VANE = "vertical_vane"
ATTR_DRY_COMFORT_OFFSET = "dry_comfort_offset"


def _half_degrees(value: float) -> float:
    """A multiple of 0.5 (pydaikin silently skips any other offset)."""
    if value * 2 != round(value * 2):
        raise vol.Invalid("must be a multiple of 0.5")
    return value


SET_BRP084_OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTITY_ID): vol.Coerce(str),
        vol.Optional(ATTR_VERTICAL_VANE): vol.In(["off", "down", "swing"]),
        # The unit's range (services.yaml); pydaikin skips any other value.
        vol.Optional(ATTR_DRY_COMFORT_OFFSET): vol.All(
            vol.Coerce(float), vol.Range(min=-3.0, max=0.0), _half_degrees
        ),
    }
)


def _entries_for_entity_target(
    hass: HomeAssistant, target_entity_id: str | None
) -> list[ConfigEntry]:
    """Entries to run a service on.

    Without ``entity_id``: all loaded entries. With ``entity_id``: only the
    config entry that owns that entity. The same ``target_entity_id`` is still
    passed into ``async_sync_history`` / ``async_sync_total_history`` so the
    coordinator can limit which sensor entity IDs are corrected inside that entry.
    """
    if not target_entity_id:
        return loaded_entries(hass)
    ent_reg = er.async_get(hass)
    reg = ent_reg.async_get(target_entity_id)
    if reg is None:
        _LOGGER.warning(
            "[service] Unknown %s %s; skipping",
            ATTR_ENTITY_ID,
            target_entity_id,
        )
        return []
    if not reg.config_entry_id:
        _LOGGER.warning(
            "[service] %s %s is not tied to a config entry; skipping",
            ATTR_ENTITY_ID,
            target_entity_id,
        )
        return []
    entry = hass.config_entries.async_get_entry(reg.config_entry_id)
    if entry is None or entry.domain != DOMAIN:
        _LOGGER.warning(
            "[service] %s %s is not owned by %s; skipping",
            ATTR_ENTITY_ID,
            target_entity_id,
            DOMAIN,
        )
        return []
    if not getattr(entry, "runtime_data", None):
        _LOGGER.warning(
            "[service] Config entry for %s is not loaded; skipping",
            target_entity_id,
        )
        return []
    return [entry]


def _history_sync_kwargs(call: ServiceCall) -> dict[str, Any]:
    """Arguments of a history sync service for the coordinator.

    (``days_ago`` is still accepted for older automations but has no effect:
    the hours corrected come from the hour window.)
    """
    return {
        "target_entity_id": call.data.get(ATTR_ENTITY_ID),
        "insert_missing": call.data.get(CONF_INSERT_MISSING),
        "history_skip_extra_hours": call.data.get(CONF_HISTORY_SKIP_EXTRA_HOURS),
        "history_hours_to_correct": call.data.get(CONF_HISTORY_HOURS_TO_CORRECT),
    }


def _runs_total_history(
    hass: HomeAssistant, entries: list[ConfigEntry], entry: ConfigEntry
) -> bool:
    """Whether a total history sync of every adapter corrects this one.

    In an energy group with a master, only the master does (they all report
    the same total); otherwise every adapter whose total sensor is enabled.
    """
    group = energy_group(entry)
    if group and group_has_master(entries, group):
        return is_group_master(entry)
    return sensor_enabled(hass, entry.runtime_data.device.mac, ATTR_TOTAL_ENERGY_TODAY)


async def async_setup_services(hass: HomeAssistant) -> None:
    """Set up services for the Daikin integration."""

    async def async_sync_history(call: ServiceCall) -> None:
        """Sync history for all or specific Daikin devices."""
        kwargs = _history_sync_kwargs(call)
        for entry in _entries_for_entity_target(hass, kwargs["target_entity_id"]):
            await entry.runtime_data.async_sync_history(**kwargs)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SYNC_HISTORY,
        async_sync_history,
        schema=SERVICE_SCHEMA,
    )

    async def async_sync_total_history(call: ServiceCall) -> None:
        """Sync only the Daikin total/compressor energy history."""
        kwargs = _history_sync_kwargs(call)
        entries = _entries_for_entity_target(hass, kwargs["target_entity_id"])
        for entry in entries:
            # With an entity_id, that sensor's adapter only, whatever its group.
            if kwargs["target_entity_id"] or _runs_total_history(hass, entries, entry):
                await entry.runtime_data.async_sync_total_history(**kwargs)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SYNC_TOTAL_HISTORY,
        async_sync_total_history,
        schema=SERVICE_SCHEMA,
    )

    async def async_set_demand_control(call: ServiceCall) -> None:
        """Set demand control (max power limit) on one or all Daikin devices."""
        target_entity_id = call.data.get(ATTR_ENTITY_ID)
        en_demand = call.data.get(ATTR_EN_DEMAND)
        max_pow = call.data.get(ATTR_MAX_POW)
        mode = call.data.get(ATTR_MODE)

        for entry in _entries_for_entity_target(hass, target_entity_id):
            coordinator = entry.runtime_data
            if not coordinator.device.support_demand_control:
                _LOGGER.warning(
                    "[service] %s does not support demand control; skipping",
                    entry.title,
                )
                continue
            await async_execute_daikin_command(
                coordinator,
                lambda coordinator=coordinator: coordinator.device.set_demand_control(
                    en_demand=None
                    if en_demand is None
                    else ("on" if en_demand else "off"),
                    max_pow=max_pow,
                    mode=mode,
                ),
            )
            await coordinator.async_refresh()

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_DEMAND_CONTROL,
        async_set_demand_control,
        schema=SET_DEMAND_CONTROL_SCHEMA,
    )

    async def async_switch_dashboard(call: ServiceCall) -> ServiceResponse:
        """Point the Energy dashboard at the Daikin hourly series (or back)."""
        result = await async_switch_energy_dashboard(
            hass, revert=call.data[ATTR_REVERT], dry_run=call.data[ATTR_DRY_RUN]
        )
        _LOGGER.info("[service] %s: %s", SERVICE_SWITCH_ENERGY_DASHBOARD, result)
        return result

    hass.services.async_register(
        DOMAIN,
        SERVICE_SWITCH_ENERGY_DASHBOARD,
        async_switch_dashboard,
        schema=SWITCH_ENERGY_DASHBOARD_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def _apply_brp084_options(
        device: Any,
        entry_title: str,
        *,
        vertical_vane: str | None,
        dry_comfort_offset: float | None,
    ) -> None:
        """Apply the requested BRP084 options to a single device (runs under its lock)."""
        if vertical_vane is not None:
            if hasattr(device, "set_vertical_vane"):
                await device.set_vertical_vane(vertical_vane)
            else:
                _LOGGER.warning(
                    "[service] %s does not support vertical vane control; skipping",
                    entry_title,
                )
        if dry_comfort_offset is not None:
            if getattr(device, "support_dry_comfort_offset", False):
                await device.set_dry_comfort_offset(dry_comfort_offset)
            else:
                _LOGGER.warning(
                    "[service] %s does not support dry comfort offset; skipping",
                    entry_title,
                )

    async def async_set_brp084_options(call: ServiceCall) -> None:
        """Set BRP084-only vertical vane position and/or dry-mode comfort offset."""
        target_entity_id = call.data.get(ATTR_ENTITY_ID)
        vertical_vane = call.data.get(ATTR_VERTICAL_VANE)
        dry_comfort_offset = call.data.get(ATTR_DRY_COMFORT_OFFSET)

        for entry in _entries_for_entity_target(hass, target_entity_id):
            coordinator = entry.runtime_data
            device = coordinator.device

            await async_execute_daikin_command(
                coordinator,
                lambda device=device, title=entry.title: _apply_brp084_options(
                    device,
                    title,
                    vertical_vane=vertical_vane,
                    dry_comfort_offset=dry_comfort_offset,
                ),
            )
            await coordinator.async_refresh()

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_BRP084_OPTIONS,
        async_set_brp084_options,
        schema=SET_BRP084_OPTIONS_SCHEMA,
    )
