"""Tests for ``custom_components.daikin_local.pure`` (no Home Assistant)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path
from string import Formatter
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
import voluptuous as vol

from tests.daikin_pure_loader import ensure_daikin_pure_and_const_loaded

ensure_daikin_pure_and_const_loaded()

from custom_components.daikin_local.const import (
    CONF_CONNECTION_TIMEOUT,
    CONF_ENERGY_GROUP_ID,
    CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER,
    CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES,
    CONF_HISTORY_HOURS_TO_CORRECT,
    CONF_HISTORY_SKIP_EXTRA_HOURS,
    CONF_POLL_INTERVAL_ENERGY_SEC,
    CONF_POLL_INTERVAL_SEC,
    CONF_POLL_INTERVAL_STATE_SEC,
    TIMEOUT_SEC,
)
from custom_components.daikin_local.pure import (
    ATTR_DAYS_AGO,
    DAIKIN_STATISTIC_LABELS,
    DaikinDay,
    DaikinDayGuard,
    GapReferenceDay,
    GapTarget,
    HourlyEnergySegment,
    PlannedLtsRow,
    StoredLtsRow,
    build_service_schema,
    changed_rows,
    connection_timeout_sec,
    coordinator_poll_interval_sec,
    daikin_day_utc_hours,
    daikin_hours_kwh,
    daikin_statistic_id,
    daikin_statistic_name,
    daily_states_match,
    domain_poll_intervals_sec,
    estimate_gap_days,
    format_target_temperature,
    group_has_master,
    history_auto_sync_deferred_by_grace,
    history_skip_hours_from_options,
    history_window_from_entry_and_overrides,
    lts_rechain_adjustment,
    main_climate_temperature_limits,
    monotonic_daily_energy,
    normalize_24_hours,
    plan_daikin_rows,
    plan_hourly_lts_rewrite,
    recent_completed_hours_by_local_date,
    restored_step_status,
    scale_hourly_profile,
    statistic_hour,
    step_status_extra_data,
    swap_device_consumption_stats,
    target_humidity_supported,
)

pytestmark = pytest.mark.local


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([], [0] * 24),
        ([1, 2, 3], [1, 2, 3] + [0] * 21),
        (list(range(24)), list(range(24))),
        (list(range(30)), list(range(24))),
    ],
)
def test_normalize_24_hours(values: list[int], expected: list[int]) -> None:
    assert normalize_24_hours(values) == expected
    assert len(values) in (0, 3, 24, 30)  # the input is left untouched


def test_group_has_master_true_when_one_entry_marked() -> None:
    master = SimpleNamespace(
        options={
            CONF_ENERGY_GROUP_ID: "pac1",
            CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER: True,
        }
    )
    slave = SimpleNamespace(
        options={
            CONF_ENERGY_GROUP_ID: "pac1",
            CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER: False,
        }
    )
    assert group_has_master([master, slave], "pac1") is True


def test_group_has_master_false_when_no_master() -> None:
    a = SimpleNamespace(
        options={
            CONF_ENERGY_GROUP_ID: "pac1",
            CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER: False,
        }
    )
    assert group_has_master([a], "pac1") is False


def test_group_has_master_false_for_blank_group() -> None:
    master = SimpleNamespace(
        options={
            CONF_ENERGY_GROUP_ID: "x",
            CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER: True,
        }
    )
    assert group_has_master([master], "") is False
    assert group_has_master([master], "   ") is False


def test_history_skip_hours_prefers_new_option() -> None:
    opts = {CONF_HISTORY_SKIP_EXTRA_HOURS: 2}
    assert history_skip_hours_from_options(opts) == 3


def test_history_skip_hours_defaults_to_one_extra_hour() -> None:
    assert history_skip_hours_from_options({}) == 2
    assert history_skip_hours_from_options({CONF_HISTORY_SKIP_EXTRA_HOURS: 0}) == 1


def test_history_window_override_disables_clamp() -> None:
    options = {
        CONF_HISTORY_SKIP_EXTRA_HOURS: 0,
        CONF_HISTORY_HOURS_TO_CORRECT: 5,
    }
    skip, correct, clamp = history_window_from_entry_and_overrides(
        options,
        history_skip_extra_hours=0,
        history_hours_to_correct=None,
    )
    assert clamp is False
    assert skip == 1
    assert correct == 5


def test_history_window_uses_entry_when_no_service_override() -> None:
    options = {
        CONF_HISTORY_SKIP_EXTRA_HOURS: 1,
        CONF_HISTORY_HOURS_TO_CORRECT: 3,
    }
    skip, correct, clamp = history_window_from_entry_and_overrides(
        options,
        history_skip_extra_hours=None,
        history_hours_to_correct=None,
    )
    assert clamp is True
    assert skip == 2
    assert correct == 3


def test_history_auto_sync_grace_defers_start_of_hour() -> None:
    t = datetime(2026, 4, 16, 14, 4, tzinfo=UTC)
    opts = {CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES: 10}
    assert history_auto_sync_deferred_by_grace(t, opts) is True
    t_ok = datetime(2026, 4, 16, 14, 10, 0, tzinfo=UTC)
    assert history_auto_sync_deferred_by_grace(t_ok, opts) is False


def test_history_auto_sync_grace_zero_never_defers() -> None:
    t = datetime(2026, 4, 16, 14, 0, tzinfo=UTC)
    assert history_auto_sync_deferred_by_grace(t, {}) is False


def test_connection_timeout_fallback() -> None:
    assert connection_timeout_sec({}, {}) == TIMEOUT_SEC


def test_connection_timeout_options_override_data() -> None:
    assert (
        connection_timeout_sec(
            {CONF_CONNECTION_TIMEOUT: 10},
            {CONF_CONNECTION_TIMEOUT: 99},
        )
        == 99
    )


def test_coordinator_poll_interval_fallback() -> None:
    assert coordinator_poll_interval_sec({}, {}) == TIMEOUT_SEC


def test_coordinator_poll_interval_from_data() -> None:
    assert coordinator_poll_interval_sec({CONF_POLL_INTERVAL_SEC: 60}, {}) == 60


def test_domain_poll_intervals_defaults() -> None:
    assert domain_poll_intervals_sec({}) == (900, 90)


def test_domain_poll_intervals_from_options() -> None:
    opts = {
        CONF_POLL_INTERVAL_STATE_SEC: 120,
        CONF_POLL_INTERVAL_ENERGY_SEC: 45,
    }
    assert domain_poll_intervals_sec(opts) == (120, 45)


def test_recent_completed_hours_mapping_fixed_now() -> None:
    tz = UTC
    now = datetime(2024, 6, 15, 14, 30, tzinfo=tz)
    m = recent_completed_hours_by_local_date(
        now,
        skip_hours=2,
        hours_to_correct=3,
        clamp=True,
    )
    day = now.date()
    hours = m.get(day, set())
    assert 12 in hours and 11 in hours and 10 in hours


def test_recent_completed_hours_zero_to_correct_yields_empty_when_no_backfill() -> None:
    now = datetime(2024, 6, 15, 14, 30, tzinfo=UTC)
    m = recent_completed_hours_by_local_date(
        now,
        skip_hours=2,
        hours_to_correct=0,
        clamp=True,
    )
    assert m == {}


def test_recent_completed_hours_zero_to_correct_with_extra_hour() -> None:
    now = datetime(2024, 6, 15, 14, 30, tzinfo=UTC)
    m = recent_completed_hours_by_local_date(
        now,
        include_extra_hour=True,
        skip_hours=2,
        hours_to_correct=0,
        clamp=True,
    )
    day = now.date()
    assert m.get(day, set()) == {12}


def test_service_schema_still_accepts_days_ago() -> None:
    """Ignored now, but older automations that pass it must keep working."""
    schema = build_service_schema(vol.Coerce(bool))
    assert schema({}) == {}
    assert schema({ATTR_DAYS_AGO: 1}) == {ATTR_DAYS_AGO: 1}
    with pytest.raises(vol.Invalid):
        schema({ATTR_DAYS_AGO: 2})


@pytest.mark.parametrize(
    ("hvac_mode", "expected_min", "expected_max"),
    [
        ("cool", 18.0, 32.0),
        ("heat", 10.0, 30.0),
        ("heat_cool", 16.0, 32.0),
        ("dry", 16.0, 32.0),
        ("fan_only", 16.0, 32.0),
        ("off", 16.0, 32.0),
    ],
)
def test_main_climate_temperature_limits(
    hvac_mode: str, expected_min: float, expected_max: float
) -> None:
    assert main_climate_temperature_limits(hvac_mode) == (expected_min, expected_max)


# --- setpoint formatting ---


@pytest.mark.parametrize(
    ("value", "step", "expected"),
    [
        (23.5, 0.5, "23.5"),
        (23.0, 0.5, "23"),
        (23.24, 0.5, "23"),
        (23.25, 0.5, "23.5"),  # half up, not banker's rounding
        (20, 0.5, "20"),
        (23.5, 1.0, "24"),  # same rounding as pydaikin's whole-degree fallback
        (22.5, 1.0, "23"),
        (22.4, 1.0, "22"),
        ("21.5", 0.5, "21.5"),
    ],
)
def test_format_target_temperature(value, step: float, expected: str) -> None:
    assert format_target_temperature(value, step) == expected


def test_format_target_temperature_rejects_non_numbers() -> None:
    with pytest.raises(ValueError):
        format_target_temperature("warm", 0.5)


# --- target humidity entity ---


@pytest.mark.parametrize(
    ("support_humidity", "support_target", "expected"),
    [
        (True, True, True),
        (True, False, False),
        (False, True, False),
        (False, False, False),
    ],
)
def test_target_humidity_supported(
    support_humidity: bool, support_target: bool, expected: bool
) -> None:
    device = SimpleNamespace(
        support_humidity=support_humidity, support_target_humidity=support_target
    )
    assert target_humidity_supported(device) is expected


def test_target_humidity_supported_while_mode_has_no_target() -> None:
    """Regression (pydaikin 2.22.1): shum=0 reads as None, the entity must stay."""
    device = SimpleNamespace(
        support_humidity=True, support_target_humidity=True, target_humidity=None
    )
    assert target_humidity_supported(device) is True


# --- learned setpoint step (restore state) ---


@pytest.mark.parametrize("status", ["confirmed", "inferred"])
def test_restored_step_status_same_firmware(status: str) -> None:
    saved = step_status_extra_data(status, "3_3_9")
    assert restored_step_status(saved, "3_3_9") == status


@pytest.mark.parametrize(
    ("saved", "firmware"),
    [
        (None, "3_3_9"),
        ({}, "3_3_9"),
        (step_status_extra_data("unknown", "3_3_9"), "3_3_9"),
        (step_status_extra_data("bogus", "3_3_9"), "3_3_9"),
        # learned on another firmware: learn again
        (step_status_extra_data("confirmed", "3_3_8"), "3_3_9"),
        (step_status_extra_data("inferred", "3_3_9"), None),
    ],
)
def test_restored_step_status_ignored(saved, firmware) -> None:
    assert restored_step_status(saved, firmware) is None


# --- daily counters / LTS rewrite planning -----------------------------------

_TZ = timezone(timedelta(hours=1))  # fixed local offset (no DST)
_DAY = datetime(2026, 12, 4, tzinfo=_TZ)


def _utc_hour(day: datetime, hour: int) -> datetime:
    return (day + timedelta(hours=hour)).astimezone(UTC)


def test_monotonic_daily_energy_ignores_glitch_drop() -> None:
    # Empty/truncated answer mid-day: keep the last value (no fake HA reset),
    # even when yesterday was a bigger day.
    assert monotonic_daily_energy(3.6, 12.0, 0.0, 12.0) == 3.6
    assert monotonic_daily_energy(3.6, 12.0, None, None) == 3.6
    assert monotonic_daily_energy(3.6, 12.0, 0.0, None) == 3.6
    assert monotonic_daily_energy(3.6, 12.0, 3.8, 12.0) == 3.8
    assert monotonic_daily_energy(None, None, 1.2, None) == 1.2


def test_monotonic_daily_energy_accepts_real_rollover() -> None:
    # After midnight, "yesterday" changed and holds what "today" was.
    assert monotonic_daily_energy(11.9, 8.0, 0.1, 12.0) == 0.1
    # Same after a restart (previous yesterday unknown).
    assert monotonic_daily_energy(11.9, None, 0.1, 12.0) == 0.1
    # Yesterday changed but to an unrelated value: not a rollover.
    assert monotonic_daily_energy(11.9, 8.0, 0.1, 3.0) == 11.9
    # Two identical days in a row: the local date change proves the shift.
    assert monotonic_daily_energy(11.9, 12.0, 0.1, 12.0) == 11.9
    assert (
        monotonic_daily_energy(11.9, 12.0, 0.1, 12.0, local_day_changed=True) == 0.1
    )


def test_daily_states_match_tolerates_poll_lag_only() -> None:
    assert daily_states_match(3.6, 3.9)
    assert daily_states_match(20.0, 24.0)
    assert not daily_states_match(0.2, 11.9)


def test_lts_plan_rewrites_window_and_continues_stored_level() -> None:
    deltas = [3] * 24  # 0.3 kWh every hour (Daikin buckets)
    # Hours 0..8 rewritten earlier: level 1000.0 (sum = 1000 + state).
    existing = {
        _utc_hour(_DAY, h): StoredLtsRow(1000.0 + 0.3 * (h + 1), 0.3 * (h + 1))
        for h in range(9)
    }
    # Hours 9..11 compiled by the recorder from a drifted chain (+38 kWh).
    for h in (9, 10, 11):
        existing[_utc_hour(_DAY, h)] = StoredLtsRow(1038.0 + 0.3 * (h + 1), 0.3 * (h + 1))
    plan = plan_hourly_lts_rewrite(
        [HourlyEnergySegment(_DAY, deltas, {9, 10, 11})],
        existing=existing,
        sum_before_first_day=1000.0,
        now_utc=_utc_hour(_DAY, 13),
        insert_missing=False,
    )
    assert [r.start for r in plan.rows] == [_utc_hour(_DAY, h) for h in (9, 10, 11)]
    assert plan.anchor_sum == pytest.approx(1002.7)
    assert [r.sum for r in plan.rows] == pytest.approx([1003.0, 1003.3, 1003.6])
    assert [r.state for r in plan.rows] == pytest.approx([3.0, 3.3, 3.6])
    assert all(r.last_reset == _DAY for r in plan.rows)
    assert not plan.latest_target_pending

    # Recorder's 5-minute chain at 11:55 still has the drifted level.
    gap = lts_rechain_adjustment(plan.rows[-1], StoredLtsRow(1038.0 + 3.5, 3.5))
    assert gap == pytest.approx(-38.0)


def test_lts_lag_moves_to_its_hour_without_any_rechain() -> None:
    """HA saw 0.2 kWh of hour 10 only at the 11:0x poll: no shift needed."""
    deltas = [0] * 24
    deltas[10] = 5  # Daikin: 0.5 kWh consumed during 10:00-11:00
    level = 500.0
    existing = {_utc_hour(_DAY, h): StoredLtsRow(level, 0.0) for h in range(10)}
    existing[_utc_hour(_DAY, 10)] = StoredLtsRow(level + 0.3, 0.3)  # HA: 0.3
    plan = plan_hourly_lts_rewrite(
        [HourlyEnergySegment(_DAY, deltas, {10})],
        existing=existing,
        sum_before_first_day=level,
        now_utc=_utc_hour(_DAY, 11),
        insert_missing=False,
    )
    assert [r.sum for r in plan.rows] == pytest.approx([level + 0.5])
    # Recorder's last 5-minute row of 10:xx: state 0.3, same level as ours.
    assert lts_rechain_adjustment(plan.rows[-1], StoredLtsRow(level + 0.3, 0.3)) is None


def test_lts_plan_absorbs_lag_of_recorder_row_before_window() -> None:
    """Row before the window compiled by HA with lag: continue its level."""
    deltas = [0] * 24
    deltas[8] = 4
    deltas[9] = 2
    existing = {_utc_hour(_DAY, h): StoredLtsRow(100.0, 0.0) for h in range(8)}
    # HA saw only 0.3 of hour 8's 0.4 kWh by 09:00.
    existing[_utc_hour(_DAY, 8)] = StoredLtsRow(100.3, 0.3)
    existing[_utc_hour(_DAY, 9)] = StoredLtsRow(100.6, 0.6)
    plan = plan_hourly_lts_rewrite(
        [HourlyEnergySegment(_DAY, deltas, {9})],
        existing=existing,
        sum_before_first_day=100.0,
        now_utc=_utc_hour(_DAY, 11),
        insert_missing=False,
    )
    # Level 100.0 kept: hour 9 = 0.2 own + 0.1 late part of hour 8; total kept.
    assert [r.sum for r in plan.rows] == pytest.approx([100.6])
    assert [r.state for r in plan.rows] == pytest.approx([0.6])


def test_lts_plan_window_across_midnight_is_one_chain() -> None:
    yesterday = _DAY - timedelta(days=1)
    existing = {
        _utc_hour(yesterday, h): StoredLtsRow(10.0 + 0.1 * (h + 1), 0.1 * (h + 1))
        for h in range(22)
    }
    existing[_utc_hour(yesterday, 22)] = StoredLtsRow(99.0, 2.3)  # drifted
    existing[_utc_hour(yesterday, 23)] = StoredLtsRow(99.1, 2.4)  # drifted
    existing[_utc_hour(_DAY, 0)] = StoredLtsRow(99.5, 0.4)  # drifted
    plan = plan_hourly_lts_rewrite(
        [
            HourlyEnergySegment(_DAY, [5] * 24, {0}),
            HourlyEnergySegment(yesterday, [1] * 24, {22, 23}),
        ],
        existing=existing,
        sum_before_first_day=10.0,
        now_utc=_utc_hour(_DAY, 2),
        insert_missing=False,
    )
    starts = [r.start for r in plan.rows]
    assert starts == [
        _utc_hour(yesterday, 22),
        _utc_hour(yesterday, 23),
        _utc_hour(_DAY, 0),
    ]
    assert [r.sum for r in plan.rows] == pytest.approx([12.3, 12.4, 12.9])
    # Midnight reset of ``state`` with the new day's last_reset.
    assert [r.state for r in plan.rows] == pytest.approx([2.3, 2.4, 0.5])
    assert plan.rows[-1].last_reset == _DAY


def test_lts_plan_reports_latest_hour_not_compiled_yet() -> None:
    existing = {_utc_hour(_DAY, h): StoredLtsRow(float(h), None) for h in range(10)}
    seg = HourlyEnergySegment(_DAY, [10] * 24, {9, 10})
    kwargs = {
        "existing": existing,
        "sum_before_first_day": None,
        "now_utc": _utc_hour(_DAY, 11),
    }
    plan = plan_hourly_lts_rewrite([seg], insert_missing=False, **kwargs)
    assert [r.start for r in plan.rows] == [_utc_hour(_DAY, 9)]
    assert plan.skipped_no_row == 1
    assert plan.latest_target_pending
    # Row before the window has no state: sum-anchored (8.0 + 1.0).
    assert plan.rows[0].sum == pytest.approx(9.0)

    plan = plan_hourly_lts_rewrite([seg], insert_missing=True, **kwargs)
    assert [r.sum for r in plan.rows] == pytest.approx([9.0, 10.0])
    assert not plan.latest_target_pending


def test_lts_rechain_skips_other_counter_cycle() -> None:
    row = PlannedLtsRow(
        start=_utc_hour(_DAY, 23), state=11.9, sum=511.9, last_reset=_DAY
    )
    # Device already reset (clock ahead): not comparable, do not shift.
    assert lts_rechain_adjustment(row, StoredLtsRow(512.0, 0.1)) is None
    assert lts_rechain_adjustment(row, None) is None
    assert lts_rechain_adjustment(row, StoredLtsRow(512.0, None)) is None


def test_lts_plan_ignores_future_hours() -> None:
    plan = plan_hourly_lts_rewrite(
        [HourlyEnergySegment(_DAY, [1] * 24, None)],
        existing={},
        sum_before_first_day=0.0,
        now_utc=_utc_hour(_DAY, 2),
        insert_missing=True,
    )
    assert [r.start for r in plan.rows] == [_utc_hour(_DAY, h) for h in range(3)]


# --- Daikin hourly statistics -------------------------------------------------


def test_daikin_statistic_id_is_valid_slug() -> None:
    assert daikin_statistic_id("daikin_local", "A0:B1:C2:D3:E4:F5", "energy") == (
        "daikin_local:a0b1c2d3e4f5_energy"
    )


def test_daikin_hours_kwh_pads_and_converts() -> None:
    assert daikin_hours_kwh([]) is None
    hours = daikin_hours_kwh([1, 2, 3])
    assert hours is not None
    assert len(hours) == 24
    assert hours[:4] == pytest.approx([0.1, 0.2, 0.3, 0.0])


def test_scale_hourly_profile_matches_daily_total() -> None:
    profile = [0.0] * 24
    profile[8] = 1.0
    profile[9] = 3.0
    scaled = scale_hourly_profile(profile, 4.4, 24)
    assert sum(scaled) == pytest.approx(4.4)
    assert scaled[8] == pytest.approx(1.1)
    assert scaled[9] == pytest.approx(3.3)
    # No cool/heat at all: standby spread over the elapsed hours.
    flat = scale_hourly_profile([0.0] * 24, 0.6, 3)
    assert flat[:4] == pytest.approx([0.2, 0.2, 0.2, 0.0])
    # No daily total: profile as is (only elapsed hours).
    assert scale_hourly_profile(profile, None, 9)[8:10] == pytest.approx([1.0, 0.0])


def test_plan_daikin_rows_continues_anchor_over_two_days() -> None:
    yesterday = _DAY - timedelta(days=1)
    rows = plan_daikin_rows(
        [
            DaikinDay(_DAY, [0.5] * 24),
            DaikinDay(yesterday, [0.1] * 24),
        ],
        anchor_sum=100.0,
        now_utc=_utc_hour(_DAY, 2),
    )
    assert len(rows) == 24 + 3  # yesterday + today 00:00..02:00 (current hour)
    assert rows[0].start == _utc_hour(yesterday, 0)
    assert rows[0].sum == pytest.approx(100.1)
    assert rows[23].sum == pytest.approx(102.4)
    assert rows[23].state == pytest.approx(2.4)
    assert rows[24].state == pytest.approx(0.5)
    assert rows[24].last_reset == _DAY
    assert rows[-1].sum == pytest.approx(103.9)


def test_changed_rows_only_returns_moved_hours() -> None:
    rows = plan_daikin_rows(
        [DaikinDay(_DAY, [0.1] * 24)], anchor_sum=0.0, now_utc=_utc_hour(_DAY, 3)
    )
    written = {r.start: (r.sum, r.state) for r in rows}
    assert changed_rows(rows, written) == []
    later = [0.1] * 24
    later[2] = 0.3  # late bucket: hour 2 and everything after moves
    rows2 = plan_daikin_rows(
        [DaikinDay(_DAY, later)], anchor_sum=0.0, now_utc=_utc_hour(_DAY, 3)
    )
    assert [r.start for r in changed_rows(rows2, written)] == [
        _utc_hour(_DAY, 2),
        _utc_hour(_DAY, 3),
    ]


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        pytest.skip("no time zone database (pip install tzdata)")


def _hours_of(day: datetime, hourly: list[float]) -> list[tuple[datetime, float]]:
    return [
        (start, round(kwh, 6))
        for start, kwh in daikin_day_utc_hours(DaikinDay(day, hourly))
    ]


def test_statistic_hour_rounds_up_to_a_whole_utc_hour() -> None:
    assert statistic_hour(_DAY) == datetime(2026, 12, 3, 23, tzinfo=UTC)
    kolkata = datetime(2026, 12, 8, tzinfo=_zone("Asia/Kolkata"))  # 18:30Z
    assert statistic_hour(kolkata) == datetime(2026, 12, 7, 19, tzinfo=UTC)
    kathmandu = datetime(2026, 12, 8, tzinfo=_zone("Asia/Kathmandu"))  # 18:15Z
    assert statistic_hour(kathmandu) == datetime(2026, 12, 7, 19, tzinfo=UTC)


def test_daikin_day_in_a_half_hour_zone_books_whole_hours() -> None:
    """The recorder refuses rows that do not start on a whole hour."""
    day = datetime(2026, 12, 8, tzinfo=_zone("Asia/Kolkata"))
    hours = _hours_of(day, [float(h) for h in range(24)])
    assert len(hours) == 24
    assert all(start.minute == 0 for start, _ in hours)
    # Each local hour on the next whole UTC hour: 00:00 local -> 19:00Z.
    assert hours[0] == (datetime(2026, 12, 7, 19, tzinfo=UTC), 0.0)
    assert hours[-1] == (datetime(2026, 12, 8, 18, tzinfo=UTC), 23.0)
    # The next day continues on the following hour.
    next_day = _hours_of(day + timedelta(days=1), [1.0] * 24)
    assert next_day[0][0] == hours[-1][0] + timedelta(hours=1)


def test_daikin_day_clocks_back_splits_the_repeated_hour() -> None:
    """Paris, 25 Oct 2026: 02:00-03:00 happens twice (00:00Z and 01:00Z)."""
    day = datetime(2026, 10, 25, tzinfo=_zone("Europe/Paris"))
    hourly = [0.1] * 24
    hourly[2] = 0.5  # Daikin's 02:00 bucket holds both real hours
    hours = _hours_of(day, hourly)
    assert len(hours) == 25
    by_start = dict(hours)
    assert by_start[datetime(2026, 10, 25, 0, tzinfo=UTC)] == 0.25
    assert by_start[datetime(2026, 10, 25, 1, tzinfo=UTC)] == 0.25
    assert [b - a for (a, _), (b, _) in pairwise(hours)] == [timedelta(hours=1)] * 24
    assert sum(kwh for _, kwh in hours) == pytest.approx(sum(hourly))


def test_daikin_day_clocks_forward_joins_the_skipped_hour() -> None:
    """Paris, 29 Mar 2026: 02:00-03:00 does not exist."""
    day = datetime(2026, 3, 29, tzinfo=_zone("Europe/Paris"))
    hourly = [0.1] * 24
    hourly[2] = 0.3
    hours = _hours_of(day, hourly)
    assert len(hours) == 23
    # 01:00Z holds 03:00-04:00 local, and the skipped bucket if Daikin has one.
    assert dict(hours)[datetime(2026, 3, 29, 1, tzinfo=UTC)] == pytest.approx(0.4)
    assert sum(kwh for _, kwh in hours) == pytest.approx(sum(hourly))


def test_plan_daikin_rows_across_clocks_back_keeps_one_chain() -> None:
    day = datetime(2026, 10, 25, tzinfo=_zone("Europe/Paris"))
    rows = plan_daikin_rows(
        [DaikinDay(day, [0.2] * 24)],
        anchor_sum=10.0,
        now_utc=datetime(2026, 10, 26, tzinfo=UTC),
    )
    assert len(rows) == 25
    assert rows[-1].sum == pytest.approx(10.0 + 0.2 * 24)
    assert all(b.sum >= a.sum for a, b in pairwise(rows))


def test_daikin_statistic_name() -> None:
    assert daikin_statistic_name("Salon", "cool") == (
        "Salon Cooling energy (Daikin hourly)"
    )
    # "Daikin" is not repeated when the device name already says it.
    assert daikin_statistic_name("Daikin Salon", "energy") == (
        "Daikin Salon Cooling + heating energy (hourly)"
    )
    # No leading space without a device name.
    assert daikin_statistic_name("", "heat") == "Heating energy (Daikin hourly)"
    assert daikin_statistic_name(None, "total") == "Total energy (Daikin hourly)"
    # In an energy group the total says whose total it is.
    assert daikin_statistic_name("Salon", "total", group="PAC_1") == (
        "Salon Total energy of group PAC_1 (Daikin hourly)"
    )
    assert daikin_statistic_name("Salon", "cool", group="PAC_1") == (
        "Salon Cooling energy (Daikin hourly)"
    )
    french = {
        "statistic_name": "{device} {kind} (horaire Daikin)",
        "statistic_kind_cool": "Énergie froid",
        "statistic_kind_group_total": "Énergie totale du groupe {group}",
    }
    assert daikin_statistic_name("Salon", "cool", french) == (
        "Salon Énergie froid (horaire Daikin)"
    )
    assert daikin_statistic_name("Salon", "total", french, group="PAC_1") == (
        "Salon Énergie totale du groupe PAC_1 (horaire Daikin)"
    )
    # A broken translation falls back to English instead of failing.
    broken = {"statistic_name": "{device} {unknown}"}
    assert daikin_statistic_name("Salon", "cool", broken) == (
        "Salon Cooling energy (Daikin hourly)"
    )


def test_statistic_labels_match_the_english_translations() -> None:
    root = Path(__file__).parents[1] / "custom_components" / "daikin_local"
    for path in (root / "strings.json", root / "translations" / "en.json"):
        common = json.loads(path.read_text(encoding="utf-8"))["common"]
        assert common == DAIKIN_STATISTIC_LABELS, path
    french = json.loads(
        (root / "translations" / "fr.json").read_text(encoding="utf-8")
    )["common"]
    assert french.keys() == DAIKIN_STATISTIC_LABELS.keys()

    # A wrong placeholder would silently fall back to English.
    def placeholders(text: str) -> set[str]:
        return {field for _, field, _, _ in Formatter().parse(text) if field}

    for key, english in DAIKIN_STATISTIC_LABELS.items():
        assert placeholders(french[key]) == placeholders(english), key


def _local(hour: int, minute: int = 0, day: int = 4) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=_TZ)


def test_day_guard_blackout_and_device_late() -> None:
    guard = DaikinDayGuard()
    assert guard.ok_to_write(_local(22), 9.0, ("a",))
    guard.mark_written(_local(22))
    assert not guard.ok_to_write(_local(23, 55), 9.5, ("a",))  # blackout
    assert not guard.ok_to_write(_local(0, 5, day=5), 9.6, ("a",))  # blackout
    # New local day, device has not shifted yet (same "yesterday", growing).
    assert not guard.ok_to_write(_local(0, 20, day=5), 9.6, ("a",))
    # The device shifts: "today" restarts, "yesterday" changes.
    assert guard.ok_to_write(_local(0, 25, day=5), 0.1, ("b",))


def test_day_guard_shift_in_blackout_counts() -> None:
    guard = DaikinDayGuard()
    assert guard.ok_to_write(_local(22), 9.0, ("a",))
    guard.mark_written(_local(22))
    assert not guard.ok_to_write(_local(0, 2, day=5), 0.0, ("b",))
    assert guard.ok_to_write(_local(0, 15, day=5), 0.1, ("b",))


def test_day_guard_identical_days_timeout() -> None:
    guard = DaikinDayGuard()
    assert guard.ok_to_write(_local(22), 0.0, ("z",))
    guard.mark_written(_local(22))
    assert not guard.ok_to_write(_local(0, 30, day=5), 0.0, ("z",))
    assert guard.ok_to_write(_local(1, 0, day=5), 0.0, ("z",))


def test_day_guard_device_ahead_blocks_until_local_midnight() -> None:
    guard = DaikinDayGuard()
    assert guard.ok_to_write(_local(21), 9.0, ("a",))
    guard.mark_written(_local(21))
    # Device clock 30 min ahead: its "today" restarts at 23:30 local.
    assert not guard.ok_to_write(_local(23, 30), 0.0, ("b",))
    assert not guard.ok_to_write(_local(23, 40), 0.1, ("b",))
    assert guard.ok_to_write(_local(0, 15, day=5), 0.2, ("b",))


def test_swap_device_consumption_stats() -> None:
    items = [
        {"stat_consumption": "sensor.salon_energy"},
        {"stat_consumption": "sensor.chambre_energy", "name": "Chambre"},
        {"stat_consumption": "sensor.prise", "included_in_stat": "sensor.salon_energy"},
        {"stat_consumption": "daikin_local:bb_energy"},
        {"stat_consumption": "sensor.bureau_energy"},
    ]
    mapping = {
        "sensor.salon_energy": "daikin_local:aa_energy",
        "sensor.chambre_energy": "daikin_local:cc_energy",
        "sensor.bureau_energy": "daikin_local:bb_energy",  # already present
        "sensor.absent": "daikin_local:dd_energy",
    }
    new, swapped, skipped = swap_device_consumption_stats(items, mapping)
    assert swapped == [
        ("sensor.salon_energy", "daikin_local:aa_energy"),
        ("sensor.chambre_energy", "daikin_local:cc_energy"),
    ]
    assert skipped == ["sensor.bureau_energy"]
    assert new[0] == {"stat_consumption": "daikin_local:aa_energy"}
    assert new[1] == {"stat_consumption": "daikin_local:cc_energy", "name": "Chambre"}
    assert new[2]["included_in_stat"] == "daikin_local:aa_energy"
    assert new[4] == {"stat_consumption": "sensor.bureau_energy"}
    assert items[0] == {"stat_consumption": "sensor.salon_energy"}  # input untouched


def test_day_guard_midday_glitch_does_not_block() -> None:
    guard = DaikinDayGuard()
    assert guard.ok_to_write(_local(10), 5.0, ("a",))
    guard.mark_written(_local(10))
    # Truncated answer at noon: not a day shift.
    assert guard.ok_to_write(_local(12), 1.0, ("a",))
    assert guard.ok_to_write(_local(12, 5), 5.2, ("a",))


# --- Gap filling (days missed while Home Assistant was down) ---------------

# 2026-12-02 is a Wednesday.
_GAP_DAY = datetime(2026, 12, 2, tzinfo=_TZ)
_EVENING = [0.0] * 18 + [1.0] * 6  # 6 kWh, 18:00-24:00
_FLAT = [0.25] * 24  # 6 kWh


def _ref(weekday: int, hours: list[float], total: float | None) -> GapReferenceDay:
    return GapReferenceDay(weekday=weekday, hourly_kwh=hours, total_kwh=total)


def test_gap_day_follows_same_weekday_share_and_profile() -> None:
    refs = [
        _ref(2, _EVENING, 12.0),  # Wednesdays: this series is half the total
        _ref(2, _EVENING, 12.0),
        _ref(3, _FLAT, 6.0),  # other days: all of it, flat
    ]
    (day,) = estimate_gap_days([GapTarget(_GAP_DAY, 10.0)], refs, is_total=False)
    assert day.day_start == _GAP_DAY
    assert sum(day.hourly_kwh) == pytest.approx(5.0, abs=1e-3)
    assert day.hourly_kwh[:18] == [0.0] * 18
    assert day.hourly_kwh[18:] == pytest.approx([5.0 / 6] * 6, abs=1e-4)


def test_gap_day_falls_back_to_any_reference_day() -> None:
    refs = [_ref(4, _FLAT, 12.0)]
    (day,) = estimate_gap_days([GapTarget(_GAP_DAY, 10.0)], refs, is_total=False)
    assert day.hourly_kwh == pytest.approx([5.0 / 24] * 24, abs=1e-4)


def test_gap_day_without_reference_spreads_its_share_evenly() -> None:
    target = [GapTarget(_GAP_DAY, 12.0)]
    (day,) = estimate_gap_days(target, [], is_total=False, fallback_share=0.5)
    assert day.hourly_kwh == pytest.approx([0.25] * 24, abs=1e-4)
    (total,) = estimate_gap_days(target, [], is_total=True)
    assert total.hourly_kwh == pytest.approx([0.5] * 24, abs=1e-4)
    # Partly recorded: the rest of its share over the missing hours.
    (partial,) = estimate_gap_days(
        [GapTarget(_GAP_DAY, 12.0, known_hours=12, known_kwh=2.0)],
        [],
        is_total=False,
        fallback_share=0.5,
    )
    assert partial.hourly_kwh[12:] == pytest.approx([4.0 / 12] * 12, abs=1e-4)
    # No share given: nothing is made up.
    assert estimate_gap_days(target, [], is_total=False) == []


def test_total_gap_day_uses_known_total_and_profile() -> None:
    refs = [_ref(2, _EVENING, 6.0)]
    (day,) = estimate_gap_days([GapTarget(_GAP_DAY, 9.0)], refs, is_total=True)
    assert sum(day.hourly_kwh) == pytest.approx(9.0, abs=1e-3)
    assert day.hourly_kwh[18:] == pytest.approx([1.5] * 6)


def test_partly_recorded_day_only_gets_the_rest() -> None:
    refs = [_ref(2, _FLAT, 6.0)]
    (day,) = estimate_gap_days(
        [GapTarget(_GAP_DAY, 6.0, known_hours=12, known_kwh=4.0)], refs, is_total=False
    )
    assert day.hourly_kwh[0] == 4.0  # existing hours, not rewritten
    assert day.hourly_kwh[1:12] == [0.0] * 11
    assert day.hourly_kwh[12:] == pytest.approx([2.0 / 12] * 12, abs=1e-4)
    # Already more than the day's share: nothing left to spread.
    (over,) = estimate_gap_days(
        [GapTarget(_GAP_DAY, 3.0, known_hours=12, known_kwh=4.0)], refs, is_total=False
    )
    assert over.hourly_kwh[12:] == [0.0] * 12


def test_unit_off_on_equivalent_days_gives_zero() -> None:
    refs = [_ref(2, [0.0] * 24, 4.0), _ref(3, _FLAT, 6.0)]
    (day,) = estimate_gap_days([GapTarget(_GAP_DAY, 5.0)], refs, is_total=False)
    assert sum(day.hourly_kwh) == 0.0
