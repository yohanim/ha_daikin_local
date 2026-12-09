"""Daikin hourly statistics against the real recorder and Energy manager.

Runs on both CI harnesses (Home Assistant floor and latest).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant")

from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    StatisticData,
    async_add_external_statistics,
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.daikin_local import coordinator as coord_mod
from custom_components.daikin_local.const import (
    ATTR_ENERGY_TODAY,
    CONF_ENERGY_GROUP_ID,
    CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER,
    DOMAIN,
)
from custom_components.daikin_local.coordinator import DaikinCoordinator
from custom_components.daikin_local.external_statistics import (
    ISSUE_SWITCH_ENERGY_DASHBOARD,
    DaikinGapFill,
    DaikinSeries,
    DaikinStatisticsWriter,
    adapter_display_name,
    async_energy_dashboard_uses_series,
    async_existing_statistic_ids,
    async_group_total_plan,
    async_statistic_labels,
    async_swap_energy_dashboard,
    async_update_switch_issue,
    row_start,
    statistic_metadata,
)
from custom_components.daikin_local.pure import (
    DaikinDay,
    DaikinDayGuard,
    GapReferenceDay,
    daikin_statistic_name,
)
from custom_components.daikin_local.repairs import async_create_fix_flow

pytestmark = pytest.mark.requires_ha

SENSOR = "sensor.salon_energy"
SERIES = "daikin_local:a0b1c2d3e4f5_energy"


def test_row_start_reads_timestamps_and_datetimes() -> None:
    start = datetime(2026, 3, 29, 1, tzinfo=dt_util.get_time_zone("Europe/Paris"))
    expected = dt_util.as_utc(start)

    assert row_start({"start": start.timestamp()}) == expected
    assert row_start({"start": start}) == expected
    assert row_start({"start": start}).tzinfo is not None
    assert row_start({}) is None


async def _hour_rows(hass, statistic_id, start, end):
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        "hour",
        None,
        {"sum", "state"},
    )
    return [
        (dt_util.utc_from_timestamp(r["start"]), round(r["sum"], 3))
        for r in rows.get(statistic_id, [])
    ]


def _hours_by_start(rows: list[tuple]) -> dict:
    """kWh of each hourly row (difference with the previous row's sum)."""
    sums = dict(rows)
    return {
        start: round(sums[start] - sums[prev], 3)
        for prev, start in pairwise(sorted(sums))
    }


def _hours_of(hours: dict, day, first_hour: int = 0) -> list:
    """kWh of the hours of a local day from ``first_hour`` on (None: no row)."""
    return [
        hours.get(dt_util.as_utc(day + timedelta(hours=h)))
        for h in range(first_hour, 24)
    ]


async def _seed_sensor_history(hass, day_start) -> None:
    """24 hours of sensor statistics, sum 11..34 (1 kWh per hour)."""
    async_import_statistics(
        hass,
        statistic_metadata(SENSOR, None, source="recorder"),
        [
            StatisticData(
                start=dt_util.as_utc(day_start + timedelta(hours=h)),
                state=float(h + 1),
                sum=float(11 + h),
            )
            for h in range(24)
        ],
    )
    await async_wait_recording_done(hass)


@pytest.mark.asyncio
async def test_series_seeded_then_daikin_hours_continue(recorder_mock, hass) -> None:
    today = dt_util.start_of_local_day() - timedelta(days=3)
    yesterday = dt_util.start_of_local_day(today - timedelta(hours=12))
    before = dt_util.start_of_local_day(yesterday - timedelta(hours=12))
    now_utc = dt_util.as_utc(today + timedelta(hours=12, minutes=20))
    await _seed_sensor_history(hass, before)

    def series(today_kwh):
        return DaikinSeries(
            statistic_id=SERIES,
            name="Salon Daikin energy",
            days=[DaikinDay(yesterday, [0.1] * 24), DaikinDay(today, today_kwh)],
            seed_entity_id=SENSOR,
        )

    writer = DaikinStatisticsWriter(hass)
    sent = await writer.async_write([series([0.2] * 24)], now_utc=now_utc)
    await async_wait_recording_done(hass)
    assert sent == 24 + 13  # yesterday + today 00:00..12:00

    rows = await _hour_rows(
        hass, SERIES, dt_util.as_utc(before), dt_util.as_utc(today + timedelta(days=1))
    )
    sums = [s for _, s in rows]
    assert sums[:24] == [float(11 + h) for h in range(24)]  # copied history
    assert sums[24] == pytest.approx(34.1)  # continues from the sensor's last sum
    assert sums[47] == pytest.approx(36.4)
    assert sums[48] == pytest.approx(36.6)
    assert sums[-1] == pytest.approx(36.4 + 13 * 0.2)
    assert len(rows) == 24 + 24 + 13

    # Same data again: nothing to send.
    assert await writer.async_write([series([0.2] * 24)], now_utc=now_utc) == 0

    # After a restart (empty caches) the anchor comes back from the database,
    # and a late Daikin bucket only moves that hour and the ones after it.
    late = [0.2] * 24
    late[11] = 0.5
    restarted = DaikinStatisticsWriter(hass)
    await restarted.async_write([series(late)], now_utc=now_utc)
    await async_wait_recording_done(hass)
    rows2 = await _hour_rows(
        hass, SERIES, dt_util.as_utc(before), dt_util.as_utc(today + timedelta(days=1))
    )
    assert len(rows2) == len(rows)
    sums2 = [s for _, s in rows2]
    assert sums2[:59] == sums[:59], [
        (i, a, b) for i, (a, b) in enumerate(zip(sums, sums2, strict=True)) if a != b
    ]
    assert sums2[59] == pytest.approx(sums[59] + 0.3)
    assert sums2[-1] == pytest.approx(sums[-1] + 0.3)

    assert await async_existing_statistic_ids(hass, {SERIES, "daikin_local:x_cool"}) == {
        SERIES
    }


@pytest.mark.asyncio
async def test_new_series_without_sensor_history_starts_at_zero(
    recorder_mock, hass
) -> None:
    today = dt_util.start_of_local_day() - timedelta(days=2)
    writer = DaikinStatisticsWriter(hass)
    await writer.async_write(
        [
            DaikinSeries(
                statistic_id="daikin_local:a0b1c2d3e4f5_cool",
                name="Salon Daikin cooling energy",
                days=[DaikinDay(today, [0.3] * 24)],
                seed_entity_id=None,
            )
        ],
        now_utc=dt_util.as_utc(today + timedelta(hours=2)),
    )
    await async_wait_recording_done(hass)
    rows = await _hour_rows(
        hass,
        "daikin_local:a0b1c2d3e4f5_cool",
        dt_util.as_utc(today - timedelta(days=1)),
        dt_util.as_utc(today + timedelta(days=1)),
    )
    assert [s for _, s in rows] == pytest.approx([0.3, 0.6, 0.9])


@pytest.mark.asyncio
async def test_swap_energy_dashboard(hass) -> None:
    manager = await async_get_manager(hass)
    await manager.async_update(
        {
            "energy_sources": [],
            "device_consumption": [
                {"stat_consumption": SENSOR},
                {"stat_consumption": "sensor.other"},
            ],
        }
    )
    mapping = {SENSOR: SERIES}

    dry = await async_swap_energy_dashboard(
        hass,
        {**mapping, "sensor.salon_cool_energy": "daikin_local:a0b1c2d3e4f5_cool"},
        names={SENSOR: "Salon"},
        dry_run=True,
    )
    assert dry["swapped"] == [{"from": SENSOR, "to": SERIES}]
    assert dry["not_in_dashboard"] == ["sensor.salon_cool_energy"]
    assert manager.data["device_consumption"][0] == {"stat_consumption": SENSOR}

    done = await async_swap_energy_dashboard(hass, mapping, names={SENSOR: "Salon"})
    assert done["swapped"] == [{"from": SENSOR, "to": SERIES}]
    assert manager.data["device_consumption"] == [
        {"stat_consumption": SERIES, "name": "Salon"},
        {"stat_consumption": "sensor.other"},
    ]

    back = await async_swap_energy_dashboard(hass, {SERIES: SENSOR})
    assert back["swapped"] == [{"from": SERIES, "to": SENSOR}]
    assert manager.data["device_consumption"][0]["stat_consumption"] == SENSOR


def _register_salon(hass):
    """A loaded Daikin entry whose energy sensor is ``SENSOR``."""
    mac = "a0b1c2d3e4f5"
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "192.0.2.10"}, title="Salon")
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(device=SimpleNamespace(mac=mac))
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{mac}-{ATTR_ENERGY_TODAY}",
        suggested_object_id="salon_energy",
        config_entry=entry,
    )


@pytest.mark.asyncio
async def test_switch_repair_offered_as_soon_as_series_is_written(
    recorder_mock, hass
) -> None:
    """No wait for the recorder commit, nor for the hourly re-check."""
    _register_salon(hass)
    manager = await async_get_manager(hass)
    await manager.async_update(
        {"energy_sources": [], "device_consumption": [{"stat_consumption": SENSOR}]}
    )
    issues = ir.async_get(hass)

    await async_update_switch_issue(hass)  # no series yet
    assert issues.async_get_issue(DOMAIN, ISSUE_SWITCH_ENERGY_DASHBOARD) is None

    today = dt_util.start_of_local_day() - timedelta(days=1)
    await DaikinStatisticsWriter(hass).async_write(
        [
            DaikinSeries(
                statistic_id=SERIES,
                name="Salon Daikin energy",
                days=[DaikinDay(today, [0.1] * 24)],
            )
        ],
        now_utc=dt_util.as_utc(today + timedelta(hours=3)),
    )
    await async_update_switch_issue(hass)
    issue = issues.async_get_issue(DOMAIN, ISSUE_SWITCH_ENERGY_DASHBOARD)
    assert issue is not None
    assert issue.translation_placeholders == {"count": "1"}
    await async_wait_recording_done(hass)


@pytest.mark.asyncio
async def test_switch_repair_offered_then_fixed(recorder_mock, hass) -> None:
    _register_salon(hass)
    today = dt_util.start_of_local_day() - timedelta(days=1)
    await DaikinStatisticsWriter(hass).async_write(
        [
            DaikinSeries(
                statistic_id=SERIES,
                name="Salon Daikin energy",
                days=[DaikinDay(today, [0.1] * 24)],
            )
        ],
        now_utc=dt_util.as_utc(today + timedelta(hours=3)),
    )
    await async_wait_recording_done(hass)

    manager = await async_get_manager(hass)
    await manager.async_update(
        {"energy_sources": [], "device_consumption": [{"stat_consumption": SENSOR}]}
    )
    issues = ir.async_get(hass)

    await async_update_switch_issue(hass, force=True)
    issue = issues.async_get_issue(DOMAIN, ISSUE_SWITCH_ENERGY_DASHBOARD)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_placeholders == {"count": "1"}

    flow = await async_create_fix_flow(hass, ISSUE_SWITCH_ENERGY_DASHBOARD, None)
    flow.hass = hass
    flow.handler = DOMAIN
    flow.flow_id = "test"
    flow.context = {"issue_id": ISSUE_SWITCH_ENERGY_DASHBOARD}
    form = await flow.async_step_init()
    assert form["type"] == "form"
    done = await flow.async_step_confirm({})
    assert done["type"] == "create_entry"

    assert manager.data["device_consumption"] == [
        {"stat_consumption": SERIES}
    ]
    assert issues.async_get_issue(DOMAIN, ISSUE_SWITCH_ENERGY_DASHBOARD) is None


_HISTORY_OPTIONS = {
    "auto_history_sync",
    "insert_missing",
    "history_skip_extra_hours",
    "history_hours_to_correct",
    "history_auto_sync_grace_minutes",
}


async def _use_in_dashboard(hass, stat: str) -> None:
    manager = await async_get_manager(hass)
    await manager.async_update(
        {"energy_sources": [], "device_consumption": [{"stat_consumption": stat}]}
    )


@pytest.mark.asyncio
async def test_history_sync_pauses_while_dashboard_uses_series(hass) -> None:
    mac = "70:66:55:73:26:9A"
    coordinator = object.__new__(DaikinCoordinator)
    coordinator.hass = hass
    coordinator.name = "salon"
    coordinator.device = SimpleNamespace(mac=mac)
    coordinator._history_sync_paused = False

    await _use_in_dashboard(hass, "sensor.salon_energy")
    assert not await async_energy_dashboard_uses_series(hass, mac)
    assert not await coordinator._async_history_sync_paused()

    await _use_in_dashboard(hass, "daikin_local:70665573269a_total")
    assert await async_energy_dashboard_uses_series(hass, mac)
    assert not await async_energy_dashboard_uses_series(hass, "70:66:55:73:2b:d4")
    assert await coordinator._async_history_sync_paused()

    # Switching back resumes it.
    await _use_in_dashboard(hass, "sensor.salon_energy")
    assert not await coordinator._async_history_sync_paused()


@pytest.mark.asyncio
async def test_options_hide_history_correction_once_switched(
    hass, enable_custom_integrations
) -> None:
    options = {"auto_history_sync": True, "history_hours_to_correct": 5}
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.0.2.10"},
        options=options,
        unique_id="70:66:55:73:26:9a",
        title="Salon",
    )
    entry.add_to_hass(hass)

    async def shown_fields(*, submit: bool) -> set[str]:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        fields = {str(key) for key in result["data_schema"].schema}
        if submit:
            await hass.config_entries.options.async_configure(result["flow_id"], {})
        else:
            hass.config_entries.options.async_abort(result["flow_id"])
        return fields

    await _use_in_dashboard(hass, "sensor.salon_energy")
    assert _HISTORY_OPTIONS <= await shown_fields(submit=False)

    await _use_in_dashboard(hass, "daikin_local:70665573269a_energy")
    shown = await shown_fields(submit=True)
    assert not shown & _HISTORY_OPTIONS
    assert "daikin_hourly_statistics" in shown
    # Submitting the shorter form keeps the hidden values.
    assert entry.options["auto_history_sync"] is True
    assert entry.options["history_hours_to_correct"] == 5


@pytest.mark.asyncio
async def test_missed_days_estimated_from_daily_totals(recorder_mock, hass) -> None:
    """HA down from day-3 14:00 to today: the gap is filled before the window."""
    await hass.config.async_set_time_zone("UTC")
    today = dt_util.start_of_local_day()
    yesterday, d2, d3 = (today - timedelta(days=n) for n in (1, 2, 3))
    stat = "daikin_local:a0b1c2d3e4f5_total"

    # 29 complete days of 0.5 kWh per hour, then day-3 until 13:00.
    history, running, hour = [], 0.0, d3 - timedelta(days=29)
    while hour <= d3 + timedelta(hours=13):
        running += 0.5
        history.append(StatisticData(start=dt_util.as_utc(hour), sum=running))
        hour += timedelta(hours=1)
    async_add_external_statistics(
        hass, statistic_metadata(stat, "Salon total"), history
    )
    await async_wait_recording_done(hass)

    await DaikinStatisticsWriter(hass).async_write(
        [
            DaikinSeries(
                statistic_id=stat,
                name="Salon total",
                days=[DaikinDay(yesterday, [1.0] * 24), DaikinDay(today, [1.0] * 24)],
                gap_fill=DaikinGapFill({d3.date(): 15.0, d2.date(): 24.0}, stat),
            )
        ],
        now_utc=dt_util.as_utc(today + timedelta(hours=2)),
    )
    await async_wait_recording_done(hass)

    rows = await _hour_rows(
        hass,
        stat,
        dt_util.as_utc(d3 - timedelta(hours=1)),
        dt_util.as_utc(today + timedelta(days=1)),
    )
    hours = _hours_by_start(rows)

    # Day-3: 14 recorded hours kept, the other 8 kWh spread like equivalent days.
    assert _hours_of(hours, d3) == [0.5] * 14 + [0.8] * 10
    assert _hours_of(hours, d2) == [1.0] * 24  # Daikin total for that day: 24 kWh
    assert _hours_of(hours, yesterday) == [1.0] * 24  # window continues the level
    assert len(rows) == 1 + 24 * 3 + 3


@pytest.mark.asyncio
async def test_group_total_written_by_the_carrier_only(hass) -> None:
    def add(mac, **options):
        entry = MockConfigEntry(domain=DOMAIN, unique_id=mac, options=options)
        entry.add_to_hass(hass)
        return entry

    salon = add("70:66:55:73:26:9a", **{CONF_ENERGY_GROUP_ID: "clim"})
    chambre = add("70:66:55:73:2b:d4", **{CONF_ENERGY_GROUP_ID: "clim"})
    alone = add("00:11:22:33:44:55")
    salon_total = "daikin_local:70665573269a_total"

    # Nobody carries the group total: everyone writes its own.
    assert await async_group_total_plan(hass, salon, salon.unique_id) == (
        True,
        salon.unique_id,
    )
    hass.config_entries.async_update_entry(
        chambre,
        options={
            CONF_ENERGY_GROUP_ID: "clim",
            CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER: True,
        },
    )
    assert await async_group_total_plan(hass, chambre, chambre.unique_id) == (
        True,
        chambre.unique_id,
    )
    assert await async_group_total_plan(hass, salon, salon.unique_id) == (
        False,
        chambre.unique_id,
    )
    assert (await async_group_total_plan(hass, alone, alone.unique_id))[0] is True

    # A total the Energy dashboard uses keeps being written.
    await _use_in_dashboard(hass, salon_total)
    assert await async_group_total_plan(hass, salon, salon.unique_id) == (
        True,
        salon.unique_id,
    )


@pytest.mark.asyncio
async def test_missed_days_without_comparison_spread_evenly(recorder_mock, hass) -> None:
    """No complete past day: the series' even share of the real total."""
    await hass.config.async_set_time_zone("UTC")
    today = dt_util.start_of_local_day()
    yesterday, d2, d3 = (today - timedelta(days=n) for n in (1, 2, 3))
    stat = "daikin_local:a0b1c2d3e4f5_cool"

    # Series created on day-4 23:00, recorded until day-3 13:00 (0.1 kWh/h).
    history = [
        StatisticData(start=dt_util.as_utc(d3 + timedelta(hours=h)), sum=0.1 * (h + 2))
        for h in range(-1, 14)
    ]
    async_add_external_statistics(hass, statistic_metadata(stat, "Salon cool"), history)
    await async_wait_recording_done(hass)

    await DaikinStatisticsWriter(hass).async_write(
        [
            DaikinSeries(
                statistic_id=stat,
                name="Salon cool",
                days=[DaikinDay(yesterday, [0.2] * 24)],
                gap_fill=DaikinGapFill(
                    {d3.date(): 12.0, d2.date(): 24.0},
                    "daikin_local:a0b1c2d3e4f5_total",
                    fallback_share=0.5,
                ),
            )
        ],
        now_utc=dt_util.as_utc(today - timedelta(seconds=1)),
    )
    await async_wait_recording_done(hass)

    hours = _hours_by_start(
        await _hour_rows(
            hass, stat, dt_util.as_utc(d3 - timedelta(hours=1)), dt_util.as_utc(today)
        )
    )

    # Day-3: half of 12 kWh, 1.4 kWh already recorded, 4.6 kWh over 10 hours.
    assert _hours_of(hours, d3) == [0.1] * 14 + [0.46] * 10
    assert _hours_of(hours, d2) == [0.5] * 24
    assert _hours_of(hours, yesterday) == [0.2] * 24


@pytest.mark.asyncio
async def test_first_install_fills_after_copied_history(recorder_mock, hass) -> None:
    """Case 1: the sensors' history stops before yesterday (HA was down)."""
    await hass.config.async_set_time_zone("UTC")
    today = dt_util.start_of_local_day()
    yesterday, d2, d3 = (today - timedelta(days=n) for n in (1, 2, 3))
    stat = "daikin_local:a0b1c2d3e4f5_total"
    sensor = "sensor.salon_total_energy"

    history, running, hour = [], 0.0, d3 - timedelta(days=29)
    while hour <= d3 + timedelta(hours=13):
        running += 0.5
        history.append(
            StatisticData(start=dt_util.as_utc(hour), state=running, sum=running)
        )
        hour += timedelta(hours=1)
    async_import_statistics(
        hass,
        statistic_metadata(sensor, None, source="recorder"),
        history,
    )
    await async_wait_recording_done(hass)

    await DaikinStatisticsWriter(hass).async_write(
        [
            DaikinSeries(
                statistic_id=stat,
                name="Salon total",
                days=[DaikinDay(yesterday, [1.0] * 24), DaikinDay(today, [1.0] * 24)],
                seed_entity_id=sensor,
                gap_fill=DaikinGapFill({d3.date(): 15.0, d2.date(): 24.0}, stat),
            )
        ],
        now_utc=dt_util.as_utc(today + timedelta(hours=2)),
    )
    await async_wait_recording_done(hass)

    hours = _hours_by_start(
        await _hour_rows(
            hass,
            stat,
            dt_util.as_utc(d3 - timedelta(hours=1)),
            dt_util.as_utc(today + timedelta(days=1)),
        )
    )

    assert _hours_of(hours, d3) == [0.5] * 14 + [0.8] * 10  # copied, then estimated
    assert _hours_of(hours, d2) == [1.0] * 24
    assert _hours_of(hours, yesterday) == [1.0] * 24


@pytest.mark.asyncio
async def test_first_install_without_history_starts_a_week_back(
    recorder_mock, hass
) -> None:
    """Case 2: no history at all; the unit's yesterday is the reference."""
    await hass.config.async_set_time_zone("UTC")
    today = dt_util.start_of_local_day()
    yesterday, d2, d3, d4 = (today - timedelta(days=n) for n in (1, 2, 3, 4))
    stat = "daikin_local:a0b1c2d3e4f5_energy"
    evening = [0.0] * 18 + [1.0] * 6  # 6 kWh of a 12 kWh total yesterday

    await DaikinStatisticsWriter(hass).async_write(
        [
            DaikinSeries(
                statistic_id=stat,
                name="Salon energy",
                days=[DaikinDay(yesterday, evening)],
                gap_fill=DaikinGapFill(
                    daily_totals={d4.date(): 6.0, d3.date(): 24.0, d2.date(): 12.0},
                    total_statistic_id="daikin_local:a0b1c2d3e4f5_total",
                    fallback_share=1.0,
                    recent=(GapReferenceDay(yesterday.weekday(), evening, 12.0),),
                ),
            )
        ],
        now_utc=dt_util.as_utc(today - timedelta(seconds=1)),
    )
    await async_wait_recording_done(hass)

    rows = await _hour_rows(
        hass, stat, dt_util.as_utc(d4 - timedelta(days=1)), dt_util.as_utc(today)
    )
    assert rows[0] == (dt_util.as_utc(d4), 0.0)  # the series starts at day-4
    assert len(rows) == 4 * 24
    hours = _hours_by_start(rows)

    # Half of each day's total (yesterday's share), in yesterday's hours.
    assert _hours_of(hours, d4, 18) == [0.5] * 6
    assert _hours_of(hours, d3, 18) == [2.0] * 6
    assert _hours_of(hours, d2, 18) == [1.0] * 6
    assert _hours_of(hours, yesterday, 18) == [1.0] * 6
    assert rows[-1][1] == pytest.approx(3 + 12 + 6 + 6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("zone", "day", "rows_in_day"),
    [
        pytest.param("Asia/Kolkata", (2026, 12, 7), 24, id="half-hour-offset"),
        pytest.param("Europe/Paris", (2026, 10, 25), 25, id="clocks-back"),
        pytest.param("Europe/Paris", (2026, 3, 29), 23, id="clocks-forward"),
    ],
)
async def test_series_written_on_whole_utc_hours(
    recorder_mock, hass, zone, day, rows_in_day
) -> None:
    """The recorder accepts every row, and the sums keep one chain."""
    await hass.config.async_set_time_zone(zone)
    first = datetime(*day, tzinfo=dt_util.get_time_zone(zone))
    second = dt_util.start_of_local_day(first + timedelta(hours=36))
    stat = "daikin_local:a0b1c2d3e4f5_cool"
    sent = await DaikinStatisticsWriter(hass).async_write(
        [
            DaikinSeries(
                statistic_id=stat,
                name="Salon cool",
                days=[DaikinDay(first, [0.5] * 24), DaikinDay(second, [0.5] * 24)],
            )
        ],
        now_utc=dt_util.as_utc(second + timedelta(days=1)),
    )
    await async_wait_recording_done(hass)

    rows = await _hour_rows(
        hass,
        stat,
        dt_util.as_utc(first) - timedelta(hours=1),
        dt_util.as_utc(second) + timedelta(days=1),
    )
    assert sent == len(rows) == rows_in_day + 24
    starts = [start for start, _ in rows]
    assert all(start.minute == 0 for start in starts)
    assert all(b - a == timedelta(hours=1) for a, b in pairwise(starts))
    assert rows[rows_in_day - 1][1] == pytest.approx(12.0)  # first day complete
    assert rows[-1][1] == pytest.approx(24.0)


@pytest.mark.asyncio
async def test_statistic_names_follow_language_and_device_name(
    hass, enable_custom_integrations
) -> None:
    mac = "70:66:55:73:26:9a"
    entry = MockConfigEntry(domain=DOMAIN, unique_id=mac, title="192.0.2.10")
    entry.add_to_hass(hass)
    device = SimpleNamespace(mac=mac, values={"name": "Salon"})

    # Not registered yet: the unit's own name, not the host.
    assert adapter_display_name(hass, entry, device) == "Salon"
    registry = dr.async_get(hass)
    registered = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, mac)},
        name="Salon",
    )
    registry.async_update_device(registered.id, name_by_user="Séjour")
    assert adapter_display_name(hass, entry, device) == "Séjour"

    hass.config.language = "fr"
    labels = await async_statistic_labels(hass)
    assert daikin_statistic_name("Séjour", "cool", labels) == (
        "Séjour Énergie froid (horaire Daikin)"
    )
    hass.config.language = "en"
    labels = await async_statistic_labels(hass)
    assert daikin_statistic_name("Séjour", "total", labels, group="PAC_1") == (
        "Séjour Total energy of group PAC_1 (Daikin hourly)"
    )


@pytest.mark.asyncio
async def test_statistics_written_in_background_in_order(hass) -> None:
    """The update does not wait; snapshots are written one at a time.

    A snapshot still waiting is replaced by the newest one, and no write
    overlaps a history correction of the adapter.
    """
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "192.0.2.10"})
    entry.add_to_hass(hass)
    release = asyncio.Event()
    written: list[str] = []

    class SlowWriter:
        async def async_write(self, series, *, now_utc):
            assert coordinator._history_sync_lock.locked()
            await release.wait()
            written.append(series[0].name)
            return 1

    coordinator = object.__new__(DaikinCoordinator)
    coordinator.hass = hass
    coordinator.name = "salon"
    coordinator.config_entry = entry
    coordinator.device = SimpleNamespace(
        mac="a0b1c2d3e4f5", support_energy_consumption=True
    )
    coordinator._daikin_stats = SlowWriter()
    coordinator._daikin_day_guard = DaikinDayGuard()
    coordinator._daikin_stats_pending = None
    coordinator._daikin_stats_task = None
    coordinator._history_sync_lock = asyncio.Lock()

    snapshots = iter(["first", "second", "third"])

    def build(*_args, **_kwargs):
        return [DaikinSeries(statistic_id=SERIES, name=next(snapshots), days=[])]

    now = dt_util.utcnow()
    with (
        patch.object(coord_mod, "recorder_ready", return_value=True),
        patch.object(
            coord_mod, "async_group_total_plan", AsyncMock(return_value=(True, None))
        ),
        patch.object(
            coord_mod, "async_statistic_labels", AsyncMock(return_value={})
        ),
        patch.object(coord_mod, "build_daikin_series", build),
        patch.object(
            coord_mod, "async_update_switch_issue", AsyncMock()
        ) as switch_issue,
    ):
        for _ in range(3):
            await asyncio.wait_for(
                coordinator._async_schedule_daikin_statistics(now), timeout=1
            )
        assert written == []  # the update did not wait for the recorder
        guard = coordinator._daikin_day_guard
        assert guard.last_write_date == dt_util.as_local(now).date()
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    # "second" was still waiting when "third" came: the newest replaced it, and
    # it is written last. ("first" is written too: Home Assistant starts the
    # task eagerly, so it was already being written.)
    assert written[-1] == "third"
    assert "second" not in written
    assert switch_issue.await_count == len(written)
    assert coordinator._daikin_stats_task.done()
