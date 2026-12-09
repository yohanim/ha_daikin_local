"""Coordinator for Daikin integration."""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from homeassistant.components import recorder
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util
from pydaikin.daikin_base import Appliance
from pydaikin.daikin_brp069 import DaikinBRP069
from pydaikin.exceptions import DaikinException

from .const import (
    ATTR_COOL_ENERGY,
    ATTR_ENERGY_TODAY,
    ATTR_HEAT_ENERGY,
    ATTR_TOTAL_ENERGY_TODAY,
    ATTR_TOTAL_POWER,
    COMMAND_TIMEOUT_FACTOR,
    CONF_AUTO_HISTORY_SYNC,
    CONF_DAIKIN_HOURLY_STATISTICS,
    CONF_INSERT_MISSING,
    DOMAIN,
)
from .external_statistics import (
    DaikinSeries,
    DaikinStatisticsWriter,
    async_energy_dashboard_uses_series,
    async_group_total_plan,
    async_statistic_labels,
    async_update_switch_issue,
    build_daikin_series,
    group_cool_heat,
    recorder_ready,
    row_start,
    sensor_enabled,
    sensor_key_entity_id,
    statistic_data,
    statistic_metadata,
)
from .issues import async_create_unreachable_issue, async_delete_unreachable_issue
from .pure import (
    DAIKIN_DAY_PREFIXES,
    DaikinDayGuard,
    HourlyEnergySegment,
    StoredLtsRow,
    brp069_poll_failure_log_domain,
    connection_timeout_sec,
    coordinator_poll_interval_sec,
    domain_poll_intervals_sec,
    format_communication_error,
    history_auto_sync_deferred_by_grace,
    history_window_from_entry_and_overrides,
    lts_rechain_adjustment,
    monotonic_daily_energy,
    normalize_24_hours,
    plan_hourly_lts_rewrite,
    poll_error_translation_error,
    poll_failure_cooldown_seconds,
    recent_completed_hours_by_local_date,
    should_serve_cached_poll_data,
    unreachable_issue_due,
)
from .utils import calculate_energy_sum, parse_daikin_list

_LOGGER = logging.getLogger(__name__)

# Auto history sync keeps retrying (on energy refreshes) until this minute of
# the hour when the most recent hour to correct is not compiled yet.
AUTO_HISTORY_PENDING_RETRY_MINUTES = 30

ERROR_STATS_STORAGE_VERSION = 1
ERROR_STATS_STORAGE_KEY = f"{DOMAIN}.daily_poll_error_stats"

BRP069_STATE_RESOURCES: tuple[str, ...] = (
    "aircon/get_sensor_info",
    "aircon/get_control_info",
)
BRP069_ENERGY_RESOURCES: tuple[str, ...] = (
    "aircon/get_day_power_ex",
    "aircon/get_week_power",
)
# Value keys listed (debug log) when a day has no total history.
_TOTAL_DIAGNOSTIC_WORDS = ("total", "global", "energy", "curr_day", "prev_")


def _update_failed_for_poll_error(err: Exception) -> UpdateFailed:
    """Translated UpdateFailed for persistent coordinator poll failures.

    Network-level failures (timeouts, connection errors) mean the unit is
    unreachable: ``UpdateFailedUnreachable`` logs those at info
    level. A pydaikin error means the unit answered something unexpected, which
    stays a plain ``UpdateFailed``.
    """
    is_daikin_exception = isinstance(err, DaikinException)
    error_cls = UpdateFailed if is_daikin_exception else UpdateFailedUnreachable
    return error_cls(
        translation_domain=DOMAIN,
        translation_key="error_communicating",
        translation_placeholders={
            "error": poll_error_translation_error(
                err, is_daikin_exception=is_daikin_exception
            )
        },
    )


def _shared_error_stats_store(hass: HomeAssistant) -> tuple[Store, asyncio.Lock]:
    """The daily poll error store, shared by every entry, and its lock.

    All entries keep their row in one file: each save rewrites it whole, so
    two adapters failing at the same time must not interleave load and save.
    """
    key = f"{ERROR_STATS_STORAGE_KEY}_store"
    if key not in hass.data:
        hass.data[key] = (
            Store(hass, ERROR_STATS_STORAGE_VERSION, ERROR_STATS_STORAGE_KEY),
            asyncio.Lock(),
        )
    return hass.data[key]


def _poll_duration_sec_since(start_mono: float, *, cap_sec: float) -> float:
    """Elapsed seconds since ``start_mono``, capped (e.g. to connection timeout)."""
    return round(min(time.monotonic() - start_mono, cap_sec), 3)


type DaikinConfigEntry = ConfigEntry[DaikinCoordinator]


@dataclass(frozen=True)
class DaikinData:
    """Snapshot of appliance-derived state after each successful coordinator refresh."""

    appliance: Appliance
    calculated_total_energy_today: float
    today_energy: float
    today_cool_energy: float
    today_heat_energy: float


class DaikinCoordinator(DataUpdateCoordinator[DaikinData]):
    """Class to manage fetching Daikin data."""

    def __init__(
        self, hass: HomeAssistant, entry: DaikinConfigEntry, device: Appliance
    ) -> None:
        """Initialize global Daikin data updater."""
        poll_interval = coordinator_poll_interval_sec(entry.data, entry.options)
        state_interval_s, energy_interval_s = domain_poll_intervals_sec(entry.options)
        # Coordinator schedule: for BRP069 we run at the fastest (energy) cadence
        # and decide which domain to poll on each tick.
        update_interval_s = (
            energy_interval_s
            if isinstance(device, DaikinBRP069) and device.support_energy_consumption
            else poll_interval
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=device.values.get("name", DOMAIN),
            update_interval=timedelta(seconds=update_interval_s),
        )
        self.device = device
        # Last daily energy counters exposed (see ``_daily_counter``).
        self._daily_counters: dict[str, float | None] = {}
        self._daily_counters_date: date | None = None
        # Daikin hourly statistics (``daikin_local:<mac>_<kind>``).
        self._daikin_stats = DaikinStatisticsWriter(hass)
        self._daikin_day_guard = DaikinDayGuard()
        # Snapshot waiting to be written (series, poll time) and the background
        # task writing them (see ``_async_schedule_daikin_statistics``).
        self._daikin_stats_pending: tuple[list[DaikinSeries], datetime] | None = None
        self._daikin_stats_task: asyncio.Task[None] | None = None
        # Auto history sync paused because the Energy dashboard uses this
        # adapter's Daikin hourly series (logged once per change).
        self._history_sync_paused = False
        self._last_power = 0
        self._total_power_enabled_cached: bool | None = None
        self._total_power_enabled_checked_mono: float | None = None
        self._brp069_state_interval_s = state_interval_s
        self._brp069_energy_interval_s = energy_interval_s
        self._brp069_last_state_poll_mono: float | None = None
        self._brp069_last_energy_poll_mono: float | None = None
        # Local calendar hour for auto history: (year, month, day, hour).
        self._auto_history_local_slot: tuple[int, int, int, int] | None = None
        # True once LTS auto-sync succeeded for the current slot (new hour resets).
        self._auto_history_synced_ok: bool = False
        # Daily pydaikin error counters (per local day).
        self._error_stats_date: date | None = None
        self._daily_polling_error_count: int = 0
        self._daily_state_poll_error_count: int = 0
        self._daily_energy_poll_error_count: int = 0
        self._consecutive_poll_failures = 0
        self._poll_cooldown_until: datetime | None = None
        # Start of the current run of failed polls (None while the unit answers) and
        # whether the "device unreachable" repair issue is currently shown.
        self._failing_since: datetime | None = None
        self._unreachable_issue_active = False
        # When Daikin communication fails at an hourly boundary, we may miss
        # one "recent completed hour" worth of statistics injection.
        # Keep one extra hour in the next history sync attempt.
        self._history_backfill_extra_hour = False
        # Prevent concurrent history imports into recorder statistics.
        self._history_sync_lock = asyncio.Lock()
        # Serialize all pydaikin HTTP traffic (polls and device.set* from entities).
        self._pydaikin_communication_lock = asyncio.Lock()
        # Daily poll error counters persistence (one file for every entry).
        self._error_stats_store, self._error_stats_lock = _shared_error_stats_store(
            hass
        )
        # Last update_status duration per BRP069 domain (seconds); None until first attempt.
        self._last_state_domain_response_sec: float | None = None
        self._last_energy_domain_response_sec: float | None = None

    def _total_power_entity_enabled(self, *, now_mono: float) -> bool:
        """Return True if the total_power entity exists and is enabled.

        Avoids repeatedly triggering pydaikin's slope-based power estimation (which can
        spam logs on inconsistent `datas` sequences) when the sensor is disabled.
        """
        # Cache for 10 minutes to avoid frequent registry lookups.
        if (
            self._total_power_enabled_cached is not None
            and self._total_power_enabled_checked_mono is not None
            and (now_mono - self._total_power_enabled_checked_mono) < 600
        ):
            return self._total_power_enabled_cached

        enabled = sensor_enabled(self.hass, self.device.mac, ATTR_TOTAL_POWER)
        self._total_power_enabled_cached = enabled
        self._total_power_enabled_checked_mono = now_mono
        return enabled

    async def async_load_error_stats(self) -> None:
        """Restore daily poll error counts from storage (same local calendar day)."""
        if not (raw := await self._error_stats_store.async_load()):
            return
        row = raw.get(self.config_entry.entry_id)
        if not isinstance(row, dict) or not isinstance(row.get("date"), str):
            return
        today = dt_util.as_local(dt_util.utcnow()).date()
        if row["date"] != today.isoformat():
            # Another day: start from zero (saved right away, we're in setup).
            self._reset_error_stats(today)
            await self._async_persist_error_stats()
            return
        self._error_stats_date = today
        self._daily_polling_error_count = int(row.get("polling_errors", 0))
        self._daily_state_poll_error_count = int(row.get("state_poll_errors", 0))
        self._daily_energy_poll_error_count = int(row.get("energy_poll_errors", 0))

    def _reset_error_stats(self, today: date) -> None:
        """Start the daily poll error counters of ``today`` from zero."""
        self._error_stats_date = today
        self._daily_polling_error_count = 0
        self._daily_state_poll_error_count = 0
        self._daily_energy_poll_error_count = 0

    def _schedule_persist_error_stats(self) -> None:
        """Save daily poll error count (survives HA restart for the same local day)."""
        self.config_entry.async_create_background_task(
            self.hass,
            self._async_persist_error_stats(),
            "daikin-persist-error-stats",
        )

    async def _async_persist_error_stats(self) -> None:
        """Save this entry's row, keeping the other entries' rows."""
        async with self._error_stats_lock:
            raw = await self._error_stats_store.async_load() or {}
            today = dt_util.as_local(dt_util.utcnow()).date().isoformat()
            raw[self.config_entry.entry_id] = {
                "date": today,
                "polling_errors": self._daily_polling_error_count,
                "state_poll_errors": self._daily_state_poll_error_count,
                "energy_poll_errors": self._daily_energy_poll_error_count,
            }
            await self._error_stats_store.async_save(raw)

    @property
    def daily_polling_error_count(self) -> int:
        """Errors during polling update_status() calls (per local day)."""
        return self._daily_polling_error_count

    @property
    def daily_state_polling_error_count(self) -> int:
        """Errors while polling the device state domain (per local day)."""
        return self._daily_state_poll_error_count

    @property
    def daily_energy_polling_error_count(self) -> int:
        """Errors while polling the energy domain (per local day)."""
        return self._daily_energy_poll_error_count

    @property
    def connection_timeout_sec(self) -> int:
        """HTTP request timeout (seconds), same source as polling."""
        return connection_timeout_sec(self.config_entry.data, self.config_entry.options)

    async def async_execute_command(
        self, command: Callable[[], Awaitable[None]]
    ) -> None:
        """Run a device command under the shared communication lock, bounded by a timeout.

        Without this timeout, a command that never returns (e.g. the adapter drops the
        connection mid-request) would hold the lock forever and every subsequent poll
        would fail waiting for it, leaving the entity permanently unavailable.

        The budget is ``COMMAND_TIMEOUT_FACTOR`` connection timeouts: a pydaikin
        write chains several requests (pre-read, write, read-back, possibly a
        whole-degree retry), and cancelling it halfway leaves the outcome unknown.
        """
        async with asyncio.timeout(
            self.connection_timeout_sec * COMMAND_TIMEOUT_FACTOR
        ):
            async with self._pydaikin_communication_lock:
                await command()

    @property
    def last_state_domain_response_sec(self) -> float | None:
        """Seconds for the last state-domain ``update_status`` attempt (success or failure).

        Duration is capped to the configured connection timeout. Non-BRP069 devices
        record full-device polls on this channel.
        """
        return self._last_state_domain_response_sec

    @property
    def last_energy_domain_response_sec(self) -> float | None:
        """Seconds for the last energy-domain ``update_status`` attempt (BRP069 only).

        Duration is capped to the configured connection timeout.
        """
        return self._last_energy_domain_response_sec

    @property
    def consecutive_communication_failures(self) -> int:
        """Failed update attempts in a row; reset to 0 after a successful refresh."""
        return self._consecutive_poll_failures

    @property
    def state_domain_interval_seconds(self) -> int:
        """BRP069 state-domain scheduling interval (also stored for non-BRP069)."""
        return self._brp069_state_interval_s

    @property
    def energy_domain_interval_seconds(self) -> int:
        """BRP069 energy-domain scheduling interval (also stored for non-BRP069)."""
        return self._brp069_energy_interval_s

    @property
    def poll_cooldown_until_iso(self) -> str | None:
        """When set, coordinator skips refresh until this UTC time (ISO 8601)."""
        if self._poll_cooldown_until is None:
            return None
        return self._poll_cooldown_until.isoformat()

    def _ensure_error_stats_date(self) -> bool:
        """Reset per-day error counters when the local date changes.

        Returns True if the calendar day rolled (counter was reset to 0).
        """
        today = dt_util.as_local(dt_util.utcnow()).date()
        if self._error_stats_date == today:
            return False
        self._reset_error_stats(today)
        return True

    async def _async_maybe_auto_history_sync(self, now_local: datetime) -> None:
        """After a successful poll, optionally correct LTS (same schedule as polling).

        At most one successful sync per local clock hour; retries on later polls if needed.
        Failures here do not fail the coordinator update (sensor data already refreshed).
        """
        if not self.config_entry.options.get(CONF_AUTO_HISTORY_SYNC, False):
            # When auto history is disabled, forget any previous slot state.
            self._auto_history_local_slot = None
            self._auto_history_synced_ok = False
            return

        # If we've already synced successfully for this local hour, do nothing.
        if self._auto_history_synced_ok:
            return

        if history_auto_sync_deferred_by_grace(now_local, self.config_entry.options):
            return

        try:
            complete = await self.async_sync_history()
        except Exception as err:  # noqa: BLE001
            # Broad on purpose: any failure here (recorder, pydaikin parsing, ...) must
            # not fail the coordinator update itself (sensor data was already refreshed).
            # Widen next run's window to backfill one extra hour.
            self._history_backfill_extra_hour = True
            _LOGGER.warning(
                "[energy/history] Auto history sync failed for %s: %s "
                "(will retry on a later energy refresh)",
                self.name,
                err,
            )
            return

        if not complete and now_local.minute < AUTO_HISTORY_PENDING_RETRY_MINUTES:
            # The hour that just ended is not compiled by the recorder yet: retry
            # on the next energy refresh so it gets Daikin's value within minutes
            # instead of an hour later.
            return

        # Mark this local hour as successfully synced.
        self._auto_history_synced_ok = True

    async def _async_update_data(self) -> DaikinData:
        """Update data."""
        timeout = self.connection_timeout_sec
        now = dt_util.utcnow()
        now_mono = time.monotonic()

        if self._ensure_error_stats_date():
            self._schedule_persist_error_stats()

        auto_enabled = self.config_entry.options.get(CONF_AUTO_HISTORY_SYNC, False)

        # If we've recently hit a transient communication error, avoid hammering
        # the device (and spamming logs). Return cached data during cooldown.
        if (
            self._poll_cooldown_until is not None
            and now < self._poll_cooldown_until
            and self.data is not None
        ):
            _LOGGER.debug(
                "[coordinator] Skipping update for %s during cooldown until %s",
                self.name,
                self._poll_cooldown_until,
            )
            return self.data

        brp069_energy_attempted = False
        # Which BRP069 ``update_status`` call was in flight when an error occurred
        # (set immediately before each ``await``, cleared after success).
        brp069_poll_domain: str | None = None
        # Monotonic time at the start of the last ``update_status`` await (success or fail).
        poll_t0_mono: float | None = None
        timeout_f = float(timeout)

        async def _poll_brp069_domain(domain: str, resources: tuple[str, ...]) -> None:
            """Poll one BRP069 domain and record its response time / last-poll instant.

            Uses ``nonlocal`` so the enclosing ``except`` can attribute a failure
            to the domain being polled.
            """
            nonlocal brp069_poll_domain, poll_t0_mono
            brp069_poll_domain = domain
            poll_t0_mono = time.monotonic()
            await self.device.update_status(list(resources))
            elapsed = _poll_duration_sec_since(poll_t0_mono, cap_sec=timeout_f)
            if domain == "state":
                self._last_state_domain_response_sec = elapsed
                self._brp069_last_state_poll_mono = now_mono
            else:
                self._last_energy_domain_response_sec = elapsed
                self._brp069_last_energy_poll_mono = now_mono
            brp069_poll_domain = None
            poll_t0_mono = None

        try:
            async with asyncio.timeout(timeout):
                async with self._pydaikin_communication_lock:
                    # BRP069: split polling by domain with independent cadences. When both
                    # domains are due we call update_status twice so each domain has its own
                    # response-time measurement (sequential, same lock — no overlap).
                    if isinstance(self.device, DaikinBRP069):
                        state_due = (
                            self._brp069_last_state_poll_mono is None
                            or (now_mono - self._brp069_last_state_poll_mono)
                            >= self._brp069_state_interval_s
                        )
                        energy_due = False
                        if self.device.support_energy_consumption:
                            energy_due = (
                                self._brp069_last_energy_poll_mono is None
                                or (now_mono - self._brp069_last_energy_poll_mono)
                                >= self._brp069_energy_interval_s
                            )
                        # State first; with nothing due, still a minimal state poll.
                        domains: list[tuple[str, tuple[str, ...]]] = []
                        if state_due or not energy_due:
                            domains.append(("state", BRP069_STATE_RESOURCES))
                        if energy_due:
                            domains.append(("energy", BRP069_ENERGY_RESOURCES))
                        _LOGGER.debug(
                            "[coordinator] Updating %s via update_status (%s)",
                            self.name,
                            " then ".join(domain for domain, _ in domains),
                        )
                        for domain, resources in domains:
                            await _poll_brp069_domain(domain, resources)
                        brp069_energy_attempted = energy_due
                    else:
                        _LOGGER.debug(
                            "[coordinator] Updating %s via pydaikin update_status()", self.name
                        )
                        poll_t0_mono = time.monotonic()
                        await self.device.update_status()
                        self._last_state_domain_response_sec = _poll_duration_sec_since(
                            poll_t0_mono, cap_sec=timeout_f
                        )
                        poll_t0_mono = None
        except Exception as err:  # noqa: BLE001
            # Besides DaikinException, pydaikin/aiohttp/asyncio raise their own
            # errors (TimeoutError, connection resets, ...): all count as a failed
            # poll, so a single unexpected error type cannot crash the update.
            return self._handle_poll_communication_error(
                err,
                now=now,
                poll_t0_mono=poll_t0_mono,
                timeout_f=timeout_f,
                brp069_poll_domain=brp069_poll_domain,
            )

        self._mark_poll_success()

        # Power estimation (pydaikin slope) can be noisy when total counters are inconsistent.
        # For BRP069, compute it only on energy refresh ticks and only if the entity is enabled.
        if isinstance(self.device, DaikinBRP069):
            compute_power = brp069_energy_attempted and self._total_power_entity_enabled(
                now_mono=now_mono
            )
        else:
            compute_power = True

        current_power = (
            (getattr(self.device, "current_total_power_consumption", 0) or 0)
            if compute_power
            else (self._last_power or 0)
        )

        # Daily counters straight from Daikin's own data (no power integration,
        # so they stay consistent with the hourly arrays used for history), and
        # never dropping outside a real day rollover (see monotonic_daily_energy).
        today_cool = self._daily_counter(
            "cool",
            self._daikin_key_sum_kwh("curr_day_cool"),
            self._daikin_key_sum_kwh("prev_1day_cool"),
        )
        today_heat = self._daily_counter(
            "heat",
            self._daikin_key_sum_kwh("curr_day_heat"),
            self._daikin_key_sum_kwh("prev_1day_heat"),
        )
        today_energy = self._daily_counter(
            "energy", self._cool_plus_heat("curr_day"), self._cool_plus_heat("prev_1day")
        )
        real_total_energy_today = self._daily_counter(
            "total",
            self._device_energy("total", "today"),
            self._device_energy("total", "yesterday", invalidate=False),
        )

        self._daily_counters_date = dt_util.as_local(now).date()
        self._last_power = current_power

        data = DaikinData(
            appliance=self.device,
            calculated_total_energy_today=real_total_energy_today,
            today_energy=today_energy,
            today_cool_energy=today_cool,
            today_heat_energy=today_heat,
        )
        # Statistics belong to the energy domain: only write them after an energy
        # refresh, otherwise we'd work with stale energy arrays.
        energy_refreshed = (
            not isinstance(self.device, DaikinBRP069) or brp069_energy_attempted
        )
        if energy_refreshed and self.config_entry.options.get(
            CONF_DAIKIN_HOURLY_STATISTICS, True
        ):
            await self._async_schedule_daikin_statistics(now)
        should_auto_sync = (
            auto_enabled
            and energy_refreshed
            and not await self._async_history_sync_paused()
        )
        if should_auto_sync:
            now_local = dt_util.as_local(now)
            slot = (now_local.year, now_local.month, now_local.day, now_local.hour)
            if self._auto_history_local_slot != slot:
                self._auto_history_local_slot = slot
                self._auto_history_synced_ok = False
            await self._async_maybe_auto_history_sync(now_local)
        return data

    async def _async_history_sync_paused(self) -> bool:
        """Whether the auto history sync is paused for this adapter.

        It is while the Energy dashboard uses this adapter's Daikin hourly
        series: the sensors' statistics no longer feed it, and correcting them
        is what caused spikes. Switching back resumes it.
        """
        try:
            paused = await async_energy_dashboard_uses_series(
                self.hass, self.device.mac
            )
        except Exception as err:  # noqa: BLE001
            # Broad on purpose: when in doubt, keep correcting as configured.
            _LOGGER.debug(
                "[energy/history] Could not read the Energy dashboard settings: %s",
                err,
            )
            paused = False
        if paused != self._history_sync_paused:
            self._history_sync_paused = paused
            _LOGGER.info(
                "[energy/history] Auto history sync %s for %s: the Energy dashboard "
                "%s its Daikin hourly statistics",
                "paused" if paused else "resumed",
                self.name,
                "uses" if paused else "no longer uses",
            )
        return paused

    async def _async_schedule_daikin_statistics(self, now: datetime) -> None:
        """Write Daikin's hourly data as this adapter's own hourly statistics.

        The series are built here, from this poll's data and time, and written
        in the background, so the update does not wait for the recorder (the
        first write copies the sensors' whole history). Because each snapshot
        carries the days and the "now" of its poll, a write that runs later
        still books every hour where it belongs, even across midnight or a
        clock change. The day guard is marked here, as each poll decides, not
        when the write ends.

        Writes run one at a time, oldest first. A snapshot still waiting is
        replaced by a newer one: each holds the whole window, so the newer one
        covers it. A write never overlaps a history correction of this
        adapter (the first write copies the statistics those corrections
        change). Never fails the coordinator update.
        """
        if not recorder_ready(self.hass):
            return
        if not getattr(self.device, "support_energy_consumption", False):
            return
        now_local = dt_util.as_local(now)
        try:
            write_total, total_mac = await async_group_total_plan(
                self.hass, self.config_entry, self.device.mac
            )
            series = build_daikin_series(
                self.hass,
                self.config_entry,
                self.device,
                self._daikin_day_guard,
                now_local,
                write_total=write_total,
                total_mac=total_mac,
                labels=await async_statistic_labels(self.hass),
            )
        except Exception as err:  # noqa: BLE001
            # Broad on purpose: data issues must not break polling.
            _LOGGER.warning(
                "[energy/statistics] Preparing Daikin hourly statistics failed for "
                "%s: %s (will retry on the next energy refresh)",
                self.name,
                err,
            )
            return
        if not series:
            return
        self._daikin_day_guard.mark_written(now_local)
        self._daikin_stats_pending = (series, now)
        if self._daikin_stats_task is None or self._daikin_stats_task.done():
            self._daikin_stats_task = self.config_entry.async_create_background_task(
                self.hass,
                self._async_write_pending_daikin_statistics(),
                f"{DOMAIN} hourly statistics {self.name}",
            )

    async def _async_write_pending_daikin_statistics(self) -> None:
        """Write the latest snapshot, then any newer one queued meanwhile."""
        while (pending := self._daikin_stats_pending) is not None:
            self._daikin_stats_pending = None
            series, now = pending
            try:
                async with self._history_sync_lock:
                    await self._daikin_stats.async_write(series, now_utc=now)
                await async_update_switch_issue(self.hass)
            except Exception as err:  # noqa: BLE001
                # Broad on purpose: recorder issues must not stop later writes.
                _LOGGER.warning(
                    "[energy/statistics] Writing Daikin hourly statistics failed for "
                    "%s: %s (will retry on the next energy refresh)",
                    self.name,
                    err,
                )

    def _mark_poll_success(self) -> None:
        """Reset cooldown / failure state and clear the unreachable repair issue."""
        self._consecutive_poll_failures = 0
        self._poll_cooldown_until = None
        self._failing_since = None
        if self._unreachable_issue_active:
            self._unreachable_issue_active = False
            async_delete_unreachable_issue(self.hass, self.config_entry.entry_id)
            _LOGGER.info("[coordinator] %s is reachable again", self.name)

    def _maybe_raise_unreachable_issue(self, now: datetime) -> None:
        """Show the repair issue once polls have failed long enough in a row."""
        if self._failing_since is None:
            self._failing_since = now
        if self._unreachable_issue_active or not unreachable_issue_due(
            self._failing_since, now
        ):
            return
        self._unreachable_issue_active = True
        async_create_unreachable_issue(
            self.hass,
            self.config_entry.entry_id,
            name=str(self.name),
            host=str(self.config_entry.data.get(CONF_HOST, "")),
        )
        _LOGGER.warning(
            "[coordinator] %s unreachable since %s; repair issue raised",
            self.name,
            self._failing_since.isoformat(),
        )

    def _handle_poll_communication_error(
        self,
        err: Exception,
        *,
        now: datetime,
        poll_t0_mono: float | None,
        timeout_f: float,
        brp069_poll_domain: str | None,
    ) -> DaikinData:
        """Record poll failure; return cached data or raise translated UpdateFailed."""
        if poll_t0_mono is not None:
            dur = _poll_duration_sec_since(poll_t0_mono, cap_sec=timeout_f)
            if isinstance(self.device, DaikinBRP069):
                if brp069_poll_domain == "state":
                    self._last_state_domain_response_sec = dur
                elif brp069_poll_domain == "energy":
                    self._last_energy_domain_response_sec = dur
            else:
                self._last_state_domain_response_sec = dur
        self._ensure_error_stats_date()
        self._daily_polling_error_count += 1
        if isinstance(self.device, DaikinBRP069):
            if brp069_poll_domain == "state":
                self._daily_state_poll_error_count += 1
            elif brp069_poll_domain == "energy":
                self._daily_energy_poll_error_count += 1
        self._schedule_persist_error_stats()
        self._consecutive_poll_failures += 1
        # No explicit retry is scheduled here: polling already runs frequently.
        self._maybe_raise_unreachable_issue(now)

        # For frequent polling, treat transient failures as "best effort":
        # - during the first few consecutive failures, return cached data
        #   and log at debug/info instead of raising UpdateFailed (which
        #   triggers the noisy "Error fetching X data" log).
        # - if failures persist, raise UpdateFailed to surface the issue.
        cooldown_s = poll_failure_cooldown_seconds(self._consecutive_poll_failures)
        self._poll_cooldown_until = now + timedelta(seconds=cooldown_s)

        err_detail = format_communication_error(err)
        domains = brp069_poll_failure_log_domain(
            is_brp069=isinstance(self.device, DaikinBRP069),
            poll_domain=brp069_poll_domain,
        )

        if should_serve_cached_poll_data(
            has_cached_data=self.data is not None,
            consecutive_failures=self._consecutive_poll_failures,
        ):
            _LOGGER.warning(
                "[%s] Transient communication error for %s (%s); "
                "serving cached data, cooldown=%ss (failure #%s)",
                domains,
                self.name,
                err_detail,
                cooldown_s,
                self._consecutive_poll_failures,
            )
            return self.data

        raise _update_failed_for_poll_error(err) from err

    def _daikin_key_sum_kwh(self, daikin_key: str) -> float | None:
        """Sum (kWh) of a Daikin hourly series, or None if missing / unparsable."""
        data = parse_daikin_list(self.device.values.get(daikin_key, []))
        return calculate_energy_sum(data) if data else None

    def _cool_plus_heat(self, prefix: str) -> float | None:
        """Cool + heat of one day (``curr_day`` / ``prev_1day``), None if both missing."""
        cool = self._daikin_key_sum_kwh(f"{prefix}_cool")
        heat = self._daikin_key_sum_kwh(f"{prefix}_heat")
        if cool is None and heat is None:
            return None
        return (cool or 0.0) + (heat or 0.0)

    def _device_energy(
        self, mode: str, time_: str, *, invalidate: bool = True
    ) -> float | None:
        """pydaikin energy counter (``invalidate`` makes pydaikin refetch it next poll)."""
        try:
            return self.device.energy_consumption(
                mode=mode, time=time_, invalidate=invalidate
            )
        except (AttributeError, TypeError, ValueError):
            return None

    def _daily_counter(
        self, key: str, current: float | None, current_yesterday: float | None
    ) -> float:
        """Today's counter for a ``total_increasing`` sensor, without spurious drops.

        A drop outside a real day rollover (empty / truncated answer) would make
        HA count the whole day twice; the last good value is kept instead.
        """
        previous = self._daily_counters.get(key)
        previous_yesterday = self._daily_counters.get(f"{key}_yesterday")
        today = dt_util.as_local(dt_util.utcnow()).date()
        value = monotonic_daily_energy(
            previous,
            previous_yesterday,
            current,
            current_yesterday,
            local_day_changed=self._daily_counters_date not in (None, today),
        )
        if current_yesterday is not None:
            self._daily_counters[f"{key}_yesterday"] = current_yesterday
        if previous is not None and current is not None and value != current:
            _LOGGER.debug(
                "[energy] %s: ignoring drop of %s counter %.2f -> %.2f kWh "
                "(no day rollover)",
                self.name,
                key,
                previous,
                current,
            )
        self._daily_counters[key] = value
        return value if value is not None else 0.0

    def _history_sync_window(
        self,
        *,
        history_skip_extra_hours: int | None,
        history_hours_to_correct: int | None,
    ) -> tuple[dict[date, set[int]], list[int], int]:
        """Compute the hourly correction window shared by both history sync methods.

        Returns ``(recent_hours_by_date, days_to_sync, hours_to_correct)``;
        ``days_to_sync`` holds 0 (today) and/or 1 (yesterday): the unit only
        reports those two days hour by hour. ``recent_hours_by_date`` is empty
        when there is nothing to correct right now; callers should log their own
        context-specific message and return in that case.
        """
        skip_hours, hours_to_correct, window_clamp = (
            history_window_from_entry_and_overrides(
                self.config_entry.options,
                history_skip_extra_hours=history_skip_extra_hours,
                history_hours_to_correct=history_hours_to_correct,
            )
        )
        # Inject only the last few completed local hours (skip current + previous).
        # This avoids trying to correct hours/whole days that the recorder has
        # not compiled yet (common right after local midnight).
        recent_hours_by_date = recent_completed_hours_by_local_date(
            dt_util.as_local(dt_util.utcnow()),
            include_extra_hour=self._history_backfill_extra_hour,
            skip_hours=skip_hours,
            hours_to_correct=hours_to_correct,
            clamp=window_clamp,
        )
        if not recent_hours_by_date:
            return recent_hours_by_date, [], hours_to_correct

        today = dt_util.start_of_local_day().date()
        days_to_sync = [
            days_ago
            for days_ago in (0, 1)
            if today - timedelta(days=days_ago) in recent_hours_by_date
        ]
        return recent_hours_by_date, days_to_sync, hours_to_correct

    async def async_sync_history(
        self,
        target_entity_id: str | None = None,
        *,
        insert_missing: bool | None = None,
        history_skip_extra_hours: int | None = None,
        history_hours_to_correct: int | None = None,
    ) -> bool:
        """Sync the energy / cool / heat sensors' history with Daikin's hourly data.

        Returns False when the most recent hour to correct has not been compiled
        by the recorder yet (worth retrying on the next energy refresh).

        Only sensors owned by this config entry are ever passed to the recorder.
        Optional ``target_entity_id`` limits the run to a single sensor entity
        (must still belong to this device entry).

        ``insert_missing``: None = use integration option ``insert_missing``;
        False = only update hours that already have LTS rows; True = may insert
        missing hours (risk of recorder UNIQUE conflicts).

        ``history_skip_extra_hours`` / ``history_hours_to_correct``: when either
        is set (e.g. from a service call), they override the integration options
        for this run only; the hour window is not clamped to minimum 1.
        """
        return await self._async_sync_history_window(
            "energy history",
            lambda hours, days: self._energy_history_segments(
                hours, days, target_entity_id
            ),
            insert_missing=insert_missing,
            history_skip_extra_hours=history_skip_extra_hours,
            history_hours_to_correct=history_hours_to_correct,
        )

    async def async_sync_total_history(
        self,
        target_entity_id: str | None = None,
        *,
        insert_missing: bool | None = None,
        history_skip_extra_hours: int | None = None,
        history_hours_to_correct: int | None = None,
    ) -> bool:
        """Sync *only* the smoothed total/compressor energy history.

        This is meant as a targeted correction service for the total sensor.
        It should be used rarely because it can influence Energy dashboard
        calculations depending on which entities are configured. Arguments and
        result: same as :meth:`async_sync_history`.
        """
        return await self._async_sync_history_window(
            "total energy history (use with care)",
            lambda hours, days: self._total_history_segments(
                hours, days, target_entity_id
            ),
            insert_missing=insert_missing,
            history_skip_extra_hours=history_skip_extra_hours,
            history_hours_to_correct=history_hours_to_correct,
        )

    async def _async_sync_history_window(
        self,
        what: str,
        collect: Callable[
            [dict[date, set[int]], list[int]], dict[str, list[HourlyEnergySegment]]
        ],
        *,
        insert_missing: bool | None,
        history_skip_extra_hours: int | None,
        history_hours_to_correct: int | None,
    ) -> bool:
        """Rewrite the recent hours of the sensors ``collect`` returns.

        ``collect(recent_hours_by_date, days_to_sync)`` gives the Daikin hours
        per sensor entity id. Runs under the history lock, never alongside
        another correction or a Daikin hourly statistics write.
        """
        if insert_missing is None:
            insert_missing = self.config_entry.options.get(CONF_INSERT_MISSING, False)
        if not recorder_ready(self.hass):
            # No recorder (disabled): no statistics to correct.
            return True

        _LOGGER.info("[energy/history] Syncing %s for %s", what, self.name)
        async with self._history_sync_lock:
            recent_hours_by_date, days_to_sync, hours_to_correct = (
                self._history_sync_window(
                    history_skip_extra_hours=history_skip_extra_hours,
                    history_hours_to_correct=history_hours_to_correct,
                )
            )
            if not recent_hours_by_date:
                _LOGGER.debug(
                    "[energy/history] No hourly slots to correct for %s "
                    "(hours_to_correct=%s, backfill_extra=%s)",
                    self.name,
                    hours_to_correct,
                    self._history_backfill_extra_hour,
                )
                return True

            did_import_any = False
            latest_pending = False
            # One plan per entity across both days, so a window spanning
            # midnight is rewritten (and re-chained) in a single pass.
            for entity_id, segments in collect(
                recent_hours_by_date, days_to_sync
            ).items():
                imported, pending = await self._import_data_to_stats(
                    entity_id, segments, insert_missing=insert_missing
                )
                did_import_any = did_import_any or imported
                latest_pending = latest_pending or pending

            if did_import_any:
                self._history_backfill_extra_hour = False
            return not latest_pending

    def _energy_history_segments(
        self,
        recent_hours_by_date: dict[date, set[int]],
        days_to_sync: list[int],
        target_entity_id: str | None,
    ) -> dict[str, list[HourlyEnergySegment]]:
        """Daikin's hours to rewrite per energy / cool / heat sensor."""
        values = self.device.values
        segments_by_entity: dict[str, list[HourlyEnergySegment]] = {}
        for days_ago in reversed(days_to_sync):
            base_date = dt_util.start_of_local_day() - timedelta(days=days_ago)
            target_hours = recent_hours_by_date.get(base_date.date())
            if not target_hours:
                continue
            prefix = DAIKIN_DAY_PREFIXES[days_ago]
            energy, cool, heat = (
                parse_daikin_list(values.get(f"{prefix}_{kind}", []))
                for kind in ("energy", "cool", "heat")
            )
            if not energy and (cool or heat):
                # No energy series on this unit: cool + heat.
                energy = [
                    c + h
                    for c, h in zip(normalize_24_hours(cool), normalize_24_hours(heat))
                ]
            _LOGGER.debug(
                "Data for %s (days_ago=%s): energy=%s, cool=%s, heat=%s",
                self.name,
                days_ago,
                energy,
                cool,
                heat,
            )
            for key, data in (
                (ATTR_ENERGY_TODAY, energy),
                (ATTR_COOL_ENERGY, cool),
                (ATTR_HEAT_ENERGY, heat),
            ):
                if not data:
                    continue
                entity_id = sensor_key_entity_id(self.hass, self.device.mac, key)
                if not entity_id:
                    _LOGGER.warning(
                        "Entity not found for %s (unique_id: %s-%s). Is the sensor "
                        "enabled?",
                        self.name,
                        self.device.mac,
                        key,
                    )
                    continue
                if target_entity_id and entity_id != target_entity_id:
                    continue
                segments_by_entity.setdefault(entity_id, []).append(
                    HourlyEnergySegment(
                        base_date, normalize_24_hours(data), set(target_hours)
                    )
                )
        return segments_by_entity

    def _total_history_segments(
        self,
        recent_hours_by_date: dict[date, set[int]],
        days_to_sync: list[int],
        target_entity_id: str | None,
    ) -> dict[str, list[HourlyEnergySegment]]:
        """Daikin's hours to rewrite for the total (compressor) energy sensor."""
        segments: list[HourlyEnergySegment] = []
        for days_ago in reversed(days_to_sync):
            base_date = dt_util.start_of_local_day() - timedelta(days=days_ago)
            target_hours = recent_hours_by_date.get(base_date.date())
            if not target_hours:
                continue
            total, source = self._daikin_total_hours(days_ago)
            if not total:
                _LOGGER.debug(
                    "No total history available for %s (days_ago=%s); skipping "
                    "total history correction for this day. Energy keys: %s",
                    self.name,
                    days_ago,
                    sorted(
                        f"{key}<{len(parse_daikin_list(raw))}>"
                        for key, raw in self.device.values.items()
                        if any(word in key.lower() for word in _TOTAL_DIAGNOSTIC_WORDS)
                    ),
                )
                continue
            _LOGGER.debug(
                "Using %s for total history sync on %s (days_ago=%s)",
                source,
                self.name,
                days_ago,
            )
            segments.append(
                HourlyEnergySegment(
                    base_date, normalize_24_hours(total), set(target_hours)
                )
            )
        if not segments:
            return {}
        entity_id = sensor_key_entity_id(
            self.hass, self.device.mac, ATTR_TOTAL_ENERGY_TODAY
        )
        if not entity_id:
            _LOGGER.warning(
                "Total sensor entity not found for %s (unique_id: %s-%s).",
                self.name,
                self.device.mac,
                ATTR_TOTAL_ENERGY_TODAY,
            )
            return {}
        if target_entity_id and entity_id != target_entity_id:
            return {}
        return {entity_id: segments}

    def _daikin_total_hours(self, days_ago: int) -> tuple[list[int], str | None]:
        """Daikin's hourly total of a day, and where it comes from.

        A total-like hourly series of the unit when it has one; otherwise the
        cool + heat of every adapter of the same energy group (or of all the
        ungrouped ones), see :func:`group_cool_heat`.
        """
        values = self.device.values
        for key in self._total_history_keys(days_ago):
            if parsed := parse_daikin_list(values.get(key, [])):
                return parsed, key
        group_total = group_cool_heat(
            self.hass, self.config_entry, DAIKIN_DAY_PREFIXES[days_ago]
        )
        if group_total is not None:
            return group_total, "fallback:all_devices_cool+heat"
        return [], None

    def _total_history_keys(self, days_ago: int) -> list[str]:
        """Keys of the unit's values that may hold a day's hourly total.

        Firmwares name it differently: explicit total/global keys with a day
        marker first, then other day energy keys (never the cool / heat ones).
        """
        if days_ago == 0:
            day_markers = ("curr_day", "today", "current_day", "day0")
        else:
            day_markers = (
                f"prev_{days_ago}day",
                f"prev{days_ago}day",
                f"previous_{days_ago}day",
                f"day-{days_ago}",
                "prev_day",
                "yesterday",
            )
        values = self.device.values
        preferred: list[str] = []
        fallback: list[str] = []
        relaxed: list[str] = []
        for key in values:
            key_l = key.lower()
            # Total correction must not use segmented cool/heat streams.
            if "cool" in key_l or "heat" in key_l:
                continue
            # Only keys that currently expose usable hourly data.
            if not parse_daikin_list(values.get(key, [])):
                continue
            has_day_marker = any(marker in key_l for marker in day_markers)
            is_totalish = (
                "total_global" in key_l
                or "global_total" in key_l
                or "tot_global" in key_l
                or re.search(r"\btotal\b", key_l)
            )
            if not is_totalish:
                # Some firmwares only expose aggregate data under generic
                # day energy keys.
                if "energy" in key_l and has_day_marker:
                    fallback.append(key)
            elif has_day_marker:
                preferred.append(key)
            elif "energy" in key_l or "global" in key_l or "total" in key_l:
                # Total-ish keys without a recognized day marker.
                relaxed.append(key)
        if not preferred:
            fallback.extend(relaxed)
        return sorted(preferred) + sorted(fallback)

    async def _import_data_to_stats(
        self,
        entity_id: str,
        segments: list[HourlyEnergySegment],
        *,
        insert_missing: bool = False,
    ) -> tuple[bool, bool]:
        """Rewrite hourly energy statistics from Daikin data, keeping ``sum`` continuous.

        Returns ``(imported, latest_hour_pending)``; the latter is True when the
        most recent target hour has no recorder row yet (retry soon).

        For HA energy/consumption aggregation (``state_class=total_increasing``),
        each row's ``state`` is the counter since ``last_reset`` (local midnight)
        and ``sum`` is the absolute, monotone counter the Energy dashboard diffs.

        The recorder compiles each new hour from its own 5-minute statistics,
        which imported hourly rows never update. Each rewritten hour gets
        Daikin's own bucket (end-of-hour consumption goes back to its hour); the
        window continues the level (``sum - state``) of the stored row before it,
        and if the recorder's level at the end of the window differs (spurious
        resets, different sources), every later hourly *and* 5-minute row is
        shifted so its chain continues from the rewritten level: no spike on the
        next compiled hour, and rewritten hours are kept (see
        :func:`plan_hourly_lts_rewrite`, :func:`lts_rechain_adjustment`).

        Imports are refused unless the entity is registered and tied to *this*
        config entry — so a bug or wrong ID cannot target another integration.

        When ``insert_missing`` is False (default), hours without an existing
        long-term statistics row are skipped so the recorder's hourly compiler
        does not hit UNIQUE (metadata_id, start_ts) conflicts with our INSERTs.
        """
        from homeassistant.components.recorder.statistics import (
            async_import_statistics,
        )

        if not segments:
            return False, False
        ent_reg = er.async_get(self.hass)
        reg_entry = ent_reg.async_get(entity_id)
        if reg_entry is None:
            _LOGGER.warning(
                "Statistics import skipped: %s is not in the entity registry",
                entity_id,
            )
            return False, False
        if reg_entry.config_entry_id != self.config_entry.entry_id:
            _LOGGER.error(
                "Refusing statistics import for %s: not owned by this device entry "
                "(expected config_entry_id=%s, got %s)",
                entity_id,
                self.config_entry.entry_id,
                reg_entry.config_entry_id,
            )
            return False, False
        if reg_entry.platform != DOMAIN:
            _LOGGER.error(
                "Refusing statistics import for %s: wrong platform (%s)",
                entity_id,
                reg_entry.platform,
            )
            return False, False

        segments = sorted(segments, key=lambda s: s.day_start)
        first_day_utc = dt_util.as_utc(segments[0].day_start)
        last_day_end_utc = dt_util.as_utc(segments[-1].day_start + timedelta(days=1))
        instance = recorder.get_instance(self.hass)

        # One read covering the previous 48 h (anchor) and the days to rewrite.
        existing: dict[datetime, StoredLtsRow] = {}
        sum_before_first_day: float | None = None
        for start, stored in await self._async_read_stats(
            entity_id, first_day_utc - timedelta(hours=48), last_day_end_utc, "hour"
        ):
            if start < first_day_utc:
                sum_before_first_day = stored.sum
            else:
                existing[start] = stored

        plan = plan_hourly_lts_rewrite(
            segments,
            existing=existing,
            sum_before_first_day=sum_before_first_day,
            now_utc=dt_util.utcnow(),
            insert_missing=insert_missing,
        )

        if not plan.rows:
            if plan.latest_target_pending:
                _LOGGER.debug(
                    "[energy/history] %s: latest hour not compiled by the recorder "
                    "yet; will retry on the next energy refresh",
                    entity_id,
                )
            elif not insert_missing and plan.skipped_no_row:
                _LOGGER.warning(
                    "Statistics import for %s on %s produced no updates (no existing "
                    "hourly LTS rows for these hours). Wait for the recorder to "
                    "compile them, then retry; or use service parameter "
                    "insert_missing=true to insert missing hours (may rarely log "
                    "duplicate-statistics warnings).",
                    entity_id,
                    ", ".join(str(s.day_start.date()) for s in segments),
                )
            return False, plan.latest_target_pending

        # The recorder's own level at the end of the last rewritten hour: its
        # last 5-minute row there (5-minute rows are never touched by imports).
        last_row = plan.rows[-1]
        short_rows = await self._async_read_stats(
            entity_id, last_row.start, last_row.start + timedelta(hours=1), "5minute"
        )
        recorder_ref = short_rows[-1][1] if short_rows else None
        adjust_by = lts_rechain_adjustment(last_row, recorder_ref)

        statistics = statistic_data(plan.rows)

        _LOGGER.debug(
            "Importing %s hourly data points for %s (%s .. %s, anchor sum: %s, "
            "insert_missing=%s, skipped_hours_without_row=%s, rechain=%s)",
            len(statistics),
            entity_id,
            dt_util.as_local(plan.rows[0].start),
            dt_util.as_local(last_row.start),
            plan.anchor_sum,
            insert_missing,
            plan.skipped_no_row,
            adjust_by,
        )

        if adjust_by is not None:
            adjust_from = last_row.start + timedelta(hours=1)
            # Queued *before* the import: it shifts every row from
            # ``adjust_from`` on (hourly + 5-minute, including rows the recorder
            # compiles before the task runs) so the recorder's chain continues
            # from the rewritten level; the import then overwrites any
            # rewritten hour in that range with its exact value.
            log = _LOGGER.info if abs(adjust_by) >= 1 else _LOGGER.debug
            log(
                "[energy/history] Re-chaining %s: shifting sums from %s by %+.3f kWh",
                entity_id,
                dt_util.as_local(adjust_from),
                adjust_by,
            )
            instance.async_adjust_statistics(
                entity_id, adjust_from, adjust_by, UnitOfEnergy.KILO_WATT_HOUR
            )
        metadata = statistic_metadata(entity_id, None, source="recorder")
        async_import_statistics(self.hass, metadata, statistics)
        return True, plan.latest_target_pending

    async def _async_read_stats(
        self,
        entity_id: str,
        start: datetime,
        end: datetime,
        period: str,
    ) -> list[tuple[datetime, StoredLtsRow]]:
        """Read ``sum``/``state`` rows of one statistic, oldest first (UTC starts)."""
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        rows = await recorder.get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            end,
            {entity_id},
            period,
            {"energy": UnitOfEnergy.KILO_WATT_HOUR},
            {"sum", "state"},
        )
        result: list[tuple[datetime, StoredLtsRow]] = []
        for row in rows.get(entity_id, []):
            starts_at = row_start(row)
            row_sum = row.get("sum")
            if starts_at is None or row_sum is None:
                continue
            row_state = row.get("state")
            result.append(
                (
                    starts_at,
                    StoredLtsRow(
                        float(row_sum),
                        float(row_state) if row_state is not None else None,
                    ),
                )
            )
        return result
