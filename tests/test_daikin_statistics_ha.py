"""Daikin hourly statistics against the real recorder and Energy manager.

Runs on both CI harnesses (Home Assistant 2026.11 floor and latest).
"""

from __future__ import annotations

from datetime import timedelta

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant")

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    StatisticData,
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.util import dt as dt_util
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.daikin_local.external_statistics import (
    DaikinSeries,
    DaikinStatisticsWriter,
    async_existing_statistic_ids,
    async_swap_energy_dashboard,
)
from custom_components.daikin_local.pure import DaikinDay

pytestmark = pytest.mark.requires_ha

SENSOR = "sensor.salon_energy"
SERIES = "daikin_local:a0b1c2d3e4f5_energy"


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


async def _seed_sensor_history(hass, day_start) -> None:
    """24 hours of sensor statistics, sum 11..34 (1 kWh per hour)."""
    metadata = StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=None,
        source="recorder",
        statistic_id=SENSOR,
        unit_class="energy",
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    )
    async_import_statistics(
        hass,
        metadata,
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
    from homeassistant.components.energy.data import async_get_manager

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
    from types import SimpleNamespace

    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.daikin_local.const import ATTR_ENERGY_TODAY, DOMAIN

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
    from homeassistant.components.energy.data import async_get_manager
    from homeassistant.helpers import issue_registry as ir

    from custom_components.daikin_local.const import DOMAIN
    from custom_components.daikin_local.external_statistics import (
        ISSUE_SWITCH_ENERGY_DASHBOARD,
        async_update_switch_issue,
    )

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
    from homeassistant.components.energy.data import async_get_manager
    from homeassistant.helpers import issue_registry as ir

    from custom_components.daikin_local.const import DOMAIN
    from custom_components.daikin_local.external_statistics import (
        ISSUE_SWITCH_ENERGY_DASHBOARD,
        async_update_switch_issue,
    )
    from custom_components.daikin_local.repairs import async_create_fix_flow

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
    if not isinstance(getattr(type(flow), "issue_id", None), property):
        # Older cores: the flow manager sets the attribute itself.
        flow.issue_id = ISSUE_SWITCH_ENERGY_DASHBOARD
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
    from homeassistant.components.energy.data import async_get_manager

    manager = await async_get_manager(hass)
    await manager.async_update(
        {"energy_sources": [], "device_consumption": [{"stat_consumption": stat}]}
    )


@pytest.mark.asyncio
async def test_history_sync_pauses_while_dashboard_uses_series(hass) -> None:
    from types import SimpleNamespace

    from custom_components.daikin_local import coordinator as mod
    from custom_components.daikin_local.external_statistics import (
        async_energy_dashboard_uses_series,
    )

    mac = "70:66:55:73:26:9A"
    coordinator = object.__new__(mod.DaikinCoordinator)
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
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.daikin_local.const import DOMAIN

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
