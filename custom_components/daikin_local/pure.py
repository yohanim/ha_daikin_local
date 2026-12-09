"""Pure helpers with no Home Assistant imports (unit-testable on any OS / venv).

Runtime code reuses these from ``services`` and ``coordinator`` so behaviour
stays single-sourced.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import voluptuous as vol

from .const import (
    CONF_CONNECTION_TIMEOUT,
    CONF_ENERGY_GROUP_ID,
    CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER,
    CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES,
    CONF_HISTORY_HOURS_TO_CORRECT,
    CONF_HISTORY_SKIP_EXTRA_HOURS,
    CONF_INSERT_MISSING,
    CONF_POLL_INTERVAL_ENERGY_SEC,
    CONF_POLL_INTERVAL_SEC,
    CONF_POLL_INTERVAL_STATE_SEC,
    DEFAULT_POLL_INTERVAL_ENERGY_SEC,
    DEFAULT_POLL_INTERVAL_STATE_SEC,
    TIMEOUT_SEC,
)

# Service data field names (aligned with ``services.py`` / Home Assistant).
ATTR_DAYS_AGO = "days_ago"
ATTR_ENTITY_ID = "entity_id"


def energy_group(entry: Any) -> str:
    """The entry's energy group id ("" when it belongs to none)."""
    return (entry.options.get(CONF_ENERGY_GROUP_ID) or "").strip()


def is_group_master(entry: Any) -> bool:
    """True if the entry carries its energy group's total."""
    return bool(entry.options.get(CONF_ENERGY_GROUP_TOTAL_HISTORY_MASTER, False))


def group_has_master(entries: list[Any], group: str) -> bool:
    """True if some entry marks itself master for this non-empty group id."""
    g = group.strip()
    if not g:
        return False
    return any(energy_group(e) == g and is_group_master(e) for e in entries)


def recent_completed_hours_by_local_date(
    now_local: datetime,
    *,
    include_extra_hour: bool = False,
    skip_hours: int = 2,
    hours_to_correct: int = 3,
    clamp: bool = True,
) -> dict[date, set[int]]:
    """Hour indices for completed local hours to (re)inject.

    ``now_local`` must be timezone-aware (e.g. from HA ``as_local(utcnow())``).
    """
    if clamp:
        skip_hours = max(1, int(skip_hours))
        hours_to_correct = max(0, int(hours_to_correct))
    else:
        skip_hours = int(skip_hours)
        hours_to_correct = int(hours_to_correct)

    mapping: dict[date, set[int]] = {}
    extra = 1 if include_extra_hour else 0
    for i in range(hours_to_correct + extra):
        t = now_local - timedelta(hours=skip_hours + i)
        mapping.setdefault(t.date(), set()).add(t.hour)
    return mapping


def history_skip_hours_from_options(options: dict) -> int:
    """Compute total hours to skip (includes current hour)."""
    if CONF_HISTORY_SKIP_EXTRA_HOURS in options:
        extra = int(options.get(CONF_HISTORY_SKIP_EXTRA_HOURS) or 0)
        return max(1, 1 + extra)

    legacy_total = int(options.get("history_skip_hours") or 2)
    return max(1, legacy_total)


def history_window_from_entry_and_overrides(
    options: dict,
    *,
    history_skip_extra_hours: int | None,
    history_hours_to_correct: int | None,
) -> tuple[int, int, bool]:
    """Return ``(skip_hours, hours_to_correct, clamp)`` for history imports."""
    override = (
        history_skip_extra_hours is not None or history_hours_to_correct is not None
    )
    clamp = not override
    if history_skip_extra_hours is not None:
        skip_hours = 1 + int(history_skip_extra_hours)
    else:
        skip_hours = history_skip_hours_from_options(options)
    if history_hours_to_correct is not None:
        hours_to_correct = int(history_hours_to_correct)
    else:
        hours_to_correct = int(options.get(CONF_HISTORY_HOURS_TO_CORRECT, 3))
    return skip_hours, hours_to_correct, clamp


def history_auto_sync_deferred_by_grace(
    now_local: datetime, options: dict
) -> bool:
    """Return True if auto history sync should wait (start-of-hour grace period)."""
    raw = options.get(CONF_HISTORY_AUTO_SYNC_GRACE_MINUTES, 0)
    try:
        grace = max(0, min(59, int(raw)))
    except (TypeError, ValueError):
        grace = 0
    if grace <= 0:
        return False
    return now_local.minute < grace


def connection_timeout_sec(entry_data: dict, entry_options: dict) -> int:
    """HTTP request timeout (seconds): options override data when set."""
    return (
        entry_options.get(CONF_CONNECTION_TIMEOUT)
        or entry_data.get(CONF_CONNECTION_TIMEOUT)
        or TIMEOUT_SEC
    )


def coordinator_poll_interval_sec(entry_data: dict, entry_options: dict) -> int:
    """Coordinator tick when not using BRP069 energy cadence (seconds)."""
    return (
        entry_options.get(CONF_POLL_INTERVAL_SEC)
        or entry_data.get(CONF_POLL_INTERVAL_SEC)
        or TIMEOUT_SEC
    )


def domain_poll_intervals_sec(entry_options: dict) -> tuple[int, int]:
    """Return ``(state_interval_s, energy_interval_s)`` for BRP069 domain polling."""
    state_s = int(
        entry_options.get(CONF_POLL_INTERVAL_STATE_SEC)
        or DEFAULT_POLL_INTERVAL_STATE_SEC
    )
    energy_s = int(
        entry_options.get(CONF_POLL_INTERVAL_ENERGY_SEC)
        or DEFAULT_POLL_INTERVAL_ENERGY_SEC
    )
    return state_s, energy_s


def format_communication_error(err: Exception) -> str:
    """Human-readable exception detail for logs (pydaikin / aiohttp often differ)."""
    name = type(err).__name__
    msg = str(err).strip()
    if msg:
        return f"{name}: {msg}"
    return f"{name}: {err!r}"


def poll_error_translation_error(err: Exception, *, is_daikin_exception: bool) -> str:
    """Placeholder ``error`` for coordinator ``error_communicating`` translations."""
    if is_daikin_exception:
        return str(err)
    return format_communication_error(err)


def poll_failure_cooldown_seconds(consecutive_failures: int) -> int:
    """Backoff seconds after a failed coordinator poll (capped at 300)."""
    return min(300, 30 * consecutive_failures)


def should_serve_cached_poll_data(
    *,
    has_cached_data: bool,
    consecutive_failures: int,
    max_transient_failures: int = 3,
) -> bool:
    """True when transient failures should return cached coordinator data."""
    return has_cached_data and consecutive_failures <= max_transient_failures


# Raise the "device unreachable" repair issue once polls have failed without a
# single success for this long (transient Wi-Fi drops stay silent).
UNREACHABLE_ISSUE_AFTER = timedelta(minutes=30)


def unreachable_issue_due(
    failing_since: datetime | None,
    now: datetime,
    *,
    threshold: timedelta = UNREACHABLE_ISSUE_AFTER,
) -> bool:
    """True when polls have been failing continuously for at least ``threshold``."""
    return failing_since is not None and now - failing_since >= threshold


def brp069_poll_failure_log_domain(
    *, is_brp069: bool, poll_domain: str | None
) -> str:
    """Log label for a failed BRP069 poll (``state`` or ``energy``)."""
    if is_brp069 and poll_domain in ("state", "energy"):
        return poll_domain
    return "state"


def main_climate_temperature_limits(hvac_mode: str) -> tuple[float, float]:
    """Return ``(min_temp, max_temp)`` for the main climate entity by HVAC mode.

    Aligns with Home Assistant core Daikin (#172123): Daikin head units reject
    out-of-range setpoints silently; exposing realistic limits avoids confusing UI
    and broken automations that rely on ``min_temp`` / ``max_temp`` attributes.
    """
    if hvac_mode == "cool":
        return 18.0, 32.0
    if hvac_mode == "heat":
        # 10 °C supports Daikin Leave Home anti-freeze setpoints.
        return 10.0, 30.0
    return 16.0, 32.0


def format_target_temperature(value: float, step: float = 0.5) -> str:
    """Daikin ``stemp`` for ``value`` rounded half up to ``step`` ("23.5", "24").

    Rounding half up matches pydaikin's whole-degree fallback (23.5 -> 24).
    Raises ``ValueError`` when ``value`` is not a number.
    """
    step_d = Decimal(str(step))
    steps = (Decimal(str(float(value))) / step_d).quantize(
        Decimal(1), rounding=ROUND_HALF_UP
    )
    return format((steps * step_d).normalize(), "f")


def target_humidity_supported(device: Any) -> bool:
    """True if the unit has a humidity target, whatever the current mode.

    Since pydaikin 2.22.1 ``target_humidity`` is ``None`` while ``shum`` is 0
    (modes without a humidity target), so testing the value at setup would
    drop the entity depending on the mode the unit happened to be in.
    ``support_target_humidity`` checks for the key instead.
    """
    return bool(device.support_humidity and device.support_target_humidity)


# Restored state of pydaikin's adaptive setpoint step (BRP069/BRP072C, 2.23+).
# pydaikin does not persist it; the status is only valid for the firmware it
# was learned on (a "confirmed" status never heals by itself).
STEP_STATUS_KEY = "target_temperature_step_status"
STEP_STATUS_FIRMWARE_KEY = "firmware"
_RESTORABLE_STEP_STATUSES = ("confirmed", "inferred")


def step_status_extra_data(status: str, firmware: str | None) -> dict[str, Any]:
    """Data stored with the climate entity's restore state."""
    return {STEP_STATUS_KEY: status, STEP_STATUS_FIRMWARE_KEY: firmware}


def restored_step_status(
    saved: dict[str, Any] | None, firmware: str | None
) -> str | None:
    """Status to hand back to pydaikin, or None if it should be learned again.

    Only a learned status ("confirmed" or "inferred") is restored, and only
    when it was learned on the same adapter firmware.
    """
    if not saved or firmware is None:
        return None
    status = saved.get(STEP_STATUS_KEY)
    if status not in _RESTORABLE_STEP_STATUSES:
        return None
    if saved.get(STEP_STATUS_FIRMWARE_KEY) != firmware:
        return None
    return status


def build_service_schema(insert_missing_validator: Any) -> vol.Schema:
    """Build the service call schema; ``insert_missing_validator`` is ``cv.boolean`` in production."""
    return vol.Schema(
        {
            # No effect any more (the hour window decides), still accepted so
            # existing automations keep working.
            vol.Optional(ATTR_DAYS_AGO): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=1)
            ),
            vol.Optional(ATTR_ENTITY_ID): vol.Coerce(str),
            vol.Optional(CONF_INSERT_MISSING): insert_missing_validator,
            vol.Optional(CONF_HISTORY_SKIP_EXTRA_HOURS): vol.Coerce(int),
            vol.Optional(CONF_HISTORY_HOURS_TO_CORRECT): vol.Coerce(int),
        }
    )


# ---------------------------------------------------------------------------
# Daily energy counters and hourly long-term statistics (LTS) rewrite planning
#
# Home Assistant compiles each hour from its own 5-minute statistics: for a
# ``total_increasing`` sensor, ``sum - state`` stays constant during a counter
# cycle (one local day here) and only moves on a reset. That "level" is what
# must match between the rows we rewrite and the rows the recorder keeps
# compiling: comparing levels (not raw sums) ignores the normal polling lag
# (consumption at the end of an hour that HA only sees at the next poll), so
# the realignment stays ~0 unless something really diverged.
# ---------------------------------------------------------------------------

# Below this (kWh) a level gap is treated as rounding noise: no adjustment.
LTS_SUM_ADJUST_EPSILON_KWH = 0.0005
# A daily counter may lag Daikin's hourly buckets by one poll interval; beyond
# this gap two states are not the same counter cycle (e.g. around midnight).
DAILY_STATE_MATCH_MIN_KWH = 1.0
DAILY_STATE_MATCH_RATIO = 0.25
# Yesterday's total may differ from the last "today" value seen by this much
# (0.1 kWh buckets, rounding) and still prove a day rollover.
DAILY_ROLLOVER_TOLERANCE_KWH = 0.15


def monotonic_daily_energy(
    previous: float | None,
    previous_yesterday: float | None,
    current: float | None,
    current_yesterday: float | None,
    *,
    local_day_changed: bool = False,
) -> float | None:
    """Daily energy counter that only goes down on a real day rollover.

    HA treats any drop of a ``total_increasing`` sensor by more than 10% as a
    reset and then counts the whole day again when the value comes back: a
    single empty or truncated Daikin answer would inflate the recorder's chain
    by a full day. A drop is accepted only when the device really shifted its
    days: its "yesterday" value changed (or the local date did) and now holds
    (at least) the last "today" seen. Missing values keep the last known one.
    """
    if current is None:
        return previous
    if previous is None or current >= previous:
        return current
    if current_yesterday is None:
        return previous
    shifted = (
        local_day_changed
        or previous_yesterday is None
        or not math.isclose(current_yesterday, previous_yesterday, abs_tol=1e-6)
    )
    if (
        shifted
        and current_yesterday + DAILY_ROLLOVER_TOLERANCE_KWH >= previous
        and daily_states_match(current_yesterday, previous)
    ):
        return current
    return previous


def daily_states_match(a: float, b: float) -> bool:
    """True if two "energy today" values plausibly belong to the same cycle."""
    return abs(a - b) <= max(
        DAILY_STATE_MATCH_MIN_KWH, DAILY_STATE_MATCH_RATIO * max(abs(a), abs(b))
    )


@dataclass(frozen=True, slots=True)
class HourlyEnergySegment:
    """One local day of Daikin hourly deltas to (partially) write to LTS.

    ``day_start`` is the timezone-aware local midnight; ``deltas`` holds the
    hourly values in 0.1 kWh (index 0 = 00:00-01:00 local). ``target_hours``
    limits which hours are written (None = all hours).
    """

    day_start: datetime
    deltas: list[int]
    target_hours: set[int] | None = None


@dataclass(frozen=True, slots=True)
class StoredLtsRow:
    """An existing statistics row (hourly or 5-minute)."""

    sum: float
    state: float | None = None


@dataclass(frozen=True, slots=True)
class PlannedLtsRow:
    """One hourly LTS row to import."""

    start: datetime  # UTC, start of the hour
    state: float  # kWh since ``last_reset`` (local midnight)
    sum: float  # absolute, monotone counter (kWh)
    last_reset: datetime


@dataclass(slots=True)
class LtsRewritePlan:
    """Hourly rows to import for one statistic."""

    rows: list[PlannedLtsRow] = field(default_factory=list)
    skipped_no_row: int = 0
    # The most recent target hour had no row yet (recorder not compiled it).
    latest_target_pending: bool = False
    anchor_sum: float | None = None


def plan_hourly_lts_rewrite(
    segments: list[HourlyEnergySegment],
    *,
    existing: dict[datetime, StoredLtsRow],
    sum_before_first_day: float | None,
    now_utc: datetime,
    insert_missing: bool,
) -> LtsRewritePlan:
    """Plan the hourly rows that put Daikin's per-hour buckets into LTS.

    Each rewritten hour gets exactly Daikin's consumption for that hour, so
    the end-of-hour consumption HA only saw at the next poll is moved back to
    the hour it belongs to. The window continues the level of the stored row
    right before it (``sum - state``, see module notes): hours already
    rewritten keep their values and nothing is lost or counted twice going
    into the window. Re-chaining what follows the window is computed by
    :func:`lts_rechain_adjustment`.

    ``existing`` maps the UTC start of existing hourly rows (within the
    segments' days) to their values. ``sum_before_first_day`` is the ``sum``
    of the last row before the first segment's midnight (None if none).
    Segments must be chronological and target hours contiguous (as produced
    by :func:`recent_completed_hours_by_local_date`).
    """
    plan = LtsRewritePlan()
    running = sum_before_first_day if sum_before_first_day is not None else 0.0
    writing_started = False
    seen_starts: set[datetime] = set()
    latest_target: tuple[datetime, bool] | None = None  # (start, written)

    for seg in sorted(segments, key=lambda s: s.day_start):
        deltas = list(seg.deltas[:24]) + [0] * max(0, 24 - len(seg.deltas))
        state = 0.0
        for hour, raw in enumerate(deltas):
            delta = raw / 10.0
            start_utc = (seg.day_start + timedelta(hours=hour)).astimezone(UTC)
            if start_utc > now_utc:
                break
            state += delta
            running += delta
            if start_utc in seen_starts:
                # DST: two local wall-clock hours mapping to the same UTC hour.
                continue
            seen_starts.add(start_utc)

            old = existing.get(start_utc)
            is_target = seg.target_hours is None or hour in seg.target_hours
            if not is_target:
                # Before the window: follow the stored level, so the window
                # continues exactly where the stored history is.
                if not writing_started and old is not None:
                    if old.state is not None and daily_states_match(
                        old.state, state
                    ):
                        running = old.sum + (state - old.state)
                    else:
                        running = old.sum
                continue

            if old is None and not insert_missing:
                plan.skipped_no_row += 1
                latest_target = (start_utc, False)
                continue

            if not writing_started:
                plan.anchor_sum = round(running - delta, 3)
                writing_started = True
            plan.rows.append(
                PlannedLtsRow(
                    start=start_utc,
                    state=round(state, 3),
                    sum=round(running, 3),
                    last_reset=seg.day_start,
                )
            )
            latest_target = (start_utc, True)

    plan.latest_target_pending = latest_target is not None and not latest_target[1]
    return plan


def lts_rechain_adjustment(
    last_row: PlannedLtsRow, recorder_ref: StoredLtsRow | None
) -> float | None:
    """``sum`` shift for every row after ``last_row`` (hourly and 5-minute).

    ``recorder_ref`` is the recorder's own (5-minute) row at the end of the
    last rewritten hour. Its level (``sum - state``) is compared to the level
    of the rewritten row: polling lag cancels out, so this is ~0 in normal
    operation and only absorbs real divergence (spurious resets, different
    counter sources, rows the recorder compiled from a drifted chain).
    Returns None when nothing needs to (or can safely) be shifted.
    """
    if recorder_ref is None or recorder_ref.state is None:
        return None
    if not daily_states_match(recorder_ref.state, last_row.state):
        # Not the same counter cycle (e.g. device reset around midnight).
        return None
    gap = (last_row.sum - last_row.state) - (recorder_ref.sum - recorder_ref.state)
    if abs(gap) < LTS_SUM_ADJUST_EPSILON_KWH:
        return None
    return round(gap, 3)


# ---------------------------------------------------------------------------
# Daikin hourly statistics (external statistics ``daikin_local:<mac>_<kind>``)
#
# Instead of letting the recorder build long-term statistics from the sensor
# states and correcting them afterwards, the integration owns one hourly series
# per counter and rewrites the last 48 hours straight from Daikin's hourly
# buckets (``prev_1day_*`` + ``curr_day_*``) on every energy refresh.
# ---------------------------------------------------------------------------

# Series kinds, in display order.
DAIKIN_STAT_KINDS = ("energy", "cool", "heat", "total")
# Rows whose sum/state moved less than this (kWh) are not rewritten.
DAIKIN_STAT_WRITE_EPSILON_KWH = 0.0005
# Minutes around local midnight during which nothing is written (device and
# Home Assistant clocks may differ by a few minutes at the day boundary).
DAIKIN_DAY_BLACKOUT_BEFORE_MIN = 10
DAIKIN_DAY_BLACKOUT_AFTER_MIN = 10
# Without proof that the device shifted its days, write again after this long.
DAIKIN_DAY_ROLLOVER_WAIT_MIN = 60
# A drop of the device "today" total bigger than this (kWh) is a day shift.
DAIKIN_DAY_DROP_KWH = 0.05
# A device day shift is only believed from this local time on (clocks differ by
# minutes, not hours).
DAIKIN_DAY_AHEAD_WINDOW_START_MIN = 22 * 60


def daikin_statistic_id(domain: str, mac: str, kind: str) -> str:
    """External statistic id for one counter of one adapter."""
    slug = re.sub(r"[^0-9a-z]+", "", mac.lower())
    return f"{domain}:{slug}_{kind}"


# Statistic names (English), replaced by the integration's ``common``
# translations in Home Assistant's language. ``statistic_name_daikin_device``
# is used when the device name already says "Daikin".
DAIKIN_STATISTIC_LABELS: dict[str, str] = {
    "statistic_name": "{device} {kind} (Daikin hourly)",
    "statistic_name_daikin_device": "{device} {kind} (hourly)",
    "statistic_kind_energy": "Cooling + heating energy",
    "statistic_kind_cool": "Cooling energy",
    "statistic_kind_heat": "Heating energy",
    "statistic_kind_total": "Total energy",
    "statistic_kind_group_total": "Total energy of group {group}",
}


def daikin_statistic_name(
    device_name: str | None,
    kind: str,
    labels: dict[str, str] | None = None,
    *,
    group: str | None = None,
) -> str:
    """Display name of one Daikin hourly series.

    ``"<device> <what it counts> (Daikin hourly)"``: the device name as the
    user sees it, without saying "Daikin" twice, and without a leading space
    when the device has no name. In an energy group the total series holds
    the group's total, so the name says which group.
    """

    def label(key: str, **values: str) -> str:
        for text in ((labels or {}).get(key), DAIKIN_STATISTIC_LABELS[key]):
            if not text:
                continue
            try:
                return text.format(**values)
            except (IndexError, KeyError, ValueError):
                continue  # a broken translation: use the English text
        return ""

    device = (device_name or "").strip()
    group = (group or "").strip()
    if kind == "total" and group:
        what = label("statistic_kind_group_total", group=group)
    else:
        what = label(f"statistic_kind_{kind}")
    template = (
        "statistic_name_daikin_device"
        if "daikin" in device.casefold()
        else "statistic_name"
    )
    return " ".join(label(template, device=device, kind=what).split())


# Prefix of the unit's hourly arrays by day (0 = today, 1 = yesterday): the
# only two days it reports hour by hour.
DAIKIN_DAY_PREFIXES = {0: "curr_day", 1: "prev_1day"}


def normalize_24_hours(values: list[int]) -> list[int]:
    """A Daikin hourly series padded with zeros / truncated to 24 hours."""
    return (list(values) + [0] * 24)[:24]


def daikin_hours_kwh(values: list[int] | None) -> list[float] | None:
    """24 hourly values in kWh from a parsed Daikin series (0.1 kWh units)."""
    if not values:
        return None
    return [v / 10.0 for v in normalize_24_hours(values)]


def scale_hourly_profile(
    profile: list[float], daily_total: float | None, hours: int
) -> list[float]:
    """Spread ``daily_total`` over the first ``hours`` hours like ``profile``.

    Used for the total series: Daikin's daily total (``datas``, Wh) is the
    reference amount, the cool+heat hourly buckets give its shape. Without
    any cool/heat consumption the total is spread evenly (standby).
    """
    hours = max(0, min(24, hours))
    base = (list(profile) + [0.0] * 24)[:24]
    if daily_total is None or daily_total < 0:
        return [v if h < hours else 0.0 for h, v in enumerate(base)]
    if hours == 0:
        return [0.0] * 24
    weight = sum(base[:hours])
    if weight > 0:
        factor = daily_total / weight
        return [round(v * factor, 4) if h < hours else 0.0 for h, v in enumerate(base)]
    each = round(daily_total / hours, 4)
    return [each if h < hours else 0.0 for h in range(24)]


@dataclass(frozen=True, slots=True)
class DaikinDay:
    """One local day of hourly consumption (kWh), index 0 = 00:00-01:00."""

    day_start: datetime  # timezone-aware local midnight
    hourly_kwh: list[float]


def statistic_hour(moment: datetime) -> datetime:
    """Whole UTC hour at which a local moment is booked in statistics.

    Statistic rows must start on a whole UTC hour (the recorder refuses any
    other start). In time zones with a half- or quarter-hour offset the moment
    is rounded up, which keeps every hour inside its own local day: rounding
    down would book 00:00 at 23:30 or 23:15 of the day before.
    """
    utc = moment.astimezone(UTC)
    hour = utc.replace(minute=0, second=0, microsecond=0)
    return hour if hour == utc else hour + timedelta(hours=1)


def daikin_day_utc_hours(day: DaikinDay) -> list[tuple[datetime, float]]:
    """``(UTC hour start, kWh)`` of one local day, oldest first.

    Daikin reports one bucket per wall-clock hour. Each bucket is spread
    evenly over the whole UTC hours it covers: two for the hour repeated when
    the clocks go back, and none for the hour skipped when they go forward
    (it then joins the next one). The last share takes the remainder, so the
    day keeps its total.
    """
    hours: dict[datetime, float] = {}
    for hour, kwh in enumerate((list(day.hourly_kwh) + [0.0] * 24)[:24]):
        first = statistic_hour(day.day_start + timedelta(hours=hour))
        end = statistic_hour(day.day_start + timedelta(hours=hour + 1))
        count = max(1, (end - first) // timedelta(hours=1))
        share = kwh / count
        for index in range(count):
            start = first + timedelta(hours=index)
            part = share if index < count - 1 else kwh - share * (count - 1)
            hours[start] = hours.get(start, 0.0) + part
    return sorted(hours.items())


def plan_daikin_rows(
    days: list[DaikinDay], *, anchor_sum: float, now_utc: datetime
) -> list[PlannedLtsRow]:
    """Hourly rows for consecutive days, continuing from ``anchor_sum``.

    ``anchor_sum`` is the ``sum`` of the series right before the first day.
    Hours starting after ``now_utc`` are left out; the current hour is
    included (it grows on every refresh). See :func:`daikin_day_utc_hours`
    for how the local hours map to UTC rows.
    """
    rows: list[PlannedLtsRow] = []
    running = anchor_sum
    for day in sorted(days, key=lambda d: d.day_start):
        state = 0.0
        for start_utc, kwh in daikin_day_utc_hours(day):
            if start_utc > now_utc:
                break
            state += kwh
            running += kwh
            rows.append(
                PlannedLtsRow(
                    start=start_utc,
                    state=round(state, 3),
                    sum=round(running, 3),
                    last_reset=day.day_start,
                )
            )
    return rows


# How far back equivalent days are looked for when filling a gap.
DAIKIN_GAP_REFERENCE_DAYS = 28


@dataclass(frozen=True, slots=True)
class GapReferenceDay:
    """A complete past day of a series, used to estimate a missing one."""

    weekday: int  # 0 = Monday
    hourly_kwh: list[float]  # this series, 24 values
    total_kwh: float | None  # the reference total that day (None: unknown)


@dataclass(frozen=True, slots=True)
class GapTarget:
    """A day to fill: its known daily total and the hours already recorded."""

    day_start: datetime  # timezone-aware local midnight
    daily_total_kwh: float  # Daikin's total for that day (``datas``)
    known_hours: int = 0  # hours already recorded at the start of the day
    known_kwh: float = 0.0  # what those hours hold for this series


def _spread(amount: float, weights: list[float]) -> list[float]:
    weight = sum(weights)
    if not weights:
        return []
    if weight <= 0:
        return [round(amount / len(weights), 4)] * len(weights)
    return [round(amount * w / weight, 4) for w in weights]


def estimate_gap_days(
    targets: list[GapTarget],
    references: list[GapReferenceDay],
    *,
    is_total: bool,
    fallback_share: float | None = None,
) -> list[DaikinDay]:
    """Hourly estimates for days the series missed (Home Assistant down).

    The amount is the day's Daikin total, times this series' share of the
    total on equivalent days (same weekday, else any reference day). The
    hours follow those days' average profile (evenly without one). Without
    any usable reference, ``fallback_share`` of the total is spread evenly
    (the day is left out when it is None); the total series always gets
    the whole known total.

    In a returned day, the first ``known_hours`` hours hold ``known_kwh``
    as a whole in hour 0: those rows exist already and are not rewritten.
    """
    out: list[DaikinDay] = []
    for target in targets:
        weekday = target.day_start.weekday()
        same = [r for r in references if r.weekday == weekday]
        pool = same or references
        share: float | None = 1.0 if is_total else None
        if not is_total:
            with_total = [r for r in same if r.total_kwh] or [
                r for r in references if r.total_kwh
            ]
            total = sum(r.total_kwh or 0.0 for r in with_total)
            if total > 0:
                share = sum(sum(r.hourly_kwh) for r in with_total) / total
            elif fallback_share is not None:
                share = fallback_share
        if share is None:
            continue
        profile = [sum(r.hourly_kwh[h] for r in pool) for h in range(24)]
        if not sum(profile) and pool is same and references:
            profile = [sum(r.hourly_kwh[h] for r in references) for h in range(24)]
        known_hours = max(0, min(24, target.known_hours))
        remaining = max(0.0, target.daily_total_kwh * share - target.known_kwh)
        hours = [0.0] * known_hours + _spread(remaining, profile[known_hours:])
        if known_hours:
            hours[0] = target.known_kwh
        out.append(DaikinDay(target.day_start, hours))
    return out


def changed_rows(
    rows: list[PlannedLtsRow], written: dict[datetime, tuple[float, float]]
) -> list[PlannedLtsRow]:
    """Rows that differ from what was last written (``start -> (sum, state)``)."""
    out = []
    for row in rows:
        prev = written.get(row.start)
        if (
            prev is None
            or abs(prev[0] - row.sum) >= DAIKIN_STAT_WRITE_EPSILON_KWH
            or abs(prev[1] - row.state) >= DAIKIN_STAT_WRITE_EPSILON_KWH
        ):
            out.append(row)
    return out


@dataclass(slots=True)
class DaikinDayGuard:
    """Decide when Daikin's "today"/"yesterday" match Home Assistant's dates.

    The adapter shifts its arrays at *its* midnight. Writing before it did
    (device late) would put the previous day in today's hours; writing after
    an early shift (device ahead) would overwrite yesterday with today's data.
    Nothing is written close to midnight, and on a new local date only once
    the device showed it shifted (or after a timeout, e.g. identical days).
    """

    last_write_date: date | None = None
    last_curr_total: float | None = None
    last_prev_signature: tuple | None = None
    shift_seen_at: datetime | None = None
    device_ahead_on: date | None = None

    def ok_to_write(
        self, now_local: datetime, curr_total: float, prev_signature: tuple
    ) -> bool:
        """Record what the device reports now; True if writing is safe."""
        dropped = (
            self.last_curr_total is not None
            and curr_total < self.last_curr_total - DAIKIN_DAY_DROP_KWH
        )
        prev_changed = (
            self.last_prev_signature is not None
            and prev_signature != self.last_prev_signature
        )
        self.last_curr_total = curr_total
        self.last_prev_signature = prev_signature
        if dropped or prev_changed:
            self.shift_seen_at = now_local

        minute_of_day = now_local.hour * 60 + now_local.minute
        if (
            minute_of_day >= 24 * 60 - DAIKIN_DAY_BLACKOUT_BEFORE_MIN
            or minute_of_day < DAIKIN_DAY_BLACKOUT_AFTER_MIN
        ):
            return False
        today = now_local.date()
        if self.last_write_date is None:
            return True
        if today == self.last_write_date:
            if dropped and minute_of_day >= DAIKIN_DAY_AHEAD_WINDOW_START_MIN:
                # "Today" restarted late in the evening while it is still today
                # here: the device clock is ahead. Wait for the local date to
                # catch up. (Earlier in the day a drop is a bad answer, not a
                # shift; the counters ignore it.)
                self.device_ahead_on = today
            return self.device_ahead_on != today
        midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        shifted = (
            self.shift_seen_at is not None
            and self.shift_seen_at
            >= midnight - timedelta(minutes=DAIKIN_DAY_BLACKOUT_BEFORE_MIN)
        ) or self.device_ahead_on == today - timedelta(days=1)
        return shifted or minute_of_day >= DAIKIN_DAY_ROLLOVER_WAIT_MIN

    def mark_written(self, now_local: datetime) -> None:
        """Remember the local date of the last write decided.

        Marked when the poll queues its snapshot, not when the write ends: it
        records that the device's days matched ours on that date, which a
        failed or later write does not change.
        """
        self.last_write_date = now_local.date()


def swap_device_consumption_stats(
    items: list[dict[str, Any]], mapping: dict[str, str]
) -> tuple[list[dict[str, Any]], list[tuple[str, str]], list[str]]:
    """Replace statistic ids in Energy dashboard "individual devices".

    Returns ``(new_items, swapped, skipped)``: ``swapped`` lists ``(old, new)``
    pairs; ``skipped`` the old ids left alone because the new id is already in
    the dashboard (no duplicate device). ``included_in_stat`` references
    follow the swapped devices.
    """
    present = {item.get("stat_consumption") for item in items}
    renamed: dict[str, str] = {}
    skipped: list[str] = []
    for item in items:
        old = item.get("stat_consumption")
        if old not in mapping:
            continue
        if mapping[old] in present:
            skipped.append(old)
            continue
        renamed[old] = mapping[old]
    new_items: list[dict[str, Any]] = []
    for item in items:
        new = dict(item)
        if new.get("stat_consumption") in renamed:
            new["stat_consumption"] = renamed[new["stat_consumption"]]
        if new.get("included_in_stat") in renamed:
            new["included_in_stat"] = renamed[new["included_in_stat"]]
        new_items.append(new)
    return new_items, list(renamed.items()), skipped
