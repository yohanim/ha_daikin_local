# Daikin Local - Home Assistant Integration

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=yohanim&repository=ha_daikin_local&category=integration)
[![GitHub release](https://img.shields.io/github/v/release/yohanim/ha_daikin_local)](https://github.com/yohanim/ha_daikin_local/releases)
[![Validate](https://github.com/yohanim/ha_daikin_local/actions/workflows/validate.yml/badge.svg)](https://github.com/yohanim/ha_daikin_local/actions/workflows/validate.yml)

A custom integration for Home Assistant to locally control Daikin air conditioners via their local API. This solution focuses on speed, reliability, and privacy by avoiding any cloud dependency.

## ✨ Features

- **Full Climate Control**: Mode (Heat, Cool, Dry, Auto, Fan Only), target temperature, fan speed, and swing modes.
- **Zone Management**: Full support for ducted systems with individual zone control (On/Off and temperature if supported).
- **Energy Management**: 
  - **Segmented tracking**: Heat / cool / total energy sensors per unit with `state_class=total_increasing` where applicable (Home Assistant does not allow `last_reset` on `total_increasing`; daily resets are reflected as counter drops in the state).
  - **Daikin hourly statistics** (on by default, recommended for the Energy dashboard): one hourly series per unit and counter, written straight from the unit's own hourly data. No spikes at the top of the hour, no later correction. Days missed while Home Assistant was down are estimated from the unit's daily totals. Switching the Energy dashboard to them is one click in **Settings → Repairs** (see [Energy dashboard: Daikin hourly statistics](#energy-dashboard-daikin-hourly-statistics)).
  - **Optional auto history sync** (off by default, for the sensors' own statistics; pauses by itself once the Energy dashboard uses the Daikin hourly statistics): reuses Daikin hourly data to correct recent long-term statistics **once per local hour**, integrated into the normal polling loop.
  - **Manual correction**: Services `daikin_local.sync_history` and `daikin_local.sync_total_history` to backfill or fix delayed Daikin data on demand.
- **Diagnostics** (sensors listed under **Diagnostic** on the device page):
  - Per-device **daily error counters** for pydaikin communication (disabled by default in the entity registry): `pydaikin_daily_poll_errors`, plus BRP069 per-domain counters `pydaikin_daily_state_poll_errors` and `pydaikin_daily_energy_poll_errors` (each failed `update_status` is counted on the **domain that was actually in flight**, including the first call in a state+energy tick).
  - **Response time** (disabled by default): `pydaikin_state_domain_response_time` and `pydaikin_energy_domain_response_time` report the duration of the **last poll attempt** for that domain—**success or failure**—in seconds, **capped at the configured connection timeout** (so timeouts show up as a flat line at the cap instead of leaving the previous success value unchanged).
  - **Integration diagnostics** (Home Assistant **Download diagnostics** on the integration or device): redacted config/options plus coordinator runtime (intervals, error counts, last response times, firmware/model hints). See [Integration diagnostics](https://developers.home-assistant.io/docs/core/integration_diagnostics/).
  - Transient communication **warnings** in the log include a clearer exception summary (type and message, or `repr` when the message is empty).
- **Clear default entity IDs**: For **new** devices and **new** installations, `suggested_object_id` is only the **suffix** (sensor key, `hvac`, `zone_N`, …). Home Assistant then builds `sensor.<device_slug>_<suffix>` (e.g. `sensor.salon_humidity`), so the device name is **not** duplicated in the `entity_id`.
- **Advanced Functions**: Support for Streamer mode, Powerful (Boost), and Econo modes.
- **Demand Control** (BRP069, protocol v3+ only, requires `pydaikin>=2.19.0`): a `Demand control` switch and a `Demand control max power` number entity (both disabled by default in the entity registry) toggle the feature and set the max power percentage from the dashboard; the `daikin_local.set_demand_control` service also covers max power plus the mode (manual / scheduled / auto).
  - `pydaikin>=2.19.1` fixes a key collision where the demand control mode overwrote the climate entity's HVAC mode internally (both were stored as `mode`); it is now kept separately as `dmd_mode`. No action needed beyond the version bump.
- **BRP084 support** (firmware 2.8.0, requires `pydaikin>=2.19.0`): the integration auto-detects the device via the same discovery/config flow as BRP069.
  - Switches for `Comfort airflow`, `Econo`, `Outdoor unit quiet`, and `Powerful` (BRP084 exposes these outside the generic advanced-mode mechanism used by BRP069, so they are separate toggles rather than climate presets).
  - `Outdoor compressor temperature` sensor (disabled by default).
  - `daikin_local.set_brp084_options` service for the vertical vane position (`off` / `down` / `swing`) and the dry-mode comfort offset (-3.0 to 0.0°C).
  - Outdoor/compressor sub-zero temperature readings are also fixed by the `pydaikin>=2.19.0` bump (previously decoded incorrectly on this firmware).
  - `pydaikin>=2.20.0` makes `find_value_by_pn` tolerate `pc` nodes without a `pn` attribute, avoiding spurious errors on some BRP084 responses.
- **BRP069 adapter extras** (require `pydaikin>=2.20.0`):
  - `Adapter LED` switch to turn the Wi-Fi adapter's status LED on/off (disabled by default, under **Configuration** on the device page; only shown when the adapter reports a `led` field, i.e. BRP069A/B/C).
  - `Wi-Fi signal strength` sensor in dBm (disabled by default, under **Diagnostic**).
  - The adapter's internal clock is now self-healed: if it reports as unsynced (e.g. adapters not linked to the Daikin cloud, `method=home only`), the integration pushes the current UTC time to it automatically, which previously could leave energy sensors unavailable (`ret=NG (time is not sync)`).
- **pydaikin 2.24.1 and newer**, the version Home Assistant 2026.12 ships:
  - **Target temperature step follows the unit**: 0.5 °C on BRP069/BRP072C, 1 °C on AirBase, 0.5 °C on BRP084. Zone temperatures use 1 °C steps (zones only accept whole degrees). If a BRP069 unit rejects a half degree, pydaikin retries once with the value rounded up to the next whole degree and switches the entity to 1 °C steps; what it learned is kept across restarts, until the adapter firmware changes.
  - **Clear errors on rejected commands**: a setting the unit refuses (`ret=PARAM NG`, out-of-range value, …) shows "The Daikin unit rejected the command" instead of a generic communication error, and a half-degree setpoint the unit accepts but stores differently is reported too.
  - **Unsupported adapters are detected**: Onecta-generation adapters without a local API (protocol DGC, firmware older than 2.8.0, and built-in Wi-Fi modules without local control) are refused with an explicit message during setup and ignored by discovery.
  - **BRP084**: `Compressor running` binary sensor (disabled by default), compressor frequency and the idle HVAC action work on BRP084, a missing indoor temperature does not break polling, and writes are faster (one read less per command).
  - **Target humidity**: the sensor is created whenever the unit supports a humidity target; it shows *unknown* in modes without one (before, it was not created at all if Home Assistant started while the unit was in such a mode).
- **Instant Feedback**: State updates immediately in the UI after any setting change (no more waiting for the 30s refresh cycle).
- **Polling**:
  - Default: recurring updates use pydaikin’s `update_status()` (per device class; for BRP069 with energy this typically means `get_sensor_info`, `get_control_info`, `get_day_power_ex`, `get_week_power` — not the full init resource list, so e.g. year aggregates are not fetched on every poll).
  - BRP069 optimization: polling can be split into **state** vs **energy** domains with different intervals to reduce network load and timeout risk.
    - State: `aircon/get_sensor_info`, `aircon/get_control_info`
    - Energy: `aircon/get_day_power_ex`, `aircon/get_week_power`
    - Options: `poll_interval_state_sec` and `poll_interval_energy_sec` (shown only for BRP069 with energy support).

## 🚀 Installation

**Requires Home Assistant 2026.12 or newer** (stay on 1.12.x for 2026.11, 1.9.x for 2026.10, 1.8.x for older versions).

### Via the Marketplace (Recommended)

Since Home Assistant 2026.11, HACS is built in as the **Marketplace**. Existing HACS installs are migrated automatically and keep receiving updates.

Use the **Open in the Marketplace** button at the top of this page, or:

1. Go to **Settings** > **Marketplace**.
2. Select **Add from link** and enter `yohanim/ha_daikin_local` with the category **Integration** (custom repositories require connecting a GitHub account via device sign-in).
3. Click **Download**. The first install needs no restart: you are taken straight to the setup of the integration.

Updates are offered under **Settings** > **Updates**, with the release notes; **updates still require a restart** (the Marketplace raises a repair with a restart button).

### Manual Installation

1. Download the `custom_components/daikin_local` folder.
2. Copy it into the `custom_components` directory of your Home Assistant installation.
3. Restart Home Assistant.

### Translations

UI strings: `custom_components/daikin_local/strings.json` (English, required by some tooling) mirrors `translations/en.json`; other languages live in `translations/` (e.g. `fr.json`). Keys under `config.step.*.data` must match the **field names** in `config_flow.py` (e.g. `host`, `connection_timeout`, `poll_interval_sec`); values like `[%key:common::config_flow::data::host%]` reuse Home Assistant’s built‑in labels. When you change English strings, update **`strings.json` and `translations/en.json` together** so they stay in sync.

## ⚙️ Configuration

1. Go to **Settings** > **Devices & Services**.
2. Click **Add Integration**.
3. Search for **Daikin Local**.
4. Enter the IP address of your Daikin unit, plus **connection timeout** (max time per HTTP request) and **update interval** (coordinator cadence when not using BRP069 state/energy split).
   - *Note: It is highly recommended to set a static IP for your AC unit via your router.*
   - These can be changed later under **Reconfigure**, or overridden in **Options** (each option has a short help text).

### Repair when a unit stops answering

If a unit has not answered a single poll for **30 minutes**, a **"<name> is unreachable"** issue appears under **Settings → Repairs**, with the unit's IP address. Check power and Wi-Fi; if the IP changed, use **Reconfigure** on the integration. The issue **clears itself** as soon as the unit responds again (or when the entry is reloaded or removed). Short Wi-Fi drops stay silent.

### Using Daikin Local alongside Daikin Onecta (cloud)

If you also run the [Daikin Onecta](https://github.com/jwillemsen/daikin_onecta) cloud integration for the **same physical unit**, note that since **Home Assistant 2026.8** a device can no longer be shared between config entries from different integrations ([device registry change](https://developers.home-assistant.io/blog/2026/07/21/device-registry-single-config-entry)). Devices that were previously merged (e.g. by model/serial match) are now split automatically on upgrade.

In practice: expect **two separate device entries** in Home Assistant for the same AC unit — one for Daikin Local, one for Daikin Onecta — rather than a single merged device. This is expected behavior, not a duplicate-entity bug; entities and history for each integration remain tied to their own device as before.

## ⚡ Energy Management Details

### Estimated power (`total_power`)

The `total_power` sensor (kW) is an **estimated** value derived by pydaikin from the slope of total energy counters. On some systems this estimate can be noisy when totals are inconsistent, so it is **disabled by default**. When enabled, it is updated on **energy-domain refreshes** (BRP069) to avoid excessive calculations and log spam.

### What gets written to the recorder
Statistics import uses Home Assistant’s supported APIs: `async_add_external_statistics` for the Daikin hourly statistics (ids `daikin_local:…`, owned by this integration), and `async_import_statistics` for history corrections, which **only target entity IDs** belonging to this integration’s energy sensors (resolved via the entity registry). It does **not** iterate your whole system and cannot intentionally delete other integrations’ entities.

If you observe **missing long-term statistics for unrelated devices**, that usually points to a **recorder / database issue** (purge, disk space, restore, or Core update), not to a selective “delete all but Daikin”. **Keep regular backups** of Home Assistant (and the recorder DB) before bulk history corrections.

### Energy dashboard: Daikin hourly statistics

**Why.** Home Assistant normally builds an energy sensor's hourly statistics from the sensor's state, every 5 minutes. A Daikin unit reports its consumption in hourly buckets, and the integration only sees the end of an hour at the next poll, so Home Assistant books part of each hour on the next one. Correcting those statistics afterwards (the [legacy history correction](#sensors-own-statistics-legacy-history-correction) below) works, but Home Assistant keeps compiling new hours from its own chain, which is what produced the big spike, and the matching "untracked consumption" dip, at the top of the hour.

The Daikin hourly statistics avoid that entirely. For each unit, the integration owns one hourly series per counter and rewrites the last 48 hours from the unit's own buckets (yesterday + today) on every energy refresh. Each hour holds exactly what the unit reports for it. The current hour fills in as the day goes.

| Series (statistic id) | Content | Seeded from sensor |
|---|---|---|
| `daikin_local:<mac>_energy` | cooling + heating | energy consumption |
| `daikin_local:<mac>_cool` | cooling | cool energy consumption |
| `daikin_local:<mac>_heat` | heating | heat energy consumption |
| `daikin_local:<mac>_total` | the unit's daily total (`get_week_power`), spread over the hours like the cooling + heating buckets (of the whole energy group when `energy_group_id` is set); evenly when the unit only drew standby power. In an energy group, written by the adapter that carries the group total ([see below](#multiple-adapters-on-the-same-system-energy-grouping)) | compressor/total energy consumption |

They are named after the device as shown on its device page (your own name for it when you renamed it), in Home Assistant's language, e.g. *Salon Cooling energy (Daikin hourly)* or *Salon Énergie froid (horaire Daikin)*. "Daikin" is not repeated when the device name already contains it, and in an energy group the total series says it holds the group's total (*Salon Total energy of group PAC_1 (Daikin hourly)*). A renamed device or a new language shows up within about an hour (at the next new hour written). The first time a series is written, it gets a copy of its sensor's whole hourly history (everything before yesterday), so it has no gap and switching the Energy dashboard to it keeps all past days. If that history stops before yesterday, the missing days are estimated (see *Good to know*). On a brand-new installation, without any history, the series starts about a week back: the unit still knows each day's total, and those days are shaped like yesterday as the unit reports it. The sensors and their own statistics are not touched.

The option **Daikin hourly statistics for the Energy dashboard** (on by default) controls this, per device.

#### Switching the Energy dashboard (step by step)

1. **Update and restart.** The series are created on the first energy refresh, within a few minutes. To check, open **Developer tools → Statistics** and search for `daikin_local:`. One line per series should be listed.
2. **Optional: clean the old history first.** The copied history is what the sensors recorded, including past spikes (for example a +39 kWh hour followed by a big negative hour). To fix one, open **Developer tools → Statistics**, find the *Daikin* series, select the adjust icon, pick the hour and enter the correct value. Hours from yesterday on are always rewritten from the unit, so only older hours need this.
3. **Switch.** Use one of these three methods:
   - **Settings → Repairs**: *Switch the Energy dashboard to Daikin hourly statistics* appears while the Energy dashboard still uses Daikin sensors. Select it, then **Submit**.
   - **Action**: run `daikin_local.switch_energy_dashboard` from **Developer tools → Actions**. With `dry_run: true` it only shows what would change, in the action response.
   - **By hand**: in **Settings → Dashboards → Energy → Individual devices**, edit each Daikin device and pick the *… (Daikin hourly)* statistic instead of the sensor.

   The automatic methods replace each Daikin sensor by its series in **individual devices** only, keep the order, the display name (the sensor's name) and the "included in" relationships, and do not duplicate a device already listed. A Daikin sensor used as a *grid* source, in another dashboard or in an automation is left as is.
4. **Check** the Energy dashboard for today. Hours from yesterday on come from the unit, and there is no spike at the top of the hour.
5. **Then**: nothing else to do. The hourly auto history sync only corrected the sensors' own statistics, so it pauses by itself for every unit whose series the Energy dashboard uses, and its options are hidden. Switching back to the sensors resumes it. The `sync_history` / `sync_total_history` actions still work when called.

**Going back.** Run `daikin_local.switch_energy_dashboard` with `revert: true`, or pick the sensors again by hand. Nothing is lost: the sensors kept recording.

**Good to know**
- **Hourly granularity.** The series have no 5-minute statistics, which is fine for the Energy dashboard. Live power and short-term graphs keep using the sensors.
- **Home Assistant down for more than a day.** The unit keeps only yesterday and today hour by hour, but its daily totals for about a week. When Home Assistant comes back, the hours it missed within that week are estimated. Each day gets the unit's real total; the energy, cooling and heating series get their usual share of it. The hours follow the same weekday over the previous four weeks (any recent day when there is none). Without any past day to compare with, the total is shared evenly instead (all of it for energy, half each for cooling and heating, divided between the adapters of a group) and spread evenly over the hours, so the real consumption is never lost. Days older than a week stay empty. The log says how many hours were estimated.
- **Around midnight.** Nothing is written from 23:50 to 00:10. On a new day, nothing is written until the unit has actually moved on to its own new day (at the latest 01:00). This keeps a few minutes of clock difference from putting a day's data on the wrong date.
- **Clock changes.** When the clocks go back, the unit puts the repeated hour (02:00-03:00 in Europe) in one bucket: it is split evenly over the two real hours. When they go forward, the skipped hour joins the next one. The day's total is unchanged.
- **Time zones with a half- or quarter-hour offset** (India, Nepal, Iran, central Australia…). Statistics start on whole UTC hours, so each local hour is booked on the next whole UTC hour (00:00-01:00 at 00:30 in India), which keeps every hour on its own day.
- **In the background.** The unit's data is read during the refresh, and written to the recorder right after, without holding up the refresh. The first write, which copies the sensor's whole history, can take a few seconds. It never runs at the same time as a history correction of the same unit: while the hourly auto history sync still runs (Energy dashboard not switched yet), the refresh waits for the write to finish.
- **Disk use.** Each series holds one row per hour, like its sensor (about 1 MB per series and year of history).

### Multiple adapters on the same system (energy grouping)

If several adapters (e.g. two BRP069) belong to the **same outdoor unit**, they all report the same system total. Tell the integration they belong together, in each adapter's **Options**:

- **Energy group id** (`energy_group_id`): the same id (e.g. `PAC_1`) on every adapter of one system. The *total* series is then spread over the hours like the cooling + heating of the whole group.
- **Carries this energy group's total** (`energy_group_total_history_master`): set it on one adapter of the group. Only that adapter writes the `daikin_local:<mac>_total` series, so the group has one total instead of identical copies. Without it, every adapter writes its own copy.

An adapter whose total series the Energy dashboard uses keeps writing it, so a series in use is never frozen. To move the group total to the carrier, point the Energy dashboard at the carrier's total: the other copies then stop.

### Sensors' own statistics (legacy history correction)

Everything below only matters while the Energy dashboard still uses the Daikin **sensors**. Once it uses the [Daikin hourly statistics](#energy-dashboard-daikin-hourly-statistics), the automatic correction pauses by itself and its options are hidden.

#### History synchronization of the sensors' statistics

> The Daikin hourly statistics need no such correction: every energy refresh rewrites yesterday and today from the unit.

There are **two complementary ways** to correct history:

1. **Manual services (recommended starting point)**  
   When Daikin posts late hourly data, run:
   - **`daikin_local.sync_history`** — detailed sensors (energy / cool / heat).
   - **`daikin_local.sync_total_history`** — total-energy sensor only (optional `entity_id`).

   Both correct the hours of the window below (`history_skip_extra_hours` / `history_hours_to_correct`, which a call can override), across midnight if needed. The old `days_ago` parameter has no effect any more; automations that still pass it keep working.

2. **Automatic sync integrated with polling**  
   If you enable **Options → Auto history sync**:
   - After each **successful energy refresh**, the integration will attempt at most **one history correction per local hour** (using the same pydaikin data as the poll).
   - Recent, completed hours are selected based on:
     - `history_skip_extra_hours` → additional most recent hours to skip (current hour is always skipped).
     - `history_hours_to_correct` → number of hours to correct immediately before the skipped range.
   - If a run fails (recorder not ready, transient errors), the integration broadens the window by one extra hour on the next attempt and retries on the next **energy** refresh.
   - If the most recent hour to correct has not been compiled by the recorder yet (just after the top of the hour), the sync retries on each energy refresh during the first half of the hour.
   - With `history_skip_extra_hours: 0`, the hour that just ended gets Daikin's own value a few minutes after the top of the hour (the end-of-hour consumption Home Assistant only sees at the next poll goes back to the hour it belongs to). The `history_hours_to_correct` window then picks up any bucket Daikin finalizes late.

How corrections stay continuous: Home Assistant compiles each new hour from its own 5-minute statistics, which imported hourly rows never update. Each correction therefore continues the level of the history before it (`sum - state` of the daily counter, which polling lag does not change). When the recorder's own level differs at the end of the corrected hours (a spurious reset, a different counter source), every later hourly and 5-minute row is shifted by that gap, so the next compiled hour continues from the corrected value instead of showing the whole gap as one huge hour. Hours already corrected are never touched by that shift, and in normal operation the shift is zero. The daily energy counters also ignore drops that are not a real day rollover (an empty or truncated answer from the adapter), which Home Assistant would otherwise treat as a reset and count the day twice.

#### Energy groups and `sync_total_history`

- **`energy_group_id`** (optional): assign the same group id (e.g. `PAC_1`) to all entries that belong to the same physical system.  
  This group id is used to **scope the fallback aggregation** for total history correction: when rebuilding a total series by summing cool+heat, only devices from the same group are included.  
  If `energy_group_id` is empty, the fallback **sums every entry that also has an empty `energy_group_id`** (the “ungrouped” pool); entries with a non-empty group id are never mixed into that sum.
- **Carries this energy group's total** (`energy_group_total_history_master`, optional): mark exactly one entry per group as the **master**.  
  For **`daikin_local.sync_total_history`** without `entity_id`: if at least one entry in a group is marked master, the service runs **only on masters** for that group. If **no** master is set for that group, **or** for ungrouped entries, the service runs only on entries whose **compressor total energy** sensor (`compressor_energy_consumption` / `total_energy_today`) exists in the entity registry **and is not disabled** — so disabled totals are skipped and you avoid useless work.

**Integration options** also set the default for **insert missing hourly rows** when running `sync_history` / `sync_total_history` without the `insert_missing` parameter; you can still override per service call.

#### Recorder `UNIQUE constraint` on `statistics` (metadata_id, start_ts)

If you see errors about **duplicate statistic rows** when correcting history: the integration now **updates only hours that already have long-term statistics rows** by default (`insert_missing` = false on services). That avoids clashing with Home Assistant’s hourly statistics compiler, which also inserts into the same table. Use **`insert_missing: true`** only when you need to **backfill** hours that have no row yet (rare recorder warnings may still appear).

#### Technical note: can this integration erase *all* consumption statistics?

**No — not through the import API we use.** In Home Assistant Core, `async_import_statistics` queues a job that runs `_import_statistics_with_session`: it loads metadata for **one** `statistic_id`, then **inserts or updates** hourly rows **only** for that statistic’s `metadata_id`. There is **no** “delete all other sensors” path in that code path.

So a **sharp cutoff** (e.g. “everything after 17:00 yesterday is gone for *every* device”) is **not** something this integration can do by design. It usually indicates something that affected the **recorder database or Core** as a whole, for example:

| Likely cause | What to check |
|--------------|----------------|
| **Retention / purge** | **Settings → System → Recorder** — retention days, automatic purge, filters |
| **Backup restore** | Partial restore, wrong snapshot, or DB file replaced |
| **Disk / DB health** | Full disk, SQLite corruption, abrupt power loss |
| **Core / recorder update** | Logs at upgrade time; migrations touching `statistics` |
| **Excluded entities** | Recorder `exclude` / `include` changed |
| **States vs statistics** | Energy dashboard uses **long-term statistics**; missing **states** is different from missing **statistics** |

**What to verify**

1. **Developer Tools → Statistics** — see whether other entities still have rows after the cutoff (if yes, the issue is UI/dashboard/config; if no, the DB really lost data).
2. **Full Home Assistant backup** before the cutoff — restoring `home-assistant_v2.db` is a last resort and should be done with care.
3. **Host logs** at the exact time the gap starts (recorder errors, purge, restart).

Correlation in time with running `sync_history` does **not** prove causation: the same window often includes Core updates, backups, or purge jobs.

#### Cleaning up a bad import

If a history correction wrote wrong values (for example a spike after an adapter reset), Home Assistant can **delete long-term statistics for a time range**: **Settings → Tools → Statistics**, pick the Daikin energy sensor, then delete only the affected hours. Take a backup first; deletion cannot be undone.

#### Troubleshooting: “everything but Daikin disappeared from Energy”
- Check **Settings → System → Recorder** (retention, purge, included/excluded entities).
- Check **host disk space** and Core logs around the time the gap started.
- Restore from a **backup** taken before the issue if the database was damaged.
- Use **Developer Tools → Statistics** to confirm whether data is missing in the DB or only in the dashboard.

## 🏷️ Entity IDs: new installs and renaming from the UI

### New devices and new installations

The integration sets **`suggested_object_id`** to a **suffix only** (sensor `key`, `hvac` for the main climate, `zone_N` / `streamer` / `toggle` for switches, etc.). Home Assistant **prepends the device name slug** when registering the entity, so you get ids like `sensor.<room>_humidity`, not `sensor.<room>_<room>_humidity`. The **`unique_id`** remains `<mac>-<key>` and is unchanged. Existing entities in the registry are **not** renamed automatically when you upgrade the integration.

### Renaming an `entity_id` in Home Assistant (2026.3+)

Use the **official entity settings** so history and long-term statistics stay tied to the same logical entity (Core migrates recorder metadata when the entity registry changes).

1. Open **Settings** → **Devices & services** (or **Settings** → **Entities** if your build exposes a direct **Entities** entry).
2. Open the **Entities** tab (or use the header search) and find the Daikin Local entity.
3. Click the entity → **⚙️** (settings) or **Edit**.
4. Expand **Advanced settings** (wording may vary slightly).
5. Set the **Entity ID**:
   - **Circular-arrow reset** (next to the Entity ID field): restores Home Assistant’s **suggested** id. The integration only supplies the **suffix**; Core adds the **device slug** once at the front (see above).
   - **Manual edit**: enter any valid id (lowercase, `domain.name` for sensors, e.g. `sensor.salon_energy_consumption`) if you prefer a custom name.
6. Save.

**After renaming**

- **History and long-term statistics** (including energy graphs) are updated by Home Assistant for that entity. Allow some time for background work; avoid mass renames and immediate restarts in a tight loop.
- **Energy dashboard configuration** (Settings → **Dashboards** → **Energy**, or **Settings** → **Energy** depending on your UI):  
  - In most cases, references **follow** the renamed entity.  
  - **Verify** the Energy configuration screen: if a grid entry shows **Unknown entity**, **unavailable**, or clearly wrong data, open that section (individual device, grid consumption, gas, etc.), **remove** the broken line or **re-select** the sensor from the list so it points at the new `entity_id`. You do not need to change anything if the card still shows the correct sensor and live values.
- **Automations, scripts, and YAML** that used the **old** `entity_id` must be updated to the **new** id (or use **device triggers** / **entity labels** where possible to reduce breakage next time).

Take a **backup** before renaming many entities at once.

## 🛠️ Development & Support

This integration uses the `pydaikin` library to communicate with the devices. It is optimized to be fully asynchronous to ensure it never blocks the main Home Assistant process.

### Running the validations locally

On Windows 11 with [WSL Containers](https://learn.microsoft.com/windows/wsl/) (`wslc`), run the same checks as CI (hassfest and the full pytest suite with the Home Assistant harness) in throwaway Linux containers. Like CI, the full suite runs twice: **minimum** (Home Assistant at the `hacs.json` floor, `pydaikin` at the minimum declared in `manifest.json`) and **latest** (newest harness, Core and pydaikin). These versions are not written anywhere else: `scripts/test_requirements.py minimum|latest` derives them from `hacs.json` and `manifest.json`, so raising a floor there is enough; `requirements_test.txt` only lists test tools. The harness is [`pytest-homeassistant`](https://github.com/home-assistant/core/tree/dev/packages/pytest-homeassistant), published by Home Assistant with one release per Core version (it replaces `pytest-homeassistant-custom-component`, which stopped at 2026.10):

```powershell
./scripts/validate-local.ps1                                # hassfest + tests (minimum and latest)
./scripts/validate-local.ps1 -Only hassfest                 # or -Only tests
./scripts/validate-local.ps1 -Only tests -Versions latest   # or -Versions minimum
```

**pydaikin floor:** the `manifest.json` minimum must not exceed the pydaikin version pinned by the Home Assistant floor (`hacs.json`): hassfest rejects a custom integration that requires a newer version than Core pins, and the **minimum** run tests exactly that pair. Features from a pydaikin release newer than that pin go through a small compatibility module with fallbacks for the older version; drop each fallback once the floor includes its version. (Home Assistant 2026.12 pins 2.24.1, the latest pydaikin, so there are none today.)

Without containers, the tests that do not need Home Assistant run in a local venv: `pip install -r requirements_local_tests.txt pytest`, then `pytest -m "not requires_ha"`.

### Why Daikin Local?
Unlike the official integration which can sometimes be limited or hardware-dependent, this version was designed to provide better responsiveness and extended support for specific features like zones and advanced modes.

---
*Developed with ❤️ for the Home Assistant community.*
