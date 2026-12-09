"""Daikin hourly energy statistics owned by the integration (external statistics).

Each adapter gets one hourly series per counter, ``daikin_local:<mac>_<kind>``,
rewritten from Daikin's own hourly buckets (yesterday + today) on every energy
refresh. The recorder never compiles these series from sensor states, so there
is no polling lag, no reset detection and nothing to realign: each hour holds
exactly what the unit reports for it.

The first time a series is written it is seeded with the long-term statistics
of the matching sensor (everything before yesterday), so switching the Energy
dashboard to it keeps the whole history.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components import recorder
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_COOL_ENERGY,
    ATTR_ENERGY_TODAY,
    ATTR_HEAT_ENERGY,
    ATTR_TOTAL_ENERGY_TODAY,
    DOMAIN,
)
from .pure import (
    DAIKIN_DAY_PREFIXES,
    DAIKIN_GAP_REFERENCE_DAYS,
    DaikinDay,
    DaikinDayGuard,
    GapReferenceDay,
    GapTarget,
    PlannedLtsRow,
    changed_rows,
    daikin_hours_kwh,
    daikin_statistic_id,
    daikin_statistic_name,
    energy_group,
    estimate_gap_days,
    is_group_master,
    normalize_24_hours,
    plan_daikin_rows,
    scale_hourly_profile,
    statistic_hour,
    swap_device_consumption_stats,
)
from .utils import parse_daikin_list

_LOGGER = logging.getLogger(__name__)

# How far back the seeding looks (whole sensor history).
_HISTORY_LOOKBACK = timedelta(days=366 * 20)
# Where to find the last row before the window (usually the day before).
_ANCHOR_LOOKBACKS = (timedelta(days=2), timedelta(days=400))
# Rows per recorder import job when seeding.
_SEED_CHUNK = 2000
_UNITS = {"energy": UnitOfEnergy.KILO_WATT_HOUR}

ISSUE_SWITCH_ENERGY_DASHBOARD = "switch_energy_dashboard"
DOCS_URL = "https://github.com/yohanim/ha_daikin_local#energy-dashboard-daikin-hourly-statistics"
# How often the "switch the Energy dashboard" repair is re-evaluated.
_SWITCH_ISSUE_CHECK_SEC = 3600
_SWITCH_ISSUE_CHECKED_KEY = f"{DOMAIN}_switch_issue_checked"
# Series sent to the recorder since Home Assistant started: they count as
# existing before the recorder has committed them.
_QUEUED_IDS_KEY = f"{DOMAIN}_queued_statistic_ids"

# Series kind -> sensor key whose history seeds it (names: see
# ``daikin_statistic_name``).
SERIES_SOURCES: dict[str, str] = {
    "energy": ATTR_ENERGY_TODAY,
    "cool": ATTR_COOL_ENERGY,
    "heat": ATTR_HEAT_ENERGY,
    "total": ATTR_TOTAL_ENERGY_TODAY,
}


@dataclass(frozen=True, slots=True)
class DaikinGapFill:
    """What is needed to estimate days missed while nothing was recorded."""

    # Local day -> Daikin's total for that day (kWh), days before the window.
    daily_totals: dict[date, float]
    # Series holding that total on past days (the series itself for a total).
    total_statistic_id: str
    # Share of the total given to this series when no past day can tell it
    # (spread evenly between the adapters of a group, and cool / heat).
    fallback_share: float = 1.0
    # Sensor whose history matches the total series (before it is created).
    total_seed_entity_id: str | None = None
    # The unit's own complete recent day(s): the reference when the series
    # has no history to compare with (first installation).
    recent: tuple[GapReferenceDay, ...] = ()


@dataclass(frozen=True, slots=True)
class DaikinSeries:
    """One series to write: id, display name, hourly data and seed source."""

    statistic_id: str
    name: str
    days: list[DaikinDay]  # consecutive local days, oldest first
    seed_entity_id: str | None = None
    gap_fill: DaikinGapFill | None = None


def row_start(row: dict[str, Any]) -> datetime | None:
    """UTC start of a row read from the recorder (a timestamp in recent cores)."""
    start = row.get("start")
    if start is None:
        return None
    if not isinstance(start, datetime):
        start = dt_util.utc_from_timestamp(float(start))
    return dt_util.as_utc(start)


def statistic_data(rows: list[PlannedLtsRow]) -> list[Any]:
    """Planned hourly rows as recorder ``StatisticData``."""
    from homeassistant.components.recorder.models import StatisticData

    return [
        StatisticData(
            start=row.start, state=row.state, sum=row.sum, last_reset=row.last_reset
        )
        for row in rows
    ]


def recorder_ready(hass: HomeAssistant) -> bool:
    """True when the recorder (and its statistics API) is running."""
    return "recorder" in hass.config.components


def statistic_metadata(
    statistic_id: str, name: str | None, *, source: str = DOMAIN
) -> Any:
    """Metadata of an hourly kWh counter (``source``: ours, or "recorder")."""
    from homeassistant.components.recorder.models import (
        StatisticMeanType,
        StatisticMetaData,
    )

    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=name,
        source=source,
        statistic_id=statistic_id,
        unit_class="energy",
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    )


class DaikinStatisticsWriter:
    """Writes the Daikin hourly series of one adapter.

    Writes must not overlap (the coordinator runs them one at a time, see
    ``DaikinCoordinator._async_write_pending_daikin_statistics``).
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the writer."""
        self._hass = hass
        # statistic_id -> (first day UTC start, sum right before it)
        self._anchors: dict[str, tuple[datetime, float]] = {}
        # statistic_id -> {row start: (sum, state)} last written
        self._written: dict[str, dict[datetime, tuple[float, float]]] = {}

    async def async_write(
        self, series: list[DaikinSeries], *, now_utc: datetime | None = None
    ) -> int:
        """Write every series; return the number of hourly rows sent."""
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
        )

        now_utc = now_utc or dt_util.utcnow()
        sent = 0
        for item in series:
            if not item.days:
                continue
            window_start = statistic_hour(item.days[0].day_start)
            metadata = statistic_metadata(item.statistic_id, item.name)
            anchor = await self._async_anchor(item, window_start, metadata)
            rows = plan_daikin_rows(item.days, anchor_sum=anchor, now_utc=now_utc)
            written = self._written.setdefault(item.statistic_id, {})
            for start in [s for s in written if s < window_start]:
                del written[start]
            todo = changed_rows(rows, written)
            if not todo:
                continue
            async_add_external_statistics(self._hass, metadata, statistic_data(todo))
            self._hass.data.setdefault(_QUEUED_IDS_KEY, set()).add(item.statistic_id)
            for row in todo:
                written[row.start] = (row.sum, row.state)
            sent += len(todo)
        return sent

    async def _async_anchor(
        self, item: DaikinSeries, window_start: datetime, metadata: Any
    ) -> float:
        """``sum`` of the series right before ``window_start`` (cached per day).

        A series without any row is created here, seeded from its sensor.
        """
        cached = self._anchors.get(item.statistic_id)
        if cached is not None and cached[0] == window_start:
            return cached[1]
        from homeassistant.components.recorder.statistics import get_last_statistics

        anchor: float | None = None
        # Hourly rows strictly before the window: normally the day before; a
        # longer look back only after a long Home Assistant downtime.
        for lookback in _ANCHOR_LOOKBACKS:
            sums = await self._async_hourly_sums(
                item.statistic_id, window_start - lookback, window_start
            )
            if sums:
                last_start = max(sums)
                anchor = await self._async_fill_gap(
                    item, metadata, window_start, last_start, sums[last_start]
                )
                break
        if anchor is None:
            last = await recorder.get_instance(self._hass).async_add_executor_job(
                get_last_statistics,
                self._hass,
                1,
                item.statistic_id,
                True,
                {"sum"},
            )
            if last.get(item.statistic_id):
                # The series started inside the window, from zero.
                anchor = 0.0
            else:
                seeded = await self._async_seed(item, window_start, metadata)
                # First time: fill what the unit still knows between the copied
                # history (or nothing) and the window.
                anchor = await self._async_fill_gap(
                    item,
                    metadata,
                    window_start,
                    seeded[1],
                    seeded[0],
                    history_id=item.seed_entity_id,
                )
        self._anchors[item.statistic_id] = (window_start, anchor)
        return anchor

    async def _async_hourly_sums(
        self, statistic_id: str, start: datetime, end: datetime
    ) -> dict[datetime, float]:
        """``row start -> sum`` of one series for ``start <= row start < end``."""
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        rows = await recorder.get_instance(self._hass).async_add_executor_job(
            statistics_during_period,
            self._hass,
            start,
            end,
            {statistic_id},
            "hour",
            _UNITS,
            {"sum"},
        )
        return {
            start_: float(row["sum"])
            for row in rows.get(statistic_id) or []
            if row.get("sum") is not None and (start_ := row_start(row))
        }

    async def _async_fill_gap(
        self,
        item: DaikinSeries,
        metadata: Any,
        window_start: datetime,
        last_start: datetime | None,
        last_sum: float,
        *,
        history_id: str | None = None,
    ) -> float:
        """Estimate the hours missed before the window; return the new anchor.

        Nothing is recorded while Home Assistant is down, and the unit only
        keeps today and yesterday hour by hour. Missed days still within its
        daily totals (about a week) are filled like equivalent days.
        ``last_start`` is the series' last hour (None: it has none yet, so it
        starts with the oldest known day). ``history_id`` holds the series'
        past hours when they are not committed yet (just copied).
        """
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
        )

        fill = item.gap_fill
        if fill is None or not fill.daily_totals:
            return last_sum
        if last_start is None:
            first_missing = statistic_hour(
                dt_util.start_of_local_day(min(fill.daily_totals))
            )
        else:
            first_missing = last_start + timedelta(hours=1)
        if first_missing >= window_start:
            return last_sum
        # Rows are booked on the next whole UTC hour (statistic_hour), which
        # stays inside the local day of the hour they hold.
        first_day = dt_util.start_of_local_day(dt_util.as_local(first_missing))
        first_day_utc = statistic_hour(first_day)
        ref_start = first_day_utc - timedelta(days=DAIKIN_GAP_REFERENCE_DAYS, hours=1)
        is_total = fill.total_statistic_id == item.statistic_id
        sums: dict[datetime, float] = {}
        if last_start is not None:
            sums = await self._async_hourly_sums(
                history_id or item.statistic_id, ref_start, first_missing
            )
        totals = sums
        if not is_total and sums:
            totals = await self._async_hourly_sums(
                fill.total_statistic_id, ref_start, first_day_utc
            )
            if not totals and fill.total_seed_entity_id:
                totals = await self._async_hourly_sums(
                    fill.total_seed_entity_id, ref_start, first_day_utc
                )
        references = _reference_days(sums, totals, first_day) or list(fill.recent)

        targets: list[GapTarget] = []
        partial_before: float | None = None
        day = first_day
        while (day_utc := statistic_hour(day)) < window_start:
            next_day = dt_util.start_of_local_day(day + timedelta(hours=36))
            total = fill.daily_totals.get(day.date())
            if day == first_day and first_missing > day_utc:
                # Partly recorded: only what is left of the day is missing.
                before = sums.get(day_utc - timedelta(hours=1))
                if total is not None and before is not None:
                    known = (first_missing - day_utc) // timedelta(hours=1)
                    targets.append(GapTarget(day, total, known, last_sum - before))
                    partial_before = before
            elif total is not None:
                targets.append(GapTarget(day, total))
            day = next_day
        days = estimate_gap_days(
            targets,
            references,
            is_total=is_total,
            fallback_share=fill.fallback_share,
        )
        # Planning starts before the partly recorded day only when it is filled.
        anchor = (
            partial_before
            if partial_before is not None and days and days[0].day_start == first_day
            else last_sum
        )
        rows = [
            row
            for row in plan_daikin_rows(
                days, anchor_sum=anchor, now_utc=window_start - timedelta(seconds=1)
            )
            if last_start is None or row.start > last_start
        ]
        if not rows:
            return last_sum
        async_add_external_statistics(self._hass, metadata, statistic_data(rows))
        _LOGGER.info(
            "[energy/statistics] %s: estimated %s missed hours (%.2f kWh) from "
            "Daikin's daily totals and equivalent days",
            item.statistic_id,
            len(rows),
            rows[-1].sum - last_sum,
        )
        return rows[-1].sum

    async def _async_seed(
        self, item: DaikinSeries, window_start: datetime, metadata: Any
    ) -> tuple[float, datetime | None]:
        """Create the series from the sensor's history.

        Returns the last copied hour's sum and start (0 and None without any).
        """
        from homeassistant.components.recorder.models import StatisticData
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
            statistics_during_period,
        )

        if not item.seed_entity_id:
            _LOGGER.info(
                "[energy/statistics] Creating %s (no sensor history to copy)",
                item.statistic_id,
            )
            return 0.0, None
        history = await recorder.get_instance(self._hass).async_add_executor_job(
            statistics_during_period,
            self._hass,
            window_start - _HISTORY_LOOKBACK,
            window_start,
            {item.seed_entity_id},
            "hour",
            _UNITS,
            {"sum", "state"},
        )
        seed: list[Any] = []
        for row in history.get(item.seed_entity_id) or []:
            row_sum = row.get("sum")
            if row_sum is None or (start := row_start(row)) is None:
                continue
            data = StatisticData(start=start, sum=float(row_sum))
            if row.get("state") is not None:
                data["state"] = float(row["state"])
            seed.append(data)
        for i in range(0, len(seed), _SEED_CHUNK):
            async_add_external_statistics(
                self._hass, metadata, seed[i : i + _SEED_CHUNK]
            )
        _LOGGER.info(
            "[energy/statistics] Creating %s with %s hours of history copied from %s",
            item.statistic_id,
            len(seed),
            item.seed_entity_id,
        )
        if not seed:
            return 0.0, None
        return float(seed[-1]["sum"]), seed[-1]["start"]


def _reference_days(
    sums: dict[datetime, float], totals: dict[datetime, float], before: datetime
) -> list[GapReferenceDay]:
    """Complete past days of a series (and its total) before ``before``.

    Days with a missing hour, a negative hour (old corrections) or a clock
    change are left out.
    """

    def hours(table: dict[datetime, float], day: datetime) -> list[float] | None:
        start = statistic_hour(day)
        prev = table.get(start - timedelta(hours=1))
        out = []
        for h in range(24):
            cur = table.get(start + timedelta(hours=h))
            if prev is None or cur is None or cur < prev:
                return None
            out.append(cur - prev)
            prev = cur
        return out

    refs: list[GapReferenceDay] = []
    for back in range(1, DAIKIN_GAP_REFERENCE_DAYS + 1):
        day = dt_util.start_of_local_day(before.date() - timedelta(days=back))
        next_day = dt_util.start_of_local_day(before.date() - timedelta(days=back - 1))
        if dt_util.as_utc(next_day) - dt_util.as_utc(day) != timedelta(hours=24):
            continue
        series = hours(sums, day)
        if series is None:
            continue
        total = series if totals is sums else hours(totals, day)
        refs.append(
            GapReferenceDay(
                weekday=day.weekday(),
                hourly_kwh=series,
                total_kwh=sum(total) if total is not None else None,
            )
        )
    return refs


async def async_existing_statistic_ids(
    hass: HomeAssistant, statistic_ids: set[str]
) -> set[str]:
    """Statistic ids among ``statistic_ids`` that exist in the recorder.

    Series already sent to the recorder count too, committed or not.
    """
    if not statistic_ids or not recorder_ready(hass):
        return set()
    queued = statistic_ids & hass.data.get(_QUEUED_IDS_KEY, set())
    if queued == statistic_ids:
        return queued
    from homeassistant.components.recorder.statistics import get_metadata

    found = await recorder.get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids=statistic_ids)
    )
    return queued | set(found)


async def _async_dashboard_stat_ids(hass: HomeAssistant) -> set[str]:
    """Statistic ids of the Energy dashboard's individual devices."""
    from homeassistant.components.energy.data import async_get_manager

    prefs = (await async_get_manager(hass)).data or {}
    return {
        item.get("stat_consumption")
        for item in prefs.get("device_consumption") or []
        if item.get("stat_consumption")
    }


async def async_energy_dashboard_uses_series(hass: HomeAssistant, mac: str) -> bool:
    """True when the Energy dashboard uses one of this adapter's Daikin series.

    That is, the dashboard was switched for this adapter: correcting the
    sensors' own statistics is no longer needed.
    """
    ids = {daikin_statistic_id(DOMAIN, mac, kind) for kind in SERIES_SOURCES}
    return bool(ids & await _async_dashboard_stat_ids(hass))


def entry_mac(entry: ConfigEntry) -> str | None:
    """MAC of an entry's adapter (its unique id while it is not loaded)."""
    device = getattr(getattr(entry, "runtime_data", None), "device", None)
    return getattr(device, "mac", None) or entry.unique_id


async def async_group_total_plan(
    hass: HomeAssistant, entry: ConfigEntry, mac: str
) -> tuple[bool, str]:
    """Whether this adapter writes its total series, and whose total counts.

    Returns ``(write own total, MAC of the adapter whose total series holds
    the group total)``.

    In an energy group every adapter reports the same total: only the one
    that carries the group total writes it (all do when none is chosen). An
    adapter keeps writing its own while the Energy dashboard uses it.
    """
    own = daikin_statistic_id(DOMAIN, mac, "total")
    group = energy_group(entry)
    if not group or is_group_master(entry):
        return True, mac
    carrier = next(
        (
            other
            for other in hass.config_entries.async_entries(DOMAIN)
            if other.entry_id != entry.entry_id
            and energy_group(other) == group
            and is_group_master(other)
        ),
        None,
    )
    carrier_mac = entry_mac(carrier) if carrier is not None else None
    if carrier_mac is None or own in await _async_dashboard_stat_ids(hass):
        return True, mac
    return False, carrier_mac


async def async_swap_energy_dashboard(
    hass: HomeAssistant,
    mapping: dict[str, str],
    *,
    names: dict[str, str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Replace statistic ids in the Energy dashboard "individual devices".

    ``mapping`` is ``old statistic id -> new statistic id``. ``names`` gives a
    display name to keep for a device that had none (so the graphs keep the
    sensor's name). Returns a summary for the service response.
    """
    from homeassistant.components.energy.data import async_get_manager

    manager = await async_get_manager(hass)
    prefs = manager.data
    if not prefs:
        return {
            "configured": False,
            "swapped": [],
            "skipped": [],
            "not_in_dashboard": [],
        }
    items = list(prefs.get("device_consumption") or [])
    new_items, swapped, skipped = swap_device_consumption_stats(items, mapping)
    if names:
        old_by_new = {new: old for old, new in swapped}
        for item in new_items:
            old = old_by_new.get(item.get("stat_consumption"))
            if old and not item.get("name") and names.get(old):
                item["name"] = names[old]
    in_dashboard = {item.get("stat_consumption") for item in items}
    not_in_dashboard = sorted(
        old
        for old, new in mapping.items()
        if old not in in_dashboard and new not in in_dashboard
    )
    if swapped and not dry_run:
        await manager.async_update({"device_consumption": new_items})
    return {
        "configured": True,
        "dry_run": dry_run,
        "swapped": [{"from": old, "to": new} for old, new in swapped],
        "skipped": skipped,
        "not_in_dashboard": not_in_dashboard,
    }


def sensor_key_entity_id(hass: HomeAssistant, mac: str, key: str) -> str | None:
    """Entity id of this adapter's sensor ``key`` (None if not registered)."""
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{mac}-{key}")


def sensor_entity_id(hass: HomeAssistant, mac: str, kind: str) -> str | None:
    """Entity id of the sensor matching a series kind (None if not registered)."""
    return sensor_key_entity_id(hass, mac, SERIES_SOURCES[kind])


def sensor_enabled(hass: HomeAssistant, mac: str, key: str) -> bool:
    """True if this adapter's sensor ``key`` is registered and enabled."""
    entity_id = sensor_key_entity_id(hass, mac, key)
    registered = er.async_get(hass).async_get(entity_id) if entity_id else None
    return registered is not None and registered.disabled_by is None


async def async_statistic_labels(hass: HomeAssistant) -> dict[str, str]:
    """Statistic name texts in Home Assistant's language (``common`` strings).

    Empty when they cannot be loaded: the names then use the English texts.
    """
    from homeassistant.helpers.translation import async_get_translations

    prefix = f"component.{DOMAIN}.common."
    try:
        strings = await async_get_translations(
            hass, hass.config.language, "common", {DOMAIN}
        )
    except Exception as err:  # noqa: BLE001
        # Broad on purpose: a name must never stop the statistics.
        _LOGGER.debug("[energy/statistics] No translated statistic names: %s", err)
        return {}
    return {
        key.removeprefix(prefix): text
        for key, text in strings.items()
        if key.startswith(prefix)
    }


def adapter_display_name(hass: HomeAssistant, entry: ConfigEntry, device: Any) -> str:
    """The adapter's name as the user sees it.

    The device page's name (renamed by the user or the unit's own name), then
    the unit's name, then the entry title (the host when never renamed).
    """
    registered = dr.async_get(hass).async_get_device_by_connection(
        (dr.CONNECTION_NETWORK_MAC, dr.format_mac(device.mac)), entry.entry_id
    )
    if registered is not None and (name := registered.name_by_user or registered.name):
        return name
    return str(device.values.get("name") or entry.title or "")


def _day_hours(values: Any, prefix: str, kind: str) -> list[float] | None:
    return daikin_hours_kwh(parse_daikin_list(values.get(f"{prefix}_{kind}", [])))


def _add(a: list[float] | None, b: list[float] | None) -> list[float] | None:
    if a is None and b is None:
        return None
    return [x + y for x, y in zip(a or [0.0] * 24, b or [0.0] * 24, strict=True)]


def loaded_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """This integration's entries with a running adapter."""
    return [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if getattr(getattr(e, "runtime_data", None), "device", None) is not None
    ]


def group_cool_heat(
    hass: HomeAssistant, entry: ConfigEntry, prefix: str
) -> list[int] | None:
    """Hourly cool + heat (Daikin units) of the adapters of this entry's group.

    Summed over the loaded entries of the same energy group (the ungrouped
    ones when it has none); None when none of them reports the day.
    """
    group = energy_group(entry)
    total: list[int] | None = None
    for other in loaded_entries(hass):
        if energy_group(other) != group:
            continue
        values = other.runtime_data.device.values
        cool = parse_daikin_list(values.get(f"{prefix}_cool", []))
        heat = parse_daikin_list(values.get(f"{prefix}_heat", []))
        if not cool and not heat:
            continue
        total = [
            t + c + h
            for t, c, h in zip(
                total or [0] * 24, normalize_24_hours(cool), normalize_24_hours(heat)
            )
        ]
    return total


def _device_total(device: Any, time_: str) -> float | None:
    """Daikin's daily total (kWh, ``datas``) without invalidating pydaikin's cache."""
    try:
        return device.energy_consumption(mode="total", time=time_, invalidate=False)
    except (AttributeError, TypeError, ValueError):
        return None


def build_daikin_series(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device: Any,
    guard: DaikinDayGuard,
    now_local: datetime,
    *,
    write_total: bool = True,
    total_mac: str | None = None,
    labels: dict[str, str] | None = None,
) -> list[DaikinSeries]:
    """Series to write for one adapter from its current Daikin data.

    Empty when the adapter has no hourly data or its days do not line up with
    Home Assistant's dates yet (see :class:`DaikinDayGuard`).
    ``write_total`` and ``total_mac`` (adapter carrying the total) come from
    :func:`async_group_total_plan`; ``labels`` from
    :func:`async_statistic_labels`.
    """
    values = device.values
    cool = {d: _day_hours(values, p, "cool") for d, p in DAIKIN_DAY_PREFIXES.items()}
    heat = {d: _day_hours(values, p, "heat") for d, p in DAIKIN_DAY_PREFIXES.items()}
    energy = {d: _add(cool[d], heat[d]) for d in DAIKIN_DAY_PREFIXES}
    if energy[0] is None:
        return []
    prev_signature = (
        tuple(parse_daikin_list(values.get("prev_1day_cool", []))),
        tuple(parse_daikin_list(values.get("prev_1day_heat", []))),
    )
    if not guard.ok_to_write(now_local, sum(energy[0]), prev_signature):
        return []

    today_start = dt_util.start_of_local_day(now_local)
    yesterday_start = dt_util.start_of_local_day(today_start - timedelta(hours=12))
    starts = {0: today_start, 1: yesterday_start}
    mac = device.mac
    device_name = adapter_display_name(hass, entry, device)
    total_mac = total_mac or mac
    total_id = daikin_statistic_id(DOMAIN, total_mac, "total")
    total_sensor = sensor_entity_id(hass, total_mac, "total")
    totals = {0: _device_total(device, "today"), 1: _device_total(device, "yesterday")}
    # Daikin's daily totals (Wh, today last): days before yesterday fill gaps.
    week = parse_daikin_list(values.get("datas", []))
    today_date = today_start.date()
    older = {
        today_date - timedelta(days=back): week[-1 - back] / 1000
        for back in range(2, len(week))
        if week[-1 - back] >= 0
    }
    group = energy_group(entry)
    adapters = (
        sum(
            1
            for other in hass.config_entries.async_entries(DOMAIN)
            if energy_group(other) == group
        )
        if group
        else 1
    )
    # Without past days to compare with: an even split of the real total.
    fallback = {"energy": 1.0, "cool": 0.5, "heat": 0.5, "total": 1.0}

    def make(kind: str, by_day: dict[int, list[float] | None]) -> DaikinSeries | None:
        if by_day.get(0) is None:
            return None
        # Yesterday only when the unit still reports it (never write zeros
        # over a day we have no data for).
        days = [
            DaikinDay(starts[d], by_day[d])  # type: ignore[arg-type]
            for d in (1, 0)
            if by_day.get(d) is not None
        ]
        statistic_id = daikin_statistic_id(DOMAIN, mac, kind)
        is_total = kind == "total"
        # Yesterday as the unit reports it: the reference day when the series
        # has no history of its own yet.
        recent = (
            (GapReferenceDay(yesterday_start.weekday(), list(by_day[1]), totals[1]),)
            if by_day.get(1) is not None and totals[1]
            else ()
        )
        return DaikinSeries(
            statistic_id=statistic_id,
            name=daikin_statistic_name(
                device_name, kind, labels, group=group if is_total else None
            ),
            days=days,
            seed_entity_id=sensor_entity_id(hass, mac, kind),
            gap_fill=(
                DaikinGapFill(
                    daily_totals=older,
                    total_statistic_id=statistic_id if is_total else total_id,
                    fallback_share=fallback[kind] / max(1, adapters),
                    total_seed_entity_id=None if is_total else total_sensor,
                    recent=recent,
                )
                if older
                else None
            ),
        )

    series = [make("energy", energy), make("cool", cool), make("heat", heat)]

    if write_total and totals[0] is not None:
        hours = {0: now_local.hour + 1, 1: 24}
        total_by_day: dict[int, list[float] | None] = {}
        for d, prefix in DAIKIN_DAY_PREFIXES.items():
            profile = (
                daikin_hours_kwh(group_cool_heat(hass, entry, prefix))
                if group
                else energy[d]
            )
            if profile is None or (d == 1 and totals[1] is None):
                total_by_day[d] = None
                continue
            total_by_day[d] = scale_hourly_profile(profile, totals[d], hours[d])
        series.append(make("total", total_by_day))
    return [s for s in series if s is not None]


async def async_sensor_statistic_mapping(hass: HomeAssistant) -> dict[str, str]:
    """``sensor entity_id -> daikin_local:<mac>_<kind>`` for series that exist."""
    pairs: dict[str, str] = {}
    for entry in loaded_entries(hass):
        mac = entry.runtime_data.device.mac
        for kind in SERIES_SOURCES:
            old = sensor_entity_id(hass, mac, kind)
            if old:
                pairs[old] = daikin_statistic_id(DOMAIN, mac, kind)
    existing = await async_existing_statistic_ids(hass, set(pairs.values()))
    return {old: new for old, new in pairs.items() if new in existing}


async def async_switch_energy_dashboard(
    hass: HomeAssistant, *, revert: bool = False, dry_run: bool = False
) -> dict[str, Any]:
    """Point the Energy dashboard at the Daikin hourly series (or back).

    Devices keep their display name (the sensor's name, when they had none).
    """
    mapping = await async_sensor_statistic_mapping(hass)
    names: dict[str, str] = {}
    if revert:
        mapping = {new: old for old, new in mapping.items()}
    else:
        for old in mapping:
            if (state := hass.states.get(old)) is not None:
                names[old] = state.name
    result = await async_swap_energy_dashboard(
        hass, mapping, names=names, dry_run=dry_run
    )
    if not dry_run:
        await async_update_switch_issue(hass, force=True)
    return result


async def async_update_switch_issue(
    hass: HomeAssistant, *, force: bool = False
) -> None:
    """Offer (or withdraw) the "switch the Energy dashboard" repair.

    Shown while the Energy dashboard still uses Daikin sensors whose Daikin
    hourly series exist; fixing it runs the switch. Checked at most hourly,
    and right away when a new series has been created.
    """
    now = time.monotonic()
    queued = len(hass.data.get(_QUEUED_IDS_KEY, ()))
    last = hass.data.get(_SWITCH_ISSUE_CHECKED_KEY)
    if (
        not force
        and last is not None
        and last[1] == queued
        and now - last[0] < _SWITCH_ISSUE_CHECK_SEC
    ):
        return
    hass.data[_SWITCH_ISSUE_CHECKED_KEY] = (now, queued)
    pending = await async_switch_energy_dashboard_pending(hass)
    if pending:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_SWITCH_ENERGY_DASHBOARD,
            is_fixable=True,
            is_persistent=False,
            learn_more_url=DOCS_URL,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_SWITCH_ENERGY_DASHBOARD,
            translation_placeholders={"count": str(len(pending))},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_SWITCH_ENERGY_DASHBOARD)


async def async_switch_energy_dashboard_pending(hass: HomeAssistant) -> list[str]:
    """Energy dashboard devices that could be switched to Daikin series."""
    if not recorder_ready(hass):
        return []
    if not (mapping := await async_sensor_statistic_mapping(hass)):
        return []
    result = await async_swap_energy_dashboard(hass, mapping, dry_run=True)
    return [item["from"] for item in result["swapped"]]
