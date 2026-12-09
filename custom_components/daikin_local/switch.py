"""Support for Daikin AirBase zones."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DAIKIN_ATTR_ADVANCED, ZONE_NAME_UNCONFIGURED
from .coordinator import DaikinConfigEntry, DaikinCoordinator
from .entity import DaikinEntity

DAIKIN_ATTR_STREAMER = "streamer"
DAIKIN_ATTR_MODE = "mode"


@dataclass(frozen=True, kw_only=True)
class DaikinFeatureToggleDescription:
    """Describes an on/off feature exposed via dedicated support/state/setter attributes.

    Used for BRP084 (firmware 2.8.0) toggles, which are not exposed through
    the generic ``represent``/``set_advanced_mode`` mechanism used by BRP069.
    """

    key: str
    translation_key: str
    support_attr: str
    state_attr: str
    setter: str


FEATURE_TOGGLE_TYPES: tuple[DaikinFeatureToggleDescription, ...] = (
    DaikinFeatureToggleDescription(
        key="comfort",
        translation_key="comfort",
        support_attr="support_comfort_mode",
        state_attr="comfort_mode",
        setter="set_comfort_mode",
    ),
    DaikinFeatureToggleDescription(
        key="econo",
        translation_key="econo",
        support_attr="support_econo_mode",
        state_attr="econo_mode",
        setter="set_econo_mode",
    ),
    DaikinFeatureToggleDescription(
        key="outdoor_quiet",
        translation_key="outdoor_quiet",
        support_attr="support_outdoor_quiet_mode",
        state_attr="outdoor_quiet_mode",
        setter="set_outdoor_quiet_mode",
    ),
    DaikinFeatureToggleDescription(
        key="powerful",
        translation_key="powerful",
        support_attr="support_powerful_mode",
        state_attr="powerful_mode",
        setter="set_powerful_mode",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DaikinConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Daikin switches based on config_entry."""
    daikin_api = entry.runtime_data
    device = daikin_api.device
    switches: list[SwitchEntity] = []
    if zones := device.zones:
        switches.extend(
            DaikinZoneSwitch(daikin_api, zone_id)
            for zone_id, zone in enumerate(zones)
            if zone[0] != ZONE_NAME_UNCONFIGURED
        )
    if device.support_advanced_modes:
        # It isn't possible to find out from the API responses if a specific
        # device supports the streamer, so assume so if it does support
        # advanced modes.
        switches.append(DaikinStreamerSwitch(daikin_api))
    if device.support_demand_control:
        switches.append(DaikinDemandControlSwitch(daikin_api))
    if getattr(device, "support_led", False):
        switches.append(DaikinAdapterLedSwitch(daikin_api))
    switches.extend(
        DaikinFeatureToggleSwitch(daikin_api, description)
        for description in FEATURE_TOGGLE_TYPES
        # These attributes only exist on BRP084 (firmware 2.8.0); other
        # device classes don't define them at all.
        if getattr(device, description.support_attr, False)
    )
    switches.append(DaikinToggleSwitch(daikin_api))
    async_add_entities(switches)


class DaikinZoneSwitch(DaikinEntity, SwitchEntity):
    """Representation of a zone."""

    _attr_translation_key = "zone"

    def __init__(self, coordinator: DaikinCoordinator, zone_id: int) -> None:
        """Initialize the zone."""
        super().__init__(coordinator, f"zone{zone_id}", object_id=f"zone_{zone_id}")
        self._zone_id = zone_id
        # Named after the zone as configured on the unit.
        self._attr_name = self.device.zones[self._zone_id][0]

    @property
    def is_on(self) -> bool:
        """Return True if the zone is on."""
        return self.device.zones[self._zone_id][1] == "1"

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the zone on."""
        await self._async_execute_command(
            lambda: self.device.set_zone(self._zone_id, "zone_onoff", "1")
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the zone off."""
        await self._async_execute_command(
            lambda: self.device.set_zone(self._zone_id, "zone_onoff", "0")
        )


class DaikinStreamerSwitch(DaikinEntity, SwitchEntity):
    """Streamer state."""

    _attr_translation_key = "streamer"

    def __init__(self, coordinator: DaikinCoordinator) -> None:
        """Initialize switch."""
        super().__init__(coordinator, "streamer")

    @property
    def is_on(self) -> bool:
        """Return True if the streamer is on."""
        try:
            rep = self.device.represent(DAIKIN_ATTR_ADVANCED)
        except (KeyError, IndexError, TypeError, ValueError):
            return False
        if not rep or len(rep) < 2 or rep[1] is None:
            return False
        return DAIKIN_ATTR_STREAMER in rep[1]

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the streamer on."""
        await self._async_execute_command(lambda: self.device.set_streamer("on"))

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the streamer off."""
        await self._async_execute_command(lambda: self.device.set_streamer("off"))


class DaikinDemandControlSwitch(DaikinEntity, SwitchEntity):
    """Demand control (max power limit) enable state.

    Only available on BRP069 devices whose ``dmnd`` capability flag is set
    (protocol v3+); pydaikin exposes this via ``support_demand_control``.
    """

    _attr_translation_key = "demand_control"
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: DaikinCoordinator) -> None:
        """Initialize switch."""
        super().__init__(coordinator, "demand_control")

    @property
    def is_on(self) -> bool:
        """Return True if demand control is enabled."""
        return self.device.get_demand_control().get("en_demand") == "1"

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable demand control."""
        await self._async_execute_command(
            lambda: self.device.set_demand_control(en_demand="on")
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable demand control."""
        await self._async_execute_command(
            lambda: self.device.set_demand_control(en_demand="off")
        )


class DaikinAdapterLedSwitch(DaikinEntity, SwitchEntity):
    """Status LED of the Wi-Fi adapter itself (BRP069A/B/C only).

    pydaikin exposes this via ``support_led``/``get_led``/``set_led``.
    """

    _attr_translation_key = "adapter_led"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: DaikinCoordinator) -> None:
        """Initialize switch."""
        super().__init__(coordinator, "adapter_led")

    @property
    def is_on(self) -> bool:
        """Return True if the adapter LED is on."""
        return self.device.get_led() == "on"

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the adapter LED on."""
        await self._async_execute_command(lambda: self.device.set_led("on"))

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the adapter LED off."""
        await self._async_execute_command(lambda: self.device.set_led("off"))


class DaikinFeatureToggleSwitch(DaikinEntity, SwitchEntity):
    """Generic on/off toggle for a BRP084 feature (comfort, econo, outdoor quiet, powerful)."""

    entity_description: DaikinFeatureToggleDescription

    def __init__(
        self, coordinator: DaikinCoordinator, description: DaikinFeatureToggleDescription
    ) -> None:
        """Initialize switch."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        """Return True if the feature is on."""
        return getattr(self.device, self.entity_description.state_attr) == "on"

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the feature."""
        await self._async_execute_command(
            lambda: getattr(self.device, self.entity_description.setter)("on")
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the feature."""
        await self._async_execute_command(
            lambda: getattr(self.device, self.entity_description.setter)("off")
        )


class DaikinToggleSwitch(DaikinEntity, SwitchEntity):
    """Switch state."""

    _attr_translation_key = "toggle"

    def __init__(self, coordinator: DaikinCoordinator) -> None:
        """Initialize switch."""
        super().__init__(coordinator, "toggle")

    @property
    def is_on(self) -> bool:
        """Return True unless the unit is off."""
        return "off" not in self.device.represent(DAIKIN_ATTR_MODE)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the unit on (in its last mode)."""
        await self._async_execute_command(lambda: self.device.set({}))

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the unit off."""
        await self._async_execute_command(
            lambda: self.device.set({DAIKIN_ATTR_MODE: "off"})
        )
