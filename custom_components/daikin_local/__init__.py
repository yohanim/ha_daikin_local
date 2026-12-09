"""Platform for the Daikin AC."""

from __future__ import annotations

import asyncio
import logging

import homeassistant.helpers.config_validation as cv
from aiohttp import ClientConnectionError
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC
from homeassistant.helpers.typing import ConfigType
from pydaikin.daikin_base import Appliance
from pydaikin.daikin_brp069 import DaikinBRP069
from pydaikin.exceptions import DaikinException, DaikinUnsupportedError
from pydaikin.factory import DaikinFactory

from .const import (
    CONF_CONNECTION_TIMEOUT,
    CONF_HISTORY_SKIP_EXTRA_HOURS,
    CONF_POLL_INTERVAL_SEC,
    CONF_TIMEOUT,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    KEY_IS_BRP069,
    KEY_MAC,
    KEY_SUPPORTS_ENERGY,
    TIMEOUT_SEC,
)
from .coordinator import DaikinConfigEntry, DaikinCoordinator
from .issues import async_delete_unreachable_issue
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

# No YAML configuration — empty schema signals to hassfest that async_setup
# is used only for service registration, not for YAML config support.
CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up domain-level services (called once regardless of entry count)."""
    await async_setup_services(hass)
    return True


# v1.1.0 diagnostics used these keys; v1.1.1+ uses pydaikin_daily_poll_errors.
_LEGACY_DIAGNOSTIC_SENSOR_KEYS: tuple[tuple[str, str], ...] = (
    ("daily_pooling_error", "pydaikin_daily_poll_errors"),
)

# Removed sensor: pydaikin_daily_history_errors (and legacy daily_history_error key).
_OBSOLETE_HISTORY_ERROR_UNIQUE_ID_SUFFIXES: tuple[str, ...] = (
    "-pydaikin_daily_history_errors",
    "-daily_history_error",
)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

_OBSOLETE_CONFIG_KEYS = frozenset({"api_key", "password", "uuid"})
_LEGACY_OPTION_SKIP_HOURS = "history_skip_hours"

# Experimental Onecta cloud fan branch only; strip if present after downgrade to main.
_DEPRECATED_ONECTA_KEYS = frozenset(
    {
        "onecta_cloud_fan_enabled",
        "onecta_gateway_device_id",
        "onecta_climate_embedded_id",
        "onecta_oauth_credential",
        "onecta_client_id",
        "onecta_client_secret",
        "onecta_refresh_token",
        "onecta_start_oauth",
    }
)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Migrate config entries up to ``CONFIG_ENTRY_VERSION``.

    Steps run in sequence within one call (each ``async_update_entry`` bumps
    ``entry.version``): Home Assistant calls this once per setup, so returning
    after the first step left older entries half-migrated until later restarts.
    """
    # v1 -> v2: drop legacy credential keys from entry.data
    if entry.version == 1:
        new_data = {
            k: v for k, v in entry.data.items() if k not in _OBSOLETE_CONFIG_KEYS
        }
        hass.config_entries.async_update_entry(entry, data=new_data, version=2)

    # v2 -> v3: rename history window option to "extra hours" semantics
    if entry.version == 2:
        options = dict(entry.options)
        if (
            _LEGACY_OPTION_SKIP_HOURS in options
            and CONF_HISTORY_SKIP_EXTRA_HOURS not in options
        ):
            try:
                legacy_total = int(options.get(_LEGACY_OPTION_SKIP_HOURS) or 2)
            except (TypeError, ValueError):
                legacy_total = 2
            # legacy_total included the current hour; new option counts only extra.
            extra = max(0, legacy_total - 1)
            options.pop(_LEGACY_OPTION_SKIP_HOURS, None)
            options[CONF_HISTORY_SKIP_EXTRA_HOURS] = extra

        hass.config_entries.async_update_entry(entry, options=options, version=3)

    # v3 -> v4: remove obsolete history_sync_minutes_after_hour (auto history uses polling only)
    if entry.version == 3:
        options = dict(entry.options)
        options.pop("history_sync_minutes_after_hour", None)
        hass.config_entries.async_update_entry(entry, options=options, version=4)

    # v4 -> v5: split legacy `timeout` into connection vs coordinator refresh interval
    if entry.version == 4:
        data = dict(entry.data)
        options = dict(entry.options)
        try:
            legacy = int(
                options.get(CONF_TIMEOUT) or data.get(CONF_TIMEOUT) or TIMEOUT_SEC
            )
        except (TypeError, ValueError):
            legacy = TIMEOUT_SEC
        options.pop(CONF_TIMEOUT, None)
        data.pop(CONF_TIMEOUT, None)
        data[CONF_CONNECTION_TIMEOUT] = legacy
        data[CONF_POLL_INTERVAL_SEC] = legacy
        hass.config_entries.async_update_entry(
            entry,
            data=data,
            options=options,
            version=5,
        )

    # v5 -> v6: remove experimental Onecta cloud fan keys (not supported on main)
    if entry.version == 5:
        data = {
            k: v
            for k, v in entry.data.items()
            if k not in _DEPRECATED_ONECTA_KEYS
        }
        options = {
            k: v
            for k, v in entry.options.items()
            if k not in _DEPRECATED_ONECTA_KEYS
        }
        hass.config_entries.async_update_entry(
            entry,
            data=data,
            options=options,
            version=6,
        )

    if entry.version != CONFIG_ENTRY_VERSION:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="migration_unknown_version",
            translation_placeholders={"version": str(entry.version)},
        )


async def async_setup_entry(hass: HomeAssistant, entry: DaikinConfigEntry) -> None:
    """Establish connection with Daikin."""
    conf = entry.data
    # For backwards compat, set unique ID
    if entry.unique_id is None or ".local" in entry.unique_id:
        hass.config_entries.async_update_entry(entry, unique_id=conf[KEY_MAC])

    session = async_get_clientsession(hass)
    host = conf[CONF_HOST]
    # HTTP request timeout: options override data (same as coordinator).
    connection_timeout = (
        entry.options.get(CONF_CONNECTION_TIMEOUT)
        or conf.get(CONF_CONNECTION_TIMEOUT)
        or TIMEOUT_SEC
    )
    try:
        async with asyncio.timeout(connection_timeout):
            device: Appliance = await DaikinFactory(host, session)
        _LOGGER.debug("Connection to %s successful", host)
    except TimeoutError as err:
        _LOGGER.debug(
            "Connection to %s timed out in %s seconds", host, connection_timeout
        )
        raise ConfigEntryNotReady from err
    except ClientConnectionError as err:
        _LOGGER.debug("ClientConnectionError to %s", host)
        raise ConfigEntryNotReady from err
    except DaikinUnsupportedError as err:
        # Retrying cannot help: the adapter has no local API.
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="not_supported",
            translation_placeholders={"host": host, "error": str(err)},
        ) from err
    except DaikinException as err:
        _LOGGER.debug("Daikin API error setting up %s: %s", host, err)
        raise ConfigEntryNotReady from err

    # Populate entry flags so OptionsFlow can show relevant fields without requiring reconfigure.
    is_brp069 = isinstance(device, DaikinBRP069)
    supports_energy = bool(getattr(device, "support_energy_consumption", False))
    if (
        conf.get(KEY_IS_BRP069) != is_brp069
        or conf.get(KEY_SUPPORTS_ENERGY) != supports_energy
    ):
        hass.config_entries.async_update_entry(
            entry,
            data={
                **conf,
                KEY_IS_BRP069: is_brp069,
                KEY_SUPPORTS_ENERGY: supports_energy,
            },
        )
        conf = entry.data

    coordinator = DaikinCoordinator(hass, entry, device)

    await coordinator.async_load_error_stats()
    await coordinator.async_config_entry_first_refresh()

    await async_migrate_unique_id(hass, entry, device)
    _migrate_legacy_diagnostic_sensor_unique_ids(hass, device)
    _remove_obsolete_history_error_sensor_entities(hass, entry.entry_id)

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(update_listener))


async def update_listener(hass: HomeAssistant, entry: DaikinConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: DaikinConfigEntry) -> None:
    """Unload a config entry."""
    # The issue is tied to the entry (deleted when it is removed), but a reload
    # starts a fresh coordinator that would never clear it: drop it here, the
    # new coordinator raises it again if the unit is still unreachable.
    async_delete_unreachable_issue(hass, entry.entry_id)
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


@callback
def _migrate_legacy_diagnostic_sensor_unique_ids(
    hass: HomeAssistant, device: Appliance
) -> None:
    """Merge duplicate diagnostic sensors after renaming sensor keys (1.1.0 -> 1.1.1+).

    Old unique_id: <mac>-daily_pooling_error
    New unique_id: <mac>-pydaikin_daily_poll_errors
    """
    ent_reg = er.async_get(hass)
    mac = device.mac
    for old_suffix, new_suffix in _LEGACY_DIAGNOSTIC_SENSOR_KEYS:
        old_uid = f"{mac}-{old_suffix}"
        new_uid = f"{mac}-{new_suffix}"
        old_entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, old_uid)
        new_entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, new_uid)
        if old_entity_id and new_entity_id:
            _LOGGER.info(
                "Removing legacy duplicate diagnostic entity %s (%s); keeping %s",
                old_entity_id,
                old_uid,
                new_entity_id,
            )
            ent_reg.async_remove(old_entity_id)
        elif old_entity_id and not new_entity_id:
            _LOGGER.info(
                "Migrating diagnostic entity %s unique_id %s -> %s",
                old_entity_id,
                old_uid,
                new_uid,
            )
            ent_reg.async_update_entity(old_entity_id, new_unique_id=new_uid)


@callback
def _remove_obsolete_history_error_sensor_entities(
    hass: HomeAssistant, config_entry_id: str
) -> None:
    """Drop removed diagnostic sensors from the entity registry (idempotent).

    The pydaikin_daily_history_errors entity was removed from the integration; old
    registry rows would otherwise linger. Recorder LTS rows for the old statistic_id
    may remain until HA purge — same as any deleted entity.
    """
    ent_reg = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(ent_reg, config_entry_id):
        if entity.domain != "sensor" or entity.platform != DOMAIN:
            continue
        uid = entity.unique_id or ""
        if not any(uid.endswith(sfx) for sfx in _OBSOLETE_HISTORY_ERROR_UNIQUE_ID_SUFFIXES):
            continue
        _LOGGER.info(
            "Removing obsolete diagnostic entity %s (unique_id=%s)",
            entity.entity_id,
            uid,
        )
        ent_reg.async_remove(entity.entity_id)


async def async_migrate_unique_id(
    hass: HomeAssistant, config_entry: DaikinConfigEntry, device: Appliance
) -> None:
    """Migrate old entry."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    old_unique_id = config_entry.unique_id
    new_unique_id = device.mac
    new_mac = dr.format_mac(new_unique_id)
    new_name = device.values.get("name", "Daikin AC")

    @callback
    def _update_unique_id(entity_entry: er.RegistryEntry) -> dict[str, str] | None:
        """Update unique ID of entity entry."""
        return update_unique_id(entity_entry, new_unique_id)

    if new_unique_id == old_unique_id:
        return

    # A device of this entry already registered under the new MAC would collide
    # with the migrated one: remove it first. (Connections are only unique
    # within a config entry, so the lookup is scoped to this one.)
    duplicate = dev_reg.async_get_device_by_connection(
        (CONNECTION_NETWORK_MAC, new_mac), config_entry.entry_id
    )
    if duplicate is not None:
        _LOGGER.debug(
            "Removing duplicated device %s",
            duplicate.name,
        )

        # The automatic cleanup in entity registry is scheduled as a task, remove
        # the entities manually to avoid unique_id collision when the entities
        # are migrated.
        duplicate_entities = er.async_entries_for_device(
            ent_reg, duplicate.id, True
        )
        for entity in duplicate_entities:
            if entity.config_entry_id == config_entry.entry_id:
                ent_reg.async_remove(entity.entity_id)

        # The device belongs to this entry only: remove it.
        dev_reg.async_remove_device(duplicate.id)

    # Migrate devices
    for device_entry in dr.async_entries_for_config_entry(
        dev_reg, config_entry.entry_id
    ):
        for connection in device_entry.connections:
            if connection[1] == old_unique_id:
                new_connection = (CONNECTION_NETWORK_MAC, new_mac)

                _LOGGER.debug(
                    "Migrating device %s connections to %s",
                    device_entry.name,
                    new_connection,
                )
                # Keep the existing connections, add the MAC.
                dev_reg.async_update_device(
                    device_entry.id,
                    new_connections=device_entry.connections | {new_connection},
                )

        if device_entry.name is None:
            _LOGGER.debug(
                "Migrating device name to %s",
                new_name,
            )
            dev_reg.async_update_device(
                device_entry.id,
                name=new_name,
            )

    # Migrate entities and the config entry itself once per entry, not once per
    # device entry (there is normally exactly one, but this loop previously
    # repeated both calls for each extra device row it might find).
    await er.async_migrate_entries(hass, config_entry.entry_id, _update_unique_id)

    new_data = {**config_entry.data, KEY_MAC: dr.format_mac(new_unique_id)}

    hass.config_entries.async_update_entry(
        config_entry, unique_id=new_unique_id, data=new_data
    )


@callback
def update_unique_id(
    entity_entry: er.RegistryEntry, unique_id: str
) -> dict[str, str] | None:
    """Update unique ID of entity entry."""
    if entity_entry.unique_id.startswith(unique_id):
        # Already correct, nothing to do
        return None

    unique_id_parts = entity_entry.unique_id.split("-")
    unique_id_parts[0] = unique_id
    entity_new_unique_id = "-".join(unique_id_parts)

    _LOGGER.debug(
        "Migrating entity %s from %s to new id %s",
        entity_entry.entity_id,
        entity_entry.unique_id,
        entity_new_unique_id,
    )
    return {"new_unique_id": entity_new_unique_id}
