"""What the sensors' history corrections rewrite, against the real registries."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
import voluptuous as vol

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant")

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.daikin_local import coordinator as mod
from custom_components.daikin_local import services
from custom_components.daikin_local.const import (
    ATTR_COOL_ENERGY,
    ATTR_ENERGY_TODAY,
    ATTR_HEAT_ENERGY,
    ATTR_TOTAL_ENERGY_TODAY,
    CONF_ENERGY_GROUP_ID,
    CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER,
    DOMAIN,
)

pytestmark = pytest.mark.requires_ha


def _pad(values: list[int]) -> list[int]:
    return values + [0] * (24 - len(values))


def _adapter(hass, mac: str, values: dict, *, options: dict | None = None):
    """A loaded entry with its sensors registered and a bare coordinator."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=mac, options=options or {})
    entry.add_to_hass(hass)
    entities = er.async_get(hass)
    for key in (
        ATTR_ENERGY_TODAY,
        ATTR_COOL_ENERGY,
        ATTR_HEAT_ENERGY,
        ATTR_TOTAL_ENERGY_TODAY,
    ):
        entities.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{mac}-{key}",
            config_entry=entry,
            suggested_object_id=f"{mac[-2:]}_{key}",
        )
    coordinator = object.__new__(mod.DaikinCoordinator)
    coordinator.hass = hass
    coordinator.config_entry = entry
    coordinator.name = mac
    coordinator.device = SimpleNamespace(mac=mac, values=values)
    entry.runtime_data = coordinator
    return coordinator


def _sensor(hass, mac: str, key: str) -> str:
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{mac}-{key}")


@pytest.mark.asyncio
async def test_energy_history_uses_cool_plus_heat_without_energy_series(hass) -> None:
    values = {
        "curr_day_cool": "1/2/3",
        "curr_day_heat": "0/0/1",
        "prev_1day_cool": "5",
        "prev_1day_heat": "",
    }
    coordinator = _adapter(hass, "aa", values)
    today = dt_util.start_of_local_day()
    window = {today.date(): {1, 2}, (today - timedelta(days=1)).date(): {23}}

    segments = coordinator._energy_history_segments(window, [0, 1], None)

    energy = segments[_sensor(hass, "aa", ATTR_ENERGY_TODAY)]
    # Yesterday first, then today: one plan across midnight.
    assert [s.day_start for s in energy] == [today - timedelta(days=1), today]
    assert energy[1].deltas == _pad([1, 2, 4])
    assert energy[1].target_hours == {1, 2}
    assert segments[_sensor(hass, "aa", ATTR_COOL_ENERGY)][1].deltas == _pad([1, 2, 3])
    # Yesterday's heat is empty: that sensor only gets today.
    heat = segments[_sensor(hass, "aa", ATTR_HEAT_ENERGY)]
    assert [s.day_start for s in heat] == [today]

    # A target sensor limits the run to it.
    cool_id = _sensor(hass, "aa", ATTR_COOL_ENERGY)
    assert list(coordinator._energy_history_segments(window, [0], cool_id)) == [cool_id]


@pytest.mark.asyncio
async def test_total_history_prefers_a_total_series_then_the_group(hass) -> None:
    group = {CONF_ENERGY_GROUP_ID: "pac"}
    first = _adapter(
        hass, "aa", {"curr_day_cool": "1/1", "curr_day_heat": "0/2"}, options=group
    )
    _adapter(hass, "bb", {"curr_day_cool": "3", "curr_day_heat": ""}, options=group)
    _adapter(hass, "cc", {"curr_day_cool": "100"})  # not in the group
    today = dt_util.start_of_local_day()
    window = {today.date(): {0, 1}}

    # No total series on the unit: cool + heat of the whole group.
    assert first._daikin_total_hours(0) == (
        _pad([4, 3]),
        "fallback:all_devices_cool+heat",
    )
    segments = first._total_history_segments(window, [0], None)
    assert list(segments) == [_sensor(hass, "aa", ATTR_TOTAL_ENERGY_TODAY)]

    # A total series of the unit wins over day energy keys and the group.
    first.device.values.update(
        {"curr_day_energy": "9/9", "curr_day_total_global": "7/7"}
    )
    assert first._daikin_total_hours(0) == ([7, 7], "curr_day_total_global")
    del first.device.values["curr_day_total_global"]
    assert first._daikin_total_hours(0) == ([9, 9], "curr_day_energy")

    # Another sensor targeted: nothing to do here.
    other = _sensor(hass, "aa", ATTR_ENERGY_TODAY)
    assert first._total_history_segments(window, [0], other) == {}


@pytest.mark.asyncio
async def test_import_rewrites_the_target_hours_in_the_recorder(
    recorder_mock, hass
) -> None:
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import (
        StatisticData,
        async_import_statistics,
        statistics_during_period,
    )
    from pytest_homeassistant.components.recorder.common import (
        async_wait_recording_done,
    )

    from custom_components.daikin_local.external_statistics import (
        statistic_metadata,
    )
    from custom_components.daikin_local.pure import HourlyEnergySegment

    coordinator = _adapter(hass, "aa", {})
    sensor = _sensor(hass, "aa", ATTR_ENERGY_TODAY)
    day = dt_util.start_of_local_day() - timedelta(days=3)
    # The sensor's statistics: 1 kWh per hour, sum 11 at 00:00.
    async_import_statistics(
        hass,
        statistic_metadata(sensor, None, source="recorder"),
        [
            StatisticData(
                start=dt_util.as_utc(day + timedelta(hours=h)),
                state=float(h + 1),
                sum=float(11 + h),
            )
            for h in range(24)
        ],
    )
    await async_wait_recording_done(hass)

    # Daikin: 1 kWh at 00:00, then 0.5 kWh per hour; rewrite 01:00 and 02:00.
    imported, pending = await coordinator._import_data_to_stats(
        sensor,
        [HourlyEnergySegment(day, [10, 5, 5] + [0] * 21, {1, 2})],
        insert_missing=False,
    )
    await async_wait_recording_done(hass)

    assert (imported, pending) == (True, False)
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.as_utc(day),
        dt_util.as_utc(day + timedelta(hours=4)),
        {sensor},
        "hour",
        None,
        {"sum", "state"},
    )
    assert [(r["sum"], r["state"]) for r in rows[sensor]] == [
        (11.0, 1.0),
        (11.5, 1.5),
        (12.0, 2.0),
        (14.0, 4.0),  # after the window: untouched (no 5-minute rows to follow)
    ]


@pytest.mark.asyncio
async def test_total_history_service_runs_the_group_master_only(hass) -> None:
    master = {CONF_ENERGY_GROUP_ID: "pac", CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER: True}
    a = _adapter(hass, "aa", {}, options=master)
    b = _adapter(hass, "bb", {}, options={CONF_ENERGY_GROUP_ID: "pac"})
    c = _adapter(hass, "cc", {})
    d = _adapter(hass, "dd", {})
    er.async_get(hass).async_update_entity(
        _sensor(hass, "dd", ATTR_TOTAL_ENERGY_TODAY),
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    entries = [x.config_entry for x in (a, b, c, d)]

    runs = [services._runs_total_history(hass, entries, entry) for entry in entries]

    # Group with a master: the master only. Ungrouped: when its sensor is on.
    assert runs == [True, False, True, False]


@pytest.mark.parametrize("offset", [-3.0, -1.5, "-0.5", 0])
def test_brp084_dry_comfort_offset_accepted(offset) -> None:
    data = services.SET_BRP084_OPTIONS_SCHEMA({"dry_comfort_offset": offset})
    assert data["dry_comfort_offset"] == float(offset)


@pytest.mark.parametrize("offset", [-3.5, 0.5, -1.2])
def test_brp084_dry_comfort_offset_refused(offset) -> None:
    with pytest.raises(vol.Invalid):
        services.SET_BRP084_OPTIONS_SCHEMA({"dry_comfort_offset": offset})
