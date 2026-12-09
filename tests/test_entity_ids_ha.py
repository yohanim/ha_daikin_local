"""Entity unique ids and entity id suffixes must never change (history, automations)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant")

from homeassistant.const import EntityCategory

from custom_components.daikin_local import (
    binary_sensor,
    climate,
    number,
    sensor,
    switch,
)
from custom_components.daikin_local.const import ATTR_ENERGY_TODAY

pytestmark = pytest.mark.requires_ha


def test_unique_ids_and_object_ids() -> None:
    device = SimpleNamespace(
        mac="aa",
        values={"name": "Salon", "model": None, "ver": None},
        zones=[("Salon", "1"), ("Bureau", "0")],
    )
    coordinator = SimpleNamespace(device=device)
    energy = next(d for d in sensor.SENSOR_TYPES if d.key == ATTR_ENERGY_TODAY)
    duration = next(
        d
        for d in sensor.DIAGNOSTIC_SENSOR_TYPES
        if d.key == "pydaikin_state_domain_response_time"
    )
    entities = [
        binary_sensor.DaikinCompressorRunningSensor(coordinator),
        number.DaikinDemandControlMaxPowerNumber(coordinator),
        switch.DaikinZoneSwitch(coordinator, 1),
        switch.DaikinStreamerSwitch(coordinator),
        switch.DaikinDemandControlSwitch(coordinator),
        switch.DaikinAdapterLedSwitch(coordinator),
        switch.DaikinFeatureToggleSwitch(coordinator, switch.FEATURE_TOGGLE_TYPES[0]),
        switch.DaikinToggleSwitch(coordinator),
        sensor.DaikinSensor(coordinator, energy),
        sensor.DaikinDiagnosticSensor(coordinator, duration),
        climate.DaikinZoneClimate(coordinator, 1),
    ]

    assert [(e.unique_id, e.suggested_object_id) for e in entities] == [
        ("aa-compressor_running", "compressor_running"),
        ("aa-demand_control_max_pow", "demand_control_max_power"),
        ("aa-zone1", "zone_1"),
        ("aa-streamer", "streamer"),
        ("aa-demand_control", "demand_control"),
        ("aa-adapter_led", "adapter_led"),
        ("aa-comfort", "comfort"),
        ("aa-toggle", "toggle"),
        ("aa-energy_today", "energy_today"),
        (
            "aa-pydaikin_state_domain_response_time",
            "pydaikin_state_domain_response_time",
        ),
        ("aa-zone1-temperature", "zone_1_temperature"),
    ]
    assert entities[2].name == "Bureau"
    # Translated names come from the descriptions.
    assert [e.translation_key for e in entities[6:10]] == [
        "comfort",
        "toggle",
        "energy_consumption",
        "pydaikin_state_domain_response_time",
    ]
    assert [e.entity_category for e in (entities[5], entities[8], entities[9])] == [
        EntityCategory.CONFIG,
        None,
        EntityCategory.DIAGNOSTIC,
    ]
